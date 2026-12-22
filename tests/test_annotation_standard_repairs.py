"""ER1–ER4. Isolated ENVI frames, real frozen rounds and review transactions."""
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from spectrumagent.annotation import references, standards as std
from spectrumagent.data import DataError
from test_annotation_standards import (standards, auto, scene, workspace, library, install,
    call, freeze, files, prepare, reopen, act, PP, PE, AXIS)
from test_annotation_references import create, call_project
from test_annotation_preparation import request, wait
from test_annotation_folders import LabelStore, prefill


def dense_library(path, manage, args):
    path.write_text('wavelength,PP,PE\n'+''.join(
        f'{w},{.12+(w-1100)*.016},{.68-(w-1100)*.016}\n' for w in range(1098,1138)), encoding='utf8')
    return install(manage, dict(args, mapping=args['mapping'][:2],
        sha256=sha256(path.read_bytes()).hexdigest(),
        metadata=dict(args['metadata'], sampling='dense', unit='nm', quantity='reflectance')))


@pytest.mark.parametrize('standards',['dense'],indirect=True)
@pytest.mark.parametrize('unit,width,valid', [('nm',4,True),('µm',.004,True),('um',4,False),
                                              ('mm',4,False),('unknown',4,False)])
def test_mixed_targets_width(standards,tmp_path,unit,width,valid):
    s,app,_,a,keys,pp,pe,path,manage,args=standards
    b,_=create(s,tmp_path,'second',.001,meta=dict(AXIS,fwhm=[width]*8,**{'FwHm_  Units':unit}))
    scope=dict(targets=[a,b],selected=keys,standard_id=dense_library(path,manage,args))
    before=files(s)
    if valid:
        plan=call(s,a,'preview',**scope)
        token=call(s,a,'freeze',preview=plan['preview'],**scope)['preview']
        manager=app.state.annotation_preparation
        task=manager.start(a,request([a,b],image_label_id=pp))
        assert wait(manager,a,task['job_ref'])['ready_count']==2
        assert s.read(b)['candidates'][0]['batch_allowed'] and s.read(b)['image_label_id']==pp
        with std.connect_database(s.paths.database) as db:
            assert references.load(db,token)['external']['transform']['widths']==[4]*8
    else:
        for action in ('preview','freeze'):
            with pytest.raises(DataError) as exc:
                call(s,a,action,**scope)
            assert 'second' in str(exc.value) and 'FWHM' in str(exc.value)
            if unit=='um':
                assert '4000 nm' in str(exc.value)
        assert not s._load(a) and not s._load(b)
    assert files(s)==before


@pytest.mark.parametrize('unit', ['um','unverified'])
def test_sample_width_rejected(monkeypatch,request,unit):
    monkeypatch.setitem(AXIS,'fwhm',[4]*8)
    monkeypatch.setitem(AXIS,'FWHM UNITS',unit)
    if unit=='unverified':
        # The catalog already excludes invalid samples, before authorization.
        s,_,_,_,pp,_=request.getfixturevalue('auto')
        from test_annotation_references import draw, ticket, submit
        t,_=create(s,request.getfixturevalue('tmp_path'),'bad-width')
        draw(s,t,pp['id'],3)
        assert submit(s,t,ticket(s,t))['results'][0]['saved']
        result=call(s,t)
        assert not result['rows'] and any('FWHM' in row['reason'] for row in result['skipped'])
        return
    s,_,_,t,keys,_,_,path,manage,args=request.getfixturevalue('standards')
    token=dense_library(path,manage,args)
    with pytest.raises(DataError) as exc:
        freeze(s,t,keys,standard_id=token)
    assert '带宽' in str(exc.value) and 'ref' in str(exc.value)


@pytest.mark.parametrize('name,unit', [('Wavelength Units','nm'),('WAVELENGTH  UNITS','Nanometers'),
                                       ('wavelength_units','nm'),('WaVelength _ Units','μm'),
                                       ('wavelength Units','µm'),('WAVELENGTH UNITS','micrometers')])
def test_equivalent_spectral_headers(name,unit):
    micro=unit not in ('nm','Nanometers')
    w=np.asarray(AXIS['wavelength'])/(1000 if micro else 1)
    meta={name:unit,'FWHM_units':'nm' if micro else 'um','value_mode':'reflectance',
          'scale_applied':True,'scale_factor':1}
    ds=SimpleNamespace(wavelengths=w,metadata=meta,fwhm=[4 if micro else .004]*8,shape=(1,1,8))
    spec=references.axis(ds)
    assert spec['unit']==('um' if micro else 'nm')
    assert spec['fwhm']==[.004 if micro else 4]*8
    np.testing.assert_allclose(np.asarray(spec['wavelengths'])*(1000 if micro else 1), AXIS['wavelength'], rtol=1e-14)


@pytest.mark.parametrize('bad',[{}, {'Wavelength Units':'mm'},
    {'Wavelength Units':'nm','wavelength_units':'um'}, {'Wavelength Units':'nm','wavelength_units':'nm'},
    {'wavelength_units':'nm','FWHM units':'nm','FWHM_UNITS':'um'},
    {'wavelength_units':'nm','fwhm units':'nm'}])
