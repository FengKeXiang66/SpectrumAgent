"""Real ENVI files, production API and isolated SQLite reference rounds."""
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.ndimage import binary_dilation
from spectrumagent.data.readers import BinaryReader, EnviReader, FallbackEnviReader
from spectrumagent.data.readers.header import normalize
from spectrumagent.annotation.engines.sam import packed
from test_annotation_auto import masks
from test_annotation_preparation import request, wait
from test_annotation_references import (
    auto, scene, workspace, library, call, create, freeze, draw, submit, ticket,
    files, reopen, prepare, act, lib, DataError, PP, PE, AXIS, envi, TestClient,
)


def sample(root, field, count, scale=1):
    path = root/'source'/'variant.hdr'
    path.parent.mkdir(exist_ok=True)
    values = np.full((12,18,8), .04)
    values[2:8,3:9] = PP+.001
    values[2:8,11:17] = PE+.001
    y,x = np.indices((4,4)).reshape(2,-1)
    values[3+y[:count],4+x[:count],3] = .375
    values[1,5,2] = .375  # in the surrounding ring, outside the saved region
    array = values.astype('float32') if scale==1 else np.rint(values*scale).astype('uint16')
    envi.save_image(str(path),array,ext='.dat',metadata=AXIS.copy())
    with path.open('a',encoding='ascii') as stream:
        stream.write(f'reflectance scale factor = {scale}\n')
        if field:
            stream.write(f'{field} = {.375*scale}\n')
    return path,array.astype(float)/scale


@pytest.mark.parametrize('reader', ['spectral','fallback_envi','binary'])
@pytest.mark.parametrize('field', ['Data Ignore Value','DATA_IGNORE_VALUE','data   ignore value',None])
def test_scaled_declared_value_across_readers(tmp_path,reader,field):
    path,values = sample(tmp_path,field,6,10000)
    if reader=='binary':
        # The generic binary reader consumes a key/value header without ENVI magic.
        header = path.with_suffix('.txt')
        header.write_text(path.read_text('ascii').partition('\n')[2],encoding='ascii')
        ds = BinaryReader().open(path.with_suffix('.dat'),header)
    else:
        ds = (EnviReader() if reader=='spectral' else FallbackEnviReader()).open(path)
    assert ds.metadata['reader']==reader
    coords = np.argwhere(np.ones((6,6),bool))+[2,3]
    _,stats = lib.pixels(ds,coords,lambda:None,reflectance=True)
    assert stats['valid']==(30 if field else 36)
    np.testing.assert_allclose(stats['curve'],values[7,3])


@pytest.mark.parametrize('declaration', [None,'bad','NaN','1e500','1e40',[1,2],True])
def test_malformed_ignore_declaration_is_not_silent(declaration):
    ds = SimpleNamespace(dtype='float32',metadata={'Data Ignore Value':declaration})
    with pytest.raises(DataError,match='无效'):
        lib.valid_pixels(ds,np.full((4,8),.2),reflectance=True)


def test_conflicting_ignore_declarations():
    metadata = {'Data Ignore Value':.375,'data_ignore_value':.2}
    with pytest.raises(DataError,match='重复'):
        normalize(metadata)
    with pytest.raises(DataError,match='重复'):
        lib.valid_pixels(SimpleNamespace(metadata=metadata,dtype='float32'),np.ones((1,8)),reflectance=True)


@pytest.mark.parametrize('field',['data ignore value','Data Ignore Value','DATA IGNORE VALUE',None])
def test_http_counts_evidence_and_adoption(library,tmp_path,field):
    s,app,identity,_,keys,pp,_ = library
    path,values = sample(tmp_path,field,7)
    cube = str(s.registry.import_path(str(path)).datasets[0].id)
    before = files(s)
    token = freeze(s,cube,keys)
    with pytest.raises(DataError):
        prepare(app,cube,reference_id=token)
    assert prepare(app,cube,image_label_id=pp)['status']=='ready'
    job = s.read(cube)
    c = job['candidates'][0]
    mask = np.zeros(values.shape[:2],bool)
    mask[3:7,4:8] = True
    ring = binary_dilation(mask,iterations=3)&~mask
    valid = ~(values==.375).any(axis=-1) if field else np.ones_like(mask)
    url = f'/api/v1/datasets/{cube}/annotations/auto/'
    draft = s.sessions.drafts.get(cube)
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        preview = api.post(url+'preview',json=dict(job_ref=job['job_ref'],mode='spectra',
                                                  candidate_ref=c['candidate_ref']))
        assert preview.is_success
        curves = preview.json()
        assert curves['counts']==[int((m&valid).sum()) for m in (mask,ring)]
        for curve,m in [('mean',mask),('surround',ring)]:
            np.testing.assert_allclose(curves[curve],values[m&valid].mean(axis=0))
        response = api.post(url+'decide',json=dict(job_ref=job['job_ref'],revision=job['current_revision'],
            action='adopt',reference_id=token,candidates=[c['candidate_ref']]))
        assert response.is_client_error
        assert s.sessions.drafts.get(cube)==draft
        assert 'recommendation' not in c
        assert curves['counts'][0]==(9 if field else 16)
        assert api.post(url+'review',json=dict(job_ref=job['job_ref'],revision=job['current_revision'],
                        action='accept',candidate_ref=c['candidate_ref'])).is_success
    stored=s._load(cube)['candidates'][0]
    assert stored['reviewed_label_id']==pp and stored['status']=='accepted'
    assert files(s)==before


