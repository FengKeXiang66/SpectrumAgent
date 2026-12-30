import json
from pathlib import Path
from io import BytesIO
import time

import numpy as np
import pytest
from spectral.io import envi

from spectrumagent.data import DataError
from spectrumagent.extraction.kernel import declaration,selections,compute
from spectrumagent.extraction.sampling import Confirm,Open,SamplingDraft,Update
from spectrumagent.experiments.inference import InferenceConfig
from spectrumagent.experiments.schema import ExperimentConfig
from test_spectral_extraction import application,workspace,saved,raster,region
from test_extraction_ui import client,call
from test_experiment_conversation import machine_for,ScriptedModel,enable_kit,tool
from test_experiment_inference import wait
from test_experiments import config_for


@pytest.mark.parametrize('k',[3,5])
def test_full_tiles(k):
    a=np.arange(12*23*2,dtype=float).reshape(12,23,2)
    r=raster(a,regions=[region('r-0001','add',[[i,1,11] for i in range(1,12)]),
                        region('r-0002','add',[[i,12,11] for i in range(1,12)]),region('r-0003','erase',[[2,2,1]])])
    method=declaration('patch_mean',dict(patch_size=k),version='1')
    groups=selections([r],method)
    rows,points=compute(groups,method)
    expected=[a[i:i+k,j:j+k].mean((0,1)) for start in (1,12) for i in range(1,13-k,k)
              for j in range(start,start+12-k,k) if (i,j)!=(1,1)]
    np.testing.assert_array_equal(rows,expected)
    assert len({tuple(p) for block in points for p in block})==len(points)*k*k
    assert all(len({int(c>=12) for _,c in block})==1 for block in points)
    limited=declaration('patch_mean',dict(patch_size=k,max_per_class=2,max_per_region=1))
    assert len(compute(groups,limited)[0])==2


@pytest.mark.parametrize('metric',['cosine','euclidean'])
def test_cluster_values(metric):
    a=np.array([[[0.,0.],[5.,0.],[7.,0.],[0.,8.],[0.,10.]]])
    m=declaration('region_cluster',dict(n_clusters=2,metric=metric))
    groups=selections([raster(a)],m)
    expanded=[]
    rows,points=compute(groups,m,expanded=expanded)
    assert (rows,points)==compute(groups,m)
    assert [g.cluster_id for g in expanded]==[1,2]
    assert sum(map(len,points))==(4 if metric=='cosine' else 5)
    if metric=='cosine':
        assert sorted(rows)==[[0.,9.],[6.,0.]] and expanded[0].zero_removed==1
    bad=declaration('region_cluster',dict(n_clusters=6,metric=metric))
    with pytest.raises(DataError) as exc:compute(groups,bad)
    assert 'r-0001' in exc.value.payload.detail and '有效像元' in exc.value.payload.detail


def confirm(review):
    return Confirm(kind='sampling_confirm',review_token=review['review_token'],ordinary_without_complete_batches=True)


def test_workspace_token_input_and_scope(saved):
    app,service,caller,cube,_,_,folder=saved
    s=service.sampling
    initial=s.action(caller,Open(kind='sampling_open'))
    updated=s.action(caller,Update(kind='sampling_update',review_token=initial['review_token'],
                     spec=SamplingDraft(cube_ids=[cube],method='patch_mean')))
    with pytest.raises(DataError):s.action(caller,confirm(initial))
    (folder/'image.dat').write_bytes(bytes(400))
    with pytest.raises(DataError):s.action(caller,confirm(updated))


def test_current_preserves_exact_subset_until_explicit_new_sampling(saved, client):
    from backend.database import connect_database
    from test_spectral_extraction import document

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

    def act(kind, **payload):
        return call(client, 'prepare', dict(session_id=sid, ui_action=dict(kind=kind, **payload)))

    initial = act('sampling_open')
    assert initial['images'] == 2
    card = act('sampling_update', review_token=initial['review_token'],
               spec=dict(cube_ids=[cube], method='region_mean', target_kind='regression', name='subset'))
    state = service.sampling.read(caller)
    assert state['selected'] == [dict(cube_id=cube, annotation_version_id=version)]
    assert [row['source_id'] for row in card['target_rows']] == [cube]
    for _ in range(2):
        assert call(client, 'current', dict(session_id=sid, sampling=True)) == {'card': card}
        assert service.sampling.read(caller) == state
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0] == 0
    replacement = act('sampling_open')
    assert replacement['images'] == 2 and replacement['review_token'] != card['review_token']
    assert replacement['spec']['cube_ids'] == [cube,second] and replacement['spec']['target_kind'] == 'classification'
    with pytest.raises(DataError) as stale:
        service.sampling.action(caller, confirm(card))
    assert stale.value.code == 'CSV_REVIEW_STALE'

    # Starting from a saved intake must not pick the other project image or
    # reuse the stale ready_ids snapshot from import time.
    act('sampling_cancel', review_token=replacement['review_token'])
    with connect_database(service.database) as db:
        db.execute('INSERT INTO dataset_intake VALUES (?,?)',
                   (sid, json.dumps(dict(id='batch', stage='imported', imported_ids=[cube], ready_ids=[]))))
    start = dict(purpose='inspect', images=1, intake_id='batch')
    guided = act('sampling_start', **start)
    assert guided['spec']['method']=='region_mean' and guided['spec']['purpose']=='inspect'
    assert guided['spec']['cube_ids']==[cube] and guided['estimated_rows']==guided['regions']==1
    assert list(guided['class_sources'].values())==[1]
    assert service.sampling.read(caller)['selected']==[dict(cube_id=cube, annotation_version_id=version)]
    from spectrumagent.extraction.sampling import StartSampling
    with pytest.raises(DataError, match='已有采样方案'):
        service.sampling.action(caller,StartSampling(kind='sampling_start',**start))
    assert service.sampling.current_card(caller)==guided
    act('sampling_cancel',review_token=guided['review_token'])
    for invalid in ({'intake_id':'old'},{'images':2}):
        with pytest.raises(DataError,match='变化'):
            service.sampling.action(caller,StartSampling(kind='sampling_start',**{**start,**invalid}))
    service.sampling.draft(sid,SamplingDraft(purpose='classify', current_batch=True))
    with connect_database(service.database) as db:
        db.execute('UPDATE dataset_intake SET document_json=? WHERE session_id=?',
                   (json.dumps(dict(id='next',stage='imported',imported_ids=[second])),sid))
    service.sampling.draft(sid,SamplingDraft(export_npz=True))
    changed=service.sampling.current_card(caller)
    assert changed['spec']['cube_ids']==[cube] and changed['spec']['purpose']=='classify'
    assert changed['spec']['export_npz'] and changed['spec']['method']=='region_mean'
    act('sampling_cancel',review_token=changed['review_token'])
    for params in ({}, {'patch_size':13}):
        preview=act('sampling_start',purpose='inspect',images=1,cube_ids=[second],method='patch_mean',**params)
        assert preview['status']=='review' and preview['spec']['cube_ids']==[second]
        assert preview['patch_preview']['size']==params.get('patch_size',preview['patch_preview']['recommended'])
        assert ('patch_size' in preview['supplied'])==bool(params)
        act('sampling_cancel',review_token=preview['review_token'])
    exact=act('sampling_start',purpose='export',images=1,cube_ids=[second])
    assert exact['spec']['cube_ids']==[second]
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==0
        db.execute('UPDATE annotation_draft SET revision=revision+1 WHERE cube_id=?',(second,))
    with pytest.raises(DataError,match='标注已变化'):
        service.sampling.action(caller,confirm(exact))
    assert service.sampling.current_card(caller)['status']=='review'


