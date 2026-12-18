"""Real native intake, immutable authority and disposable caches (no algorithms)."""
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4
import os
import subprocess
import sys
import time
import base64

import numpy as np
import pytest
from fastapi.testclient import TestClient

from test_experiment_conversation import application, workspace
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.csv_store.models import Prepare
from spectrumagent.csv_store.store import CsvStore, json_bytes, Bundle, sha
from spectrumagent.tasks import Caller
from spectrumagent.data import DataError
from spectrumagent.storage import guard
from spectrumagent.preprocess import submissions
from test_export_v2 import image

FIXTURES=Path(__file__).parent/'fixtures/csv-v3'


@contextmanager
def denied(code):
    with pytest.raises(DataError) as caught:yield
    assert caught.value.code==code,caught.value.as_dict()


def mount_frozen_csv(app):
    # Only isolated compatibility tests mount the retired services.
    from spectrumagent.csv_preprocessing.service import CsvPreprocessing
    from spectrumagent.csv_preprocessing.api import router as csv_preprocessing_router
    app.state.csv_preprocessing = CsvPreprocessing(app.state.csv_intake)
    app.include_router(csv_preprocessing_router(app.state.csv_preprocessing))
    from spectrumagent.csv_modeling.service_v2 import ModelingService
    from spectrumagent.csv_modeling.api import router as csv_modeling_router
    app.state.csv_modeling = ModelingService(app.state.csv_intake)
    app.include_router(csv_modeling_router(app.state.csv_modeling))
    from spectrumagent.prediction.service import Prediction
    from spectrumagent.prediction.api import router as prediction_router
    app.state.prediction = Prediction(app.state.csv_intake, app.state.csv_modeling)
    app.include_router(prediction_router(app.state.prediction))
    return app


@pytest.fixture
def frozen_csv_env(application, tmp_path):
    return make_csv_env(mount_frozen_csv(application), tmp_path)


@pytest.fixture
def csv_env(application,tmp_path):
    return make_csv_env(application, tmp_path)


def make_csv_env(app, tmp_path):
    paths=app.state.experiments.paths
    with connect_database(paths.database) as db:project=projects.current(db)
    set_project_paths(paths,project,'',str(tmp_path/'chosen'))
    session=app.state.agent_sessions.create(project_id=project)['id']
    caller=Caller(project_id=project,session_id=session,principal='authenticated-desktop-user',channel='native-csv')
    return app,app.state.csv_intake,caller


def mapping(dtype='float64', target='none'):
    return dict(encoding='utf-8-sig',feature_columns=['a','b'],storage_dtype=dtype,precision='preserve',target_column=None if target=='none' else 'y',
        target_kind=target,target_dtype='none' if target=='none' else 'utf8' if target=='classification' else 'integer',target_unit=None,
        sample_column=None,batch_column=None,source_column=None,grouping_basis='unknown',grouping_scope_id=None,
        axis=dict(axis_kind='unknown',feature_count=2,wavelengths=None,wavelength_unit=None,names=None,units=None,
            fingerprint_policy='definition_only',implementation=None,axis_sha256=None),
        values=dict(stage='unknown',quantity='unknown',unit=None,scale=None,offset=None,declaration_source='user',warnings=[]),missing_tokens=[''])


def external(env,tmp_path, *, raw=b'a,b\n1,2\n3,4\n',config=None,ordinary=True):
    _,worker,caller=env
    path=tmp_path/(str(uuid4())+'.csv');path.write_bytes(raw)
    return Prepare(session_id=caller.session_id,client_request_id=str(uuid4()),source=dict(mode='external',path=str(path),source_sha256=sha(raw)),
                   name='CSV authority',mapping=config or mapping(),ordinary_without_complete_batches=ordinary)


def commit(env,body):
    _,worker,caller=env
    review=worker.prepare(caller,body)
    assert review['draft']['status']=='ready',review
    return worker.commit(caller,review['operation_ref'],review['review_token'])


def legacy(env, *, grouped=False):
    _,worker,caller=env
    identifier=str(uuid4());folder=worker.store.legacy_root()/'spectra'/identifier
    guard.mkdir(folder,parents=True)
    X=np.asarray([[1,2],[3,4]],dtype=np.int64)
    with guard.resolve_write(folder/'data.npz',kind='TEST_LEGACY').open('wb') as stream:
        np.savez_compressed(stream,X=X,y=np.asarray(['1','2']),sample_ids=np.asarray(['1','2']),wavelengths_nm=np.asarray([1000.,1010.]))
    record=dict(id=identifier,name='old NPZ',n_samples=2,n_bands=2,has_target=True,sample_grouped=grouped,sample_column='sample' if grouped else None,
        data_relative=f'spectra/{identifier}/data.npz',sha256=sha((folder/'data.npz').read_bytes()),stage='raw_dn',wavelengths_nm=[1000.,1010.],history=[],created_at=submissions.now())
    with connect_database(worker.database) as db:db.execute('INSERT INTO spectral_table VALUES(?,?,?,?,?,?)',(identifier,caller.project_id,caller.session_id,record['name'],submissions.encode(record),record['created_at']))
    return record


