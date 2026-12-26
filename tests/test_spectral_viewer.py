import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.spectral_tables import SpectralTables
from spectrumagent.spectral_viewer import FileViewerRequest, TableViewerRequest, view_file, view_table
from test_csv_primary_store import application, workspace, csv_env, legacy
from test_csv_unified_workflow import publish
from test_mat_import import write_mat
from test_spectral_extraction import saved, body

ROOT = '/api/v1/agent/spectral-tables/'


def local(path, **options):
    result = view_file(None, FileViewerRequest(mode='viewer', path=str(path), **options))
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'gb18030'])
def test_local_csv(application, tmp_path, encoding):
    path = tmp_path/'光谱.CSV'
    path.write_text('样品,标签,900,905,910\n甲,A,0,NaN,65535\n乙,A,2,3,Inf\n丙,B,5,6,7\n', encoding)
    with TestClient(application) as client:
        client.headers['Authorization'] = 'Bearer '+application.state.testing_identity.token
        before = client.get(ROOT[:-1]).json()
        params = dict(path=str(path), encoding=encoding)
        original = client.post(ROOT+'inspect', json=params).json()
        assert original['row_count'] == 3 and original['preview'][0][0] == '甲'
        response = client.post(ROOT+'inspect', json=dict(params, mode='viewer', label_filter='A',
                               offset=1, limit=1, band_offset=1, band_limit=2, row_indices=[0]))
        assert response.status_code == 200, response.text
        data = response.json()
        assert client.get(ROOT[:-1]).json() == before == {'tables': [], 'runs': []}
    assert str(tmp_path) not in json.dumps(data, ensure_ascii=False, allow_nan=False)
    stats = data['stats']
    assert [stats[k] for k in ('nan_count','inf_count','zero_count','saturated_count')] == [1]*4
    assert stats['zero_ratio'] == .1111 and stats['uniform_step']
    assert data['table']['filtered_rows'] == 2
    assert data['table']['rows'][0]['values'] == [3, None]
    assert data['curves']['series'][0]['y_values'] == [1, 3, 65535]
    assert data['curves']['series'][-1]['y_values'] == [0, None, 65535]
    assert local(path, encoding=encoding, search='乙')['table']['filtered_rows'] == 1


def test_csv_generic_and_validation(tmp_path):
    path = tmp_path/'plain.csv'
    path.write_text('id,f000001,b\none,NaN,-inf\n', 'utf8')
    data = local(path)
    assert data['stats']['mean'] is None and data['table']['band_headers'] == ['波段 1','b']
    invalid = tmp_path/'bad.txt'
    invalid.write_text('xx')
    for file in ('relative.csv', invalid, tmp_path):
        with pytest.raises(DataError):
            local(file)
    for options in [dict(limit=101), dict(band_limit=41), dict(row_indices=list(range(9)))]:
        with pytest.raises(ValueError):
            local(path, **options)


@pytest.mark.parametrize('fmt', ['npz','mat_v5','mat_v73'])
def test_archives(tmp_path, fmt):
    path = tmp_path/('sample.npz' if fmt == 'npz' else 'sample.mat')
    X = np.arange(4*501.).reshape(4,501)
    fields = dict(y=np.array([1.,2.,1.,2.]), X=X, alternate=X+1,
                  wavelengths_nm=np.arange(500.,1001.), sample_id=np.array(list('abcd')))
    if fmt == 'npz':
        np.savez(path, **fields)
    else:
        write_mat(path, fmt, **fields)
    data = local(path, offset=2, limit=1, band_offset=500, row_indices=[3])
    assert data['source']['format'] == fmt
    assert {f['name'] for f in data['fields']} == set(fields)
    assert data['selected'] == dict(matrix_key='X', wavelength_key='wavelengths_nm', label_key='y', sample_key='sample_id')
    assert data['stats']['max'] == X.max() and data['stats']['target_summary']['total_classes'] == 2
    assert data['table']['rows'][0]['values'] == [X[2,-1]]
    curves = data['curves']
    assert curves['downsampled'] and len(curves['x_values']) == 300
    assert curves['x_values'][::299] == [500,1000]
    assert curves['series'][0]['y_values'][0] == 501
    assert curves['series'][-1]['y_values'][-1] == X[-1,-1]
    assert local(path, matrix_key='alternate', row_indices=[])['stats']['min'] == 1
    with pytest.raises(DataError):
        local(path, wavelength_key='sample_id')


