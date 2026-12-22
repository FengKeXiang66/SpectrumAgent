"""P0-B synthetic scenes. Nothing here estimates real-world accuracy."""
from types import SimpleNamespace
from uuid import uuid4
import json
import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from backend.database import connect_database
from spectrumagent.annotation.automatic import AutoPreview, AutoReview
from spectrumagent.annotation.auto_model import AnnotationModel
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.data import DataError
from test_annotation_auto import auto, scene, workspace, masks, wait, start
from test_annotation_publication import act, files, ticket, submit, edit
from test_annotation_preparation import request, wait as waitprep


def prepare(app, cube, **kwargs):
    service = app.state.annotation_preparation
    job = service.start(cube, request([cube], **kwargs))
    return waitprep(service, cube, job['job_ref'])['items'][0]


def model(s, label, monkeypatch):
    other = LabelStore(s.paths.database).add(SimpleLabelRequest(
        project_id=label['project_id'], name='PE', color_hex='#2266aa'))
    meta = dict(name='sample', classes={1:'PP',2:'PE'}, sha256='f'*64, score_definition='vote',
                neighborhood=1, wavelengths_nm=list(range(8)))
    fake = SimpleNamespace(classes_=np.array([1,2]), config=SimpleNamespace(train=SimpleNamespace()),
        decision_function=lambda X, w: np.tile([.03, .97], (len(X),1)))
    monkeypatch.setattr(s.archive, 'model_metadata', lambda _: meta)
    monkeypatch.setattr(s.archive, 'load_model', lambda _: fake)
    def compatible(self, dataset):
        self.weights = np.eye(8)
        self.scale = self.read_multiplier = 1
    monkeypatch.setattr(AnnotationModel, 'prepare', compatible)
    return dict(model_id='test', class_mapping={'1':label['id'], '2':other['id']}), fake


