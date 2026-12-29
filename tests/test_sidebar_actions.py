"""Small real SQLite + image checks for the local sidebar contracts."""
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from test_operator_actions import image, workspace, proposal, step, denied
from spectrumagent import projects
from test_experiment_conversation import application, patch_for, session_for, ScriptedModel, tool
from test_preprocessing_editor import client_session, offline, read, submit

from backend.database import connect_database
from spectrumagent.agent import goals
from spectrumagent.agent.tools.experiments import DraftUpdate


@pytest.fixture
def configured(workspace, tmp_path, monkeypatch):
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(workspace.root))
    manager = projects.Projects(workspace.database)
    project = manager.create('影像测试', output_root=str(tmp_path/'out'))['id']
    manager.select(project)
    return project


@pytest.fixture
def actions(configured, image):
    app, cube, version, *_ = image
    service = app.state.operator_actions
    sid = app.state.agent_sessions.create(project_id=configured)['id']
    return service, sid, service.runner.drafts.create(sid), cube, version, app


def revise(service, sid):
    with connect_database(service.database) as db:
        db.execute('BEGIN IMMEDIATE')
        project = service._scope(db, sid)
        goals.revise(db, sid, project, str(uuid4()), '仅讨论，不计算', 'message')


def test_recheck_goal_at_commit_and_each_claim(actions):
    service, sid, draft, *_ = actions
    add = service.issue(sid, proposal(actions, 'operator_add_to_plan'))
    service.fault = lambda stage: revise(service, sid) if stage == 'before_accept' else None
    denied('GOAL_CHANGED', lambda: service.submit(sid, add['action']))
    assert service.runner.drafts.get(sid) == draft
    service.fault = lambda stage: None
    for when in ('before_dispatch', 'after_dispatch', 'before_business'):
        job = service.submit(sid, service.issue(sid, proposal(actions))['action'])
        service.fault = lambda stage: revise(service, sid) if stage == when else None
        service.dispatch(job['receipt_id'])
        result = service.by_card(sid, job['card_id'])
        assert result['status'] == 'failed' and result['members'][0]['error']['error'] == 'GOAL_CHANGED'
        assert not result['members'][0]['run_id']
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM preprocess_run').fetchone()[0] == 0
    old = service.issue(sid, proposal(actions, 'operator_add_to_plan'))
    service.runner.drafts.create(sid, new_plan=True)
    denied('ACTION_STALE', lambda: service.submit(sid, old['action']))


