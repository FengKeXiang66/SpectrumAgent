"""Scripted pathways only. Model autonomy is not measured here."""
import json
from uuid import uuid4

import pytest

from spectrumagent.experiments.schema import Comparison
from test_csv_chat_destination import (
    application, workspace, csv_env, publish, prepare_from_csv, stream, counts, summaries,
    Model, say, tool, DraftUpdate, UPDATE, CARD,
)

GET = 'experiments.draft_get'
QUESTION = dict(content='回到分类训练方案，只保留 SNV。')


def create(env, folder, models, operations):
    app, worker, caller = env
    base, sid = app.state.agent_tools.experiment_dialogue, caller.session_id
    app.state.agent_sessions.activate(sid)
    train = publish(env, folder, seed=11, group='source')
    test = publish(env, folder, seed=12, group='source')
    grid = Comparison(preprocessing=operations, models=models)
    prepare_from_csv(base, worker.paths, sid, train, test_table_id=test, comparison=grid)
    return app, sid, base


def change():
    return tool(UPDATE, dict(comparison=dict(preprocessing=['snv'])))


def receipts(model):
    return [json.loads(m['content']) for m in model.requests[-1][0] if m['role'] == 'tool']


@pytest.mark.parametrize('case', ['direct', 'read_write', 'write_read', 'same', 'miss', 'false_claim', 'corrected'])
def test_f(csv_env, tmp_path, case):
    models = ['lda'] if case in ('direct', 'same') else ['lda', 'svm']
    app, sid, base = create(csv_env, tmp_path, models, ['snv'] if case == 'same' else ['raw', 'snv'])
    before = base._read(sid)
    read_only = case in ('miss', 'false_claim')
    calls = [tool(GET, {})] if read_only or case == 'read_write' else []
    if case == 'corrected':
        calls.append(tool(UPDATE, dict(comparison=dict(preprocessing=['invalid']))))
    if not read_only:
        calls.append(change())
    if case == 'write_read':
        calls.append(tool(GET, {}))
    answer = '已保存。' if case == 'false_claim' else '仅查看，尚未修改。' if read_only else '已核对。'
    model = Model(*calls, say(answer))
    events = list(stream(app, sid, QUESTION, model, str(uuid4())))
    after = base._read(sid)
    assert events[-1][0] == 'done' and answer in events[-1][1]['content']
    assert counts(base)[2:] == (0, 0, 0)
    for key in ('train', 'test', 'csv_selection', 'csv_snapshot'):
        assert after['document'].get(key) == before['document'].get(key)
    assert after['document']['comparison']['models'] == before['document']['comparison']['models']
    changed = not read_only and case != 'same'
    assert after['revision'] == before['revision'] + int(changed)
    if read_only or case == 'write_read':
        read, = summaries(events, GET)
        assert read['operation'] == 'read' and read['revision'] == after['revision']
        assert read['committed'] is read['draft_changed'] is False
        assert receipts(model)[-1]['turn_draft_changed'] is changed
    if read_only:
        # Both outcomes are business failures, including the unmodified misleading answer.
        assert before == after and not summaries(events, UPDATE) and not summaries(events, CARD)
        return
    saved, = summaries(events, UPDATE)
    assert saved['operation'] == 'write' and saved['previous_revision'] == before['revision']
    assert saved['revision'] == after['revision']
    assert saved['committed'] is saved['draft_changed'] is changed
    assert after['document']['comparison']['preprocessing'] == ['snv']
    if changed:
        assert 'comparison' in json.loads(saved['changed_fields'])
        assert summaries(events, CARD)[0]['draft_changed']
    if case == 'corrected':
        assert any(k == 'step' and v['status'] == 'rejected' and
                   v['result_summary']['committed'] is False for k, v in events)
    if case == 'write_read':
        assert events[-1][1]['task_result'] == 'succeeded'
        later = Model(tool(GET, {}), say('本轮仅读取。'))
        list(stream(app, sid, dict(content='现在有哪些方案？'), later, str(uuid4())))
        history = receipts(later)
        assert any(x.get('historical') and x.get('committed') for x in history)
        assert history[-1]['turn_draft_changed'] is False


@pytest.mark.parametrize('case', ['stale', 'cut'])
def test_race_and_stream_close(csv_env, tmp_path, case):
    app, sid, base = create(csv_env, tmp_path, ['lda'], ['raw', 'snv'])
    before = base._read(sid)
    rid = str(uuid4())

    def edit(messages, tools):
        if case == 'stale':
            base.update(sid, DraftUpdate(expected_revision=before['revision'], name='新名称'))
        return change()

    events = stream(app, sid, QUESTION, Model(edit, say('已核对。')), rid)
    if case == 'stale':
        assert not summaries(list(events), UPDATE)
        assert base._read(sid)['document']['comparison'] == before['document']['comparison']
        assert base._read(sid)['document']['name'] == '新名称'
    else:
        next(v for k, v in events if k == 'step' and v['tool'] == CARD)
        events.close()
        saved = base._read(sid)
        assert saved['document']['comparison']['preprocessing'] == ['snv']
        duplicate = Model()
        list(stream(app, sid, QUESTION, duplicate, rid))
        assert not duplicate.requests and base._read(sid) == saved
    assert base._read(sid)['revision'] == before['revision'] + 1
    assert counts(base)[2:] == (0, 0, 0)


def test_unknown_result_after_actual_write(csv_env, tmp_path, monkeypatch):
    from spectrumagent.agent.scope import ScopedToolRegistry

    app, sid, base = create(csv_env, tmp_path, ['lda'], ['raw', 'snv'])
    invoke = ScopedToolRegistry.invoke
    before = base._read(sid)

    def cut(self, name, *args, **kwargs):
        result = invoke(self, name, *args, **kwargs)
        if name == UPDATE:
            raise RuntimeError('private_marker')
        return result

    monkeypatch.setattr(ScopedToolRegistry, 'invoke', cut)
    model = Model(change(), change())
    events = list(stream(app, sid, QUESTION, model, str(uuid4())))
    assert base._read(sid)['revision'] == before['revision'] + 1
    assert len(model.requests) == 1 and 'private_marker' not in str(events)
    step, = [v['result_summary'] for k, v in events if k == 'step' and v['tool'] == UPDATE]
    assert step['write_status'] == 'unknown' and not step['retryable'] and 'committed' not in step
    assert step['next_action'] == 'check_request'


def test_preflight_does_not_submit(csv_env, tmp_path):
    app, sid, base = create(csv_env, tmp_path, ['lda'], ['raw', 'snv'])
    model = Model(tool('experiments.inspect', {}), say('已核对。'))
    before = base._read(sid)
    events = list(stream(app, sid, dict(content='重新预检当前方案'), model, str(uuid4())))
    result, = summaries(events, 'experiments.inspect')
    assert result['operation'] == 'preflight' and result['submitted'] is False
    assert summaries(events, CARD)[0]['preflight'] == 'rechecked'
    assert receipts(model)[-1]['preflight'] == 'rechecked'
    assert base._read(sid)['revision'] == before['revision'] and counts(base)[2:] == (0, 0, 0)
