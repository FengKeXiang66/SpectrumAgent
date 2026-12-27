"""Cross-session persistence, interrupted runs and frozen fitted model reuse."""
import copy
import hashlib
import json
import shutil
import tempfile

from fastapi.testclient import TestClient
import numpy as np
import pytest

from test_experiment_conversation import ChatResult, ScriptedModel, enable_kit, machine_for, tool, wait_task
from test_experiment_tasks import prepared
from test_experiments import config_for
from backend.identity import EngineIdentity
from backend.paths import AppPaths
from spectrumagent.app import create_app
from spectrumagent.agent.state import AgentStore
from spectrumagent.data import DataError
from spectrumagent.experiments.results import OPTIONAL_PLOTS, PLOTS
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.experiments.service import ExperimentModel, write_json
from spectrumagent.storage import guard


@pytest.fixture
def archived_app(tmp_path, monkeypatch):
    temporary = tmp_path / 'temporary'
    temporary.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(temporary))
    monkeypatch.setattr(guard, '_guards', {})
    monkeypatch.setattr(guard, '_current', None)
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(tmp_path / 'permanent'))
    paths = AppPaths(tmp_path / 'boot-a')
    paths.create_directories()
    app = create_app(paths, EngineIdentity())
    from spectrumagent.projects import Projects
    project = Projects(paths.database).create('默认项目')
    Projects(paths.database).select(project['id'])
    yield app
    for instance in guard._guards.values():
        instance.close()


def restart(app, tmp_path):
    # Simulate the shell deleting its old session and a fresh backend process.
    paths = app.state.experiments.paths
    assert paths.root.resolve().is_relative_to(tmp_path.resolve())
    assert not paths.experiment_archive.resolve().is_relative_to(paths.root.resolve())
    for instance in guard._guards.values():
        instance.close()
    guard._guards.clear()
    guard._current = None
    shutil.rmtree(paths.root)
    fresh = AppPaths(tmp_path / 'boot-b')
    fresh.create_directories()
    identity = EngineIdentity()
    app = create_app(fresh, identity)
    app.state.testing_identity = identity
    return app