def test_cache_switch_and_review(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    options, _ = model(s, label, monkeypatch)
    calls = []
    monkeypatch.setattr(s, '_masks', lambda *a: calls.append(1) or masks())
    prepare(app, cube)
    act(s, cube, 'reject', 0)
    old = s.read(cube)
    row = prepare(app, cube, **options)
    assert len(calls) == 1 and row['action'] == 'refreshed'
    current = s.read(cube)
    assert current['job_ref'] == old['job_ref']
    assert current['candidates'][0] == old['candidates'][0]
    assert current['candidates'][1]['recommendation']['class_votes'] == {'1':0, '2':16}
    options['class_mapping'] = dict(zip(('2','1'),options['class_mapping'].values()))
    assert prepare(app, cube, **options)['action'] == 'refreshed'
    assert len(calls) == 1
    s.sessions.undo(cube)
    assert s.read(cube)['candidates'][0]['status'] == 'pending'
    prepare(app, cube, edge_trim_radius=0)
    assert len(calls) == 1
    prepare(app, cube, points_per_side=16)
    assert len(calls) == 2
    s.sam.weight_hash = 'd'*64
    prepare(app, cube, points_per_side=16)
    assert len(calls) == 3
    assert not files(s)


def test_previous_search_is_readable_but_not_selectable():
    from spectrumagent.annotation.automatic import AutoStart, StoredAutoStart
    from spectrumagent.annotation.contours import candidate_limit
    data = request([str(uuid4())]).sam.model_dump() | {'points_per_side': 32}
    assert StoredAutoStart.model_validate(data).points_per_side == 32
    with pytest.raises(ValidationError):
        AutoStart.model_validate(data)
    assert [candidate_limit(n) for n in (8, 16, 24, 32)] == [128, 128, 512, 1024]


def test_fine_search_has_distinct_contours_and_reuses_only_same_search(auto, monkeypatch):
    s, app, _, cube, _, _ = auto
    calls = []
    monkeypatch.setattr(s, '_masks', lambda *args: calls.append(args[1].points_per_side) or masks())
    prepare(app, cube)
    prepare(app, cube, points_per_side=24)
    prepare(app, cube, points_per_side=24, edge_trim_radius=0)
    assert calls == [8, 24]
    assert s.read(cube)['statistics']['density'] == 24
    prepare(app, cube)
    assert calls == [8, 24, 8]
    assert not files(s)


def test_fine_evaluation_accepts_sam_preview_progress(auto, monkeypatch):
    from spectrumagent.annotation.evaluation import predict
    s, _, _, cube, _, _ = auto
    def search(cube, request, check, progress):
        progress(8, '自动搜索物体', 576, 'preview')
        return masks()
    monkeypatch.setattr(s, '_masks', search)
    _, stats, _ = predict(s, cube, request([cube], points_per_side=24).sam, None,
                          {'methods': {}}, lambda: None)
    assert stats['density'] == 24
    assert not files(s)


def test_evidence_on_demand(auto, monkeypatch):
    s, app, identity, cube, label, data = auto
    job = wait(s,cube,start(s,cube))
    first = job['candidates'][0]
    assert first['risk'] == 'unknown' and not first['batch_allowed']
    assert 'rows' not in first and 'curve' not in first
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        path = f'/api/v1/datasets/{cube}/annotations/auto/preview'
        args = dict(job_ref=job['job_ref'],candidate_ref=first['candidate_ref'])
        response = client.post(path,json=dict(args,mode='spectra'))
        assert response.is_success, response.text
        value = response.json()
        assert value['candidate_ref'] == first['candidate_ref'] and len(value['mean']) == 8
        assert len(value['surround']) == 8
        thumbs = client.post(path,json=dict(job_ref=job['job_ref'],mode='thumbnails',
            candidates=[first['candidate_ref']])).json()
        assert list(thumbs['images']) == [first['candidate_ref']]
        reads = []
        original = s.sam.superpixels.source_identity
        def counted(key, **kwargs):
            reads.append(key)
            return original(key, **kwargs)
        monkeypatch.setattr(s.sam.superpixels, 'source_identity', counted)
        combined = client.post(path,json=dict(args,mode='overlay',candidates=[first['candidate_ref']]))
        assert combined.is_success, combined.text
        assert combined.json()['images'] == thumbs['images'] and len(reads) == 1
        def no_thumbnail_budget(*args):
            from spectrumagent.data import DataError
            raise DataError('CACHE_MEMORY_BUDGET', '缩略图预算不足')
        monkeypatch.setattr(s.sam, '_render', no_thumbnail_budget)
        fallback = client.post(path,json=dict(args,mode='overlay',candidates=[first['candidate_ref']]))
        assert fallback.json() == {**combined.json(), 'images': {}}
    assert not files(s)


@pytest.mark.parametrize('count', [0,127,128,129])
def test_search_cap_and_filters(count):
    from spectrumagent.annotation.contours import filter_masks
    items=[]
    for i in range(count):
        mask = np.zeros((80,96),bool)
        y,x=divmod(i,16)
        mask[y*6:y*6+5,x*6:x*6+5] = True
        items.append(dict(segmentation=mask,predicted_iou=.95,stability_score=.99))
    config=request([str(uuid4())]).sam
    rows, stats = filter_masks(items,np.ones((80,96),bool),config,lambda:None)
    assert len(rows)==min(count,128)
    assert stats['at_limit'] == (count>=128)
    assert stats['unprocessed'] == max(0,count-128)
    if count > 128:
        fine = request([str(uuid4())], points_per_side=24).sam
        rows, stats = filter_masks(items,np.ones((80,96),bool),fine,lambda:None)
        assert len(rows) == count and not stats['at_limit'] and stats['unprocessed'] == 0
        assert stats['density'] == 24


def test_split_and_undo(auto):
    s, _, _, cube, label, _ = auto
    job=wait(s,cube,start(s,cube))
    act(s,cube,'split',0,axis='x',position=50)
    split=s.read(cube)['candidates']
    assert split[0]['status']=='split' and len(split)==4
    assert sum(c['pixel_count'] for c in split[2:])==job['candidates'][0]['pixel_count']
    with pytest.raises(DataError):
        act(s,cube,'checked')
    s.sessions.undo(cube)
    assert s.read(cube)['candidates']==job['candidates']
    act(s, cube, 'split', 0, axis='y', position=50)
    act(s, cube, 'reject', 1, reason='杂物')
    for index in (2, 3):
        act(s, cube, 'accept', index, label_id=label['id'])
    act(s, cube, 'checked')
    op = ticket(s, cube)
    assert not files(s)
    assert submit(s, cube, op)['results'][0]['saved']['export']['ok']
    saved = files(s)
    doc = json.loads(next(data for p, (_, data) in saved.items() if p.name == 'annotation.json'))
    meta = json.loads(next(data for p, (_, data) in saved.items() if p.name == 'scene.meta.json'))
    decisions = meta['review_audit']['decisions']
    assert decisions[0]['status'] == 'split' and decisions[1]['reason'] == '杂物'
    assert len(doc['regions']) == 2
    for region in doc['regions']:
        info = region['provenance']
        assert info['parent_ref'] == decisions[0]['candidate_ref']
        assert info['auto_candidate_ref'] in decisions[0]['split_at']['children']
        assert info['choice'] == 'manual' and info['recommendation_source'] == 'none'
        assert info['segmentation_source'] == 'manual_split'


@pytest.mark.parametrize('status,risk', [('later','normal'),('trim','normal'),('pending','background'),
                                           ('pending','conflict'),('pending','unknown')])
def test_reject_unsafe_batch(auto,status,risk):
    s, _, _, cube, label, _ = auto
    wait(s,cube,start(s,cube))
    job=s._load(cube)
    c=job['candidates'][0]
    c.update(status=status,risk=risk,batch_allowed=True)
    c['recommendation']['label_id']=label['id']
    s._store(job)
    with pytest.raises(DataError):
        act(s,cube,'adopt',candidates=[c['candidate_ref']])
    assert not s.sessions.drafts.get(cube) and not files(s)


def test_scope_limits():
    ids=[str(uuid4()) for _ in range(1001)]
    assert len(request(ids[:1000]).cube_ids)==1000
    with pytest.raises(ValidationError):
        request(ids)


@pytest.mark.parametrize('votes,scores,n,risk', [
    ([10,0],[9,1],10,'normal'), ([10,0],[5.1,4.9],10,'conflict'),
    ([10,0],[2,8],10,'conflict'), ([10,0],[4,1],10,'unknown'),
    ([3,0],[3,0],10,'unknown'), ([6,4],[6,4],10,'mixed'), ([0,0],[0,0],10,'unknown')])
def test_category_evidence(votes,scores,n,risk):
    from spectrumagent.annotation.auto_model import vote_evidence
    rec=vote_evidence([1,2],{'1':'pp','2':'pe'},np.array(votes),scores,n,'uncalibrated_pls_response')
    assert rec['risk']==risk and rec['distance_status']=='unavailable'
    assert rec['label_id']==('pp' if risk=='normal' else None)


def test_unanimous_background_and_low_quality(auto, monkeypatch):
    s, _, _, cube, label, _ = auto
    options, _ = model(s,label,monkeypatch)
    mask=np.ones((12,18),bool)
    mask[2:8,4:14]=False
    monkeypatch.setattr(s,'_masks',lambda *a:[dict(segmentation=mask,predicted_iou=.99,stability_score=.99)])
    job=wait(s,cube,start(s,cube,**options))
    c=job['candidates'][0]
    assert c['recommendation']['agreement']==1 and c['risk']=='background'
    assert not c['batch_allowed'] and not c['recommendation']['label_id']
    with pytest.raises(DataError):
        act(s,cube,'adopt',candidates=[c['candidate_ref']])
    mask[:]=False
    mask[2:8,3:9]=True
    monkeypatch.setattr(s,'_masks',lambda *a:[dict(segmentation=mask,predicted_iou=.7,stability_score=.9)])
    c=wait(s,cube,start(s,cube,points_per_side=16,**options))['candidates'][0]
    assert c['risk']=='segmentation' and not c['batch_allowed']
    assert not files(s)


def test_accept_recommendation_audit(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    options, _=model(s,label,monkeypatch)
    job=wait(s,cube,start(s,cube,**options))
    rec=job['candidates'][0]['recommendation']
    assert rec['label_id']==options['class_mapping']['2'] and rec['ranking'][1]['label_id']==label['id']
    with pytest.raises(DataError):
        act(s,cube,'accept',0,label_id=label['id'],choice='recommendation')
    act(s,cube,'accept',0,label_id=rec['label_id'],choice='recommendation')
    accepted=s.read(cube)['candidates'][0]
    assert prepare(app,cube)['action']=='refreshed'
    assert s.read(cube)['candidates'][0]==accepted
    act(s,cube,'exclude',1,reason='支架')
    act(s,cube,'checked')
    op=ticket(s,cube)
    assert not files(s)
    assert submit(s,cube,op)['results'][0]['saved']['export']['ok']
    before=files(s)
    doc=json.loads(next(data for p,(_,data) in before.items() if p.name=='annotation.json'))
    assert len(doc['regions'])==1
    info=doc['regions'][0]['provenance']
    assert info['choice']=='recommendation' and info['classification_model_id']=='test'
    assert info['recommendation']['class_votes']==rec['class_votes']
    meta=json.loads(next(data for p,(_,data) in before.items() if p.name=='scene.meta.json'))
    audit=meta['review_audit']
    assert audit['operation']==op.operation and audit['decisions'][1]['reason']=='支架'
    assert audit['decisions'][0]['origin']['model_id']=='test'
    with connect_database(s.paths.database) as db:
        source, geometry, count = db.execute('select source,geometry,pixel_count from annotation').fetchone()
        origins = json.loads(geometry)['origins']
        assert source == 'model' and count == sum(v['pixels'] for v in origins.values()) == 16
        assert origins[doc['regions'][0]['region_id']]['choice'] == 'recommendation'
    act(s,cube,'accept',0,label_id=label['id'])
    act(s,cube,'checked')
    update=ticket(s,cube)
    assert files(s)==before
    assert submit(s,cube,update)['results'][0]['saved']
    with connect_database(s.paths.database) as db:
        source, geometry=db.execute('select source,geometry from annotation').fetchone()
        assert source=='manual' and 'reclassified' in geometry


@pytest.mark.parametrize('outcome',['cancel','edit','error','weights'])
def test_late_refresh_preserves_review(auto,monkeypatch,outcome):
    from threading import Event
    s, app, _, cube, label, _ = auto
    options, fake=model(s,label,monkeypatch)
    prepare(app,cube)
    act(s,cube,'accept',0,label_id=label['id'])
    old=s.read(cube)
    entered,release=Event(),Event()
    def block(X,w):
        entered.set()
        assert release.wait(12)
        if outcome=='error':
            raise ValueError('classification failure')
        return np.tile([.1,.9],(len(X),1))
    fake.decision_function=block
    service=app.state.annotation_preparation
    ref=service.start(cube,request([cube],**options))['job_ref']
    try:
        assert entered.wait(12)
        if outcome=='edit':
            edit(s,cube,label)
        elif outcome=='cancel':
            service.cancel(cube,ref)
        elif outcome=='weights':
            s.sam.weight_hash = 'd'*64
    finally:
        release.set()
    task=waitprep(service,cube,ref)
    assert task['status']=='canceled' if outcome=='cancel' else task['failed_count']==1
    restored=s.read(cube)
    assert restored['status']=='ready' and restored['candidates']==old['candidates']
    assert len(s.sessions.drafts.get(cube)['document']['regions'])==1+(outcome=='edit')
    assert not files(s)


def test_filter_breakdown_and_overlap():
    from spectrumagent.annotation.contours import filter_masks
    blank=np.ones((20,20),bool)
    blank[14:20,10:16]=False
    def item(y,x,h,w):
        m=np.zeros_like(blank)
        m[y:y+h,x:x+w]=True
        return dict(segmentation=m)
    inputs=[item(0,0,1,1),item(0,0,20,20),item(0,0,20,1),item(14,10,6,6),
            item(3,3,6,6),item(3,3,6,6),item(6,6,6,6)]
    out,stats=filter_masks(inputs,blank,request([str(uuid4())]).sam,lambda:None)
    assert len(out)==2 and all(c['overlap'] for c in out)
    assert all(stats[k]==1 for k in ('small','large','strip','covered','duplicate','overlap'))


def test_legacy_cache_and_uncertain_pixels(auto,monkeypatch):
    s,app,_,cube,label,_=auto
    calls=[]
    monkeypatch.setattr(s,'_masks',lambda *a:calls.append(1) or masks())
    prepare(app,cube)
    mask=np.zeros((12,18),bool)
    mask[4,4]=True
    s.sessions.edit(cube,mask,action='uncertain')
    result=prepare(app,cube)
    assert result['reused_contours'] and len(calls)==1
    assert s.read(cube)['candidates'][0]['pixel_count']==15
    job=s._load(cube)
    job.pop('cache_key')
    s._store(job)
    result=prepare(app,cube)
    assert result['error']['code'] == 'AUTO_CACHE_MISSING' and len(calls) == 1
    assert s.read(cube)['job_ref'] == job['job_ref']
    result = prepare(app, cube, resegment=True)
    assert result['action'] == 'generated' and len(calls) == 2
    assert not files(s)


def test_outside_archived_training_scale():
    from sklearn.preprocessing import StandardScaler
    scaler=StandardScaler().fit(np.array([[.1,.2],[.11,.21],[.09,.19]]))
    model=SimpleNamespace(config=SimpleNamespace(train=SimpleNamespace()),classes_=np.array([1,2]),
        pipeline=SimpleNamespace(steps=[SimpleNamespace(op='standard_scale')],fitted=[scaler]),
        decision_function=lambda X,w:np.tile([1.,0.],(len(X),1)))
    meta=dict(classes={1:'PP',2:'PE'},wavelengths_nm=[700,800],score_definition='rf_tree_vote_fraction',neighborhood=1)
    archive=SimpleNamespace(model_metadata=lambda _:meta,load_model=lambda _:model)
    classifier=AnnotationModel(archive,'x',[{'id':'p'},{'id':'e'}],{'1':'p','2':'e'})
    dataset=SimpleNamespace(wavelengths=[700,800],metadata={'wavelength units':'nm'},
        read_region=lambda y,b,x,r:np.full((b-y,r-x,2),.9))
    classifier.prepare(dataset)
    rec=classifier.classify(dataset,np.ones((5,6),bool),lambda:None)
    assert rec['agreement']==1 and rec['outlier_fraction']==1 and not rec['label_id']


@pytest.mark.parametrize('shape',[(1,4097,8),(1501,1000,8)])
def test_size_limit_is_explicit(auto, monkeypatch, shape):
    s,_,_,cube,_,_=auto
    from spectrumagent.annotation.automatic import AutoStart
    monkeypatch.setattr(s.registry,'get',lambda _: (SimpleNamespace(shape=shape),None))
    monkeypatch.setattr(s.sessions,'_state',lambda _:pytest.fail('allocated before checking size'))
    with pytest.raises(DataError) as err:
        s.start(cube,AutoStart(revision=0,view={'bands':[0,1,2]}))
    assert err.value.code=='AUTO_IMAGE_TOO_LARGE' and not files(s)


@pytest.mark.parametrize('missing',['weights','runtime'])
def test_optional_dependencies_do_not_block_manual_or_superpixels(auto,monkeypatch,missing):
    s,app,_,cube,label,_=auto
    def unavailable(*args):
        if missing=='runtime':
            raise ModuleNotFoundError('torch')
        raise DataError('SAM_NOT_INSTALLED','missing')
    monkeypatch.setattr(s,'_masks',unavailable)
    job=wait(s,cube,start(s,cube))
    assert job['status'] == 'failed' and job['error']['code'] == 'SAM_NOT_INSTALLED'
    detail = job['error']['detail']
    assert '手绘' in detail and '更多工具' in detail and '超像素' in detail
    assert 'L0' not in detail and 'L1' not in detail
    act(s,cube,'discard')
    edit(s,cube,label)
    prep=app.state.annotation_preparation
    ref=prep.start(cube,request([cube],method='superpixels'))['job_ref']
    assert waitprep(prep,cube,ref)['ready_count']==1
    assert not files(s)


def test_cache_view_change_and_old_receipt(auto,monkeypatch):
    from spectrumagent.annotation.automatic import AutoStart
    s,app,_,cube,label,_=auto
    calls=[]
    monkeypatch.setattr(s,'_masks',lambda *a:calls.append(1) or masks())
    prepare(app,cube)
    act(s,cube,'accept',0,label_id=label['id'])
    act(s,cube,'reject',1)
    act(s,cube,'checked')
    old=ticket(s,cube)
    req=AutoStart(revision=s.read(cube)['current_revision'],view=dict(bands=[0,1,2]),min_pixels=4)
    ref=s.start(cube,req)['job_ref']
    assert wait(s,cube,ref)['status']=='ready' and len(calls)==2
    assert 'error' in submit(s,cube,old)['results'][0] and not files(s)
    act(s,cube,'discard')
    assert s.read(cube)['candidates'][0]['status']=='accepted'
    assert not files(s)
