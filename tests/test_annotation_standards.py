"""External standards use isolated publications and real dataset/HTTP boundaries."""
import numpy as np
import pytest
from fastapi.testclient import TestClient

from spectrumagent.annotation import standards as std
from spectrumagent.data import DataError
from test_annotation_references import (AXIS, PP, PE, auto, scene, workspace, library,
    call, prepare, act, freeze, files, reopen, submit, ticket)


@pytest.fixture
def standards(monkeypatch, tmp_path, request):
    if getattr(request, 'param', None)=='dense':
        monkeypatch.setitem(AXIS,'fwhm',[4]*8)
    for key, value in {'sensor type':'Test-1','physical quantity':'reflectance',
                       'measurement conditions':'lab','preprocessing':'none',
                       'imaging mode':'reflection','calibration status':'white_dark'}.items():
        monkeypatch.setitem(AXIS, key, value)
    s, app, identity, target, keys, pp, pe = request.getfixturevalue('library')
    path = tmp_path/'source'/'curves.csv'
    path.write_text('wavelength,PP,PE,PP2,excluded\n'+''.join(
        f'{w/1000},{a*100},{b*100},{a*100},0\n' for w,a,b in zip(AXIS['wavelength'],PP,PE)),encoding='utf8')
    def manage(action, **kwargs):
        return std.request(s,target,std.StandardRequest(action=action,**kwargs))
    meta = dict(source='test',version='v1',instrument='Test-1',conditions='lab',unit='μm',
                quantity='percent',processing='none',sampling='centers')
    args = dict(metadata=meta, mapping=[pp,pe,pp,None], path=str(path),
                sha256=manage('inspect',path=str(path))['sha256'])
    return s, app, identity, target, keys, pp, pe, path, manage, args


def install(manage, args):
    token = manage('preview',**args)['preview']
    return manage('apply',preview=token,**args)['revision']


@pytest.mark.parametrize('raw,detail',[
    ('wavelength,AA, aa','第 3 列'),('wavelength,','第 2 列'),('wavelength,a\n1,inf','第 2 行'),
    ('wavelength,a\n1,0\n1,0','重复'),('wavelength,a\n1,','第 2 列'),
    ('wavelength,a\n1,0,0','列数'),('wavelength,a\n1,"0','引号'),
    ('wavelength,a\n2,3\n1,2','递增'),('bands,a','首列')])
def test_csv_errors(raw,detail):
    with pytest.raises(DataError) as err:
        std.parse(raw.encode())
    assert detail in err.value.as_dict()['detail']


def test_bandpass_independent_numerical():
    x = np.arange(1096.,1140.,.5)
    spec = dict(unit='um',wavelengths=np.arange(1100,1140,5)/1000,fwhm=[.0045]*8)
    info, transform = std.alignment(x,spec,'dense')
    y = .4+.1*np.sin(x)
    # Composite midpoint quadrature, independent of the analytic integrator.
    expect = [np.interp(np.linspace(w-2.25,w+2.25,18000,endpoint=False)+.000125,x,y).mean()
              for w in range(1100,1140,5)]
    np.testing.assert_allclose(transform(y),expect,atol=1e-10,rtol=0)
    assert info['widths']==[4.5]*8
    for bad in [x[9:],np.delete(x,slice(10,16))]:
        with pytest.raises(DataError):
            std.alignment(bad,spec,'dense')
    for widths in [None,[0]*8,[-1]*8]:
        with pytest.raises(DataError):
            std.alignment(x,dict(spec,fwhm=widths),'dense')


