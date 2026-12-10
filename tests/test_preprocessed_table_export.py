"""T02: real writers, independent readers and frozen ENVI pixel agreement."""
from concurrent.futures import ThreadPoolExecutor
import copy
import csv
import json
from pathlib import Path

import numpy as np
import pytest
from scipy.io import loadmat
from fastapi.testclient import TestClient

from test_export_v2 import image, workspace, run_for, read_result, error
from backend.database import connect_database
from spectrumagent.exports import snapshots, writers
from spectrumagent.exports.common import digest
from spectrumagent.preprocess.export import export_run, ReportReplay


def step(op, **params):
    return dict(op=op, version=1, params=params)


def replace_saved_document(app,cube,doc):
    sessions=app.state.annotation_sessions
    current=sessions.drafts.get(cube)
    sessions.drafts.replace(cube,doc,current['revision'])
    sessions.forget(cube)
    return sessions._save(cube,external=True)


CHAINS = [[], [step('standardize', method='standard')], [step('standardize', method='minmax')],
    [step('crop', source=list(range(1000,1060,10)), range=[1010,1040]),
     step('resample', source=[1010,1020,1030,1040], target=[1010,1025,1040],method='linear')],
    *[[step(op,n_components=3,random_state=0)] for op in ('pca','mnf','ica')],
    [step('pca',n_components=4,random_state=0),step('crop',source=[1,2,3,4],range=[2,4]),
     step('ica',n_components=2,random_state=0)],
    [step('pca',n_components=4,random_state=0),step('crop',source=[1,2,3,4],range=[2,3])]]


def matrix(folder, fmt, bands):
    if fmt == 'npz':
        with np.load(folder/'data.npz',allow_pickle=False) as arrays:
            return arrays['X'].copy(), arrays['y'].ravel(), arrays['row'], arrays['col']
    if fmt == 'mat':
        arrays=loadmat(folder/'data.mat')
        return arrays['X'], arrays['y'].ravel(), arrays['row'].ravel(), arrays['col'].ravel()
    with (folder/'data.csv').open(encoding='utf-8-sig',newline='') as stream:
        rows=list(csv.DictReader(stream))
    return (np.array([[float(r[f'x_{i+1}']) for i in range(bands)] for r in rows]),
            *[np.array([int(r[k]) for r in rows]) for k in ('y','row','col')])


@pytest.mark.parametrize('chain',CHAINS)
def test_three_formats_equal_frozen_envi_pixels_without_fit(image,monkeypatch,chain):
    app,cube,version,_,doc=image
    # Sparse labels exercise horizontal chunk and row order, including an empty row.
    doc=copy.deepcopy(doc);doc['regions'][0]['geometry']['rows']=[[0,1,2],[2,0,1],[2,3,1]]
    replace_saved_document(app,cube,doc)
    run=run_for(image,chain)
    def forbidden(*a,**kw): raise AssertionError('export attempted fitting')
    from sklearn.decomposition import FastICA
    monkeypatch.setattr(FastICA,'fit',forbidden)
    from spectrumagent.preprocess import run as run_module
    import spectrumagent.preprocess as preprocessing
    for name in ('pca','mnf','ica','standardize'):
        monkeypatch.setattr(preprocessing,name,forbidden)
    for name in ('fit_pca','fit_mnf','fit_ica','fit_standard'):
        if hasattr(run_module,name): monkeypatch.setattr(run_module,name,forbidden)
    monkeypatch.setattr(app.state.preprocess_runner,'run',forbidden)
    monkeypatch.setattr(writers,'tile_width',lambda *a:2)
    result=export_run(app.state.preprocess_runner,run)
    cube_folder,cube_meta,_=read_result(app,result)
    h,w,k=cube_meta['matrix']['shape']
    envi=np.fromfile(cube_folder/'processed_cube.img',dtype='<f8').reshape(k,h,w).transpose(1,2,0)
    tables=[]
    for fmt in ('csv','npz','mat'):
        result=export_run(app.state.preprocess_runner,run,scope='table',format=fmt)
        folder,meta,manifest=read_result(app,result)
        actual,y,row,col=matrix(folder,fmt,k)
        if fmt=='csv':
            with (folder/'data.csv').open(encoding='utf-8-sig',newline='') as stream:
                records=list(csv.DictReader(stream))
            ids={key:[r[key] for r in records] for key in writers.IDS}
        elif fmt=='npz':
            with np.load(folder/'data.npz',allow_pickle=False) as arrays:
                ids={key:arrays[key].tolist() for key in writers.IDS}
                assert arrays['X'].dtype==np.float64 and arrays['y'].dtype==np.int32
        else:
            arrays=loadmat(folder/'data.mat')
            ids={key:[v.item() if v.size else '' for v in arrays[key][:,0]] for key in writers.IDS}
            assert arrays['X'].dtype==np.float64 and arrays['y'].dtype==np.int32
        assert ids==dict(row_id=['px-000000-000001','px-000000-000002','px-000002-000000','px-000002-000003'],
            source_id=[cube]*4,region_id=['r-0001']*4,sample_id=['']*4,group_id=['']*4)
        np.testing.assert_array_equal(actual,envi[row,col])
        np.testing.assert_array_equal(y,[0]*4)
        assert list(zip(row,col))==[(0,1),(0,2),(2,0),(2,3)]
        assert meta['matrix']['value_origin']=='computed'
        assert meta['matrix']['storage_dtype']==meta['matrix']['precision']=='float64'
        assert meta['axis']==cube_meta['axis']
        assert meta['processing']==cube_meta['processing'] or meta['processing']['transform_fingerprint']==cube_meta['processing']['transform_fingerprint']
        assert meta['fitting']['scope']=='exploratory'
        assert meta['rows']['sample_ids']==meta['rows']['group_ids']==[None]*4
        assert manifest['provenance']['run_id']==run
        assert {'annotation/annotation.json','annotation/label_map.npz','annotation/label_index.json','run/report.json'} <= manifest['provenance']['input_parts'].keys()
        if chain and chain[-1]['op']=='crop' and chain[0]['op']=='pca':
            assert meta['axis']['names']==['PCA2','PCA3']
        tables.append(actual)
    np.testing.assert_array_equal(tables[0],tables[1]);np.testing.assert_array_equal(tables[1],tables[2])