def test_archive_survives_session_cleanup_and_reuses_original_model(archived_app, tmp_path, monkeypatch):
    app = archived_app
    dialogue, session = prepared(app, tmp_path)
    task = dialogue.tasks.submit(session, '确认执行', 'turn')
    task = wait_task(dialogue.tasks, session, task['task_id'])
    assert task['status'] == 'succeeded'
    identifier = task['experiment_id']
    original = dialogue.service.get(identifier)
    folder = dialogue.service.folder(identifier)
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}
    with np.load(folder / 'test_prepared.npz') as data, np.load(folder / 'test_predictions.npz') as predictions:
        X, waves, expected = data['X'].copy(), data['wavelengths_nm'].copy(), predictions['prediction'].copy()
    # Viewing and loading the fitted model must work even when inputs are gone.
    for role in ('train', 'test'):
        source = tmp_path / (role + '.npz')
        assert source.parent == tmp_path
        source.unlink()
    def cannot_fit(*args):
        raise AssertionError('Archive queries and reuse must never fit a model')
    monkeypatch.setattr(ExperimentModel, 'fit', cannot_fit)
    fresh = restart(app, tmp_path)
    service = fresh.state.experiments
    assert service.get(identifier) == original
    np.testing.assert_array_equal(service.archive.load_model(identifier).predict(X, waves), expected)
    owner = AgentStore(service.paths.database).create_session()['id']
    base = f'/api/v1/agent/sessions/{owner}'
    with TestClient(fresh) as client:
        assert client.get(base + '/experiment-history').status_code == 401
        client.headers['Authorization'] = 'Bearer ' + fresh.state.testing_identity.token
        assert client.get(base + '/experiments/' + task['task_id']).status_code == 404
        page = client.get(base + '/experiment-history').json()
        assert page['total'] == 1 and page['items'][0]['experiment_id'] == identifier
        assert page['items'][0]['model_id'] == original['model_id'] == identifier
        assert client.get(base + '/experiment-history?limit=0').status_code == 400
        assert client.get(base + '/experiment-history?offset=99').json()['items'] == []
        summary = client.get(base + f'/experiment-history/{identifier}/result')
        assert summary.status_code == 200, summary.text
        assert summary.json()['metrics'] == original['metrics']
        assert summary.json()['model']['sha256'] == original['model_sha256']
        assert summary.json()['model']['preprocessing'] == original['config']['preprocessing']
        assert client.get(base + f'/experiment-history/{identifier}/plots/test_input.png').status_code == 200
        html = client.get(base + f'/experiment-history/{identifier}/export/report')
        expected_plots = PLOTS + tuple(name for name in OPTIONAL_PLOTS if name in original['artifacts'])
        assert html.status_code == 200 and html.content.count(b'data:image/png;base64,') == len(expected_plots)
        assert b'VIP' in html.content and 'wavelength_importance.png' in expected_plots
        selected = client.post(base + '/experiment-history/selection', json={'experiment_id': identifier})
        assert selected.status_code == 200, selected.text
        assert selected.json()['archived_experiment_id'] == identifier
    model = ScriptedModel(tool('experiments.history_select', {'experiment_id': identifier}))
    events = list(machine_for(fresh, owner, model).message(content='查询实验结果'))
    assert events[-1][1]['task_result'] == 'observed' and len(model.requests) == 1
    reply = events[-1][1]['content']
    assert '持久归档' in reply and '准确率' in reply and '宏平均 F1' in reply
    assert '训练集拟合' not in reply and 'precision' not in reply and 'independent_test' not in reply
    import sklearn
    with monkeypatch.context() as versions:
        versions.setattr(sklearn, '__version__', 'incompatible')
        with pytest.raises(DataError) as caught:
            service.archive.load_model(identifier)
        assert caught.value.code == 'EXPERIMENT_MODEL_ENVIRONMENT_CHANGED'
    # A new conversation can resolve "上次" without reconstructing any old task.
    another = AgentStore(service.paths.database).create_session()['id']
    def select_latest(messages):
        latest = json.loads(messages[-1]['content'])['item_1_experiment_id']
        return tool('experiments.history_select', {'experiment_id': latest})
    query = ScriptedModel(enable_kit('results'), tool('experiments.history_list', {}), select_latest)
    events = list(machine_for(fresh, another, query).message(content='查看上次实验'))
    assert any(event == 'step' and data['result_summary'].get('archived_experiment_id') == identifier for event, data in events)
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()} == hashes
    with pytest.raises(DataError) as caught:
        guard.resolve_write(service.paths.credential_root / 'credentials' / 'test', kind='TEST')
    assert caught.value.code == 'WRITE_TO_SOURCE_DENIED'
    # A damaged joblib is rejected before deserialization.
    (folder / 'model.joblib').write_bytes(b'changed')
    with pytest.raises(DataError) as caught:
        service.archive.load_model(identifier)
    assert caught.value.code == 'EXPERIMENT_ARTIFACT_CHANGED'


def test_history_summary_uses_test_counts_and_keeps_evaluation_boundaries():
    from spectrumagent.agent.experiment_flow import archive_summary

    score = dict(purpose='independent_test', evaluation_unit='center_pixel', n=768, correct=701,
                 accuracy=701/768, macro_f1=.893194, confusion_labels=[3, 1, 2],
                 confusion=[[445, 46, 1], [0, 151, 2], [0, 18, 105]],
                 per_class=[dict(label=1, name='PP'), dict(label=2, name='PE'), dict(label=3, name='PET')])
    config = dict(train=dict(kind='roi_images'), preprocessing=[dict(op='l2'), dict(op='center')],
                  model=dict(n_components=15))
    result = dict(experiment_id='0527a1c7', status='succeeded', config=config, metrics={'test': score},
                  split_checks={'physical_sample_independence': 'unknown'})
    reply = archive_summary(result)
    assert all(text in reply for text in ('L2 归一化 → 中心化', '潜变量 15', '独立测试', '中心像元',
                                          '91.28%', '701/768', '宏平均 F1 0.8932', '实物独立性未知'))
    assert reply.index('PET → PP（46') < reply.index('PE → PP（18')
    assert 'PET → PE' not in reply and 'PP → PE' not in reply
    score.update(confusion=[[1, 0, 0], [0, 1, 0], [0, 0, 1]], n=3, correct=3, accuracy=1, macro_f1=1)
    assert '误判' not in archive_summary(result)
    result['metrics']['test'] = dict(purpose='development_regression', evaluation_unit='spectrum',
                                     n=12, r2=None, rmse=.25, mae=.2)
    config['model'] = dict(kind='plsr', n_components=2)
    reply = archive_summary(result)
    assert all(text in reply for text in ('开发复现', '光谱样本', 'PLSR', 'R² 未定义', 'RMSE 0.25', 'MAE 0.2'))
    assert '准确率' not in reply and '独立测试' not in reply


