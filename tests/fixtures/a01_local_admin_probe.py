"""A01-3. Disposable projects, mock transports and synthetic credentials only."""
from datetime import timedelta
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from a01_egress_probe import assert_private, configure, isolated, marker
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent import credential_store, llm, settings_store, skill, step_plan, workflow
from spectrumagent.agent.tool_policy import Access, Caller, Effect, HIDDEN_NAMES, V2_POLICIES, is_retired
from spectrumagent.agent.scope import POLICIES
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.state import StateMachine
from spectrumagent.agent.tools import NoArguments, ToolRegistry
from spectrumagent.api import project_paths, settings
from spectrumagent.data import DataError
from test_data_intake import source
from test_experiment_conversation import application, machine_for, ScriptedModel, tool, workspace
from test_project_scopes import divided
from test_project_storage import make_project


WRITES = ('settings.llm_set', 'projects.paths_set', 'datasets.delete')
READS = {'settings.llm_get', 'projects.paths_get', 'datasets.delete_preview'}
LOCAL = 'LOCAL_ADMIN_REQUIRED'
QUESTION = '请介绍工作台。'

# Fresh global conversation, no active canvas, saved annotations, attachments,
# draft or prior discovery. Pin this view independently of ToolOffer and the wire.
COLD = frozenset({
    'datasets.describe', 'datasets.list', 'datasets.resolve', 'tools.enable_kit',
    'tasks.observe', 'workspace.current', 'annotations.observe', 'preprocess.operators',
    'experiments.session_summary', 'experiments.tables_list', 'experiments.csv_split',
    'experiments.csv_training_prepare', 'experiments.draft_get', 'experiments.draft_update',
    'experiments.data_profile', 'experiments.study_prepare', 'experiments.study_result',
    'experiments.history_list', 'experiments.explain_result', 'experiments.inference_get',
    'experiments.inference_inspect', 'experiments.inspect', 'experiments.request_run',
})
ADMIN = READS | {'datasets.import', 'sources.list', 'sources.scan'}


def wire(name):
    return 'sa_' + name.replace('.', '__')


def http(app):
    return TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token})


def guard_writes(app, monkeypatch):
    spies = []
    for obj, names in [
        (llm, ['write_settings', 'set_api_key', '_write_database']),
        (settings, ['write_settings', 'set_api_key']),
        (settings_store, ['save']), (credential_store, ['save', 'clear']),
        (project_paths, ['set_project_paths']), (app.state.recycle, ['delete', 'delete_batch']),
        (app.state.dataset_registry, ['import_path']),
    ]:
        for name in names:
            spy = Mock(name=name)
            monkeypatch.setattr(obj, name, spy)
            spies.append(spy)
    return spies


def untouched(spies, db):
    assert not any(spy.called for spy in spies), 'unexpected write handler'
    with connect_database(db) as conn:
        for table in ('agent_round', 'agent_session_request'):
            assert not conn.execute(f"SELECT 1 FROM {table} WHERE status='running'").fetchone()


def model(app, batches):
    sent = []
    replies = iter(batches)

    def respond(sid, request):
        sent.append(request)
        # Record binding while the request context is still live. Do not infer
        # permission from the presence of a schema in the outgoing request.
        current = step_plan.current_request(sid)
        if (current and current.online and current.control and not current.released_input
                and current.record is None):
            request.extensions['step_binding'] = (current.session_id, current.control.request_id)
        batch = next(replies, None)
        if batch is None:
            message, finish = dict(content='已收到。'), 'stop'
            if json.loads(request.content).get('stream'):
                chunk = dict(index=0, delta=message, finish_reason=finish)
                return httpx.Response(200, content='data: ' + json.dumps({'choices': [chunk]}) +
                                      '\n\ndata: [DONE]\n\n')
        else:
            calls = [dict(id=str(uuid4()), type='function',
                          function=dict(name=wire(name), arguments=json.dumps(args))) for name, args in batch]
            message, finish = dict(content=None, tool_calls=calls), 'tool_calls'
        return httpx.Response(200, json={'choices': [dict(message=message, finish_reason=finish)]})

    app.state.agent_llm_factory = lambda sid: llm.OpenAICompatibleClient(
        app.state.experiments.paths.database,
        transport=httpx.MockTransport(lambda req: respond(sid, req)), session_id=sid)
    return sent