def native_body(env,tmp_path,name, *, metadata=None,evidence=None):
    _,worker,caller=env
    raw=(FIXTURES/(name+'.csv')).read_bytes()
    meta=metadata or json.loads((FIXTURES/(name+'.meta.json')).read_text('utf-8'))
    if evidence is None:
        inputs=json.loads((FIXTURES/'synthetic-inputs.json').read_text('utf-8'))
        sources=[]
        for s in meta['sources']:
            sources.append(dict(source_id=s['source_id'],part='part:synthetic_cube',profile='sa-cjson-1',path=None,payload=inputs[s['source_id']]['cube']))
            sources.append(dict(source_id=s['source_id'],part='annotation',profile='sa-cjson-1',path=None,payload=inputs[s['source_id']]['annotation']))
        evidence=dict(batch=json.loads((FIXTURES/(name+'.batch.json')).read_text('utf-8')),
            support=json.loads((FIXTURES/(name+'.support.json')).read_text('utf-8')) if meta['extraction'] else None,
            protocol=json.loads((FIXTURES/'protocol.json').read_text('utf-8')) if meta['protocol_ref'] else None,sources=sources,provenance={})
        if name=='components':
            # Literal companion blob for the N01 authored digest. This is opaque
            # synthetic storage evidence, never a real PCA fit or executable state.
            evidence['states']={'states/pca.bin':dict(profile='bytes',payload=base64.b64encode(b'synthetic frozen pca').decode('ascii'))}
    folder=tmp_path/str(uuid4());folder.mkdir()
    (folder/'data.csv').write_bytes(raw);(folder/'metadata.json').write_bytes(json_bytes(meta));(folder/'evidence.json').write_bytes(json_bytes(evidence))
    return Prepare(session_id=caller.session_id,client_request_id=str(uuid4()),source=dict(mode='canonical',path=str(folder/'data.csv'),source_sha256=sha(raw),metadata_path=str(folder/'metadata.json'),evidence_path=str(folder/'evidence.json')),
        name=name,mapping=None,ordinary_without_complete_batches=True)


@pytest.mark.parametrize('case',json.loads((FIXTURES/'manifest.json').read_text('utf-8'))['cases'],ids=lambda c:c['name'])
def test_all_shared_csv_oracles_with_real_local_parent_bindings(image,tmp_path,case):
    app,cube,version,*_=image;paths=app.state.experiments.paths
    with connect_database(paths.database) as db:project=projects.current(db)
    set_project_paths(paths,project,'',str(tmp_path/'chosen'))
    sid=app.state.agent_sessions.create(project_id=project)['id']
    env=(app,app.state.csv_intake,Caller(project_id=project,session_id=sid,principal='authenticated-desktop-user',channel='native-csv'))
    _,worker,caller=env
    name=case['name'];meta=json.loads((FIXTURES/case['metadata']).read_text('utf-8'))
    if meta['parents']:
        if name=='components':
            from spectrumagent.annotation.export import export_annotation
            result=export_annotation(app.state.annotation_sessions,cube,'csv',annotation_version_id=version)
            raw=(Path(result['directory'])/'meta.json').read_bytes();v2=json.loads(raw)
            first=commit(env,native_body(env,tmp_path,'uint64'))['dataset'];actual=worker.store.read(first['id'])
            meta['parents']=[dict(kind='data_model_v2',schema_version=2,project_id=project,artifact_id=v2['identity']['artifact_id'],snapshot_id=v2['identity']['snapshot_id'],
                data_fingerprint=v2['identity']['data_fingerprint'],content_sha256=sha(raw)),
                dict(kind='data_model_v3',schema_version=3,project_id=project,artifact_id=first['id'],snapshot_id=first['snapshot_id'],data_fingerprint=first['data_fingerprint'],content_sha256=first['metadata_sha256'])]
        else:
            old=legacy(env)
            meta['parents']=[dict(kind='legacy_dataset',schema_version=None,project_id=project,artifact_id=old['id'],snapshot_id=None,data_fingerprint=None,content_sha256=old['sha256'])]
        meta['identity']['project_id']=project
        from spectrumagent.contracts.schema_v3 import dataset_fingerprint
        meta['identity']['data_fingerprint']=dataset_fingerprint(meta)
    body=native_body(env,tmp_path,name,metadata=meta)
    record=commit(env,body)['dataset'];dataset=worker.store.read(record['id'])
    expected=json.loads((FIXTURES/case['expected']).read_text('utf-8'))
    from test_contract_v3 import assert_number,independent_number
    for actual,expected_row in zip(dataset.table.X,expected['X']):
        for a,e in zip(actual,expected_row):assert_number(a,independent_number(e,dataset.metadata.matrix.storage_dtype))
    assert len(dataset.table.row_info)==len(expected['row_info'])
    for actual,expected_row in zip(dataset.table.row_info,expected['row_info']):
        for key,value in expected_row.items():
            if key=='y' and value is not None and dataset.metadata.targets.dtype!='utf8':value=independent_number(value,'int64' if dataset.metadata.targets.dtype=='integer' else 'float64')
            assert actual[key]==value
    assert worker.store.download(record['id'],'data.csv')==(FIXTURES/case['csv']).read_bytes()
    reopened=CsvStore(paths).read(record['id'])
    assert reopened.metadata==dataset.metadata and reopened.X.dtype==dataset.X.dtype


