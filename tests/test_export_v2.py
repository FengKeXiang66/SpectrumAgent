"""Independent readers validate new instances; legacy records remain read-only."""
import copy
from contextlib import contextmanager
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import uuid4

import numpy as np
import pytest
from scipy.io import loadmat
from spectral.io import envi
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src-python')]
from test_experiments import workspace
from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.contracts import DataModelV2, fingerprint, transform_fingerprint
from spectrumagent.contracts.schema_v2 import Processing
from spectrumagent.data import DataError
from spectrumagent.exports import metadata, region_map, snapshots, writers
from spectrumagent.exports.common import digest, export_file, read_manifest, Instance
from spectrumagent.annotation.export import export_annotation
from spectrumagent.preprocess.export import export_run, ReportReplay


@pytest.fixture
def image(workspace, tmp_path, monkeypatch):
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(workspace.root))
    identity = EngineIdentity()
    app = create_app(workspace, identity)
    app.state.testing_identity = identity
    source = tmp_path / 'source'
    source.mkdir()
    x = np.random.default_rng(9).uniform(.1, .8, (3, 4, 6)).astype(np.float64)
    envi.save_image(str(source / 'cube.hdr'), x, dtype=np.float64, ext='.dat',
                    metadata={'wavelength': list(range(1000, 1060, 10))})
    cube = str(app.state.dataset_registry.import_path(str(source / 'cube.hdr'), raw=True).datasets[0].id)
    from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
    from spectrumagent.exports.common import project_id
    label = LabelStore(workspace.database).add(SimpleLabelRequest(project_id=project_id(workspace.database),name='材料',color_hex='#112233'))
    # External ROI uses the existing saved-snapshot path, without segmentation.
    doc = dict(schema_version=1, raster_rule_version=1, cube_id=cube,
        classes=[dict(index=0, code=label['code'], name='材料', color='#112233')], regions=[dict(
            region_id='r-0001', op='add', class_index=0, confidence='high', source='manual',
            created_at='2026-12-08T00:00:00Z', geometry=dict(type='pixel_set',
                rows=[[r, 0, 4] for r in range(3)], segments_fingerprint=None))])
    saved = app.state.annotation_sessions.import_external(cube, doc)
    return app, cube, saved['id'], x, doc


def run_for(image, steps=None):
    app, cube, version, _, _ = image
    runner = app.state.preprocess_runner
    recipe = runner.recipes.create('export-'+uuid4().hex[:8], 'export test', None, {'steps': steps or []})
    return runner.run(cube, version, recipe['versions'][-1]['id'])['id']


@contextmanager
def error(code):
    with pytest.raises(DataError) as raised:
        yield
    assert raised.value.code == code


def read_result(app, result):
    root = app.state.annotation_sessions.paths.product_root
    folder = Path(result['directory'])
    manifest = json.loads((folder / 'manifest.json').read_text('utf-8'))
    meta = json.loads((folder / 'meta.json').read_text('utf-8'))
    DataModelV2.model_validate(meta)
    for f in manifest['files']:
        path = root / f['relative_path']
        assert path.stat().st_size == f['bytes'] and digest(path) == f['sha256']
    return folder, meta, manifest


