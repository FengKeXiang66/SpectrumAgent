"""Project references with real isolated publications and deterministic SAM masks."""
import json
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

from spectrumagent.annotation import references as lib
from spectrumagent.annotation.automatic import AutoPreview
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.data import DataError
from test_annotation_folders import auto, scene, workspace, files, act, prepare, ticket, submit, reopen

PP = np.linspace(.12,.68,8)
PE = PP[::-1]
AXIS = {'wavelength':list(range(1100,1140,5)), 'wavelength units':'nm'}


def create(s, root, name, shift=0., meta=AXIS):
    path = root/'source'/(name+'.hdr')
    data = np.full((12,18,8), .02+shift, np.float32)
    data[2:8,3:9] = PP+shift
    data[2:8,11:17] = PE+shift
    envi.save_image(str(path),data,ext='.dat',metadata=meta.copy())
    cube = str(s.registry.import_path(str(path)).datasets[0].id)
    return cube, data


def draw(s,cube,label,x):
    mask = np.zeros((12,18),bool)
    mask[2:8,x:x+6] = True
    s.sessions.edit(cube,mask,action='confirm',label_id=label)


def call(s,cube,action='catalog',**kw):
    return lib.request(s,cube,lib.ReferenceRequest(action=action,**kw))


def configure(s,target,rows):
    changes = [dict(key=r['key'],object_id='obj'+str(i),batch=r['image'],purpose='reference',allowed=True)
               for i,r in enumerate(rows)]
    return call(s,target,'configure',changes=changes)


def freeze(s, target, keys, **options):
    scope = dict(selected=keys,targets=[target],**options)
    token = call(s,target,'preview',**scope)['preview']
    return call(s,target,'freeze',preview=token,**scope)['preview']


@pytest.fixture
def library(auto,tmp_path):
    s,app,identity,_,pp,_ = auto
    pe = LabelStore(s.paths.database).add(SimpleLabelRequest(project_id=pp['project_id'],name='PE',color_hex='#333333'))
    target,_ = create(s,tmp_path,'target')
    for i in (1,2,3,4):
        cube,_ = create(s,tmp_path,'ref'+str(i),.002*i)
        draw(s,cube,pp['id'] if i<=2 else pe['id'],3 if i<=2 else 11)
        assert 'saved' in submit(s,cube,ticket(s,cube))['results'][0]
    catalog = call(s,target)
    assert len(catalog['rows'])==4, catalog
    configure(s,target,catalog['rows'])
    keys = [r['key'] for r in catalog['rows']]
    return s,app,identity,target,keys,pp['id'],pe['id']


def test_catalog_reuses_only_unchanged_display_rows(library, monkeypatch, tmp_path):
    s,_,_,target,keys,_,_ = library
    monkeypatch.delenv('SPECTRUMAGENT_SOURCE_HASH_POLICY',raising=False)
    s.catalog_previews.clear()
    reads = []
    original = s.sam.superpixels.source_identity
    def counted(cube, **kwargs):
        reads.append(cube)
        return original(cube, **kwargs)
    monkeypatch.setattr(s.sam.superpixels,'source_identity',counted)
    rows = call(s,target)['rows']
    assert len(set(reads)) == 2
    reads.clear()
    assert call(s,target)['rows'] == rows and not reads
    call(s,target,'preview',selected=keys,targets=[target])
    assert {r['cube_id'] for r in rows} <= set(reads)
    reads.clear()
    monkeypatch.setenv('SPECTRUMAGENT_SOURCE_HASH_POLICY','strict')
    assert call(s,target)['rows'] == rows and len(set(reads)) == 2
    monkeypatch.delenv('SPECTRUMAGENT_SOURCE_HASH_POLICY')
    path = tmp_path/'source'/'ref1.dat'
    path.write_bytes(bytes(path.stat().st_size))
    assert len(call(s,target)['rows']) == 2


def test_end_to_end(library,workspace):
    s,app,identity,target,keys,pp,pe = library
    before = files(s)
    token = freeze(s,target,keys)
    with pytest.raises(DataError):
        prepare(app,target,reference_id=token)
    row=prepare(app,target,image_label_id=pp)
    assert row['status']=='ready',row
    first,second=s.read(target)['candidates']
    assert first['draft_label_id']==second['draft_label_id']==pp
    assert all(c['batch_allowed'] and 'recommendation' not in c for c in (first,second))
    assert files(s)==before
    s,app = reopen(workspace)
    act(s,target,'accept',0)
    act(s,target,'accept',1)
    act(s,target,'checked')
    assert files(s)==before
    assert submit(s,target,ticket(s,target))['results'][0]['saved']
    assert len(files(s))==len(before)+7
    r1,r2 = [r for r in call(s,target)['rows'] if r['cube_id']==target]
    assert all(not r['reason'] and r['allowed'] and r['label_id']==pp for r in (r1,r2))
    doc=s.sessions.drafts.get(target)['document']
    assert all(not r['provenance']['reference_id'] for r in doc['regions'])