def test_blank_session_does_not_load_sampling(application):
    from test_single_loop_agent import owner, say
    from spectrumagent.agent.tool_policy import CORE_TOOLS

    model = ScriptedModel(say('你好。'))
    list(machine_for(application, owner(application), model).message(content='你好'))
    names = {t['function']['name'] for t in model.requests[0][1]}
    from spectrumagent.agent import observations, tool_catalog
    # The goal router owns goals.intent. It isn't offered for a blank message.
    unavailable = {'goals.intent', 'preprocess.preview', 'experiments.input_inspect', 'experiments.workspace_training_prepare'}
    assert names == (CORE_TOOLS | observations.READS | tool_catalog.ORCHESTRATION | {'steps.change'}) - unavailable
    discovery = next(t['function'] for t in model.requests[0][1] if t['function']['name'] == 'tools.enable_kit')
    assert 'sampling' in discovery['parameters']['properties']['group']['enum']
    assert 'experiments.sampling_draft' not in names


def test_sampling_recovery_follows_exact_card_and_completed_table(saved):
    from test_model_planning import stream
    from uuid import uuid4
    app, service, caller, *_ = saved
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    request = str(uuid4())
    body = dict(content='已保存标注，提取区域均值后再用这张表建稿，先不训练。')
    model = ScriptedModel(enable_kit('experiment','sampling'),
                          tool('experiments.sampling_draft',dict(method='region_mean')))
    pending = stream(app,sid,body,model,request)
    try:
        for kind,payload in pending:
            if kind=='step' and payload['tool']=='experiments.sampling_draft':
                assert payload['status']=='ok'
                break
        else:
            pytest.fail('没有收到采样写入回执')
    finally:
        pending.close()
    sampling = service.sampling
    card = sampling.read(caller)['card']
    assert card['status']=='review'
    empty = ScriptedModel()
    # Disconnect after commit but before the presentation or terminal reply.
    from spectrumagent.agent.llm import ChatResult
    replay = list(stream(app,sid,body,empty,request))
    assert replay[-1][0]=='done' and '待确认' in replay[-1][1]['content']
    assert not empty.requests and card['review_token'] not in str(replay)
    def recover():
        events = list(stream(app,sid,dict(recover_request_id=request),empty,str(uuid4())))
        assert not empty.requests and card['review_token'] not in str(events)
        return events[-1][1]['content']
    assert '待确认' in recover()
    assert sampling.read(caller)['card']==card
    assert sampling.action(caller,confirm(card))['status']=='running'
    for _ in range(600):
        current=sampling.read(caller)['card']
        if current['status']!='running':break
        time.sleep(.05)
    assert current['status']=='succeeded'
    assert '采样已完成' in recover() and sampling.read(caller)['card']==current
    detour = ScriptedModel(ChatResult(content='SNV 是逐条光谱标准化。',finish_reason='stop'))
    list(stream(app,sid,dict(content='先解释一下什么是 SNV。'),detour,str(uuid4())))
    def resume(messages):
        assert any(m['role']=='user' and '先不训练' in m['content'] for m in messages)
        assert card['review_token'] not in str(messages)
        assert any('verified_progress' in m.get('content','') and current['table_id'] not in m['content'] and 'verify_table' in m['content']
                   for m in messages if m['role']=='system')
        return tool('experiments.tables_list',{})
    follow = ScriptedModel(resume,ChatResult(content='已核对光谱表。',finish_reason='stop'))
    result = list(stream(app,sid,dict(content='继续刚才那个任务，先核对表。'),follow,str(uuid4())))
    assert any(k=='step' and v['tool']=='experiments.tables_list' and v['status']=='ok' for k,v in result)
    assert sampling.read(caller)['card']==current
    again=sampling.action(caller,Open(kind='sampling_open'))
    assert '已变化' in recover()
    assert list(stream(app,sid,body,empty,request))[-1][0]=='error'
    assert sampling.read(caller)['card']==again


def test_sampling_review_enables_experiment_on_reopen(saved):
    from spectrumagent.agent.session_summary import session_summary

    app, service, caller, *_ = saved
    app.state.agent_sessions.activate(caller.session_id)
    name = 'experiments.sampling_draft'
    first = ScriptedModel(enable_kit('experiment','sampling'), tool(name, {}))
    list(machine_for(app, caller.session_id, first).message(content='从已标注原图提取轻数据'))
    cold = {t['function']['name'] for t in first.requests[0][1]}
    assert name not in cold
    initial = service.sampling.read(caller)['card']
    assert initial['status'] == 'review'
    assert initial['missing'] == 'method'
    assert all(option in initial['question'] for option in ('单像元','5×5','每区域一条','聚类','CSV','NPZ'))
    detail=app.state.agent_sessions.detail(caller.session_id)
    item=next(row for row in detail['workflow_actions']['objects'] if row['domain']=='sampling' and row['kind']=='draft')
    assert item['status']=='input' and '对话' in item['note']
    assert 'confirm' not in {a['action'] for a in item['actions']}
    summary = session_summary(app.state.agent_tools.experiment_dialogue, caller.session_id)
    assert summary['pending_count'] == 1 and '采样 · 待补充' in summary['pending_json']
    assert initial['review_token'] not in str(summary)
    assert initial['review_token'] not in str(first.requests)

    again = ScriptedModel(tool(name, {}))
    events = list(machine_for(app, caller.session_id, again).message(content='重新设置采样卡'))
    assert len(again.requests) == 1
    assert name in {t['function']['name'] for t in again.requests[0][1]}
    assert any(d.get('tool') == 'experiments.sampling_presentation' for _, d in events)
    reopened = service.sampling.read(caller)['card']
    assert reopened['status'] == 'review' and reopened['review_token'] != initial['review_token']
    assert initial['review_token'] not in str(again.requests)
    with pytest.raises(DataError):
        service.sampling.action(caller, confirm(initial))
    assert service.sampling.read(caller)['card']['review_token'] == reopened['review_token']


