from pathlib import Path
import joblib
import numpy as np
import pytest

from hashlib import sha256
from uuid import uuid4
from test_csv_primary_store import application, csv_env
from test_experiment_study import until
from test_experiment_inference import wait
from spectrumagent.experiments import csv_training
from spectrumagent.experiments.inference import InferenceConfig
from spectrumagent.agent.tools.experiments import CsvImportDraft, DraftUpdate

from test_experiments import config_for, workspace
from spectrumagent.experiments.schema import ExperimentConfig


def _submit_confirmed_inference(dialogue, owner, model_id, path, spec):
    from spectrumagent.agent.tools.inference import InferenceUpdate
    inf = dialogue.inference
    row = inf.read(owner)
    if row and (row['run_id'] or not row['active']):
        inf.restart(owner)
    inf.capture(owner, f'"{path}"')
    row = inf.read(owner)
    ref = next(key for key, value in row['sources'].items() if value == str(path))
    ref_key = 'path_refs' if spec['kind'] == 'csv' else 'source_refs'
    inf.update(owner, InferenceUpdate(
        expected_revision=row['revision'], reset=True, model_id=model_id,
        input={**spec, ref_key: [ref]},
    ))
    turn = str(uuid4())
    view = inf.presented(owner, turn)
    assert view['can_run'], view
    return inf.confirm_action(owner, str(uuid4()), revision=inf.read(owner)['revision'], review_token=turn)['inference_run_id']


@pytest.mark.filterwarnings("error:Glyph .* missing from font")
@pytest.mark.parametrize('kind,model,method', [
    ('npz',dict(kind='plsr',n_components=2,scale=False,max_iter=1000),'plsr_vip'),
    ('mat',dict(kind='svr',kernel='linear',C=1),'svr_linear_weight'),
    ('npz',dict(kind='svr',kernel='rbf',C=1),None),
    ('mat',dict(kind='rfr',n_estimators=10),'rfr_importance'),
])
def test_regression_archive(tmp_path, csv_env, kind, model, method):
    from scipy.io import savemat
    body=config_for(tmp_path)
    body.update(task_type='regression',classes={},additional_metrics=[],model=model,
                preprocessing=[dict(op='band_select',method='vip',top_k=5)])
    rng=np.random.default_rng(16)
    for role,n in [('train',36),('test',18)]:
        path=tmp_path/f'{role}.{kind}'
        X=rng.normal(size=(n,9))
        y=X[:,3]+X[:,4]*.3
        data=dict(X=X,y=y,wavelengths_nm=np.array(body['wavelengths_nm']))
        if kind=='mat':
            savemat(path,data)
        else:
            np.savez(path,**data)
        body[role].update(paths=[str(path)])
    cfg=ExperimentConfig.model_validate(body)
    service=csv_env[0].state.experiments
    result=service.run(cfg)
    folder=service.folder(result['experiment_id'])
    loaded=joblib.load(service.artifact(result['experiment_id'],'model.joblib'))
    pred=loaded.predict(X,cfg.wavelengths_nm)
    np.testing.assert_allclose(pred,np.load(folder/'test_predictions.npz')['prediction'])
    score=result['metrics']['test']
    assert score['rmse']==pytest.approx(np.mean((pred-y)**2)**.5)
    assert score['rpd']==pytest.approx(np.std(y)/score['rmse'])
    dialogue=csv_env[0].state.agent_tools.experiment_dialogue
    inf=dialogue.inference.service
    mid=result['experiment_id']
    owner=csv_env[2].session_id
    from types import SimpleNamespace
    from spectrumagent.data import DataError
    with pytest.raises(DataError,match='整图染色'):
        inf.inspect(InferenceConfig.model_construct(model_id=mid,input=SimpleNamespace(kind='envi')))
    req=InferenceConfig(model_id=mid,input=dict(kind='npz',paths=[str(path)],spectra_key='X',
        wavelengths_key='wavelengths_nm',input_stage='spectra',neighborhood=1,evaluation_unit='spectrum'))
    with pytest.raises(DataError,match='请先审阅推理方案'):
        inf.submit(owner,req,inf.inspect(req))
    run=_submit_confirmed_inference(dialogue,owner,mid,path,dict(kind='npz',spectra_key='X',
        wavelengths_key='wavelengths_nm',input_stage='spectra',neighborhood=1,evaluation_unit='spectrum'))
    assert wait(inf,mid,run)['status']=='succeeded'
    np.testing.assert_allclose(np.load(inf.folder(mid,run)/'0.npz')['prediction'],pred)
    assert score['bias']==pytest.approx(np.mean(pred-y))
    assert (result.get('wavelength_importance') or {}).get('method')==method
    for name in ['regression_scatter.png','regression_residuals.png','report.html']:
        assert (folder/name).stat().st_size>100

