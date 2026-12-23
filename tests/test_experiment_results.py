"""Session-owned result display and offline exports reuse verified artifacts."""
import base64
from io import BytesIO
import json
from threading import Event
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from test_experiment_tasks import application, workspace, prepared, wait_task
from spectrumagent.agent.state import AgentStore
from spectrumagent.data import DataError
from spectrumagent.experiments.results import ExperimentResults, FILES, OPTIONAL_FILES, OPTIONAL_PLOTS, PLOTS
from spectrumagent.experiments.service import ExperimentModel, write_json


def test_report_labels_follow_matrix_order_and_parameters_are_visible():
    from spectrumagent.experiments.report import confusion_table, configuration_html
    matrix = confusion_table(dict(confusion_labels=[1,2], confusion=[[51,0],[6,45]]),
                             {'1':'6','2':'4 & <A>'}, 'test')
    assert '<th scope="col">4 &amp; &lt;A&gt;</th><th scope="col">6</th>' in matrix
    assert matrix.index('>45</td>') < matrix.index('>6</td>') < matrix.index('>51</td>')
    from spectrumagent.experiments.class_order import class_key
    assert sorted(['样品10','样品2','PP','PET','PE','10','2'], key=class_key) == ['2','10','PE','PET','PP','样品2','样品10']
    summary = configuration_html(dict(model=dict(kind='svm',kernel='linear',C=.1), wavelengths_nm=[900,902],
                                 preprocessing=[dict(op='savgol',window=17,polyorder=3,derivative=1),
                                                dict(op='standard_scale')]))
    assert 'SVM · 核函数 linear · C 0.1' in summary
    assert summary.index('窗口 17 · 多项式阶数 3 · 导数阶数 1') < summary.index('训练集标准化')
    assert 'data-confusion="test"' in confusion_table(dict(confusion_labels=[], confusion=[]), {}, 'test')
    explicit = configuration_html(dict(model=dict(kind='cnn1d', epochs=15, learning_rate=.001), wavelengths_nm=[900,1000],
                                  preprocessing=[dict(op='band_select', method='explicit',
                                                      wavelengths_nm=[900+i*10 for i in range(10)], tolerance_nm=1.0)]))
    assert '1D-CNN · 训练轮数 15 · 学习率 0.001' in explicit
    assert '固定波段 共 10 个（900–990 nm）' in explicit and '匹配容差（nm） 1.0' in explicit and '[' not in explicit