def test_empty_sampling_form_preserves_training_draft(saved):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, service, caller, *_ = saved
    dialogue = app.state.agent_tools.experiment_dialogue
    owner = caller.session_id
    dialogue.capture(owner, '新建实验方案')
    dialogue.update(owner, DraftUpdate(expected_revision=0, name='保留的训练方案'))
    before = dialogue._read(owner)
    name = 'experiments.sampling_draft'
    model = ScriptedModel(tool(name, {}), tool(name, {}))
    events = list(machine_for(app, owner, model).message(content='从已标注原图提取轻数据'))
    assert len(model.requests) == 2
    assert name not in {t['function']['name'] for t in model.requests[0][1]}
    assert any(d.get('result_summary', {}).get('error') == 'TOOL_KIT_NOT_ENABLED' for _, d in events)
    schema = next(t['function']['parameters'] for t in model.requests[1][1] if t['function']['name'] == name)
    assert not schema.get('required')
    assert sum(d.get('tool') == name and d.get('status') == 'ok' for _, d in events) == 1
    card = service.sampling.read(caller)['card']
    assert card['status'] == 'review' and card['images'] == 1
    assert any(d.get('tool') == 'experiments.sampling_presentation' for _, d in events)
    assert events[-1][0] == 'clarify'
    assert '请选择取谱方式' in events[-1][1]['question']
    assert card['missing']=='method'
    with pytest.raises(DataError,match='请选择取谱方式'):
        service.sampling.action(caller,confirm(card))
    after = dialogue._read(owner)
    assert (after['revision'], after['document']) == (before['revision'], before['document'])


@pytest.mark.parametrize('measured', [False, True])
def test_native_external_roundtrip(saved,tmp_path,measured,client):
    app,service,caller,*_=saved
    s=service.sampling
    folder=tmp_path/'private-set'
    folder.mkdir()
    hdr=folder/'private-source.hdr'
    ann=folder/'private-label.json'
    a=np.random.default_rng(7).normal(size=(8,8,9))
    a[:4]+=5
    envi.save_image(str(hdr),a,dtype=np.float64,ext='.img',metadata={'wavelength':list(range(1100,1145,5))})
    ann.write_text(json.dumps(dict(source_hdr=str(hdr),imageHeight=8,imageWidth=8,shapes=[
        dict(label=name,shape_type='rectangle',points=[[0,i],[7,i+3]]) for name,i in [('A',0),('B',4)]])))
    args=dict(image_refs=['S1'],annotation_refs=['S2'],method='region_cluster',n_clusters=3)
    if measured:
        args['target_kind']='regression'
    model=ScriptedModel(enable_kit('experiment'),tool('experiments.sampling_draft',args))
    events=list(machine_for(app,caller.session_id,model).message(content=f'采样提取光谱 "{hdr}" 和标注 "{ann}"'))
    card=s.read(caller)['card']
    assert card['status']=='review' and card['images']==1 and card['regions']==2
    before=s.read(caller)
    assert call(client,'current',dict(session_id=caller.session_id,sampling=True))=={'card':card}
    assert s.read(caller)==before and before['external']
    assert any(d.get('tool')=='experiments.sampling_presentation' for _,d in events)
    for secret in (str(folder),hdr.name,ann.name,str(a[0,0,0]),card['review_token']):
        assert secret not in str(model.requests)
    action=confirm(card)
    if measured:
        rows=card['target_rows']
        assert len(rows)==2 and all(hdr.name in row['name'] for row in rows)
        assert all(row['key'] not in str(model.requests) for row in rows)
        targets={row['key']:value for row,value in zip(rows,[0.0,43.25])}
        for bad in ({rows[0]['key']:2}, {**targets,'other':1}):
            with pytest.raises(DataError):
                s.action(caller,action.model_copy(update=dict(regression_targets=bad)))
        action=Confirm.model_validate({**action.model_dump(),'regression_targets':targets,'target_unit':'%'})
    assert s.action(caller,action)['status']=='running'
    with pytest.raises(DataError):
        s.action(caller,action)
    for _ in range(600):
        card=s.read(caller)['card']
        if card['status']!='running':break
        time.sleep(.05)
    assert card['status']=='succeeded',card
    table=card['table_id']
    if measured:
        data=service.store.read(table)
        assert card['target_unit']=='%' and not card['counts']
        assert sorted(data.table.y)==[0.0]*3+[43.25]*3
        assert list(data.table.y)==[targets[sid+':'+rid] for sid,rid in zip(
            data.metadata.rows.source_ids,data.metadata.rows.region_ids)]
        return
    assert 'cluster_id,cluster_size' in service.store.export_readable_csv(table).decode('utf-8-sig')
    raw=service.store.download(table,'data.npz')
    with np.load(BytesIO(raw),allow_pickle=False) as data:
        assert data['X'].shape==(6,9) and set(data['y'])=={'A','B'}
        assert set(data['source_name'])=={'private-source'}
        assert sum(data['cluster_size'])==64
        assert list(data['cluster_id'])==[1,2,3]*2
        assert all(not data[key].dtype.hasobject for key in data.files)
    path=tmp_path/'export.npz'
    path.write_bytes(raw)
    body=config_for(tmp_path)
    body['train']['paths']=[str(path)]
    model_id=app.state.experiments.run(ExperimentConfig.model_validate(body))['model_id']
    inference=app.state.agent_tools.experiment_dialogue.inference.service
    config=InferenceConfig.model_validate(dict(model_id=model_id,input=dict(body['train'],wavelengths_key='wavelengths_nm')))
    with pytest.raises(DataError):
        inference.submit(caller.session_id,config,inference.inspect(config))
    from test_regression_workflow import _submit_confirmed_inference
    spec=dict(body['train'],wavelengths_key='wavelengths_nm')
    assert spec.pop('paths')==[str(path)]
    run=_submit_confirmed_inference(app.state.agent_tools.experiment_dialogue, caller.session_id, model_id, path, spec)
    assert wait(inference,model_id,run)['status']=='succeeded'