EGG = Path('D:/data1022/egg/spectra and reference parameters.csv')


@pytest.mark.skipif(not EGG.exists(),reason='local egg reference table')
def test_egg(csv_env,tmp_path):
    digest=sha256(EGG.read_bytes()).digest()
    try:
        run_egg(csv_env,tmp_path)
    finally:
        assert sha256(EGG.read_bytes()).digest()==digest


def run_egg(csv_env,tmp_path):
    app,_,caller=csv_env
    owner=caller.session_id
    d=app.state.agent_tools.experiment_dialogue
    service=app.state.experiments
    d.capture(owner,f'"{EGG}"',pairing=True)
    spec=CsvImportDraft(source_ref='S1',target_col_ref='C2',target_kind='regression',target_unit='g',
                        sample_col_ref='C1',wavelength_unit='nm',values_stage='reflectance',
                        ordinary_without_complete_batches=True)
    d.csv_import.inspect(owner,spec,draft=True)
    card=d.csv_import.read(owner,'S1')['card']
    assert card['ready'],card['blocking_reasons_json']
    table=d.csv_import.confirm(owner,card['operation_ref'],card['review_token'])['table_id']
    profile=d.data_profiles.run(owner,'project_csv',table)
    summary=d.data_profiles.summary(owner,profile['profile_id'])
    assert summary['target_distribution']['n']>10 and not summary['distances']
    csv_training.prepare_from_csv(d,service.paths,owner,table)
    csv_training.split_csv(d,service.paths,owner,test_fraction=.2)
    record=d._read(owner)
    from spectrumagent.agent.experiment_context import draft_metadata
    assert draft_metadata(d,owner)['task_type']=='regression'
    assert record['document']['target_name']=='Mass (g)'
    assert record['document']['csv_selection']['group_kind']=='confirmed_sample'
    d.update(owner,DraftUpdate(expected_revision=record['revision'],preprocessing=[
        dict(op='band_aggregate',mode='count',target_bands=30),dict(op='snv')]))
    profile=d.data_profiles.run(owner,'active_draft')
    summary=d.data_profiles.summary(owner,profile['profile_id'])
    assert summary['target_distribution']['n']>10 and not summary['distances']
    assert summary['preprocessing_comparison']['metrics']=={}
    turn=str(uuid4())
    _,preview=d.study.prepare_structured(owner,turn,dict(folds=3,profiles=['raw'],normalizations=['none'],
        center=False,include_current_preprocessing=True,components_min=1,components_max=3,
        model_kinds=['plsr','svr','rfr'],rf_n_estimators=[10],svm_kernels=['linear'],svm_c=[1.]),structured=True)
    sid=d.study.submit_action(owner,str(uuid4()),preview['study_preview_id'])['study_id']
    status=until(d.study,owner,sid)
    assert status['status']=='succeeded',status
    ranks=d.study.result(owner,sid)
    rows=[r for r in ranks['candidates'] if 'rank' in r]
    assert {r['model_kind'] for r in rows}=={'plsr','svr','rfr'},ranks['candidates']
    assert [r['cv_rmse'] for r in rows]==sorted(r['cv_rmse'] for r in rows)
    assert ranks['one_se_threshold']==pytest.approx(rows[0]['cv_rmse']+rows[0]['cv_rmse_sd']/np.sqrt(3))
    pick=next(r for r in rows if r['model_kind']=='plsr' and len(r['preprocessing'])==2)
    d.study.adopt(owner,sid,pick['id'])
    cfg=d._config(d._read(owner))
    result=service.run(cfg)
    print('Egg',sha256(EGG.read_bytes()).hexdigest(),rows[0]['cv_rmse'],ranks['recommended'],pick['id'],result['metrics']['test'])
    assert result['wavelength_importance']['method']=='plsr_vip'
    mid=result['experiment_id']
    inf=d.inference.service
    data=d.data_profiles.csv_store.read(table,cache=False)
    path=tmp_path/'unlabeled.csv'
    columns=[f'f{i}' for i in range(data.X.shape[1])]
    np.savetxt(path,data.X,delimiter=',',header=','.join(columns),comments='')
    run=_submit_confirmed_inference(d,owner,mid,path,dict(kind='csv',spectral_columns=columns,
                        wavelengths_nm=cfg.wavelengths_nm))
    state=wait(inf,mid,run)
    assert state['status']=='succeeded',state
    loaded=joblib.load(service.artifact(mid,'model.joblib'))
    data=d.data_profiles.csv_store.read(table,cache=False)
    np.testing.assert_allclose(np.load(inf.folder(mid,run)/'0.npz')['prediction'],loaded.predict(data.X,cfg.wavelengths_nm))
    assert (inf.folder(mid,run)/'predictions.csv').is_file()
    from io import BytesIO
    from zipfile import ZipFile
    from spectrumagent.experiments.results import ExperimentResults
    viewer=ExperimentResults(d)
    assert viewer.summary(owner,experiment_id=mid)['task_type']=='regression'
    report=viewer.export(owner,None,'report',experiment_id=mid)
    assert b'data:image/png;base64' in report and b'RMSE' in report
    with ZipFile(BytesIO(viewer.export(owner,None,'bundle',experiment_id=mid))) as bundle:
        assert {'regression_residuals.png','regression_scatter.png','wavelength_importance.png'}<=set(bundle.namelist())
    assert 'predictions.csv' in ZipFile(BytesIO(inf.export(mid,run))).namelist()
    assert inf.result(mid,run)['distribution']['n']==len(data.X)
    from test_single_loop_agent import Model, enable, send, tool
    events=send(app,owner,'解读权重',Model(enable('results'),tool('experiments.explain_result',dict(experiment_id=mid,topic='coefficients'))))
    assert 'VIP' in events[-1][1]['content'], events[-1]
    from spectrumagent.agent.tools.experiment_inputs import archived_result_facts
    assert archived_result_facts(result)['metrics']['test']['rmse']==result['metrics']['test']['rmse']