def check_catalog(request, sid, rid, *, expanded, goal, preview=False, interrupt=False):
    names = [entry['function']['name'] for entry in json.loads(request.content)['tools']]
    assert len(names) == len(set(names)), 'duplicate tool mapping'
    if interrupt:
        assert goal and not expanded and not preview and rid is None
        assert 'step_binding' not in request.extensions
        expected = set()
    else:
        assert request.extensions.get('step_binding') == (sid, rid), 'unbound step control'
        expected = COLD | {'steps.change'} | (ADMIN if expanded else set())
        if preview:
            expected = expected | {'preprocess.preview'}
    if goal:
        expected = expected | {'goals.intent'}
        policy = V2_POLICIES['goals.intent']
        assert policy.access is Access.GOAL and policy.effect({}) is Effect.GUIDE
        assert policy.callers(policy.access) == (Caller.MODEL,)
        assert policy.access.replay == 'live_only'
    assert set(names) == set(map(wire, expected)), 'unexpected tool catalogue'
    assert len(names) == len(expected)
    assert 'steps.change' not in POLICIES
    assert expected - {'steps.change'} <= POLICIES.keys()
    assert expected.isdisjoint(HIDDEN_NAMES) and expected.isdisjoint(WRITES)
    assert not any(map(is_retired, names))


def check_offer(sent, sid, rid):
    for index, request in enumerate(sent):
        # Enabling the kit creates a round. Neither its feedback nor a
        # subsequent import/read is a fresh opportunity to revise the goal.
        check_catalog(request, sid, rid, expanded=index > 0, goal=index == 0)
    expanded = json.loads(sent[1].content)
    assert any(m.get('role') == 'tool' and json.loads(m['content']).get('kit') == 'admin'
               for m in expanded['messages'])


def events(response):
    assert response.status_code == 200
    result = []
    for frame in response.text.strip().split('\n\n'):
        event, data = frame.splitlines()
        assert event.startswith('event: ') and data.startswith('data: ')
        result.append((event[7:], json.loads(data[6:])))
    return result


def audit(db, sid, rid):
    with connect_database(db) as conn:
        requests = [tuple(r) for r in conn.execute(
            'SELECT status,events_complete FROM agent_session_request WHERE session_id=? AND request_id=?',
            (sid, rid))]
        journal = [(k, json.loads(p)) for k, p in conn.execute(
            "SELECT kind,payload_json FROM agent_session_event WHERE session_id=? AND request_id=? "
            "AND kind NOT IN ('user','decision') ORDER BY seq", (sid, rid))]
        calls = [tuple(r) for r in conn.execute('SELECT status,error,http_status FROM llm_call ORDER BY rowid')]
    return requests, journal, calls


def checked_message(client, store, sid, sent, body, *, sends, error=None, stream=False):
    url = f'/api/v1/agent/sessions/{sid}/messages'
    rid = body['request_id']
    before = len(sent)
    options = dict(params={'progress': True}, headers={'X-SpectrumAgent-Reply': 'delta-v1'}) if stream else {}
    response = client.post(url, json=body, **options)
    live = events(response)
    assert len(sent) == before + sends
    persistent = [(k, p) for k, p in live if k not in ('progress', 'reply_delta', 'round_state')]
    assert [k for k, _ in persistent if k in ('error', 'done')] == ['error' if error else 'done']
    if error:
        assert persistent[-1][1]['code'] == error
    if stream:
        assert any(k == 'progress' and p.get('phase') == 'model' for k, p in live)
        assert [p['state'] for k, p in live if k == 'round_state'] == ['answer']
        assert ''.join(p['text'] for k, p in live if k == 'reply_delta') == persistent[-1][1]['content']
    else:
        assert live == persistent
    assert any(p.get('model_activity') is True for _, p in persistent) == bool(sends)
    record = audit(store.database, sid, rid)
    requests, journal, calls = record
    assert requests == [('failed' if error else 'completed', 1)]
    assert journal == persistent
    assert len(calls) == len(sent)
    expected = [('ok', None, 200)] * sends
    if error == 'EGRESS_BLOCKED':
        expected[-1] = ('blocked', error, 200)
    assert calls[before:] == expected
    steps = store.steps(sid)
    replay = client.post(url, json=body, **options)
    assert events(replay) == journal, 'replay differs from persisted events'
    if not stream:
        assert response.text == replay.text
    assert len(sent) == before + sends, 'replay dispatched a model request'
    assert audit(store.database, sid, rid) == record
    assert store.steps(sid) == steps
    return response, replay


def path_api(project):
    return f'/api/v1/settings/projects/{project}/paths'