def report_path(app,run):
    runner=app.state.preprocess_runner
    with connect_database(runner.database) as db:
        relative=db.execute("SELECT relative_path FROM preprocess_artifact WHERE run_id=? AND kind='report'",(run,)).fetchone()[0]
    return runner.paths.artifact_root/relative


@pytest.mark.parametrize('part',snapshots.PARTS)
def test_same_id_content_change_is_not_a_run_snapshot(image,part):
    app,cube,version,_,_=image
    run=run_for(image)
    snap=snapshots.capture(app.state.annotation_sessions,cube,version)
    path=app.state.annotation_sessions.paths.snapshots/snap.snapshot_ref/part
    if part.endswith('.json'): path.write_bytes(path.read_bytes()+b' ')
    else:
        with np.load(path,allow_pickle=False) as arrays: data={k:arrays[k].copy() for k in arrays.files}
        for v in data.values():
            if v.size and np.issubdtype(v.dtype,np.number): v.flat[0]+=1;break
        np.savez_compressed(path,**data)
    with error('EXPORT_CALIBRATION_MISMATCH'):
        export_run(app.state.preprocess_runner,run,scope='table',format='npz')


@pytest.mark.parametrize('change',['annotation','aba','source','report','root','run_binding','artifact_binding'])
def test_final_recheck_refuses_publication(image,monkeypatch,change):
    app,cube,version,_,_=image
    run=run_for(image);sessions=app.state.annotation_sessions
    original=writers.table
    def changed(*a,**kw):
        original(*a,**kw)
        if change in ('annotation','aba'):
            snap=snapshots.capture(sessions,cube,version)
            path=sessions.paths.snapshots/snap.snapshot_ref/'annotation.json'
            old=path.read_bytes();path.write_bytes(old+b' ')
            snapshots.saved(sessions.database,cube)
            if change=='aba': path.write_bytes(old)
        elif change=='report':
            p=report_path(app,run);p.write_bytes(p.read_bytes()+b' ')
        elif change=='source':
            stored,_=sessions.registry.get(cube)
            with Path(stored.data_path).open('r+b') as f: f.write(b'changed!')
        elif change=='root':
            monkeypatch.setattr(type(sessions.paths),'product_root',property(lambda _:sessions.paths.root/'other'))
        else:
            with connect_database(sessions.database) as db:
                if change=='run_binding': db.execute("UPDATE preprocess_run SET input_fingerprint='changed' WHERE id=?",(run,))
                else: db.execute("UPDATE preprocess_artifact SET sha256='changed' WHERE run_id=? AND kind='report'",(run,))
    monkeypatch.setattr(writers,'table',changed)
    with error('EXPORT_SNAPSHOT_CHANGED'):
        export_run(app.state.preprocess_runner,run,scope='table',format='npz')
    assert not list(sessions.paths.root.glob('**/instances/*/manifest.json'))


