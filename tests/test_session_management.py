"""S01 session management keeps audit records and shared numerical artifacts."""
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
import numpy as np
import pytest

from backend.database import connect_database
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.tools.inference import InferenceUpdate
from test_experiment_conversation import application, workspace
from test_experiment_inference import train, wait
from test_experiment_study import envi_scene


URL = '/api/v1/agent/sessions'


def authorize(client, app):
    client.headers['Authorization'] = 'Bearer '+app.state.testing_identity.token


def test_sessions_order_title_and_cursor(application):
    database = application.state.experiments.paths.database
    store = AgentStore(database)
    old, remote, other, pending, newest = [store.create_session()['id'] for _ in range(5)]
    with connect_database(database) as db:
        db.execute("UPDATE agent_session SET updated_at='2025-01-01T00:00:00+00:00'")
        db.execute("UPDATE agent_session SET updated_at='2025-01-02T00:00:00+00:00' WHERE id=?", (newest,))
    request_log = SessionHistory(application.state.agent_sessions)
    request,_ = request_log.start(remote,{'content':'本机会话操作'})
    request_log.append(remote,'user',{'content':'本机会话操作'},request,request+':input')
    request_log.finish(remote,request,'completed',True)
    assert application.state.agent_sessions.list()['sessions'][0]['id']==remote
    with connect_database(database) as db:
        db.execute("UPDATE agent_session SET updated_at='2025-01-01T00:00:00+00:00' WHERE id=?", (remote,))
    text = '   旧会话第一句\n继续\t观察    光谱  ' + '长'*45
    store.new_round(old,text,[],status='done')
    store.new_round(pending,'需要核对的操作',[],status='plan_check')
    with TestClient(application) as client:
        authorize(client,application)
        collected, cursor = [], None
        while True:
            params = {'kind':'global','limit':2}
            if cursor:
                params['cursor'] = cursor
            response = client.get(URL,params=params)
            assert response.status_code==200,response.text
            page = response.json()
            collected.extend(page['sessions'])
            cursor = page['next_cursor']
            if not cursor:
                break
        assert [row['id'] for row in collected]==[pending,old,newest,*sorted((other,remote),reverse=True)]
        by_id = {row['id']:row for row in collected}
        assert by_id[old]['title']==' '.join(text.split())[:40]
        assert store.rounds(old)[0]['user_message']==text
        assert by_id[pending]['pending'] is True and by_id[other]['pending'] is False
        assert by_id[remote]['history_watermark']==1 and by_id[remote]['request']['status']=='completed'
        assert all(set(row)=={'id','title','created_at','updated_at','pending','request','history_watermark','project_id'} for row in collected)


@pytest.mark.parametrize('kind',['training','study','inference'])
def test_archive_rejects_active_numerical_task_for_its_owner(application,kind):
    store = AgentStore(application.state.experiments.paths.database)
    owner, other = [store.create_session()['id'] for _ in range(2)]
    dialogue = application.state.agent_tools.experiment_dialogue
    identifier = str(uuid4())
    if kind=='training':
        table, key = dialogue.tasks.rows, identifier
        table[key] = {'task_id':identifier,'session_id':owner,'status':'queued'}
    elif kind=='study':
        table, key = dialogue.study.active, identifier
        table[key] = (owner,Event())
    else:
        table, key = dialogue.inference.service.active, (str(uuid4()),identifier)
        table[key] = (owner,Event())
    try:
        with TestClient(application) as client:
            authorize(client,application)
            assert client.post(f'{URL}/{other}/archive').status_code==200
            response = client.post(f'{URL}/{owner}/archive')
            assert response.status_code==409 and response.json()['error']=='SESSION_BUSY'
            assert client.get(f'{URL}/{owner}').status_code==200
            if kind=='training':
                table[key]['status']='running'
                assert client.post(f'{URL}/{owner}/archive').status_code==409
                table[key]['status']='succeeded'
            else:
                table.pop(key)
            assert client.post(f'{URL}/{owner}/archive').status_code==200
    finally:
        table.pop(key,None)


