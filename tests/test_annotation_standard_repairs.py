"""ER1–ER4. Isolated ENVI frames, real frozen rounds and review transactions."""
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from spectrumagent.annotation import references, standards as std
from spectrumagent.annotation.auto_model import AnnotationModel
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
        task=manager.start(a,request([a,b],reference_id=token))
        assert wait(manager,a,task['job_ref'])['ready_count']==2
        assert s.read(b)['candidates'][0]['batch_allowed']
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
    adapter=object.__new__(AnnotationModel)
    adapter.metadata={'wavelengths_nm':AXIS['wavelength']}
    adapter.prepare(ds)
    np.testing.assert_array_equal(adapter.weights,np.eye(8))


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
        assert prepare(app,t,reference_id=ref)['status']=='ready'
        act(s,t,'reject',1)
    s,app=reopen(workspace)
    job=s.read(t)
    assert job['reference_issue'] and not job['candidates'][0]['batch_allowed']
    with pytest.raises(DataError):
        act(s,t,'accept',0,reference_id=ref,label_id=pp,choice='recommendation')
    with pytest.raises(DataError):
        act(s,t,'adopt',reference_id=ref,candidates=[job['candidates'][0]['candidate_ref']])
    new=freeze(s,t,keys,standard_id=version)
    assert new!=ref and prepare(app,t,reference_id=new)['reused_contours']
    assert s.read(t)['candidates'][1]==job['candidates'][1] and files(s)==before


def joint_case(standards, monkeypatch, target=None):
    from test_annotation_evidence import model
    s,app,identity,t,keys,pp,pe,path,manage,args=standards
    t=target or t
    label=next(l for l in s.labels(t) if l['id']==pp)
    label['project_id']=call_project(s,t)
    opts,fake=model(s,label,monkeypatch)
    fake.decision_function=lambda X,w: np.tile([.97,.03],(len(X),1))
    version=install(manage,args)
    ref=freeze(s,t,keys,standard_id=version)
    assert prepare(app,t,reference_id=ref,**opts)['status']=='ready'
    job=s.read(t)
    assert job['candidates'][0]['batch_allowed']
    return job,version,opts


@pytest.mark.parametrize('change',['sha','mapping','identity','missing','write','healthy'])
@pytest.mark.parametrize('mode',['single','batch','folder'])
def test_archive_transaction(standards,tmp_path,monkeypatch,change,mode):
    s,app,identity,_,keys,pp,pe,path,manage,args=standards
    root=tmp_path/'source'
    (root/'训练集/批次A/PP').mkdir(parents=True)
    t,_=create(s,tmp_path,'训练集/批次A/PP/joint',.001)
    job,version,opts=joint_case(standards,monkeypatch,t)
    if mode=='folder':
        store=LabelStore(s.paths.database)
        store.apply_tree(prefill(store,dict(project_id=call_project(s,t),root=str(root),cube_ids=[t])))
        job=s.read(t)
    c=job['candidates'][0]
    initial=s.sessions.drafts.get(t)
    before=files(s)
    meta=s.archive.model_metadata('test')
    calls=[]
    def get(identifier):
        calls.append(identifier)
        if change=='missing' or change=='write' and len(calls)>1:
            raise DataError('MISSING','archive missing')
        if change=='identity':
            return dict(meta,model_id='replaced')
        if change=='mapping':
            return dict(meta,classes={1:'PE',2:'PP'})
        if change=='sha':
            return dict(meta,sha256='c'*64)
        return meta
    monkeypatch.setattr(s.archive,'model_metadata',get)
    common=dict(job_ref=job['job_ref'],revision=job['current_revision'],reference_id=job['reference_id'])
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        url=f'/api/v1/datasets/{t}/annotations/auto/'
        if mode=='batch':
            res=api.post(url+'decide',json=dict(common,action='adopt',candidates=[c['candidate_ref']]))
        else:
            source=dict(choice='folder',folder_token=c['folder']['token']) if mode=='folder' else dict(choice='recommendation')
            res=api.post(url+'review',json=dict(common,action='accept',label_id=pp,
                candidate_ref=c['candidate_ref'],**source))
    assert files(s)==before
    if change=='healthy':
        assert res.is_success and len(calls)==2
        return
    assert res.status_code in (400,409) and '归档' in res.text
    assert s.sessions.drafts.get(t)==initial
    calls_before=len(calls)
    stale=s.read(t)
    assert len(calls)==calls_before+1
    assert '归档' in stale['reference_issue']
    cand=stale['candidates'][0]
    assert not cand['batch_allowed'] and not cand['recommendation']['label_id']
    assert not (cand.get('folder') or {}).get('token')
    assert cand['recommendation']['archive']==c['recommendation']['archive']