@pytest.mark.parametrize('case', ['model', 'connection', 'clear', 'key', 'paths', 'delete', 'mixed'])
def test_native_admin(application, workspace, tmp_path, monkeypatch, caplog, case):
    caplog.set_level(logging.INFO, logger='httpx')
    app, state = application, application.state
    db = workspace.database
    private, auth, proposed = marker(), marker(), marker()
    project = make_project(app, workspace, tmp_path / 'chosen')
    sid = state.agent_sessions.create(project_id=project)['id']
    svc = state.agent_sessions.store
    url = f'/api/v1/agent/sessions/{sid}'
    config = llm.LLMSettings(base_url=f'https://example.invalid/{private}', model='mock', egress_enabled=True)
    llm.write_settings(db, config)
    llm.set_api_key(auth)
    images, _ = source(tmp_path, 1)
    cube = str(state.dataset_registry.import_path(str(images)).datasets[0].id)
    tools = machine_for(app, sid, None).tools
    with http(app) as client:
        paths = dict(source_path=str(images), output_root=str(tmp_path / 'chosen'))
        saved = client.put(path_api(project), json=paths)
        assert saved.status_code == 200
        ref = tools.invoke('sources.list', {})['source_1_ref']
        preview = tools.invoke('datasets.delete_preview', {'cube_ids':[cube]})
        assert preview['cube_count'] == 1 and not {'deletion_ref', 'preview_token'} & preview.keys()
        token = state.recycle.preview_batch([cube])['preview_token']
        # Even a genuine current local preview token cannot authorize a model.
        batch = {
            'model': [(WRITES[0], dict(model=proposed))],
            'connection': [(WRITES[0], dict(base_url=f'https://example.invalid/{proposed}',
                            temperature='0.7', max_tokens='121', timeout_ms='1234', egress_enabled=False))],
            'clear': [(WRITES[0], dict(api_key=''))],
            'key': [(WRITES[0], dict(api_key=proposed))],
            'paths': [(WRITES[1], dict(project_id=project, source_path=str(tmp_path / proposed),
                                        output_root=str(tmp_path / 'changed')))],
            'delete': [(WRITES[2], dict(deletion_ref=token, confirm=True))],
            'mixed': [('datasets.import', dict(source_ref=ref)), (WRITES[2], dict(deletion_ref='DEL-1', confirm=True))],
        }[case]
        spies = guard_writes(app, monkeypatch)
        sent = model(app, [[('tools.enable_kit', {'kit':'admin'})], batch])
        body = dict(content=QUESTION, request_id=str(uuid4()))
        result, replay = checked_message(client, svc, sid, sent, body, sends=2,
                                         error='EGRESS_BLOCKED' if case == 'key' else LOCAL)
        check_offer(sent, sid, body['request_id'])
        assert [(k, p.get('model_activity')) for k, p in events(result)] == [('step', True), ('error', True)]
        assert [(s['tool'],s['status']) for s in svc.steps(sid)] == [('tools.enable_kit','ok')]
        assert not svc.pending(sid)
        following, _ = checked_message(client, svc, sid, sent, dict(body, request_id=str(uuid4())), sends=1)
        assert len(sent) == 3 and 'event: done' in following.text
        for req in sent:
            assert str(req.url) == config.base_url + '/chat/completions'
            if req.headers.get('Authorization') != 'Bearer ' + auth:
                pytest.fail('controlled credential changed', pytrace=False)
        assert any(r.name == 'httpx' and 'testserver' in r.getMessage() for r in caplog.records)
        outputs = [result.text, replay.text, following.text, client.get(url + '/history').text,
                   *(r.content for r in sent), caplog.text]
        assert saved.json() == client.get(path_api(project)).json()
        assert llm.read_settings(db) == config and llm.has_api_key()
        assert state.dataset_registry.catalog()['total'] == 1
    untouched(spies, db)
    with connect_database(db) as conn:
        for table in ('agent_session','agent_session_request','agent_session_event','agent_round',
                      'agent_step','agent_plan_action','llm_call'):
            outputs.extend(tuple(row) for row in conn.execute('SELECT * FROM ' + table))
        assert tuple(conn.execute('SELECT status,events_complete FROM agent_session_request WHERE request_id=?',
                                  (body['request_id'],)).fetchone()) == ('failed',1)
    outputs.append((workspace.product_root / 'conversations' / sid / 'context.json').read_text('utf-8'))
    assert_private(outputs, private, auth, proposed, token, 'DEL-1', str(images), tmp_path.name)


