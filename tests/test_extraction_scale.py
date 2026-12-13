"""Cross the former source/pixel/table/file thresholds without changing results."""
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from spectral.io import envi

from test_experiment_conversation import application,workspace
from test_spectral_extraction import saved,body,run,document,region,raster,params
from test_csv_primary_store import csv_env,external,commit
from test_csv_preprocessing import config,parameters
from spectrumagent.csv_store.store import CsvStore,bounded,safe_npz
from spectrumagent.csv_preprocessing.engine import build
from spectrumagent.extraction.kernel import selections,compute


def test_all_sources_over_eight_and_one_million_pixels_publish_one_csv(saved,tmp_path):
    app,worker,caller,first,version,X,folder=saved
    request=body(saved)
    expected=[X.mean(axis=(0,1)).tolist()]
    # 19 sources also exceed the former 128-file evidence allowance.
    for i in range(18):
        shape=(1001,1000,2) if i==0 else (2,3,2)
        values=np.zeros(shape,dtype=np.float64)
        values[-1,-1]=[i+1,i+3]
        header=folder/f'batch-{i}.hdr'
        envi.save_image(str(header),values,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010]})
        cube=str(app.state.dataset_registry.import_path(str(header),raw=False).datasets[0].id)
        doc=document(cube,shape,[region('r-0001','add',[[shape[0]-1,shape[1]-1,1]])])
        doc['classes']=doc['classes'][:1];doc['classes'][0]['code']=app.state.test_extraction_label_code
        annotation=app.state.annotation_sessions.import_external(cube,doc)['id']
        request.inputs.append(type(request.inputs[0])(cube_id=cube,annotation_version_id=annotation))
        expected.append([float(i+1),float(i+3)])
    result=run(saved,request)
    data=CsvStore(worker.paths).read(result['dataset']['id'])
    np.testing.assert_array_equal(data.X,expected)
    assert len(data.metadata.sources)==19 and len(data.evidence['sources'])>128
    assert data.metadata.spatial.source_shapes[request.inputs[1].cube_id]==[1001,1000]
    assert data.table.y==(app.state.test_extraction_label_code,)*19
    assert len(set(data.metadata.rows.source_ids))==19
    assert worker.prepare(caller,request)['dataset']['id']==data.record['id']


def test_more_than_4096_bands_are_preserved():
    values=np.arange(4097,dtype=np.uint16).reshape(1,1,4097)
    source=raster(values)
    result,_=compute(selections([source],params('region_mean')),params('region_mean'))
    np.testing.assert_array_equal(result,values.reshape(1,4097))


def test_large_csv_roundtrip_preprocess_and_cache(csv_env,tmp_path):
    values=np.arange(1001*250,dtype=np.float64).reshape(1001,250)+1
    mapping,raw=config(values)
    request=external(csv_env,tmp_path,raw=raw,config=mapping)
    result=commit(csv_env,request)
    worker=csv_env[1];store=CsvStore(worker.paths)
    data=store.read(result['dataset']['id'])
    assert data.X.size>250000
    np.testing.assert_array_equal(data.X,values)
    assert store.read(data.record['id']).cache_status=='hit'
    processed=build(data,parameters([dict(op='l2')]),csv_env[2].project_id,str(uuid4()))
    meta,table=store.validate(processed)
    np.testing.assert_allclose(table.X,values/np.linalg.norm(values,axis=1)[:,None])
    assert meta.matrix.shape==[1001,250]


def test_row_count_has_no_fixed_ceiling():
    from spectrumagent.csv_store.convert import external_rows
    header,rows=external_rows(b'a\n'+b'1\n'*50001,'utf-8-sig')
    assert header==['a'] and len(rows)==50001


def test_large_valid_npz_and_file_read_without_size_caps(tmp_path):
    values=np.zeros(4_200_000,dtype=np.float64)
    stream=BytesIO();np.savez_compressed(stream,X=values)
    result=safe_npz(stream.getvalue(),{'X'})
    np.testing.assert_array_equal(result['X'],values)
    path=tmp_path/'large.csv';path.write_bytes(b' '* (17*1024*1024))
    assert len(bounded(path))==17*1024*1024
    with pytest.raises(ValueError,match='trusted layout'):
        safe_npz(stream.getvalue(),{'X'},layouts={'X':((1,),'float64')})


