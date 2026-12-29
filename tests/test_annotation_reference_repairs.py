"""P1-D regressions. Only isolated ENVI, receipts and deterministic masks."""
import numpy as np
import pytest
from test_annotation_references import (
    auto, scene, workspace, library, call, create, freeze, draw, submit, ticket,
    files, reopen, prepare, act, lib, DataError, PP, PE, AXIS, envi, AutoPreview,
)
from test_annotation_auto import masks
from test_annotation_preparation import request, wait


def change(row, **fields):
    defaults = {k:row[k] for k in ('key','object_id','batch','revision')}
    return dict(defaults, purpose='exclude', allowed=False) | fields


def save(s, cube, label, x):
    draw(s,cube,label,x)
    assert 'saved' in submit(s,cube,ticket(s,cube))['results'][0]


@pytest.mark.parametrize('grouping', ['object','batch'])
def test_republish_retains_group_not_consent(library, tmp_path, workspace, grouping):
    s,app,_,target,keys,pp,pe = library
    old = call(s,target)['rows'][0]
    hold,_ = create(s,tmp_path,'reserved',.015)
    save(s,hold,pp,3)
    holdout = call(s,target)['rows'][-1]
    field = 'object_id' if grouping=='object' else 'batch'
    token = freeze(s,target,keys,grouping=grouping)
    call(s,target,'configure',changes=[change(holdout,purpose='test',**{field:old[field]})])
    with lib.connect_database(s.paths.database) as db:
        with pytest.raises(DataError):
            lib.verify(s,db,target,token)
        if grouping=='batch':  # pre-upgrade usage, no stable fingerprint yet
            db.execute('DELETE FROM annotation_reference_identity WHERE identity=?',(old['key'],))
    save(s,old['cube_id'],old['label_id'],11)
    before = files(s)
    s,app = reopen(workspace)
    r = call(s,target,grouping=grouping)['rows'][0]
    with lib.connect_database(s.paths.database) as db:
        with pytest.raises(DataError):
            lib.check_permissions(db, lib.load(db,token), [target])
    assert r['allowed'] and r['key']!=old['key'] and r[field]==old[field]
    assert r['reserved'] and 'reserved' in r['restrictions'][0]
    with pytest.raises(DataError):
        call(s,target,'configure',changes=[change(r,**{field:''},purpose='reference',allowed=True)])
    with pytest.raises(DataError):
        call(s,target,'configure',changes=[change(r,**{field:'other'},purpose='reference',allowed=True)])
    call(s,target,'configure',changes=[change(r,purpose='reference',allowed=True)])
    with pytest.raises(DataError):
        freeze(s,target,[r['key']],grouping=grouping)
    assert files(s)==before


def test_explicit_release_is_audited_and_scoped(library, workspace):
    s,app,_,t,keys,pp,pe = library
    a=call(s,t)['rows'][0]
    save(s,a['cube_id'],a['label_id'],11)
    a,b=[r for r in call(s,t)['rows'] if r['cube_id']==a['cube_id']]
    call(s,t,'configure',changes=[change(x,purpose='test') for x in (a,b)])
    # Retain both objects unchanged so both historical holds remain identifiable.
    extra=np.zeros((12,18),bool)
    extra[9:, :4]=True
    s.sessions.edit(a['cube_id'],extra,action='confirm',label_id=a['label_id'])
    assert submit(s,a['cube_id'],ticket(s,a['cube_id']))['results'][0]['saved']
    s,app = reopen(workspace)
    before = files(s)
    result = call(s,t)
    assert len(result['history'])==2
    fresh = result['rows'][0]
    assert fresh['allowed'] and fresh['reserved']
    with pytest.raises(DataError):
        call(s,t,'configure',changes=[dict(key=fresh['key'],purpose='reference',allowed=True)])
    with pytest.raises(DataError):
        freeze(s,t,[fresh['key']])
    assert len(call(s,t)['history'])==2
    for h in result['history']:
        next_catalog = call(s,t,'configure',changes=[change(h)])
        assert next_catalog['rows'][0]['allowed']
        assert next_catalog['rows'][0]['reserved']==bool(next_catalog['history'])
        with pytest.raises(DataError):
            call(s,t,'configure',changes=[change(h)])
    assert not next_catalog['history']
    assert freeze(s,t,[fresh['key']])
    assert next_catalog['rows'][0]['object_id']==a['object_id']
    with lib.connect_database(s.paths.database) as db:
        assert db.execute('SELECT COUNT(*) FROM annotation_reference_audit WHERE successor IS NULL').fetchone()==(2,)
    assert files(s)==before