def test_final_ownership_and_quality(auto,tmp_path):
    s,app,_,_,pp,_ = auto
    cube, data = create(s,tmp_path,'same')
    draw(s,cube,pp['id'],3)
    draw(s,cube,pp['id'],11)
    erase = np.zeros((12,18),bool)
    erase[2,3:6] = True
    s.sessions.edit(cube,erase,action='erase')
    erase[:] = False
    erase[2,11:13] = True
    s.sessions.edit(cube,erase,action='uncertain')
    assert not call(s,cube)['rows'] and not files(s)
    assert submit(s,cube,ticket(s,cube))['results'][0]['saved']
    before = files(s)
    rows = call(s,cube)['rows']
    assert [r['pixels'] for r in rows] == [33,34]
    configure(s,cube,rows)
    target,_ = create(s,tmp_path,'different',.01)
    token = freeze(s,target,[r['key'] for r in rows])
    with lib.connect_database(s.paths.database) as db:
        refs = lib.load(db,token)['examples']
    np.testing.assert_allclose(refs[0]['curve'],np.median(data[3:8,3:9],axis=(0,1)))
    np.testing.assert_allclose(refs[1]['curve'],np.median(data[3:8,11:17],axis=(0,1)))
    assert refs[0]['label_id']==refs[1]['label_id']==pp['id']
    with pytest.raises(DataError):
        prepare(app,target,reference_id=token)
    prepare(app,target,image_label_id=pp['id'])
    assert all('recommendation' not in c for c in s.read(target)['candidates'])
    assert files(s)==before


def test_scope_permission_and_independence(library,tmp_path):
    s,app,identity,target,keys,pp,pe = library
    rows = call(s,target)['rows']
    scope = dict(selected=keys,targets=[target])
    token = call(s,target,'preview',**scope)['preview']
    with pytest.raises(DataError):
        call(s,target,'freeze',selected=keys[:2],targets=[target],preview=token)
    with pytest.raises(DataError):
        freeze(s,rows[0]['cube_id'],keys)
    copy,_ = create(s,tmp_path,'copy',.002)
    with pytest.raises(DataError):
        freeze(s,copy,keys)
    p = dict(key=keys[0],revision=1,object_id=rows[2]['object_id'],batch='holdout',purpose='test',allowed=False)
    changed = call(s,target,'configure',changes=[p])
    assert changed['rows'][2]['reserved']
    with pytest.raises(DataError):
        call(s,target,'configure',changes=[p])
    for selected in ([keys[0]],[keys[2]]):
        with pytest.raises(DataError):
            freeze(s,target,selected)
    with pytest.raises(DataError):
        call(s,target,'freeze',**scope,preview=token)
    assert freeze(s,target,[keys[1]],grouping='batch')


def test_real_api_and_spectra(library):
    s,app,identity,target,keys,pp,pe = library
    url = f'/api/v1/datasets/{target}/annotations/auto/'
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        def post(body):
            return api.post(url+'references',json=body)
        assert len(post({'action':'catalog'}).json()['rows'])==4
        body=dict(action='preview',selected=keys,targets=[target],grouping='batch')
        result=post(body).json()
        assert result['params']['comparisons']==4 and 'curve' not in result['examples'][0]
        assert not post(dict(body,action='freeze',preview='0'*64)).is_success
        token=post(dict(body,action='freeze',preview=result['preview'])).json()['preview']
        assert prepare(app,target,image_label_id=pp)['status']=='ready'
        j=s.read(target)
        c=j['candidates'][0]
        curves=api.post(url+'preview',json=dict(job_ref=j['job_ref'],candidate_ref=c['candidate_ref'],mode='spectra')).json()
        np.testing.assert_allclose(curves['mean'],PP,atol=1e-6)
        assert not curves.get('references') and all(c['draft_label_id']==pp for c in j['candidates'])
        args=dict(job_ref=j['job_ref'],revision=j['current_revision'],candidate_ref=c['candidate_ref'],
                  action='accept',choice='recommendation',label_id=pp)
        assert not api.post(url+'review',json=args).is_success
        assert not api.post(url+'review',json=dict(args,reference_id=token)).is_success
        assert api.post(url+'review',json={k:v for k,v in args.items() if k not in ('choice','label_id')}).is_success
        c=s.read(target)['candidates'][1]
        assert c['batch_allowed'] and c['risk']=='normal'
        assert not api.post(url+'decide',json=dict(job_ref=j['job_ref'],revision=s.read(target)['current_revision'],
                       action='adopt',reference_id=token,candidates=[c['candidate_ref']])).is_success