@pytest.mark.parametrize('field',['Data Ignore Value','DATA IGNORE VALUE'])
def test_saved_reference_excludes_partial_band_ignores(library,tmp_path,field):
    s,_,_,target,keys,pp,_ = library
    path,values = sample(tmp_path,field,6)
    cube = str(s.registry.import_path(str(path)).datasets[0].id)
    draw(s,cube,pp,3)
    assert submit(s,cube,ticket(s,cube))['results'][0]['saved']
    before = files(s)
    row = next(r for r in call(s,target)['rows'] if r['cube_id']==cube)
    call(s,target,'configure',changes=[dict(key=row['key'],object_id='extra',purpose='reference',allowed=True)])
    token = freeze(s,target,keys+[row['key']])
    with lib.connect_database(s.paths.database) as db:
        example = next(e for e in lib.load(db,token)['examples'] if e['cube_id']==cube)
    assert example['pixels']==36 and example['valid']==30
    np.testing.assert_allclose(example['curve'],values[7,3])
    assert before==files(s)


def test_legacy_counts_stale_after_restart(library,tmp_path,monkeypatch,workspace):
    s,app,_,_,keys,pp,_ = library
    path,_ = sample(tmp_path,'DATA IGNORE VALUE',7)
    cube = str(s.registry.import_path(str(path)).datasets[0].id)
    before = files(s)
    with monkeypatch.context() as m:
        m.setattr(lib,'ALGORITHM','region-median-angle-v2')
        m.setattr(lib,'valid_pixels',lambda ds,v,**kw:np.isfinite(v).all(axis=-1))
        old = freeze(s,cube,keys)
        assert prepare(app,cube,image_label_id=pp)['status']=='ready'
        assert s.read(cube)['candidates'][0]['batch_allowed']
        act(s,cube,'reject',1)
    s,app = reopen(workspace)
    job = s.read(cube)
    candidate = job['candidates'][0]
    with pytest.raises(DataError):
        prepare(app,cube,reference_id=old)
    with lib.connect_database(s.paths.database) as db,pytest.raises(DataError):
        lib.verify(s,db,cube,old)
    token=freeze(s,cube,keys)
    assert token!=old
    assert prepare(app,cube,image_label_id=pp)['reused_contours']
    first,second=s.read(cube)['candidates']
    from spectrumagent.annotation.automatic import AutoPreview
    curves=s.preview(cube,AutoPreview(job_ref=job['job_ref'],mode='spectra',candidate_ref=first['candidate_ref']))
    assert curves['counts'][0]==9 and 'recommendation' not in first
    assert second==job['candidates'][1]
    assert files(s)==before


def start_pair(s,app,a,b,keys,kind,monkeypatch):
    manager = app.state.annotation_preparation
    from test_annotation_references import sample_request
    from spectrumagent.annotation import contours
    req=sample_request(s,[a,b],keys)
    token=req.sam.reference_id
    def transient(cube,*args):
        if str(cube)==b and kind=='empty':
            return []
        raise DataError('AUTO_FAILED','transient')
    with monkeypatch.context() as patch:
        patch.setattr(s,'_masks',transient)
        if kind=='refresh':
            patch.setattr(contours,'filter_masks',lambda *args,**kwargs:transient(b))
        ref = manager.start(a,req)['job_ref']
        result = wait(manager,a,ref)
    assert [r['status'] for r in result['items']]==['failed','no_candidates' if kind=='empty' else 'failed']
    return ref,token


