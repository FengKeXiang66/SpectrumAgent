"""Synthetic ENVI and scripted models. Only the preset test publishes a local sample table."""
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError
from spectrumagent.data import DataError
from test_experiment_conversation import ScriptedModel, tool
from test_model_planning import stream, steps, offered
from test_single_loop_agent import say
import numpy as np
from spectral.io import envi
from backend.database import connect_database
from test_spectral_extraction import document, application, workspace, saved
from spectrumagent.extraction.sampling import StartSampling, Cancel, SamplingDraft

@pytest.fixture
def pair(saved, monkeypatch):
    app, service, caller, cube, version, data, folder = saved
    other = folder / 'second.hdr'
    envi.save_image(str(other), data + 100, dtype=np.float64, ext='.dat',
                    metadata={'wavelength': [1000, 1010], 'reflectance scale factor': 100})
    second = str(app.state.dataset_registry.import_path(str(other), raw=False).datasets[0].id)
    doc = document(second, data.shape)
    doc['classes'] = doc['classes'][:1]
    doc['classes'][0]['code'] = app.state.test_extraction_label_code
    app.state.annotation_sessions.import_external(second, doc)
    sid = caller.session_id
    def switch(key, members):
        doc=dict(id=key,stage='imported',imported_ids=members,ready_ids=[],pairs=[])
        with connect_database(service.database) as db:
            db.execute('INSERT OR REPLACE INTO dataset_intake VALUES (?,?)',(sid,json.dumps(doc)))
    switch('batch',[cube])
    watched = service.sessions.registry
    original=watched.readable
    reads=[]
    def record(key,*a,**kw):
        reads.append('batch' if key==cube else 'other')
        return original(key,*a,**kw)
    monkeypatch.setattr(watched,'readable',record)
    return app,service,caller,cube,version,second,switch,reads


def test_batch_scope_when_purpose_is_missing(pair):
    app,service,caller,cube,version,second,switch,reads=pair
    sampling=service.sampling
    sid=caller.session_id
    for label,args in [('button',None), ('method_only',dict(method='region_mean')),
                       ('size',dict(patch_size=13)), ('empty',{}), ('purpose_only',dict(purpose='inspect')), ('explicit_batch',dict(method='region_mean',current_batch=True)),
                       ('explicit_all',dict(method='region_mean',current_batch=False))]:
        reads.clear()
        if args is None:
            sampling.action(caller, StartSampling(kind='sampling_start',images=1,intake_id='batch',purpose='inspect',method='region_mean'))
        else:
            sampling.draft(sid,SamplingDraft(**args))
        state = sampling.read(caller)
        card=state['card']
        assert card['status']=='review'
        ids=[s['cube_id'] for s in state['selected']]
        print('SCOPE',label,'selected',len(ids),'nonbatch',second in ids,'reads',reads)
        print('versions',state['selected'])
        if label=='explicit_all':
            assert ids==[cube,second] and reads==['batch','other']
        else:
            assert state['selected']==[dict(cube_id=cube,annotation_version_id=version)]
            assert reads==['batch']
            assert ids==[cube] and 'other' not in reads
        sampling.action(caller,Cancel(kind='sampling_cancel',review_token=card['review_token']))
    with connect_database(service.database) as db:
        counts=[db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in
                ('spectral_table','business_operation','csv_user_operation','configuration_draft')]
        print('tables operations csv drafts',counts)
        assert counts==[0]*4