def test_vector_only(tmp_path):
    path = tmp_path/'v.npz'
    np.savez(path, vector=np.arange(120), invalid=np.array([{}]), scalar=3)
    data = local(path, limit=100)
    assert len(data['fields']) == 3 and not data['curves']['series']
    assert data['table']['rows'][-1]['meta']['vector'] == 99


def test_project_and_legacy(csv_env, tmp_path):
    app, worker, caller = csv_env
    identifier = publish(csv_env, tmp_path, bad='nonfinite')
    old = legacy(csv_env)['id']
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer '+app.state.testing_identity.token
        for key in (identifier, old):
            original = client.post(ROOT+'read', json=dict(table_id=key)).json()
            assert ('preview' if key == identifier else 'shape') in original
            response = client.post(ROOT+'read', json=dict(table_id=key, mode='viewer', band_limit=1, row_indices=[1]))
            assert response.status_code == 200, response.text
            data = response.json()
            assert data['table']['band_headers'] == ['1200 nm' if key == identifier else '1000 nm']
            assert data['stats']['nan_count'] == int(key == identifier)
            assert data['curves']['series'][-1]['row_index'] == 1
            json.dumps(data, allow_nan=False)
    service = SpectralTables(app.state.experiments.paths)
    other = projects.Projects(service.database).create('另一项目')['id']
    with projects.bind(other), pytest.raises(DataError):
        view_table(service, TableViewerRequest(mode='viewer', table_id=identifier))


def test_source_mapping(saved):
    app, service, caller, cube, *_ = saved
    review = service.prepare(caller, body(saved,'stride',step=2))
    identifier = service.commit(caller,review['operation_ref'],review['review_token'])['dataset']['id']
    view = view_table(SpectralTables(app.state.experiments.paths), TableViewerRequest(mode='viewer', table_id=identifier))
    assert view['table']['rows'][0]['meta']['source_id'] == app.state.dataset_registry.display_names()[cube]