def test_native_measured_sampling_is_local_and_revision_bound(saved,client):
    from pydantic import ValidationError
    _,service,caller,cube,*_=saved
    def act(kind,**payload):
        return call(client,'prepare',dict(session_id=caller.session_id,ui_action=dict(kind=kind,**payload)))
    key=cube+':r-0001'
    with pytest.raises(ValidationError):
        SamplingDraft(target_kind='regression',regression_targets={key:10.5})
    with pytest.raises(ValidationError):
        SamplingDraft(target_kind='regression',image_refs=['S1'],annotation_refs=['S2'],regression_targets={key:10.5})
    with pytest.raises(ValidationError):
        SamplingDraft(target_kind='regression',image_refs=['S1'])
    first=act('sampling_open')
    with pytest.raises(DataError):
        service.sampling.action(caller,Confirm(kind='sampling_confirm',review_token=first['review_token'],
            ordinary_without_complete_batches=True,regression_targets={key:0.0}))
    review=act('sampling_update',review_token=first['review_token'],
        spec=dict(first['spec'],method='region_mean',target_kind='regression'))
    assert [r['key'] for r in review['target_rows']]==[key]
    previous=review
    review=act('sampling_update',review_token=previous['review_token'],
               spec=dict(previous['spec'],method='stride',step=2))
    assert previous['target_rows']==review['target_rows']
    assert review['target_rows'][0]['measurement_ref']
    assert previous['review_token']!=review['review_token']
    review=act('sampling_update',review_token=review['review_token'],spec=previous['spec'])
    payload=dict(ordinary_without_complete_batches=True,regression_targets={key:0.0},target_unit='%')
    with pytest.raises(DataError):
        service.sampling.action(caller,Confirm(kind='sampling_confirm',review_token=first['review_token'],**payload))
    act('sampling_confirm',review_token=review['review_token'],**payload)
    for _ in range(600):
        card=call(client,'current',dict(session_id=caller.session_id,sampling=True))['card']
        if card['status']!='running':break
        time.sleep(.05)
    assert card['status']=='succeeded' and card['target_unit']=='%',card
    assert not card['counts'] and 'regression_targets' not in str(card)
    assert service.store.read(card['table_id']).table.y==(0.0,)


def test_native_workspace_patch(saved,client):
    _,service,caller,cube,_,X,_=saved
    def act(kind,**payload):
        return call(client,'prepare',dict(session_id=caller.session_id,ui_action=dict(kind=kind,**payload)))
    first=act('sampling_open')
    review=act('sampling_update',review_token=first['review_token'],
               spec=dict(first['spec'],cube_ids=[cube],method='patch_mean'))
    act('sampling_confirm',review_token=review['review_token'],ordinary_without_complete_batches=True)
    for _ in range(600):
        card=call(client,'current',dict(session_id=caller.session_id,sampling=True))['card']
        if card['status']!='running':break
        time.sleep(.05)
    assert card['status']=='succeeded',card
    assert review['patch_preview']['recommended']==5 and review['estimated_rows']==1
    expected=[X.mean(axis=(0,1))]
    np.testing.assert_array_equal(service.store.read(card['table_id']).X,expected)
    url="/api/v1/agent/spectral-tables/"+card['table_id']+"/files/"
    response = client.get(url+'readable.csv')
    assert response.status_code == 200
    assert set(card['exports'])=={'csv'},card
    csv=Path(card['exports']['csv'])
    assert csv.parent==service.store.root()/'exports'/'光谱采样'
    assert csv.read_bytes()==response.content
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['content-disposition'] == 'attachment; filename="readable.csv"'
    from hashlib import sha256
    assert response.headers['x-content-sha256'] == sha256(response.content).hexdigest()
    with np.load(BytesIO(client.get(url+'data.npz').content),allow_pickle=False) as npz:
        np.testing.assert_array_equal(npz['X'],expected)
        np.testing.assert_array_equal(npz['wavelengths_nm'],[1000.,1010.])
        assert 'groups' in npz and 'cluster_id' not in npz


def test_cluster_failure_card_and_approval_boundary(saved,client):
    from spectrumagent.experiments.session_state import snapshot
    _,service,caller,*_=saved
    sampling=service.sampling
    card=sampling.action(caller,Open(kind='sampling_open'))
    card=sampling.action(caller,Update(kind='sampling_update',review_token=card['review_token'],
                         spec=SamplingDraft(method='region_cluster',n_clusters=30)))
    assert snapshot(service.database,caller.session_id,project_id=caller.project_id)['stage']=='sampling_review'
    rejected=client.post('/api/v1/agent/extractions/prepare',json=dict(session_id=caller.session_id,
        ui_action=dict(kind='sampling_confirm',review_token=card['review_token'],ordinary_without_complete_batches=False)))
    assert rejected.status_code>=400
    sampling.action(caller,confirm(card))
    for _ in range(600):
        card=sampling.read(caller)['card']
        if card['status']!='running':break
        time.sleep(.05)
    assert card['status']=='failed' and '有效像元' in card['error'] and '30' in card['error'],card


def test_download_unlabelled_project_csv(application,tmp_path):
    from test_csv_primary_store import make_csv_env,external,commit
    env=make_csv_env(application,tmp_path)
    result=commit(env,external(env,tmp_path))
    raw=env[1].store.download(result['dataset']['id'],'data.npz')
    with np.load(BytesIO(raw),allow_pickle=False) as npz:
        assert set(npz.files)=={'X','source_name'}
        assert npz['source_name'].shape==(2,)
        np.testing.assert_array_equal(npz['X'],[[1.,2.],[3.,4.]])


