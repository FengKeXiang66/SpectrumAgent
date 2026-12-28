"""Verify the input actually opened, and both sides of the egress boundary."""
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent.agent import llm
from spectrumagent.agent.conversation import _historical_result, model_tool_content
from spectrumagent.agent.profile_view import profile_context
from spectrumagent.agent.tools.experiments import ProfileSamplingQuery
from spectrumagent.experiments import inputs, data_profile
from spectrumagent.experiments.csv_training import prepare_from_csv
from test_data_profile import application, workspace, csv_env, publish, send, receipt, TOOL, CARD, tool, ScriptedModel
from test_single_loop_agent import say


@pytest.mark.parametrize('external', [True, False])
def test_read_training_archive_only(csv_env, tmp_path, monkeypatch, external):
    app, worker, caller = csv_env
    base, sid = app.state.agent_tools.experiment_dialogue, caller.session_id
    app.state.agent_sessions.activate(sid)
    train = publish(csv_env, tmp_path, seed=11, group='source')
    test = publish(csv_env, tmp_path, seed=12, group='source') if external else None
    service = base.data_profiles
    local = send(app, sid, ui_action=dict(kind='data_profile_run', source_kind='project_csv', table_id=train))
    assert receipt(local)['source_kind'] == 'project_csv'
    def forbidden(*a, **kw):
        pytest.fail('unexpected full-source read')
    monkeypatch.setattr(service, '_csv', forbidden)
    monkeypatch.setattr(service, '_workspace', forbidden)
    def profile(args):
        model = ScriptedModel(tool(TOOL, args), say('已核对。'))
        events = send(app, sid, model, content='根据当前分布决定如何处理')
        assert events[-1][0] == 'done'
        return json.loads(next(m['content'] for m in reversed(model.requests[-1][0]) if m['role']=='tool'))
    assert profile(dict(cap_per_class=7))['status'] == 'needs_source'
    prepare_from_csv(base, worker.paths, sid, train, **(dict(test_table_id=test) if test else dict(test_fraction=1/3)))
    record = base._read(sid)
    doc = record['document']
    paths = {k: Path(record['sources'][doc[k]['source_refs'][0]]) for k in ('train','test')}
    loaded = []
    orig = inputs.load_input
    def checked(spec, *args, **kwargs):
        loaded.extend(Path(v) for v in spec.paths)
        assert set(loaded) == {paths['train']}
        return orig(spec, *args, **kwargs)
    monkeypatch.setattr(inputs, 'load_input', checked)
    for args in (dict(source_kind='project_csv'), dict(table_id=train), dict(source_kind='workspace_annotations')):
        assert profile(args)['status'] == 'needs_source'
    assert not loaded
    result = profile(dict(cap_per_class=7))
    assert loaded == [paths['train']]
    assert result['total_count'] == doc['csv_selection']['split_counts']['train']
    assert profile(dict(source_kind='active_draft', cap_per_class=7))['profile_id'] == result['profile_id']
    assert len(loaded) == 1
    assert profile(dict(cap_per_class=6))['profile_id'] != result['profile_id']
    assert len(loaded) == 2 and base._read(sid) == record
    for key in ('training','user_requested','allow_full_table','ui_action','trusted'):
        with pytest.raises(ValidationError):
            ProfileSamplingQuery.model_validate({key: True})


def test_allowlist_replay_and_late_block(csv_env, monkeypatch):
    app, worker, caller = csv_env
    marker = 'private_lab'
    nested = json.dumps(dict(source_name=marker, classes=[dict(name=marker,count=5)]*100,
                             wavelength_range_nm=[300.,400.], spectra=[list(range(200))],
                             quality=dict(nan_rows=0, secret=marker), plots=[marker]))
    result = dict(status='succeeded', source_kind='active_draft', total_count=5,
                  facts_json=json.dumps(nested), detail=json.dumps({'api_key':marker}))
    wire = model_tool_content(TOOL, json.dumps(result))
    assert len(wire)<3200 and marker not in wire and json.loads(wire)['total_count']==5
    assert len(json.loads(json.loads(wire)['facts_json'])['classes']) == 12
    for data in [result, dict(error='TOOL_FAILED', detail=nested)]:
        assert marker not in str(_historical_result(TOOL, data))
        assert marker not in profile_context(json.dumps(dict(rejected=[dict(tool=TOOL, **data)])))
        wrapped = json.dumps(dict(detail=json.dumps([dict(tool=TOOL, result_summary=data)])))
        assert marker not in profile_context(wrapped)
    db = worker.database
    llm._write_database(db, llm.LLMSettings(model='mock', base_url='https://mock.invalid'))
    sent = []
    def respond(request):
        sent.append(marker in request.content.decode())
        return httpx.Response(200,json=dict(choices=[dict(message=dict(content='完成'),finish_reason='stop')]))
    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    messages = [dict(role='tool', tool_call_id='x', content=wire)]
    assert client.chat(messages, []).content == '完成' and sent == [False]
    original = llm._workflow_wire
    def inject(*args):
        m, t, names = original(*args)
        return [dict(m[0], content=json.dumps(result))], t, names
    monkeypatch.setattr(llm, '_workflow_wire', inject)
    with pytest.raises(llm.LLMError) as exc:
        client.chat(messages, [])
    assert exc.value.code == 'EGRESS_BLOCKED' and sent == [False]
    with connect_database(db) as conn:
        assert tuple(conn.execute('SELECT status,error FROM llm_call WHERE id=?',
                                  (client.last_audit_id,)).fetchone()) == ('blocked','EGRESS_BLOCKED')


def test_saved_workspace_training_members_only(csv_env, tmp_path, monkeypatch):
    from test_workspace_training import imported
    from spectrumagent.experiments import workspace_training, workspace_evidence

    app, _, _ = csv_env
    sid, base, _ = imported(app, tmp_path, count=6)
    app.state.agent_sessions.activate(sid)
    workspace_training.split(base, sid, test_numbers=[1, 4])
    config = base._config(base._read(sid))
    train, test = ({m.header_path for m in side.members} for side in (config.train, config.test))
    assert train and test and train.isdisjoint(test)
    opened, audit = [], []
    load, record_access = inputs.load_input, workspace_evidence.record_access

    def check_input(spec, *args, **kwargs):
        opened.append({member.header_path for member in spec.members})
        return load(spec, *args, **kwargs)

    def record(*args, **kwargs):
        audit.append(args[-1])
        return record_access(*args, **kwargs)

    monkeypatch.setattr(inputs, 'load_input', check_input)
    monkeypatch.setattr(workspace_evidence, 'record_access', record)
    model = ScriptedModel(tool(TOOL, dict(source_kind='workspace_annotations')), say('已核对。'))
    events = send(app, sid, model, content='检查训练集的类别分布')
    assert receipt(events)['source_kind'] == 'active_draft'
    assert opened == [train] and audit == ['profile']
