"""Independent numbers and actual CSV/N02/native-task/publication boundaries."""
from copy import deepcopy
from dataclasses import replace
from math import sqrt
from pathlib import Path
from uuid import uuid4
import base64,csv,io,json
import numpy as np
import pytest
from fastapi.testclient import TestClient
from backend.database import connect_database
from spectrumagent.contracts import schema_v3 as v3
from spectrumagent.contracts.versions import parse_data_document
from spectrumagent.contracts.csv_v3 import decode_csv,number_text
from spectrumagent.csv_store.convert import external_bundle
from spectrumagent.csv_store.models import Mapping
from spectrumagent.csv_store.store import Dataset,json_value,json_bytes,sha
from spectrumagent.csv_preprocessing.engine import build,compile_plan
from spectrumagent.csv_preprocessing.models import MODELS,Prepare,key
from spectrumagent.csv_preprocessing.service import content
from spectrumagent.data import DataError
from spectrumagent.tasks import Caller
from test_csv_primary_store import frozen_csv_env as csv_env,mount_frozen_csv,application,workspace,mapping,external,commit,native_body,legacy
from test_experiment_conversation import ScriptedModel,tool

def config(X,axis=None,unit='nm',dtype='float64',stage='unknown'):
    m=mapping(dtype);b=len(X[0]);m['feature_columns']=[f'v{i}' for i in range(b)]
    m['axis'].update(feature_count=b)
    if axis is not None:m['axis'].update(axis_kind='wavelength',wavelengths=list(map(float,axis)),wavelength_unit=unit)
    if stage=='reflectance':m['values'].update(stage='reflectance',quantity='reflectance')
    stream=io.StringIO(newline='');writer=csv.writer(stream);writer.writerow(m['feature_columns'])
    for row in X:writer.writerow([number_text(int(v) if dtype.startswith(('int','uint')) else float(v),dtype) for v in row])
    return m,stream.getvalue().encode('utf-8')

def memory(X,axis=None,**kwargs):
    m,raw=config(X,axis,**kwargs);bundle=external_bundle(raw,Mapping.model_validate(m),project='project',artifact='input',source_id='source',ordinary=True)
    doc=parse_data_document(bundle.metadata);table=decode_csv(bundle.csv,doc)
    return Dataset(dict(id='input',metadata_sha256=sha(bundle.metadata),sha256=sha(bundle.csv)),doc,table,np.asarray(table.X,dtype=doc.matrix.storage_dtype),'disabled',json_value(bundle.evidence))

def parameters(steps,precision='float64'):
    p=dict(order=[s['op'] for s in steps],precision=precision)
    for i,s in enumerate(steps):
        p.update({key(i,s['op'],k):f.get_default() for k,f in MODELS[s['op']].model_fields.items() if k not in ('op','source') and not f.is_required()})
        p.update({key(i,s['op'],k):v for k,v in s.get('params',{}).items()})
    return p

@pytest.mark.parametrize('X,steps,expected,stage',[
    ([[1,2,3]],[dict(op='snv')],[[-1,0,1]],'unknown'),
    ([[3,4]],[dict(op='l2')],[[.6,.8]],'unknown'),
    ([[1,4,9,16,25]],[dict(op='savgol',params=dict(window=5,polyorder=2,derivative=0,delta_nm=10.))],[[1,4,9,16,25]],'unknown'),
    ([[1,4,9,16,25]],[dict(op='savgol',params=dict(window=5,polyorder=2,derivative=1,delta_nm=10.))],[[.2,.4,.6,.8,1.]],'unknown'),
    ([[1,4,9,16,25]],[dict(op='savgol',params=dict(window=5,polyorder=2,derivative=2,delta_nm=10.))],[[.02]*5],'unknown'),
    ([[1,.1,.01]],[dict(op='absorbance')],[[0,1,2]],'reflectance'),
    ([[2,1,2]],[dict(op='continuum',params=dict(method='endpoints'))],[[1,.5,1]],'unknown'),
    ([[1,3,2,4,1]],[dict(op='continuum',params=dict(method='convex_hull'))],[[1,1,4/7,1,1]],'unknown'),
])
def test_existing_nonfitted_kernels_against_hand_calculation(X,steps,expected,stage):
    data=memory(X,[1000+10*i for i in range(len(X[0]))],stage=stage)
    result=build(data,parameters(steps),'project','output');meta=parse_data_document(result.metadata);out=decode_csv(result.csv,meta)
    np.testing.assert_allclose(out.X,expected,atol=2e-13,rtol=1e-12)
    assert meta.rows==data.metadata.rows and meta.targets==data.metadata.targets and meta.spatial==data.metadata.spatial
    assert meta.processing.steps[-1].fit_state=='not_required' and meta.fitting==data.metadata.fitting
    assert meta.processing.steps[-1].operation.adapter=='csv.preprocess.'+steps[-1]['op']