@pytest.mark.parametrize('dtype,scale,ignore', [('uint16',10000,3750),('float32',1,.3731),('float32',1,None)])
def test_declared_dn_and_support(dtype,scale,ignore):
    from types import SimpleNamespace
    data = np.full((2,3,8),scale*.45,dtype=dtype)
    data[0,0,1] = ignore if ignore else .3731
    dataset = SimpleNamespace(dtype=dtype, metadata={'scale_factor':scale,'scale_applied':True})
    if ignore:
        dataset.metadata['data ignore value']=str(ignore)
    valid = lib.valid_pixels(dataset,data.astype(float)/scale,reflectance=True)
    assert valid.sum()==(5 if ignore else 6)


@pytest.mark.parametrize('bad', [0,2,7,16])
def test_invalid_count_matches_curve_and_review(library,tmp_path,bad):
    s,app,_,_,keys,pp,pe = library
    data = np.full((12,18,8),.02,dtype=np.float32)
    data[2:8,3:9] = PP+.001
    data[2:8,11:17] = PE+.001
    y,x = np.indices((4,4)).reshape(2,-1)
    data[3+y[:bad],4+x[:bad]] = .375
    path = tmp_path/'source'/'ignore.hdr'
    envi.save_image(str(path),data,ext='.dat',metadata={**AXIS,'data ignore value':.375})
    t = str(s.registry.import_path(str(path)).datasets[0].id)
    before = files(s)
    token = freeze(s,t,keys)
    prepare(app,t,image_label_id=pp)
    j = s.read(t)
    c = j['candidates'][0]
    assert 'recommendation' not in c and c['draft_label_id']==pp
    assert s.sessions.drafts.get(t) is None
    reply = s.preview(t,AutoPreview(job_ref=j['job_ref'],candidate_ref=c['candidate_ref'],mode='spectra'))
    assert reply['counts'][0]==16-bad
    if bad<16:
        np.testing.assert_allclose(reply['mean'],PP+.001,atol=1e-6)
    else:
        assert reply['mean'] is None
    if bad>=4:
        with pytest.raises(DataError):
            prepare(app,t,reference_id=token)
        act(s,t,'accept',0)
        assert s.read(t)['candidates'][0]['reviewed_label_id']==pp
    assert before==files(s)


@pytest.mark.parametrize('other,number,normal', [(PE,7,False),([0]*7+[1],7,False),(PP*.5,7,True),(PE,1,True)])
def test_direction_and_outlier_share(library, other, number, normal):
    s,_,_,t,keys,pp,pe = library
    token = freeze(s,t,keys)
    with lib.connect_database(s.paths.database) as db:
        data = lib.load(db,token)
    from types import SimpleNamespace
    ds,_ = s.registry.readable(t)
    x = np.tile(PP,(4,4,1))
    x.reshape(-1,8)[:number] = other
    fake = SimpleNamespace(name='synthetic',shape=x.shape,dtype=x.dtype,metadata=ds.metadata,wavelengths=ds.wavelengths,fwhm=ds.fwhm,
                           read_region=lambda a,b,c,d:x[a:b,c:d])
    result = lib.match(data,fake,np.ones((4,4),bool),lambda:None)
    assert result['label_id']==(pp if normal else None)
    assert (result['reference']['spread']<=.25)==normal