def test_failed_sampling_releases_slot_and_recovers_old_orphan(saved):
    from backend.database import connect_database
    app, service, caller, *_ = saved
    sampling = service.sampling
    bad = sampling.prepare(caller, SamplingDraft(method='eroded_mean', radius=20))
    with pytest.raises(DataError) as err:
        sampling.action(caller, confirm(bad))
    assert err.value.code == 'EXTRACTION_INSUFFICIENT'
    with connect_database(service.database) as db:
        assert not db.execute('SELECT 1 FROM configuration_draft_active').fetchone()
        db.execute('INSERT INTO configuration_draft_active SELECT project_id,session_id,draft_id FROM csv_user_operation WHERE session_id=?', (caller.session_id,))
    good = sampling.action(caller, Update(kind='sampling_update', review_token=bad['review_token'],
                                          spec=SamplingDraft(method='region_mean')))
    sampling.action(caller, confirm(good))
    for _ in range(600):
        card = sampling.read(caller)['card']
        if card['status'] != 'running':
            break
        time.sleep(.05)
    assert card['status'] == 'succeeded' and service.store.read(card['table_id']).X.size, card


@pytest.mark.parametrize('guard', [None, 'authorized', 'registered', 'running', 'needs_reconciliation'])
def test_csv_sampling_slot_transfer(saved, tmp_path, guard):
    from backend.database import connect_database
    from test_spectral_extraction import body
    from test_csv_primary_store import external
    app, service, caller, *_ = saved
    csv = app.state.csv_intake
    native = caller.model_copy(update={'channel': 'native-csv'})
    env = app, csv, native
    review = csv.prepare(native, external(env, tmp_path))
    with connect_database(service.database) as db:
        if guard == 'authorized':
            db.execute('UPDATE csv_user_operation SET authorized_sha256=? WHERE reference=?',
                       ('a'*64, review['operation_ref']))
        elif guard:
            db.execute('''INSERT INTO business_operation(operation_id,submission_ref,action_ref,owner_session_id,
                authorization_source,kind,payload_sha256,status,created_at,updated_at)
                VALUES ('id','ref','action',?,'user','sampling','hash',?,'now','now')''', (caller.session_id, guard))
    request = body(saved).model_copy(update={'standalone': True, 'new_import_intent': True})
    if guard:
        with pytest.raises(DataError) as error:
            service.prepare(caller, request)
        assert error.value.code == 'DRAFT_ACTIVE_EXISTS'
        assert csv.drafts.active(caller.project_id, caller.session_id).provider_id == 'csv.primary_intake'
        return
    assert service.prepare(caller, request)['draft']['status'] == 'ready'
    from uuid import uuid4
    with pytest.raises(DataError) as unbound:
        service.sampling.save(caller, {'card': {'status': 'running', 'review_token':str(uuid4())}})
    assert unbound.value.code == 'CSV_REVIEW_STALE'
    service.sampling.prepare(caller, SamplingDraft(method='region_mean'))
    state = service.sampling.read(caller)
    state['card']['status'] = 'running'
    service.sampling.save(caller, state)
    with pytest.raises(DataError) as error:
        csv.prepare(native, external(env, tmp_path))
    assert error.value.code == 'DRAFT_ACTIVE_EXISTS'
    state['card']['status'] = 'review'
    service.sampling.save(caller, state)
    assert csv.prepare(native, external(env, tmp_path))['draft']['status'] == 'ready'


def test_chat_csv_review_can_commit_after_sampling(saved, tmp_path):
    from spectrumagent.agent.tools.experiments import CsvImportDraft
    from test_chat_csv_import import fixture_csv, VALUES
    app, service, caller, *_ = saved
    base = app.state.agent_tools.experiment_dialogue
    sid = caller.session_id
    path, *_ = fixture_csv(tmp_path, labels=False)
    base.capture(sid, f'导入 "{path}"')
    args = CsvImportDraft(source_ref='S1', unlabeled_confirmed=True, **VALUES)
    assert base.csv_import.inspect(sid, args, draft=True)['ready']
    review = base.csv_import.read(sid, 'S1')['card']
    sampling = service.sampling
    initial = sampling.prepare(caller, SamplingDraft(method='region_mean'))
    sampling.action(caller, confirm(initial))
    for _ in range(600):
        card = sampling.read(caller)['card']
        if card['status'] != 'running':
            break
        time.sleep(.05)
    assert card['status'] == 'succeeded', card
    imported = base.csv_import.confirm(sid, review['operation_ref'], review['review_token'])
    assert imported['table_id'] != card['table_id'] and imported['row_count'] == 8


def test_scoped_sampling_reopens_preserving_training_and_hiding_local_rows(saved):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from test_model_planning import run, steps
    app, service, caller, *_ = saved
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    dialogue=app.state.agent_tools.experiment_dialogue
    dialogue.capture(sid, '新建实验方案')
    dialogue.update(sid, DraftUpdate(expected_revision=0, name='已有方案'))
    before=dialogue._read(sid)
    name='experiments.sampling_draft'
    first=ScriptedModel(enable_kit('experiment','sampling'),tool(name,dict(target_kind='regression')))
    assert name in steps(run(app,sid,'用已保存标注准备含量回归采样。',first))
    card=service.sampling.read(caller)['card']
    assert card['status']=='review' and len(card['target_rows'])==1
    reopened=ScriptedModel(tool(name,dict(method='region_mean')))
    events=run(app,sid,'把刚才的采样改为每个区域取均值，保留目标。',reopened)
    assert name in steps(events) and len(reopened.requests)==1,events[-1]
    next_card=service.sampling.read(caller)['card']
    assert next_card['review_token']!=card['review_token']
    assert next_card['spec']['target_kind']=='regression' and next_card['spec']['method']=='region_mean'
    assert next_card['target_rows']==card['target_rows']
    for secret in (card['target_rows'][0]['key'],card['review_token'],'regression_targets','target_rows'):
        assert secret not in str(reopened.requests)
    assert dialogue._read(sid)['document']==before['document'] and dialogue._read(sid)['revision']==before['revision']


def test_read_then_sampling_draft(saved):
    app, service, caller, *_ = saved
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    model = ScriptedModel(tool('workspace.current', {}), enable_kit('experiment', 'sampling'),
                          tool('experiments.sampling_draft', {}))
    events = list(machine_for(app, sid, model).message(content='核对已保存标注并打开采样方案'))
    assert any(e == 'step' and d['tool'] == 'experiments.sampling_presentation'
               for e, d in events), str(events)[-650:]
    assert service.sampling.read(caller)['card']['status'] == 'review'