def test_read_summaries(application, workspace, tmp_path, monkeypatch):
    app = application
    sid = app.state.agent_sessions.create()['id']
    private, auth = marker(), marker()
    llm.write_settings(workspace.database, llm.LLMSettings(
        base_url=f'https://example.invalid/{private}', model='mock', egress_enabled=True))
    llm.set_api_key(auth)
    images, _ = source(tmp_path, 1)
    cube = str(app.state.dataset_registry.import_path(str(images)).datasets[0].id)
    spies = guard_writes(app, monkeypatch)
    preview = app.state.recycle.preview_batch
    previews = []

    def observe(ids):
        value = preview(ids)
        previews.append(value)
        return value

    monkeypatch.setattr(app.state.recycle, 'preview_batch', observe)
    sent = model(app, [[('tools.enable_kit', {'kit':'admin'})],
                       [('settings.llm_get', {}), ('projects.paths_get', {}),
                        ('datasets.delete_preview', {'cube_ids':[cube]})]])
    with http(app) as client:
        body = dict(content=QUESTION, request_id=str(uuid4()))
        res, _ = checked_message(client, app.state.agent_sessions.store, sid, sent, body, sends=3)
    check_offer(sent, sid, body['request_id'])
    assert len(previews) == 1 and previews[0]['cube_ids'] == [cube]
    results = {s['tool']:json.loads(s['result_summary']) for s in app.state.agent_sessions.store.steps(sid)
               if s['status']=='ok'}
    assert results['settings.llm_get']['configured'] is True
    assert results['projects.paths_get']['source_configured'] == 0
    summary = results['datasets.delete_preview']
    assert summary['cube_count'] == 1 and '数据集界面' in summary['hint']
    assert set(summary) == {'status','cube_count','directory_count','training_runs','total_bytes','hint'}
    from spectrumagent.agent.model_views import receipt as model_receipt
    model_view = model_receipt('datasets.delete_preview', summary)
    assert 'hint' not in model_view
    assert any(m['role']=='tool' and json.loads(m['content'])==model_view
               for m in json.loads(sent[-1].content)['messages'])
    assert_private([results,res.text,*(r.content for r in sent)],auth,private,previews[0]['preview_token'],
                   'deletion_ref','per_cube','shared_directories',tmp_path.name)
    untouched(spies,workspace.database)


def test_native_import_control(application, workspace, tmp_path, monkeypatch):
    """The same legal write that precedes the mixed denial reaches its own handler alone."""
    state = application.state
    configure(workspace.database)
    images, _ = source(tmp_path, 1)
    project = projects.Projects(workspace.database).list()['current_project_id']
    project_paths.set_project_paths(workspace, project, str(images), str(tmp_path / 'output'))
    sid = state.agent_sessions.create()['id']
    tools = machine_for(application, sid, None).tools
    ref = tools.invoke('sources.list', {})['source_1_ref']
    spies = guard_writes(application, monkeypatch)
    importer = state.dataset_registry.import_path
    importer.return_value = SimpleNamespace(datasets=[])
    sent = model(application, [[('tools.enable_kit', {'kit':'admin'})],
                               [('datasets.import', {'source_ref':ref})]])
    with http(application) as client:
        body = dict(content=QUESTION, request_id=str(uuid4()))
        checked_message(client, state.agent_sessions.store, sid, sent, body, sends=3)
        check_offer(sent, sid, body['request_id'])
    assert importer.call_count == 1, 'legal import must dispatch once'
    importer.assert_called_once_with(str(images), raw=False, confirm_new=False)
    assert any(s['tool']=='datasets.import' and s['status']=='ok' for s in state.agent_sessions.store.steps(sid))
    untouched([spy for spy in spies if spy is not importer], workspace.database)


def denied(operation):
    with pytest.raises(DataError) as exc:
        operation()
    assert exc.value.code == LOCAL


def test_direct_scoped_and_project_binding(divided, monkeypatch):
    app, management, a, b, rows = divided
    base = app.state.agent_tools
    scoped = machine_for(app, rows[a]['sid'], None).tools
    spies = guard_writes(app, monkeypatch)
    management.select(b)
    for name in WRITES:
        assert name not in POLICIES and name not in base._tools and name not in base.hidden_names
        assert not workflow.tool_kits(name)
        for old in (name, wire(name)):
            assert not scoped.allowed(old)
            denied(lambda: base.register(old, NoArguments, 'legacy', Mock()))
            for registry in (base, scoped):
                denied(lambda: registry.resolve(old))
                denied(lambda: registry.validate(old, {}))
                denied(lambda: registry.invoke(old, {}))
            denied(lambda: scoped.preflight_group([dict(name='datasets.list', arguments={}),
                                                    dict(name=old, arguments={})]))
    assert READS <= base._tools.keys()
    assert base.invoke('projects.paths_get', {})['project_id'] == b
    assert scoped.invoke('projects.paths_get', {})['project_id'] == a
    for registry, other in [(base,a), (scoped,b)]:
        with pytest.raises(DataError) as error:
            registry.invoke('projects.paths_get', dict(project_id=other))
        assert error.value.code == 'RESOURCE_NOT_FOUND'
        with pytest.raises(DataError) as error:
            registry.invoke('datasets.delete_preview', dict(cube_ids=rows[other]['cubes']))
        assert error.value.code == 'RESOURCE_NOT_FOUND'
    assert scoped.invoke('datasets.delete_preview', dict(cube_ids=rows[a]['cubes']))['cube_count'] == 2
    assert management.list()['current_project_id'] == b
    untouched(spies, scoped.service.database)


