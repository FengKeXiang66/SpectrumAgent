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
