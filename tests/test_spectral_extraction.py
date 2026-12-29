"""Independent small-scene oracles plus the real saved-version publication path."""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import json
import math
import os
import subprocess
import sys

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

from test_experiment_conversation import application,workspace
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.annotation.raster import rasterize
from spectrumagent.extraction.kernel import Raster,declaration,selections,compute,exact_median
from spectrumagent.extraction.models import Prepare
from spectrumagent.tasks import Caller
from spectrumagent.data import DataError
from spectrumagent.csv_store.store import CsvStore

FIXTURES=Path(__file__).parent/'fixtures/csv-v3'


def document(source,shape,regions=None):
    return dict(schema_version=1,raster_rule_version=1,cube_id=source,
        classes=[dict(index=i,code=str(i),name='class-'+str(i),color='#112233') for i in range(2)],
        regions=regions if regions is not None else [region('r-0001','add',[[r,0,shape[1]] for r in range(shape[0])])])


def region(name,op,runs,label=0):
    return dict(region_id=name,op=op,source='manual',created_at='2026-12-09T00:00:00Z',
        geometry=dict(type='pixel_set',rows=runs,segments_fingerprint=None),**(dict(class_index=label,confidence='high') if op=='add' else {}))


class ArrayReader:
    def __init__(self,X):self.X=X;self.shape=X.shape;self.dtype=X.dtype.name;self.wavelengths=[];self.reads=[]
    def read_region(self,r0,r1,c0,c1):self.reads.append((r0,r1,c0,c1));return self.X[r0:r1,c0:c1].copy()


def raster(X,*,source='image-A',regions=None):
    doc=document(source,X.shape,regions)
    return Raster(source,ArrayReader(X),SimpleNamespace(document=doc,label_map=rasterize(doc,X.shape)),{}, {})


def params(method,**changes):
    default=dict(step=2,radius=1,minimum_retained_pixels=1,quality_filter=dict(mode='disabled'))
    default.update(changes);return declaration(method,default)


@pytest.mark.parametrize('name',['pixels','centers','stride','means','medians','eroded'])
def test_six_methods_use_shared_independent_expected_matrices(name):
    meta=json.loads((FIXTURES/(name+'.meta.json')).read_text('utf-8'))
    originals=json.loads((FIXTURES/'synthetic-inputs.json').read_text('utf-8'))
    scene=[raster(np.asarray(originals[s['source_id']]['cube'],dtype=np.uint16),source=s['source_id']) for s in meta['sources']]
    extraction=declaration(meta['extraction']['method'],meta['extraction']['params'])
    chosen=selections(scene,extraction);X,support=compute(chosen,extraction,block_bytes=4)
    expected=json.loads((FIXTURES/(name+'.expected.json')).read_text('utf-8'))
    assert X==[[float(v) if '.' in v else int(v) for v in row] for row in expected['X']]
    support_oracle=json.loads((FIXTURES/(name+'.support.json')).read_text('utf-8'))
    assert support==[row['pixels'] for row in support_oracle]
    assert compute(chosen,extraction,block_bytes=1048576)==(X,support)
    assert all(g.raster.dataset.reads and all(r1-r0==1 for r0,r1,_,_ in g.raster.dataset.reads) for g in chosen)
    if extraction.row_semantics=='pixel':assert [g.pixels[0] for g in chosen]==[[i['row'],i['col']] for i in expected['row_info']]


def test_final_owner_overlap_erase_uncertain_holes_center_tie_and_global_grid():
    rs=[region('r-0001','add',[[r,0,5] for r in range(5)]),region('r-0002','add',[[r,1,3] for r in [1,2,3]],1),
        region('r-0003','erase',[[2,2,1]]),region('r-0004','uncertain',[[4,4,1]])]
    source=raster(np.arange(25,dtype=np.uint16).reshape(5,5,1),regions=rs)
    center=selections([source],params('region_center'))
    assert [g.pixels[0] for g in center]==[[0,2],[1,2]]
    grid=selections([source],params('stride'))
    assert [g.pixels[0] for g in grid]==[[0,0],[0,2],[0,4],[2,0],[2,4],[4,0],[4,2]]
    mean=selections([source],params('region_mean'))
    a,b=[set(map(tuple,g.pixels)) for g in mean]
    expected_b={(r,c) for r in [1,2,3] for c in [1,2,3]}-{(2,2)}
    expected_a={(r,c) for r in range(5) for c in range(5)}-expected_b-{(2,2),(4,4)}
    assert a==expected_a and b==expected_b and not a&b
    assert [g.original for g in mean]==[15,8]
    assert compute(mean,params('region_mean'))[0]==[[sum(r*5+c for r,c in a)/15],[12.0]]
    with pytest.raises(DataError,match='不能回退'):selections([source],params('eroded_mean'))
    for point in [(2,2),(4,4),(9,0)]:
        with pytest.raises(DataError):selections([source],params('specified_pixels',coordinates=[dict(source_id='image-A',row=point[0],col=point[1])]))
    with pytest.raises(ValueError):params('specified_pixels',coordinates=[dict(source_id='image-A',row=0,col=0)]*2)