@pytest.mark.parametrize('fmt', ['csv', 'npz', 'mat'])
def test_annotation_roundtrip_metadata_ids_and_precision(image, fmt):
    app, cube, version, x, _ = image
    result = export_annotation(app.state.annotation_sessions, cube, fmt)
    folder, meta, manifest = read_result(app, result)
    assert folder.parent.name == 'instances'
    assert meta['identity']['snapshot_id'].startswith('snap-')
    assert meta['identity']['snapshot_id'] != version
    assert meta['identity']['artifact_id'] == result['export_id']
    assert manifest['provenance']['annotation_version_id'] == version
    assert meta['values'] == metadata.values()
    assert meta['matrix']['storage_dtype'] == meta['matrix']['source_dtype'] == 'float64'
    assert meta['rows']['row_ids'][5] == 'px-000001-000001'
    assert set(meta['rows']['region_ids']) == {'r-0001'}
    assert set(meta['rows']['sample_ids']) == {None} and set(meta['rows']['group_ids']) == {None}
    if fmt == 'csv':
        with (folder / 'data.csv').open(encoding='utf-8-sig', newline='') as f:
            records = list(csv.DictReader(f))
        assert list(records[0]) == ['row_id','source_id','region_id','sample_id','group_id','row','col','y',*[f'x_{i+1}' for i in range(6)]]
        assert [r['row_id'] for r in records]==meta['rows']['row_ids']
        assert [int(r['row']) for r in records]==meta['spatial']['rows']
        assert all(r['sample_id']==r['group_id']=='' for r in records)
        actual = np.array([[float(row[f'x_{i+1}']) for i in range(6)] for row in records])
    elif fmt == 'npz':
        with np.load(folder / 'data.npz', allow_pickle=False) as a:
            actual = a['X'].copy()
            assert a['y'].shape == (12,) and a['row_id'][5] == 'px-000001-000001'
            assert a['source_id'].tolist()==meta['rows']['source_ids']
            assert a['region_id'].tolist()==meta['rows']['region_ids']
            assert a['col'].tolist()==meta['spatial']['cols']
    else:
        a = loadmat(folder / 'data.mat')
        actual = a['X']
        assert a['y'].shape == a['row'].shape == a['row_id'].shape == (12, 1)
        assert [v.item() for v in a['row_id'][:,0]]==meta['rows']['row_ids']
        assert a['row'][:,0].tolist()==meta['spatial']['rows']
        assert all(v.size==0 for v in a['sample_id'][:,0])
    np.testing.assert_array_equal(actual, x.reshape(12, 6))
    with np.load(folder / 'region_map.npz', allow_pickle=False) as a:
        assert a['region_map'].dtype == np.int32
        np.testing.assert_array_equal(a['region_map'], np.zeros((3,4), np.int32))


def test_two_exports_keep_row_ids_and_content_digest_but_not_snapshot_id(image):
    app, cube, _, _, _ = image
    first, second = [export_annotation(app.state.annotation_sessions, cube, 'npz') for _ in range(2)]
    _, a, _ = read_result(app, first)
    _, b, _ = read_result(app, second)
    assert a['rows'] == b['rows'] and a['identity']['data_fingerprint'] == b['identity']['data_fingerprint']
    assert a['identity']['snapshot_id'] != b['identity']['snapshot_id']
    assert first['export_id'] != second['export_id']


@pytest.mark.parametrize('change', ['bytes', 'generation', 'reference', 'aba'])
def test_snapshot_races_refuse_publication_in_same_process(image, monkeypatch, change):
    app, cube, version, _, _ = image
    sessions = app.state.annotation_sessions
    original = writers.table
    def changed(*args, **kwargs):
        original(*args, **kwargs)
        snap = snapshots.capture(sessions, cube)
        folder = sessions.paths.snapshots / snap.snapshot_ref
        path = folder / 'annotation.json'
        old = path.read_bytes()
        if change == 'bytes':
            path.write_bytes(old+b' ')
        elif change == 'reference':
            with connect_database(sessions.database) as db:
                db.execute('UPDATE annotation_version SET snapshot_ref=? WHERE id=?', ('missing/current',version))
        else:
            # A->B->A restores identical bytes, reference and version. Only the
            # in-process save generation records the intervening commits.
            if change == 'aba':
                path.write_bytes(old+b' ')
                snapshots.saved(sessions.database, cube)
                path.write_bytes(old)
            snapshots.saved(sessions.database, cube)
    monkeypatch.setattr(writers, 'table', changed)
    with error('EXPORT_SNAPSHOT_CHANGED'):
        export_annotation(sessions, cube, 'npz')
    assert not list((sessions.paths.exports / 'instances').glob('*/manifest.json'))