def test_soft_archive_preserves_audit_model_and_inference_report(application,tmp_path):
    from spectrumagent.data import DataError

    model, inference = train(application,tmp_path,image=True)
    store = AgentStore(inference.database)
    owner, other = [store.create_session()['id'] for _ in range(2)]
    header = tmp_path/'scene.hdr'
    envi_scene(header,np.arange(1100,1145,5))
    inference.prepare_files(owner, model, [str(header)])
    inference.update(owner, InferenceUpdate(expected_revision=inference.read(owner)['revision'], input={
        'kind':'envi','foreground':{'mode':'none'},'wavelength_unit':'nm','mapping_window_nm':5.,
        'nearest_tolerance_nm':5.,'quality':{'min_mean':0.,'min_std':0.,'max_zero_fraction':1.,'saturation':None},
    }))
    review = inference.presented(owner, str(uuid4()))
    assert review['can_run']
    config = inference.config(owner)
    with pytest.raises(DataError) as blocked:
        inference.service.submit(owner, config, inference.service.inspect(config))
    assert blocked.value.code == 'INFERENCE_CONFIRMATION_REQUIRED'
    card = review['presentation']
    accepted = inference.confirm_action(owner, str(uuid4()), revision=card['revision'],
                                        review_token=card['review_token'])
    run = accepted['inference_run_id']
    assert wait(inference.service,model,run)['status']=='succeeded'
    report = inference.service.folder(model,run)/'report.html'
    model_file = application.state.experiments.artifact(model,'model.joblib')
    before = model_file.read_bytes(),report.read_bytes()
    store.new_round(owner,'原始会话审计内容',[],status='done')
    log = SessionHistory(application.state.agent_sessions)
    request,_ = log.start(owner,{'content':'待结束的请求'})
    log.append(owner,'user',{'content':'待结束的请求'},request,request+':input')

    with TestClient(application) as client:
        authorize(client,application)
        assert client.post(f'{URL}/{owner}/archive').status_code==409
        log.finish(owner,request,'completed',True)
        assert client.post(f'{URL}/{owner}/archive').json()=={'session_id':owner,'archived':True}
        archived = client.get(f'{URL}/{owner}')
        assert archived.status_code==404 and archived.json()['error']=='SESSION_ARCHIVED'
        assert [row['id'] for row in client.get(URL).json()['sessions']]==[other]
        history = f'{URL}/{other}/experiment-history/{model}'
        assert client.get(history+'/result').status_code==200
        assert client.post(history+f'/inferences/{run}/report').json()=={'ready':True}

    with connect_database(inference.database) as db:
        for table,field in (('agent_session','id'),('agent_round','session_id'),('agent_session_request','session_id'),
                            ('agent_session_event','session_id'),('agent_session_archive','session_id')):
            assert db.execute(f'SELECT COUNT(*) FROM {table} WHERE {field}=?',(owner,)).fetchone()[0]==1
    assert before==(model_file.read_bytes(),report.read_bytes())


