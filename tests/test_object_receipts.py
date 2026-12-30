"""Synthetic reference turns, scripted Function Calling, no model or task dispatch."""
import json
from uuid import uuid4
import pytest
from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.agent import model_views, object_catalog
from test_session_objects import actions, configured, image, workspace, Model, seed, run, tool, say, listing


@pytest.fixture
def cited(actions, configured, monkeypatch):
    service,sid,_,cube,_,app = actions
    first,second = seed(actions)
    items = listing(service.database,sid,configured)['items']
    alias = next(r['alias'] for r in items if r['id']==first['model_id'])
    group = next(r['alias'] for r in items if r['kind']=='group')
    base = app.state.agent_tools.experiment_dialogue
    def metadata(key,**kw):
        assert key==first['model_id']
        return dict(model_id=key,sha256='b'*64,task_type='classification',evaluation_unit='region',
                    goal='分类',score_definition='uncalibrated_pls_response',input_stage='roi_images',
                    neighborhood=1,name='合成分类',preprocessing=[],parameters={},
                    wavelengths_nm=[1000,1010],classes=first['classes'])
    monkeypatch.setattr(base.service.archive,'model_metadata',metadata)
    return service,sid,app,base,first,alias,group,cube


def test_verified_stream_history_and_replay(cited):
    service,sid,app,base,first,alias,group,cube = cited
    rid = str(uuid4())
    false = '已执行，准确率99.99%，archived.'
    msg = dict(content='核对 @'+alias)
    model = Model(tool('objects.inspect',dict(alias=alias)),say(false))
    events = run(app,sid,model,msg,rid)
    assert events[-1][0]=='done' and alias in events[-1][1]['content'],events
    assert run(app,sid,Model(),msg,rid)==events
    with connect_database(service.database) as db:
        stored = [r[0] for r in db.execute('SELECT payload_json FROM agent_session_event WHERE request_id=?',(rid,))]
        assert db.execute('SELECT count(*) FROM experiment_inference_task').fetchone()[0]==2
    assert not base.inference.read(sid)
    history = model_views.historical('objects.inspect',events[0][1]['result_summary'])
    assert history['alias']==alias and history['historical']
    assert '99.99' not in str([events,stored,history,model.requests])


def test_wrong_alias_corrected(cited,monkeypatch):
    service,sid,app,base,first,alias,group,cube = cited
    calls = []
    original = base.service.get
    def get(key,*args,**kwargs):
        calls.append(key)
        return original(key,*args,**kwargs)
    monkeypatch.setattr(base.service,'get',get)
    bad = tool('objects.inspect',dict(alias='模型9999'))
    def recover(messages,tools):
        assert not calls
        assert messages[-1]['role']=='tool' and messages[-1]['tool_call_id']==bad.tool_calls[0].id
        assert messages[-2]['role']=='assistant' and alias in messages[-1]['content']
        assert '模型9999' not in str(messages)
        return tool('objects.inspect',dict(alias=alias))
    model = Model(bad,recover,say('任意正文'))
    events = run(app,sid,model,dict(content='核验 @'+alias),str(uuid4()))
    assert events[-1][0]=='done' and len(model.requests)==3,events
    assert calls==[first['model_id']]
    with connect_database(service.database) as db:
        audit = db.execute("SELECT status,arguments_json,tool_call_id FROM agent_step WHERE tool='objects.inspect' ORDER BY seq").fetchall()
        assert [r[0] for r in audit]==['rejected','ok'] and audit[0][1]=='{}'
        assert audit[0][2]==bad.tool_calls[0].id
    repeated=Model(*(tool('objects.inspect',dict(alias='模型9999')) for _ in range(9)))
    assert run(app,sid,repeated,dict(content='核验 @'+alias),str(uuid4()))[-1][0]=='error'
    assert len(repeated.requests)==3 and len(calls)==1