def test_precision_nonfinite_exact_median_and_real_quality_rules():
    large=raster(np.asarray([9007199254740993,9007199254740994],dtype=np.uint64).reshape(1,2,1))
    extraction=params('specified_pixels',coordinates=[dict(source_id='image-A',row=0,col=1),dict(source_id='image-A',row=0,col=0)])
    assert compute(selections([large],extraction),extraction)[0]==[[9007199254740994],[9007199254740993]]
    assert compute(selections([large],params('region_median')),params('region_median'))[0]==[[9007199254740994.0]]
    assert compute(selections([large],params('region_median')),params('region_median'),median_memory_bytes=1)[0]==[[9007199254740994.0]]
    X=np.arange(1,26,dtype=np.float64).reshape(5,5,1);X[2,2,0]=np.nan
    source=raster(X)
    disabled=params('eroded_mean');chosen=selections([source],disabled)
    assert math.isnan(compute(chosen,disabled)[0][0][0])
    enabled=params('eroded_mean',quality_filter=dict(mode='enabled',combination='all',rules=[dict(kind='finite_spectrum'),dict(kind='band_range',band_index=0,minimum=10,maximum=18)]))
    values,support=compute(selections([source],enabled),enabled)
    assert values==[[15.25]] and support==[[[2,1],[2,3],[3,1],[3,2]]]
    assert selections([source],enabled)[0].original==25
    insufficient=params('eroded_mean',minimum_retained_pixels=5,quality_filter=enabled.params.quality_filter.model_dump())
    with pytest.raises(DataError,match='质量过滤后'):compute(selections([source],insufficient),insufficient)
    source=raster(np.asarray([np.nan,np.inf,-np.inf,4.],dtype=np.float64).reshape(2,2,1))
    assert math.isnan(compute(selections([source],params('region_median')),params('region_median'))[0][0][0])
    assert math.isnan(compute(selections([source],params('region_mean')),params('region_mean'))[0][0][0])
    with pytest.raises(DataError):selections([raster(np.ones((2,2,1)),regions=[])],params('stride'))
    with pytest.raises(DataError):selections([raster(np.ones((3,3,1)),regions=[region('r-0001','add',[[1,1,1]])])],params('stride'))


@pytest.fixture
def saved(application,tmp_path):
    app=application;paths=app.state.experiments.paths
    with connect_database(paths.database) as db:project=projects.current(db)
    set_project_paths(paths,project,'',str(tmp_path/'chosen'))
    folder=tmp_path/'raw';folder.mkdir();X=np.arange(1,51,dtype=np.float64).reshape(5,5,2)
    envi.save_image(str(folder/'image.hdr'),X,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010],'reflectance scale factor':100})
    cube=str(app.state.dataset_registry.import_path(str(folder/'image.hdr'),raw=False).datasets[0].id)
    from spectrumagent.annotation.labels import LabelStore,SimpleLabelRequest
    label=LabelStore(paths.database).add(SimpleLabelRequest(project_id=project,name='class-0',color_hex='#112233'))
    app.state.test_extraction_label_code=label['code']
    doc=document(cube,X.shape);doc['classes']=doc['classes'][:1]
    doc['classes'][0]['code']=label['code']
    version=app.state.annotation_sessions.import_external(cube,doc)['id']
    sid=app.state.agent_sessions.create(project_id=project)['id']
    caller=Caller(project_id=project,session_id=sid,principal='authenticated-desktop-user',channel='native-extraction')
    return app,app.state.extraction,caller,cube,version,X,folder


