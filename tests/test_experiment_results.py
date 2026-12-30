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


def test_image_errors_reconcile_each_role_and_require_verified_origins(application, tmp_path):
    from test_project_results import client, current
    from test_sample_evaluation import roi_config

    service = application.state.experiments
    config = roi_config(tmp_path)
    # Exchange just the test labels, so every test observation has a known error destination.
    first, second = config.test.members
    first.roi_path, second.roi_path = second.roi_path, first.roi_path
    identifier = service.run(config)['experiment_id']
    session = AgentStore(service.paths.database).create_session()['id']
    base = f'/api/v1/agent/sessions/{session}/experiment-history/{identifier}'
    project = f'/api/v1/agent/projects/{current(application)}/results/experiment/{identifier}'
    with client(application) as c:
        assert c.get(base + '/result').json()['image_error_roles'] == ['train', 'test']
        response = c.get(base + '/image-errors/test')
        assert response.status_code == 200, response.text
        data = response.json()
        assert c.get(project + '/image-errors/test').json() == data
        assert data['correct'] == 0 and data['n'] == 288 and data['evaluation_unit'] == 'center_pixel'
        assert str(tmp_path) not in response.text and 'header_path' not in response.text
        assert [(r['name'], r['label'], r['wrong'], r['destinations']) for r in data['rows']] == [
            ('test-1', 2, 144, [{'label': 1, 'count': 144}]),
            ('test-2', 1, 144, [{'label': 2, 'count': 144}])]
        assert c.get(base + '/image-errors/train').json()['correct'] == 288
        assert c.get(base + '/image-errors/other').status_code >= 400
        (service.folder(identifier) / 'test_origins.json').write_text('[]', encoding='utf-8')
        assert c.get(base + '/image-errors/test').json()['error'] == 'EXPERIMENT_ARTIFACT_CHANGED'
        assert c.get(base + '/image-errors/train').json()['correct'] == 288


def test_region_error_groups_keep_original_numbers_and_reject_misaligned_rows():
    import numpy as np
    from spectrumagent.experiments.image_errors import _group, supported_roles
    from spectrumagent.experiments.report import metrics

    paths = ['dir1/duplicate.hdr', 'dir2/duplicate.hdr']
    config = dict(classes={2: 'A', 7: 'B'}, train=dict(kind='roi_images', members=[dict(header_path=p) for p in paths]),
                  workspace_evidence=dict(sides=dict(train=['S9', 'S4']),
                                          selection=[dict(roi_ref='S4', number=1), dict(roi_ref='S9', number=8)]))
    actual, guesses = np.array([7, 2, 7, 7]), np.array([2, 2, 2, 7])
    origins = [dict(source=paths[i]) for i in (0, 0, 1, 0)]
    score = dict(metrics(actual, guesses, config['classes'], []), purpose='training_fit', evaluation_unit='region')
    assert supported_roles(config) == ['train']
    result = _group(config, 'train', score, actual, guesses, iter(origins))
    assert [(row['number'], row['label'], row['n'], row['wrong']) for row in result['rows']] == [
        (8, 7, 2, 1), (1, 7, 1, 1), (8, 2, 1, 0)]
    with pytest.raises(ValueError):
        _group(config, 'train', score, actual, guesses, iter(origins[:-1]))
    with pytest.raises(ValueError):
        _group(config, 'train', score, actual, actual, iter(origins))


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


def test_managed_sampling_preserves_source_ids_and_evaluation_units(monkeypatch):
    import numpy as np
    from spectrumagent.experiments.image_errors import _group, supported_roles
    from spectrumagent.agent.experiment_flow import _classification_answer
    spec = dict(kind='managed_v1', csv_group_kind='source', spectrum=dict(sampling=dict(method='patch_mean')))
    config = dict(classes={'1': '甲', '2': '乙'}, train=spec, test=spec, test_usage='development_regression')
    assert supported_roles(config) == ['train','test']
    assert supported_roles(dict(config,test=dict(spec, csv_group_kind='batch'))) == ['train']
    assert supported_roles(dict(config,test=dict(spec, spectrum={}))) == ['train']
    score = dict(n=5, correct=3, evaluation_unit='spectrum', purpose='development_regression',
                 accuracy=.6, macro_f1=.58, confusion_labels=[2,1], confusion=[[1,2],[0,2]],
                 per_class=[dict(label=1,name='甲'), dict(label=2,name='乙')])
    truth = np.array([1,1,2,2,2])
    prediction = np.array([1,1,1,1,2])
    origins = [dict(source=s) for s in ('A','A','B','B','b')]
    data = _group(config, 'test', score, truth, prediction, origins, source_names={'B':'对应原图'})
    assert len(data['rows']) == 3 and data['rows'][0]['wrong'] == 2
    assert data['rows'][0]['name'] == '对应原图' and data['rows'][0]['index'] == 2
    with pytest.raises(ValueError):
        _group(config, 'test', score, truth, truth, origins)
    result = dict(config=config,metrics=dict(test=score),experiment_id='example')
    answer = _classification_answer(result, 'test')
    assert '准确率 60.00%' in answer and '宏平均 F1 0.5800' in answer
    assert '核对乙' in answer and '33.33%' in answer and '2 条被判为甲' in answer

    from spectrumagent.agent.experiment_flow import image_error_answer
    from spectrumagent.agent.model_views import receipt
    monkeypatch.setattr('spectrumagent.experiments.image_errors.image_errors', lambda *args: data)
    data['rows'][0]['name'] = 'private/directory/对应原图.hdr'
    detail = image_error_answer(None, result, 'test')
    assert '对应原图' in detail and '被判为甲 2 条' in detail and 'private' not in detail
    projected = receipt('experiments.explain_result', dict(topic='errors', answer=detail))
    assert '对应原图' not in str(projected)