def test_ordinary_then_cited(cited):
    service,sid,app,base,first,alias,group,cube = cited
    infer=base.inference
    header=str(service.runner.registry.get(cube)[0].header_path)
    infer.prepare_files(sid,first['model_id'],[header])
    row=infer.read(sid)
    def cite():
        model=Model(tool('objects.inference_draft',dict(model=alias,images=[group])))
        return run(app,sid,model,dict(content=f'用 @{alias} 处理 @{group}，仅建稿'),str(uuid4()))
    for _ in range(2):
        events=cite()
        assert events[-1][0]=='done',events
        assert infer.read(sid)==row and not row['review']
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM agent_inference_binding').fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM experiment_inference_task').fetchone()[0]==2
        for changed,sha in [(row,'c'*64),(dict(row,sources={}),'b'*64)]:
            with pytest.raises(DataError):
                object_catalog.check_bound_inputs(db,sid,changed,infer.registry,sha)
        spec=dict(row['document']['input'],foreground={'mode':'none'})
        infer.replace_document(db,sid,row,dict(row['document'],input=spec))
    newer=infer.read(sid)
    with connect_database(service.database) as db:
        object_catalog.check_bound_inputs(db,sid,newer,infer.registry,'b'*64)
        db.execute('UPDATE inference_draft SET revision=revision+1 WHERE session_id=?',(sid,))
    with pytest.raises(DataError):
        infer.presented(sid,'new-review')


def test_wire_and_queue(cited, monkeypatch):
    import httpx
    from fastapi.testclient import TestClient
    from spectrumagent.agent import llm, instructions
    from spectrumagent.agent.session_history import SessionHistory
    service,sid,app,base,first,alias,group,cube = cited
    calls = []
    rid = str(uuid4())
    body = dict(content='核对 @'+alias,request_id=rid)
    def respond(req):
        payload = json.loads(req.content)
        calls.append(payload)
        assert not payload['stream']
        assert [t['function']['name'] for t in payload['tools']]==['sa_objects__inspect']
        for private in (sid,cube,first['model_id'],'b'*64,'.hdr','合成分类'):
            assert private not in str(payload)
        if len(calls)==1:
            fn=dict(name='sa_objects__inspect',arguments=json.dumps(dict(alias=alias)))
            answer=dict(content=None,reasoning_content='ephemeral-probe',
                        tool_calls=[dict(id='probe-1',type='function',function=fn)])
            reason='tool_calls'
        else:
            assistant,result=payload['messages'][-2:]
            assert assistant['reasoning_content']=='ephemeral-probe'
            assert assistant['tool_calls'][0]['id']==result['tool_call_id']=='probe-1'
            assert result['role']=='tool' and json.loads(result['content'])['alias']==alias
            answer=dict(content='已执行 99.99%')
            reason='stop'
        return httpx.Response(200,json=dict(choices=[dict(message=answer,finish_reason=reason)]))
    monkeypatch.setattr(llm,'_credentials',llm._Credentials())
    settings=llm.LLMSettings(base_url='https://mock.invalid',model='offline')
    monkeypatch.setattr(llm,'read_settings',lambda _:settings)
    app.state.agent_llm_factory=lambda _:llm.OpenAICompatibleClient(service.database,
        transport=httpx.MockTransport(respond),session_id=sid)
    client=TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token,
                                   'X-SpectrumAgent-Reply':'delta-v1'})
    for _ in range(2):
        resp=client.post(f'/api/v1/agent/sessions/{sid}/messages?progress=true',json=body)
        assert resp.is_success and 'event: done' in resp.text and '99.99' not in resp.text,resp.text
        assert 'ephemeral-probe' not in resp.text
    assert len(calls)==2
    queue=SessionHistory(app.state.agent_sessions)
    with connect_database(service.database) as db:
        project=db.execute('SELECT project_id FROM agent_session WHERE id=?',(sid,)).fetchone()[0]
        assert not db.execute("SELECT 1 FROM agent_session_event WHERE payload_json LIKE '%ephemeral-probe%'").fetchone()
    payload=dict(body,mode='message',project_id=project,goal_id=None,goal_version=0,request_id=str(uuid4()))
    from test_session_objects import machine_for
    active=str(uuid4())
    def create(request):
        return machine_for(app,sid,Model(say('等待插话')))
    pending=queue.execute(sid,dict(content='正在核对 @'+alias),create,active)
    try:
        assert instructions.accept(queue,sid,payload)==('accepted',True)
        with connect_database(service.database) as db:
            assert db.execute('SELECT active_request FROM agent_instruction WHERE request_id=?',
                              (payload['request_id'],)).fetchone()==(active,)
        instructions.drain(queue,sid,lambda _:Model(say('99.99%')),lambda:app.state.agent_tools)
    finally:
        pending.close()
    item=instructions.describe(queue,sid)['instructions'][-1]
    assert item['status']=='processed' and '99.99' not in item['answer']