def body(saved,method='region_mean',**patch):
    app,service,caller,cube,version,*_=saved
    parameters=dict(target_kind='classification',grouping_basis='unknown')
    parameters.update(patch)
    return Prepare(session_id=caller.session_id,client_request_id=str(uuid4()),inputs=[dict(cube_id=cube,annotation_version_id=version)],
        method=method,name='actual extraction',parameters=parameters,ordinary_without_complete_batches=True)


def run(saved,request):
    _,service,caller,*_=saved
    review=service.prepare(caller,request)
    assert review['draft']['status']=='ready',review
    return service.commit(caller,review['operation_ref'],review['review_token'])


@pytest.mark.parametrize('method',['specified_pixels','region_center','stride','region_mean','region_median','eroded_mean'])
def test_real_saved_annotation_six_methods_publish_read_download_and_repeat(saved,method):
    app,service,caller,cube,version,X,_=saved
    config={'specified_pixels':dict(coordinates=[dict(source_id=cube,row=4,col=3),dict(source_id=cube,row=0,col=1)]),
        'stride':dict(step=2),'eroded_mean':dict(radius=1,minimum_retained_pixels=1)}.get(method,{})
    request=body(saved,method,**config)
    if method=='region_center':
        with TestClient(app) as client:
            client.headers['Authorization']='Bearer '+app.state.testing_identity.token
            response=client.post('/api/v1/agent/extractions/execute',json=request.model_dump(mode='json'))
            assert response.status_code==200,response.text
            result=response.json()
    else:result=run(saved,request)
    identifier=result['dataset']['id']
    dataset=CsvStore(service.paths).read(identifier)
    expected={'specified_pixels':[[47.,48.],[3.,4.]],'region_center':[[25.,26.]],'stride':X[::2,::2].reshape(-1,2).tolist(),
        'region_mean':[[25.,26.]],'region_median':[[25.,26.]],'eroded_mean':[[25.,26.]]}[method]
    assert dataset.table.X==tuple(map(tuple,expected))
    assert dataset.table.y==tuple([app.state.test_extraction_label_code]*len(expected))
    assert dataset.metadata.rows.sample_ids==[None]*len(expected) and dataset.metadata.rows.batch_ids==[None]*len(expected)
    assert dataset.metadata.extraction.implementation.implementation_version=='1'
    assert dataset.metadata.sources[0].annotation_version_id==version
    assert all(v is None for v in dataset.metadata.spatial.rows) if method in ('region_mean','region_median','eroded_mean') else all(v is not None for v in dataset.metadata.spatial.rows)
    assert dataset.metadata.values.stage=='unknown' and dataset.metadata.processing.path=='none'
    assert service.prepare(caller,request)['dataset']['id']==identifier
    request.client_request_id=str(uuid4());assert service.prepare(caller,request)['dataset']['id']==identifier
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        download=client.get(f'/api/v1/agent/spectral-tables/{identifier}/files/data.csv')
        assert download.status_code==200 and download.content==service.store.download(identifier,'data.csv')
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM csv_publication').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==1