@pytest.mark.parametrize('unit',['um','µm','μm'])
def test_crop_keeps_uint64_and_um_axis_without_float_transfer(unit):
    data=memory([[2**63+1,2**64-1,7]],[1.,1.01,1.02],dtype='uint64',unit=unit)
    result=build(data,parameters([dict(op='crop',params=dict(range=[1000.,1010.]))]),'project','output')
    meta=parse_data_document(result.metadata);table=decode_csv(result.csv,meta)
    assert table.X==((2**63+1,2**64-1),) and meta.matrix.storage_dtype=='uint64' and meta.matrix.precision=='preserve'
    assert meta.axis.wavelengths==[1.,1.01] and meta.axis.wavelength_unit==unit
    assert meta.processing.steps[-1].params['source']==[1000.,1010.,1020.]
    with pytest.raises(DataError,match='float64'):build(data,parameters([dict(op='l2')]),'project','other')
    lossy=build(data,parameters([dict(op='l2')],precision='float32_lossy'),'project','lossy')
    assert parse_data_document(lossy.metadata).matrix.precision=='float32_lossy'

def test_catalog_and_closed_request_do_not_open_fitted_or_forged_axis_paths():
    from spectrumagent.operator_catalog import describe,identity
    from pydantic import ValidationError
    assert describe('csv.preprocess','pca')['implemented'] is False
    assert describe('spectral_tables.preprocess','snv')['capabilities']['execute']['available'] is False
    row=describe('csv.preprocess','crop',dict(range=[1000.,1010.]),context=dict(axis_kind='component'))
    assert row['capabilities']['execute']['applicable'] is False and 'source' not in row['params_schema']['properties']
    assert describe('csv.preprocess','snv',context=dict(has_nan=True))['capabilities']['execute']['applicable'] is False
    assert describe('csv.preprocess','savgol',dict(delta_nm='bad'),context=dict(axis_values=[1000.,1010.]))['capabilities']['execute']['applicable'] is False
    from spectrumagent.agent.tools.interactive import operator_summary
    from types import SimpleNamespace
    summary=operator_summary(None,SimpleNamespace(adapter='csv.preprocess',op=None))
    assert summary['count']==9 and summary['operator_1_fit_scope']=='per_spectrum_or_fixed_parameters'
    with pytest.raises(KeyError):identity('savgol',1,dict(derivative=True),adapter='csv.preprocess')
    with pytest.raises(ValidationError):Prepare(session_id='session',client_request_id='request',table_id='table',name='name',
        steps=[dict(op='crop',params=dict(range=[1000.,1010.],source=[1000.,1010.]))])
    with pytest.raises(ValidationError):Prepare(session_id='session',client_request_id='request',table_id='table',name='name',steps=[dict(op='pca')])

def test_resample_no_extrapolation_nonfinite_statistics_and_step_specific_rejection():
    data=memory([[1.,3.,5.],[float('nan'),float('inf'),2.]],[1000,1010,1020])
    cropped=build(data,parameters([dict(op='crop',params=dict(range=[1000.,1010.]))]),'project','cropped')
    crop_meta=parse_data_document(cropped.metadata)
    np.testing.assert_allclose(decode_csv(cropped.csv,crop_meta).X,[[1,3],[np.nan,np.inf]],equal_nan=True)
    assert crop_meta.missing.infinity_count==1 and crop_meta.missing.row_missing_counts==[0,1]
    steps=[dict(op='resample',params=dict(target=[990.,1000.,1005.,1010.,1020.,1030.],method='linear'))]
    result=build(data,parameters(steps),'project','out');meta=parse_data_document(result.metadata);X=np.asarray(decode_csv(result.csv,meta).X)
    np.testing.assert_allclose(X[0],[np.nan,1,2,3,5,np.nan],equal_nan=True)
    assert meta.missing.infinity_count==1 and meta.missing.row_missing_counts==[2,4]
    assert meta.axis.wavelengths==[990.,1000.,1005.,1010.,1020.,1030.]
    spline=build(data,parameters([dict(op='resample',params=dict(target=[1000.,1005.,1020.],method='spline'))]),'project','spline')
    np.testing.assert_allclose(decode_csv(spline.csv,parse_data_document(spline.metadata)).X,[[1,2,5],[np.nan]*3],equal_nan=True)
    with pytest.raises(DataError) as caught:build(data,parameters(steps+[dict(op='snv')]),'project','bad')
    assert caught.value.code=='CSV_PREPROCESS_NONFINITE'

