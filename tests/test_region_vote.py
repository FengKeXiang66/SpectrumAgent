"""Synthetic published archives. No model file, training or inference worker."""
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image
import pytest

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments import inference_report, region_vote, source_use, sources, workspace_evidence
from spectrumagent.experiments.service import encode, write_json, save_arrays
from spectrumagent.experiments.vote_archive import RegionVotes, checksum
from spectrumagent.storage import guard
from test_sidebar_actions import configured, image, workspace, actions


def test_sparse_classes_ties_and_exclusions():
    values = np.array([[4]*4+[5]*3+[8000]*3+[5,4,0,0,0,0,8000,4]], np.int64)
    valid = values != 0
    reason = (~valid).astype(np.uint8)
    mask = np.array([[2**35]*10+[9,9,9,10,11,11,11,0]], np.int64)
    classes = ['4','5','8000','0']
    rows, planes = region_vote.vote(values, valid, reason, mask, classes)
    tie, empty, rare, win = rows
    assert win['counts']=={'4':4,'5':3,'8000':3,'0':0} and win['winner']=='4'
    assert win['top_share']==.4 and win['margin_share']==.1
    assert tie['status']=='tie' and tie['winner'] is None and tie['margin']==0
    assert empty['status']=='empty' and empty['winner'] is None and empty['top_share'] is None
    assert all(v is None for v in empty['shares'].values())
    assert rare['coverage']==1/3 and rare['margin']==1 and rare['winner']=='8000'
    assert planes['class_valid'].sum()==11 and planes['vote_mask'].sum()==13
    assert planes['region_class'][0,-3]==0 and planes['display_class'][0,-3]==8000
    assert planes['region_status'][0,-1]==0
    zero, a = region_vote.vote(np.zeros((1,1),int),np.ones((1,1),bool),np.zeros((1,1),int),
                               np.ones((1,1),int),classes)
    assert zero[0]['winner']=='0' and a['class_valid'].all()
    for bad in (reason+1, reason[:,:-1], reason.astype(float)):
        with pytest.raises(DataError):
            region_vote.vote(values,valid,bad,mask,classes)
    with pytest.raises(DataError):
        region_vote.vote(values,valid,reason,mask,['4','5'])
    with pytest.raises(DataError):
        region_vote.vote(values,valid,reason,mask.T,classes)


def test_crop():
    grid = np.array([[0,1,0],[0,1,0],[0,0,2]])
    assert region_vote.align(grid,[3,3],[0,2,1,3]).tolist()==[[1,0],[1,0]]
    with pytest.raises(DataError):
        region_vote.align(grid,[3,3],[1,3,1,3])


def entry(data):
    return dict(bytes=len(data),sha256=checksum(data))


