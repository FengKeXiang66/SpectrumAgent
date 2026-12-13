"""Real training/publication plus independent no-fit prediction oracles."""
from io import BytesIO
from uuid import uuid4
import csv
import joblib
import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_csv_primary_store import frozen_csv_env as csv_env,mount_frozen_csv,application,workspace,mapping,external,commit
from spectrumagent.data import DataError
from spectrumagent.experiments.classifiers import responses_for


def trained(env,tmp_path,version=2,task='classification',model='svm',upstream=False,steps=None):
    app,_,caller=env;rng=np.random.default_rng(123)
    X=rng.normal(size=(36,5))+np.arange(36)[:,None]%2*np.array([0,3,1,-2,1])
    y=np.where(np.arange(36)%2,'material-9','material-2') if task=='classification' else X[:,0]*2+X[:,1]-X[:,4]
    config=mapping(target=task);config.update(feature_columns=list('abcde'),source_column='source',grouping_basis='source',grouping_scope_id='prediction-test')
    config['axis'].update(axis_kind='feature',feature_count=5,names=list('abcde'),units=['unitless']*5)
    if task=='regression':config['target_dtype']='float64'
    text='a,b,c,d,e,y,source\n'+'\n'.join(','.join([*map(str,row),str(y[i]),'source-'+str(i//2)]) for i,row in enumerate(X))+'\n'
    data=commit(env,external(env,tmp_path,raw=text.encode(),config=config))['dataset']
    if upstream:
        p=app.state.csv_preprocessing;pc=caller.model_copy(update={'channel':'native-csv-preprocessing'})
        r=p.prepare(pc,dict(session_id=pc.session_id,client_request_id=str(uuid4()),table_id=data['id'],name='L2',steps=[dict(op='l2')]))
        data=p.commit(pc,r['operation_ref'],r['review_token'])['dataset']
    m=app.state.csv_modeling;mc=caller.model_copy(update={'channel':'native-csv-modeling'})
    parameters=dict(task=task,model=model,split_mode='holdout',grouping='source',seed=42,test_fraction=.25,
        **({'C':1.0} if model=='svm' else {'n_components':2} if model=='pls' else {'n_estimators':5}))
    if version>1:
        order=['center','standard_scale','pca'] if steps is None else steps
        parameters['training_order']=order
        if 'pca' in order:parameters[f't{order.index("pca")}_pca_n_components']=3
    if version==3:
        parameters.pop('model');parameters.pop('C',None);parameters.pop('n_components',None);parameters.pop('n_estimators',None)
        parameters.update(search_folds=2,search_preprocessing=[[dict(op='snv',params={'ddof':1})]],
            search_models=[model],search_components=[2],search_C=[1.0],search_trees=[5])
    body=dict(session_id=mc.session_id,client_request_id=str(uuid4()),table_id=data['id'],name='trusted',parameters=parameters)
    if version>1:body['configuration_version']=version
    r=m.prepare(mc,body);assert r['review_token'],r
    r=m.commit(mc,r['operation_ref'],r['review_token']);assert r['task']['status']=='succeeded',r
    artifact=m.artifacts_for(mc,r['run']['id']);saved=joblib.load(BytesIO(artifact.download(mc,r['run']['id'],'model.joblib')))
    return app.state.prediction,caller.model_copy(update={'channel':'native-prediction'}),r['run']['id'],saved,X,config


def request(worker,caller,model_id,X,config,tmp_path):
    path=tmp_path/(str(uuid4())+'.csv')
    path.write_text('a,b,c,d,e\n'+'\n'.join(','.join(map(str,row)) for row in X)+'\n',encoding='utf-8')
    descriptor=worker.models.describe(caller,model_id)
    return dict(session_id=caller.session_id,client_request_id=str(uuid4()),model_id=model_id,name='new unlabelled data',
        source=dict(kind='csv',path=str(path)),mapping=dict(feature_columns=list('abcde'),axis=config['axis'],values=config['values'],
            input_level='raw',transform_fingerprint=descriptor['raw_transform']))


def test_http_prediction_accepts_csv_model_in_named_project_and_rejects_other_resources(csv_env,tmp_path):
    from backend.database import connect_database
    from spectrumagent import projects

    app,intake,initial=csv_env
    store=projects.Projects(intake.database)
    project=store.create('Named CSV project',output_root=str(tmp_path/'named-output'))['id']
    store.select(project)
    owner=app.state.agent_sessions.create(project_id=project)['id']
    env=(app,intake,initial.model_copy(update={'project_id':project,'session_id':owner}))
    worker,caller,model,_,X,config=trained(env,tmp_path,version=3)
    sid=app.state.agent_sessions.create(project_id=project)['id']
    caller=caller.model_copy(update={'session_id':sid})
    body=request(worker,caller,model,X[:2],config,tmp_path)
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        root='/api/v1/agent/prediction'
        view=client.post(root+'/prepare',json=body)
        assert view.status_code==200,view.text
        grant=dict(session_id=sid,operation_ref=view.json()['operation_ref'],review_token=view.json()['review_token'])
        done=client.post(root+'/commit',json=grant)
        assert done.status_code==200 and done.json()['task']['status']=='succeeded',done.text
        assert len(done.json()['prediction']['preview'])==2
        with connect_database(intake.database) as db:
            table=db.execute('SELECT id FROM spectral_table WHERE project_id=? LIMIT 1',(project,)).fetchone()[0]
        for identifier in (table,str(uuid4())):
            rejected=client.post(root+'/prepare',json={**body,'model_id':identifier,'client_request_id':str(uuid4())})
            assert rejected.status_code==404,rejected.text
        other=store.create('Foreign CSV project',output_root=str(tmp_path/'foreign-output'))['id']
        store.select(other)
        foreign=app.state.agent_sessions.create(project_id=other)['id']
        rejected=client.post(root+'/prepare',json={**body,'session_id':foreign,'client_request_id':str(uuid4())})
        assert rejected.status_code==404,rejected.text


def test_saved_prediction_accepts_only_verified_pre_cap_classifiers(csv_env,tmp_path,monkeypatch):
    from spectrumagent.csv_modeling.results import Artifacts

    worker,caller,mid,saved,X,_ = trained(csv_env,tmp_path,version=1)
    read = Artifacts._read
    old_sha = '9dac7252fc0bdb6db2ac4eb31567c58e483d02a2dff8a7e5f656723094428c7b'

    def historical(self, context):
        detail = read(self,context)
        # Substitute the implementation digest after artifact verification to
        # simulate a verified archive produced before the fitting-only change.
        detail['training']['implementation_sha256']['classifiers.py'] = old_sha
        return detail

    monkeypatch.setattr(Artifacts,'_read',historical)
    with worker.models.locked(caller,mid) as loaded:
        prediction, scores = loaded.predict(X[:3],'raw')
        expected = responses_for(saved['estimator'],'svm',X[:3],np.arange(len(saved['classes'])))
        np.testing.assert_array_equal(scores, expected)
        np.testing.assert_array_equal(prediction, saved['label_encoder'].inverse_transform(expected.argmax(axis=1)))
    old_sha = 'f'*64
    with pytest.raises(DataError) as caught:
        worker.models.describe(caller,mid)
    assert caught.value.code == 'PREDICTION_IMPLEMENTATION'


@pytest.mark.parametrize('version',[1,2,3])
@pytest.mark.parametrize('task',['classification','regression'])
@pytest.mark.parametrize('model',['pls','svm','rf'])
def test_all_models_versions_unlabelled_one_row_against_original(csv_env,tmp_path,monkeypatch,version,task,model):
    worker,caller,mid,saved,X,config=trained(csv_env,tmp_path,version,task,model)
    body=request(worker,caller,mid,X[:1],config,tmp_path)
    direct=saved['pipeline'].transform(X[:1]) if version>1 else X[:1]
    if task=='classification':
        expected_scores=responses_for(saved['estimator'],'plsda' if model=='pls' else model,direct,np.arange(len(saved['classes'])))
        expected=saved['label_encoder'].inverse_transform(np.argmax(expected_scores,axis=1))
    else:expected=np.asarray(saved['estimator'].predict(direct)).reshape(-1)
    def forbidden(*args,**kwargs):raise AssertionError('prediction attempted fitting or search')
    from spectrumagent.csv_modeling.training_state import TrainingPipeline
    from spectrumagent.csv_modeling import search_engine
    monkeypatch.setattr(TrainingPipeline,'fit_transform',forbidden);monkeypatch.setattr(search_engine,'fit',forbidden)
    monkeypatch.setattr(type(saved['estimator']),'fit',forbidden)
    r=worker.prepare(caller,body);assert r['review_token'],r
    done=worker.commit(caller,r['operation_ref'],r['review_token']);assert done['task']['status']=='succeeded',done
    output=done['prediction'];row=output['preview'][0]
    assert row['sample_id']==row['batch_id']==row['row_id']==''
    if task=='classification':
        assert row['prediction']==expected[0]
        np.testing.assert_allclose([float(row['score_'+str(i)]) for i in range(len(expected_scores[0]))],expected_scores[0],rtol=1e-12,atol=1e-12)
    else:np.testing.assert_allclose(float(row['prediction']),expected[0],rtol=1e-12,atol=1e-12)
    assert output['record']['metrics'] is None
    assert worker.commit(caller,r['operation_ref'],r['review_token'])['task']['task_id']==done['task']['task_id']


def test_real_api_review_commit_report_scope_restart_and_tamper(csv_env,tmp_path):
    worker,caller,mid,saved,X,config=trained(csv_env,tmp_path)
    # Model read capability crosses chats; task read capability does not.
    app=csv_env[0];sid=app.state.agent_sessions.create(project_id=caller.project_id)['id']
    caller=caller.model_copy(update={'session_id':sid})
    body=request(worker,caller,mid,X[:2],config,tmp_path)
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        def post(action,body):
            response=client.post('/api/v1/agent/prediction/'+action,json=body)
            assert response.status_code==200,response.text
            return response.json()
        assert mid in [r['id'] for r in post('models',dict(session_id=sid))['models']]
        r=post('prepare',body);ref=r['operation_ref']
        assert post('locate',dict(session_id=sid,client_request_id=body['client_request_id']))['current']['operation_ref']==ref
        query=dict(session_id=sid,operation_ref=ref)
        r=post('review',query);done=post('commit',{**query,'review_token':r['review_token']})
        assert post('task',query)['task']==done['task']
        assert post('current',dict(session_id=sid))['current']['task']['task_id']==done['task']['task_id']
        assert len(post('history',dict(session_id=sid))['tasks'])==1
        download=client.get(f"/api/v1/agent/prediction/sessions/{sid}/runs/{done['task']['task_id']}/files/report.html")
        assert download.status_code==200 and '未提供真值'.encode() in download.content
        from spectrumagent.prediction.service import Prediction
        # Reuse persistent records, not prepare/execute, after constructing a new adapter runtime in another app.
        assert worker.resume(caller,ref)['task']['task_id']==done['task']['task_id']
        body['client_request_id']=str(uuid4());body['new_prediction_intent']=True
        draft=post('prepare',body);post('cancel-draft',dict(session_id=sid,operation_ref=draft['operation_ref'],review_token=draft['review_token']))
        with pytest.raises(DataError):worker.query(caller.model_copy(update={'session_id':csv_env[2].session_id}),ref)
    folder=worker.artifacts.folder(worker.artifacts.context(caller,done['task']['task_id']))
    (folder/'predictions.csv').write_bytes(b'changed')
    with pytest.raises(DataError,match='字节'):worker.artifacts.read(caller,done['task']['task_id'])


def test_upstream_replayed_once_and_axis_scale_rejected(csv_env,tmp_path):
    worker,caller,mid,saved,X,config=trained(csv_env,tmp_path,upstream=True)
    body=request(worker,caller,mid,X[:3],config,tmp_path)
    from spectrumagent.experiments.pipeline import SpectralPipeline
    from spectrumagent.csv_preprocessing.models import MODELS
    reference,_=SpectralPipeline._step(X[:3],MODELS['l2'](op='l2'))
    with worker.models.locked(caller,mid) as loaded:
        expected=saved['pipeline'].transform(reference)
        pred,scores=loaded.predict(X[:3],'raw')
        np.testing.assert_allclose(scores,responses_for(saved['estimator'],'svm',expected,np.arange(len(saved['classes']))))
    body['mapping']['axis']['names']=list('bacde')
    result=worker.prepare(caller,body)
    assert result['input_error']['error']=='PREDICTION_AXIS_MISMATCH'


def test_scoped_cancel_no_recompute_and_original_receipt(csv_env,tmp_path,monkeypatch):
    worker,caller,mid,_,X,config=trained(csv_env,tmp_path)
    body=request(worker,caller,mid,X[:2],config,tmp_path)
    r=worker.prepare(caller,body);ref=r['operation_ref'];calls=[]
    from spectrumagent.prediction.adapter import Loaded
    original=Loaded.predict
    def stop(loaded,*args):
        calls.append(1);worker.cancel(caller,ref);return original(loaded,*args)
    monkeypatch.setattr(Loaded,'predict',stop)
    with pytest.raises(DataError) as caught:worker.commit(caller,ref,r['review_token'])
    assert caught.value.code=='PREDICTION_CANCELLED'
    stopped=worker.resume(caller,ref)
    assert stopped['task']['status']=='failed'
    assert worker.commit(caller,ref,r['review_token'])['task']['task_id']==stopped['task']['task_id']
    assert calls==[1] and stopped['prediction'] is None


def test_new_input_scale_history_changes_and_training_grant_rejected(csv_env,tmp_path):
    worker,caller,mid,_,X,config=trained(csv_env,tmp_path)
    body=request(worker,caller,mid,X[:1],config,tmp_path)
    body['mapping']['values']={**body['mapping']['values'],'scale':100.0,'offset':0.0}
    r=worker.prepare(caller,body)
    assert r['input_error']['error']=='PREDICTION_VALUES_MISMATCH'
    worker.cancel_draft(caller,r['operation_ref'],r['draft_token'])
    body=request(worker,caller,mid,X[:1],config,tmp_path)
    r=worker.prepare(caller,body)
    with pytest.raises(DataError):worker.commit(caller,r['operation_ref'],'training-token')
    from pathlib import Path
    Path(body['source']['path']).write_text('a,b,c,d,e\n100,200,300,400,500\n',encoding='utf-8')
    with pytest.raises(DataError) as caught:worker.commit(caller,r['operation_ref'],r['review_token'])
    assert caught.value.code=='PREDICTION_INPUT_CHANGED'


def test_prediction_answer_is_proposal_accept_then_independent_authorization(csv_env,tmp_path):
    worker,caller,mid,_,X,config=trained(csv_env,tmp_path)
    body=request(worker,caller,mid,X[:1],config,tmp_path);mapping_body=body.pop('mapping')
    app=csv_env[0]
    from test_experiment_conversation import ScriptedModel,tool
    app.state.agent_llm_factory=lambda _:ScriptedModel(tool('draft.propose',dict(changes=[dict(field='mapping',action='set',value=mapping_body)])))
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        r=client.post('/api/v1/agent/prediction/prepare',json=body).json();assert r['review_token'] is None
        d=r['draft'];response=client.post('/api/v1/agent/sessions/'+caller.session_id+'/messages',json=dict(content=f"草稿 {d['draft_id']} 修订 {d['revision']}：使用已核对的五个特征原始入口映射。"))
        assert response.status_code==200 and 'event: error' not in response.text,response.text
        q=dict(session_id=caller.session_id,operation_ref=r['operation_ref'])
        pending=client.post('/api/v1/agent/prediction/review',json=q).json()
        assert pending['draft']['proposal'] and pending['review_token'] is None
        ready=client.post('/api/v1/agent/prediction/accept-answer',json={**q,'review_token':pending['draft_token']}).json()
        assert ready['review_token'],ready
        assert client.post('/api/v1/agent/prediction/history',json=dict(session_id=caller.session_id)).json()['tasks']==[]
        done=client.post('/api/v1/agent/prediction/commit',json={**q,'review_token':ready['review_token']})
        assert done.status_code==200 and done.json()['task']['status']=='succeeded',done.text


@pytest.mark.parametrize('steps',[[],['msc']])
def test_empty_or_msc_frozen_chain_and_real_restart(csv_env,tmp_path,steps):
    worker,caller,mid,saved,X,config=trained(csv_env,tmp_path,steps=steps)
    body=request(worker,caller,mid,X[:2],config,tmp_path)
    r=worker.prepare(caller,body);done=worker.commit(caller,r['operation_ref'],r['review_token'])
    direct=saved['pipeline'].transform(X[:2]);expected=responses_for(saved['estimator'],'svm',direct,np.arange(len(saved['classes'])))
    np.testing.assert_allclose([[float(row['score_'+str(i)]) for i in range(len(saved['classes']))] for row in done['prediction']['preview']],expected,rtol=1e-12,atol=1e-12)
    from spectrumagent.app import create_app
    from backend.identity import EngineIdentity
    restarted=mount_frozen_csv(create_app(worker.paths,EngineIdentity())).state.prediction
    assert restarted.current(caller)['current']['task']['task_id']==done['task']['task_id']
    assert restarted.commit(caller,r['operation_ref'],r['review_token'])['task']['task_id']==done['task']['task_id']


def test_foreign_project_changed_dependencies_and_missing_state_rejected(csv_env,tmp_path,monkeypatch):
    worker,caller,mid,_,X,config=trained(csv_env,tmp_path)
    from spectrumagent import projects
    app=csv_env[0];foreign=projects.Projects(worker.database).create('foreign model scope',output_root=str(tmp_path/'foreign'))['id']
    with projects.bind(foreign):
        sid=app.state.agent_sessions.create(project_id=foreign)['id'];other=caller.model_copy(update={'session_id':sid,'project_id':foreign})
        with pytest.raises(DataError):worker.models.describe(other,mid)
    with monkeypatch.context() as patch:
        patch.setattr(np,'__version__','changed')
        with pytest.raises(DataError) as caught:worker.models.describe(caller,mid)
        assert caught.value.code=='PREDICTION_ENVIRONMENT'
    owner=worker.models.owner(caller,mid);artifact=worker.models.modeling.artifacts_for(owner,mid)
    context=artifact.context(owner,mid);(artifact.folder(context)/'preprocessing.json').write_bytes(b'{}')
    with pytest.raises(DataError) as caught:worker.models.describe(caller,mid)
    assert caught.value.code=='CSV_MODEL_RESULT_CHANGED'