def test_old_report_no_evidence_is_read_only_and_not_backfilled(image):
    app,_,_,_,_=image;run=run_for(image);p=report_path(app,run)
    report=json.loads(p.read_text('utf-8'));del report['annotation_input'];p.write_text(json.dumps(report),encoding='utf-8')
    with connect_database(app.state.preprocess_runner.database) as db:
        db.execute("UPDATE preprocess_artifact SET sha256=? WHERE run_id=? AND kind='report'",(digest(p),run))
    before=p.read_bytes()
    with error('EXPORT_CALIBRATION_MISMATCH'): export_run(app.state.preprocess_runner,run,scope='table',format='csv')
    export_run(app.state.preprocess_runner,run) # Old ENVI compatibility.
    assert p.read_bytes()==before


def test_empty_confirmed_labels_preserves_run_fallback_but_no_table(image):
    app,cube,version,_,doc=image
    doc=copy.deepcopy(doc);doc['regions']=[]
    sessions=app.state.annotation_sessions
    snap=snapshots.capture(sessions,cube,version)
    folder=sessions.paths.snapshots/snap.snapshot_ref
    (folder/'annotation.json').write_text(json.dumps(doc),encoding='utf-8')
    np.savez_compressed(folder/'label_map.npz',label_map=np.full((3,4),-1,np.int32))
    run=run_for(image)
    with error('ANNOTATION_EMPTY'): export_run(app.state.preprocess_runner,run,scope='table',format='npz')
    assert export_run(app.state.preprocess_runner,run)['format']=='envi'


def test_http_agent_instance_download_and_old_default(image):
    app,_,_,_,_=image;run=run_for(image)
    client=TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    base=f'/api/v1/preprocess/runs/{run}/exports'
    assert client.post(base).json()['scope']=='full_cube'
    for fmt in ('csv','npz','mat'):
        response=client.post(base,json=dict(scope='table',format=fmt))
        assert response.status_code==200,response.text
        result=response.json();assert result['format']==fmt and result['scope']=='table'
        download=client.get(f"/api/v1/exports/{result['export_id']}/files/data.{fmt}")
        assert download.status_code==200 and download.content==Path(result['path']).read_bytes()
    assert client.post(base,json=dict(format='csv')).json()['error']=='CSV_CUBE_UNAVAILABLE'
    assert client.post(base,json=dict(scope='table',format='envi')).status_code==400
    from spectrumagent.agent.tools.operations import RunExportArguments
    result=app.state.agent_tools.resolve('preprocess.run_export').handler(RunExportArguments(run_id=run,scope='table',format='mat'))
    assert result['scope']=='table' and result['format']=='mat' and result['export_id']


def test_concurrent_table_exports_have_independent_instances(image):
    app,_,_,_,_=image;run=run_for(image)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(lambda fmt:export_run(app.state.preprocess_runner,run,scope='table',format=fmt),('csv','npz','mat')))
    assert len({r['export_id'] for r in results})==3
    for r in results: read_result(app,r)


def test_capture_is_explicit_and_current_recipe_is_not_replayed(image,monkeypatch):
    app,cube,version,x,_=image;run=run_for(image)
    runner=app.state.preprocess_runner
    # A different current recipe does not change the successful frozen run.
    runner.recipes.create('later-recipe','later recipe',None,{'steps':[step('snv')]})
    capture=snapshots.capture;seen=[]
    def explicit(sessions,cube_id,version_id=None,**kwargs):
        seen.append(version_id);assert version_id==version
        return capture(sessions,cube_id,version_id,**kwargs)
    monkeypatch.setattr(snapshots,'capture',explicit)
    with connect_database(runner.database) as db: before=list(db.iterdump())
    result=export_run(runner,run,scope='table',format='npz')
    folder,meta,_=read_result(app,result)
    np.testing.assert_array_equal(matrix(folder,'npz',6)[0],x.reshape(-1,6))
    assert seen and meta['processing']['steps']==[]
    with connect_database(runner.database) as db: assert list(db.iterdump())==before


