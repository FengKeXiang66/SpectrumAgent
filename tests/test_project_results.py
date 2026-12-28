"""Project result pages share persisted assistant truth without executing tasks."""
import json
from uuid import uuid4
from threading import Event

import pytest
from fastapi.testclient import TestClient
from test_experiment_tasks import application, workspace, prepared, wait_task
from test_csv_primary_store import csv_env, mount_frozen_csv, external, commit
from test_saved_prediction import trained, request as prediction_request
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.experiments.service import ExperimentModel
from test_experiment_study import grouped_draft, until
from test_experiment_inference import input_file, wait as wait_inference
from spectrumagent.experiments.inference import InferenceConfig


def client(app):
    return TestClient(app, headers={'Authorization':'Bearer '+app.state.testing_identity.token})


def current(app):
    with connect_database(app.state.experiments.paths.database) as db:
        return projects.current(db)


def train(app, path):
    path.mkdir()
    base, sid = prepared(app, path)
    task = base.tasks.submit(sid, '确认执行', 'turn')
    done = wait_task(base.tasks, sid, task['task_id'])
    assert done['status']=='succeeded', done
    return sid, done['experiment_id']


def test_activity_identifies_a_single_task_beyond_page_and_lists_each_live_status():
    from spectrumagent.project_results import ProjectResults
    from types import SimpleNamespace
    rows = [dict(kind='experiment', category='training', status='succeeded', id=str(i)) for i in range(50)]
    rows.append(dict(kind='experiment_task', category='training', status='registered', id='later'))
    service = SimpleNamespace(items=lambda _: rows)
    page = ProjectResults.listing(service, 'p', limit=50)
    assert page['single_active'] == dict(kind='experiment_task', id='later')
    assert page['model_count'] == 50 and len(page['items']) == 50
    rows.extend(dict(rows[-1], status=s, id=s) for s in ('queued','running'))
    page = ProjectResults.listing(service, 'p', status='registered')
    assert page['single_active'] is None and page['active_statuses'] == dict(queued=1, registered=1, running=1)
    assert [item['id'] for item in page['items']] == ['later']


def test_empty_project_listing_never_creates_a_chat_or_executes(application, monkeypatch):
    app=application; project=current(app)
    def forbidden(*_args,**_kwargs):raise AssertionError('Result browsing attempted execution')
    monkeypatch.setattr(app.state.experiments,'run',forbidden)
    with connect_database(app.state.experiments.paths.database) as db:
        before=db.execute('SELECT COUNT(*) FROM agent_session').fetchone()[0]
    c=client(app); root=f'/api/v1/agent/projects/{project}/results'
    with TestClient(app) as anonymous:
        assert anonymous.get(root).status_code==401
    response=c.get(root);assert response.status_code==200,response.text
    assert response.json()['counts']==dict(total=0,succeeded=0,active=0,attention=0)
    assert response.json()['items']==[]
    with connect_database(app.state.experiments.paths.database) as db:
        assert db.execute('SELECT COUNT(*) FROM agent_session').fetchone()[0]==before
    assert c.get(root+'?extra=x').status_code==400
    assert c.get(root+'?limit=51').status_code==400


def test_project_lists_both_chats_and_preserves_results_of_removed_chat(application,tmp_path,monkeypatch):
    app=application;project=current(app)
    a,first=train(app,tmp_path/'first');b,second=train(app,tmp_path/'second')
    with connect_database(app.state.experiments.paths.database) as db:
        db.execute("UPDATE agent_session SET title='first chat' WHERE id=?",(a,))
        db.execute("UPDATE agent_session SET title='second chat' WHERE id=?",(b,))
        db.execute('INSERT INTO agent_session_archive VALUES (?,?)',(a,'2026-12-11T00:00:00Z'))
    def forbidden(*_args,**_kwargs):raise AssertionError('Archive browsing attempted fitting')
    monkeypatch.setattr(ExperimentModel,'fit',forbidden)
    c=client(app);root=f'/api/v1/agent/projects/{project}/results'
    page=c.get(root).json()
    assert page['total']==2 and {r['id'] for r in page['items']}=={first,second}
    assert page['categories']=={'training':2}
    archived=next(r for r in page['items'] if r['id']==first)
    assert archived['session_id']==a and archived['session_archived']
    assert c.get(root+'?limit=1&offset=1').json()['total']==2
    assert c.get(root+'?search=second%20chat').json()['total']==1
    assert c.get(root+'?category=inference').json()['total']==0
    summary=c.get(root+f'/experiment/{first}')
    assert summary.status_code==200,summary.text
    assert summary.json()['data']['experiment_id']==first
    assert c.get(root+f'/experiment/{first}/plots/test_input.png').json()['png_base64']
    assert c.get(root+f'/experiment/{first}/plots/model.joblib').status_code==400