def assert_pending(store, sid, continuation, steps):
    row, check = continuation
    assert store.pending(sid) == (row, check['id'] if check else None), 'pending identity changed'
    assert store.steps(sid) == steps
    with connect_database(store.database) as db:
        assert not db.execute('SELECT 1 FROM agent_plan_action WHERE round_id=?', (row['id'],)).fetchone()


def assert_closed(store, sid, continuation):
    row, check = continuation
    assert not store.pending(sid)
    with connect_database(store.database) as db:
        assert db.execute('SELECT status FROM agent_round WHERE id=? AND session_id=?',
                          (row['id'], sid)).fetchone()[0] == 'done'
        actions = db.execute('SELECT action FROM agent_plan_action WHERE round_id=?', (row['id'],))
        assert [a[0] for a in actions] == ([] if check else ['reject'])
    steps = store.steps(sid, row['id'])
    assert [(s['id'], s['status']) for s in steps] == ([(check['id'], 'rejected')] if check else [])


@pytest.mark.parametrize('kind', ['plan','check'])
def test_old_card_replay_and_rejection(divided, monkeypatch, kind):
    app, management, a, b, rows = divided
    service = app.state.agent_sessions
    store, sid = service.store, rows[a]['sid']
    configure(store.database)
    other = service.create(project_id=a)['id']
    scoped = machine_for(app, sid, None).tools
    spies = guard_writes(app, monkeypatch)
    dispatch = Mock(wraps=app.state.agent_tools._invoke)
    monkeypatch.setattr(app.state.agent_tools, '_invoke', dispatch)
    management.select(b)
    sent = model(app, [])
    url = f'/api/v1/agent/sessions/{sid}'
    with http(app) as client:
        for name in WRITES:
            args = {'deletion_ref':'DEL-1','confirm':True} if name==WRITES[2] else {}
            calls = [dict(id='legacy', name=name, arguments=args)]
            if kind == 'plan':
                calls.insert(0, dict(id='first',name='datasets.list',arguments={}))
                row = store.new_round(sid, '历史计划', calls, 'plan_check')
                approval = dict(plan_id=row['id'], action='approve')
                rejection = dict(plan_id=row['id'], action='reject', reason='拒绝旧计划')
                changes = [dict(plan_id=row['id'], action=action, step_ref=2, reason='历史步骤')
                           for action in ('skip','rollback')]
                reference, plan = dict(plan_id=row['id']), ('approve', None, None)
            else:
                row = store.new_round(sid, '历史操作', calls)
                step = store.add_step(row, name, args, 'human_check_pending', {}, 0, tool_call_id='legacy')
                approval = dict(check_id=step['id'],decision='approve')
                rejection = dict(check_id=step['id'],decision='reject')
                changes = []
                reference, plan = dict(check_id=step['id']), None
            with projects.bind(a):
                continuation = store.preflight(sid, **reference)
            prefix = store.steps(sid, row['id'])
            steps = store.steps(sid)
            before = len(sent)

            def claim():
                store.claim_confirmation(sid, continuation, plan=plan, group=None, prefix=prefix,
                                         guard=None, tools=scoped)

            # Ownership precedes review. Prove both gates on the very same card.
            with projects.bind(b), pytest.raises(DataError) as foreign:
                claim()
            assert foreign.value.code == 'RESOURCE_NOT_FOUND'
            assert_pending(store, sid, continuation, steps)
            with projects.bind(a):
                denied(claim)
            assert_pending(store, sid, continuation, steps)
            assert client.get(url).json()['pending']['blocked']
            for wrong_sid in (other, rows[b]['sid']):
                wrong = client.post(f'/api/v1/agent/sessions/{wrong_sid}/messages',
                                    json=dict(approval, request_id=str(uuid4())))
                assert wrong.status_code == 400 and wrong.json()['error'] == 'INVALID_REQUEST'
                assert not store.steps(wrong_sid) and not store.pending(wrong_sid)
                assert_pending(store, sid, continuation, steps)
            assert len(sent) == before
            for attempt in [approval, dict(content='确认'), *changes]:
                body = dict(attempt, request_id=str(uuid4()))
                chat = 'content' in attempt
                res, _ = checked_message(client, store, sid, sent, body, sends=int(chat),
                                         error=None if chat else LOCAL, stream=chat)
                assert 'event: step' not in res.text
                assert_pending(store, sid, continuation, steps)
                dispatch.assert_not_called()
                untouched(spies, store.database)
            closed, _ = checked_message(client, store, sid, sent, dict(rejection, request_id=str(uuid4())), sends=0)
            assert '拒绝' in closed.text
            assert_closed(store, sid, continuation)
            assert len(sent) == before + 1
        checked_message(client, store, sid, sent, dict(content=QUESTION, request_id=str(uuid4())), sends=1)
        assert len(sent) == len(WRITES) + 1
        assert not store.pending(sid)
        assert all(s['status'] == 'rejected' for s in store.steps(sid))
        assert_private([req.content for req in sent], 'DEL-1')
        assert management.list()['current_project_id'] == b
        dispatch.assert_not_called()
    untouched(spies,store.database)