def test_running_archive_becomes_interrupted_without_claiming_model_ready(archived_app, tmp_path):
    service = archived_app.state.experiments
    from uuid import uuid4
    identifier = str(uuid4())
    folder = service.folder(identifier)
    guard.mkdir(folder)
    write_json(folder / 'config.json', config_for(tmp_path))
    write_json(folder / 'status.json', {'experiment_id': identifier, 'status': 'running', 'phase': 'training',
                                      'started_at': '2026-11-20T00:00:00+00:00'})
    partial = folder / 'partial-output.txt'
    guard.resolve_write(partial, kind='TEST').write_text('partial', encoding='utf-8')
    fresh = restart(archived_app, tmp_path)
    recovered = fresh.state.experiments
    assert recovered.get(identifier)['status'] == 'interrupted'
    assert recovered.get(identifier)['phase'] == 'training'
    assert partial.read_text('utf-8') == 'partial'
    row = recovered.archive.list()['items'][0]
    assert row['model_id'] is None and row['status'] == 'interrupted'
    with pytest.raises(DataError) as caught:
        recovered.archive.load_model(identifier)
    assert caught.value.code == 'EXPERIMENT_MODEL_NOT_READY'


def test_history_ambiguity_and_comparison_keep_evaluation_boundaries(archived_app, tmp_path, monkeypatch):
    app = archived_app
    service = app.state.experiments
    body = config_for(tmp_path)
    first = service.run(ExperimentConfig.model_validate(body))
    changed = copy.deepcopy(body)
    changed['preprocessing'] = [{'op': 'center'}]
    second = service.run(ExperimentConfig.model_validate(changed))
    same = service.archive.compare(first['experiment_id'], second['experiment_id'])
    assert same['comparable'] and all(same['checks'].values())
    changed['test_usage'] = 'development_regression'
    third = service.run(ExperimentConfig.model_validate(changed))
    different = service.archive.compare(second['experiment_id'], third['experiment_id'])
    assert not different['comparable'] and not different['checks']['test_usage']
    owner = AgentStore(service.paths.database).create_session()['id']
    def ask(messages):
        total = json.loads(messages[-1]['content'])['total']
        return ChatResult(content=f'共{total}条，请选择要查看的实验。', finish_reason='stop')
    model = ScriptedModel(tool('experiments.history_list', {}), ask)
    events = list(machine_for(app, owner, model).message(content='查询实验结果'))
    assert '共3条，请选择' in events[-1][1]['content']
    assert app.state.agent_tools.experiment_dialogue.selected(owner) is None
    assert len(model.requests) == 2
    model = ScriptedModel(enable_kit('results'), tool('experiments.history_compare',
                          {'first_id': second['experiment_id'], 'second_id': third['experiment_id']}))
    events = list(machine_for(app, owner, model).message(content='比较这两次实验的测试指标'))
    assert events[-1][1]['task_result'] == 'observed', events
    assert '仅并列展示' in events[-1][1]['content']
    assert len(model.requests) == 2
    chosen = second['experiment_id']
    model = ScriptedModel(enable_kit('results'), tool('experiments.history_list', {}),
                          tool('experiments.history_select', {'experiment_id': chosen}))
    events = list(machine_for(app, owner, model).message(content='查找第二个历史实验并打开'))
    assert events[-1][1]['task_result'] == 'observed', events
    assert app.state.agent_tools.experiment_dialogue.selected(owner) == chosen
    assert len(model.requests) == 3
    # Historical records from both old format (no model_id) and new format stay readable.
    path = service.folder(first['experiment_id']) / 'result.json'
    legacy = json.loads(path.read_text('utf-8'))
    legacy.pop('model_id')
    write_json(path, legacy)
    assert service.archive.model_metadata(first['experiment_id'])['model_id'] == first['experiment_id']
