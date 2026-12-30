"""Synthetic local archives only. No jobs and no remote client."""
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from backend.database import connect_database
from spectrumagent.agent.object_catalog import listing, resolve, pins
from spectrumagent.data import DataError
from test_region_vote import actions, image, workspace, configured, synthetic


def seed(env):
    service, sid, _, cube, _, app = env
    first = synthetic(env)[0]
    second = synthetic(env,model_hash='c'*64)[0]
    with connect_database(service.database) as db:
        db.execute('INSERT INTO dataset_intake VALUES (?,?)', (sid, json.dumps(
            dict(id=str(uuid4()),stage='imported',imported_ids=[cube]))))
        db.execute('INSERT OR REPLACE INTO experiment_selection VALUES (?,?)', (sid,second['model_id']))
    app.state.agent_sessions.activate(sid)
    return first,second


def test_catalog(actions, configured):
    service, sid, _, cube, version, app = actions
    first, second = seed(actions)
    client = TestClient(app, headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    url = f'/api/v1/agent/sessions/{sid}/objects'
    result = client.post(url,json=dict(project_id=configured))
    assert result.status_code==200, result.text
    rows = result.json()['items']
    assert len([r for r in rows if r['kind']=='model'])==2
    assert len([r for r in rows if r['kind']=='inference'])==2
    assert not any(r['kind'] in ('vote','report') for r in rows)
    model_row=next(r for r in rows if r['kind']=='model')
    alias=model_row['alias']
    app.state.agent_llm_factory=lambda _:Model(tool('objects.inspect',dict(alias=alias)),say('已核对'))
    body=dict(request_id=str(uuid4()),content=f'核对 @{alias}')
    with connect_database(service.database) as db:
        body['references']=pins(resolve(db,sid,configured,body['content']))
    response=client.post(url.replace('/objects','/messages?progress=true'),json=body,
                         headers={'X-SpectrumAgent-Reply':'delta-v1'})
    assert response.is_success and 'event: done' in response.text and 'objects.inspect' in response.text,response.text
    assert model_row['id'] not in response.text
    print('HTTP SSE bound reference',alias,'step + done',response.status_code)
    assert any(r['id']==version for r in rows)
    group = next(r for r in rows if r['kind']=='group')
    assert listing(service.database,sid,configured,group=group['alias'])['items'][0]['id']==cube
    assert 'header_path' not in result.text and 'review_turn' not in result.text
    model = next(r for r in rows if r['id']==first['model_id'])
    assert listing(service.database,sid,configured,search=model['id'])['items'][0]==model
    other = app.state.agent_sessions.create(project_id=configured)['id']
    with connect_database(service.database) as db:
        msg = '用 @'+model['alias']
        binding = pins(resolve(db,sid,configured,msg))
        assert binding[0]['position']==2 and binding[0]['id']==first['model_id']
        assert not resolve(db,sid,configured,'a@模型1.com @F1 @C1 D1 S1 I1')
        for owner, project, refs in [(other,configured,binding),(sid,str(uuid4()),binding),
                (sid,configured,[dict(binding[0],id=second['model_id'])])]:
            with pytest.raises(DataError):
                resolve(db,owner,project,msg,refs)
        db.execute('DELETE FROM experiment_inference_task WHERE run_id=?',(first['run_id'],))
    with connect_database(service.database) as db, pytest.raises(DataError):
        resolve(db,sid,configured,msg,binding)
    assert not listing(service.database,sid,configured,search='@'+model['alias'])['items']



from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent import instructions
from spectrumagent.experiments.vote_archive import RegionVotes
from test_single_loop_agent import Model, tool, say, machine_for


def run(app, sid, model, body, rid):
    def create(request):
        machine = machine_for(app, sid, model)
        machine.tools.request_id = request
        return machine
    return list(SessionHistory(app.state.agent_sessions).execute(sid,body,create,rid,reply_stream=True))


def test_binding_and_instruction(actions, configured, monkeypatch):
    service, sid, _, cube, _, app = actions
    first,second=seed(actions)
    base=app.state.agent_tools.experiment_dialogue
    items=listing(service.database,sid,configured)['items']
    model=next(r for r in items if r['id']==first['model_id'])
    group=next(r for r in items if r['kind']=='group')
    text=f"用 @{model['alias']} 处理 @{group['alias']}，先建稿"
    with connect_database(service.database) as db:
        refs=pins(resolve(db,sid,configured,text))
        total=db.execute('SELECT count(*) FROM experiment_inference_task').fetchone()[0]
    body=dict(content=text,references=refs)
    assert first['model_sha256'] != second['model_sha256']
    inference=next(r for r in items if r['kind']=='inference' and r['id']==first['run_id'])
    inspector=Model(tool('objects.inspect',dict(alias=model['alias'])),
                    tool('objects.inspect',dict(alias=inference['alias'])),say('已核对两项'))
    checks=run(app,sid,inspector,dict(content=f"核对 @{model['alias']} 和 @{inference['alias']}"),str(uuid4()))
    assert checks[-1][0]=='done' and checks[1][1]['result_summary']['files']==2,checks
    for private in [sid,cube,first['model_id'],second['model_id'],first['run_id'],'b'*64,'合成分类','.hdr']:
        assert private not in json.dumps(inspector.requests,ensure_ascii=False)
    # Fake the verified model-file reader only. There is no estimator in this fixture.
    def metadata(key,**kwargs):
        assert key==first['model_id']
        return dict(model_id=key,sha256='b'*64,task_type='classification',evaluation_unit='region',
                    goal='分类',score_definition='uncalibrated_pls_response',input_stage='roi_images',neighborhood=1,name='合成分类',preprocessing=[],parameters={},
                    wavelengths_nm=[1000,1010],classes=first['classes'])
    monkeypatch.setattr(base.service.archive,'model_metadata',metadata)
    args=dict(model=model['alias'],images=[group['alias']])
    prepare=tool('objects.inference_draft',args)
    bare=Model(prepare)
    bare_text=f"@{model['alias']} @{group['alias']}"
    assert run(app,sid,bare,dict(content=bare_text),str(uuid4()))[-1][0]=='done'
    assert not bare.requests and not base.inference.read(sid)
    fake=Model(prepare)
    rid=str(uuid4())
    failed=run(app,sid,Model(tool('objects.inference_draft',dict(args,model='模型999'))),body,str(uuid4()))
    assert failed[-1][0]=='error' and not base.inference.read(sid)
    events=run(app,sid,fake,body,rid)
    print('draft events', [(k,v.get('code') or v.get('tool')) for k,v in events])
    assert events[-1][0]=='done', events
    row=base.inference.read(sid)
    assert row['document']['model_id']==first['model_id']!=second['model_id']
    assert row['revision']==1 and row['review_turn'] is None and row['run_id'] is None
    assert list(row['sources'].values())==[str(service.runner.registry.get(cube)[0].header_path)]
    assert base.selected(sid)==second['model_id']
    alternate=app.state.agent_sessions.create(project_id=configured)['id']
    app.state.agent_sessions.activate(alternate)
    app.state.agent_sessions.activate(sid)
    with connect_database(service.database) as db:
        db.execute('UPDATE experiment_selection SET experiment_id=? WHERE session_id=?',(first['model_id'],sid))
    changed=listing(service.database,sid,configured)['items']
    assert next(r for r in changed if r['id']==first['model_id'])['alias']==model['alias']
    assert run(app,sid,Model(),body,rid)==events
    assert run(app,sid,Model(prepare),dict(content=text),str(uuid4()))[-1][0]=='done'
    assert base.inference.read(sid)==row
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM experiment_inference_task').fetchone()[0]==total
        receipt=db.execute('SELECT revision,model_id,fingerprint,inputs FROM agent_inference_binding WHERE session_id=?',(sid,)).fetchone()
        assert receipt==(1,first['model_id'],'b'*64,json.dumps([cube]))
        from spectrumagent.agent.object_catalog import check_bound_inputs
        check_bound_inputs(db,sid,row,base.inference.registry,'b'*64)
        with pytest.raises(DataError):
            check_bound_inputs(db,sid,row,base.inference.registry,'c'*64)
        with pytest.raises(DataError):
            check_bound_inputs(db,sid,dict(row,sources={}),base.inference.registry,'b'*64)
        assert json.loads(db.execute("SELECT payload_json FROM agent_session_event WHERE request_id=? AND kind='user'",(rid,)).fetchone()[0])['references']==refs
    outbound=json.dumps(fake.requests,ensure_ascii=False)
    for private in [sid,cube,first['model_id'],second['model_id'],'b'*64,'合成分类','.hdr']:
        assert private not in outbound
    print('selected B',second['model_id'],'draft A',receipt,'tasks delta=0','outbound',outbound[:370])
    queue=SessionHistory(app.state.agent_sessions)
    payload=dict(body,mode='message',project_id=configured,goal_id=None,goal_version=0,request_id=str(uuid4()))
    assert instructions.accept(queue,sid,payload)==('accepted',True)
    answer=Model(say('仅核对引用'))
    instructions.drain(queue,sid,lambda _:answer,lambda:app.state.agent_tools)
    assert instructions.describe(queue,sid)['instructions'][-1]['status']=='processed'
    assert first['model_id'] not in json.dumps(answer.requests)
    assert instructions.accept(queue,sid,payload)==('processed',False)
    print('queue + duplicate',len(answer.requests),'call')
    assert base.inference.read(sid)==row


def test_vote_question(actions,configured,monkeypatch):
    service,sid,_,cube,_,app=actions
    result,_=seed(actions)
    votes=RegionVotes(app.state.agent_tools.experiment_dialogue.inference.service)
    args=(sid,result['model_id'],result['run_id'],0)
    key=votes.request(*args)['key']
    votes.request(*args,expected=key)
    def forbidden(*a,**kw):
        pytest.fail('query must never generate')
    monkeypatch.setattr('spectrumagent.experiments.vote_archive.compute',forbidden)
    row=listing(service.database,sid,configured,search=key)['items'][0]
    fake=Model(tool('objects.votes',dict(alias=row['alias'],scope='ties')),say('已核对票数'))
    events=run(app,sid,fake,dict(content='找出平票的区域并列出票数 @'+row['alias']),str(uuid4()))
    assert events[-1][0]=='done',events
    facts=json.loads(events[0][1]['result_summary']['counts_json'])
    assert '4000' in events[-1][1]['content'] and '类别 4 1 票' in events[-1][1]['content']
    assert facts==[dict(region=4000,counts={'4':1,'5':1,'4000':0})]
    outbound=json.dumps(fake.requests,ensure_ascii=False)
    for private in [cube,key,result['model_id'],result['run_id'],'靛蓝','geometry','review_turn','.hdr']:
        assert private not in outbound
    print('vote facts',facts,'outbound',fake.requests[-1][0][-1])
    assert votes.counts(*args,key,region=9)['items']==[]
    fake=Model(tool('objects.votes',dict(alias=row['alias'],scope='region',region=9)),say('有 100 票'))
    events=run(app,sid,fake,dict(content='区域 9 的票数 @'+row['alias']),str(uuid4()))
    assert '共 0 个' in events[-1][1]['content'] and '100 票' not in events[-1][1]['content']
    with connect_database(service.database) as db:
        db.execute('INSERT INTO agent_session_archive(session_id,archived_at) VALUES (?,?)',(sid,'now'))
    with pytest.raises(DataError):
        votes.counts(*args,key)


def test_project_picker_revocation(actions,configured):
    service,sid,_,_,_,app=actions
    other=app.state.agent_sessions.create(project_id=configured)['id']
    key=str(uuid4())
    with connect_database(service.database) as db:
        db.execute('INSERT INTO spectral_table VALUES(?,?,?,?,?,?)',(key,configured,other,'合成表','{}','2026-01-01'))
    assert not listing(service.database,sid,configured,search=key)['items']
    public=listing(service.database,sid,configured,search=key,browse=True)['items'][0]
    assert public['origin']==other and not public['alias']
    row=listing(service.database,sid,configured,bring=public['version'])['items'][0]
    assert row['alias']=='光谱表1'
    with connect_database(service.database) as db:
        refs=pins(resolve(db,sid,configured,'@光谱表1'))
        db.execute('INSERT INTO agent_session_archive(session_id,archived_at) VALUES (?,?)',(other,'now'))
        with pytest.raises(DataError):
            resolve(db,sid,configured,'@光谱表1',refs)
    assert not listing(service.database,sid,configured,search=key)['items']


@pytest.mark.parametrize('reason',['independent','pending'])
def test_denied(actions,configured,reason,monkeypatch):
    service,sid,_,cube,_,app=actions
    seed(actions)
    if reason=='independent':
        synthetic(actions,independent=True)
    else:
        machine_for(app,sid,Model()).store.new_round(sid,'等待审阅',[],'plan_check')
    base=app.state.agent_tools.experiment_dialogue
    rows=listing(service.database,sid,configured)['items']
    model=next(r['alias'] for r in rows if r['kind']=='model')
    group=next(r['alias'] for r in rows if r['kind']=='group')
    def forbidden(*a,**kw):
        pytest.fail('guard must run before model access')
    monkeypatch.setattr(base.service.archive,'model_metadata',forbidden)
    fake=Model(tool('objects.inference_draft',dict(model=model,images=[group])))
    body=dict(content=f'用 @{model} 处理 @{group}，先建稿')
    events=run(app,sid,fake,body,str(uuid4()))
    assert events[-1][0]=='error' and not base.inference.read(sid),events


def test_training_facts(actions,configured,tmp_path):
    from test_single_loop_agent import DraftUpdate,patch_for
    service,sid,_,_,_,app=actions
    app.state.agent_sessions.activate(sid)
    base=app.state.agent_tools.experiment_dialogue
    config,patch=patch_for(tmp_path)
    base.capture(sid, f'训练 "{config["train"]["paths"][0]}" 测试 "{config["test"]["paths"][0]}"')
    base.update(sid,DraftUpdate.model_validate(patch))
    before=base._read(sid)
    row=next(r for r in listing(service.database,sid,configured)['items'] if r['kind']=='training')
    fake=Model(tool('objects.inspect',dict(alias=row['alias'])),say('已核对方案'))
    events=run(app,sid,fake,dict(content='核对 @'+row['alias']),str(uuid4()))
    assert events[-1][0]=='done',events
    assert base._read(sid)==before
    facts=events[0][1]['result_summary']
    assert facts['revision']==before['revision'] and 'configuration' in facts
    assert sid not in json.dumps(fake.requests) and '.csv' not in json.dumps(fake.requests)


def test_streamed_vote_pages():
    from io import BytesIO
    from hashlib import sha256
    from zipfile import ZipFile
    from spectrumagent.experiments.vote_archive import count_rows
    rows=[dict(region_id=str(i),counts={'1':2,'2':2},status='tie') for i in range(1,5390)]
    data=json.dumps(rows,separators=(',',':')).encode()
    with ZipFile(BytesIO(),'w') as archive:
        archive.writestr('details.json',data)
        assert list(count_rows(archive,dict(sha256=sha256(data).hexdigest(),bytes=len(data))))==rows