def test_project_switch_and_cross_project_result_ids_are_rejected(application,tmp_path):
    app=application;project=current(app);_,identifier=train(app,tmp_path/'trained')
    store=projects.Projects(app.state.experiments.paths.database)
    other=store.create('other project')['id']
    c=client(app)
    assert c.get(f'/api/v1/agent/projects/{other}/results').status_code==404
    store.select(other)
    assert c.get(f'/api/v1/agent/projects/{project}/results').status_code==404
    root=f'/api/v1/agent/projects/{other}/results'
    assert c.get(root).json()['items']==[]
    assert c.get(root+f'/experiment/{identifier}').status_code==404
    assert c.get(root+f'/experiment/{identifier}/plots/test_input.png').status_code==404


def test_broken_archive_stays_listed_but_verified_detail_fails(application,tmp_path):
    app=application;project=current(app);_,identifier=train(app,tmp_path/'trained')
    folder=app.state.experiments.folder(identifier)
    (folder/'metrics.json').write_text('{}','utf-8')
    c=client(app);root=f'/api/v1/agent/projects/{project}/results'
    page=c.get(root);assert page.status_code==200
    assert page.json()['total']==1
    result=c.get(root+f'/experiment/{identifier}')
    assert result.status_code in (400,409)


def test_running_task_becomes_one_result_and_original_task_reference_still_opens(application,tmp_path,monkeypatch):
    app=application;project=current(app);entered,release=Event(),Event()
    base,sid=prepared(app,tmp_path)
    original=ExperimentModel.fit
    def held(self,*args,**kwargs):
        entered.set();assert release.wait(15)
        return original(self,*args,**kwargs)
    monkeypatch.setattr(ExperimentModel,'fit',held)
    task=base.tasks.submit(sid,'确认执行','turn')
    c=client(app);root=f'/api/v1/agent/projects/{project}/results'
    try:
        assert entered.wait(5)
        page=c.get(root).json()
        assert page['total']==1 and page['counts']['active']==1
        overview=c.get('/api/v1/agent/projects/overview').json()
        card=next(p for p in overview['projects'] if p['id']==project)
        assert card['active_count']==1 and card['model_count']==0
    finally:
        release.set()
    done=wait_task(base.tasks,sid,task['task_id']);assert done['status']=='succeeded'
    page=c.get(root).json();assert page['total']==1 and page['counts']['succeeded']==1
    old=c.get(root+f'/experiment_task/{task["task_id"]}')
    assert old.status_code==200,old.text
    assert old.json()['data']['experiment_id']==done['experiment_id']


def test_overview_summarizes_each_project_without_switching_or_exposing_details(application,tmp_path,monkeypatch):
    app=application;first=current(app)
    train(app,tmp_path/'first')
    store=projects.Projects(app.state.experiments.paths.database)
    second=store.create('second project')['id'];store.select(second)
    train(app,tmp_path/'second')
    empty=store.create('empty project')['id']
    store.select(first)
    with connect_database(app.state.experiments.paths.database) as db:
        before=db.execute('SELECT COUNT(*) FROM agent_session').fetchone()[0]
    def forbidden(*_args,**_kwargs):raise AssertionError('Overview attempted fitting')
    monkeypatch.setattr(ExperimentModel,'fit',forbidden)
    c=client(app);url='/api/v1/agent/projects/overview'
    with TestClient(app) as anonymous:
        assert anonymous.get(url).status_code==401
    response=c.get(url);assert response.status_code==200,response.text
    overview=response.json();cards={p['id']:p for p in overview['projects']}
    assert overview['current_project_id']==first and current(app)==first
    assert cards[first]['model_count']==1 and cards[second]['model_count']==1
    assert cards[empty]['model_count']==0 and cards[empty]['active_count']==0
    assert all(p['updated_at'] and p['error'] is None for p in cards.values())
    assert all('items' not in p and 'session_id' not in p for p in cards.values())
    assert c.get(url+'?project_id='+second).status_code==400
    assert c.get(f'/api/v1/agent/projects/{second}/results').status_code==404
    with connect_database(app.state.experiments.paths.database) as db:
        assert db.execute('SELECT COUNT(*) FROM agent_session').fetchone()[0]==before


