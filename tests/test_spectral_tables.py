"""Wide CSV tables can enter preprocessing, modeling or prediction independently."""
import csv
import json
from pathlib import Path

import joblib
import numpy as np
import pytest
from fastapi.testclient import TestClient

from test_experiment_conversation import application, workspace
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.api.spectral_tables import Inspect, Import, Transform, Train, Predict
from spectrumagent.data import DataError
from spectrumagent.spectral_tables import SpectralTables
from spectrumagent.storage import guard


@pytest.fixture
def tables(application, tmp_path):
    app=application
    paths=app.state.experiments.paths
    project=projects.Projects(paths.database).list()['current_project_id']
    set_project_paths(paths,project,'',str(tmp_path/'chosen'))
    session=app.state.agent_sessions.create(project_id=project)['id']
    return app,SpectralTables(paths),project,session,paths.product_root


def source(tmp_path, *, task='classification', count=40, labeled=True, encoding='utf-8-sig'):
    path=tmp_path/f'spectra-{task}-{count}-{labeled}.csv'
    rng=np.random.default_rng(123)
    X=rng.uniform(.1,.8,(count,6))
    groups=[f'样品{i//2}' for i in range(count)]
    y=np.asarray(['PE' if i//2%2 else 'PET' for i in range(count)]) if task=='classification' else X[:,0]*3-X[:,1]*2
    with path.open('w',encoding=encoding,newline='') as stream:
        writer=csv.writer(stream)
        writer.writerow(['sample_id',*(['target'] if labeled else []),*map(str,range(1000,1060,10))])
        writer.writerows([groups[i],*([y[i]] if labeled else []),*row] for i,row in enumerate(X))
    return path,X,y,groups


def imported(service,sid,path,**patch):
    encoding=patch.pop('encoding','utf-8-sig')
    info=service.inspect(Inspect(path=str(path),encoding=encoding))
    body=dict(session_id=sid,path=str(path),encoding=encoding,source_sha256=info['sha256'],
              spectral_columns=info['suggested_spectra'],target_column=info['suggested_target'] or None,
              sample_column=info['suggested_sample'] or None,wavelength_unit='nm',stage='reflectance')
    return service.import_csv(Import(**{**body,**patch}))


def test_import_preserves_samples_and_source_and_publishes_project_context(tables,tmp_path):
    app,service,project,sid,root=tables
    path,X,y,groups=source(tmp_path,encoding='gb18030')
    original=path.read_bytes()
    record=imported(service,sid,path,encoding='gb18030')
    with np.load(root/record['data_relative'],allow_pickle=False) as arrays:
        np.testing.assert_array_equal(arrays['X'],X)
        np.testing.assert_array_equal(arrays['y'],y)
        assert arrays['sample_ids'].tolist()==groups
        assert arrays['wavelengths_nm'].tolist()==list(range(1000,1060,10))
    assert path.read_bytes()==original
    assert app.state.dataset_registry.catalog()['total']==0  # No invented spatial dimensions.
    assert projects.Projects(service.database).list()['projects'][0]['table_count']==1
    project_json=json.loads((root/'project.json').read_text('utf-8'))
    chat=json.loads((root/'conversations'/sid/'context.json').read_text('utf-8'))
    assert project_json['state']['spectral_table'][0]['project_id']==project
    assert chat['state']['spectral_table'][0]['id']==record['id']
    assert service.list()['tables'][0]['id']==record['id']


def test_unlabeled_csv_starts_at_preprocessing_and_cannot_train(tables,tmp_path):
    _,service,_,sid,root=tables
    path,X,_,_=source(tmp_path,labeled=False)
    record=imported(service,sid,path)
    output=service.preprocess(Transform(session_id=sid,table_id=record['id'],steps=[{'op':'snv'}]))
    with np.load(root/output['data_relative'],allow_pickle=False) as arrays:
        np.testing.assert_allclose(arrays['X'],(X-X.mean(axis=1,keepdims=True))/X.std(axis=1,ddof=1,keepdims=True))
        assert arrays['y'].size==0
    assert output['stage']=='preprocessed' and record['stage']=='reflectance'
    with pytest.raises(DataError,match='建模需要目标值'):
        service.train(Train(session_id=sid,table_id=record['id'],task='classification',model='rf',test_fraction=.2,seed=42))
    with pytest.raises(DataError,match='再次处理'):
        service.preprocess(Transform(session_id=sid,table_id=output['id'],steps=[{'op':'l2'}]))
    with pytest.raises(DataError,match='按训练集拟合'):
        service.preprocess(Transform(session_id=sid,table_id=record['id'],steps=[{'op':'center'}]))


@pytest.mark.parametrize('task',['classification','regression'])
@pytest.mark.parametrize('model',['pls','svm','rf'])
def test_direct_modeling_group_split_and_reloaded_prediction(tables,tmp_path,task,model):
    _,service,_,sid,root=tables
    path,X,y,_=source(tmp_path,task=task)
    record=imported(service,sid,path,stage='preprocessed')
    run=service.train(Train(session_id=sid,table_id=record['id'],task=task,model=model,
        test_fraction=.2,seed=42,n_estimators=8,n_components=2))
    assert not set(run['train_sample_ids'])&set(run['test_sample_ids'])
    assert run['config']['steps']==[] and run['input_stage']=='preprocessed'
    assert run['n_train']+run['n_test']==len(X)
    assert set(run['train_indices'])|set(run['test_indices'])==set(range(len(X)))
    bundle=joblib.load(root/run['model_relative'])
    expected=service._predict(bundle,X)
    unlabeled,_,_,_=source(tmp_path,task=task,labeled=False)
    prediction_table=imported(service,sid,unlabeled,stage='preprocessed')
    predicted=service.predict(Predict(session_id=sid,table_id=prediction_table['id'],run_id=run['id']))
    with (root/predicted['output_relative']/'predictions.csv').open(encoding='utf-8-sig',newline='') as stream:
        rows=list(csv.DictReader(stream))
    actual=np.asarray([row['prediction'] for row in rows])
    if task=='classification':
        np.testing.assert_array_equal(actual,expected)
    else:
        np.testing.assert_allclose(actual.astype(float),expected)
    assert (root/run['output_relative']/'result.json').is_file()
    assert len(service.list()['runs'])==2


def test_train_fits_preprocessing_only_on_training_rows(tables,tmp_path):
    _,service,_,sid,root=tables
    path,X,_,_=source(tmp_path,task='regression')
    record=imported(service,sid,path)
    run=service.train(Train(session_id=sid,table_id=record['id'],task='regression',model='pls',test_fraction=.2,seed=42,
                            n_components=2,steps=[{'op':'standard_scale'}]))
    bundle=joblib.load(root/run['model_relative'])
    np.testing.assert_allclose(bundle['pipeline'].fitted[0].mean_,X[run['train_indices']].mean(axis=0))
    assert not np.allclose(bundle['pipeline'].fitted[0].mean_,X.mean(axis=0))


def test_invalid_csv_and_missing_group_confirmation_have_actionable_errors(tables,tmp_path):
    _,service,_,sid,_=tables
    path,_,_,_=source(tmp_path)
    preview=service.inspect(Inspect(path=str(path)))
    path.write_text(path.read_text('utf-8-sig').replace('PE','other'),encoding='utf-8-sig')
    with pytest.raises(DataError,match='预览后发生变化'):
        service.import_csv(Import(session_id=sid,path=str(path),source_sha256=preview['sha256'],
            spectral_columns=preview['suggested_spectra'],wavelength_unit='nm',stage='reflectance'))
    record=imported(service,sid,path,sample_column=None)
    with pytest.raises(DataError,match='每行是独立样品'):
        service.train(Train(session_id=sid,table_id=record['id'],task='classification',model='rf',test_fraction=.2,seed=42))
    for content,detail in [('1000,1000\n1,2\n','不重复'),('1000,1010\n1,\n','空值'),('1000,1010\n1,nan\n','NaN')]:
        invalid=tmp_path/'bad.csv';invalid.write_text(content,encoding='utf-8')
        with pytest.raises(DataError,match=detail):
            imported(service,sid,invalid)


def test_csv_http_scope_restore_and_prediction_axis_checks(tables,tmp_path):
    app,service,project,sid,root=tables
    path,_,_,_=source(tmp_path)
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        preview=client.post('/api/v1/agent/spectral-tables/inspect',json={'path':str(path)}).json()
        response=client.post('/api/v1/agent/spectral-tables/import',json={
            'session_id':sid,'path':str(path),'source_sha256':preview['sha256'],
            'spectral_columns':preview['suggested_spectra'],'target_column':'target','sample_column':'sample_id',
            'wavelength_unit':'nm','stage':'raw_dn'})
        assert response.status_code==200,response.text
        record=response.json()
        run=client.post('/api/v1/agent/spectral-tables/train',json={'session_id':sid,'table_id':record['id'],
            'task':'classification','model':'rf','test_fraction':.2,'seed':42,'n_estimators':8})
        assert run.status_code==200,run.text
        other=projects.Projects(service.database).create('另一光谱项目',output_root=str(tmp_path/'other'))['id']
        projects.Projects(service.database).select(other)
        other_sid=app.state.agent_sessions.create(project_id=other)['id']
        assert client.get('/api/v1/agent/spectral-tables').json()=={'tables':[],'runs':[]}
        foreign=client.post('/api/v1/agent/spectral-tables/predict',json={'session_id':other_sid,'table_id':record['id'],'run_id':run.json()['id']})
        assert foreign.status_code==404
        projects.Projects(service.database).select(project)
    assert service.list()['tables'][0]['id']==record['id']
    assert (root/record['data_relative']).is_file()
    # Mismatched numeric stages cannot silently reuse the model.
    second=imported(service,sid,path,stage='preprocessed')
    with pytest.raises(DataError,match='数据阶段'):
        service.predict(Predict(session_id=sid,table_id=second['id'],run_id=run.json()['id']))
    paths=service.paths
    for instance in guard._guards.values(): instance.close()
    guard._guards={};guard._current=None
    from spectrumagent.app import create_app
    from backend.identity import EngineIdentity
    create_app(paths,EngineIdentity())
    assert len(SpectralTables(paths).list()['tables'])==2


def test_csv_chat_routes_to_the_column_mapping_form_without_image_annotation(application,tmp_path):
    from test_data_intake import session
    path,_,_,_=source(tmp_path)
    _,send=session(application)
    reply,_=send(f'导入 CSV "{path}" 然后直接建模')
    assert 'CSV 光谱表' in reply['content'] and '无需图像标注' in reply['content']
    assert application.state.dataset_registry.catalog()['total']==0


@pytest.mark.parametrize('message', [
    '提供分组表 "{csv}"',
    '使用配对 MANIFEST "{csv}"',
    '数据在 "{folder}" 和 "{csv}"',
])
def test_auxiliary_or_mixed_csv_paths_bypass_spectral_table_intake(application, tmp_path, message):
    from test_data_intake import session
    from test_experiment_conversation import ScriptedModel, machine_for

    sid, _ = session(application)
    machine = machine_for(application, sid, ScriptedModel())
    content = message.format(csv=tmp_path / 'metadata.CSV', folder=tmp_path)
    assert machine.tools.data_intake.route(machine, content) is None