@pytest.mark.parametrize('filename',['data.csv','metadata.json','evidence.json'])
def test_changed_authority_rejected_even_with_populated_cache(csv_env,tmp_path,filename):
    _,worker,_=csv_env
    record=commit(csv_env,external(csv_env,tmp_path))['dataset']
    worker.store.read(record['id'])
    path=worker.store.root()/'spectra'/record['id']/filename
    original=path.read_bytes();guard.resolve_write(path,kind='TEST_TAMPER').write_bytes(original+b' ')
    with denied('CSV_AUTHORITY_CHANGED'):worker.store.read(record['id'])


@pytest.mark.parametrize('failure',['missing','bytes','version','layout'])
def test_cache_is_disposable_and_bound(csv_env,tmp_path,failure):
    _,worker,_=csv_env
    record=commit(csv_env,external(csv_env,tmp_path))['dataset'];loaded=worker.store.read(record['id'])
    root=worker.store.root();folder=root/'cache/csv-v3'/record['id']
    if failure=='missing':guard.unlink(folder/'arrays.npz')
    elif failure=='bytes':guard.resolve_write(folder/'arrays.npz',kind='TEST_CACHE').write_bytes(b'bad')
    else:
        manifest=json.loads((folder/'manifest.json').read_text('utf-8'))
        if failure=='version':manifest['binding']['format']='old-cache'
        else:
            with guard.resolve_write(folder/'arrays.npz',kind='TEST_CACHE').open('wb') as stream:np.savez_compressed(stream,WRONG=np.zeros((1,1)))
            manifest['npz_sha256']=sha((folder/'arrays.npz').read_bytes())
        guard.resolve_write(folder/'manifest.json',kind='TEST_CACHE').write_bytes(json_bytes(manifest))
    before={p.name:sha(p.read_bytes()) for p in (root/'spectra'/record['id']).iterdir()}
    result=worker.store.read(record['id']);assert result.cache_status=='rebuilt'
    np.testing.assert_array_equal(result.X,loaded.X)
    assert before=={p.name:sha(p.read_bytes()) for p in (root/'spectra'/record['id']).iterdir()}


def test_legacy_readonly_explicit_save_as_and_original_record_bytes(csv_env,tmp_path):
    app,worker,caller=csv_env;old=legacy(csv_env);root=worker.store.root()
    raw=(root/old['data_relative']).read_bytes()
    with connect_database(worker.database) as db:old_doc=db.execute('SELECT document FROM spectral_table WHERE id=?',(old['id'],)).fetchone()[0]
    config=mapping('int64','regression');config['feature_columns']=['a','b'];config['target_column']='target'
    body=Prepare(session_id=caller.session_id,client_request_id=str(uuid4()),source=dict(mode='legacy',path=None,legacy_id=old['id'],source_sha256=old['sha256']),name='explicit save as',mapping=config,ordinary_without_complete_batches=True)
    record=commit(csv_env,body)['dataset'];dataset=worker.store.read(record['id'])
    assert dataset.metadata.parents[0].kind=='legacy_dataset' and dataset.metadata.parents[0].content_sha256==old['sha256']
    assert dataset.metadata.rows.sample_ids==[None,None] and dataset.metadata.rows.batch_ids==[None,None]
    assert dataset.table.X==((1,2),(3,4)) and dataset.table.y==(1,2)
    assert (root/old['data_relative']).read_bytes()==raw and worker.store.download(old['id'],'data.npz')==raw
    with connect_database(worker.database) as db:assert db.execute('SELECT document FROM spectral_table WHERE id=?',(old['id'],)).fetchone()[0]==old_doc
    from spectrumagent.api.spectral_tables import Transform,Train,Predict
    with denied('CSV_STAGE_NOT_ADAPTED'):app.state.spectral_tables.preprocess(Transform(session_id=caller.session_id,table_id=record['id'],steps=[{'op':'snv'}]))
    with denied('CSV_STAGE_NOT_ADAPTED'):app.state.spectral_tables.train(Train(session_id=caller.session_id,table_id=record['id'],task='regression',model='rf',test_fraction=.2,seed=1))
    with denied('CSV_LEGACY_READONLY'):app.state.spectral_tables._load(old['id'])