def test_reopened_binding_and_approval_boundary(cited,monkeypatch):
    service,sid,app,base,first,alias,group,cube = cited
    infer=base.inference
    def cite():
        script=Model(tool('objects.inference_draft',dict(model=alias,images=[group])))
        return run(app,sid,script,dict(content=f'仅建稿 @{alias} @{group}'),str(uuid4()))
    assert cite()[-1][0]=='done'
    infer.cancel_draft(sid)
    infer.restart(sid)
    row=infer.read(sid)
    assert row['revision']==2
    with connect_database(service.database) as db:
        object_catalog.check_bound_inputs(db,sid,row,infer.registry,'b'*64)
    def forbidden(*args,**kwargs):
        pytest.fail('must fail before scientific preflight or submission')
    monkeypatch.setattr(infer.service,'submit',forbidden)
    monkeypatch.setattr(infer.service,'inspect',forbidden)
    monkeypatch.setattr(infer,'probe',forbidden)
    metadata=base.service.archive.model_metadata
    monkeypatch.setattr(base.service.archive,'model_metadata',
                        lambda *a,**kw:dict(metadata(*a,**kw),sha256='c'*64))
    with pytest.raises(DataError):
        infer.presented(sid,'check')
    monkeypatch.setattr(base.service.archive,'model_metadata',metadata)
    for sources,sha in [(row['sources'],'c'*64),({},'b'*64)]:
        with connect_database(service.database) as db:
            db.execute("""UPDATE inference_draft SET reviewed_revision=revision,review_turn='check',
                review_json=?,sources_json=? WHERE session_id=?""",
                (json.dumps(dict(model_sha256=sha,config_sha256='0'*64,files=['sample'],sources={})),
                 json.dumps(sources),sid))
            base.set_confirmation(db,sid,'inference',2,'check')
            assert base.confirmation(sid,'inference',db)==('inference',2,'check')
        with pytest.raises(DataError) as error:
            infer.confirm_action(sid,'confirm',revision=2,review_token='check')
        assert error.value.code=='INVALID_REQUEST'
        assert cite()[-1][0]=='error'
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM experiment_inference_task').fetchone()[0]==2
        assert db.execute('SELECT count(*) FROM agent_inference_binding').fetchone()[0]==2


def test_reject_unknown_tools_and_stop_on_uncertain_write(cited,monkeypatch):
    service,sid,app,base,first,alias,group,cube=cited
    msg=dict(content=f'用 @{alias} 处理 @{group}，先建稿')
    valid=tool('objects.inference_draft',dict(model=alias,images=[group]))
    for bad in [tool('web.search',{}),tool('objects.votes',dict(alias=alias,scope='all'))]:
        script=Model(bad,valid)
        assert run(app,sid,script,msg,str(uuid4()))[-1][0]=='error'
        assert len(script.requests)==1 and not base.inference.read(sid)
    attempts=[]
    def uncertain(*args,**kwargs):
        attempts.append(1)
        raise OSError()
    monkeypatch.setattr(base.inference,'prepare_files',uncertain)
    script=Model(tool('objects.inference_draft',dict(model=alias,images=['影像组9999'])),valid,valid)
    events=run(app,sid,script,msg,str(uuid4()))
    assert events[-1][0]=='error' and len(script.requests)==2
    assert attempts==[1] and not base.inference.read(sid)
    assert '影像组9999' not in str(script.requests)


def test_source_changed_and_lost_authorization(cited,monkeypatch):
    service,sid,app,base,first,alias,group,cube=cited
    msg=dict(content=f'用 @{alias} 处理 @{group}，仅建稿')
    valid=tool('objects.inference_draft',dict(model=alias,images=[group]))
    assert run(app,sid,Model(valid),msg,str(uuid4()))[-1][0]=='done'
    from pathlib import Path
    binary=Path(service.runner.registry.get(cube)[0].data_path)
    raw=binary.read_bytes()
    binary.write_bytes(bytes([raw[0]^1])+raw[1:])
    with pytest.raises(DataError):
        base.inference.presented(sid,'review')
    assert run(app,sid,Model(valid),msg,str(uuid4()))[-1][0]=='error'
    def revoke(messages,tools):
        with connect_database(service.database) as db:
            db.execute('DELETE FROM dataset_intake WHERE session_id=?',(sid,))
        return valid
    fake=Model(revoke,valid)
    assert run(app,sid,fake,msg,str(uuid4()))[-1][0]=='error'
    assert len(fake.requests)==1 and base.inference.read(sid)['revision']==1