def test_region_order_retains_erased_entries_and_validates_physical_array(image):
    app, cube, _, _, doc = image
    base = doc['regions'][0]
    def r(i, op, cols):
        value = {**copy.deepcopy(base), 'region_id':f'r-{i:04d}', 'op':op,
                 'geometry':dict(type='pixel_set',rows=[[0,c,1] for c in cols],segments_fingerprint=None)}
        if op != 'add':
            value.pop('class_index'); value.pop('confidence')
        return value
    doc = {**doc, 'regions':[r(1,'add',[0,1]),r(2,'add',[1,2]),r(3,'erase',[1]),r(4,'uncertain',[2]),r(5,'add',[1])]}
    array, index = region_map.replay(doc,cube,(1,3))
    np.testing.assert_array_equal(array,[[0,2,-1]])
    assert [v['region_id'] for v in index] == ['r-0001','r-0002','r-0005']
    instance = Instance(app.state.annotation_sessions.paths, app.state.annotation_sessions.database)
    with instance.staging():
        for invalid in (array.astype(np.int64),array.reshape(3,1),np.array([[0,3,-1]],np.int32),np.array([[0,-2,-1]],np.int32)):
            with error('EXPORT_REGION_MAP_INVALID'):
                region_map.write(instance,invalid,index,(1,3))


@pytest.mark.parametrize('precision,itemsize,typecode', [('float64',8,5),('float32_lossy',4,4)])
def test_envi_exact_bsq_bytes_and_no_database_writes(image, precision, itemsize, typecode):
    app, _, _, x, _ = image
    run = run_for(image)
    with connect_database(app.state.preprocess_runner.database) as db:
        before = list(db.iterdump())
    result = export_run(app.state.preprocess_runner,run,precision=precision)
    folder, meta, manifest = read_result(app,result)
    expected = x.astype('<f8' if itemsize==8 else '<f4').transpose(2,0,1).tobytes(order='C')
    assert (folder/'processed_cube.img').read_bytes() == expected
    assert (folder/'processed_cube.img').stat().st_size == 3*4*6*itemsize
    assert f'data type = {typecode}\n' in (folder/'processed_cube.hdr').read_text()
    assert meta['values']['stage'] == meta['values']['quantity'] == 'reflectance'
    assert (meta['values']['scale'],meta['values']['offset']) == (1,0)
    assert meta['fitting']['scope'] == 'exploratory'
    assert meta['export']['metadata_file'].endswith('/meta.json')
    assert meta['missing']['row_missing_storage'] == 'summary_only' and meta['missing']['row_missing_counts'] is None
    assert meta['identity']['snapshot_id'].startswith('snap-')
    assert meta['processing']['input_values']['stage']=='reflectance'
    assert transform_fingerprint(Processing.model_validate(meta['processing'])) == meta['processing']['transform_fingerprint']
    assert not ({'samples','lines','bands','wavelengths','data_file'} & meta['processing']['b01']['params']['hdr'].keys())
    with connect_database(app.state.preprocess_runner.database) as db:
        assert list(db.iterdump()) == before


def test_envi_sidecar_actual_missing_and_hash(image):
    app, _, _, _, _ = image
    step = dict(op='resample',version=1,params=dict(source=list(map(float,range(1000,1060,10))),
               target=[990.,1000.,1010.,1020.,1030.,1040.,1050.,1060.],method='linear'))
    result = export_run(app.state.preprocess_runner,run_for(image,[step]),missing_storage='sidecar')
    folder, meta, _ = read_result(app,result)
    stats = meta['missing']
    assert stats['row_missing_counts'] is None and stats['rows_with_missing']==12 and stats['max_row_missing']==2
    assert stats['column_missing_counts']==[12,0,0,0,0,0,0,12]
    assert stats['all_missing_columns']==[0,7] and stats['infinity_count']==0
    assert digest(folder/'row_missing.npz')==stats['row_missing_sha256']
    with np.load(folder/'row_missing.npz',allow_pickle=False) as a:
        np.testing.assert_array_equal(a['row_missing_counts'],np.full(12,2))