@pytest.mark.parametrize('task', ['regression', 'classification'])
def test_inference_predictions(csv_env, tmp_path, task):
    from test_experiments import config_for
    from test_experiment_inference import wait
    from spectrumagent.experiments.schema import ExperimentConfig
    from spectrumagent.experiments.inference import InferenceConfig
    from spectrumagent.spectral_viewer import InferencePredictionsRequest, view_inference_predictions

    app, _, caller = csv_env
    config = config_for(tmp_path)
    if task == 'regression':
        config.update(task_type=task, classes={}, additional_metrics=[],
                      model=dict(kind='plsr', n_components=2, scale=False, max_iter=1000))
        for role in ('train', 'test'):
            path = config[role]['paths'][0]
            with np.load(path) as data:
                X = data['X']
            np.savez(path, X=X, y=X[:, 1], wavelengths_nm=config['wavelengths_nm'])
    model = app.state.experiments.run(ExperimentConfig.model_validate(config))['experiment_id']
    service = app.state.agent_tools.experiment_dialogue.inference.service
    csv_path = tmp_path/'predict.csv'
    cols = [f'b{i}' for i in range(9)]
    with np.load(tmp_path/'train.npz') as train:
        rows = [f'r{i},Item-{i},'+','.join(map(str, row)) for i, row in enumerate(train['X'])]
    csv_path.write_text('row_id,sample_id,'+','.join(cols)+'\n'+'\n'.join(rows), encoding='utf8')
    cfg = InferenceConfig(model_id=model, input=dict(kind='csv', paths=[str(csv_path)],
                          spectral_columns=cols, wavelengths_nm=config['wavelengths_nm']))
    with pytest.raises(DataError,match='请先审阅推理方案'):
        service.submit(caller.session_id, cfg, service.inspect(cfg))
    from test_regression_workflow import _submit_confirmed_inference
    dialogue = app.state.agent_tools.experiment_dialogue
    run = _submit_confirmed_inference(dialogue,caller.session_id,model,csv_path,
        dict(kind='csv',spectral_columns=cols,wavelengths_nm=config['wavelengths_nm']))
    assert wait(service, model, run)['status'] == 'succeeded'
    args = dict(mode='inference_predictions', model_id=model, run_id=run, file_index=0)
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer '+app.state.testing_identity.token

        def read(**patch):
            response = client.post(ROOT+'read', json={**args, **patch})
            assert response.status_code == 200, response.text
            data = response.json()
            json.dumps(data, allow_nan=False)
            return data

        page = read()
        assert page['task_type'] == task and page['total_rows'] == 36
        assert [r['index'] for r in read(offset=4, limit=3)['rows']] == [4, 5, 6]
        assert read(search='iTeM-35')['rows'][0]['row_id'] == 'r35'
        if task == 'regression':
            values = [r['prediction'] for r in page['rows']]
            for order in ('prediction_asc', 'prediction_desc'):
                subset = read(sort_by=order, offset=2, limit=5)
                assert [r['prediction'] for r in subset['rows']] == sorted(values, reverse=order.endswith('desc'))[2:7]
        else:
            assert 'response_1' in page['columns'] and page['classes'] == ['A', 'B']
            assert read(label_filter='A')['rows'] == [r for r in page['rows'] if r['class_name']=='A']
        for patch in [dict(run_id='../bad'), dict(file_index=-1), dict(limit=101), dict(offset='0')]:
            assert client.post(ROOT+'read', json={**args, **patch}).status_code == 400
    req = InferencePredictionsRequest(**args)
    # NPZ inference also publishes a per-file CSV, without CSV-specific identifiers.
    npz_config = InferenceConfig(model_id=model, input=dict(kind='npz', paths=[str(tmp_path/'train.npz')],
                                 spectra_key='X', wavelengths_key='wavelengths_nm', input_stage='spectra',
                                 neighborhood=1, evaluation_unit='spectrum'))
    npz_run = _submit_confirmed_inference(dialogue,caller.session_id,model,tmp_path/'train.npz',
        npz_config.input.model_dump(mode='json', exclude={'paths'}, exclude_none=True))
    assert wait(service, model, npz_run)['status'] == 'succeeded'
    result = view_inference_predictions(service, req.model_copy(update={'run_id': npz_run}))
    assert result['task_type'] == task and 'sample_id' not in result['columns']
    field = 'prediction' if task == 'regression' else 'class_id'
    np.testing.assert_allclose([r[field] for r in result['rows']], [r[field] for r in page['rows']])
    other = projects.Projects(app.state.experiments.paths.database).create('另一项目')['id']
    with projects.bind(other), pytest.raises(DataError):
        view_inference_predictions(service, req)
    with projects.bind(caller.project_id):
        with pytest.raises(DataError):
            view_inference_predictions(service, req.model_copy(update={'file_index': 999}))
        path = service.folder(model, run)/'0.csv'
        path.write_text('tampered')
        with pytest.raises(DataError, match='校验失败'):
            view_inference_predictions(service, req)


def test_prediction_nonfinite_last():
    import csv
    from uuid import uuid4
    from spectrumagent.spectral_viewer import InferencePredictionsRequest, prediction_page

    for order in ('prediction_asc', 'prediction_desc'):
        request = InferencePredictionsRequest(mode='inference_predictions', model_id=str(uuid4()),
                    run_id=str(uuid4()), file_index=0, sort_by=order)
        view = prediction_page(csv.DictReader(['index,prediction','0,nan','1,Inf','2,4']), request)
        assert [r['prediction'] for r in view['rows']] == [4, None, None]
        json.dumps(view, allow_nan=False)