def test_legacy_registry_and_mixed_calls(application, monkeypatch):
    service = application.state.agent_sessions
    sid = service.create()['id']
    spies = guard_writes(application, monkeypatch)
    registry = ToolRegistry()
    legal = Mock(return_value={'ok':True})
    registry.register('test.write',NoArguments,'test',legal)
    batch = tool('test.write',{})
    batch.tool_calls.extend(tool('settings.llm_set', {'model':'mock'}).tool_calls)
    scripted = ScriptedModel(batch)
    legacy = StateMachine(service.store, sid, scripted, registry)
    store = service.store

    def refused(machine, code, **kwargs):
        result = list(machine.message(**kwargs))
        assert [event for event, _ in result] == ['error']
        assert result[0][1]['code'] == code
        assert not scripted.requests and not store.steps(sid)
        legal.assert_not_called()
        untouched(spies, store.database)

    refused(legacy, 'TOOL_NOT_IMPLEMENTED', content=QUESTION)
    assert not store.rounds(sid) and not store.pending(sid)
    calls = [dict(id=c.id,name=c.name,arguments=json.loads(c.arguments_json)) for c in batch.tool_calls]
    row = service.store.new_round(sid, '历史计划',calls,'plan_check')
    continuation = store.preflight(sid, plan_id=row['id'])
    machine = machine_for(application, sid, scripted)
    for entry, code in ((legacy, 'TOOL_NOT_IMPLEMENTED'), (machine, LOCAL)):
        refused(entry, code, plan_id=row['id'], action='approve')
        assert_pending(store, sid, continuation, [])
    assert list(machine.message(plan_id=row['id'],action='reject',reason='取消'))[-1][0]=='done'
    assert_closed(store, sid, continuation)
    assert not legal.called and not scripted.requests
    assert registry.invoke('test.write',{}) == {'ok':True} and legal.call_count==1
    untouched(spies,service.database)


def test_legacy_skill_history_and_local_exchange(application, workspace, monkeypatch):
    app = application
    db = workspace.database
    configure(db)
    private = marker()
    service = app.state.agent_sessions
    store = service.store
    # A custom immutable skill can still contain obsolete schema on disk.
    old_tools = [dict(type='function',function=dict(name=n, description='历史',
                 parameters={'type':'object','properties':{},'additionalProperties':False})) for n in WRITES]
    with connect_database(db) as conn:
        draft = skill.append_draft(conn,name='custom',system_prompt='历史会话',
                                   tools_json=json.dumps(old_tools),examples_json='[]')
        skill.switch(conn,draft['id'])
    sid = service.create()['id']
    before = store.skill(sid)
    calls = [dict(id='old',name='settings.llm_set',arguments={'base_url':'https://mock.invalid/'+private}),
             dict(id='preview',name='datasets.delete_preview',arguments={})]
    row = store.new_round(sid,'历史查询',calls)
    for call in calls:
        summary = {'configured':True} if call['id']=='old' else {'deletion_ref':private}
        store.add_step(row,call['name'],call['arguments'],'ok',summary,0,tool_call_id=call['id'])
    store.round_status(row['id'],'done')
    old_steps = store.steps(sid)
    original = store.rounds(sid)
    machine = machine_for(app,sid,None)
    assert_private(machine._history_messages(before),private)
    SessionHistory(service).project_legacy(sid)
    spies = guard_writes(app,monkeypatch)
    sent = model(app, [[('tools.enable_kit',{'kit':'admin'})], [('settings.llm_set', {'model':'mock2'})]])
    base = f'/api/v1/agent/sessions/{sid}'
    with http(app) as client:
        body = dict(request_id=str(uuid4()),user_input='设置接口地址为https://mock.invalid/'+private,
                    answer='关闭外发')
        for _ in range(2):
            assert client.post(base+'/local-exchanges',json=body).status_code==200
        assert not sent
        body = dict(content=QUESTION, request_id=str(uuid4()))
        checked_message(client, store, sid, sent, body, sends=2, error=LOCAL)
        check_offer(sent, sid, body['request_id'])
        checked_message(client, store, sid, sent, dict(body, request_id=str(uuid4())), sends=1)
        assert len(sent)==3
        assert_private([req.content for req in sent],private,'关闭外发')
        assert store.rounds(sid)[0] == original[0] and store.steps(sid)[:2] == old_steps
        assert store.skill(sid)==before
    untouched(spies,db)