def test_snapshot_uses_only_sqlite_and_tracks_live_tasks(application, tmp_path, monkeypatch):
    from pathlib import Path
    import json
    from spectrumagent import projects
    from spectrumagent.data import DataError
    from spectrumagent.experiments.session_state import record_task, snapshot

    base = application.state.agent_tools.experiment_dialogue
    db_path = base.database
    sid = AgentStore(db_path).create_session()['id']
    project = projects.session_project(db_path, sid)
    other = projects.Projects(db_path).create('其他会话')['id']
    with pytest.raises(DataError) as blocked:
        snapshot(db_path, sid, project_id=other)
    assert blocked.value.status_code == 404

    def read():
        with monkeypatch.context() as m:
            for method in ('glob','rglob','read_text','read_bytes'):
                m.setattr(Path, method, lambda *args, **kwargs: pytest.fail('snapshot read a file'))
            state = snapshot(db_path, sid, project_id=project)
        assert 'secret' not in str(state) and str(tmp_path) not in str(state)
        return state

    task, study, experiment, run = [str(uuid4()) for _ in range(4)]
    with projects.bind(project), connect_database(db_path) as db:
        projects.register(db, 'study', study)
        projects.register(db, 'experiment', experiment)
        db.execute('INSERT INTO experiment_dialogue(session_id,document_json,revision) VALUES(?,?,1)',
                   (sid, json.dumps({'train':{'kind':'npz','paths':[str(tmp_path)]}, 'notes':'secret'})))
        db.execute('INSERT INTO experiment_task VALUES (?,?,1,?,?)', (task,sid,'queued','{}'))
    assert read()['stage'] == 'training_running'
    with connect_database(db_path) as db:
        db.execute("UPDATE experiment_task SET status='cancelled' WHERE task_id=?", (task,))
        record_task(db, dict(study_id=study,session_id=sid,status='running',started_at=1,revision=1,candidate_count=42))
    assert read()['stage'] == 'study_running' and read()['study']['candidate_count'] == 42
    with connect_database(db_path) as db:
        record_task(db, dict(study_id=study,session_id=sid,status='cancelled',started_at=1,revision=1))
        base.set_focus(db, sid, 'inference', experiment, run)
        # Simulate the worker's claimed row. Recovery must not create a live task.
        db.execute("""INSERT INTO experiment_inference_task
            (run_id,session_id,model_id,status,project_id,revision,started_at,state_json)
            VALUES (?,?,?,'running',?,1,2,'{}')""", (run,sid,experiment,project))
    assert read()['stage'] == 'inference_running'
    with connect_database(db_path) as db:
        assert record_task(db, dict(owner_session_id=sid, model_id=experiment, run_id=run,
                                    status='succeeded', started_at=2)) == 0
        assert db.execute("UPDATE experiment_inference_task SET status='succeeded' WHERE run_id=? AND status='running'",
                          (run,)).rowcount == 1
    assert read()['stage'] == 'inference_completed'
    retained = read()['training_draft']
    assert retained['active'] and retained['run_status'] == 'idle' and not retained['ready']
    assert retained['review_token'] is None
    # Editing creates a new revision. The cancelled task no longer controls the guide.
    with connect_database(db_path) as db:
        db.execute("UPDATE experiment_dialogue SET revision=revision+1 WHERE session_id=?", (sid,))
    edited = read()
    assert edited['stage'] == 'training_draft_incomplete'
    assert edited['inference']['run_id'] == run and edited['inference']['run_status'] == 'succeeded'
    with connect_database(db_path) as db:
        db.execute("UPDATE project_resource SET project_id=? WHERE resource_id=?", (other,experiment))
    assert read()['latest_experiment_id'] is None and read()['inference'] is None


def test_request_owner_recovery_with_live_peer(application, monkeypatch):
    from spectrumagent import execution_owner
    from spectrumagent.data import DataError

    service = application.state.agent_sessions
    history = SessionHistory(service)
    store = AgentStore(service.database)
    monkeypatch.setattr(service, 'exclusive_startup', False)
    dead = {'100:lost'}
    monkeypatch.setattr(execution_owner, 'may_be_active', lambda owner: owner not in dead)
    def detached(owner):
        sid = store.create_session()['id']
        origin = SessionHistory(service)
        if owner != 'current':
            origin.boot_id = str(uuid4())
            if owner is not None:
                with connect_database(service.database) as db:
                    db.execute('INSERT INTO engine_instance VALUES (?,?)', (origin.boot_id,owner))
        rid, _ = origin.start(sid, {'content':'读取数据'})
        origin.append(sid, 'user', {'content':'读取数据'}, rid, rid+':input')
        store.new_round(sid, '读取数据', [], turn_id=rid)
        return sid, rid
    stale = detached('100:lost')
    live = detached('200:live')
    unknown = detached(None)
    current = detached('current')
    history.startup()
    history.startup()
    assert history.request_state(*stale)['status']=='interrupted'
    assert history.request_state(*stale)['events_complete']==0
    assert history.page(stale[0])['watermark']==1
    for item in (live,unknown,current):
        assert history.request_state(*item)['status']=='running'
    with connect_database(service.database) as db:
        for sid, _ in (stale,live,unknown,current):
            assert db.execute('SELECT status FROM agent_round WHERE session_id=?',(sid,)).fetchone()[0] == (
                'error' if sid==stale[0] else 'running')
    with TestClient(application) as client:
        authorize(client, application)
        detail = client.get(f'{URL}/{live[0]}').json()['request']
        listing = client.get(URL).json()['sessions']
        assert detail['created_at'] and detail == next(row['request'] for row in listing if row['id']==live[0])
        assert client.get(f'{URL}/{stale[0]}').json()['request']['status']=='interrupted'
    with pytest.raises(DataError) as exc:
        history.cancel(*live)
    assert exc.value.code == 'REQUEST_NOT_CANCELABLE'
    dead.add('200:live')
    assert history.cancel(*live)['status']=='interrupted'
    assert history.cancel(*live)['status']=='interrupted'
    assert history.start(stale[0], {'content':'新消息'})[1] is None
    assert store.new_round(stale[0], '新消息', [])['status']=='running'