def synthetic(env, *, wrong=False, labels=1, crop=False, new_image=False, independent=False, model_hash='b'*64):
    service, sid, _, cube, version, app = env
    paths = service.paths
    model, run = str(uuid4()), str(uuid4())
    parent = paths.experiment_archive/model
    folder = parent/'inferences'/run
    guard.mkdir(folder,parents=True)
    roi = paths.exports/'workspace-training'/str(uuid4())/(cube+'.npz')
    guard.mkdir(roi.parent,parents=True)
    ds,_ = service.runner.registry.get(cube)
    h,w = ds.shape[:2]
    header, binary = str(ds.header_path),str(ds.data_path)
    header_hash, binary_hash = (checksum(Path(p).read_bytes()) for p in (header,binary))
    regions = np.array([[4,4,4,4],[4,4,4000,4000],[5,5,5,0]],np.int64)
    raw = np.array([[4,4,4,5],[5,0,4,5],[0,0,0,4]],np.int64)
    if (h,w)!=(3,4):
        y,x = np.indices((h,w))
        regions = np.zeros((h,w),np.int32)
        raw = np.zeros((h,w),np.int64)
        rng = np.random.default_rng(71)
        for i in range(32):
            u,v = x-(i%8+.5)*w/8,y-(i//8+.5)*h/4
            angle = rng.uniform(-1,1)
            a,b = np.cos(angle),np.sin(angle)
            inside = ((u*a+v*b)/24)**2+((v*a-u*b)/16)**2<=1
            regions[inside]=i+1
            values = rng.choice([4,5,4000],size=int(inside.sum()))
            values[:int(len(values)*.62)] = [4,5,4000][i%3]
            rng.shuffle(values)
            if i==11:
                values[:]=0
                values[:400]=4
                values[400:800]=5
            if i==5:
                values[:]=0
            raw[inside]=values
    save_arrays(roi, annotation_regions=regions, region_map=(regions>0).astype(int),
                label_map=np.full(regions.shape,labels))
    with connect_database(service.database) as db:
        project = projects.current(db)
        projects.register(db,'experiment',model)
        sha = db.execute('SELECT document_sha256 FROM annotation_confirmation_state WHERE cube_id=?',(cube,)).fetchone()[0]
        row = dict(cube_id=cube, header_hash=header_hash, source_hash=binary_hash, roi_ref='S3',
                   annotation_version=version, annotation_sha256=sha,registry_version=workspace_evidence.registry_version(db,cube),
                   roi_sha256=checksum(roi.read_bytes()))
        purpose = 'independent_test' if independent else 'fit'
        source_use.insert(db,project,model,row,purpose,source_use.digest(row),source_use.tokens(row))
    config = dict(name='合成分类',test_usage='none',classes={'4':'靛蓝','5':'琥珀','4000':'青绿'},train=dict(kind='roi_images',evaluation_unit='region',members=[
        dict(header_path=header,data_path=binary,roi_path=str(roi))]),
        workspace_evidence=dict(selection=[row],sides=dict(train=['S3'],test=[])))
    if independent:
        config.update(test_usage=purpose, test=config['train'], train=dict(kind='npz',evaluation_unit='spectrum'))
        config['workspace_evidence']['sides'] = dict(train=[], test=['S3'])
    if new_image:
        config.pop('workspace_evidence')
        config['train']=dict(kind='npz',evaluation_unit='spectrum')
    write_json(roi.parent/'manifest.json', dict(masks={roi.name:row['roi_sha256']}))
    write_json(parent/'sources.json',{
        header:dict(path=header,sha256=header_hash), binary:dict(path=binary,sha256=binary_hash),
        str(roi):dict(path=str(roi),sha256=row['roi_sha256'],annotation_snapshot_id=roi.parent.name)})
    record = dict(model_id=model,experiment_id=model,status='succeeded',task_type='classification',
                  config=config,config_sha256=checksum(encode(config).encode()),model_sha256=model_hash,
                  artifacts={'sources.json':entry((parent/'sources.json').read_bytes())})
    write_json(parent/'result.json',record)
    write_json(parent/'status.json',dict(status='succeeded'))
    result = dict(model_id=model,run_id=run,model_sha256=record['model_sha256'],kind='envi',task_type='classification',
                  evaluation_unit='region',note='独立合成归档',files=[],classes=config['classes'],
                  colors={'4':'#397ff4','5':'#ed8924','4000':'#12b779'})
    review = dict(model_sha256=record['model_sha256'],files=[],images={},sources={})
    table = {}
    for i in range(2):
        hdr = str(Path(header).parent.parent/f'copy{i}'/Path(header).name)
        dat = str(Path(hdr).with_suffix('.dat'))
        review['files'].append(hdr)
        info = review['images'][hdr] = dict(path=dat,shape=list(ds.shape))
        table[hdr] = dict(path=hdr,sha256=header_hash)
        table[dat] = dict(path=dat,sha256='f'*64 if wrong else binary_hash)
        pred = raw if not i else np.where(raw==4,5,raw)
        valid = pred!=0
        reason = (~valid).astype(np.uint8)*3
        extra = {}
        if crop:
            info['region']=dict(mode='box',row_start=0,row_end=h,col_start=0,col_end=w,shape=[h,w],full_shape=[h,w])
            extra = dict(crop_box=np.array([1,h,0,w]),full_shape=np.array([h,w]))
        save_arrays(folder/f'{i}.npz',prediction_map=pred, valid_mask=valid,exclusion_reason=reason, **extra)
        for suffix, pixels in [('',pred),('_input',regions)]:
            rgb=np.full((h,w,3),[10,17,25],np.uint8)
            for k,color in result['colors'].items():
                rgb[pixels==int(k)]=tuple(bytes.fromhex(color[1:]))
            if suffix:
                rgb[regions>0]=np.random.default_rng(7).integers(85,180,((regions>0).sum(),3))
            (folder/f'{i}{suffix}.png').write_bytes(region_vote.png(Image.fromarray(rgb)))
        result['files'].append(dict(file_index=i,name=Path(header).name,relative_path=f'合成批次 {i+1}/影像.hdr',
            total=pred.size,classified=int(valid.sum()),excluded=int((~valid).sum()),shape=[h,w],region=info.get('region'),
            preview_wavelengths_nm=[660,550,480],counts={k:int((pred==int(k)).sum()) for k in config['classes']}))
    write_json(folder/'review.json',review)
    write_json(folder/'sources.json',table)
    write_json(folder/'config.json',dict(model_id=model,input=dict(kind='envi',region=info.get('region'))))
    result['artifacts']={p.name:entry(p.read_bytes()) for p in folder.iterdir()}
    write_json(folder/'result.json',result)
    state=dict(model_id=model,run_id=run,owner_session_id=sid,project_id=project,revision=1,status='succeeded',
               started_at=1.,finished_at=2.,total_files=2,kind='envi',result_sha256=inference_report.result_digest(result))
    write_json(folder/'status.json',state)
    with connect_database(service.database) as db:
        sources.published(db,record)
        db.execute("""INSERT INTO experiment_inference_task
            (run_id,session_id,model_id,status,project_id,revision,started_at,state_json)
            VALUES(?,?,?,'succeeded',?,1,1,?)""",(run,sid,model,project,json.dumps(state)))
    return result, folder, roi


def test_archive(actions, monkeypatch, tmp_path):
    service, sid, _, cube, _, app = actions
    def blocked(*args,**kwargs):
        raise AssertionError('raw or model access')
    result, folder, roi = synthetic(actions)
    model, run = result['model_id'], result['run_id']
    api = app.state.agent_tools.experiment_dialogue.inference.service
    monkeypatch.setattr(service.runner.registry,'readable',blocked)
    monkeypatch.setattr(api.experiments.archive,'load_model',blocked)
    monkeypatch.setattr(api,'_image',blocked)
    def originals():
        return {p.name:checksum(p.read_bytes()) for p in folder.iterdir()}
    before = originals()
    url = f'/api/v1/agent/sessions/{sid}/experiment-history/{model}/inferences/{run}/region-votes/'
    client = TestClient(app)
    assert client.get(url+'0').status_code==401
    client.headers['Authorization']='Bearer '+app.state.testing_identity.token
    assert client.get(url+'2').is_error
    other = app.state.agent_sessions.create()['id']
    assert client.get(url.replace(sid,other)+'0').is_error
    assert client.get(url+'0?path=bad').is_error
    a = client.get(url+'0')
    assert a.status_code==200, a.text
    assert 'details' not in a.json()
    key = a.json()['key']
    assert client.post(url+'0',json=dict(expected=key,path='bad')).is_error
    assert client.post(url+'0',json=dict(expected='0'*64)).is_error
    def generate():
        reply = client.post(url+'0',json=dict(expected=key))
        assert reply.status_code==200, reply.text
        return reply.json()
    value = generate()
    assert generate()==value==RegionVotes(api).request(sid,model,run,0)
    assert [row['status'] for row in value['details']]==['winner','empty','tie']
    response = client.get(url+'0/export',params=dict(expected=key))
    assert response.status_code==200 and checksum(response.content)==value['sha256']
    (tmp_path/'export.zip').write_bytes(response.content)
    with ZipFile(BytesIO(response.content)) as bundle:
        assert Image.open(BytesIO(bundle.read('whole.png'))).size==(4,3)
        assert len(bundle.read('regions.csv').decode('utf-8-sig').splitlines())==4
        assert json.loads(bundle.read('manifest.json'))['binding']['run_id']==run
        with np.load(BytesIO(bundle.read('regions.npz')),allow_pickle=False) as out:
            assert out['class_valid'].sum()==5 and out['display_class'][1,1]==4
    second = client.get(url+'1').json()['key']
    assert client.post(url+'1',json=dict(expected=second)).json()['details'][0]['winner']=='5'
    assert value['details'][0]['winner']=='4' and second!=key and before==originals()
    print('archive',tmp_path,'sha256',value['sha256'],'parent unchanged',before==originals(),value['details'])
    with connect_database(service.database) as db:
        assert db.execute("SELECT count(*) FROM source_identity WHERE kind='region_vote'").fetchone()[0]==2
        db.execute('UPDATE annotation_draft SET revision=revision+1 WHERE cube_id=?',(cube,))
    assert client.post(url+'0',json=dict(expected=key)).is_error
    assert client.get(url+'0/export',params=dict(expected=key)).is_error


def test_binding_and_label_invariance(actions):
    api = actions[5].state.agent_tools.experiment_dialogue.inference.service
    answers = []
    for label in (4,5):
        result, folder, roi = synthetic(actions,labels=label)
        args = (actions[1],result['model_id'],result['run_id'],0)
        request = RegionVotes(api).request
        key = request(*args)['key']
        answers.append(request(*args,expected=key)['details'])
        (folder/'0.npz').write_bytes(b'changed')
        with pytest.raises(DataError):
            request(*args,expected=key)
    assert answers[0]==answers[1]
    for mode in ('wrong','crop','corrupt','manifest'):
        result,folder,roi=synthetic(actions,wrong=mode=='wrong',crop=mode=='crop')
        args=(actions[1],result['model_id'],result['run_id'],0)
        if mode=='corrupt':
            roi.write_bytes(b'changed')
        if mode=='manifest':
            (roi.parent/'manifest.json').write_bytes(b'{}')
        with pytest.raises(DataError):
            request(*args,expected=request(*args)['key'])


def test_new_image_and_revocation(actions, monkeypatch):
    service, sid, _, cube, version, app = actions
    # Re-save normally, so the real confirmation transaction pins both source digests.
    assert app.state.annotation_sessions.save(cube)['id']==version
    result, folder, _ = synthetic(actions,new_image=True)
    api = app.state.agent_tools.experiment_dialogue.inference.service
    request = RegionVotes(api).request
    args = sid,result['model_id'],result['run_id'],0
    monkeypatch.setattr(service.runner.registry,'readable',lambda *a,**kw:pytest.fail('raw read'))
    view=request(*args)
    assert view['source']=='saved_geometry'
    details=request(*args,expected=view['key'])['details']
    assert len(details)==1 and details[0]['valid']==8
    with connect_database(service.database) as db:
        assert db.execute("UPDATE annotation_reference_usage SET purpose='test' WHERE cube_id=?",(cube,)).rowcount
    with pytest.raises(DataError):
        request(*args,expected=view['key'])
    assert api.result(*args[1:3])['run_id']==args[2]


def test_already_consumed_artifact_requires_matching_receipt(actions,monkeypatch):
    service,sid,_,cube,_,app=actions
    result,_,_=synthetic(actions,independent=True)
    args=sid,result['model_id'],result['run_id'],0
    request=RegionVotes(app.state.agent_tools.experiment_dialogue.inference.service).request
    monkeypatch.setattr(service.runner.registry,'readable',lambda *a,**kw:pytest.fail('raw read'))
    key=request(*args)['key']
    assert request(*args,expected=key)['details'][0]['winner']=='4'
    with connect_database(service.database) as db:
        assert db.execute("UPDATE image_source_use SET verified=0 WHERE operation=?",(args[1],)).rowcount
    with pytest.raises(DataError):
        request(*args,expected=key)


@pytest.mark.parametrize('alias',[False,True])
def test_protected_mask_not_opened(actions,monkeypatch,alias):
    service, sid, _, cube, _, app = actions
    result, _, _ = synthetic(actions)
    request=RegionVotes(app.state.agent_tools.experiment_dialogue.inference.service).request
    args=sid,result['model_id'],result['run_id'],0
    key=request(*args)['key']
    from test_operator_read_scope import restrict
    restrict(actions,'reserve')
    if alias:
        with connect_database(service.database) as db:
            binary=db.execute("SELECT binary_hash FROM image_source_use WHERE operation=?",(args[1],)).fetchone()[0]
            doc=dict(workspace_selection=[],inference_reserve=[dict(cube_id=str(uuid4()),source_hash=binary)])
            db.execute('UPDATE experiment_dialogue SET document_json=? WHERE session_id=?',(json.dumps(doc),sid))
    monkeypatch.setattr('spectrumagent.experiments.vote_archive.geometry',lambda *a:pytest.fail('mask access'))
    with pytest.raises(DataError,match='.*') as error:
        request(*args,expected=key)
    assert error.value.code=='DATA_PROFILE_INPUT_INVALID'