def test_csv_preserves_nonfinite_and_statistics(image):
    app,cube,_,_,_=image
    stored,_=app.state.dataset_registry.get(cube)
    data=np.memmap(stored.data_path,dtype='<f8',mode='r+')
    data[0],data[1],data[2]=np.nan,np.inf,-np.inf
    data.flush(); data._mmap.close()
    result=export_annotation(app.state.annotation_sessions,cube,'csv')
    folder,meta,_=read_result(app,result)
    text=(folder/'data.csv').read_text('utf-8-sig')
    assert 'NaN' in text and '+Inf' in text and '-Inf' in text
    assert sum(meta['missing']['row_missing_counts'])==1 and meta['missing']['infinity_count']==2


def test_preflight_rejects_cube_csv_empty_labels_complex_and_large_mat(image,monkeypatch):
    app,cube,version,_,_=image
    run=run_for(image)
    with error('CSV_CUBE_UNAVAILABLE'):
        export_run(app.state.preprocess_runner,run,format='csv')
    with error('EXPORT_TOO_LARGE'):
        writers.mat_preflight(10**9,100,np.dtype('float64'),{})
    from dataclasses import replace
    stored,_=app.state.dataset_registry.get(cube)
    original=app.state.dataset_registry.get
    monkeypatch.setattr(app.state.dataset_registry,'get',lambda _: (replace(stored,dtype='complex128'),True))
    for fmt in ('csv','npz','mat'):
        with error('EXPORT_DTYPE_UNSUPPORTED'):
            export_annotation(app.state.annotation_sessions,cube,fmt)
    with error('EXPORT_DTYPE_UNSUPPORTED'):
        export_run(app.state.preprocess_runner,run)
    monkeypatch.setattr(app.state.dataset_registry,'get',original)
    snap=snapshots.capture(app.state.annotation_sessions,cube)
    np.savez_compressed(app.state.annotation_sessions.paths.snapshots/snap.snapshot_ref/'label_map.npz',label_map=np.full((3,4),-1,np.int32))
    with error('ANNOTATION_EMPTY'):
        export_annotation(app.state.annotation_sessions,cube,'npz',version)


def test_instance_routes_and_legacy_writers_stay_readonly(image):
    app,cube,version,_,_=image
    from spectrumagent.agent.mat import MatStore
    store=MatStore(app.state.dataset_registry,app.state.annotation_sessions.paths)
    for call in (lambda:store.generate(cube,version,np.zeros((3,4),np.int32)),lambda:store.rebuild(cube,version)):
        with error('LEGACY_EXPORT_READONLY'): call()
    result=export_annotation(app.state.annotation_sessions,cube,'npz',version)
    assert read_manifest(store.paths,store.database,result['export_id'])['format']=='npz'
    with pytest.raises(DataError): export_file(store.paths,store.database,result['export_id'],'../data.npz')
    client=TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    assert client.get('/api/v1/exports/'+result['export_id']).json()['export_id']==result['export_id']
    response=client.get('/api/v1/exports/'+result['export_id']+'/files/data.npz')
    assert response.status_code==200 and response.content==Path(result['path']).read_bytes()
    assert client.get('/api/v1/exports/'+result['export_id']+'/files/not-allowed.npz').status_code==400
    exported=client.post(f'/api/v1/datasets/{cube}/annotations/export',json={'format':'npz','annotation_version_id':version})
    assert exported.status_code==200 and exported.json()['export_id']!=result['export_id']
    assert export_file(store.paths,store.database,result['export_id'],'meta.json').is_file()


@pytest.mark.parametrize('op,params', [
    ('snv',{'zero_std':'nan'}),('standardize',{'method':'standard','zero_std':'nan'}),
    ('pca',{'n_components':2,'random_state':0})])