def test_exact_median_spills_to_disk_and_cleans_up(monkeypatch):
    from spectrumagent.extraction import kernel
    temporary=kernel.tempfile.TemporaryDirectory;folders=[]
    def tracked(**kwargs):
        result=temporary(**kwargs);folders.append(Path(result.name));return result
    monkeypatch.setattr(kernel.tempfile,'TemporaryDirectory',tracked)
    values=np.array([1,2,100,200,3,4,101,201],dtype=np.uint64).reshape(2,2,2)
    source=raster(values)
    result,_=compute(selections([source],params('region_median')),params('region_median'),median_memory_bytes=1,block_bytes=8)
    np.testing.assert_array_equal(result,np.median(values.reshape(-1,2),axis=0)[None,:])
    assert folders and all(not path.exists() for path in folders)


def test_guarded_median_workspace_is_removed_after_failure(saved,monkeypatch):
    from spectrumagent.extraction import kernel
    worker=saved[1]
    root=worker.store.root()/'cache'/'extraction'
    source=raster(np.arange(8,dtype=np.float64).reshape(2,2,2))
    def fail(_):raise RuntimeError('forced sort failure')
    monkeypatch.setattr(kernel,'exact_median',fail)
    with pytest.raises(RuntimeError,match='forced sort failure'):
        compute(selections([source],params('region_median')),params('region_median'),
                median_memory_bytes=1,temporary_root=root)
    assert root.is_dir() and not list(root.iterdir())


def test_forged_npz_allocation_headers_are_rejected():
    import zipfile
    header=BytesIO()
    np.lib.format.write_array_header_1_0(header,dict(shape=(10**12,),fortran_order=False,descr='<f8'))
    archive=BytesIO()
    with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr('X.npy',header.getvalue())
    with pytest.raises(ValueError,match='payload length'):
        safe_npz(archive.getvalue(),{'X'})


def test_dense_region_keeps_support_beyond_old_evidence_budget():
    # The former support estimate rejected 105,000 coordinates even though
    # a single aggregate row is tiny. Every pixel must still contribute.
    source=raster(np.arange(105_000,dtype=np.float64).reshape(300,350,1))
    extraction=params('region_mean')
    result,support=compute(selections([source],extraction),extraction)
    assert result==[[52_499.5]]
    assert len(support[0])==105_000
    assert support[0][0]==[0,0] and support[0][-1]==[299,349]


def test_more_than_ten_thousand_training_rows_keep_the_full_split(csv_env,tmp_path):
    from test_csv_primary_store import mapping, mount_frozen_csv
    app,_,caller=csv_env
    mount_frozen_csv(app)
    count=12506
    raw=('a,b,y\n'+''.join(f'{i+1},{i+3},{i%11}\n' for i in range(count))).encode()
    config=mapping(target='regression')
    config['target_dtype']='float64'
    imported=commit(csv_env,external(csv_env,tmp_path,raw=raw,config=config))['dataset']
    processing=app.state.csv_preprocessing
    pc=caller.model_copy(update={'channel':'native-csv-preprocessing'})
    review=processing.prepare(pc,dict(session_id=caller.session_id,
        client_request_id=str(uuid4()),table_id=imported['id'],name='large L2',steps=[dict(op='l2')],
        precision='float64',reprocess_confirmed=True))
    processed=processing.commit(pc,review['operation_ref'],review['review_token'])['dataset']
    modeling=app.state.csv_modeling;mc=caller.model_copy(update={'channel':'native-csv-modeling'})
    review=modeling.prepare(mc,dict(configuration_version=2,session_id=caller.session_id,client_request_id=str(uuid4()),
        table_id=processed['id'],name='full large split',parameters=dict(task='regression',model='rf',
        split_mode='holdout',grouping='independent',independent_rows_confirmed=True,seed=42,
        test_fraction=.2,n_estimators=1,training_order=[])))
    assert review['draft']['status']=='ready',review
    result=modeling.commit(mc,review['operation_ref'],review['review_token'])
    assert result['task']['status']=='succeeded',result
    assert result['run']['n_train']>10000
    assert result['run']['n_train']+result['run']['n_test']==count
    detail=modeling.artifacts_for(mc,result['run']['id']).read(mc,result['run']['id'])
    assert len(detail['split']['train_row_ids'])+len(detail['split']['test_row_ids'])==count