@pytest.mark.parametrize('ext,mode',[('npz','tail'),('mat','random')])
def test_single_archive_and_svr_rejection(csv_env,tmp_path,ext,mode):
    from scipy.io import savemat
    from spectrumagent.agent.tools.experiments import ArchiveSplit
    from spectrumagent.experiments import archive_split
    app,_,caller=csv_env
    d=app.state.agent_tools.experiment_dialogue
    owner=caller.session_id
    path=tmp_path/f'input.{ext}'
    X=np.random.default_rng(55).normal(size=(48,9))
    data=dict(X=X,y=X[:,0]+X[:,2],waves=np.arange(900,945,5),groups=np.repeat(np.arange(12),4))
    if ext=='mat':
        savemat(path,data)
    else:
        np.savez(path,**data)
    d.capture(owner,f'"{path}"',pairing=True)
    archive_split.prepare(d,owner,ArchiveSplit(task_type='regression',source_ref='S1',spectra_key='X',
        labels_key='y',wavelengths_key='waves',wavelength_unit='nm',groups_key='groups',test_fraction=.25,split_mode=mode))
    cfg=d._config(d._read(owner))
    assert cfg.task_type=='regression'
    from spectrumagent.data import DataError
    revision=d._read(owner)['revision']
    with pytest.raises(DataError,match='不可混用'):
        d.update(owner,DraftUpdate(expected_revision=revision,model=dict(kind='svm',C=1,kernel='linear')))
    assert d._read(owner)['revision']==revision
    assert not set(np.load(cfg.train.paths[0])['groups']) & set(np.load(cfg.test.paths[0])['groups'])
    _,preview=d.study.prepare_structured(owner,str(uuid4()),dict(folds=2,profiles=['raw'],normalizations=['none'],
        components_min=1,components_max=1,model_kinds=['plsr','svr'],svm_kernels=['linear'],svm_c=[1.],svr_max_iter=1),structured=True)
    sid=d.study.submit_action(owner,str(uuid4()),preview['study_preview_id'])['study_id']
    assert until(d.study,owner,sid)['status']=='succeeded'
    rows=d.study.result(owner,sid)['candidates']
    assert rows[0]['model_kind']=='plsr'
    assert all(r.get('error_code')=='svr_not_converged' and 'rank' not in r for r in rows if r['model_kind']=='svr')