def stop_on_first(s,app,a,previous,monkeypatch):
    manager = app.state.annotation_preparation
    entered,release = Event(),Event()
    def hold(cube,*args):
        assert cube==a
        entered.set()
        assert release.wait(15)
        return masks()
    with monkeypatch.context() as patch:
        patch.setattr(s,'_masks',hold)
        try:
            ref = manager.retry(a,previous)['job_ref']
            assert entered.wait(15)
            manager.cancel(a,ref)
        finally:
            release.set()
        stopped = wait(manager,a,ref)
    assert stopped['status']=='canceled'
    assert stopped['items'][1]['status']=='not_attempted'
    return ref


@pytest.mark.parametrize('kind',['failed','empty','refresh'])
def test_skipped_twice_restart_retry_and_undo(library,tmp_path,workspace,monkeypatch,kind):
    s,app,_,a,keys,_,_ = library
    (tmp_path/'source'/'PP').mkdir()
    a,_=create(s,tmp_path,'PP/start',.0005)
    b,_=create(s,tmp_path,'PP/follow',.01)
    before = files(s)
    if kind=='refresh':
        assert prepare(app,b)['status']=='ready'
        original=s._load(b)
    prior,token = start_pair(s,app,a,b,keys,kind,monkeypatch)
    stamp = s._load(b)
    draft = s.sessions.drafts.get(b)
    middle = stop_on_first(s,app,a,prior,monkeypatch)
    last = stop_on_first(s,app,a,middle,monkeypatch)
    assert s._load(b)==stamp and s.sessions.drafts.get(b)==draft
    s,app = reopen(workspace)
    mgr = app.state.annotation_preparation
    with pytest.raises(DataError):
        mgr.retry(a,middle)
    calls = []
    def segment(cube,*args):
        calls.append(cube)
        return masks()
    monkeypatch.setattr(s,'_masks',segment)
    final = wait(mgr,a,mgr.retry(a,last)['job_ref'])
    assert final['ready_count']==2, final
    assert calls==([a] if kind=='refresh' else [a,b])
    assert s.read(a)['reference_id']==s.read(b)['reference_id']==token
    if kind=='refresh':
        assert final['items'][1]['reused_contours']
        assert original['job_ref']==s.read(b)['job_ref']
        refreshed = s._load(b)
        assert original['cache_key']==refreshed['cache_key']
        # Switching from raw SAM to purification invalidates prior review handles.
        assert [c['mask_index'] for c in original['candidates']]==[c['mask_index'] for c in refreshed['candidates']]
        assert {c['candidate_ref'] for c in original['candidates']}.isdisjoint(
            c['candidate_ref'] for c in refreshed['candidates'])
        act(s,b,'split',0,axis='x',position=50)
        assert sum(bool(c.get('parent_ref')) for c in s.read(b)['candidates'])==2
        s.sessions.undo(b)
        assert len(s.read(b)['candidates'])==2
    assert files(s)==before


@pytest.mark.parametrize('tamper',['terminal','parent','cycle'])
def test_skipped_retry_requires_intact_server_records(library,tmp_path,monkeypatch,tamper):
    s,app,_,a,keys,_,_ = library
    (tmp_path/'source'/'PP').mkdir()
    a,_=create(s,tmp_path,'PP/start',.0005)
    b,_=create(s,tmp_path,'PP/other',.007)
    before = files(s)
    prior,token = start_pair(s,app,a,b,keys,'empty',monkeypatch)
    last = stop_on_first(s,app,a,prior,monkeypatch)
    mgr = app.state.annotation_preparation
    original = s._load(b)
    with lib.connect_database(s.paths.database) as db:
        if tamper=='terminal':
            original['completed'] += 1
            db.execute('UPDATE annotation_auto_job SET payload=? WHERE ref=?',
                       (packed(original),original['job_ref']))
        else:
            receipt = mgr._load(lib.projects.current(db),last)
            receipt['retry_of'] = last if tamper=='cycle' else 'p-'+'0'*32
            db.execute('UPDATE annotation_preparation SET payload=? WHERE ref=?',(packed(receipt),last))
    if tamper=='terminal':
        final = wait(mgr,a,mgr.retry(a,last)['job_ref'])
        assert final['items'][1]['error']['code']=='REFERENCE_INVALID'
    else:
        with pytest.raises(DataError,match='重试'):
            mgr.retry(a,last)
    assert s._load(b)==original and files(s)==before