@pytest.mark.parametrize('steps,axis,code',[
    ([dict(op='crop',params=dict(range=[1000.,1020.]))],None,'CSV_PREPROCESS_AXIS'),
    ([dict(op='absorbance')],[1000,1010,1020],'CSV_PREPROCESS_REFLECTANCE'),
    ([dict(op='savgol',params=dict(window=3,polyorder=1,derivative=1,delta_nm=1.))],[1000,1010,1020],'CSV_PREPROCESS_SG'),
    ([dict(op='savgol',params=dict(window=3,polyorder=1,derivative=1,delta_nm=10.))],[1000,1010,1030],'CSV_PREPROCESS_SG'),
    ([dict(op='resample',params=dict(target=[1020.,1000.],method='linear'))],[1000,1010,1020],'CSV_PREPROCESS_PARAMETERS'),
    ([dict(op='resample',params=dict(target=[-1.,1000.],method='linear'))],[1000,1010,1020],'CSV_PREPROCESS_AXIS'),
])
def test_actual_prerequisites_are_not_missing_parameter_questions(steps,axis,code):
    with pytest.raises(DataError) as caught:compile_plan(memory([[1,2,3]],axis).metadata,parameters(steps))
    assert caught.value.code==code

def stage(csv_env):
    app,intake,c=csv_env
    return app,app.state.csv_preprocessing,c.model_copy(update=dict(channel='native-csv-preprocessing'))

def seed(csv_env,tmp_path):
    m,raw=config([[1,3,5,7,9],[2,4,6,8,10]],[1000,1010,1020,1030,1040])
    m.update(target_column='label',target_kind='classification',target_dtype='utf8',sample_column='sample',batch_column='batch',grouping_basis='sample',grouping_scope_id='physical-group')
    raw=b'v0,v1,v2,v3,v4,label,sample,batch\n1,3,5,7,9,A,sample-a,batch-a\n2,4,6,8,10,,sample-b,\n'
    return commit(csv_env,external(csv_env,tmp_path,raw=raw,config=m))['dataset']

def request(c,record,steps,**kwargs):return Prepare(session_id=c.session_id,client_request_id=str(uuid4()),table_id=record['id'],name='processed',steps=steps,**kwargs)