def sample_request(s,ids,keys):
    from test_annotation_quick import authorize,scan
    from test_annotation_preparation import request
    from spectrumagent.annotation import folders,schemes
    receipt=authorize(s,dict(scan(s,ids)['folder_scope'],mode=folders.SPECTRAL))
    scope=dict(selected=keys,targets=ids,edge_mode='purify',remaining_only=True)
    token=call(s,ids[0],'preview',**scope)['preview']
    call(s,ids[0],'freeze',preview=token,**scope)
    req=request(ids,reference_id=token)
    req.mode,req.folder_batch=folders.SPECTRAL,receipt['batch_id']
    req.scheme=schemes.template(folders.SPECTRAL)
    req.scheme['steps'][2]=dict(id='sam_purify',version='1',params=dict(source='samples'))
    return req


def prepare_with_samples(s,app,target,keys):
    from test_annotation_preparation import wait
    req=sample_request(s,[target],keys)
    token=req.sam.reference_id
    prep=app.state.annotation_preparation
    job=wait(prep,target,prep.start(target,req)['job_ref'])
    assert job['ready_count']==1,job
    return token


@pytest.mark.parametrize('change',['permission','snapshot','binary','overwrite','draft'])
def test_dependency_stale_rejects_single_and_batch(library,change,tmp_path):
    s,app,_,target,keys,pp,pe = library
    (tmp_path/'source'/'PP').mkdir()
    target,_=create(s,tmp_path,'PP/new',.0005)
    token=prepare_with_samples(s,app,target,keys)
    source_row=next(r for r in call(s,target)['rows'] if r['key']==keys[0])
    source=source_row['cube_id']
    if change=='permission':
        call(s,target,'configure',changes=[dict(key=keys[0],revision=1,purpose='exclude',allowed=False)])
    if change=='snapshot':
        path=s.paths.snapshots/source/'current'/'label_index.json'
        path.write_text('{}')
    if change=='binary':
        p=Path(s.registry.get(source)[0].data_path)
        raw=p.read_bytes()
        p.write_bytes(raw[:-1]+bytes([raw[-1]^1]))
    if change in ('overwrite','draft'):
        draw(s,source,source_row['label_id'],3)
        if change=='overwrite':
            assert submit(s,source,ticket(s,source))['results'][0]['saved']
    old=files(s)
    j=s.read(target)
    assert j['reference_issue'] and not j['candidates'][0].get('draft_label_id')
    with pytest.raises(DataError):
        act(s,target,'accept',0)
    with pytest.raises(DataError):
        act(s,target,'adopt',candidates=[j['candidates'][0]['candidate_ref']])
    assert not s.sessions.drafts.get(target)
    assert files(s)==old


def test_explicit_refresh_reuses_masks_keeps_decision_and_undo(library,monkeypatch,tmp_path):
    s,app,_,target,keys,pp,pe = library
    (tmp_path/'source'/'PP').mkdir()
    target,_=create(s,tmp_path,'PP/refresh',.0005)
    token=prepare_with_samples(s,app,target,keys)
    act(s,target,'reject',0)
    old=s.read(target)
    file_state=files(s)
    monkeypatch.setattr(s,'_masks',lambda *a:pytest.fail('unexpected segmentation'))
    call(s,target,'configure',changes=[dict(key=keys[0],object_id='corrected',purpose='reference',allowed=True,revision=1)])
    assert s.read(target)['reference_issue']
    with lib.connect_database(s.paths.database) as db,pytest.raises(DataError):
        lib.verify(s,db,target,token)
    with pytest.raises(DataError):
        act(s,target,'accept',1)
    assert s._load(target)['candidates'][0]['status']=='rejected'
    s.sessions.undo(target)
    restored=s.read(target)['candidates'][0]
    assert restored['status']=='pending' and not restored.get('draft_label_id')
    assert s.read(target)['job_ref']==old['job_ref']
    assert files(s)==file_state


def test_failed_update_keeps_prior_job_and_split(library,monkeypatch):
    s,app,_,target,keys,pp,pe=library
    prepare(app,target)
    act(s,target,'split',0,axis='x',position=50)
    original=s.read(target)
    token=freeze(s,target,keys)
    def fail(*args):
        raise DataError('INVALID','simulated')
    with monkeypatch.context() as m:
        m.setattr(lib,'match',fail)
        with pytest.raises(DataError):
            prepare(app,target,reference_id=token)
    assert s.read(target)['candidates']==original['candidates']
    newer=freeze(s,target,keys)
    assert newer and prepare(app,target)['reused_contours']
    final=s.read(target)
    assert sum(bool(c.get('parent_ref')) for c in final['candidates'])==2
    assert [c['candidate_ref'] for c in original['candidates']]==[c['candidate_ref'] for c in final['candidates']]