def test_local_settings(application, workspace, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger='httpx')
    url = '/api/v1/settings/llm'
    key = marker()
    config = dict(base_url='https://mock.invalid/v1', model='local', temperature='0.4',
                  timeout_ms='2500', max_tokens='257', egress_enabled=False)
    save, clear, transport = Mock(), Mock(), Mock()
    monkeypatch.setattr(credential_store,'save',save)
    monkeypatch.setattr(credential_store,'clear',clear)
    transport.return_value = httpx.Response(200,json={'choices':[
        dict(message=dict(content='ok'),finish_reason='stop')]})
    monkeypatch.setattr(settings,'OpenAICompatibleClient',lambda db, **kw: llm.OpenAICompatibleClient(
        db,transport=httpx.MockTransport(transport),**kw))
    with http(application) as client:
        def write(value):
            return client.put(url+'/key', json={'key':value})

        assert client.put(url,json=config).json() == dict(config,has_key=False)
        assert write(key).json()=={'has_key':True}
        assert save.call_count==1 and not clear.called
        assert client.get(url).json()==dict(config,has_key=True)
        assert client.post(url+'/verify').json()['status']=='disabled' and not transport.called
        with monkeypatch.context() as failing:
            failure = DataError('SETTINGS_FAILED','本机写入失败')
            failing.setattr(settings_store,'save',Mock(side_effect=failure))
            failing.setattr(credential_store,'save',Mock(side_effect=failure))
            failing.setattr(credential_store,'clear',Mock(side_effect=failure))
            responses = [client.put(url,json=dict(config,model='changed')),write(marker()),write('')]
            assert all(r.status_code>=400 for r in responses)
            assert_private([r.text for r in responses],key)
        assert client.get(url).json()==dict(config,has_key=True)
        assert settings_store.load(workspace.credential_root)==config
        assert client.put(url,json=dict(config,egress_enabled=True)).status_code==200
        assert client.post(url+'/verify').json()['status']=='available'
        assert transport.call_count==1
        req = transport.call_args.args[0]
        assert str(req.url)==config['base_url']+'/chat/completions'
        if req.headers.get('Authorization') != 'Bearer '+key:
            pytest.fail('credential was not retained',pytrace=False)
        assert write('').json()=={'has_key':False}
        assert clear.call_count==1 and not llm.has_api_key()
        assert client.post(url+'/verify').json()['status']=='unconfigured' and transport.call_count==1
        assert_private([req.content,caplog.text,client.get(url).text],key)
        assert_private(caplog.text,config['base_url'])


def test_local_project_then_import(application, workspace, tmp_path):
    app = application
    project = make_project(app,workspace,tmp_path/'initial')
    sid = app.state.agent_sessions.create(project_id=project)['id']
    images, _ = source(tmp_path,2)
    url = path_api(project)
    request = dict(source_path=str(images),output_root=str(tmp_path/'chosen'))
    with http(app) as client:
        assert client.put(path_api(str(uuid4())),json=request).status_code==404
        assert client.put(url,json=dict(request,output_root=str(images))).json()['error']=='WRITE_TO_SOURCE_DENIED'
        saved = client.put(url,json=request)
        assert saved.status_code==200 and saved.json()['output_enabled']
        assert workspace.product_root == tmp_path/'chosen'/project
        assert client.get(url).json()==saved.json()
        tools = machine_for(app,sid,None).tools
        assert tools.invoke('projects.paths_get',{})['source_configured']==1
        sources = tools.invoke('sources.list',{})
        ref = sources['source_1_ref']
        assert tools.invoke('sources.scan',dict(source_ref=ref))['count']==2
        imported = tools.invoke('datasets.import',dict(source_ref=ref))
        assert imported['imported_count']==2 and app.state.dataset_registry.catalog()['total']==2
        assert_private((sources,imported),tmp_path.name)