def launch(env,reference,token,mode,target, *, point='-',gate='-',ready='-'):
    _,worker,caller=env
    command=[sys.executable,str(Path(__file__).parent/'fixtures/csv_primary_process.py'),str(worker.paths.root),caller.project_id,caller.session_id,
             reference,token or '-',mode,str(target),point,str(gate),str(ready)]
    child=subprocess.Popen(command,env={**os.environ,'PYTHONUTF8':'1'},stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    return child,command


def wait(child,code=0):
    output=child.communicate(timeout=75)[0].decode('utf-8',errors='replace')
    assert child.returncode==code,output


def test_actual_process_concurrent_production_admission_and_publication(csv_env,tmp_path):
    _,worker,caller=csv_env
    review=worker.prepare(caller,external(csv_env,tmp_path))
    gate=tmp_path/'gate';ready=[tmp_path/f'ready-{i}' for i in range(2)];targets=[tmp_path/f'process-{i}.json' for i in range(2)]
    children=[launch(csv_env,review['operation_ref'],review['review_token'],'commit',targets[i],gate=gate,ready=ready[i]) for i in range(2)]
    try:
        deadline=time.monotonic()+50
        while not all(p.exists() for p in ready):
            assert time.monotonic()<deadline and all(p.poll() is None for p,_ in children)
            time.sleep(.02)
        assert len({r.read_text() for r in ready})==2
        gate.write_text('go')
        for child,_ in children:wait(child)
    finally:
        for child,_ in children:
            if child.poll() is None:child.kill();child.wait()
    values=[json.loads(p.read_text('utf-8')) for p in targets]
    task=values[0]['value']['task']['task_id']
    assert all(v['value']['task']['task_id']==task for v in values)
    assert len({v['pid'] for v in values})==2 and all(v['pid']!=os.getpid() for v in values)
    actual_source_root=Path(__file__).resolve().parents[1]/'src-python'
    assert all(Path(v['source']).resolve().is_relative_to(actual_source_root) for v in values)
    result=worker.query(caller,review['operation_ref'])
    assert result['task']['status']=='succeeded'
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM csv_publication').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==1
        assert db.execute("SELECT COUNT(*) FROM business_operation_event WHERE operation_id=? AND stage='claimed'",(task,)).fetchone()[0]==1
    assert [p.name for p in (worker.store.root()/'spectra').iterdir() if p.name!='.staging']==[task]
    (tmp_path/'process-proof.json').write_bytes(json_bytes(dict(commands=[c for _,c in children],pids=[p.pid for p,_ in children],task_id=task,
        one_claim=True,one_registry_row=True,one_publication=True,final=result)))


@pytest.mark.parametrize('point',[
    'before_admit_commit','after_admit','after_claim','after_start','after_publication_plan','during_data.csv','after_data.csv',
    'after_metadata.json','before_directory_publish','after_directory_publish','after_registry_commit','after_result_record','after_terminal'])
def test_actual_exit_windows_recovery_and_explicit_monotone_resume(csv_env,tmp_path,point):
    _,worker,caller=csv_env
    review=worker.prepare(caller,external(csv_env,tmp_path))
    child,command=launch(csv_env,review['operation_ref'],review['review_token'],'commit',tmp_path/'lost.json',point=point)
    wait(child,73)
    if point=='before_admit_commit':
        with denied('TASK_NOT_FOUND'):worker.query(caller,review['operation_ref'])
        result=worker.commit(caller,review['operation_ref'],review['review_token'])
        assert result['task']['status']=='succeeded'
        (tmp_path/'process-proof.json').write_bytes(json_bytes(dict(point=point,command=command,crashed_pid=child.pid,exit_code=73,
            no_task_before_retry=True,final=result)))
        return
    before=worker.query(caller,review['operation_ref']);task=before['task']['task_id']
    target=tmp_path/'recovery.json'
    recovering,recovery_command=launch(csv_env,review['operation_ref'],None,'reconcile',target)
    wait(recovering)
    recovered=json.loads(target.read_text('utf-8'))
    assert recovered['pid']!=child.pid and recovered['value']['task_id']==task
    if point=='after_start':
        assert recovered['value']['status']=='needs_reconciliation'
        with denied('CSV_PUBLICATION_UNCERTAIN'):worker.resume(caller,review['operation_ref'])
        with connect_database(worker.database) as db:assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==0
        (tmp_path/'process-proof.json').write_bytes(json_bytes(dict(point=point,command=command,crashed_pid=child.pid,exit_code=73,
            recovery_command=recovery_command,recovery_pid=recovered['pid'],task_id=task,before=before,recovered=recovered['value'],
            resume_refused='CSV_PUBLICATION_UNCERTAIN',registry_rows=0)))
        return
    # No partial bundle enters the registry; complete directories may be finalized.
    if point in ('after_publication_plan','during_data.csv','after_data.csv','after_metadata.json','before_directory_publish'):
        assert recovered['value']['status']=='needs_reconciliation'
        with connect_database(worker.database) as db:assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==0
    result=worker.resume(caller,review['operation_ref'])
    assert result['task']['status']=='succeeded' and result['task']['task_id']==task and result['dataset']['id']==task
    assert worker.commit(caller,review['operation_ref'],review['review_token'])['dataset']['id']==task
    loaded=worker.store.read(task)
    assert loaded.table.X==((1.0,2.0),(3.0,4.0))
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM csv_publication').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==1
    (tmp_path/'process-proof.json').write_bytes(json_bytes(dict(point=point,command=command,crashed_pid=child.pid,exit_code=73,
        recovery_command=recovery_command,recovery_pid=recovered['pid'],task_id=task,before=before,recovered=recovered['value'],final=result)))


def test_http_real_user_import_retry_read_download_and_scope(csv_env,tmp_path):
    app,worker,caller=csv_env;body=external(csv_env,tmp_path)
    with TestClient(app) as client:
        url='/api/v1/agent/spectral-tables'
        assert client.post(url+'/import',json=body.model_dump(mode='json')).status_code==401
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        response=client.post(url+'/import',json=body.model_dump(mode='json'))
        assert response.status_code==200,response.text
        result=response.json();dataset=result['dataset']
        assert client.post(url+'/import',json=body.model_dump(mode='json')).json()['dataset']['id']==dataset['id']
        random_retry=body.model_dump(mode='json');random_retry['client_request_id']=str(uuid4())
        assert client.post(url+'/import',json=random_retry).json()['dataset']['id']==dataset['id']
        changed=body.model_dump(mode='json');changed['name']='different intent'
        assert client.post(url+'/import',json=changed).json()['error']=='CSV_OPERATION_CONFLICT'
        read=client.post(url+'/read',json={'table_id':dataset['id']})
        assert read.status_code==200 and read.json()['metadata']['schema_version']==3
        for filename in ['data.csv','metadata.json','evidence.json','original.csv']:
            downloaded=client.get(url+f"/{dataset['id']}/files/{filename}")
            assert downloaded.status_code==200 and sha(downloaded.content)==downloaded.headers['X-Content-SHA256']
            assert downloaded.content==worker.store.download(dataset['id'],filename)
        assert client.get(url+f"/{dataset['id']}/files/nope.npz").status_code==400
        other=projects.Projects(worker.database).create('other',output_root=str(tmp_path/'other'))['id']
        projects.Projects(worker.database).select(other)
        assert client.post(url+'/read',json={'table_id':dataset['id']}).status_code==404
        assert client.get(url+f"/{dataset['id']}/files/data.csv").status_code==404
        projects.Projects(worker.database).select(caller.project_id)


def test_review_revision_input_and_authority_not_model_claims(csv_env,tmp_path):
    _,worker,caller=csv_env;body=external(csv_env,tmp_path)
    review=worker.prepare(caller,body)
    with denied('CSV_REVIEW_STALE'):worker.commit(caller,review['operation_ref'],'fake-token')
    from spectrumagent.clarification.schema import Change,Patch,Scope
    document=worker.drafts.active(caller.project_id,caller.session_id)
    worker.drafts.update(document.scope,document.revision,changes=Patch(scope=document.scope,expected_revision=document.revision,
        changes=[Change(field='name',action='set',value='explicit changed name')]),evidence='explicit revised user answer')
    with denied('TASK_DRAFT_STALE'):worker.commit(caller,review['operation_ref'],review['review_token'])
    latest=worker.review(caller,review['operation_ref'])
    Path(body.source.path).write_bytes(b'a,b\n99,100\n')  # simulate external editor, not an application write
    with denied('CSV_SOURCE_CHANGED'):worker.commit(caller,latest['operation_ref'],latest['review_token'])
    with connect_database(worker.database) as db:assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==0


def test_parent_actual_carrier_and_child_cache_are_not_substitutes(csv_env,tmp_path):
    _,worker,_=csv_env
    old=legacy(csv_env)
    meta=json.loads((FIXTURES/'legacy-parent.meta.json').read_text('utf-8'))
    meta['identity']['project_id']=csv_env[2].project_id
    for parent in meta['parents']:parent['project_id']=csv_env[2].project_id
    meta['parents']=[dict(kind='legacy_dataset',schema_version=None,project_id=csv_env[2].project_id,artifact_id=old['id'],snapshot_id=None,data_fingerprint=None,content_sha256=old['sha256'])]
    from spectrumagent.contracts.schema_v3 import dataset_fingerprint
    meta['identity']['data_fingerprint']=dataset_fingerprint(meta)
    record=commit(csv_env,native_body(csv_env,tmp_path,'legacy-parent',metadata=meta))['dataset']
    worker.store.read(record['id'])
    path=worker.store.root()/old['data_relative'];guard.resolve_write(path,kind='TEST_TAMPER').write_bytes(path.read_bytes()+b'changed')
    with denied('CSV_PARENT_CHANGED'):worker.store.read(record['id'])


def test_source_path_escape_and_unavailable_output_are_rejected(csv_env,tmp_path):
    _,worker,caller=csv_env;old=legacy(csv_env)
    with connect_database(worker.database) as db:
        corrupt=dict(old,data_relative='../escape.npz')
        db.execute('UPDATE spectral_table SET document=? WHERE id=?',(submissions.encode(corrupt),old['id']))
    with denied('INVALID_EXPORT_REF'):worker.store.legacy(old['id'])
    storage=guard.for_database(worker.database);original=storage.project_outputs[caller.project_id]
    storage.project_outputs[caller.project_id]=tmp_path/'missing-output'
    try:
        with denied('ACTION_OUTPUT_UNAVAILABLE'):worker.store.root()
    finally:storage.project_outputs[caller.project_id]=original


def test_large_integer_external_never_passes_through_float(csv_env,tmp_path):
    record=commit(csv_env,external(csv_env,tmp_path,raw=b'a,b\n9007199254740993,18446744073709551615\n',config=mapping('uint64')))['dataset']
    loaded=csv_env[1].store.read(record['id'])
    assert loaded.table.X==((9007199254740993,18446744073709551615),) and loaded.X.dtype==np.uint64
    with pytest.raises(DataError,match='浮点中转'):
        commit(csv_env,external(csv_env,tmp_path,raw=b'a,b\n9007199254740993,2\n'))


def test_real_csv_provider_natural_answer_is_pending_until_native_accept(csv_env,tmp_path):
    app,worker,caller=csv_env
    review=worker.prepare(caller,external(csv_env,tmp_path,ordinary=None))
    from test_experiment_conversation import machine_for,ScriptedModel,tool
    model=ScriptedModel(tool('draft.propose',{'changes':[dict(field='ordinary_without_complete_batches',action='set',value=True)]}))
    draft = worker.drafts.active(caller.project_id, caller.session_id)
    text = f'草稿 {draft.scope.draft_id} 修订 {draft.revision}：暂按普通数据保存，保留未知批次。'
    events=list(machine_for(app,caller.session_id,model).message(content=text))
    assert events[-1][0]=='clarify'
    current=worker.review(caller,review['operation_ref'])
    assert current['draft']['status']=='pending_review' and current['review_token'] is None
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
        assert db.execute('SELECT authorized_sha256 FROM csv_user_operation WHERE reference=?',(review['operation_ref'],)).fetchone()[0] is None
    with denied('CSV_REVIEW_STALE'):worker.accept_answer(caller,review['operation_ref'],review['draft_token'])
    accepted=worker.accept_answer(caller,current['operation_ref'],current['draft_token'])
    assert accepted['draft']['status']=='ready'
    with connect_database(worker.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
    result=worker.commit(caller,accepted['operation_ref'],accepted['review_token'])
    assert result['task']['status']=='succeeded'


def test_native_cancel_is_scoped_revision_bound_and_keeps_history(csv_env,tmp_path):
    _,worker,caller=csv_env
    review=worker.prepare(caller,external(csv_env,tmp_path,ordinary=None))
    cancelled=worker.cancel_draft(caller,review['operation_ref'],review['draft_token'])
    assert cancelled['draft']['status']=='cancelled'
    assert worker.drafts.active(caller.project_id,caller.session_id) is None
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM csv_user_operation').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0


def test_local_canonical_copy_gets_real_parent_not_identity_alias(csv_env,tmp_path):
    _,worker,caller=csv_env
    first=commit(csv_env,external(csv_env,tmp_path))['dataset']
    folder=worker.store.root()/'spectra'/first['id']
    body=Prepare(session_id=caller.session_id,client_request_id=str(uuid4()),source=dict(mode='canonical',path=str(folder/'data.csv'),source_sha256=first['sha256'],metadata_path=str(folder/'metadata.json'),evidence_path=str(folder/'evidence.json')),
        name='explicit native copy',mapping=None,ordinary_without_complete_batches=True)
    second=commit(csv_env,body)['dataset'];doc=worker.store.read(second['id']).metadata
    assert second['id']!=first['id'] and doc.creation=='derived'
    assert len(doc.parents)==1 and doc.parents[0].artifact_id==first['id'] and doc.parents[0].content_sha256==first['metadata_sha256']
    assert worker.store.download(second['id'],'data.csv')==worker.store.download(first['id'],'data.csv')


def test_never_configured_legacy_location_and_explicit_project_move(application,tmp_path):
    app=application;worker=app.state.csv_intake
    with connect_database(worker.database) as db:project=projects.current(db)
    sid=app.state.agent_sessions.create(project_id=project)['id']
    caller=Caller(project_id=project,session_id=sid,principal='authenticated-desktop-user',channel='native-csv')
    old=legacy((app,worker,caller));original=worker.paths.root/old['data_relative'];raw=original.read_bytes()
    assert worker.store.download(old['id'],'data.npz')==raw
    with denied('ACTION_OUTPUT_UNAVAILABLE'):worker.store.root()
    set_project_paths(worker.paths,project,'',str(tmp_path/'explicit-location'))
    assert worker.store.download(old['id'],'data.npz')==raw and original.read_bytes()==raw
    with connect_database(worker.database) as db:assert json.loads(db.execute('SELECT document FROM spectral_table WHERE id=?',(old['id'],)).fetchone()[0])==old


def test_csv_migration_restart_and_current_authority_binding(csv_env,tmp_path):
    app,worker,caller=csv_env
    record=commit(csv_env,external(csv_env,tmp_path))['dataset']
    original_root=worker.store.root()
    hashes={p.name:sha(p.read_bytes()) for p in (original_root/'spectra'/record['id']).iterdir()}
    set_project_paths(worker.paths,caller.project_id,'',str(tmp_path/'moved'))
    target=worker.store.root()
    assert target!=original_root
    assert hashes=={p.name:sha(p.read_bytes()) for p in (target/'spectra'/record['id']).iterdir()}
    assert hashes=={p.name:sha(p.read_bytes()) for p in (original_root/'spectra'/record['id']).iterdir()}
    fresh=CsvStore(worker.paths).read(record['id'])
    assert fresh.record==record and fresh.table.X==((1.0,2.0),(3.0,4.0))
    target_json=tmp_path/'restart-read.json'
    with connect_database(worker.database) as db:reference=db.execute('SELECT execution_ref FROM business_operation_intent WHERE operation_id=?',(record['id'],)).fetchone()[0]
    child,command=launch(csv_env,reference,None,'query',target_json);wait(child)
    result=json.loads(target_json.read_text('utf-8'))
    assert result['pid']!=os.getpid() and result['value']['dataset']==record


def test_native_external_roundtrip_cache_download_and_real_grant(csv_env,tmp_path):
    app,worker,caller=csv_env
    body=external(csv_env,tmp_path)
    original=Path(body.source.path).read_bytes()
    result=commit(csv_env,body)
    assert result['task']['status']=='succeeded'
    dataset=worker.store.read(result['dataset']['id'])
    assert dataset.table.X==((1.0,2.0),(3.0,4.0))
    assert dataset.metadata.rows.sample_ids==[None,None] and dataset.metadata.rows.batch_ids==[None,None]
    assert dataset.metadata.batch_declaration.ordinary_without_complete_batches_confirmed is True
    assert dataset.cache_status=='rebuilt' and worker.store.read(dataset.record['id']).cache_status=='hit'
    assert Path(body.source.path).read_bytes()==original
    raw=worker.store.download(dataset.record['id'],'data.csv')
    from spectrumagent.contracts.csv_v3 import decode_csv
    assert decode_csv(raw,dataset.metadata).X==dataset.table.X
    assert worker.store.download(dataset.record['id'],'original.csv')==original
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM csv_publication').fetchone()[0]==1
        assert db.execute('SELECT source FROM (SELECT json_extract(authorization_json,\'$.source\') source FROM csv_user_operation)').fetchone()[0]=='native_csv_user_action'


def test_missing_batch_is_n02_draft_not_automatic_grant(csv_env,tmp_path):
    _,worker,caller=csv_env
    body=external(csv_env,tmp_path,ordinary=None)
    review=worker.prepare(caller,body)
    assert review['draft']['status']=='needs_input' and review['review_token'] is None
    assert review['draft']['missing_count']==1
    with connect_database(worker.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
    body.ordinary_without_complete_batches=True
    review=worker.prepare(caller,body)
    assert worker.commit(caller,review['operation_ref'],review['review_token'])['task']['status']=='succeeded'


def test_external_missing_nonfinite_targets_and_explicit_float32(csv_env,tmp_path):
    _,worker,_=csv_env
    config=mapping('float32','classification');config['precision']='float32_lossy'
    config.update(sample_column='sample',batch_column='batch')
    body=external(csv_env,tmp_path,raw=b'a,b,y,sample,batch\n0.1,NaN,cat,physical-A,batch-A\nInf,-Inf,,physical-B,\n',config=config)
    record=commit(csv_env,body)['dataset'];loaded=worker.store.read(record['id'])
    assert loaded.X.dtype==np.float32 and loaded.table.X[0][0]==float(np.float32(0.1))
    assert np.isnan(loaded.table.X[0][1]) and loaded.table.X[1]==(float('inf'),-float('inf'))
    assert loaded.metadata.matrix.precision=='float32_lossy'
    assert loaded.metadata.targets.missing_count==1 and loaded.table.y==('cat',None)
    assert loaded.metadata.rows.sample_ids==['physical-A','physical-B']
    assert loaded.metadata.rows.batch_ids==['batch-A',None]
    assert loaded.metadata.missing.row_missing_counts==[1,0]
    assert loaded.metadata.missing.column_missing_counts==[0,1] and loaded.metadata.missing.infinity_count==2


def test_canonical_claim_evidence_and_frozen_state_content_are_checked(csv_env,tmp_path):
    _,worker,_=csv_env
    body=native_body(csv_env,tmp_path,'stride')
    evidence=json.loads(Path(body.source.evidence_path).read_text('utf-8'))
    evidence['batch']['batch_ids'][0]='invented-batch'
    Path(body.source.evidence_path).write_bytes(json_bytes(evidence))
    with pytest.raises((DataError,ValueError)):commit(csv_env,body)
    # Frozen state content is checked independently of the metadata schema.
    meta=json.loads((FIXTURES/'components.meta.json').read_text('utf-8'))
    evidence=dict(batch=json.loads((FIXTURES/'components.batch.json').read_text('utf-8')),support=None,
        protocol=json.loads((FIXTURES/'protocol.json').read_text('utf-8')),sources=[],provenance={},
        states={'states/pca.bin':dict(profile='bytes',payload=base64.b64encode(b'wrong state').decode('ascii'))})
    meta['identity']['project_id']=csv_env[2].project_id
    for parent in meta['parents']:parent['project_id']=csv_env[2].project_id
    from spectrumagent.contracts.schema_v3 import dataset_fingerprint
    meta['identity']['data_fingerprint']=dataset_fingerprint(meta)
    with denied('CSV_STATE_EVIDENCE_INVALID'):
        worker.store.validate(Bundle((FIXTURES/'components.csv').read_bytes(),json_bytes(meta),json_bytes(evidence)))


def test_download_rechecks_returned_bytes_after_authority_read(csv_env,tmp_path,monkeypatch):
    _,worker,_=csv_env
    record=commit(csv_env,external(csv_env,tmp_path))['dataset']
    original_read=worker.store.read
    def edited_after_read(*args,**kwargs):
        result=original_read(*args,**kwargs)
        path=worker.store.root()/record['data_relative']
        guard.resolve_write(path,kind='TEST_TAMPER').write_bytes(path.read_bytes()+b' ')
        return result
    monkeypatch.setattr(worker.store,'read',edited_after_read)
    with denied('CSV_AUTHORITY_CHANGED'):worker.store.download(record['id'],'data.csv')


def test_explicit_um_axis_and_infinity_never_becomes_nan(csv_env,tmp_path):
    _,worker,_=csv_env
    config=mapping();config['axis'].update(axis_kind='wavelength',wavelengths=[1.0,1.1],wavelength_unit='um')
    body=external(csv_env,tmp_path,raw=b'a,b\nInf,-Inf\n',config=config)
    record=commit(csv_env,body)['dataset'];loaded=worker.store.read(record['id'])
    assert loaded.metadata.axis.wavelengths==[1.0,1.1] and loaded.metadata.axis.wavelength_unit=='um'
    assert record['wavelengths_nm']==[]  # compatibility projection never mislabels um as nm
    assert loaded.metadata.missing.infinity_count==2 and loaded.metadata.missing.row_missing_counts==[0]
    from spectrumagent.csv_store.convert import number
    assert number('Inf','float64',['Inf'])==float('inf')
    from spectrumagent.csv_store.models import Mapping
    with pytest.raises(ValueError,match='not a NaN'):Mapping.model_validate(dict(config,missing_tokens=['Inf']))


def test_verified_metadata_cannot_self_certify_a_foreign_batch_claim(csv_env,tmp_path):
    _,worker,_=csv_env
    from spectrumagent.contracts.schema_v2 import fingerprint
    from spectrumagent.contracts.schema_v3 import dataset_fingerprint
    meta=json.loads((FIXTURES/'uint64.meta.json').read_text('utf-8'))
    batch=json.loads((FIXTURES/'uint64.batch.json').read_text('utf-8'))
    batch['declaration_source']='verified_metadata'
    meta['batch_declaration'].update(declaration_source='verified_metadata',evidence_sha256=fingerprint(batch))
    meta['identity']['data_fingerprint']=dataset_fingerprint(meta)
    evidence=dict(batch=batch,support=None,protocol=None,sources=[],provenance={})
    with denied('CSV_DECLARATION_UNTRUSTED'):commit(csv_env,native_body(csv_env,tmp_path,'uint64',metadata=meta,evidence=evidence))
    with connect_database(worker.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0


def test_existing_plan_does_not_authorize_a_forged_context_or_extra_file(csv_env,tmp_path):
    _,worker,caller=csv_env
    result=commit(csv_env,external(csv_env,tmp_path));task=result['task']['task_id']
    with connect_database(worker.database) as db:record=worker.protocol._record(db,caller,task)
    intent,_=worker.protocol._fixed(record);context=worker.protocol._context(record,intent)
    folder=worker.store.root()/'spectra'/task
    plan=worker.store.plan(task);bundle=worker.store._bundle(folder,plan)
    fake=deepcopy(context);fake['intent']['parameters']['name']='forged'
    with denied('CSV_DATASET_INVALID'):worker.store.publish(fake,bundle,'forged')
    guard.resolve_write(folder/'unregistered.npz',kind='TEST_TAMPER').write_bytes(b'extra')
    with denied('CSV_AUTHORITY_CHANGED'):worker.store.read(task)


def test_preview_hash_is_for_the_same_bytes_that_were_parsed(csv_env,tmp_path,monkeypatch):
    app,_,_=csv_env;body=external(csv_env,tmp_path);path=Path(body.source.path);original=path.read_bytes()
    import spectrumagent.csv_store.convert as conversion
    real=conversion.external_rows
    def changed_after_parse(raw,encoding):
        value=real(raw,encoding);path.write_bytes(b'a,b\n99,100\n');return value
    monkeypatch.setattr(conversion,'external_rows',changed_after_parse)
    from spectrumagent.api.spectral_tables import Inspect
    preview=app.state.spectral_tables.inspect(Inspect(path=str(path)))
    assert preview['preview'][0]==['1','2'] and preview['sha256']==sha(original) and preview['sha256']!=sha(path.read_bytes())


def test_native_import_returns_original_receipt_if_task_finishes_during_prepare(csv_env,tmp_path,monkeypatch):
    app,worker,caller=csv_env;body=external(csv_env,tmp_path)
    prepare=worker.prepare
    def completed_during_prepare(*args,**kwargs):
        review=prepare(*args,**kwargs)
        worker.commit(caller,review['operation_ref'],review['review_token'])
        return prepare(*args,**kwargs)  # actual completed production response
    monkeypatch.setattr(worker,'prepare',completed_during_prepare)
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        result=client.post('/api/v1/agent/spectral-tables/import',json=body.model_dump(mode='json'))
        assert result.status_code==200,result.text
        assert result.json()['task']['status']=='succeeded'
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM csv_publication').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM spectral_table').fetchone()[0]==1


def test_native_shared_nonfinite_and_uint64(csv_env,tmp_path):
    _,worker,caller=csv_env
    for name in ['nonfinite','uint64','class-missing']:
        path=FIXTURES/(name+'.csv');meta=FIXTURES/(name+'.meta.json')
        ev=tmp_path/(name+'.evidence.json')
        ev.write_bytes(json_bytes(dict(batch=json.loads((FIXTURES/(name+'.batch.json')).read_text('utf-8')),support=None,protocol=None,sources=[],provenance={})))
        body=Prepare(session_id=caller.session_id,client_request_id=str(uuid4()),source=dict(mode='canonical',path=str(path),source_sha256=sha(path.read_bytes()),metadata_path=str(meta),evidence_path=str(ev)),
                     name=name,mapping=None,ordinary_without_complete_batches=True)
        result=commit(csv_env,body)
        dataset=worker.store.read(result['dataset']['id'])
        expected=json.loads((FIXTURES/(name+'.expected.json')).read_text('utf-8'))
        from test_contract_v3 import assert_number, independent_number
        for row,values in zip(dataset.table.X,expected['X']):
            for actual,value in zip(row,values):assert_number(actual,independent_number(value,dataset.metadata.matrix.storage_dtype))
        assert worker.store.download(dataset.record['id'],'data.csv')==path.read_bytes()