def test_real_ordered_http_publish_read_download_restart_and_idempotence(csv_env,tmp_path):
    record=seed(csv_env,tmp_path);app,s,c=stage(csv_env);original=s.store.read(record['id'],cache=False)
    before={n:s.store.download(record['id'],n) for n in ('data.csv','metadata.json','evidence.json','original.csv')}
    steps=[dict(op='crop',params=dict(range=[1010.,1030.])),dict(op='savgol',params=dict(window=3,polyorder=1,derivative=0,delta_nm=10.)),
        dict(op='resample',params=dict(target=[1010.,1015.,1020.,1025.,1030.],method='linear')),dict(op='l2')]
    body=request(c,record,steps);calls=[];s.fault=lambda p:calls.append(p) if p=='after_computation' else None
    with TestClient(app) as client:
        url='/api/v1/agent/csv-preprocessing';assert client.post(url+'/execute',json=body.model_dump(mode='json')).status_code==401
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        r=client.post(url+'/execute',json=body.model_dump(mode='json'));assert r.status_code==200,r.text
        result=r.json();assert result['task']['status']=='succeeded'
        assert client.post(url+'/execute',json=body.model_dump(mode='json')).json()['task']['task_id']==result['task']['task_id']
        retry=body.model_copy(update=dict(client_request_id=str(uuid4())))
        assert client.post(url+'/execute',json=retry.model_dump(mode='json')).json()['task']['task_id']==result['task']['task_id']
        assert calls==['after_computation']
        out=s.store.read(result['dataset']['id'],cache=False);meta=out.metadata
        np.testing.assert_allclose(out.X,[[3/sqrt(135),4/sqrt(135),5/sqrt(135),6/sqrt(135),7/sqrt(135)],
            [4/sqrt(190),5/sqrt(190),6/sqrt(190),7/sqrt(190),8/sqrt(190)]],rtol=1e-12,atol=1e-14)
        assert meta.rows==original.metadata.rows and meta.spatial==original.metadata.spatial and meta.targets==original.metadata.targets
        assert out.table.y==('A',None) and meta.targets.missing_count==1 and meta.rows.batch_ids==['batch-a',None]
        assert meta.axis.wavelengths==[1010.,1015.,1020.,1025.,1030.] and meta.axis.axis_sha256!=original.metadata.axis.axis_sha256
        assert meta.parents[0].artifact_id==record['id'] and meta.parents[0].content_sha256==record['metadata_sha256']
        assert [p.operation.adapter for p in meta.processing.steps]==['csv.preprocess.'+s['op'] for s in steps]
        for name in ('data.csv','metadata.json'):
            dl=client.get('/api/v1/agent/spectral-tables/'+out.record['id']+'/files/'+name)
            assert dl.status_code==200 and dl.content==s.store.download(out.record['id'],name)
        assert client.post('/api/v1/agent/spectral-tables/read',json=dict(table_id=out.record['id'])).status_code==200
        assert client.post('/api/v1/agent/spectral-tables/preprocess',json=dict(table_id=out.record['id'],session_id=c.session_id,steps=[])).status_code!=200
    assert before=={n:s.store.download(record['id'],n) for n in before}
    from spectrumagent.app import create_app
    restarted=mount_frozen_csv(create_app(s.paths,app.state.testing_identity))
    assert restarted.state.csv_preprocessing.query(c,result['operation_ref'])['task']['task_id']==result['task']['task_id']
    assert restarted.state.csv_preprocessing.current(c)['current']['task']['task_id']==result['task']['task_id']
    np.testing.assert_array_equal(restarted.state.csv_intake.store.read(out.record['id'],cache=False).X,out.X)

def test_n02_missing_answer_step_edit_stale_review_and_reprocess_intent(csv_env,tmp_path):
    record=seed(csv_env,tmp_path);app,s,c=stage(csv_env)
    review=s.prepare(c,request(c,record,[dict(op='savgol')]))
    assert review['draft']['status']=='needs_input' and review['review_token'] is None
    assert set(i['field'] for i in review['draft']['issues'])=={'s0_savgol_window','s0_savgol_polyorder','s0_savgol_derivative','s0_savgol_delta_nm'}
    d=review['draft'];old=deepcopy(d)
    changes=dict(s0_savgol_window=3,s0_savgol_polyorder=1,s0_savgol_derivative=1,s0_savgol_delta_nm=10.)
    model=ScriptedModel(tool('draft.propose',dict(changes=[dict(field=k,action='set',value=v) for k,v in changes.items()])))
    app.state.agent_llm_factory=lambda sid:model
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        message=client.post('/api/v1/agent/sessions/'+c.session_id+'/messages',json=dict(content=f"草稿 {d['draft_id']} 修订 {d['revision']}：窗口3、阶数1，做一阶导数，波长间隔10nm。"))
        assert message.status_code==200 and 'event: error' not in message.text,message.text
        assert len(model.requests)==1
    pending=s.review(c,review['operation_ref']);assert pending['review_token'] is None
    ready=s.accept_answer(c,pending['operation_ref'],pending['draft_token']);assert ready['draft']['status']=='ready'
    with pytest.raises(DataError):s.commit(c,ready['operation_ref'],review['draft_token'])
    document=s.drafts.load(s.drafts.active(c.project_id,c.session_id).scope)
    s._patch(document,dict(s0_savgol_delta_nm=1.),source='user',evidence='explicit changed step')
    with pytest.raises(DataError) as stale:s.commit(c,ready['operation_ref'],ready['review_token'])
    assert stale.value.code=='TASK_DRAFT_STALE'
    current=s.drafts.active(c.project_id,c.session_id)
    s._patch(current,dict(s0_savgol_delta_nm=10.),source='user',evidence='corrected explicit interval')
    current=s.drafts.active(c.project_id,c.session_id)
    s._patch(current,dict(order=['l2']),source='user',evidence='explicit ordered plan replacement')
    ready=s.review(c,ready['operation_ref'])
    snapshot=s.protocol.preview(c,ready['draft']['draft_id'],ready['draft']['revision'])['intent']
    assert snapshot['parameters']['order']==['l2'] and not any(k.startswith('s0_savgol_') for k in snapshot['parameters'])
    result=s.commit(c,ready['operation_ref'],ready['review_token'])
    assert s.store.read(result['dataset']['id'],cache=False).metadata.processing.steps[-1].operation.adapter=='csv.preprocess.l2'
    again=s.prepare(c,request(c,result['dataset'],[dict(op='l2')]))
    assert any(i['field']=='reprocess_confirmed' for i in again['draft']['issues']) and again['review_token'] is None