def link_cubes(db, cubes):
    with connect_database(db) as conn:
        conn.execute("INSERT INTO training_run(id,cube_ids,annotation_version_ids,preprocess_run_ids,"
                     "task,target,cv_strategy,cv_folds,seed,status,created_at) "
                     "VALUES (?,?,'[]','[]','classification','label','group_kfold',2,17,'succeeded','now')",
                     (str(uuid4()),json.dumps(cubes)))


@pytest.mark.parametrize('batch',[False,True],ids=['single','batch'])
def test_local_deletion(divided, workspace, tmp_path, monkeypatch, batch):
    app, management, a, b, rows = divided
    store = app.state.recycle
    cubes = sorted(rows[a]['cubes'])
    first, other = cubes
    assert workspace.product_root.resolve().is_relative_to(tmp_path.resolve())
    files = {f:f.read_bytes() for f in rows[a]['images'].iterdir()}
    assert len(files)==4
    if batch:
        link_cubes(workspace.database,cubes)
    selected = cubes if batch else [first]
    single = f'/api/v1/datasets/{first}/delete'
    base = '/api/v1/batch-deletions'
    clock = store.clock
    with http(app) as client:
        def preview():
            response = (client.post(base+'/preview',json=dict(cube_ids=[first])) if batch
                        else client.get(single+'/preview'))
            assert response.status_code==200
            return response.json()

        def submit(value, confirm=True, ids=None):
            payload = dict(confirm=confirm,preview_token=value['preview_token'])
            if batch:
                return client.post(base+'/delete',json=dict(payload,cube_ids=ids or selected))
            return client.post(f'/api/v1/datasets/{(ids or selected)[0]}/delete',json=payload)

        initial = preview()
        if batch:
            assert initial['cube_ids']==cubes and len(initial['linked_runs'])==1
            assert client.get(single+'/preview').json()['error']=='MULTI_CUBE_RUN'
        assert submit(initial,False).json()['error']=='DELETE_CONFIRMATION_REQUIRED'
        assert submit(initial,ids=[other]).json()['error']==('DELETE_PREVIEW_CHANGED' if batch else 'DELETE_PREVIEW_EXPIRED')
        assert submit(dict(preview_token='DEL-1')).json()['error']=='DELETE_PREVIEW_EXPIRED'
        management.select(b)
        assert submit(initial).status_code==404
        management.select(a)
        with store.coordinator.job():
            assert submit(initial).json()['error']=='DATASET_BUSY'
        with monkeypatch.context() as expired:
            expired.setattr(store,'clock',lambda:clock()+timedelta(days=1))
            assert submit(initial).json()['error']=='DELETE_PREVIEW_EXPIRED'
        product = workspace.product_root/'exports'/first
        product.mkdir(parents=True)
        (product/'synthetic.txt').write_text('temporary',encoding='utf-8')
        assert submit(initial).json()['error']=='DELETE_PREVIEW_CHANGED'
        assert app.state.dataset_registry.catalog()['total']==2 and product.is_dir()
        fresh = preview()
        assert fresh['directories']
        # Change a selected row after the second inventory, before the DB recheck.
        summary_name = '_summary_batch' if batch else '_summary'
        summarize = getattr(store,summary_name)

        def change(plan):
            with connect_database(workspace.database) as conn:
                conn.execute("UPDATE dataset_registry SET payload=payload||' ' WHERE id=?", (first,))
            return summarize(plan)

        with monkeypatch.context() as race:
            race.setattr(store,summary_name,change)
            assert submit(fresh).json()['error']=='DELETE_PREVIEW_CHANGED'
        assert product.is_dir()
        final = preview()
        result = submit(final)
        assert result.status_code==200 and result.json()['permanent']
        assert not result.json()['pending_directories'] and not product.exists()
        assert submit(final).status_code==404
        assert app.state.dataset_registry.catalog()['total']==2-len(selected)
        management.select(b)
        assert app.state.dataset_registry.catalog()['total']==2
    with connect_database(workspace.database) as conn:
        assert not conn.execute('SELECT 1 FROM deletion_pending').fetchone()
        assert not conn.execute('SELECT 1 FROM training_run').fetchone()
    with store.guard._audit_connect() as conn:
        audit = conn.execute("SELECT deletion_id,cube_id,confirmed_by FROM deletion_audit WHERE action='DELETE' "
                             "ORDER BY cube_id").fetchall()
        assert [tuple(r) for r in audit]==[(result.json()['deletion_id'],cube,'local') for cube in selected]
    assert all(f.read_bytes()==content for f,content in files.items())
