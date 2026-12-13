"""Unlabelled image geometry oracle, independent of extraction's numerical code."""
from pathlib import Path
from uuid import uuid4
from io import BytesIO
from zipfile import ZipFile
import json
import joblib
import numpy as np
import pytest
from spectral.io import envi
from test_csv_primary_store import frozen_csv_env as csv_env,application,workspace
from test_spectral_extraction import document,region
from spectrumagent.annotation.labels import LabelStore,SimpleLabelRequest
from spectrumagent.csv_store.store import json_bytes
from spectrumagent.prediction import inputs
from spectrumagent.tasks import Caller


def image_training(app,caller,tmp_path,method,task='classification'):
    labels=LabelStore(app.state.extraction.database)
    codes=[labels.add(SimpleLabelRequest(project_id=caller.project_id,name='material-'+str(i),color_hex='#112233'))['code'] for i in range(2)]
    selected=[];raws=[];rng=np.random.default_rng(192)
    for i in range(6):
        X=rng.uniform(1,30,(7,8,5));X[:,4:,:]+=np.array([10,1,20,-1,15])
        raw=tmp_path/'source';raw.mkdir(exist_ok=True);path=raw/f'train-{i}.hdr'
        envi.save_image(str(path),X,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010,1020,1030,1040],'wavelength units':'nm','reflectance scale factor':100})
        cube=str(app.state.dataset_registry.import_path(str(path),raw=True).datasets[0].id)
        doc=document(cube,X.shape,[region('r-0001','add',[[r,0,4] for r in range(7)]),region('r-0002','add',[[r,4,4] for r in range(7)],1)])
        for j,c in enumerate(codes):doc['classes'][j]['code']=c
        version=app.state.annotation_sessions.import_external(cube,doc)['id'];selected.append(dict(cube_id=cube,annotation_version_id=version));raws.append(X)
    params=dict(target_kind=task,grouping_basis='source',grouping_scope_id='synthetic-images')
    if method=='stride':params['step']=2
    if method=='specified_pixels':params['coordinates']=[dict(source_id=s['cube_id'],row=3,col=c) for s in selected for c in (1,5)]
    if method=='eroded_mean':params.update(radius=1,minimum_retained_pixels=1,quality_filter=dict(mode='disabled'))
    if task=='regression':
        params.update(target_unit='unitless',regression_targets={s['cube_id']+':'+r:float(i+j*10) for i,s in enumerate(selected) for j,r in enumerate(('r-0001','r-0002'))})
    ec=caller.model_copy(update={'channel':'native-extraction'});service=app.state.extraction
    r=service.prepare(ec,dict(session_id=caller.session_id,client_request_id=str(uuid4()),inputs=selected,method=method,name='image spectra',parameters=params,ordinary_without_complete_batches=True))
    assert r['review_token'],r
    data=service.commit(ec,r['operation_ref'],r['review_token'])['dataset']
    mc=caller.model_copy(update={'channel':'native-csv-modeling'});m=app.state.csv_modeling
    r=m.prepare(mc,dict(configuration_version=2,session_id=caller.session_id,client_request_id=str(uuid4()),table_id=data['id'],name=method,
        parameters=dict(task=task,model='svm',C=1.0,split_mode='holdout',grouping='source',seed=42,test_fraction=.33,training_order=['standard_scale','pca'],t1_pca_n_components=2)))
    assert r['review_token'],r
    done=m.commit(mc,r['operation_ref'],r['review_token']);assert done['task']['status']=='succeeded',done
    return done['run']['id']