def test_retry_metadata_change(standards,monkeypatch):
    from test_annotation_evidence import model
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    label=next(l for l in s.labels(t) if l['id']==pp)
    label['project_id']=call_project(s,t)
    opts,_=model(s,label,monkeypatch)
    ref=freeze(s,t,keys,standard_id=install(manage,args))
    before=files(s)
    manager=app.state.annotation_preparation
    with monkeypatch.context() as patch:
        def fail(*a):
            raise DataError('SIMULATED','failed')
        patch.setattr(s,'_masks',fail)
        parent=manager.start(t,request([t],reference_id=ref,**opts))['job_ref']
        assert wait(manager,t,parent)['failed_count']==1
    meta=s.archive.model_metadata('test')
    monkeypatch.setattr(s.archive,'model_metadata',lambda _:dict(meta,classes={1:'PE',2:'PP'}))
    previous=s.sessions.drafts.get(t)
    child=manager.retry(t,parent)['job_ref']
    row=wait(manager,t,child)['items'][0]
    assert row['status']=='failed' and row['error']['code']=='AUTO_MODEL_CHANGED'
    assert s.sessions.drafts.get(t)==previous and files(s)==before


def test_archive_removed_update_and_undo(standards,monkeypatch):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    job,version,opts=joint_case(standards,monkeypatch)
    before=files(s)
    act(s,t,'reject',1)
    history=s.read(t)['candidates'][1]
    def missing(*args):
        raise FileNotFoundError
    monkeypatch.setattr(s.archive,'model_metadata',missing)
    assert s.read(t)['candidates'][1]==history
    new=freeze(s,t,keys,standard_id=version)
    assert prepare(app,t,reference_id=new)['reused_contours']
    refreshed=s.read(t)
    assert refreshed['job_ref']==job['job_ref'] and refreshed['candidates'][1]==history
    assert refreshed['candidates'][0]['batch_allowed']
    assert 'archive' not in refreshed['candidates'][0]['recommendation']
    s.sessions.undo(t)
    restored=s.read(t)['candidates'][1]
    assert restored['status']=='pending' and not restored['recommendation']['label_id']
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
    assert prepare(app,t,reference_id=ref)['status']=='ready'
    job=s.read(t)
    c=job['candidates'][0]
    assert c['recommendation']['label_id']==pp
    from spectrumagent.annotation.automatic import AutoPreview
    curve=s.preview(t,AutoPreview(job_ref=job['job_ref'],mode='spectra',candidate_ref=c['candidate_ref']))
    np.testing.assert_allclose(curve['axis'],AXIS['wavelength'],atol=0,rtol=0)
    assert curve['unit']=='um' and (hdr.read_bytes(),hdr.stat().st_mtime_ns)==original
    assert files(s)==before


def test_legacy_project_archive_preserves_verified_mapping(library,monkeypatch):
    from spectrumagent.annotation.auto_model import verify_joint
    from test_annotation_evidence import model
    s,app,_,t,keys,pp,pe=library
    label=next(l for l in s.labels(t) if l['id']==pp)
    label['project_id']=call_project(s,t)
    opts,_=model(s,label,monkeypatch)
    ref=freeze(s,t,keys)
    assert prepare(app,t,reference_id=ref,**opts)['status']=='ready'
    job=s._load(t)
    job['model'].pop('joint_signature')
    with std.connect_database(s.paths.database) as db:
        verify_joint(s.archive,db,job)
        meta=s.archive.model_metadata('test')
        monkeypatch.setattr(s.archive,'model_metadata',lambda _:dict(meta,sha256='c'*64))
        with pytest.raises(DataError):
            verify_joint(s.archive,db,job)