@pytest.mark.parametrize('kind',['zero','nan','saturation','far','tie','mixed','axis','unit','dn','few','normal'])
def test_angle_refusals(kind):
    from types import SimpleNamespace
    data=np.tile(PP,(2,4,1))
    if kind=='zero': data.fill(0)
    if kind=='nan': data[0,:2]=np.nan
    if kind=='saturation': data.fill(1)
    if kind=='far': data[:]=[0,0,0,1,0,0,0,0]
    if kind=='tie': data[:]=(PP+PE)/2
    if kind=='mixed': data[0]=PE
    if kind=='few': data[0]=np.nan
    ds=SimpleNamespace(name='synthetic',shape=data.shape, wavelengths=AXIS['wavelength'],fwhm=None,
        metadata=dict(AXIS,value_mode='reflectance',scale_factor=1,scale_applied=True),
        read_region=lambda a,b,c,d:data[a:b,c:d])
    rows=[dict(label_id=name, name=name, key=str(i), image=str(i), region_id='r', object_id=str(i),
               batch=str(i), binary=str(i), curve=(v+i*.001).tolist())
          for i,(name,v) in enumerate([('PP',PP),('PP',PP),('PE',PE),('PE',PE)])]
    frozen=dict(examples=rows,axis=lib.axis(ds),params=lib.calibrate(rows,'object'))
    if kind=='axis': ds.wavelengths=[]
    if kind=='unit': ds.metadata['wavelength units']='um'
    if kind=='dn': ds.metadata.update(value_mode='raw_dn',scale_applied=False)
    result=lib.match(frozen,ds,np.ones(data.shape[:2],bool),lambda:None)
    assert result['label_id']==('PP' if kind=='normal' else None)
    if kind=='mixed': assert result['risk']=='mixed'
    if kind=='tie': assert result['risk']=='conflict'
    assert result['reason']
    if result['reference']['nearest']:
        assert len({x['label_id'] for x in result['reference']['nearest']})==2
    for r in rows: r['object_id']=''
    assert lib.calibrate(rows,'object')['max_angle'] is None