def test_missing_and_ambiguous_units(bad):
    meta=dict(bad,value_mode='reflectance',scale_factor=1,scale_applied=True)
    ds=SimpleNamespace(metadata=meta,wavelengths=AXIS['wavelength'],fwhm=None,shape=(1,1,8))
    with pytest.raises(DataError):
        references.axis(ds)


@pytest.mark.parametrize('width',[4.4,4.8])
@pytest.mark.parametrize('axis_unit',['nm','um'])
def test_roundoff_never_extrapolates(width,axis_unit):
    scale=1000 if axis_unit=='um' else 1
    spec=dict(wavelengths=np.array(AXIS['wavelength'])/scale,unit=axis_unit,fwhm=[width/scale]*8)
    x=np.arange(11000-round(width*5),11351+round(width*5),2)/10
    y=.4+.15*np.sin(x)
    nm=std.alignment(x,spec,'dense')[1](y)
    micro=x/1000*1000
    info,transform=std.alignment(micro,spec,'dense')
    assert micro[0]<=info['window'][0] and info['window'][1]<=micro[-1]
    np.testing.assert_allclose(transform(y),nm,atol=2e-12,rtol=0)
    for i,sign in [(0,1),(-1,-1)]:
        for delta in [.2,1e-9]:
            short=micro.copy()
            short[i]+=sign*delta
            with pytest.raises(DataError):
                std.alignment(short,spec,'dense')


def test_legacy_round_restart(standards,workspace,monkeypatch):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    version=install(manage,args)
    before=files(s)
    with monkeypatch.context() as m:
        m.setattr(std,'METHOD','external-angle-v1')
        ref=freeze(s,t,keys,standard_id=version)
        assert prepare(app,t,image_label_id=pp)['status']=='ready'
        act(s,t,'reject',1)
    s,app=reopen(workspace)
    job=s.read(t)
    with std.connect_database(s.paths.database) as db,pytest.raises(DataError):
        references.verify(s,db,t,ref)
    assert 'recommendation' not in job['candidates'][0]
    with pytest.raises(DataError):
        prepare(app,t,reference_id=ref)
    new=freeze(s,t,keys,standard_id=version)
    assert new!=ref and prepare(app,t,image_label_id=pp)['reused_contours']
    assert s.read(t)['candidates'][1]==job['candidates'][1] and files(s)==before


@pytest.mark.parametrize('change',['sha','mapping','identity','missing','write','healthy'])
@pytest.mark.parametrize('mode',['single','batch','folder'])
def test_image_class_transaction(standards,tmp_path,monkeypatch,change,mode):
    """Recheck target identity, scope and authorization inside review writes."""
    from spectrumagent.annotation import image_class
    from test_annotation_folders import run_folder
    s,app,identity,_,keys,pp,pe,path,manage,args=standards
    root=tmp_path/'source'
    (root/'训练集/批次A/PP').mkdir(parents=True)
    t,_=create(s,tmp_path,'训练集/批次A/PP/joint',.001)
    if mode=='folder':
        store=LabelStore(s.paths.database)
        run_folder(app,t,store.apply_tree(prefill(store,dict(project_id=call_project(s,t),root=str(root),cube_ids=[t]))))
    else:
        assert prepare(app,t,image_label_id=pp)['status']=='ready'
    job=s.read(t)
    c=job['candidates'][0]
    initial=s.sessions.drafts.get(t)
    before=files(s)
    monkeypatch.setattr(app.state.experiments.archive,'model_metadata',lambda *a:pytest.fail('no archive lookup'))
    calls=[]
    original=image_class.verify_job
    def verify(*args,**kw):
        calls.append(True)
        if change=='write':
            raise DataError('IMAGE_CLASS_CONFLICT','写入前类别已变化')
        return original(*args,**kw)
    monkeypatch.setattr(image_class,'verify_job',verify)
    if change=='sha':
        source=s.registry.get(t)[0].data_path
        from pathlib import Path
        raw=Path(source).read_bytes()
        Path(source).write_bytes(raw[:-1]+bytes([raw[-1]^1]))
    elif change in ('mapping','identity','missing'):
        stored=s._load(t)
        if change=='mapping':
            stored['request']['image_label_id']=pe
        elif change=='identity':
            stored['image_label_id']=pe
        else:
            stored.pop('image_label_id')
        s._store(stored)
    common=dict(job_ref=job['job_ref'],revision=job['current_revision'])
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        url=f'/api/v1/datasets/{t}/annotations/auto/'
        if mode=='batch':
            res=api.post(url+'decide',json=dict(common,action='adopt',candidates=[c['candidate_ref']]))
        else:
            res=api.post(url+'review',json=dict(common,action='accept',candidate_ref=c['candidate_ref']))
    assert files(s)==before
    if change=='healthy':
        assert res.is_success and calls
        assert s.read(t)['candidates'][0]['reviewed_label_id']==pp
        return
    assert res.status_code in (400,409),res.text
    assert s.sessions.drafts.get(t)==initial
    stale=s.read(t)
    if change!='sha':
        assert stale['needs_refresh'] and not stale['candidates'][0]['batch_allowed']
    assert 'recommendation' not in stale['candidates'][0]
    assert stale['candidates'][0]['status']=='pending'


