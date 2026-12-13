"""Real CSV search, frozen holdout, scoped authorization and immutable artifacts."""
from uuid import uuid4
from dataclasses import replace
from io import BytesIO
import joblib
import numpy as np
import pytest
from spectrumagent.data import DataError
from spectrumagent.csv_store.store import json_value
from spectrumagent.clarification.schema import Scope
from fastapi.testclient import TestClient
from test_experiment_conversation import ScriptedModel,tool
from test_csv_primary_store import frozen_csv_env as csv_env,application,workspace,mapping,external,commit

def setup(csv_env,tmp_path,task='classification'):
    app,_,caller=csv_env
    rng=np.random.default_rng(42);lines=['a,b,c,d,e,y,source']
    for group in range(12):
        for label in range(2):
            row=rng.normal(size=5)+label*np.array([1.,2.,0.,-1.,2.])
            y=str(label) if task=='classification' else str(float(row[0]+row[1]*2))
            lines.append(','.join([*(str(float(v)) for v in row),y,f'group-{group}']))
    config=mapping(target=task);config.update(feature_columns=['a','b','c','d','e'],source_column='source',grouping_basis='source',grouping_scope_id='synthetic-search')
    config['axis']['feature_count']=5
    if task=='regression':config['target_dtype']='float64'
    dataset=commit(csv_env,external(csv_env,tmp_path,raw=('\n'.join(lines)+'\n').encode(),config=config))['dataset']
    caller=caller.model_copy(update={'channel':'native-csv-modeling'})
    parameters=dict(task=task,split_mode='holdout',grouping='source',seed=42,test_fraction=0.25,training_order=['standard_scale'],
        search_folds=3,search_preprocessing=[[],[dict(op='snv',params={})]],search_models=['pls','svm','rf'],search_components=[1,2],search_C=[1.0],search_trees=[5])
    body=dict(configuration_version=3,session_id=caller.session_id,client_request_id=str(uuid4()),table_id=dataset['id'],name='CSV search',parameters=parameters)
    return app.state.csv_modeling,caller,body

@pytest.mark.parametrize('task',['classification','regression'])
def test_joint_search_is_train_fold_only_and_saves_replayable_winner(csv_env,tmp_path,task):
    service,caller,body=setup(csv_env,tmp_path,task)
    prepared=service.prepare(caller,body)
    assert prepared['review_token'],prepared
    ref=prepared['operation_ref']
    completed=service.commit(caller,ref,prepared['review_token'])
    assert completed['task']['status']=='succeeded',completed
    result=service.artifacts_for(caller,completed['run']['id']).read(caller,completed['run']['id'])
    report=result['search'];plan=result['split']
    assert len(report['candidates'])==8
    assert report['selection_scope']=='outer_training_folds_only'
    assert report['test_used_for_selection'] is False
    assert report['test_row_ids']==plan['test_row_ids']
    all_validation=[]
    for fold in report['folds']:
        assert not (set(fold['train_row_ids'])|set(fold['validation_row_ids']))&set(plan['test_row_ids'])
        assert not set(fold['train_row_ids'])&set(fold['validation_row_ids'])
        assert set(fold['train_row_ids'])|set(fold['validation_row_ids'])==set(plan['train_row_ids'])
        all_validation+=fold['validation_row_ids']
    assert sorted(all_validation)==sorted(plan['train_row_ids'])
    files=service.artifacts_for(caller,completed['run']['id'])
    frozen=joblib.load(BytesIO(files.download(caller,completed['run']['id'],'model.joblib')))
    assert frozen['protocol']=='csv-model/3'
    assert frozen['stateless_preprocessing']==report['selected_preprocessing']
    original=service.search.store.read(body['table_id'],cache=False)
    from spectrumagent.csv_modeling.search_engine import transform
    from spectrumagent.csv_modeling.training_state import restore
    changed,_=transform(original,report['selected_preprocessing'],np.arange(len(original.X)))
    state=json_value(files.download(caller,completed['run']['id'],'preprocessing.json'))
    np.testing.assert_allclose(frozen['pipeline'].transform(original.X),restore(state).transform(changed))
    assert result['record']['search']['best']==report['best']
    assert service.commit(caller,ref,prepared['review_token'])['task']['task_id']==completed['task']['task_id']
    assert service.current(caller)['current']['run']['id']==completed['run']['id']

def test_search_review_checks_capacity_and_does_not_train(csv_env,tmp_path,monkeypatch):
    service,caller,body=setup(csv_env,tmp_path)
    body['parameters']['search_folds']=100
    prepared=service.prepare(caller,body)
    assert prepared['review_token'] is None
    assert prepared['input_error']['error']=='CSV_SEARCH_CAPACITY'

def test_search_invalid_candidate_is_reported_and_good_candidates_continue(csv_env,tmp_path):
    service,caller,body=setup(csv_env,tmp_path)
    body['parameters']['search_models']=['pls']
    body['parameters']['search_components']=[1,200]
    prepared=service.prepare(caller,body)
    completed=service.commit(caller,prepared['operation_ref'],prepared['review_token'])
    assert completed['task']['status']=='succeeded',completed
    result=service.artifacts_for(caller,completed['run']['id']).read(caller,completed['run']['id'])
    assert any(c['error'] for c in result['search']['candidates'])
    assert result['search']['candidates'][result['search']['best']]['error'] is None