def test_input_pinned_from_calculation_through_publication(csv_env,tmp_path):
    record=seed(csv_env,tmp_path);_,s,c=stage(csv_env)
    path=s.store.root()/'spectra'/record['id']/'data.csv';before=path.read_bytes();blocked=[]
    def fault(point):
        if point=='after_computation':
            with pytest.raises(OSError):path.write_bytes(b'changed')
            blocked.append(True)
    s.fault=fault;r=s.prepare(c,request(c,record,[dict(op='l2')]))
    assert s.commit(c,r['operation_ref'],r['review_token'])['task']['status']=='succeeded'
    assert blocked==[True] and path.read_bytes()==before

@pytest.mark.parametrize('invalid_order',[False,True])
def test_native_suggestion_acceptance_keeps_invalid_dependency_as_field_issue(csv_env,tmp_path,invalid_order):
    record=seed(csv_env,tmp_path);_,s,c=stage(csv_env)
    review=s.prepare(c,request(c,record,[dict(op='snv')]))
    document=s.drafts.active(c.project_id,c.session_id)
    from spectrumagent.clarification.schema import Change,Proposal
    changes=[Change(field='s0_snv_ddof',action='suggest',value=0)]
    if invalid_order:changes.append(Change(field='order',action='set',value=7))
    s.drafts.update(document.scope,document.revision,propose=Proposal(changes=changes,utterance='model proposal, not authorization'))
    pending=s.review(c,review['operation_ref']);assert pending['review_token'] is None
    value=s.accept_answer(c,review['operation_ref'],pending['draft_token'],adopt_suggestions=True)
    if invalid_order:
        assert value['draft']['status']=='invalid' and any(i['field']=='order' and i['category']=='invalid' for i in value['draft']['issues'])
    else:
        assert value['draft']['status']=='ready'
        p=s.drafts.active(c.project_id,c.session_id).parameters['s0_snv_ddof']
        assert p.value==0 and p.source=='user_accepted_default'
    with connect_database(s.database) as db:assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==1

@pytest.mark.parametrize('point,terminal',[('after_computation',False),('after_publication',True)])
def test_new_compute_publish_boundary_never_recomputes_on_reconcile(csv_env,tmp_path,point,terminal,monkeypatch):
    record=seed(csv_env,tmp_path);app,s,c=stage(csv_env);calls=[]
    review=s.prepare(c,request(c,record,[dict(op='l2')]))
    def fault(p):
        if p==point:calls.append(p);raise RuntimeError('counted boundary interruption')
    s.fault=fault
    with pytest.raises(RuntimeError):s.commit(c,review['operation_ref'],review['review_token'])
    state=s.query(c,review['operation_ref']);assert state['task']['status']=='needs_reconciliation'
    # Reconciliation must first refuse to take over a live process, even if
    # its output is already registered. Then simulate a restart of that owner.
    assert s.resume(c,review['operation_ref'])['task']['status']=='needs_reconciliation'
    from spectrumagent import execution_owner
    monkeypatch.setattr(execution_owner,'may_be_active',lambda owner: owner!=s.protocol.executor)
    reconciled=s.resume(c,review['operation_ref'])
    assert reconciled['task']['task_id']==state['task']['task_id'] and calls==[point]
    assert reconciled['task']['status']==('succeeded' if terminal else 'needs_reconciliation')
    app.state.agent_llm_factory=lambda sid:ScriptedModel()
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        r=client.post('/api/v1/agent/sessions/'+c.session_id+'/messages',json=dict(content='再试一次'))
        assert '不会重新计算' in r.text and calls==[point]