def test_retry_metadata_change(standards,monkeypatch):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    before=files(s)
    manager=app.state.annotation_preparation
    with monkeypatch.context() as patch:
        def fail(*a):
            raise DataError('SIMULATED','failed')
        patch.setattr(s,'_masks',fail)
        parent=manager.start(t,request([t],image_label_id=pp))['job_ref']
        assert wait(manager,t,parent)['failed_count']==1
    previous=s.sessions.drafts.get(t)
    with std.connect_database(s.paths.database) as db:
        db.execute("UPDATE label SET deleted_at='archived' WHERE id=?",(pp,))
    child=manager.retry(t,parent)['job_ref']
    row=wait(manager,t,child)['items'][0]
    assert row['status']=='failed' and row['error']['code']=='INVALID_LABEL'
    assert s.sessions.drafts.get(t)==previous and files(s)==before


def test_archive_removed_update_and_undo(standards,monkeypatch):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    assert prepare(app,t,image_label_id=pp)['status']=='ready'
    job=s.read(t)
    before=files(s)
    act(s,t,'reject',1)
    history=s.read(t)['candidates'][1]
    monkeypatch.setattr(app.state.experiments.archive,'model_metadata',lambda *a:pytest.fail('no archive lookup'))
    assert s.read(t)['candidates'][1]==history
    assert prepare(app,t,image_label_id=pp)['reused_contours']
    refreshed=s.read(t)
    assert refreshed['job_ref']==job['job_ref'] and refreshed['candidates'][1]==history
    assert refreshed['candidates'][0]['batch_allowed'] and 'recommendation' not in refreshed['candidates'][0]
    s.sessions.undo(t)
    restored=s.read(t)['candidates'][1]
    assert restored['status']=='pending' and restored['draft_label_id']==pp
    assert files(s)==before


@pytest.mark.parametrize('unit_key',['Wavelength Units','wavelength_units','WAVELENGTH   UNITS'])
def test_header_spelling_full_round(monkeypatch,request,unit_key):
    # Use the same non-default spelling on confirmed examples and the target.
    wavelengths=AXIS['wavelength']
    monkeypatch.delitem(AXIS,'wavelength units')
    monkeypatch.setitem(AXIS,unit_key,'um')
    monkeypatch.setitem(AXIS,'wavelength',[v/1000 for v in wavelengths])
    s,app,_,t,keys,pp,pe,path,manage,args=request.getfixturevalue('standards')
    before=files(s)
    from pathlib import Path
    hdr=Path(s.registry.readable(t)[0].header_path)
    original=(hdr.read_bytes(),hdr.stat().st_mtime_ns)
    # The shared fixture divides AXIS by 1000 for its CSV. Here AXIS is
    # already in um. Independently specify the physical standard in nm.
    path.write_text('wavelength,PP,PE\n'+''.join(
        f'{w},{a},{b}\n' for w,a,b in zip(range(1100,1140,5),PP,PE)),encoding='utf8')
    args.update(mapping=[pp,pe],sha256=sha256(path.read_bytes()).hexdigest(),
                metadata=dict(args['metadata'],unit='nm',quantity='reflectance'))
    ref=freeze(s,t,keys,standard_id=install(manage,args))
    with std.connect_database(s.paths.database) as db:
        assert references.verify(s,db,t,ref)['external']
    assert prepare(app,t,image_label_id=pp)['status']=='ready'
    job=s.read(t)
    c=job['candidates'][0]
    assert c['draft_label_id']==pp and 'recommendation' not in c
    from spectrumagent.annotation.automatic import AutoPreview
    curve=s.preview(t,AutoPreview(job_ref=job['job_ref'],mode='spectra',candidate_ref=c['candidate_ref']))
    np.testing.assert_allclose(curve['axis'],AXIS['wavelength'],atol=0,rtol=0)
    assert curve['unit']=='um' and (hdr.read_bytes(),hdr.stat().st_mtime_ns)==original
    assert files(s)==before


def test_legacy_project_archive_mapping_cannot_reopen_classifier(library,monkeypatch):
    from pydantic import ValidationError
    s,app,_,t,keys,pp,pe=library
    before=files(s)
    original=s.sessions.drafts.get(t)
    ref=freeze(s,t,keys)
    for mapping in ({'1':pp,'2':pe},{'1':pe,'2':pp}):
        with pytest.raises(ValidationError):
            prepare(app,t,reference_id=ref,model_id='test',class_mapping=mapping)
    assert s.read(t)['status']=='empty'
    assert files(s)==before and s.sessions.drafts.get(t)==original