def test_http_publication_and_curves(standards,workspace):
    s,app,identity,t,keys,pp,pe,path,manage,args = standards
    before = files(s)
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        def post(endpoint, **kw):
            return api.post(f'/api/v1/datasets/{t}/annotations/auto/'+endpoint,json=kw)
        p = post('standards',action='preview',**args).json()
        assert manage('current')['active'] is None and files(s)==before
        assert not post('standards',action='apply',preview=p['preview'],**dict(args,mapping=[pe,pp,pp,None])).is_success
        token = post('standards',action='apply',preview=p['preview'],**args).json()['revision']
        scope = dict(selected=keys,targets=[t],standard_id=token)
        assert not post('references',action='freeze',preview=token,**scope).is_success
        plan = post('references',action='preview',**scope).json()
        ext = plan['external']
        assert not ext['reason'] and [r['objects'] for r in ext['counts']]==[2,2]
        assert len(ext['checks'])==4 and len(ext['plot']['series'])==7
        np.testing.assert_allclose(ext['plot']['series'][0]['values'], PP, atol=1e-12)
        ref = post('references',action='freeze',preview=plan['preview'],**scope).json()['preview']
        assert not post('start',**dict(revision=0,view={'bands':[5,3,1]},image_label_id=pp,reference_id=ref)).is_success
        assert prepare(app,t,image_label_id=pp)['status']=='ready'
        job=s.read(t)
        a,b=job['candidates']
        assert a['draft_label_id']==b['draft_label_id']==pp and 'recommendation' not in a
        assert a['batch_allowed'] and b['batch_allowed']
        curve=post('preview',mode='spectra',job_ref=job['job_ref'],candidate_ref=a['candidate_ref']).json()
        np.testing.assert_allclose(curve['mean'],PP,atol=1e-6)
        assert not curve.get('references')
        assert post('decide',job_ref=job['job_ref'],action='adopt',revision=job['current_revision'],
                    candidates=[a['candidate_ref']]).is_success
    s,app = reopen(workspace)
    act(s,t,'accept',1)
    act(s,t,'checked')
    assert files(s)==before
    assert submit(s,t,ticket(s,t))['results'][0]['saved']
    assert len(files(s))==len(before)+7
    prov = s.sessions.drafts.get(t)['document']['regions'][0]['provenance']
    assert prov['choice']=='image' and prov['reviewed_label_id']==pp
    assert 'recommendation' not in prov and prov['reference_id'] is None


def test_insufficient_and_incorrect_mapping(standards):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    token=install(manage,dict(args,mapping=[pe,pp,pe,None]))
    for selected in (keys, keys[:2],keys[:1]):
        scope=dict(selected=selected,targets=[t],standard_id=token)
        plan=call(s,t,'preview',**scope)
        assert plan['external']['reason']
        with pytest.raises(DataError):
            call(s,t,'freeze',preview=plan['preview'],**scope)
    with pytest.raises(DataError):
        freeze(s,t,keys,standard_id='a'*64)


@pytest.mark.parametrize('change',['moved','edited','revoke','new'])
def test_invalidated_before_adoption(standards,change):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    token=install(manage,args)
    ref=freeze(s,t,keys,standard_id=token)
    with std.refs.connect_database(s.paths.database) as db:
        assert std.refs.verify(s,db,t,ref)['external']
    before=files(s)
    if change=='moved':
        path.rename(path.with_suffix('.old'))
    if change=='edited':
        path.write_text('replaced',encoding='utf8')
    if change=='revoke':
        manage('revoke',revision=token)
    if change=='new':
        install(manage,dict(args,revision=token))
    with std.refs.connect_database(s.paths.database) as db, pytest.raises(DataError):
        std.refs.verify(s,db,t,ref)
    with pytest.raises(DataError):
        prepare(app,t,reference_id=ref)
    assert not s.sessions.drafts.get(t) and not s._load(t)
    assert files(s)==before


@pytest.mark.parametrize('field,value',[
    ('sensor type','another'),('measurement conditions','outdoor'),('physical quantity','dn'),
    ('physical quantity','absorbance'),('preprocessing','snv'),('BBL',[1]*7+[0]),
    ('bbl',[1]),('spectral response','unhandled'),('sensor type',None)])
def test_incompatible_header(field,value):
    from types import SimpleNamespace
    metadata = dict(AXIS, value_mode='reflectance',scale_factor=1,scale_applied=True)
    metadata.update({'sensor type':'model','measurement conditions':'lab',
                     'physical quantity':'reflectance','preprocessing':'none',
                     'imaging mode':'reflection','calibration status':'white_dark'})
    ds=SimpleNamespace(name='sample',metadata=metadata,shape=(1,1,8),wavelengths=AXIS['wavelength'],fwhm=None)
    meta=dict(instrument='model',conditions='lab')
    spec=std.refs.axis(ds)
    std.compatible(ds,meta,spec)
    metadata[field]=value
    with pytest.raises(DataError):
        std.compatible(ds,meta,spec)