def test_real_n02_missing_answers_are_reviewed_not_execution_authority(saved):
    app,s,c,*_=saved
    request=body(saved,'stride');request.ordinary_without_complete_batches=None
    initial=s.prepare(c,request)
    assert {i['field'] for i in initial['draft']['issues']}=={'step','ordinary_without_complete_batches'}
    from test_experiment_conversation import machine_for,ScriptedModel,tool
    model=ScriptedModel(tool('draft.propose',{'changes':[dict(field='step',action='set',value=2),
        dict(field='ordinary_without_complete_batches',action='set',value=True)]}))
    # A multi-field edit must bind to the exact native draft and revision.
    handle=initial['draft']
    events=list(machine_for(app,c.session_id,model).message(
        content=f"草稿 {handle['draft_id']} 修订 {handle['revision']}：步长二，暂按普通数据保存，保留未知批次。"))
    assert events[-1][0]=='clarify'
    current=s.review(c,initial['operation_ref'])
    assert current['draft']['status']=='pending_review' and current['review_token'] is None
    with pytest.raises(DataError) as stale:s.accept_answer(c,initial['operation_ref'],initial['draft_token'])
    assert stale.value.code=='CSV_REVIEW_STALE'
    ready=s.accept_answer(c,current['operation_ref'],current['draft_token'])
    assert ready['draft']['status']=='ready'
    with connect_database(s.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
        assert db.execute('SELECT authorized_sha256 FROM csv_user_operation').fetchone()[0] is None
    final=s.commit(c,ready['operation_ref'],ready['review_token'])
    assert final['task']['status']=='succeeded'
    with connect_database(s.database) as db:
        grant=json.loads(db.execute('SELECT authorization_json FROM csv_user_operation').fetchone()[0])
    assert grant['source']=='native_extraction_user_action'


@pytest.mark.parametrize('changed',['source','annotation'])
def test_changed_frozen_input_is_refused_before_admission(saved,changed):
    _,s,c,cube,version,_,folder=saved
    review=s.prepare(c,body(saved))
    if changed=='source':
        path=folder/'image.dat';raw=bytearray(path.read_bytes());raw[0]^=1
        with path.open('r+b') as stream:stream.write(raw)
    else:
        with connect_database(s.database) as db:ref=db.execute('SELECT snapshot_ref FROM annotation_version WHERE id=?',(version,)).fetchone()[0]
        path=s.sessions.paths.snapshots/ref/'annotation.json';path.write_bytes(path.read_bytes()+b' ')
    with pytest.raises(DataError) as error:s.commit(c,review['operation_ref'],review['review_token'])
    assert error.value.code=='EXTRACTION_SOURCE_CHANGED'
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0


def test_scope_stale_revision_unknown_version_and_invalid_fields(saved):
    _,s,c,cube,*_=saved
    bad=body(saved);bad.inputs[0].annotation_version_id=str(uuid4())
    with pytest.raises(DataError) as error:s.prepare(c,bad)
    assert error.value.code=='VERSION_NOT_FOUND'
    request=body(saved,'stride',step=0);review=s.prepare(c,request)
    assert review['draft']['status']=='invalid' and any(i['field']=='step' and i['category']=='invalid' for i in review['draft']['issues'])
    # Wrong-session Caller cannot borrow even a known opaque ref.
    other=c.model_copy(update={'session_id':str(uuid4())})
    with pytest.raises(DataError):s.review(other,review['operation_ref'])
    from spectrumagent.clarification.schema import Scope
    _,draft_id,*_=s._operation(c,review['operation_ref'])
    doc=s.drafts.load(Scope(project_id=c.project_id,session_id=c.session_id,draft_id=draft_id))
    s._patch(doc,dict(step=2),source='user',evidence='explicit correction')
    current=s.review(c,review['operation_ref'])
    from spectrumagent.clarification.schema import Patch,Change
    s.drafts.update(doc.scope,current['draft']['revision'],changes=Patch(scope=doc.scope,expected_revision=current['draft']['revision'],changes=[Change(field='step',action='set',value=3)]),evidence='user modifies step')
    with pytest.raises(DataError) as error:s.commit(c,current['operation_ref'],current['review_token'])
    assert error.value.code in ('DRAFT_REVISION_STALE','TASK_DRAFT_STALE')
    changed=request.model_copy(deep=True);changed.parameters['step']=4
    with pytest.raises(DataError) as error:s.prepare(c,changed)
    assert error.value.code=='CSV_OPERATION_CONFLICT'


@pytest.mark.parametrize('point',['before_raw_read','after_computation'])
def test_independent_writer_is_excluded_through_compute_and_publication(saved,point):
    _,s,c,_,_,_,folder=saved;path=folder/'image.dat';original=path.read_bytes();proof=[]
    code="import os,sys;from pathlib import Path\ntry:\n with Path(sys.argv[1]).open('r+b') as f:f.write(b'changed')\nexcept PermissionError:print(os.getpid());sys.exit(0)\nsys.exit(9)"
    def fault(stage):
        if stage!=point:return
        child=subprocess.run([sys.executable,'-c',code,str(path)],capture_output=True,text=True,timeout=15)
        assert child.returncode==0,child.stderr
        proof.append(int(child.stdout.strip()))
    s.fault=fault;final=run(saved,body(saved))
    assert final['task']['status']=='succeeded' and len(proof)==1 and proof[0]!=os.getpid()
    assert path.read_bytes()==original


@pytest.mark.parametrize('point',['after_computation','after_publication'])
def test_new_recovery_boundaries_never_recompute_and_reuse_original_task(saved,point,monkeypatch):
    _,s,c,*_=saved
    from spectrumagent.extraction import result as result_module
    original=result_module.compute;calls=[]
    def counted(*a,**kw):calls.append(1);return original(*a,**kw)
    monkeypatch.setattr(result_module,'compute',counted)
    def fault(stage):
        if stage==point:raise RuntimeError('injected '+point)
    s.fault=fault;request=body(saved);review=s.prepare(c,request)
    with pytest.raises(RuntimeError,match='injected'):s.commit(c,review['operation_ref'],review['review_token'])
    uncertain=s.query(c,review['operation_ref']);task=uncertain['task']['task_id']
    assert uncertain['task']['status']=='needs_reconciliation' and calls==[1]
    # Fresh service instance, same DB/receipts/adapters: no memory-only recovery.
    from spectrumagent.extraction.service import ExtractionService
    from spectrumagent.clarification.store import DraftService
    from spectrumagent.tasks import TaskProtocol,Registry
    from spectrumagent.csv_store.intake import CsvIntake
    drafts=DraftService(s.database);protocol=TaskProtocol(s.paths,drafts,Registry())
    native=CsvIntake(s.paths,protocol)
    restart=ExtractionService(s.sessions,native)
    # A new service in the same live process is not a restart.
    assert restart.resume(c,review['operation_ref'])['task']['status']=='needs_reconciliation'
    from spectrumagent import execution_owner
    monkeypatch.setattr(execution_owner,'may_be_active',lambda owner:owner!=s.protocol.executor)
    reconciled=restart.resume(c,review['operation_ref'])
    assert reconciled['task']['task_id']==task and calls==[1]
    assert reconciled['task']['status']==('succeeded' if point=='after_publication' else 'needs_reconciliation')
    assert restart.prepare(c,request)['task']['task_id']==task and calls==[1]
    with connect_database(s.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==(point=='after_publication')


def test_real_two_sources_regression_missing_target_batches_groups_and_no_target(saved):
    app,s,c,cube,version,X,folder=saved
    envi.save_image(str(folder/'other.hdr'),X+100,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010]})
    other=str(app.state.dataset_registry.import_path(str(folder/'other.hdr'),raw=True).datasets[0].id)
    doc=document(other,X.shape);doc['classes']=doc['classes'][:1];doc['classes'][0]['code']=app.state.test_extraction_label_code
    other_version=s.sessions.import_external(other,doc)['id']
    request=body(saved,target_kind='regression',regression_targets={cube+':r-0001':12.5,other+':r-0001':None},
        target_unit='g',batches={cube:'acquisition-A',other:'acquisition-B'},grouping_basis='batch',grouping_scope_id='study-one')
    request.inputs.append(type(request.inputs[0])(cube_id=other,annotation_version_id=other_version));request.ordinary_without_complete_batches=None
    final=run(saved,request);data=s.store.read(final['dataset']['id'])
    assert data.table.X==((25.,26.),(125.,126.)) and data.table.y==(12.5,None)
    assert data.metadata.rows.source_ids==[cube,other] and data.metadata.rows.batch_ids==['acquisition-A','acquisition-B']
    assert data.metadata.rows.group_ids==['batch:acquisition-A','batch:acquisition-B'] and data.metadata.rows.grouping_scope_id=='study-one'
    assert data.metadata.targets.missing_count==1 and data.metadata.targets.unit=='g'
    none=run(saved,body(saved,target_kind='none',grouping_basis='source',grouping_scope_id='source-study'))
    result=s.store.read(none['dataset']['id'])
    assert result.metadata.targets.kind=='none' and result.metadata.rows.group_ids==['source:'+cube]