def test_measurements_follow_effective_pixels_not_roi_order():
    from types import SimpleNamespace
    from spectrumagent.extraction.sampling import measurement_refs
    raster = SimpleNamespace(source_id='source', paths={'source/header':'a/x.hdr','source/data':'a/x.dat',
        'annotation/annotation.json':'a/x.json'}, parts={'source/header':'h','source/data':'d'},
        snapshot=SimpleNamespace(document={'classes':[{'name':'a'}, {'name':'b'}]}))
    def refs(owners, labels=(0,1)):
        raster.snapshot.document['regions']=[dict(region_id=str(i),op='add',class_index=label)
                                             for i,label in enumerate(labels)]
        return measurement_refs(raster, np.array(owners), [
            dict(region_id=str(i)) for i in range(len(labels))], True)
    a = refs([0,0,1,1])
    assert refs([1,1,0,0], (1,0)) == {'0':a['1'], '1':a['0']}
    split = refs([0,2,1,1], (0,1,0))
    assert split['1']==a['1'] and a['0'] not in split.values()
    assert refs([0,0,0,0])['0'] not in a.values()
    assert refs([0,0,1,1], (1,1))['0'] != a['0']
    raster.parts['source/data']='other'
    assert set(a.values()).isdisjoint(refs([0,0,1,1]).values())
    raster.parts['source/data']='d'
    raster.paths['source/header']='b/x.hdr'
    assert set(a.values()).isdisjoint(refs([0,0,1,1]).values())


def test_goal_driven_sampling_followup_keeps_scope(saved):
    app,service,caller,cube,*_=saved
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    name='experiments.sampling_draft'
    first=ScriptedModel(enable_kit('experiment','sampling'),tool(name,dict(purpose='inspect',cube_ids=[cube])))
    events=list(machine_for(app,sid,first).message(content='我想看这些已标注区域的光谱差异，先帮我选取谱方法'))
    card=service.sampling.current_card(caller)
    assert card['status']=='review' and card['spec']['method']=='region_mean'
    assert card['estimated_rows']==card['regions'] and events[-1][0]=='clarify'
    second=ScriptedModel(tool(name,dict(method='region_median',export_npz=True)))
    list(machine_for(app,sid,second).message(content='改为中位数，再给我一份 NPZ'))
    review=service.sampling.current_card(caller)
    assert review['spec']['method']=='region_median' and review['spec']['purpose']=='inspect'
    assert review['spec']['export_npz'] and review['spec']['cube_ids']==[cube]
    assert card['review_token'] not in str(second.requests)
    assert 'inspect' in str(second.requests)
    assert not review.get('table_id')
    with pytest.raises(DataError):
        service.sampling.action(caller,confirm(card))


def test_chat_sampling_questions_followup_export_and_cancel(saved,client):
    app,service,caller,cube,*_=saved
    sampling=service.sampling
    sid=caller.session_id
    app.state.agent_sessions.activate(sid)
    name='experiments.sampling_draft'
    first=ScriptedModel(enable_kit('experiment','sampling'),tool(name,dict(
        method='patch_mean',max_per_class=4,export_npz=True,cube_ids=[cube])))
    events=list(machine_for(app,sid,first).message(content='指定图片用块均值，每类最多四条，同时保存 NPZ'))
    card=sampling.read(caller)['card']
    assert 'missing' not in card and '5×5' in events[-1][1]['question']
    assert card['patch_preview']['recommended']==5 and card['status']=='review'
    assert 'patch_size' not in card['supplied']
    second=ScriptedModel(tool(name,dict(patch_size=3)))
    events=list(machine_for(app,sid,second).message(content='用三乘三'))
    review=sampling.read(caller)['card']
    assert 'missing' not in review and '「确认采样」' in events[-1][1]['question']
    assert review['spec']['max_per_class']==4 and review['spec']['cube_ids']==[cube]
    assert review['spec']['export_npz'] and review['spec']['patch_size']==3
    assert 'patch_size' in str(second.requests) and card['review_token'] not in str(second.requests)
    assert 'patch_estimate' in str(second.requests) and 'patch_positions' not in str(second.requests)
    assert sampling.action(caller,confirm(review))['status']=='running'
    with pytest.raises(DataError):sampling.action(caller,confirm(review))
    for _ in range(600):
        result=sampling.read(caller)['card']
        if result['status']!='running':break
        time.sleep(.05)
    assert result['status']=='succeeded' and set(result['exports'])=={'csv','npz'},result
    table=service.store.read(result['table_id'])
    from test_single_loop_agent import say
    next_turn=ScriptedModel(say('可以用刚才的光谱表。'))
    list(machine_for(app,sid,next_turn).message(content='刚采样的这张表下一步怎么做？'))
    assert result['table_id'] not in str(next_turn.requests[0][0]) and 'sampled_table' in str(next_turn.requests[0][0])
    assert result['review_token'] not in str(next_turn.requests[0][0])
    assert result['exports']['csv'] not in str(next_turn.requests[0][0])
    with np.load(result['exports']['npz'],allow_pickle=False) as data:
        np.testing.assert_array_equal(data['X'],table.X)
    csv=Path(result['exports']['csv'])
    assert csv.read_bytes()==service.store.export_readable_csv(result['table_id'])
    # The table remains valid when a file already exists, and the file is not replaced.
    copy=dict(result)
    sampling.export(copy,table)
    assert copy['status']=='succeeded' and copy['export_failed']==['CSV','NPZ']
    assert csv.read_bytes()==service.store.export_readable_csv(result['table_id'])
    sampling.draft(sid,SamplingDraft(method='region_cluster'))
    incomplete=sampling.read(caller)['card']
    assert incomplete['missing']=='n_clusters'
    sampling.draft(sid,SamplingDraft(n_clusters=2))
    revised=sampling.read(caller)['card']
    assert 'missing' not in revised
    from spectrumagent.extraction.sampling import Cancel
    with pytest.raises(DataError):
        sampling.action(caller,Cancel(kind='sampling_cancel',review_token=incomplete['review_token']))
    assert call(client,'prepare',dict(session_id=sid,ui_action=dict(kind='sampling_cancel',
        review_token=revised['review_token'])))=={'status':'cancelled'}
    assert not sampling.read(caller).get('card')
    assert app.state.agent_sessions.detail(sid)['workflow_state']['sampling'] is None
    assert csv.is_file() and service.store.read(result['table_id']).X.shape==table.X.shape