def test_metadata_changed_and_project_isolation(standards,tmp_path):
    from spectrumagent.projects import Projects
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    before=files(s)
    p=manage('preview',**args)
    for change in [dict(quantity='dn'),dict(quantity='absorbance'),dict(quantity='unknown'),
                   dict(processing='processed'),dict(instrument='unknown'),dict(quantity='reflectance')]:
        with pytest.raises(DataError):
            manage('preview',**dict(args,metadata=dict(args['metadata'],**change)))
    with pytest.raises(DataError):
        manage('apply',preview=p['preview'],**dict(args,metadata=dict(args['metadata'],version='other')))
    with pytest.raises(DataError):
        manage('preview',**dict(args,mapping=[pp,pe,pp,'deleted']))
    original=path.read_bytes()
    path.write_bytes(original.replace(b'PP2',b'new'))
    with pytest.raises(DataError):
        manage('apply',preview=p['preview'],**args)
    path.write_bytes(original)
    token=install(manage,args)
    assert manage('current')['revision']==token
    with pytest.raises(DataError):
        install(manage,args)
    projects=Projects(s.paths.database)
    projects.select(projects.create('isolated')['id'])
    with pytest.raises(DataError):
        manage('current')
    with std.refs.connect_database(s.paths.database) as db, pytest.raises(DataError):
        std.active_version(db,std.projects.current(db),token)
    assert files(s)==before


def test_independent_test_and_stale_preview(standards):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    token=install(manage,args)
    scope=dict(selected=keys,targets=[t],standard_id=token)
    plan=call(s,t,'preview',**scope)
    ref=freeze(s,t,keys,standard_id=token)
    call(s,t,'configure',changes=[dict(key=keys[0],revision=1,purpose='test',allowed=False)])
    with pytest.raises(DataError):
        call(s,t,'freeze',preview=plan['preview'],**scope)
    with std.refs.connect_database(s.paths.database) as db, pytest.raises(DataError):
        std.refs.verify(s,db,t,ref)
    with pytest.raises(DataError):
        prepare(app,t,reference_id=ref)


def test_external_standard_cannot_authorize_an_archive(standards,monkeypatch):
    from pydantic import ValidationError
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    token=freeze(s,t,keys,standard_id=install(manage,args))
    before=files(s)
    monkeypatch.setattr(app.state.experiments.archive,'load_model',lambda *a:pytest.fail('no classifier'))
    for mapping in ({'1':pp,'2':pe},{'1':pe,'2':pp}):
        with pytest.raises(ValidationError):
            prepare(app,t,reference_id=token,model_id='test',class_mapping=mapping)
    assert s.read(t)['status']=='empty' and not s.sessions.drafts.get(t)
    assert files(s)==before


def test_continuous_stop_restart_and_update(standards,tmp_path,workspace,monkeypatch):
    from test_annotation_reference_retry_chain import request, wait, stop_on_first, masks
    from test_annotation_references import create
    s,app,_,a,keys,pp,pe,path,manage,args=standards
    from test_annotation_references import sample_request
    from spectrumagent.annotation import contours
    (tmp_path/'source'/'PP').mkdir()
    a,_=create(s,tmp_path,'PP/start',.0005)
    b,_=create(s,tmp_path,'PP/second',.01)
    before=files(s)
    assert prepare(app,b)['status']=='ready'
    original=s._load(b)
    scope=dict(selected=keys,targets=[a,b],standard_id=install(manage,args))
    token=call(s,a,'preview',**scope)['preview']
    call(s,a,'freeze',preview=token,**scope)
    with pytest.raises(DataError):
        app.state.annotation_preparation.start(a,request([a,b],reference_id=token))
    req=sample_request(s,[a,b],keys)
    manager=app.state.annotation_preparation
    def fail(*args,**kw):
        raise DataError('AUTO_FAILED','injected')
    with monkeypatch.context() as patch:
        patch.setattr(s,'_masks',fail)
        patch.setattr(contours,'filter_masks',fail)
        first=manager.start(a,req)['job_ref']
        assert [r['status'] for r in wait(manager,a,first)['items']]==['failed','failed']
    middle=stop_on_first(s,app,a,first,monkeypatch)
    last=stop_on_first(s,app,a,middle,monkeypatch)
    assert s._load(b)['candidates']==original['candidates']
    assert s.read(b)['needs_refresh'] and not any(c['batch_allowed'] for c in s.read(b)['candidates'])
    s,app=reopen(workspace)
    manager=app.state.annotation_preparation
    with pytest.raises(DataError):
        manager.retry(a,middle)
    calls=[]
    def segment(cube,*args):
        calls.append(cube)
        return masks()
    monkeypatch.setattr(s,'_masks',segment)
    result=wait(manager,a,manager.retry(a,last)['job_ref'])
    assert result['ready_count']==2 and calls==[a]
    assert s.read(b)['reference_id']==s.read(a)['reference_id']==req.sam.reference_id
    act(s,b,'split',0,axis='x',position=50)
    assert sum(bool(c.get('parent_ref')) for c in s.read(b)['candidates'])==2
    s.sessions.undo(b)
    assert len(s.read(b)['candidates'])==2 and files(s)==before