@pytest.mark.parametrize('mutation',['no_mean','wrong_width','no_version','wrong_version','wrong_axis','recipe','region_only'])
def test_missing_or_incompatible_frozen_evidence_is_rejected(image,mutation):
    app,cube,version,_,_=image
    run=run_for(image,[step('pca',n_components=2,random_state=0)])
    p=report_path(app,run);report=json.loads(p.read_text('utf-8'))
    if mutation=='region_only':
        snap=snapshots.capture(app.state.annotation_sessions,cube,version)
        path=app.state.annotation_sessions.paths.snapshots/snap.snapshot_ref/'annotation.json'
        doc=json.loads(path.read_text('utf-8'));doc['regions'][0]['region_id']='other-region'
        path.write_text(json.dumps(doc),encoding='utf-8')
    else:
        record=report['steps'][0]
        if mutation=='no_mean': del record['meta']['mean']
        elif mutation=='wrong_width': record['meta']['loadings']=[r+[0.] for r in record['meta']['loadings']]
        elif mutation=='no_version': del record['version']
        elif mutation=='wrong_version': record['version']=2
        elif mutation=='recipe': report['recipe_version_id']='00000000-0000-0000-0000-000000000000'
        else: report['wavelengths']=[1.]
        p.write_text(json.dumps(report),encoding='utf-8')
        with connect_database(app.state.preprocess_runner.database) as db:
            db.execute("UPDATE preprocess_artifact SET sha256=? WHERE run_id=? AND kind='report'",(digest(p),run))
    with error('EXPORT_CALIBRATION_MISMATCH'):
        export_run(app.state.preprocess_runner,run,scope='table',format='npz')


def test_real_other_store_save_aba_blocks_table_publication(image,monkeypatch):
    from spectrumagent.annotation.session import SessionStore
    app,cube,_,_,doc=image;run=run_for(image)
    sessions=app.state.annotation_sessions
    other=SessionStore(sessions.registry,sessions.paths)
    original=writers.table
    def save_pair():
        changed=copy.deepcopy(doc);changed['regions'][0]['region_id']='r-0002'
        for document in (changed,doc):
            current=other.drafts.get(cube)
            other.drafts.replace(cube,document,current['revision'])
            other.forget(cube);other._save(cube,external=True)
    def concurrent_save(*a,**kw):
        original(*a,**kw)
        with ThreadPoolExecutor(max_workers=1) as pool: pool.submit(save_pair).result(timeout=20)
    monkeypatch.setattr(writers,'table',concurrent_save)
    with error('EXPORT_SNAPSHOT_CHANGED'):
        export_run(app.state.preprocess_runner,run,scope='table',format='npz')


@pytest.mark.parametrize('fmt',['csv','npz','mat'])
def test_lossy_storage_missing_counts_and_actual_k(image,fmt):
    app,_,_,_,_=image
    chain=[step('resample',source=list(range(1000,1060,10)),target=[990,1015,1045,1060],method='linear')]
    run=run_for(image,chain)
    result=export_run(app.state.preprocess_runner,run,scope='table',format=fmt,precision='float32_lossy')
    folder,meta,_=read_result(app,result)
    x,_,_,_=matrix(folder,fmt,4)
    assert meta['matrix']['shape']==[12,4] and meta['matrix']['storage_dtype']=='float32'
    assert meta['missing']['column_missing_counts']==[12,0,0,12]
    assert meta['missing']['row_missing_counts']==[2]*12
    assert meta['missing']['infinity_count']==0
    assert np.isnan(x[:,[0,3]]).all()
    assert np.isfinite(x[:,[1,2]]).all()


def test_save_during_run_cannot_establish_export_evidence(image,monkeypatch):
    app,cube,_,_,_=image
    runner=app.state.preprocess_runner
    original=runner._preflight
    def changed(*a,**kw):
        result=original(*a,**kw)
        snapshots.saved(runner.database,cube)
        return result
    monkeypatch.setattr(runner,'_preflight',changed)
    run=run_for(image)
    result=runner.get(run)
    assert result['status']=='failed' and result['error']['error']=='EXPORT_SNAPSHOT_CHANGED'
    assert result['artifacts']==[]