def test_frozen_transform_state_is_rebuilt_and_component_axis_is_truthful(image,op,params):
    app,_,_,_,_=image
    run=run_for(image,[dict(op=op,version=1,params=params)])
    result=export_run(app.state.preprocess_runner,run)
    folder,meta,_=read_result(app,result)
    assert (meta['values']['stage'],meta['values']['quantity'])==('preprocessed','transformed')
    assert meta['values']['scale'] is None and meta['values']['offset'] is None
    chain=Processing.model_validate(meta['processing'])
    assert transform_fingerprint(chain)==chain.transform_fingerprint
    if op=='snv':
        assert chain.steps[0].fit_state=='not_required'
    else:
        state=json.loads((folder/'fitted_states.json').read_text('utf-8'))['states'][0]
        assert fingerprint(state['state'])==state['state_sha256']==chain.steps[0].fitted_state_sha256
        changed=copy.deepcopy(state['state']); changed['arrays']['mean']['values'][0]+=.01
        assert fingerprint(changed)!=state['state_sha256']
    if op=='pca':
        assert meta['axis']['axis_kind']=='component' and meta['axis']['wavelengths'] is None
        assert 'wavelength =' not in (folder/'processed_cube.hdr').read_text()


@pytest.mark.parametrize('ops,expected', [([], 'reflectance'),(['crop','resample'],'reflectance'),
    *[([op],'preprocessed') for op in ('snv','sg_smooth','sg_derivative','standardize','continuum','pca','mnf','ica')]])
def test_envi_value_stage_rule_is_closed(ops,expected):
    value=metadata.report_values({'steps':[{'op':op} for op in ops]})
    assert value['stage']==expected
    assert value['quantity']==('reflectance' if expected=='reflectance' else 'transformed')
    assert (value['scale'],value['offset'])==((1,0) if expected=='reflectance' else (None,None))


@pytest.mark.parametrize('branch,stage,quantity', [('reference','raw_dn','dn'),('scale','raw_dn','dn'),('passthrough','reflectance','reflectance')])
def test_b01_fingerprint_excludes_unrelated_header_but_keeps_calibration(image,branch,stage,quantity):
    app,_,_,_,_=image
    instance=Instance(app.state.annotation_sessions.paths,app.state.annotation_sessions.database)
    report=dict(b01=dict(version=1,params=dict(hdr={'samples':4,'data type':4,'reflectance scale factor':1000,
        'white reference':'private-white.dat','dark reference':'private-dark.dat'},branch=branch,guard='clip',
        white_reference=[1.]*6,dark_reference=[0.]*6),meta={'branch':branch}),steps=[])
    with instance.staging():
        a,_=metadata.processing_report(instance,report)
        report['b01']['params']['hdr'].update(samples=99,description='unrelated',**{'white reference':'another-name.dat'})
        b,_=metadata.processing_report(instance,report)
        assert a['transform_fingerprint']==b['transform_fingerprint']
        report['b01']['params']['hdr']['reflectance scale factor']=2000
        c,_=metadata.processing_report(instance,report)
        assert a['transform_fingerprint']!=c['transform_fingerprint']
    assert (a['input_values']['stage'],a['input_values']['quantity'])==(stage,quantity)
    assert set(a['b01']['params']['hdr'])=={'whitereference','darkreference','scale_factor','data_type'}
    assert a['b01']['fit_state']=='not_required' and a['b01']['fitted_state_sha256'] is None


def test_agent_export_returns_instance_reference_not_artifacts(image):
    app,_,_,_,_=image
    run=run_for(image)
    from spectrumagent.agent.tools.operations import RunExportArguments
    row=app.state.agent_tools.resolve('preprocess.run_export').handler(RunExportArguments(run_id=run))
    assert row['scope']=='full_cube' and row['format']=='envi' and row['view_kind']=='exports'
    assert read_manifest(app.state.preprocess_runner.paths,app.state.preprocess_runner.database,row['export_id'])['export_id']==row['export_id']
    assert 'artifacts' not in row and 'artifact_count' not in row and 'path' not in row