def test_scripted_choices_and_replay(pair):
    app,service,caller,cube,version,second,switch,reads=pair
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    sampler=service.sampling
    name='experiments.sampling_draft'
    button=sampler.action(caller,StartSampling(kind='sampling_start',images=1,intake_id='batch',
                                              purpose='inspect',method='region_mean'))
    sampler.action(caller,Cancel(kind='sampling_cancel',review_token=button['review_token']))
    for text,args in [('看整体',dict(method='region_mean')),
                      ('看局部差异',dict(method='patch_mean')),('改成 13×13',dict(patch_size=13)),
                      ('只看本批',dict(current_batch=True))]:
        reads.clear()
        model=ScriptedModel(tool(name,args))
        request=str(uuid4())
        body=dict(content=text)
        events=list(stream(app,sid,body,model,request))
        assert name in offered(model) and name in steps(events),events[-2:]
        state=sampler.read(caller)
        assert state['selected']==[dict(cube_id=cube,annotation_version_id=version)]
        assert reads==['batch']
        card=state['card']
        assert card['review_token'] not in str(model.requests)
        if text=='看整体':
            assert card['spec']['purpose'] is None
            assert SamplingDraft.model_validate(card['spec']).params()==SamplingDraft.model_validate(button['spec']).params()
            assert card['spec']['method']==button['spec']['method']
            from spectrumagent.agent.llm import _workflow_wire
            _,wire,names=_workflow_wire(*model.requests[0])
            remote='sa_experiments__sampling_draft'
            assert names[remote]==name
            params=next(t['function']['parameters'] for t in wire if t['function']['name']==remote)
            assert 'current_batch' in params['properties'] and 'preset' not in params['properties']
            assert not params.get('required')
        elif text=='改成 13×13':
            assert card['patch_preview']['size']==13
        print('SCRIPT',text,args,card['images'],reads)
        reads.clear()
        duplicate=ScriptedModel()
        list(stream(app,sid,body,duplicate,request))
        assert not duplicate.requests and not reads and sampler.read(caller)==state
    with pytest.raises(DataError):
        sampler.draft(sid,SamplingDraft(current_batch=False))
    assert not reads
    sampler.action(caller,Cancel(kind='sampling_cancel',review_token=card['review_token']))
    model=ScriptedModel(tool(name,dict(method='region_mean',purpose='inspect')))
    events=list(stream(app,sid,dict(content='按区域均值看整体'),model,str(uuid4())))
    exact=sampler.read(caller)
    assert name in steps(events) and exact['card']['spec']==button['spec']
    assert exact['selected']==state['selected'] and reads==['batch']
    print('SCRIPT exact button spec',exact['card']['spec']['method'],reads)
    sampler.action(caller,Cancel(kind='sampling_cancel',review_token=exact['card']['review_token']))
    reads.clear()
    model=ScriptedModel(tool(name,dict(current_batch=False,method='region_mean')))
    events=list(stream(app,sid,dict(content='使用全部已保存标注'),model,str(uuid4())))
    assert name in steps(events),events[-2:]
    assert [i['cube_id'] for i in sampler.read(caller)['selected']]==[cube,second]
    print('SCRIPT explicit_all',reads)
    assert reads==['batch','other']
    with connect_database(service.database) as db:
        assert not db.execute('SELECT 1 FROM spectral_table').fetchone()
        assert not db.execute('SELECT 1 FROM business_operation').fetchone()


def test_canvas_and_changed_batch(pair):
    app,service,caller,cube,version,second,switch,reads=pair
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    sampler=service.sampling
    name='experiments.sampling_draft'
    def replace(messages):
        switch('next',[second])
        return tool(name,dict(method='region_mean'))
    model=ScriptedModel(replace,say('请核对范围。'))
    events=list(stream(app,sid,dict(content='看整体'),model,str(uuid4())))
    assert name in offered(model) and name not in steps(events) and not sampler.read(caller) and not reads
    model=ScriptedModel(tool(name,dict(method='region_mean')))
    events=list(stream(app,sid,dict(content='看整体',sampling_cubes=[cube]),model,str(uuid4())))
    assert name in steps(events),events[-2:]
    assert reads==['batch'] and sampler.current_card(caller)['spec']['cube_ids']==[cube]
    assert cube not in str(model.requests) and 'sampling_cubes' not in str(model.requests)
    reads.clear()
    with connect_database(service.database) as db:
        db.execute('UPDATE annotation_draft SET revision=revision+1 WHERE cube_id=?',(cube,))
    with pytest.raises(DataError,match='标注已变化'):
        sampler.draft(sid,SamplingDraft(patch_size=13))
    assert not reads
    with pytest.raises(ValidationError):
        SamplingDraft(cube_ids=[cube],current_batch=False)