@pytest.mark.parametrize('kind',['failed','empty','stopped','refresh'])
def test_retry_preserves_ready_and_original_token(library,tmp_path,monkeypatch,kind):
    s,app,_,target,keys,pp,pe = library
    from test_annotation_references import sample_request
    from spectrumagent.annotation import contours
    (tmp_path/'source'/'PP').mkdir()
    good,_ = create(s,tmp_path,'PP/retained',.001)
    target,_ = create(s,tmp_path,'PP/target',.0005)
    if kind=='refresh':
        prepare(app,target)
    req=sample_request(s,[good,target],keys)
    token=req.sam.reference_id
    before = files(s)
    manager = app.state.annotation_preparation
    original = contours.filter_masks
    def segment(cube,*args):
        if str(cube)==target:
            if kind=='empty':
                return []
            raise DataError('AUTO_CANCELED' if kind=='stopped' else 'AUTO_FAILED','临时故障')
        return masks()
    filter_calls = []
    def filter_masks(*args,**kwargs):
        filter_calls.append(args)
        if len(filter_calls)==2:
            raise DataError('AUTO_FAILED','刷新故障')
        return original(*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(s,'_masks',segment)
        if kind=='refresh':
            patch.setattr(contours,'filter_masks',filter_masks)
        job=manager.start(target,req)
        initial = wait(manager,target,job['job_ref'])
    assert initial['items'][1]['status']!='ready'
    old = s.read(good)
    act(s,good,'reject',1)
    old=s.read(good)
    retry = manager.retry(target,job['job_ref'])
    result = wait(manager,target,retry['job_ref'])
    assert result['ready_count']==2 and s.read(target)['reference_id']==token
    assert old['candidates']==s.read(good)['candidates']
    if kind=='refresh':
        assert s.read(good)['candidates'][1]['status']=='rejected'
        assert result['items'][1]['reused_contours']
    with pytest.raises(DataError):
        manager.retry(target,job['job_ref'])
    assert files(s)==before


def test_changed_support_and_duplicate_cannot_hide_holdout(library,tmp_path,monkeypatch):
    s,app,_,t,keys,pp,pe = library
    old = call(s,t)['rows'][0]
    h,_ = create(s,tmp_path,'external',.018)
    save(s,h,pp,3)
    hold = call(s,t)['rows'][-1]
    call(s,t,'configure',changes=[change(hold,purpose='test',object_id=old['object_id'])])
    c = old['cube_id']
    erase = np.zeros((12,18),bool)
    erase[3,4] = True
    s.sessions.edit(c,erase,action='erase')
    assert 'saved' in submit(s,c,ticket(s,c))['results'][0]
    copy,_ = create(s,tmp_path,'dup',.002)
    save(s,copy,pp,3)
    before = files(s)
    for cube in [c,copy]:
        row = next(r for r in call(s,t)['rows'] if r['cube_id']==cube)
        assert not row['object_id'] and row['reserved']
        assert '重新核对' in ''.join(row['restrictions'])
        call(s,t,'configure',changes=[change(row,purpose='reference',allowed=True)])
        monkeypatch.setattr(lib,'pixels',lambda *a:pytest.fail('extracted reserved values'))
        with pytest.raises(DataError):
            freeze(s,t,[row['key']])
    assert files(s)==before


def test_mixed_source_rejected_before_calibration(library,tmp_path,monkeypatch):
    s,app,_,t,keys,pp,pe = library
    data = np.full((12,18,8),.01,dtype=np.float32)
    data[2:8,3:9] = PP
    data[2:4,3:9] = PE
    path = tmp_path/'source'/'mixed-ref.hdr'
    envi.save_image(str(path),data,ext='.dat',metadata=AXIS.copy())
    c = str(s.registry.import_path(str(path)).datasets[0].id)
    save(s,c,pp,3)
    before = files(s)
    r = call(s,t)['rows'][-1]
    call(s,t,'configure',changes=[change(r,object_id='mixed',purpose='reference',allowed=True)])
    calibrate = lib.calibrate
    def checked(examples, grouping):
        assert {e['key'] for e in examples} == set(keys)
        return calibrate(examples, grouping)
    monkeypatch.setattr(lib,'calibrate',checked)
    token=freeze(s,t,[*keys,r['key']])
    with lib.connect_database(s.paths.database) as db:
        data=lib.load(db,token)
    assert [e['key'] for e in data['skipped']]==[r['key']]
    assert '混合' in data['skipped'][0]['reason']
    assert {e['key'] for e in data['examples']}==set(keys)
    assert before==files(s)


@pytest.mark.parametrize('external',['edit','job','permission','source'])
def test_retry_revalidates_frozen_inputs(library,monkeypatch,external,tmp_path):
    s,app,_,t,keys,pp,pe = library
    from test_annotation_references import sample_request
    (tmp_path/'source'/'PP').mkdir()
    t,_=create(s,tmp_path,'PP/target',.0005)
    req=sample_request(s,[t],keys)
    manager = app.state.annotation_preparation
    with monkeypatch.context() as m:
        m.setattr(s,'_masks',lambda *args:[])
        job = manager.start(t,req)
        assert wait(manager,t,job['job_ref'])['items'][0]['status']=='no_candidates'
    if external=='edit':
        draw(s,t,pp,3)
    elif external=='job':
        replacement=request([t],resegment=True,image_label_id=pp).sam
        ref=s.start(t,replacement,enqueue=False)['job_ref']
        s._run(t,ref)
        assert s.read(t)['status']=='ready' and s.read(t)['candidates']
        with pytest.raises(DataError):
            manager.retry(t,job['job_ref'])
        return
    elif external=='permission':
        call(s,t,'configure',changes=[change(call(s,t)['rows'][0])])
    else:
        from pathlib import Path
        p = Path(s.registry.get(t)[0].data_path)
        p.write_bytes(p.read_bytes()+b'X')
    before = files(s)
    old = s.sessions.drafts.get(t)
    if external=='permission':
        with pytest.raises(DataError):
            manager.retry(t,job['job_ref'])
        assert files(s)==before and old==s.sessions.drafts.get(t)
        return
    retry = manager.retry(t,job['job_ref'])
    assert wait(manager,t,retry['job_ref'])['items'][0]['status']=='failed'
    assert files(s)==before and old==s.sessions.drafts.get(t)