def test_changed_actual_input_scope_and_legacy_rejected(csv_env,tmp_path):
    record=seed(csv_env,tmp_path);app,s,c=stage(csv_env);review=s.prepare(c,request(c,record,[dict(op='l2')]))
    file=s.store.root()/'spectra'/record['id']/'data.csv';original=file.read_bytes();file.write_bytes(original.replace(b'1.0',b'2.0',1))
    with pytest.raises(DataError):s.commit(c,review['operation_ref'],review['review_token'])
    with connect_database(s.database) as db:assert db.execute("SELECT COUNT(*) FROM business_operation_intent WHERE execution_ref=?",(review['operation_ref'],)).fetchone()[0]==0
    other=app.state.agent_sessions.create(project_id=c.project_id)['id']
    with pytest.raises(DataError):s.review(c.model_copy(update=dict(session_id=other)),review['operation_ref'])
    old=legacy(csv_env)
    with pytest.raises(DataError) as caught:s.prepare(c,request(c,old,[dict(op='l2')]))
    assert caught.value.code=='CSV_LEGACY_READONLY'

def test_shared_extraction_and_frozen_or_unknown_history_not_erased(csv_env,tmp_path):
    record=commit(csv_env,native_body(csv_env,tmp_path,'means'))['dataset'];_,s,c=stage(csv_env)
    original=s.store.read(record['id'],cache=False)
    r=s.prepare(c,request(c,record,[dict(op='l2')]))
    out=s.store.read(s.commit(c,r['operation_ref'],r['review_token'])['dataset']['id'],cache=False)
    assert out.metadata.sources==original.metadata.sources and out.metadata.support==original.metadata.support
    assert out.metadata.extraction==original.metadata.extraction and out.evidence['support']==original.evidence['support']
    from test_csv_primary_store import FIXTURES
    historical=json.loads((FIXTURES/'components.meta.json').read_bytes())
    historical['identity']['project_id']=c.project_id
    historical['parents']=[dict(kind='data_model_v3',schema_version=3,project_id=c.project_id,artifact_id=record['id'],
        snapshot_id=record['snapshot_id'],data_fingerprint=record['data_fingerprint'],content_sha256=record['metadata_sha256'])]
    historical['identity']['data_fingerprint']=v3.dataset_fingerprint(historical)
    imported=commit(csv_env,native_body(csv_env,tmp_path,'components',metadata=historical))['dataset']
    data=s.store.read(imported['id'],cache=False);meta=data.metadata
    frozen=b'synthetic frozen pca'
    assert meta.processing.steps[0].fitted_state_sha256==sha(frozen)
    review=s.prepare(c,request(c,imported,[dict(op='l2')],reprocess_confirmed=True))
    processed=s.commit(c,review['operation_ref'],review['review_token'])
    inherited=s.store.read(processed['dataset']['id'],cache=False);child=inherited.metadata
    assert child.fitting==meta.fitting and child.processing.steps[:-1]==meta.processing.steps
    assert inherited.evidence['states']==data.evidence['states']=={'states/pca.bin':dict(profile='bytes',payload=base64.b64encode(frozen).decode('ascii'))}
    plain=memory([[1,2,3]],[1000,1010,1020])
    unknown=plain.metadata.model_dump(mode='json');unknown['processing'].update(path='unknown',state='unknown',transform_fingerprint=None)
    unknown['fitting']=dict(scope='unknown',split_id=None,fold_id=None,training_fingerprint=None,state_refs=[])
    unknown['identity']['data_fingerprint']=v3.dataset_fingerprint(unknown)
    old=v3.DataModelV3.model_validate(unknown)
    result=build(replace(plain,metadata=old),parameters([dict(op='l2')]),old.identity.project_id,'out')
    child=parse_data_document(result.metadata)
    assert child.processing.state=='unknown' and child.processing.transform_fingerprint is None and child.fitting.scope=='unknown'