@pytest.mark.parametrize('fmt',['csv','npz','mat'])
def test_infinity_statistics_are_from_lossy_storage(image,tmp_path,fmt):
    from spectral.io import envi
    app,_,_,_,doc=image
    raw=np.arange(72,dtype=np.uint16).reshape(3,4,6)+100
    path=tmp_path/'source'/'large.hdr'
    envi.save_image(str(path),raw,dtype=np.uint16,ext='.dat',metadata={'reflectance scale factor':1e-40})
    cube=str(app.state.dataset_registry.import_path(str(path),raw=True).datasets[0].id)
    doc={**doc,'cube_id':cube}
    saved=app.state.annotation_sessions.import_external(cube,doc)
    run=run_for((app,cube,saved['id'],raw,doc))
    result=export_run(app.state.preprocess_runner,run,scope='table',format=fmt,precision='float32_lossy')
    folder,meta,_=read_result(app,result)
    x,_,_,_=matrix(folder,fmt,6)
    assert np.isposinf(x).all()
    assert meta['missing']['infinity_count']==72
    assert meta['missing']['column_missing_counts']==[0]*6
    assert meta['missing']['row_missing_counts']==[0]*12


def test_mat_budget_complex_precision_and_write_failure_do_not_publish(image,monkeypatch):
    from dataclasses import replace
    app,cube,_,_,_=image;runner=app.state.preprocess_runner;run=run_for(image)
    monkeypatch.setattr(writers,'MAT_MEMORY_BUDGET',1)
    with error('EXPORT_TOO_LARGE'): export_run(runner,run,scope='table',format='mat')
    with error('INVALID_EXPORT_PRECISION'): export_run(runner,run,scope='table',format='npz',precision='preserve')
    with monkeypatch.context() as m:
        stored,_=runner.registry.get(cube)
        m.setattr(runner.registry,'get',lambda _: (replace(stored,dtype='complex128'),True))
        with error('EXPORT_DTYPE_UNSUPPORTED'): export_run(runner,run,scope='table',format='npz')
    def fail(*a,**kw): raise OSError('simulated disk failure')
    monkeypatch.setattr(writers,'table',fail)
    with pytest.raises(OSError,match='simulated disk failure'): export_run(runner,run,scope='table',format='npz')
    assert not list(runner.paths.exports.glob('instances/*/manifest.json'))
    assert not list(runner.paths.exports.glob('instances/.export-*'))


def test_foreign_project_cannot_create_or_download_table(image):
    from spectrumagent import projects
    app,_,_,_,_=image;runner=app.state.preprocess_runner;run=run_for(image)
    result=export_run(runner,run,scope='table',format='npz')
    foreign=projects.Projects(runner.database).create('foreign')['id']
    from spectrumagent.exports.common import export_file
    with projects.bind(foreign):
        with error('RESOURCE_NOT_FOUND'):
            export_run(runner,run,scope='table',format='npz')
        with error('EXPORT_NOT_FOUND'): export_file(runner.paths,runner.database,result['export_id'],'data.npz')


def test_unknown_axis_after_component_resample_and_output_width_guard(image,monkeypatch):
    app,_,_,_,_=image;runner=app.state.preprocess_runner
    run=run_for(image,[step('pca',n_components=3,random_state=0),
        step('resample',source=[1,2,3],target=[1,1.5,2,2.5,3],method='linear')])
    result=export_run(runner,run,scope='table',format='npz')
    _,meta,_=read_result(app,result)
    assert meta['axis']['axis_kind']=='unknown' and meta['axis']['wavelengths'] is None
    assert meta['axis']['feature_count']==5
    apply=ReportReplay.apply
    monkeypatch.setattr(ReportReplay,'apply',lambda self,x:apply(self,x)[:,:1])
    with error('EXPORT_CALIBRATION_MISMATCH'): export_run(runner,run,scope='table',format='npz')


@pytest.mark.parametrize('op',['msc','emsc'])
def test_nonreplayable_operator_keeps_distinct_error(image,op):
    app,_,_,_,_=image
    run=run_for(image,[step(op,reference=[.15,.6,.25,.7,.4,.1])])
    record=app.state.preprocess_runner.get(run)
    assert record['status']=='succeeded',record['error']
    with error('EXPORT_OPERATOR_NOT_REPLAYABLE'):
        export_run(app.state.preprocess_runner,run,scope='table',format='npz')