@pytest.mark.parametrize('case',['uint64','nonfinite','float32_lossy'])
def test_actual_raw_precision_nonfinite_statistics_and_canonical_download(saved,case):
    app,s,c,_,_,_,folder=saved
    if case=='uint64':X=np.arange(8,dtype=np.uint64).reshape(2,2,2)+np.uint64(2**63+17)
    elif case=='nonfinite':X=np.asarray([np.nan,np.inf,-np.inf,4.,3.,np.nan,5.,6.]).reshape(2,2,2)
    else:X=np.asarray([1.234567890123,2.345678901234,3,4,5,6,7,8]).reshape(2,2,2)
    path=folder/(case+'.hdr');envi.save_image(str(path),X,dtype=X.dtype,ext='.dat')
    cube=str(app.state.dataset_registry.import_path(str(path),raw=True).datasets[0].id)
    doc=document(cube,X.shape);doc['classes']=doc['classes'][:1];doc['classes'][0]['code']=app.state.test_extraction_label_code
    version=s.sessions.import_external(cube,doc)['id']
    if case=='nonfinite':
        assert s.sessions.read_version(version)['spectra']=={}
        with connect_database(s.database) as db:
            summary=json.loads(db.execute('SELECT params FROM annotation_version WHERE id=?',(version,)).fetchone()[0])
            assert summary['legacy_spectral_summary']['error']['error']=='NON_FINITE_SPECTRA'
            assert db.execute('SELECT pixel_count FROM annotation WHERE version_id=?',(version,)).fetchone()[0]==4
            assert db.execute('SELECT COUNT(*) FROM sample_spectrum WHERE version_id=?',(version,)).fetchone()[0]==0
        from spectrumagent.annotation.session import aggregate_spectra
        with pytest.raises(DataError) as strict:aggregate_spectra(s.sessions.registry,cube,np.zeros((2,2),dtype=np.int32))
        assert strict.value.code=='NON_FINITE_SPECTRA'
    request=body(saved,'specified_pixels',coordinates=[dict(source_id=cube,row=0,col=0),dict(source_id=cube,row=0,col=1)],
        precision='float32_lossy' if case=='float32_lossy' else 'preserve')
    request.inputs=[type(request.inputs[0])(cube_id=cube,annotation_version_id=version)]
    final=run(saved,request);data=s.store.read(final['dataset']['id'])
    expected=X[0].astype(np.float32) if case=='float32_lossy' else X[0]
    np.testing.assert_array_equal(data.X,expected)
    assert data.metadata.axis.axis_kind=='unknown'
    if case=='uint64':
        assert data.table.X[0][0]==9223372036854775825 and type(data.table.X[0][0]) is int
        assert data.metadata.matrix.storage_dtype=='uint64'
    elif case=='nonfinite':
        assert data.metadata.missing.row_missing_counts==[1,0] and data.metadata.missing.column_missing_counts==[1,0]
        assert data.metadata.missing.infinity_count==2
    else:assert data.metadata.matrix.precision=='float32_lossy' and data.metadata.matrix.source_dtype=='float64'
    from spectrumagent.contracts.csv_v3 import decode_csv
    decoded=decode_csv(s.store.download(data.record['id'],'data.csv'),data.metadata)
    np.testing.assert_array_equal(np.asarray(decoded.X,dtype=data.X.dtype),expected)
    np.testing.assert_array_equal(CsvStore(s.paths).read(data.record['id']).X,expected)


def test_valid_large_snapshot_is_pinned_and_later_changes_are_rejected(saved,monkeypatch):
    _,s,c,_,version,*_=saved
    from contextlib import contextmanager
    from spectrumagent.extraction import inputs
    original=inputs.readonly_pin
    with connect_database(s.database) as db:ref=db.execute('SELECT snapshot_ref FROM annotation_version WHERE id=?',(version,)).fetchone()[0]
    path=s.sessions.paths.snapshots/ref/'annotation.json'
    @contextmanager
    def racing_pin(p):
        if Path(p)==path and path.stat().st_size<1024*1024:
            with path.open('ab') as stream:stream.write(b' '*(1024*1024))
        with original(p):yield
    monkeypatch.setattr(inputs,'readonly_pin',racing_pin)
    request=body(saved)
    review=s.prepare(c,request)
    assert review['draft']['status']=='ready'
    monkeypatch.setattr(inputs,'readonly_pin',original)
    with path.open('ab') as stream:stream.write(b' ')
    with pytest.raises(DataError) as error:s.commit(c,review['operation_ref'],review['review_token'])
    assert error.value.code=='EXTRACTION_SOURCE_CHANGED'
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
