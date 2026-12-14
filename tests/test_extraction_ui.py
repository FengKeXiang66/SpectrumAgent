"""Actual HTTP/N02/native actions/CSV; model is explicitly scripted."""
from uuid import uuid4
import json
import pytest
from fastapi.testclient import TestClient
from backend.database import connect_database
from test_spectral_extraction import saved,application,workspace,body
from test_experiment_conversation import ScriptedModel,tool

@pytest.fixture
def client(saved):
    app=saved[0]
    with TestClient(app,raise_server_exceptions=False) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        yield client

def call(client,action,body):
    response=client.post('/api/v1/agent/extractions/'+action,json=body)
    assert response.status_code==200,response.text
    return response.json()

def speak(saved,client,review,text,changes):
    app,service,caller,*_=saved
    model=ScriptedModel(tool('draft.propose',{'changes':[dict(field=k,action='set',value=v) for k,v in changes.items()]}))
    app.state.agent_llm_factory=lambda sid:model
    d=review['draft']
    response=client.post('/api/v1/agent/sessions/'+caller.session_id+'/messages',json={
        'request_id':str(uuid4()),'content':f"草稿 {d['draft_id']} 修订 {d['revision']}：{text}"})
    assert response.status_code==200 and 'event: error' not in response.text,response.text
    assert len(model.requests)==1
    fresh=call(client,'review',dict(session_id=caller.session_id,operation_ref=review['operation_ref']))
    assert '确认草稿更新' not in fresh['draft']['question']
    return fresh

def accept(client,sid,review,adopt=True):return call(client,'accept-answer',dict(session_id=sid,operation_ref=review['operation_ref'],review_token=review['draft_token'],adopt_suggestions=adopt))

def test_native_prompt_review_execution_read_and_both_downloads(saved,client):
    app,s,c,cube,version,*_=saved
    methods=client.get('/api/v1/agent/extractions/methods').json()['methods']
    assert [m['op'] for m in methods]==['specified_pixels','region_center','stride','region_mean','region_median','eroded_mean','patch_mean','region_cluster']
    inputs=call(client,'inputs',dict(session_id=c.session_id))['inputs']
    assert inputs[0]['cube_id']==cube and inputs[0]['annotation_version_id']==version
    request=body(saved).model_dump();request['parameters']={};request['ordinary_without_complete_batches']=None
    review=call(client,'prepare',request)
    review=speak(saved,client,review,'提取区域均值，保留分类标签，无已确认分组，批次未知，暂按普通数据保存。',
        dict(target_kind='classification',grouping_basis='unknown',ordinary_without_complete_batches=True))
    assert review['draft']['status']=='pending_review' and review['review_token'] is None
    assert '请选择分类标签' not in review['draft']['question']
    assert '请明确按来源' not in review['draft']['question']
    assert '接受以上回答与建议' in review['draft']['question']
    ready=accept(client,c.session_id,review)
    assert ready['draft']['status']=='ready' and ready['method']=='region_mean'
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
    result=call(client,'commit',dict(session_id=c.session_id,operation_ref=ready['operation_ref'],review_token=ready['review_token']))
    again=call(client,'commit',dict(session_id=c.session_id,operation_ref=ready['operation_ref'],review_token=ready['review_token']))
    assert result['task']['task_id']==again['task']['task_id']
    current=call(client,'current',dict(session_id=c.session_id))['current']
    assert current['method']=='region_mean' and current['inputs'][0]['annotation_version_id']==version
    identifier=result['dataset']['id']
    loaded=client.post('/api/v1/agent/spectral-tables/read',json=dict(table_id=identifier)).json()
    assert loaded['preview'][0]['features']==['25.0','26.0'] and loaded['preview'][0]['info']['sample_id'] is None
    for name in ['data.csv','metadata.json']:
        response=client.get(f'/api/v1/agent/spectral-tables/{identifier}/files/{name}')
        assert response.status_code==200 and response.content==s.store.download(identifier,name)
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM csv_publication').fetchone()[0]==1

@pytest.mark.parametrize('adopt',[False,True])
def test_rounds_suggestion_acceptance_and_method_mismatch_block_execution(saved,client,adopt):
    app,s,c,*_=saved
    request=body(saved,'stride').model_dump();request['parameters']={};request['ordinary_without_complete_batches']=None
    review=call(client,'prepare',request)
    review=speak(saved,client,review,'保留分类，无分组。',dict(target_kind='classification',grouping_basis='unknown'))
    review=accept(client,c.session_id,review)
    assert {i['field'] for i in review['draft']['issues']}=={'step','ordinary_without_complete_batches'}
    model=ScriptedModel(tool('draft.propose',{'changes':[dict(field='step',action='suggest',value=2),dict(field='ordinary_without_complete_batches',action='set',value=True)]}))
    app.state.agent_llm_factory=lambda sid:model
    d=review['draft'];client.post('/api/v1/agent/sessions/'+c.session_id+'/messages',json={'content':f"草稿 {d['draft_id']} 修订 {d['revision']}：建议步长二，按普通数据保存。"})
    review=call(client,'review',dict(session_id=c.session_id,operation_ref=review['operation_ref']))
    review=accept(client,c.session_id,review,adopt=adopt)
    assert review['draft']['status']==('ready' if adopt else 'pending_review')
    assert bool(review['review_token']) is adopt
    # A later explicit user answer can replace the still-unaccepted suggestion.
    review=speak(saved,client,review,'步长确定为二，改成中位数。',dict(step=2,method='region_median'))
    review=accept(client,c.session_id,review)
    assert review['draft']['status']=='invalid' and any(i['field']=='method' for i in review['draft']['issues'])
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0

def test_late_reply_scope_and_existing_task_never_recompute(saved,client):
    app,s,c,*_=saved;review=call(client,'prepare',body(saved).model_dump())
    old=review['draft']
    review=speak(saved,client,review,'先按普通数据保存。',dict(ordinary_without_complete_batches=True))
    app.state.agent_llm_factory=lambda sid:ScriptedModel()
    response=client.post('/api/v1/agent/sessions/'+c.session_id+'/messages',json={'content':f"草稿 {old['draft_id']} 修订 {old['revision']}：修改步长"})
    assert 'DRAFT_REVISION_STALE' in response.text
    ready=accept(client,c.session_id,review)
    calls=[]
    def fault(point):
        if point=='after_computation':calls.append(1);raise RuntimeError('counted interruption')
    s.fault=fault
    payload=dict(session_id=c.session_id,operation_ref=ready['operation_ref'],review_token=ready['review_token'])
    assert client.post('/api/v1/agent/extractions/commit',json=payload).status_code==500
    state=call(client,'current',dict(session_id=c.session_id))['current']
    assert state['task']['status']=='needs_reconciliation'
    call(client,'reconcile',dict(session_id=c.session_id,operation_ref=ready['operation_ref']))
    response=client.post('/api/v1/agent/sessions/'+c.session_id+'/messages',json={'content':'再试一次'})
    assert '不会重新提取' in response.text and calls==[1]
    other=app.state.agent_sessions.create(project_id=c.project_id)['id']
    assert call(client,'current',dict(session_id=other))['current'] is None
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==1