def test_sidebar_image_chain(actions):
    service, sid, draft, cube, version, app, *_ = actions
    offline(app)
    prefix = f'/api/v1/agent/sessions/{sid}/operator-actions'
    client = TestClient(app, headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    service.start = service.dispatch  # deterministic delivery, same durable claim and numerical runner
    base = proposal(actions, 'operator_add_to_plan')
    assert read(client, sid, 'recipe', cube)['bands'] == 6
    assert client.get(f'/api/v1/agent/sessions/{sid}/operator-prompts', params={'cube_id':cube}).json()['source']==base['inputs'][0]
    denied('ACTION_REQUIREMENT_UNMET',lambda: service.issue(sid,proposal(actions,'operator_add_to_plan',
           [step('sg_smooth',dict(window=7,polyorder=2))])))
    forged = client.post(prefix+'/cards', json=dict(base, handler='secret-fields'))
    assert forged.status_code == 400 and 'secret-fields' not in forged.text
    headers={'X-Operator-Request-Id':str(uuid4())}
    issued = client.post(prefix+'/cards', json=base, headers=headers).json()
    assert client.post(prefix+'/cards', json=base, headers=headers).json()==issued
    conflict = dict(base, steps=[step('snv', {'zero_std':'nan'})])
    assert client.post(prefix+'/cards', json=conflict, headers=headers).json()['error']=='ACTION_IDEMPOTENCY_CONFLICT'
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM operator_action_card').fetchone()[0] == 1
    assert service.runner.drafts.get(sid)['revision'] == draft['revision']
    assert 'action' in issued, issued
    action = issued['action']
    other = app.state.agent_sessions.create()['id']
    denied('ACTION_CARD_MISMATCH', lambda: service.submit(other, action))
    manager = projects.Projects(service.database)
    another = manager.create('另一个项目')['id']
    with projects.bind(another):
        denied('ACTION_SCOPE_MISMATCH', lambda: service.submit(sid, action))
    clock = service.clock
    service.clock = lambda: issued['card']['expires_at_ms']
    denied('ACTION_EXPIRED', lambda: service.submit(sid, action))
    service.clock = clock
    assert client.get(prefix+'/cards/'+action['card_id']+'/receipt').status_code == 404
    result = client.post(prefix, json=action).json()
    assert result['status'] == 'succeeded' and result['task_id'] is None and not result['members']
    assert client.post(prefix, json=action).json() == result
    after = read(client, sid, 'recipe', cube)
    assert after['revision'] == result['plan_revision'] == draft['revision']+1
    assert after['steps'] == [dict(op='snv', version=1, params=dict(zero_std='zeros'))]
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM preprocess_run').fetchone()[0] == 0
    print('add', result['receipt_id'], after['revision'], after['steps'], 'runs=0')
    updated = (service, sid, service.runner.drafts.get(sid), cube, version)
    for kind, op, params in [('operator_execute_once','sg_smooth',{}), ('operator_compare_plans','sg_derivative',{'order':1})]:
        steps = [step(), step(op, dict(window=5, polyorder=2, **params))]
        body = proposal(updated, kind, steps)
        card = client.post(prefix+'/cards', json=body).json()
        submitted = client.post(prefix, json=card['action']).json()
        assert submitted['status'] == 'accepted' and submitted['task_id']
        receipt = client.get(prefix+'/cards/'+submitted['card_id']+'/receipt').json()
        assert receipt == client.get(prefix+'/tasks/'+submitted['task_id']).json()
        assert receipt['status'] == 'succeeded', receipt
        assert [m['variant_id'] for m in receipt['members']] == (['processed'] if kind.endswith('once') else ['baseline','processed'])
        print(kind, receipt['status'], [(m['variant_id'], m['run_id']) for m in receipt['members']])
        for member in receipt['members']:
            run = service.runner.get(member['run_id'])
            assert run['annotation_version_id'] == version and run['cube_id'] == cube
            report = next(a for a in run['artifacts'] if a['kind']=='report')
            facts = json.loads((service.paths.artifact_root/report['relative_path']).read_text('utf8'))
            assert facts['b01'] and len(facts['steps']) == (0 if member['variant_id']=='baseline' else 2)
    revise(service, sid)
    assert client.get(prefix+'/'+result['receipt_id']).json() == result


def test_training_button_matches_scripted_tool_and_keeps_dimensions(application, tmp_path):
    offline(application)
    client, sid = client_session(application)
    _, other = client_session(application)
    base = application.state.agent_tools.experiment_dialogue
    body, patch = patch_for(tmp_path)
    patch['model'] = dict(kind='rf', n_estimators=17, max_depth=4, random_state=31)
    for owner in (sid, other):
        base.capture(owner, '训练 "'+body['train']['paths'][0]+'" 测试 "'+body['test']['paths'][0]+'"')
        base.update(owner, DraftUpdate.model_validate(patch))
    old = base._read(sid)
    before = read(client, sid, 'classification')
    def edit(mode, value, rev, **extra):
        return submit(client, sid, dict(kind='classification', action='update', draft_id=sid, expected_revision=rev,
            change=dict(goal_version=before['goal_version'], mode=mode, value=value, **extra)))
    value = dict(op='snv', ddof=0)
    initial = before['revision']
    answer, command = edit('append', value, initial)
    assert answer['reply_status']=='replied', answer
    fresh = read(client, sid, 'classification')
    assert fresh['revision']==initial+1 and fresh['last_form_id']==command['form_id'] and fresh['last_form_ok']
    assert fresh['preflight_ready']
    model = ScriptedModel(tool('experiments.draft_update',dict(expected_revision=initial,
                        preprocessing_edits=[dict(action='append',step=value)])))
    events = list(session_for(application,other,model).message(content='保留现有步骤，在末尾追加 SNV，ddof=0'))
    assert model.requests and events[-1][0]=='done'
    record = base._read(sid)
    script = base._read(other)
    assert record['document'] == script['document'] and record['revision']==script['revision']
    assert record['sources']==old['sources'] and not base.tasks.active(sid)
    print('script and button equal', record['revision'], record['document']['preprocessing'], record['document']['model'])
    assert edit('append',value,initial)[0]['reply_status']=='needs_input'
    sg = dict(op='savgol', window=5, polyorder=2, derivative=1, delta_nm=5., mode='interp')
    assert edit('replace',dict(sg, window=11),initial+1,index=2)[0]['reply_status']=='needs_input'
    assert edit('replace',sg,initial+1,index=2)[0]['reply_status']=='replied'
    assert edit('replace',sg,initial+2,index=2)[0]['reply_status']=='replied'
    assert base._read(sid)['revision']==initial+2
    assert edit('model',dict(kind='rf',n_estimators=18,max_depth=4,random_state=31),initial+2)[0]['reply_status']=='replied'
    last = base._read(sid)
    assert last['revision']==initial+3 and last['document']['model']['max_depth']==4
    assert last['document']['preprocessing']==[patch['preprocessing'][0], sg]
    for key in ('train','test','classes','axis','additional_metrics','test_usage'):
        assert last['document'][key]==old['document'][key]
    full = dict(last['document']['model'], min_samples_leaf=1, class_weight=None)
    assert edit('model',full,initial+3)[0]['reply_status']=='replied'
    assert base._read(sid)['revision']==initial+3
    assert edit('model',dict(kind='rfr',n_estimators=100),initial+3)[0]['reply_status']=='needs_input'
    assert not base.tasks.active(sid) and not base.study.has_active(sid)
    print('verified edits and no-op',last['revision'],last['document']['model'])