def test_sampling_progress_while_confirming_computing_and_exporting(saved,client,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from spectrumagent.extraction import inputs, kernel

    _,service,caller,*_=saved
    sampling=service.sampling
    card=sampling.prepare(caller,SamplingDraft(method='region_mean'))
    query=dict(session_id=caller.session_id,sampling=True)
    def read():
        return call(client,'current',query)['card']

    def pause(obj,name):
        original=getattr(obj,name)
        started,release=Event(),Event()
        def blocked(*args,**kwargs):
            started.set()
            assert release.wait(20)
            return original(*args,**kwargs)
        monkeypatch.setattr(obj,name,blocked)
        return started,release

    verify=pause(inputs,'digest')
    extract=pause(kernel,'add_spectrum')
    export=pause(service.store,'write_readable_csv')
    with ThreadPoolExecutor(1) as pool:
        pending=pool.submit(sampling.action,caller,confirm(card))
        try:
            assert verify[0].wait(10)
            progress=read()['progress']
            assert progress['stage']=='verify' and progress['completed']==0 and progress['total']==1
            assert not pending.done()
            verify[1].set()
            assert pending.result(timeout=15)['status']=='running'
            assert extract[0].wait(15)
            progress=read()['progress']
            assert progress['stage']=='extract' and progress['total']==1
            assert 'progress' not in sampling.read(caller)['card']
            extract[1].set()
            assert export[0].wait(15)
            assert read()['progress']['stage']=='export'
        finally:
            for _,release in (verify,extract,export):
                release.set()
    for _ in range(200):
        result=read()
        if result['status']!='running':break
        time.sleep(.05)
    assert result['status']=='succeeded' and 'progress' not in result
    assert Path(result['exports']['csv']).is_file()
    assert not sampling.progress


@pytest.mark.parametrize('return_before_read',[False,True])
def test_sampling_project_read_survives_chat_switch(saved,return_before_read):
    app,service,caller,*_=saved
    sessions=app.state.agent_sessions
    sid=caller.session_id
    other=sessions.create(project_id=caller.project_id)['id']
    sessions.activate(sid)
    def switch(messages):
        sessions.activate(other)
        if return_before_read:
            sessions.activate(sid)
        return tool('workspace.current', {})
    model=ScriptedModel(tool('datasets.list',{}),switch,enable_kit('experiment','sampling'),
                        tool('experiments.sampling_draft',{}))
    from test_model_planning import run
    epoch=sessions.annotation_epoch
    events=run(app,sid,'核对工作台标注后提取光谱',model)
    assert any(k=='step' and v['tool']=='workspace.current' and v['status']=='ok' for k,v in events)
    assert service.sampling.read(caller)['card']['missing']=='method'
    assert sessions.active_session==(sid if return_before_read else other)
    assert not service.sampling.read(service.sampling.caller(other))
    # Transient annotation references still expire even when switching back.
    with pytest.raises(DataError,match='会话已切换'):
        sessions.require_active(sid,epoch)


def test_sampling_hashes_raw_once_per_locked_phase(saved,monkeypatch):
    app,service,caller,*_,folder=saved
    from spectrumagent.csv_store import store as csv_store
    from dataclasses import replace
    verified=[]
    original_check=csv_store.verify_support
    def check(doc,support):
        verified.append(doc.identity.artifact_id)
        return original_check(doc,support)
    monkeypatch.setattr(csv_store,'verify_support',check)
    raw=folder/'image.dat'
    opens=[]
    original=Path.open
    def observe(path,mode='r',*args,**kwargs):
        if mode=='rb' and path==raw:
            opens.append(path)
        return original(path,mode,*args,**kwargs)
    monkeypatch.setattr(Path,'open',observe)
    sampling=service.sampling
    card=sampling.prepare(caller,SamplingDraft(method='region_mean'))
    draft_reads=len(opens)
    sampling.action(caller,confirm(card))
    for _ in range(400):
        result=sampling.read(caller)['card']
        if result['status']!='running':break
        time.sleep(.05)
    assert result['status']=='succeeded'
    assert (draft_reads,len(opens)-draft_reads)==(1,2)
    # Viewing and copying the published table do not reread the image. A
    # scientific read still detects a same-size edit outside the lock window.
    from spectrumagent.spectral_tables import SpectralTables
    from spectrumagent.spectral_viewer import TableViewerRequest, view_table
    table=result['table_id']
    store=service.store
    assert verified==[table]
    folder=store.root()/'spectra'/table
    bundle=store._bundle(folder,store.plan(table))
    with csv_store.sampling_publication():
        store.validate(bundle)
        store.validate(bundle)
        assert verified==[table,table]
        changed=json.loads(bundle.evidence)
        changed['support'][0]['pixels']=[]
        with pytest.raises(ValueError):
            store.validate(replace(bundle,evidence=csv_store.json_bytes(changed)))
        assert len(verified)==3

    decodes=[]
    decode=csv_store.decode_csv
    def track(content,doc):
        decodes.append(len(content))
        return decode(content,doc)
    monkeypatch.setattr(csv_store,'decode_csv',track)
    with csv_store.training_table_reads():
        first=store.read(table,cache=False)
        row_id=first.table.row_info[0]['row_id']
        first.table.row_info[0]['row_id']='changed'
        first.metadata.rows.row_ids[0]='changed'
        second=store.read(table,cache=False)
        assert second.table.row_info[0]['row_id']==second.metadata.rows.row_ids[0]==row_id
        assert len(decodes)==1 and verified[-1]==table and len(verified)==4
        with pytest.raises(ValueError,match='CSV_CONTENT_DIGEST_MISMATCH'):
            store.validate(replace(bundle,csv=b'X'+bundle.csv[1:]))
    with csv_store.training_table_reads():
        store.read(table,cache=False)
        assert len(decodes)==3
        with raw.open('r+b') as stream:
            stream.write(b'changed')
        with pytest.raises(DataError) as live:
            store.read(table,cache=False)
        assert live.value.code=='CSV_SOURCE_CHANGED' and len(decodes)==3
    opens.clear()
    view=view_table(SpectralTables(app.state.experiments.paths),TableViewerRequest(mode='viewer',table_id=table))
    assert view['stats']['n_rows']==result['shape'][0]
    assert store.export_readable_csv(table)==Path(result['exports']['csv']).read_bytes()
    with np.load(BytesIO(store.export_npz(table))) as arrays:
        assert list(arrays['X'].shape)==result['shape']
    assert not opens
    with pytest.raises(DataError) as error:
        store.read(table)
    assert error.value.code=='CSV_SOURCE_CHANGED'
    published=store.root()/'spectra'/table/'data.csv'
    published.write_bytes(published.read_bytes()+b' ')
    with pytest.raises(DataError) as error:
        store.read_snapshot(table)
    assert error.value.code=='CSV_AUTHORITY_CHANGED'


def test_sampling_rechecks_do_not_restart_progress():
    from spectrumagent.csv_store.progress import inputs,stage,tracking
    active={}
    with tracking(active,'review','检查采样方案',input_label='锁定本次采样输入'):
        source=[1,2]
        assert list(inputs(source,'张'))==source
        assert 'completed' not in active['review']
        stage('publish','校验并保存光谱表')
        assert list(inputs(source,'张'))==source
        assert active['review']==dict(stage='publish',label='校验并保存光谱表')
    assert not active


def test_sampling_digest_scope_is_exclusive_and_released_on_error(tmp_path):
    from spectrumagent.exports.common import digest,pinned_source_digests
    from spectrumagent.extraction.inputs import readonly_pin
    raw=tmp_path/'raw.dat'
    raw.write_bytes(b'first')
    with pytest.raises(RuntimeError):
        with pinned_source_digests():
            expected=digest(raw,pin=readonly_pin)
            with pytest.raises(PermissionError):
                raw.write_bytes(b'other')
            assert digest(raw)==expected
            raise RuntimeError('cancel')
    raw.write_bytes(b'other')
    assert digest(raw)!=expected


@pytest.mark.parametrize('size',[3,5,7])
def test_v2_matches_best_regular_grid_and_preserves_holes(size):
    from spectrumagent.extraction.patches import origins
    rng=np.random.default_rng(125)
    for _ in range(16):
        mask=rng.uniform(size=(19,22))>.042
        actual=list(origins(mask,size))
        alternatives=[[(r,c) for r in range(y,20-size,size) for c in range(x,23-size,size)
                       if mask[r:r+size,c:c+size].all()] for y in range(size) for x in range(size)]
        assert actual in alternatives and len(actual)==max(map(len,alternatives))
        assert actual==list(origins(mask,size))
    assert list(origins(np.ones((5,5),bool),3))==[(1,1)]


def test_patch_plan_caps_filtered_pixels_and_minority_coverage():
    from spectrumagent.extraction.sampling import patch_plan
    from spectrumagent.extraction import patches
    from spectrumagent.exports.region_map import replay
    X=np.arange(24*12*2,dtype=float).reshape(24,12,2)
    X[2,2,:]=np.nan
    source=raster(X,regions=[region('r-0001','add',[[i,0,12] for i in range(12)]),
                             region('r-0002','add',[[i,0,7] for i in range(12,19)],1),
                             region('r-0003','add',[[i,0,9] for i in range(19,24)])])
    owner,index=replay(source.snapshot.document,source.source_id,X.shape)
    items=list(patches.regions(source,owner,index,owner>=0))
    spec=SamplingDraft(method='patch_mean',patch_size=3,max_per_region=4,max_per_class=3,finite_spectrum=True)
    preview,positions,used=patch_plan([source],items,spec)
    assert preview['recommended']==5 and preview['rows']==6
    method=declaration('patch_mean',spec.params())
    selected=selections([source],method)
    rows,points=compute(selected,method,block_bytes=32)
    assert positions==[[p[0] for p in points]] and len(used)==preview['covered']
    assert len(points)==preview['rows'] and len({tuple(p) for block in points for p in block})==9*len(points)
    for row,block in zip(rows,points):
        y,x=block[0]
        assert len(set(owner[i,j] for i,j in block))==1
        assert np.isfinite(row).all()
        np.testing.assert_array_equal(row,X[y:y+3,x:x+3].mean((0,1)))


def test_preview_bound_to_review_and_no_too_large_fallback(saved,client):
    import base64
    from PIL import Image
    _,service,caller,cube,*_=saved
    s=service.sampling
    first=s.prepare(caller,SamplingDraft(method='patch_mean',patch_size=3,cube_ids=[cube]))
    query=dict(session_id=caller.session_id,review_token=first['review_token'],image_index=0)
    images=call(client,'current',query)
    layer=np.asarray(Image.open(BytesIO(base64.b64decode(images['overlay']))).convert('RGBA'))
    assert layer.shape==(5,5,4) and np.array_equal(layer[:,:,3]>0,np.pad(np.ones((3,3),bool),1))
    assert 'patch_positions' not in first and 'overlay' not in json.dumps(s.read(caller))
    large=s.action(caller,Update(kind='sampling_update',review_token=first['review_token'],
                   spec=SamplingDraft(method='patch_mean',patch_size=13,cube_ids=[cube])))
    assert large['estimated_rows']==0 and large['patch_preview']['recommended']==5
    assert client.post('/api/v1/agent/extractions/current',json=query).status_code>=400
    with pytest.raises(DataError,match='没有可采样'):
        s.action(caller,confirm(large))


def test_patch_catalog_preserves_legacy_grid_identity():
    from spectrumagent.operator_catalog import describe, catalog
    current=next(row for row in catalog('extraction.image') if row['op']=='patch_mean')
    assert current['version']==2 and current['identity']['implementation_version']=='2'
    legacy=describe('extraction.image','patch_mean',version=1)
    assert legacy['version']==1 and legacy['identity']['implementation_version']=='1'
    assert not describe('extraction.image','region_mean',version=2)['implemented']


def test_sampling_preset_bounds_and_validation():
    from spectrumagent.experiments.sampling_preset import compare
    from spectrumagent.extraction.sampling import StartSampling
    from spectrumagent.data import DataError
    from pydantic import ValidationError
    for method, n in [('patch_mean', 2), ('patch_mean', 12), ('region_mean', 5)]:
        with pytest.raises(ValidationError):
            StartSampling(kind='sampling_start', purpose='inspect', images=1, cube_ids=['a'], method=method, patch_size=n)
    for preset in ['l2', 'snv']:
        with pytest.raises(DataError):
            compare(np.zeros(4), preset)
        with pytest.raises(DataError):
            compare([1., np.nan], preset)
    assert compare([3.,4.],'l2')['processed']==[.6,.8]
    preview=compare(np.arange(4096.),'snv')
    assert len(preview['bands'])==1024 and preview['bands'][0]==1 and preview['bands'][-1]==4096