def test_study_and_saved_model_inference_are_project_results(application,tmp_path):
    app=application;project=current(app)
    base,sid,_,_=grouped_draft(app,tmp_path)
    _,view=base.study.prepare_structured(sid,str(uuid4()),dict(folds=2,profiles=['raw'],normalizations=['none'],
        components_min=1,components_max=1),structured=True)
    study=base.study.submit_action(sid,str(uuid4()),view['study_preview_id'])
    state=until(base.study,sid,study['study_id']);assert state['status']=='succeeded',state
    # Start an ordinary saved-model inference in another chat of the same project.
    other,model=train(app,tmp_path/'model')
    source,_,_=input_file(tmp_path)
    inference=base.inference.service
    config=InferenceConfig.model_validate(dict(model_id=model,input=dict(kind='npz',paths=[str(source)],spectra_key='X',
        wavelengths_key='wavelengths_nm',input_stage='spectra',neighborhood=1,evaluation_unit='spectrum')))
    from spectrumagent.data import DataError
    with pytest.raises(DataError) as denied:
        inference.submit(other,config,inference.inspect(config))
    assert denied.value.code == 'INFERENCE_CONFIRMATION_REQUIRED'
    from test_model_planning import stream, ScriptedModel
    model_stub = ScriptedModel()
    events = list(stream(app, other, {'ui_action':dict(kind='inference_from_files',model_id=model,paths=[str(source)])},
                         model_stub, str(uuid4())))
    assert not model_stub.requests
    card = next(json.loads(data['result_summary']['inference_card_json']) for kind,data in events
                if kind=='step' and data['tool']=='experiments.inference_presentation')
    assert card['ready'] and not base.inference.read(other)['run_id']
    assert base.inference.config(other) == config and str(source) not in json.dumps(events)
    run=base.inference.confirm_action(other,str(uuid4()),revision=card['revision'],review_token=card['review_token'])['inference_run_id']
    assert wait_inference(inference,model,run)['status']=='succeeded'
    c=client(app);root=f'/api/v1/agent/projects/{project}/results'
    page=c.get(root);assert page.status_code==200,page.text
    assert page.json()['categories']==dict(study=1,training=1,inference=1)
    result=c.get(root+f'/study/{study["study_id"]}');assert result.status_code==200,result.text
    assert result.json()['data']['candidates']
    result=c.get(root+f'/inference/{run}');assert result.status_code==200,result.text
    assert result.json()['item']['session_id']==other and result.json()['data']['files']


def test_retired_csv_runs_stay_on_disk_but_are_unavailable_after_restart(csv_env,tmp_path):
    from spectrumagent.app import create_app
    app,intake,caller=csv_env
    mount_frozen_csv(app)
    worker,predict_caller,model,saved,X,config=trained(csv_env,tmp_path,version=3)
    body=prediction_request(worker,predict_caller,model,X[:2],config,tmp_path)
    view=worker.prepare(predict_caller,body)
    done=worker.commit(predict_caller,view['operation_ref'],view['review_token'])
    assert done['task']['status']=='succeeded',done
    prediction=done['prediction']['record']['id']
    root_dir=tmp_path/'chosen'/caller.project_id
    files=[root_dir/'spectra'/'runs'/model/'model.joblib',root_dir/'predictions'/prediction/'predictions.csv']
    originals=[path.read_bytes() for path in files]
    # Leave a second, unfinished review in the original session before upgrading.
    again=prediction_request(worker,predict_caller,model,X[2:4],config,tmp_path)
    again['new_prediction_intent']=True
    old=worker.prepare(predict_caller,again)
    sid=caller.session_id
    assert app.state.agent_tools.clarification_drafts.active(caller.project_id,sid).provider_id=='model.prediction'
    identity=app.state.testing_identity
    current_app=create_app(intake.paths,identity)
    current_app.state.testing_identity=identity
    c=client(current_app)
    root=f'/api/v1/agent/projects/{caller.project_id}/results'
    page=c.get(root)
    assert page.status_code==200 and page.json()['items']==[]
    assert c.get('/api/v1/agent/spectral-tables').json()['runs']==[]
    for kind,identifier in [('csv_model',model),('prediction',prediction),('preprocessing',model)]:
        assert c.get(root+f'/{kind}/{identifier}').status_code in (400,404,422)
    session=c.get(f'/api/v1/agent/sessions/{sid}')
    assert session.status_code==200 and 'configuration_draft' not in session.json()
    assert current_app.state.agent_tools.clarification_drafts.active(caller.project_id,sid) is None
    fresh=(current_app,current_app.state.csv_intake,caller)
    assert commit(fresh,external(fresh,tmp_path))['dataset']['id']
    with connect_database(intake.database) as db:
        assert db.execute('SELECT 1 FROM spectral_table_run WHERE id=?',(model,)).fetchone()
        assert db.execute('SELECT 1 FROM configuration_draft WHERE id=?',(old['draft']['draft_id'],)).fetchone()
    assert [path.read_bytes() for path in files]==originals


def test_only_unified_csv_entry_points_are_registered(application):
    app=application
    paths=app.openapi()['paths']
    c=client(app)
    for service in ('csv_preprocessing', 'csv_modeling', 'prediction'):
        assert not hasattr(app.state, service)
        prefix='/api/v1/agent/'+service.replace('_','-')+'/'
        assert not any(path.startswith(prefix) for path in paths)
        assert c.post(prefix+'prepare',json={}).status_code==404
    for action in ('preprocess','train','predict'):
        path='/api/v1/agent/spectral-tables/'+action
        assert path not in paths and c.post(path,json={}).status_code==404
    for action in ('probe-preview','import','read','commit'):
        assert '/api/v1/agent/spectral-tables/'+action in paths
    assert '/api/v1/agent/extractions/prepare' in paths