def test_path_and_size_limits(tmp_path):
    path=tmp_path/'huge.csv'
    path.write_bytes(b'0'*(std.LIMIT+1))
    for name in [str(path),'local.csv',str(tmp_path/'..'/'other.csv'),str(tmp_path/'a.txt')]:
        with pytest.raises(DataError):
            std.raw_file(name)


@pytest.mark.parametrize('standards',['dense'],indirect=True)
def test_dense_band_integration_and_unknown(standards,tmp_path):
    from test_annotation_references import create
    s,app,_,a,keys,pp,pe,path,manage,args=standards
    before=files(s)
    # A linear ramp integrates to its center across a symmetric channel.
    path.write_text('wavelength,PP,PE\n'+''.join(
        f'{w},{.12+(w-1100)*.016},{.68-(w-1100)*.016}\n' for w in range(1098,1138)),encoding='utf8')
    args.update(mapping=[pp,pe],sha256=manage('inspect',path=str(path))['sha256'],
                metadata=dict(args['metadata'],sampling='dense',unit='nm',quantity='reflectance'))
    version=install(manage,args)
    scope=dict(selected=keys,targets=[a],standard_id=version)
    plan=call(s,a,'preview',**scope)
    assert not plan['external']['reason']
    np.testing.assert_allclose(plan['external']['plot']['series'][0]['values'],PP,atol=1e-12)
    ref=call(s,a,'freeze',preview=plan['preview'],**scope)['preview']
    with std.refs.connect_database(s.paths.database) as db:
        external=std.refs.verify(s,db,a,ref)['external']
    assert external['transform']['widths']==[4]*8
    assert prepare(app,a,image_label_id=pp)['status']=='ready'
    assert 'recommendation' not in s.read(a)['candidates'][0]
    foreign,_=create(s,tmp_path,'unknown',.18)
    token=freeze(s,foreign,keys,standard_id=version)
    with std.refs.connect_database(s.paths.database) as db:
        verified=std.refs.verify(s,db,foreign,token)
    ds=s.registry.readable(foreign)[0]
    mask=np.zeros((12,18),bool)
    mask[2:8,3:9]=True
    measurement=std.refs.match(verified,ds,mask,lambda:None)
    assert not measurement['label_id'] and measurement['risk']!='normal'
    assert not s._load(foreign)
    assert files(s)==before


def test_one_missing_channel_is_not_interpolated():
    centers = np.arange(1100,1140,5)
    spec = dict(unit='nm',wavelengths=centers,fwhm=[4]*8)
    hole = np.delete(centers,3)
    with pytest.raises(DataError):
        std.alignment(hole,dict(spec,wavelengths=hole,fwhm=[4]*7),'centers')
    with pytest.raises(DataError):
        std.alignment(np.delete(np.arange(1098,1138,.5),16),spec,'dense')


def test_http_revocation_cannot_be_replayed(standards):
    s,app,identity,t,keys,pp,pe,path,manage,args=standards
    before=files(s)
    version=install(manage,args)
    ref=freeze(s,t,keys,standard_id=version)
    assert prepare(app,t,image_label_id=pp)['status']=='ready'
    job=s.read(t)
    first=job['candidates'][0]['candidate_ref']
    common=dict(job_ref=job['job_ref'],revision=job['current_revision'],reference_id=ref)
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        def post(endpoint, **kw):
            return api.post(f'/api/v1/datasets/{t}/annotations/auto/'+endpoint,json=kw)
        revoked=post('standards',action='revoke',revision=version).json()
        assert not revoked['active'] and revoked['revision']!=version
        assert not post('standards',action='revoke',revision=version).is_success
        assert not post('standards',action='apply',preview=version,**args).is_success
        newer=install(manage,dict(args,revision=revoked['revision']))
        assert newer!=version
        assert post('decide',action='adopt',candidates=[first],**common).status_code in (400,409)
        assert post('review',action='accept',choice='recommendation',candidate_ref=first,
                    label_id=pp,**common).status_code in (400,409)
        assert not post('review',action='accept',choice='manual',candidate_ref=first,
                        label_id=pe,**common).is_success
        assert post('review',action='accept',candidate_ref=first,job_ref=job['job_ref'],
                    revision=job['current_revision']).is_success
    assert s.read(t)['candidates'][0]['reviewed_label_id']==pp
    assert files(s)==before
