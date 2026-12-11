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
    service=SpectralTables(paths)
    service.intake=app.state.csv_intake
    return app,service,project,session,paths.product_root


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
    from uuid import uuid4
    from spectrumagent.tasks import Caller
    from spectrumagent.csv_store.models import Prepare
    from spectrumagent.csv_store.store import sha
    from test_csv_primary_store import mapping
    with connect_database(service.database) as db:project=projects.current(db)
    caller=Caller(project_id=project,session_id=sid,principal='authenticated-desktop-user',channel='native-csv')
    info=service.inspect(Inspect(path=str(path),encoding=patch.get('encoding','utf-8-sig')))
    config=mapping('float64','classification' if info['suggested_target'] else 'none')
    config.update(encoding=patch.get('encoding','utf-8-sig'),feature_columns=info['suggested_spectra'],target_column=info['suggested_target'] or None,sample_column=info['suggested_sample'] or None)
    config['axis'].update(feature_count=len(config['feature_columns']))
    body=Prepare(session_id=sid,client_request_id=str(uuid4()),source=dict(mode='external',path=str(path),source_sha256=sha(path.read_bytes())),name='existing table entry',mapping=config,ordinary_without_complete_batches=True)
    review=service.intake.prepare(caller,body)
    return service.intake.commit(caller,review['operation_ref'],review['review_token'])['dataset']


def test_new_import_is_csv_primary_and_source_bytes_remain(tables,tmp_path):
    _,service,_,sid,root=tables
    path,X,y,samples=source(tmp_path)
    original=path.read_bytes();record=imported(service,sid,path)
    assert record['data_relative'].endswith('/data.csv') and not (root/'spectra'/record['id']/'data.npz').exists()
    loaded=service.read_dataset(record['id'])
    np.testing.assert_array_equal(loaded.X,X)
    assert list(loaded.table.y)==list(y) and loaded.metadata.rows.sample_ids==samples
    assert path.read_bytes()==original


@pytest.mark.parametrize('task',['classification','regression'])
@pytest.mark.parametrize('model',['pls','svm','rf'])
def test_unadapted_new_csv_training_rejected_before_any_model_write(tables,tmp_path,task,model):
    _,service,_,sid,root=tables
    path,*_=source(tmp_path,task=task)
    record=imported(service,sid,path)
    with pytest.raises(DataError) as caught:
        service.train(Train(session_id=sid,table_id=record['id'],task=task,model=model,test_fraction=.2,seed=42))
    assert caught.value.code=='CSV_STAGE_NOT_ADAPTED'
    assert not (root/'spectra/runs').exists() and service.list()['runs']==[]


def test_unadapted_preprocess_and_prediction_refuse_npz_fallback(tables,tmp_path):
    _,service,_,sid,root=tables
    path,*_=source(tmp_path,labeled=False);record=imported(service,sid,path)
    with pytest.raises(DataError) as caught:service.preprocess(Transform(session_id=sid,table_id=record['id'],steps=[{'op':'snv'}]))
    assert caught.value.code=='CSV_STAGE_NOT_ADAPTED'
    assert not (root/'spectra/runs').exists()


def test_old_npz_and_existing_result_access_are_readonly(tables,tmp_path):
    app,service,project,sid,root=tables
    from test_csv_primary_store import legacy
    from spectrumagent.tasks import Caller
    caller=Caller(project_id=project,session_id=sid,principal='authenticated-desktop-user',channel='native-csv')
    record=legacy((app,app.state.csv_intake,caller))
    original=(root/record['data_relative']).read_bytes()
    view=service.inspect_legacy(record['id'])
    assert view['record']['storage_kind']=='legacy_readonly' and view['sample_mapping_status']=='unknown'
    np.testing.assert_array_equal(view['X'],[[1,2],[3,4]])
    assert service.csv_store.download(record['id'],'data.npz')==original
    with pytest.raises(DataError) as caught:service._load(record['id'])
    assert caught.value.code=='CSV_LEGACY_READONLY'
    # Existing results remain directly available without invoking the old model.
    from uuid import uuid4
    rid=str(uuid4());result=dict(id=rid,kind='model',table_id=record['id'],name='historical result',output_relative='spectra/runs/'+rid,created_at=record['created_at'])
    with connect_database(service.database) as db:
        db.execute('INSERT INTO spectral_table_run VALUES(?,?,?,?,?,?)',(rid,project,sid,record['id'],json.dumps(result),record['created_at']))
    assert service._record(rid,'spectral_table_run')==result and service.list()['runs']==[result]
    assert (root/record['data_relative']).read_bytes()==original


def test_csv_chat_leaves_spectral_file_for_main_loop(application,tmp_path):
    from test_data_intake import session
    from test_experiment_conversation import ScriptedModel, machine_for
    path,_,_,_=source(tmp_path)
    sid,_=session(application)
    machine=machine_for(application,sid,ScriptedModel())
    assert machine.tools.data_intake.route(machine,f'导入 CSV "{path}" 然后直接建模') is None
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