def test_concurrent_read_never_waits_for_preview_lease(library,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    s,app,_,target,keys,pp,pe=library
    (tmp_path/'source'/'PP').mkdir()
    target,_=create(s,tmp_path,'PP/read',.0005)
    token=prepare_with_samples(s,app,target,keys)
    # A concurrent preview may hold the session lock before entering the
    # automatic-job lock. Reading a ready receipt must not take it in reverse.
    from spectrumagent import projects
    with ThreadPoolExecutor(max_workers=1) as pool:
        with s.sessions._lock:
            future=pool.submit(projects.worker(lambda:s.read(target)))
            assert future.result(timeout=6)['reference_id']==token


def test_combined_archive_request_rejected_without_side_effects(library,monkeypatch):
    from pydantic import ValidationError
    s,app,_,target,keys,pp,pe=library
    token=freeze(s,target,keys)
    before=files(s)
    monkeypatch.setattr(app.state.experiments.archive,'load_model',lambda *a:pytest.fail('no classifier'))
    with pytest.raises(ValidationError):
        prepare(app,target,reference_id=token,model_id='test',class_mapping={'1':pp,'2':pe})
    assert s.read(target)['status']=='empty'
    assert not s.sessions.drafts.get(target) and files(s)==before


def call_project(s,target):
    with lib.connect_database(s.paths.database) as db:
        return db.execute('SELECT project_id FROM dataset_registry WHERE id=?',(target,)).fetchone()[0]


def test_background_and_cache_loss_guard(library,monkeypatch):
    from test_annotation_auto import masks
    s,app,_,target,keys,pp,pe=library
    before=files(s)
    def background(*args):
        m=masks()[0]
        m['segmentation'][:]=True
        m['segmentation'][2:8,4:14]=False
        return [m]
    monkeypatch.setattr(s,'_masks',background)
    token=freeze(s,target,keys)
    prepare(app,target,image_label_id=pp)
    c=s.read(target)['candidates'][0]
    assert c['risk']=='background' and not c['batch_allowed'] and 'recommendation' not in c
    act(s,target,'reject',0)
    newer=freeze(s,target,keys)
    with lib.connect_database(s.paths.database) as db:
        db.execute('DELETE FROM annotation_contour_cache WHERE cube_id=?',(target,))
    with pytest.raises(DataError):
        prepare(app,target,reference_id=newer)
    row=prepare(app,target,image_label_id=pp)
    assert row['status']=='failed'
    assert s.read(target)['candidates'][0]['status']=='rejected'
    assert before==files(s)


def test_object_count_and_batch_block(library):
    s,app,_,target,keys,pp,pe=library
    call(s,target,'configure',changes=[dict(key=keys[1],object_id='obj0',batch='different',
                                         revision=1,purpose='reference',allowed=True)])
    assert call(s,target,'preview',selected=keys,targets=[target])['params']['max_angle'] is None
    with pytest.raises(DataError):
        freeze(s,target,keys,grouping='batch')
    call(s,target,'configure',changes=[dict(key=keys[0],object_id='',batch='holdout',
                                         revision=1,purpose='test',allowed=False),
                                       dict(key=keys[3],object_id='x',batch='holdout',
                                         revision=1,purpose='reference',allowed=True)])
    with pytest.raises(DataError):
        freeze(s,target,[keys[3]],grouping='batch')


def test_scope_approval_stale_or_wrong_project(library,tmp_path):
    from spectrumagent.projects import Projects
    s,app,_,target,keys,pp,pe=library
    token=freeze(s,target,keys)
    foreign,_=create(s,tmp_path,'foreign',.021)
    with pytest.raises(DataError):
        from test_annotation_auto import start
        start(s,foreign,reference_id=token)
    draw(s,target,pp,3)
    with pytest.raises(DataError):
        prepare(app,target,reference_id=token)
    projects = Projects(s.paths.database)
    projects.select(projects.create('隔离的其他项目')['id'])
    with pytest.raises(DataError):
        call(s,target)
    with lib.connect_database(s.paths.database) as db,pytest.raises(DataError):
        lib.load(db,token)


def test_cancel_refresh_keeps_ready_candidates(library,monkeypatch):
    from threading import Event
    from test_annotation_auto import start, wait
    s,app,_,target,keys,pp,pe=library
    prepare(app,target)
    act(s,target,'reject',0)
    previous=s.read(target)
    old=files(s)
    token=freeze(s,target,keys)
    enter,leave=Event(),Event()
    from spectrumagent.annotation import contours
    original=contours.filter_masks
    def pause(*args,**kwargs):
        enter.set()
        assert leave.wait(10)
        return original(*args,**kwargs)
    monkeypatch.setattr(contours,'filter_masks',pause)
    with pytest.raises(DataError):
        start(s,target,reference_id=token)
    from test_annotation_preparation import request,wait as waitprep
    prep=app.state.annotation_preparation
    ref=prep.start(target,request([target],image_label_id=pp))['job_ref']
    try:
        assert enter.wait(10)
        prep.cancel(target,ref)
    finally:
        leave.set()
    assert waitprep(prep,target,ref)['status']=='canceled'
    result=s.read(target)
    assert result['status']=='ready' and result['candidates']==previous['candidates']
    assert result.get('reference_id') is None and files(s)==old


def test_valid_batch_then_label_rename_invalidates(library,tmp_path):
    s,app,_,target,keys,pp,pe=library
    (tmp_path/'source'/'PP').mkdir()
    target,_=create(s,tmp_path,'PP/rename',.0005)
    token=prepare_with_samples(s,app,target,keys)
    first=s.read(target)['candidates'][0]
    act(s,target,'adopt',candidates=[first['candidate_ref']])
    assert s.read(target)['candidates'][0]['choice']=='image'
    s.sessions.undo(target)
    with lib.connect_database(s.paths.database) as db:
        db.execute("UPDATE label SET name='Renamed' WHERE id=?",(pp,))
    assert s.read(target)['reference_issue']
    with pytest.raises(DataError):
        act(s,target,'adopt',candidates=[first['candidate_ref']])


def test_no_implicit_proof_and_missing_axis(auto,tmp_path):
    s,_,_,old,pp,_=auto
    draw(s,old,pp['id'],3)
    assert 'saved' in submit(s,old,ticket(s,old))['results'][0]
    other,_=create(s,tmp_path,'legacy')
    draw(s,other,pp['id'],3)
    assert s.sessions.save(other)['export']['ok']
    result=call(s,old)
    assert not result['rows']
    assert any('源文件凭据' in r['reason'] for r in result['skipped'])
    assert any('波长' in r['reason'] for r in result['skipped'])


def test_overwrite_trimmed_support_and_invalid_pixel(auto, tmp_path):
    s, _, _, _, pp, _ = auto
    pe = LabelStore(s.paths.database).add(SimpleLabelRequest(
        project_id=pp['project_id'], name='PE', color_hex='#333333'))
    data = np.full((12, 18, 8), .05, np.float32)
    data[2:8, 3:9] = PP
    data[2:8, 11:17] = PE + np.arange(36).reshape(6, 6, 1) * .001
    data[4, 13, 0] = -.01  # declared invalid in raw DN
    path = tmp_path/'source'/'support.hdr'
    envi.save_image(str(path), data, ext='.dat', metadata={**AXIS,'data ignore value':-.01})
    cube = str(s.registry.import_path(str(path)).datasets[0].id)
    target, _ = create(s, tmp_path, 'other', .004)
    draw(s,cube,pp['id'],3)
    draw(s, cube, pp['id'], 3)  # first region completely covered
    trimmed = np.zeros((12, 18), bool)
    trimmed[3:7, 12:16] = True  # final support after removing a 1-pixel border
    s.sessions.edit(cube, trimmed, action='confirm', label_id=pp['id'], source='algorithm')
    tiny = np.zeros_like(trimmed)
    tiny[9, 2:5] = True
    s.sessions.edit(cube, tiny, action='confirm', label_id=pp['id'])
    assert 'saved' in submit(s, cube, ticket(s, cube))['results'][0]
    before = files(s)
    rows = call(s, target)['rows']
    assert [(r['label_id'],r['pixels']) for r in rows]==[(pp['id'],36),(pp['id'],16),(pp['id'],3)]
    assert rows[-1]['reason']
    with pytest.raises(DataError):
        configure(s, target, rows)
    configure(s, target, rows[:2])
    token = freeze(s, target, [r['key'] for r in rows[:2]])
    with lib.connect_database(s.paths.database) as db:
        example = lib.load(db, token)['examples'][1]
    expected = np.array([data[y, x] for y, x in zip(*np.where(trimmed)) if (y, x) != (4, 13)])
    assert example['valid'] == 15 and example['pixels'] == 16
    np.testing.assert_allclose(example['curve'], np.median(expected, axis=0))
    assert files(s) == before


def test_remaining_images_omit_work_and_validate_new_jobs(library, tmp_path):
    s, app, _, target, keys, pp, _ = library
    manual, _ = create(s, tmp_path, 'manual', .005)
    started, _ = create(s, tmp_path, 'started', .008)
    draw(s, manual, pp, 3)
    assert prepare(app, started)['status'] == 'ready'
    before = files(s)
    saved = [r['cube_id'] for r in call(s, target)['rows']]
    result = call(s, target, targets=[*set(saved), manual, started, target], remaining_only=True)
    assert result['remaining'] == [target]
    assert not any(r['unregistered'] for r in result['rows'])
    params = dict(remaining_only=True, selected=keys, targets=[target])
    token = call(s, target, 'preview', **params)['preview']
    call(s, target, 'freeze', preview=token, **params)
    with pytest.raises(DataError):
        prepare(app,target,reference_id=token)
    assert prepare(app,target,image_label_id=pp)['status']=='ready'
    assert s.read(target)['candidates'][0]['draft_label_id']==pp
    assert not call(s, target, targets=[target], remaining_only=True)['remaining']
    assert files(s) == before


def test_remaining_excludes_edits_after_preview(library):
    s, _, _, target, keys, pp, _ = library
    scope = dict(remaining_only=True, selected=keys, targets=[target])
    token = call(s, target, 'preview', **scope)['preview']
    draw(s, target, pp, 3)
    with pytest.raises(DataError):
        call(s, target, 'freeze', preview=token, **scope)
    with pytest.raises(DataError):
        call(s, target, 'preview', **scope)


def test_remaining_authorization_only_applies_to_new_examples(auto, tmp_path):
    s, _, _, _, pp, _ = auto
    cube, _ = create(s, tmp_path, 'source')
    draw(s, cube, pp['id'], 3)
    assert 'saved' in submit(s, cube, ticket(s, cube))['results'][0]
    before = files(s)
    row = call(s, cube, remaining_only=True)['rows'][0]
    assert not row['unregistered'] and row['allowed']
    change = dict(key=row['key'], object_id='sample-1', purpose='reference', allowed=True)
    configured = call(s, cube, 'configure', changes=[change], remaining_only=True)['rows'][0]
    assert not configured['unregistered'] and configured['allowed']
    excluded = call(s, cube, 'configure', changes=[dict(change, revision=configured['revision'],
                                                       purpose='exclude', allowed=False)])['rows'][0]
    with pytest.raises(DataError):
        call(s, cube, 'configure', changes=[dict(change, revision=excluded['revision'])], remaining_only=True)
    assert not call(s, cube, remaining_only=True)['rows'][0]['unregistered']
    assert files(s) == before


def test_sam_confirmed_region_is_manual_origin(auto, tmp_path):
    s, _, _, _, pp, _ = auto
    cube, _ = create(s, tmp_path, 'sam')
    mask = np.zeros((12, 18), bool)
    mask[2:8, 3:9] = True
    s.sessions.edit(cube, mask, action='confirm', label_id=pp['id'], source='model',
                    provenance={'candidate_ref': 'c-test', 'score': .9, 'model_name': 'sam2.1'})
    assert 'saved' in submit(s, cube, ticket(s, cube))['results'][0]
    row = call(s, cube)['rows'][0]
    assert row['reason'] == '' and row['origin'] == 'sam_manual', row


def test_saved_auto_effective_and_historical(auto, workspace, tmp_path):
    from types import SimpleNamespace
    from spectrumagent.agent import annotation_observation
    from spectrumagent.agent.tools.annotation_observe import AnnotationObserve

    s, app, _, _, pp, _ = auto
    cube, _ = create(s, tmp_path, 'saved')
    target, _ = create(s, tmp_path, 'other', .009)
    project = pp['project_id']
    assert prepare(app, cube, image_label_id=pp['id'])['status'] == 'ready'
    assert not call(s, cube)['rows']
    act(s, cube, 'accept', 0)
    act(s, cube, 'accept', 1)
    assert not call(s, cube)['rows']
    act(s, cube, 'checked')
    request = ticket(s, cube)
    assert not call(s, cube)['rows']
    assert submit(s, cube, request)['results'][0]['saved']
    rows = call(s, cube, remaining_only=True)['rows']
    keys = [r['key'] for r in rows]
    assert len(keys) == 2
    assert all(r['origin'] == 'image' and r['allowed'] and r['reference_eligible'] and not r['reason'] and
               not r['object_id'] and not lib.independent_sample(r) for r in rows)
    with lib.connect_database(s.paths.database) as db:
        assert set(lib.permissions(db, project)) == set(keys)
        db.execute('PRAGMA query_only=ON')
        tools = SimpleNamespace(service=SimpleNamespace(automatic=s), work=False)
        def query(**kwargs):
            return annotation_observation._references(tools, db, AnnotationObserve(topic='references', **kwargs),
                                                      {cube}, {}, lambda: None)
        summary = query()
        assert summary['local_answer'] == '1 张图片已保存，共 2 个区域。已保存的标注可直接使用。'
        assert summary['objects'] == summary['manual'] == 0 and summary['eligible'] == 2
        detail = query(page=1)['local_answer']
        assert '按整图类别采纳' in detail and '授权' not in detail and '缺少' not in detail
    saved = s.sessions.drafts.get(cube)['document']['regions']
    assert all(r['provenance']['choice'] == 'image' for r in saved)
    token = freeze(s, target, keys)
    with lib.connect_database(s.paths.database) as db:
        verified = lib.verify(s, db, target, token)
        assert len(verified['examples']) == 2 and not verified['params']['comparisons']
        assert '缺少实物编号' in verified['params']['reason']
    s, _ = reopen(workspace)
    assert call(s, cube, remaining_only=True)['rows'] == rows
    assert freeze(s, target, keys) == token
    # Simulate an older, partially registered publication and then an empty ledger.
    for key in keys:
        with lib.connect_database(s.paths.database) as db:
            db.execute('DELETE FROM annotation_reference_usage WHERE identity=?', (key,))
        s, _ = reopen(workspace)
        old = freeze(s, target, keys)
        with lib.connect_database(s.paths.database) as db:
            assert key not in lib.permissions(db, project)
            assert len(lib.verify(s, db, target, old)['examples']) == 2
    call(s, cube, 'configure', changes=[dict(key=keys[0], purpose='exclude', allowed=False)])
    with lib.connect_database(s.paths.database) as db:
        with pytest.raises(DataError):
            lib.check_permissions(db, lib.load(db, old), [target])
        db.execute('DELETE FROM annotation_reference_proof WHERE cube_id=?', (cube,))
    assert not call(s, cube)['rows']
    with pytest.raises(DataError):
        freeze(s, target, keys[1:])


def test_reference_publication_rollback_and_exclusion(auto, workspace, tmp_path, monkeypatch):
    s, _, _, _, pp, _ = auto
    cube, _ = create(s, tmp_path, 'manual')
    target, _ = create(s, tmp_path, 'other', .007)
    draw(s, cube, pp['id'], 3)
    before = files(s)
    original = lib.authorize_saved
    def rollback(*args):
        original(*args)
        raise OSError('synthetic failure after inserting usage')
    with monkeypatch.context() as patch:
        patch.setattr(lib, 'authorize_saved', rollback)
        assert 'error' in submit(s, cube, ticket(s, cube))['results'][0]
    assert not call(s, cube)['rows'] and files(s) == before
    with lib.connect_database(s.paths.database) as db:
        assert not lib.permissions(db, pp['project_id'])
        assert not db.execute('SELECT 1 FROM annotation_reference_proof').fetchone()
    assert s.sessions.save(cube)['id']
    row = call(s, cube)['rows'][0]
    assert row['origin'] == 'manual'
    token = freeze(s, target, [row['key']])
    call(s, cube, 'configure', changes=[dict(key=row['key'], object_id='A', purpose='exclude', allowed=False)])
    draw(s, cube, pp['id'], 11)
    assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    s, _ = reopen(workspace)
    with lib.connect_database(s.paths.database) as db:
        with pytest.raises(DataError):
            lib.check_permissions(db, lib.load(db, token), [target])
    held, other = call(s, cube)['rows']
    assert held['key'] != row['key'] and held['purpose'] == 'exclude'
    assert not held['allowed'] and held['object_id'] == 'A'
    with pytest.raises(DataError):
        freeze(s, target, [held['key']])
    assert freeze(s, target, [other['key']])


def test_saved_summary_and_card_without_object_ids(monkeypatch):
    from types import SimpleNamespace
    from spectrumagent.agent import reference_dialogue as dialogue
    from spectrumagent.agent.annotation_dialogue import ReferenceIntent
    rows = [dict(cube_id=str(i%18), key=f'{i:010x}', region_id=str(i), image='synthetic', name='PP',
                 origin='image', purpose='reference', allowed=True, reason='', reserved=False,
                 object_id='', batch='') for i in range(5389)]
    monkeypatch.setattr(dialogue, 'read', lambda *_: dict(rows=rows, skipped=[]))
    turn = SimpleNamespace(state=SimpleNamespace(samples={}, chosen_round=None),
                           machine=SimpleNamespace(tools=SimpleNamespace(work=False)))
    result = dialogue.catalog(turn, ReferenceIntent())
    assert result['message'] == turn.state.card['note'] == '18 张图片已保存，共 5389 个区域。已保存的标注可直接使用。'
    assert result['objects'] == result['manual'] == 0 and result['candidates'] == 5389
    assert '授权' not in str(turn.state.card) and '缺少' not in str(turn.state.card)
    rows[0].update(purpose='test', allowed=False, reserved=True)
    rows[1].update(purpose='exclude', allowed=False)
    rows[2].update(mapping_excluded=True)
    result = dialogue.catalog(turn, ReferenceIntent(page=2))
    assert result['candidates'] == 5386
    for reason in ('1 个区域保留为独立测试', '1 个区域暂不用', '1 个区域所在图片已跳过'):
        assert reason in result['message']


def test_batch_saved_and_reclassified_origins(auto, tmp_path):
    from spectrumagent.annotation import confirmation
    s, app, _, _, pp, _ = auto
    other = LabelStore(s.paths.database).add(SimpleLabelRequest(
        project_id=pp['project_id'], name='PE', color_hex='#2266aa'))
    cube, _ = create(s, tmp_path, 'batch')
    assert prepare(app, cube, image_label_id=pp['id'])['status'] == 'ready'
    plan = confirmation.summary(s, cube, confirmation.Selection(cube_ids=[cube], include_suggestions=True))
    assert plan['operation'] and not call(s, cube)['rows']
    request = confirmation.Submit(operation=plan['operation'],
                                  revisions={cube: plan['items'][0]['revision']})
    assert submit(s, cube, request)['results'][0]['saved']
    rows = call(s, cube)['rows']
    assert len(rows) == 2 and all(r['origin'] == 'image' and r['allowed'] for r in rows)
    call(s, cube, 'configure', changes=[dict(key=rows[0]['key'], purpose='exclude', allowed=False)])
    excluded_id = rows[0]['region_id']
    s.sessions.reclassify(cube, s.sessions._state(cube).revision, other['id'], pp['id'])
    act(s, cube, 'checked')
    assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    rows = call(s, cube)['rows']
    assert len(rows) == 2 and all(r['origin'] == 'reclassified' and r['label_id'] == other['id'] for r in rows)
    assert [r['region_id'] for r in rows if not r['allowed'] and r['purpose'] == 'exclude'] == [excluded_id]
    assert sum(r['allowed'] for r in rows) == 1
