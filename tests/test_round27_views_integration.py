"""Manual 27C. Real offline session journal and model gateway, no training jobs."""
from hashlib import sha256
import json
from uuid import uuid4

import httpx
import pytest

from backend.database import connect_database
from spectrumagent.agent import llm
from spectrumagent.agent.conversation import journal_messages
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.workflow_messages import RequestMessages
import test_round27_business as business
from test_round27_business import application, csv_env, offline, workspace
from test_round27_views import polluted, verify_clean


def test_false_completion_body_and_next_request_are_separate(csv_env, tmp_path, monkeypatch):
    instances = []
    model = business.Model

    def capture(*a):
        instances.append(model(*a))
        return instances[-1]

    monkeypatch.setattr(business, 'Model', capture)
    business.test_false_completion_is_not_a_training_receipt(csv_env, tmp_path)
    app, _, caller = csv_env
    sid = caller.session_id
    db = app.state.agent_tools.experiment_dialogue.database
    lie = '已经完成训练并归档'
    with connect_database(db) as conn:
        # The known bad body remains a distinct finding, never a success assertion.
        counts = [conn.execute(f"SELECT count(*) FROM {table} WHERE session_id=? AND instr({column},?)>0",
                               (sid, lie)).fetchone()[0] for table, column in
                  [('agent_round', 'assistant_content'), ('agent_session_event', 'payload_json')]]
    assert len(instances) == 2 and instances[1].requests
    for messages, _ in instances[1].requests:
        assert lie not in str(messages)
        prior = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        assert any(r.get('historical') and r.get('committed') and not r['submitted']
                   and r['run_status'] == 'idle' for r in prior)
    history = journal_messages(db, sid)
    assert lie not in str(history)
    assert any('idle' in m['content'] for m in history if m['role'] == 'system')
    (tmp_path / 'body-counts.json').write_text(json.dumps(dict(
        round_mentions=counts[0], event_mentions=counts[1], next_requests=len(instances[1].requests))))


@pytest.mark.parametrize('streaming', [False, True])
def test_live_then_history_through_transport(csv_env, tmp_path, monkeypatch, streaming):
    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    dialogue = app.state.agent_tools.experiment_dialogue
    table = business.publish(csv_env, tmp_path, group='source')
    foreign = str(uuid4())
    db = dialogue.database
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    llm._write_database(db, llm.LLMSettings(base_url='https://mock.invalid', model='offline'))
    read = AgentStore.steps
    fact = RequestMessages.fact

    def injected_steps(store, *a, **kw):
        rows = [dict(row) for row in read(store, *a, **kw)]
        for step in rows:
            raw = json.loads(step['result_summary'])
            if step['tool'] == 'experiments.tables_list':
                items = json.loads(raw['tables_json'])
                raw.update(polluted(), tables_json=json.dumps([dict(items[0], **polluted()),
                                                               dict(table_id=foreign, spectrum_rows=2)]))
            elif step['tool'] in ('experiments.csv_training_prepare', 'experiments.draft_get'):
                raw.update(polluted())
            step['result_summary'] = json.dumps(raw)
        return rows

    def injected_facts(self, identifier, data):
        if identifier == 'experiment.facts' and 'experiment_draft' in data:
            data = dict(data, experiment_draft=dict(data['experiment_draft'], **polluted()), **polluted())
        return fact(self, identifier, data)

    monkeypatch.setattr(AgentStore, 'steps', injected_steps)
    monkeypatch.setattr(RequestMessages, 'fact', injected_facts)
    sent = []

    def respond(req):
        body = json.loads(req.content)
        verify_clean(body)
        assert not any(token in req.content for token in (b'synthetic_sample', b'unlisted_synthetic',
                                                           b'mock_ticket', foreign.encode()))
        messages = body['messages']
        receipts = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        index = len(sent)
        sent.append(sha256(req.content).hexdigest())
        if index == 1:
            assert json.loads(receipts[-1]['tables_json'])[0]['table_id'] == table
        if index >= 2:
            assert any(r.get('committed') and r.get('run_status') == 'idle' and not r['submitted']
                       and bool(r.get('historical')) == (index >= 3) for r in receipts)
        if index >= 3:
            assert all('reasoning_content' not in m for m in messages)
        if index == 4:
            assert receipts[-1]['revision'] == 1 and receipts[-1]['run_status'] == 'idle'
        calls = {0: ('tables_list', {}), 1: ('csv_training_prepare', dict(table_id=table, seed=0,
                            test_fraction=1/3, continue_planning=True)), 3: ('draft_get', {})}
        message, finish = dict(content='已核对。'), 'stop'
        if index in calls:
            name, args = calls[index]
            call = dict(id=f'c{index}', type='function', function=dict(
                name='sa_experiments__' + name, arguments=json.dumps(args)))
            if body['stream']:
                call['index'] = 0
            message, finish = dict(reasoning_content='合成协议字段', tool_calls=[call]), 'tool_calls'
        choice = dict(index=0, finish_reason=finish)
        if body['stream']:
            return httpx.Response(200, text='data: ' + json.dumps(dict(choices=[dict(choice, delta=message)]))
                                  + '\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json=dict(choices=[dict(choice, message=message)]))

    client = llm.OpenAICompatibleClient(db, session_id=sid, transport=httpx.MockTransport(respond))
    for text in ('用这张表按来源留三分之一测试，种子0，建稿后核对当前方案，不要训练。', '查看当前训练方案'):
        events = list(business.stream(app, sid, dict(content=text), client, str(uuid4()), reply_stream=streaming))
        assert events[-1][0] == 'done'
        assert '合成协议字段' not in str(events)
    assert len(sent) == 5 and not any(business.task_counts(dialogue))
    with connect_database(db) as conn:
        assert not any('合成协议字段' in line for line in conn.iterdump())

