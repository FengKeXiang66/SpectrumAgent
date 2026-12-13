"""Synthetic CSV -> SNV -> reviewed training chain -> real saved model.

The language model is scripted; numerical preprocessing/training and storage are real.
"""
from uuid import uuid4
import numpy as np
from fastapi.testclient import TestClient
from test_csv_primary_store import frozen_csv_env as csv_env,application,workspace,mapping,external,commit
from test_experiment_conversation import ScriptedModel,tool


def test_existing_csv_continues_through_snv_review_split_and_training(csv_env,tmp_path):
    app,_,caller=csv_env
    rng=np.random.default_rng(7)
    lines=['a,b,c,d,y,source']
    for group in range(10):
        for label in ('A','B'):
            row=rng.normal(size=4)+(np.array([0,2,0,1]) if label=='B' else 0)
            lines.append(','.join([*(str(float(v)) for v in row),label,f'source-{group}']))
    config=mapping(target='classification')
    config.update(feature_columns=['a','b','c','d'],source_column='source',grouping_basis='source',grouping_scope_id='synthetic-study')
    config['axis']['feature_count']=4
    imported=commit(csv_env,external(csv_env,tmp_path,raw=('\n'.join(lines)+'\n').encode(),config=config))['dataset']
    processing=app.state.csv_preprocessing
    pc=caller.model_copy(update={'channel':'native-csv-preprocessing'})
    prepared=processing.prepare(pc,dict(session_id=caller.session_id,client_request_id=str(uuid4()),
        table_id=imported['id'],name='SNV',steps=[dict(op='snv')]))
    processed=processing.commit(pc,prepared['operation_ref'],prepared['review_token'])['dataset']
    modeling=app.state.csv_modeling
    mc=caller.model_copy(update={'channel':'native-csv-modeling'})
    prepared=modeling.prepare(mc,dict(configuration_version=2,session_id=caller.session_id,client_request_id=str(uuid4()),
        table_id=processed['id'],name='reviewed model',parameters=dict(task='classification',model='pls',
        split_mode='holdout',grouping='source',seed=42,test_fraction=.2,training_order=['center','pca'])))
    draft=prepared['draft']
    changes=[dict(field='n_components',action='set',value=2),dict(field='t1_pca_n_components',action='set',value=2)]
    app.state.agent_llm_factory=lambda _:ScriptedModel(tool('draft.propose',dict(changes=changes)))
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        response=client.post('/api/v1/agent/sessions/'+caller.session_id+'/messages',json=dict(
            content=f"草稿 {draft['draft_id']} 修订 {draft['revision']}：PLS潜变量和PCA分量都设为2，其余保持。"))
        assert response.status_code==200 and 'event: error' not in response.text,response.text
    pending=modeling.review(mc,prepared['operation_ref'])
    assert pending['review_token'] is None
    assert '请明确 PLS 潜变量数' not in pending['draft']['question']
    assert '请明确 PCA 分量数' not in pending['draft']['question']
    ready=modeling.accept_answer(mc,pending['operation_ref'],pending['draft_token'],adopt_suggestions=True)
    assert ready['draft']['status']=='ready' and ready['review_token']
    assert ready['draft']['split_summary']['train_rows']==16
    assert ready['draft']['split_summary']['test_rows']==4
    calls=[]
    modeling.fitted.fault=lambda point:calls.append(point) if point=='before_training' else None
    result=modeling.commit(mc,ready['operation_ref'],ready['review_token'])
    assert result['task']['status']=='succeeded',result
    assert result['run']['preprocessing']['fit_scope']=='train'
    repeated=modeling.commit(mc,ready['operation_ref'],ready['review_token'])
    assert repeated['task']['task_id']==result['task']['task_id']
    assert calls==['before_training']