def test_concurrent_annotation_exports_publish_independent_instances(image):
    from concurrent.futures import ThreadPoolExecutor
    app,cube,_,_,_=image
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(export_annotation,app.state.annotation_sessions,cube,'npz') for _ in range(2)]
        results=[f.result() for f in futures]
    assert results[0]['export_id']!=results[1]['export_id']
    for result in results: read_result(app,result)


def test_report_change_during_cube_export_refuses_publication(image,monkeypatch):
    app,_,_,_,_=image
    run=run_for(image)
    with connect_database(app.state.preprocess_runner.database) as db:
        ref=db.execute("SELECT relative_path FROM preprocess_artifact WHERE run_id=? AND kind='report'",(run,)).fetchone()[0]
    path=app.state.preprocess_runner.paths.artifact_root/ref
    apply=ReportReplay.apply
    def changed(self,x):
        result=apply(self,x)
        path.write_bytes(path.read_bytes()+b' ')
        return result
    monkeypatch.setattr(ReportReplay,'apply',changed)
    with error('EXPORT_SNAPSHOT_CHANGED'): export_run(app.state.preprocess_runner,run)
    assert not list((app.state.preprocess_runner.paths.exports/'instances').glob('*/manifest.json'))


@pytest.mark.parametrize('fmt',['csv','npz','mat'])
def test_uint64_source_values_above_float_safe_range_are_not_rounded(image,tmp_path,fmt):
    app,_,_,x,doc=image
    values=np.arange(x.size,dtype=np.uint64).reshape(x.shape)+np.uint64(2**63+17)
    path=tmp_path/'source'/'integers.hdr'
    envi.save_image(str(path),values,dtype=np.uint64,ext='.dat')
    cube=str(app.state.dataset_registry.import_path(str(path),raw=True).datasets[0].id)
    app.state.annotation_sessions.import_external(cube,{**doc,'cube_id':cube})
    result=export_annotation(app.state.annotation_sessions,cube,fmt)
    folder,meta,_=read_result(app,result)
    assert meta['matrix']['source_dtype']==meta['matrix']['storage_dtype']=='uint64'
    if fmt=='csv':
        with (folder/'data.csv').open(encoding='utf-8-sig',newline='') as stream:
            actual=np.array([[r[f'x_{i+1}'] for i in range(6)] for r in csv.DictReader(stream)],dtype=np.uint64)
    elif fmt=='npz':
        with np.load(folder/'data.npz',allow_pickle=False) as a: actual=a['X'].copy()
    else:
        actual=loadmat(folder/'data.mat')['X']
    np.testing.assert_array_equal(actual,values.reshape(12,6))


def test_tiny_block_budget_preserves_order_for_wide_rows_and_cube(image,monkeypatch):
    from spectrumagent.exports import common
    app,cube,_,x,_=image
    monkeypatch.setattr(common,'EXPORT_BLOCK_BYTES',64)  # Forces horizontal tiles.
    result=export_annotation(app.state.annotation_sessions,cube,'npz')
    with np.load(result['path'],allow_pickle=False) as a:
        np.testing.assert_array_equal(a['X'],x.reshape(12,6))
        assert a['row_id'].tolist()[4]=='px-000001-000000'
    result=export_run(app.state.preprocess_runner,run_for(image),missing_storage='sidecar')
    assert Path(result['path']).read_bytes()==x.transpose(2,0,1).astype('<f8').tobytes()
    _,meta,_=read_result(app,result)
    assert meta['missing']['rows_with_missing']==0