def test_regression_guards(tmp_path):
    from spectrumagent.data import DataError
    from spectrumagent.experiments.inputs import continuous
    from spectrumagent.experiments.report import regression_metrics
    body=config_for(tmp_path)
    with pytest.raises(DataError) as error:
        ExperimentConfig.model_validate({**body,'task_type':'regression'})
    assert error.value.code=='EXPERIMENT_CONFIG_INVALID'
    image=dict(kind='roi_images',members=[dict(header_path='x.hdr',roi_path='x.json',sample_id='one')],
               neighborhood=1,wavelength_unit='nm',mapping_window_nm=5,nearest_tolerance_nm=5,
               quality=dict(min_mean=0.,min_std=0.,max_zero_fraction=1.,saturation=None))
    with pytest.raises(DataError,match='采样'):
        ExperimentConfig.model_validate({**body,'task_type':'regression','train':image})
    with pytest.raises(DataError) as error:
        continuous(np.array([np.nan]))
    assert error.value.code=='EXPERIMENT_TARGET_INVALID'
    y=np.array([1.,2.])
    assert regression_metrics(y,y)['rpd'] is None
    assert regression_metrics(y*0,y)['rpd'] is None
    with pytest.raises(DataError) as error:
        regression_metrics(y,y*np.inf)
    assert error.value.code=='EXPERIMENT_DEGENERATE'


def test_csv_task_switch_requires_review(csv_env,tmp_path):
    from fastapi.testclient import TestClient
    app,_,caller=csv_env
    d=app.state.agent_tools.experiment_dialogue
    path=tmp_path/'continuous.csv'
    path.write_text('Mass,910,915,920,925\n' + ''.join(f'{i+.5},1,2,3,4\n' for i in range(12)),encoding='utf-8')
    owner=caller.session_id
    d.capture(owner,f'"{path}"',pairing=True)
    initial=d.csv_import.inspect(owner,CsvImportDraft(source_ref='S1',target_col_ref='C1',wavelength_unit='nm',
        values_stage='reflectance',ordinary_without_complete_batches=True),draft=True)
    assert initial['suggested_target_kind']=='regression' and not initial['ready']
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        action=dict(kind='csv_import_update',expected_sha256=sha256(path.read_bytes()).hexdigest(),
                    source_ref='S1',target_kind='regression')
        response=client.post('/api/v1/agent/spectral-tables/review',json=dict(session_id=owner,ui_action=action))
        assert response.status_code==200,response.text
        card=response.json()
        assert card['ready'] and card['target_kind']=='regression'
        assert d.csv_import.has_pending(owner)


def test_native_review_changes_task_only_after_file_check(csv_env,tmp_path):
    from fastapi.testclient import TestClient
    app,_,caller=csv_env
    d=app.state.agent_tools.experiment_dialogue
    owner=caller.session_id
    path=tmp_path/'continuous.csv'
    path.write_text('ID,Mass,900,905,910,915,920,925,930,935,940,945\n'+''.join(
        f'S{i},{i+.2},1,2,3,4,5,6,7,8,9,10\n' for i in range(24)), encoding='utf8')
    d.capture(owner,f'"{path}"',pairing=True)
    spec=CsvImportDraft(source_ref='S1',target_col_ref='C2',sample_col_ref='C1',
                        wavelength_unit='nm',values_stage='reflectance',ordinary_without_complete_batches=True)
    d.csv_import.inspect(owner,spec,draft=True)
    card=d.csv_import.read(owner,'S1')['card']
    action=dict(kind='csv_import_update',source_ref='S1',target_kind='regression',expected_sha256='0'*64)
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        def update():
            return client.post('/api/v1/agent/spectral-tables/review',json=dict(session_id=owner,ui_action=action))
        assert 400<=update().status_code<500
        action['expected_sha256']=card['expected_sha256']
        response=update()
        assert response.status_code==200,response.text
        assert response.json()['target_kind']=='regression' and response.json()['ready'],response.json()
        assert d.csv_import.has_pending(owner)