def test_changing_only_holdout_features_and_labels_cannot_change_selection(csv_env,tmp_path):
    service,caller,body=setup(csv_env,tmp_path)
    body['parameters'].update(search_models=['rf'],search_trees=[5])
    prepared=service.prepare(caller,body)
    document=service.search.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=prepared['draft']['draft_id']))
    values={f['field']:document.parameters[f['field']].value for f in prepared['draft']['fields']}
    data=service.search.store.read(body['table_id'],cache=False)
    from spectrumagent.csv_modeling.search_engine import fit
    from spectrumagent.csv_modeling.search_split import validate
    _,test=validate(data,values,values['frozen_split'])
    context={'task_id':str(uuid4())}
    before=fit(data,values,context)[0]
    X=data.X.copy();X[test]=X[test]+1000
    y=list(data.table.y)
    for i in test:y[i]='1' if y[i]=='0' else '0'
    after=fit(replace(data,X=X,table=replace(data.table,y=tuple(y))),values,context)[0]
    a,b=json_value(before['search.json']),json_value(after['search.json'])
    assert a==b
    assert json_value(before['evaluation.json'])!=json_value(after['evaluation.json'])

def test_search_answers_remain_proposals_until_accepted_and_stale_grants_fail(csv_env,tmp_path):
    service,caller,body=setup(csv_env,tmp_path)
    prepared=service.prepare(caller,body);draft=prepared['draft']
    app=csv_env[0]
    app.state.agent_llm_factory=lambda _:ScriptedModel(tool('draft.propose',dict(changes=[dict(field='search_components',action='set',value=[1,3])])))
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        response=client.post('/api/v1/agent/sessions/'+caller.session_id+'/messages',json=dict(
            content=f"草稿 {draft['draft_id']} 修订 {draft['revision']}：PLS 候选改成1和3。"))
        assert response.status_code==200 and 'event: error' not in response.text,response.text
    pending=service.review(caller,prepared['operation_ref'])
    assert pending['review_token'] is None
    assert pending['draft']['proposal']
    with pytest.raises(DataError):service.commit(caller,prepared['operation_ref'],prepared['review_token'])
    ready=service.accept_answer(caller,pending['operation_ref'],pending['draft_token'],adopt_suggestions=True)
    assert ready['review_token'] and ready['draft']['status']=='ready'
    assert next(f['value'] for f in ready['draft']['fields'] if f['field']=='search_components')==[1,3]

def test_preprocessing_only_search_keeps_a_single_declared_model(csv_env,tmp_path):
    service,caller,body=setup(csv_env,tmp_path)
    body['parameters'].update(search_model_mode='manual',search_models=['pls'],search_components=[1])
    prepared=service.prepare(caller,body)
    assert prepared['draft']['search_summary']['candidate_count']==2
    result=service.commit(caller,prepared['operation_ref'],prepared['review_token'])
    assert result['task']['status']=='succeeded'
    report=service.artifacts_for(caller,result['run']['id']).read(caller,result['run']['id'])['search']
    assert all(r['model_parameters']==dict(model='pls',n_components=1) for r in report['candidates'])

def test_native_api_dispatches_search_version_and_downloads_its_report(csv_env,tmp_path):
    service,caller,body=setup(csv_env,tmp_path)
    body['parameters'].update(search_models=['pls'],search_components=[1],search_preprocessing=[[]])
    with TestClient(csv_env[0]) as client:
        client.headers['Authorization']='Bearer '+csv_env[0].state.testing_identity.token
        prepared=client.post('/api/v1/agent/csv-modeling/prepare',json=body)
        assert prepared.status_code==200,prepared.text
        r=prepared.json();assert r['draft']['configuration_version']==3
        assert r['draft']['search_summary']['candidate_count']==1
        completed=client.post('/api/v1/agent/csv-modeling/commit',json=dict(session_id=caller.session_id,operation_ref=r['operation_ref'],review_token=r['review_token']))
        assert completed.status_code==200,completed.text
        run=completed.json()['run']['id']
        report=client.get(f'/api/v1/agent/csv-modeling/sessions/{caller.session_id}/runs/{run}/files/search.json')
        assert report.status_code==200 and report.json()['protocol']=='csv-search/1'
        other=client.get(f'/api/v1/agent/csv-modeling/sessions/{uuid4()}/runs/{run}/files/search.json')
        assert other.status_code!=200

def test_no_successful_candidate_does_not_train_or_publish_a_fallback(csv_env,tmp_path):
    service,caller,body=setup(csv_env,tmp_path)
    body['parameters'].update(search_models=['pls'],search_components=[200])
    prepared=service.prepare(caller,body);calls=[]
    service.search.fault=lambda point:calls.append(point)
    with pytest.raises(DataError) as failed:service.commit(caller,prepared['operation_ref'],prepared['review_token'])
    assert failed.value.code=='CSV_SEARCH_NO_CANDIDATE'
    completed=service.query(caller,prepared['operation_ref'])
    assert completed['task']['status']=='needs_reconciliation'
    assert completed['run'] is None
    assert completed['task']['error']['error']=='CSV_SEARCH_NO_CANDIDATE'
    queried=service.query(caller,prepared['operation_ref'])
    assert queried['task']['task_id']==completed['task']['task_id']
    assert calls.count('before_training')==1
    assert not service.discover(caller)['models']