@pytest.mark.parametrize("has_importance", [True, False], ids=["new-vip", "legacy"])
def test_result_plots_and_offline_exports_match_saved_artifacts(application, tmp_path, monkeypatch, has_importance):
    if not has_importance:
        monkeypatch.setattr("spectrumagent.experiments.service.wavelength_importance", lambda *_: None)
    dialogue, session = prepared(application, tmp_path)
    task = dialogue.tasks.submit(session, '确认执行', 'turn')
    row = wait_task(dialogue.tasks, session, task['task_id'])
    assert row['status'] == 'succeeded', row
    record = dialogue.service.get(row['experiment_id'])
    folder = dialogue.service.folder(row['experiment_id'])
    if not has_importance:
        record.pop('processed_wavelengths_nm')
        write_json(folder / 'result.json', record)
    original = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    plots = PLOTS + (OPTIONAL_PLOTS if has_importance else ())
    files = FILES + (OPTIONAL_FILES if has_importance else ())

    def cannot_train(*args):
        raise AssertionError('Reading or exporting results must not retrain')
    monkeypatch.setattr(ExperimentModel, 'fit', cannot_train)
    root = f'/api/v1/agent/sessions/{session}/experiments/{task["task_id"]}'
    identity = application.state.testing_identity
    headers = {'Authorization': 'Bearer ' + identity.token}
    with TestClient(application) as client:
        assert client.get(root + '/result').status_code == 401
        response = client.get(root + '/result', headers=headers)
        assert response.status_code == 200, response.text
        summary = response.json()
        assert summary['experiment_id'] == record['experiment_id']
        assert summary['metrics'] == record['metrics']
        assert summary['classes'] == record['config']['classes']
        assert summary['processed_axis'] == 'wavelength_nm'
        assert 'paths' not in json.dumps(summary)
        assert summary['has_importance_plot'] is has_importance
        assert ('wavelength_importance' in summary) is has_importance
        assert ('processed_wavelengths_nm' in summary) is has_importance
        if has_importance:
            assert summary['wavelength_importance'] == record['wavelength_importance']
            importance = json.loads(original['wavelength_importance.json'])
            assert importance['wavelengths_nm'] == summary['processed_wavelengths_nm']
            assert importance['top_wavelengths'] == summary['wavelength_importance']['top_wavelengths']
            assert original['wavelength_importance.png'].startswith(b'\x89PNG\r\n\x1a\n')
        else:
            missing = client.get(root + '/plots/wavelength_importance.png', headers=headers)
            assert missing.json()['error'] == 'EXPERIMENT_ARTIFACT_NOT_FOUND'
        for name in plots:
            response = client.get(root + '/plots/' + name, headers=headers)
            assert response.status_code == 200, response.text
            assert base64.b64decode(response.json()['png_base64']) == original[name]
        report = client.get(root + '/export/report', headers=headers)
        assert report.status_code == 200
        assert report.headers['content-type'] == 'application/octet-stream'
        html = report.content.decode('utf-8')
        assert html.count('src="data:image/png;base64,') == len(plots)
        assert ('关键波段贡献（VIP）' in html) is has_importance
        for name in plots:
            assert f'src="{name}"' not in html
            assert base64.b64encode(original[name]).decode('ascii') in html
        bundle = client.get(root + '/export/bundle', headers=headers)
        assert bundle.status_code == 200
        with ZipFile(BytesIO(bundle.content)) as archive:
            assert set(archive.namelist()) == {'report.html', 'result.json', *files}
            assert archive.read('report.html') == report.content
            assert json.loads(archive.read('result.json')) == record
            for name in files:
                assert archive.read(name) == original[name]
        other = AgentStore(dialogue.database).create_session()['id']
        foreign = root.replace(session, other)
        for suffix in ('/result', '/plots/test_input.png', '/export/report'):
            assert client.get(foreign + suffix, headers=headers).status_code == 404
        for suffix in ('/plots/model.joblib', '/export/model'):
            assert client.get(root + suffix, headers=headers).status_code != 200
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} == original

    # Changes to saved metrics, curves or report must never be presented/exported.
    results = ExperimentResults(dialogue)
    checked = [
        ('metrics.json', lambda: results.summary(session, task['task_id'])),
        ('test_input.png', lambda: results.plot(session, task['task_id'], 'test_input.png')),
        ('report.html', lambda: results.export(session, task['task_id'], 'report')),
    ]
    if has_importance:
        checked.extend([
            ('wavelength_importance.png', lambda: results.export(session, task['task_id'], 'report')),
            ('wavelength_importance.json', lambda: results.export(session, task['task_id'], 'bundle')),
        ])
    for name, read in checked:
        (folder / name).write_bytes(b'changed')
        with pytest.raises(DataError) as caught:
            read()
        assert caught.value.code == 'EXPERIMENT_ARTIFACT_CHANGED'
        (folder / name).write_bytes(original[name])


def test_result_is_unavailable_until_task_succeeds(application, tmp_path, monkeypatch):
    dialogue, session = prepared(application, tmp_path)
    entered, release = Event(), Event()
    original = ExperimentModel.fit
    def held_fit(self, X, y):
        entered.set()
        assert release.wait(10)
        return original(self, X, y)
    monkeypatch.setattr(ExperimentModel, 'fit', held_fit)
    try:
        task = dialogue.tasks.submit(session, '确认执行', 'turn')
        assert entered.wait(5)
        with pytest.raises(DataError) as caught:
            ExperimentResults(dialogue).summary(session, task['task_id'])
        assert caught.value.code == 'EXPERIMENT_RESULT_NOT_READY'
        assert caught.value.status_code == 409
    finally:
        release.set()
    assert wait_task(dialogue.tasks, session, task['task_id'])['status'] == 'succeeded'