def test_legacy_mat_bytes_and_index_survive_new_export_and_compatibility_reads(image):
    from scipy.io import savemat
    from spectrumagent.agent.mat import MatStore
    app,cube,version,_,_=image
    sessions=app.state.annotation_sessions
    path=sessions.paths.exports/cube/version/'training_mat.mat'
    path.parent.mkdir(parents=True)
    savemat(path,{'spectra':np.array([[1.,2.]],np.float32),'schema_version':1})
    old=path.read_bytes()
    identifier=str(uuid4())
    with connect_database(sessions.database) as db:
        db.execute('INSERT INTO training_mat VALUES (?,?,?,?,?,?,?,?,?,?)',
            (identifier,cube,version,path.relative_to(sessions.paths.product_root).as_posix(),digest(path),1,2,1,'0'*64,'2026-12-08T00:00:00Z'))
        before=db.execute('SELECT * FROM training_mat').fetchall()
    store=MatStore(app.state.dataset_registry,sessions.paths)
    assert store.file(store.get(cube,version)).read_bytes()==old
    export_annotation(sessions,cube,'mat')
    assert path.read_bytes()==old
    assert loadmat(path)['spectra'].dtype==np.float32
    with connect_database(sessions.database) as db: assert db.execute('SELECT * FROM training_mat').fetchall()==before
    store.discard_invalidated(cube,version)
    assert path.read_bytes()==old


def test_saved_transaction_advances_export_generation(image):
    app,cube,_,_,_=image
    sessions=app.state.annotation_sessions
    before=snapshots.generation(sessions.database,cube)
    sessions._save(cube,external=True)
    assert snapshots.generation(sessions.database,cube)==before+1


def test_component_crop_keeps_original_component_numbers_without_wavelengths():
    report={'steps':[{'op':'pca','params':{'n_components':3}},
        {'op':'crop','params':{'source':[1.,2.,3.],'range':[2.,3.]}}]}
    axis=metadata.axis(2,[2.,3.],report)
    assert axis['axis_kind']=='component' and axis['names']==['PCA2','PCA3'] and axis['wavelengths'] is None


def test_explicit_lossy_annotation_export_records_both_dtypes(image):
    app,cube,_,x,_=image
    result=export_annotation(app.state.annotation_sessions,cube,'npz',precision='float32_lossy')
    _,meta,_=read_result(app,result)
    assert meta['matrix']['source_dtype']=='float64' and meta['matrix']['storage_dtype']=='float32'
    assert meta['matrix']['precision']=='float32_lossy'
    with np.load(result['path'],allow_pickle=False) as a:
        np.testing.assert_array_equal(a['X'],x.reshape(12,6).astype(np.float32))


def test_http_envi_uses_instance_download_and_does_not_create_legacy_artifacts(image):
    app,_,_,_,_=image
    run=run_for(image)
    client=TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    prefix=f'/api/v1/preprocess/runs/{run}/exports'
    response=client.post(prefix,json={'precision':'float64','missing_storage':'sidecar'})
    assert response.status_code==200,response.text
    result=response.json()
    assert result['scope']=='full_cube' and result['format']=='envi' and 'artifacts' not in result
    download=client.get(f"/api/v1/exports/{result['export_id']}/files/processed_cube.img")
    assert download.content==Path(result['path']).read_bytes()
    assert client.get(prefix+'/processed_cube.img').status_code==404
    rejected=client.post(prefix,json={'format':'csv'})
    assert rejected.status_code==400 and rejected.json()['error']=='CSV_CUBE_UNAVAILABLE'


def test_unexplained_region_membership_remains_unknown_and_reports_gap(image):
    app,cube,_,_,_=image
    sessions=app.state.annotation_sessions
    snap=snapshots.capture(sessions,cube)
    path=sessions.paths.snapshots/snap.snapshot_ref/'annotation.json'
    path.write_text(json.dumps({**snap.document,'regions':[]}),encoding='utf-8')
    result=export_annotation(sessions,cube,'npz')
    _,meta,manifest=read_result(app,result)
    assert meta['rows']['region_ids']==[-1]*12
    assert manifest['region_map']['region_index']==[]
    assert manifest['provenance']['region_unassigned_rows']==12 and len(result['warnings'])==2