@pytest.mark.parametrize('method',['specified_pixels','stride','region_center','region_mean','region_median','eroded_mean'])
def test_unlabelled_envi_matches_independent_csv_features(csv_env,tmp_path,method):
    app,_,caller=csv_env;mid=image_training(app,caller,tmp_path,method)
    service=app.state.prediction;caller=caller.model_copy(update={'channel':'native-prediction'})
    # No annotation, target, physical sample, or batch for this new scene.
    X=np.random.default_rng(27).uniform(5,50,(7,8,5))
    new=tmp_path/'new-source';new.mkdir();path=new/'new.hdr';envi.save_image(str(path),X,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010,1020,1030,1040],'wavelength units':'nm','reflectance scale factor':100})
    geometry=dict(protocol='prediction-regions/1',images=[dict(header_path=str(path),shape=[7,8],regions=[
        dict(region_id='left',op='add',geometry=dict(type='rle',rows=[[r,0,4] for r in range(7)])),
        dict(region_id='right',op='add',geometry=dict(type='rle',rows=[[r,4,4] for r in range(7)]))])])
    geometry_path=tmp_path/'regions.json';geometry_path.write_bytes(json_bytes(geometry))
    body=dict(session_id=caller.session_id,client_request_id=str(uuid4()),model_id=mid,name='unlabelled ENVI',source=dict(kind='envi',paths=[str(path)],regions_path=str(geometry_path)))
    r=service.prepare(caller,body);assert r['review_token'],r
    done=service.commit(caller,r['operation_ref'],r['review_token']);assert done['task']['status']=='succeeded',done
    if method=='specified_pixels':expected=X.reshape(-1,5)
    elif method=='stride':expected=X[::2,::2].reshape(-1,5)
    elif method=='region_center':expected=X[3,[1,5],:]
    elif method=='region_mean':expected=np.stack([X[:,:4].reshape(-1,5).mean(0),X[:,4:].reshape(-1,5).mean(0)])
    elif method=='region_median':expected=np.stack([np.median(X[:,:4].reshape(-1,5),axis=0),np.median(X[:,4:].reshape(-1,5),axis=0)])
    else:expected=np.stack([X[1:6,1:3].reshape(-1,5).mean(0),X[1:6,5:7].reshape(-1,5).mean(0)])
    with service.models.locked(caller,mid) as loaded:
        images=[]
        raw=inputs.capture(__import__('spectrumagent.prediction.models',fromlist=['Source']).Source.model_validate(body['source']),service.store)
        chunks=list(inputs.image_batches(raw,{},loaded.descriptor,tmp_path,lambda:None,images))
        actual=np.concatenate([a[0] for a in chunks]);np.testing.assert_allclose(actual,expected,rtol=1e-14,atol=1e-14)
        prediction,scores=loaded.predict(expected,'raw')
        for state in images:
            if state['owner'] is not None:state['owner']._mmap.close()
    folder=service.artifacts.folder(service.artifacts.context(caller,done['task']['task_id']))
    import csv
    with (folder/'predictions.csv').open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f))
    assert [r['prediction'] for r in rows]==prediction.tolist()
    np.testing.assert_allclose([[float(row['score_'+str(i)]) for i in range(scores.shape[1])] for row in rows],scores,rtol=1e-12,atol=1e-12)
    assert all(not r['sample_id'] and not r['batch_id'] for r in rows)
    record=done['prediction']['record'];assert record['images'][0]['scale_factor_applied'] is False
    assert record['metrics'] is None and record['display_mapping']
    with ZipFile(folder/'maps.zip') as z:
        with np.load(BytesIO(z.read('image-0.npz')),allow_pickle=False) as a:
            assert a['values'].shape==(7,8);assert np.array_equal(a['valid'],np.isfinite(a['values']))
    assert set(p.name for p in folder.iterdir())=={'result.json','predictions.csv','maps.zip','report.html'}


def test_geometry_order_erase_uncertain_polygon_and_eroded_empty(tmp_path):
    doc=dict(regions=[dict(region_id='fully-erased',op='add',geometry=dict(type='rle',rows=[[0,0,4]])),
        dict(region_id='a',op='add',geometry=dict(type='polygon',points=[[0,0],[0,4],[3,4],[3,0]])),
        dict(region_id='b',op='add',geometry=dict(type='rle',rows=[[1,1,2]])),
        dict(region_id='c',op='erase',geometry=dict(type='rle',rows=[[1,2,1]])),
        dict(region_id='d',op='uncertain',geometry=dict(type='rle',rows=[[0,0,1]]))])
    owner,index=inputs.owner_map(doc,(3,4),tmp_path/'owner.bin')
    assert index==['fully-erased','a','b']
    np.testing.assert_array_equal(owner,[[-1,1,1,1],[1,2,-1,1],[1,1,1,1]])
    owner._mmap.close()


def test_region_regression_outputs_continuous_map_without_truth(csv_env,tmp_path):
    app,_,caller=csv_env;mid=image_training(app,caller,tmp_path,'region_mean',task='regression')
    caller=caller.model_copy(update={'channel':'native-prediction'});worker=app.state.prediction
    folder=tmp_path/'regression-source';folder.mkdir();path=folder/'new.hdr'
    X=np.random.default_rng(1).uniform(1,30,(3,4,5))
    envi.save_image(str(path),X,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010,1020,1030,1040],'wavelength units':'nm'})
    geometry=tmp_path/'regression-regions.json';geometry.write_bytes(json_bytes(dict(protocol='prediction-regions/1',images=[dict(header_path=str(path),shape=[3,4],regions=[
        dict(region_id='new-object',op='add',geometry=dict(type='rle',rows=[[r,0,4] for r in range(3)]))])])) )
    r=worker.prepare(caller,dict(session_id=caller.session_id,client_request_id=str(uuid4()),model_id=mid,name='continuous result',source=dict(kind='envi',paths=[str(path)],regions_path=str(geometry))))
    assert r['review_token'],r
    done=worker.commit(caller,r['operation_ref'],r['review_token']);record=done['prediction']['record']
    assert record['task']=='regression' and record['metrics'] is None and record['display_mapping']==[]
    assert record['visuals'][0]['scale']['unit']=='unitless'
    with worker.models.locked(caller,mid) as loaded:expected,_=loaded.predict(X.reshape(-1,5).mean(0)[None,:],'raw')
    assert float(done['prediction']['preview'][0]['prediction'])==pytest.approx(expected[0],abs=1e-12)