def test_preset_receipt_no_preview(pair,monkeypatch):
    import time
    from test_spectral_sampling import confirm
    from spectrumagent.extraction.sampling import SelectPreset, SamplingProposal
    app,service,caller,cube,version,second,switch,reads=pair
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    sampler=service.sampling
    name='experiments.sampling_draft'
    for extra in (dict(acknowledge_development=True),dict(method='stride'),dict(table_id='fake')):
        with pytest.raises(ValidationError):
            SamplingProposal(preset='snv',**extra)
    first=sampler.action(caller,StartSampling(kind='sampling_start',images=1,intake_id='batch',
                                              purpose='inspect',method='region_mean'))
    sampler.action(caller,confirm(first))
    for _ in range(400):
        card=sampler.current_card(caller)
        if card['status']!='running':
            break
        time.sleep(.05)
    assert card['status']=='succeeded',card.get('error')
    reads.clear()
    def counts():
        with connect_database(service.database) as db:
            return [db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in
                    ('spectral_table','business_operation','csv_preprocess_use','configuration_draft')]
    before=counts()
    monkeypatch.setattr(service.store,'read',lambda *a,**kw:pytest.fail('selection read table'))
    model=ScriptedModel(tool(name,dict(preset='snv')))
    rid=str(uuid4())
    body=dict(content='试试 SNV')
    events=list(stream(app,sid,body,model,rid))
    assert name in offered(model) and name in steps(events),events[-2:]
    import re
    schema=next(t['function']['parameters'] for t in model.requests[0][1] if t['function']['name']==name)
    assert 'preset' in schema['properties']
    context=str(model.requests[0][0])
    assert 'sampled_table' in context and re.search(r'"table_id"\s*:\s*"[0-9a-f-]{36}"',context)
    assert all(key not in str(model.requests) for key in (card['table_id'],card['review_token'],cube,version,
               'acknowledge_development',card['exports']['csv']))
    selected=sampler.current_card(caller)
    assert selected==dict(card,preset='snv',preset_revision=1)
    assert '未试算' in str(events[-1])
    for text in ['为什么用 SNV','不要改方案']:
        model=ScriptedModel(say('只解释，不修改。'))
        events=list(stream(app,sid,dict(content=text),model,str(uuid4())))
        assert model.requests and not steps(events) and sampler.current_card(caller)==selected
        assert card['table_id'] not in str(model.requests)
    def choose(key,revision):
        return sampler.action(caller,SelectPreset(kind='sampling_preset',review_token=card['review_token'],
                              table_id=card['table_id'],preset=key,revision=revision))
    assert choose('l2',1)['preset']=='l2'
    with pytest.raises(DataError):
        choose('raw',1)
    final=choose('raw',2)
    duplicate=ScriptedModel()
    list(stream(app,sid,body,duplicate,rid))
    print('PRESET',final['preset'],final['preset_revision'],'image reads',reads,'table/jobs/usage/draft',before,counts())
    assert not duplicate.requests and not reads and counts()==before and sampler.current_card(caller)==final


def test_same_count_replacement_and_pending_instruction(pair):
    from spectrumagent.extraction.sampling import batch_stamp
    from spectrumagent.agent import instructions
    from spectrumagent.agent.session_history import SessionHistory
    app,service,caller,cube,version,second,switch,reads=pair
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    sampler=service.sampling
    stamp=batch_stamp(('batch',[cube]),{cube:version})
    start=StartSampling(kind='sampling_start',purpose='inspect',images=1,intake_id='batch',sampling_stamp=stamp)
    switch('batch',[second])
    with pytest.raises(DataError):
        sampler.action(caller,start)
    name='experiments.sampling_draft'
    model=ScriptedModel(tool(name,dict(method='region_mean')))
    events=list(stream(app,sid,dict(content='看整体',sampling_stamp=stamp),model,str(uuid4())))
    assert name in offered(model) and name not in steps(events)
    for members in ([],[cube,'missing'],[cube,cube]):
        switch('batch',members)
        with pytest.raises(DataError):
            sampler.draft(sid,SamplingDraft(method='region_mean'))
    switch('batch',[cube])
    history=SessionHistory(app.state.agent_sessions)
    current=instructions.describe(history,sid)
    payload=dict(project_id=caller.project_id,request_id=str(uuid4()),goal_id=current['goal_id'],
                 goal_version=current['goal_version'],mode='message',content='先别采样')
    assert instructions.accept(history,sid,payload)==('accepted',True)
    with pytest.raises(DataError):
        sampler.action(caller,start)
    print('STALE, EMPTY, MISSING, INTERRUPTED reads',reads)
    assert not reads and not sampler.read(caller)
