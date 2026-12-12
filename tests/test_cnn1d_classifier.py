"""Exercise the optional CPU runtime and all unified classifier entry points."""
import builtins
import csv
from uuid import uuid4

import joblib
import numpy as np
import pytest

from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error
from spectrumagent.experiments import cnn1d, study
from spectrumagent.experiments.csv_training import prepare_from_csv, split_csv
from spectrumagent.experiments.inference import InferenceConfig
from spectrumagent.experiments.report import wavelength_importance
from spectrumagent.experiments.schema import CNN1DConfig, ExperimentConfig, StudySpec
from test_csv_unified_workflow import application, csv_env, publish, workspace
from test_experiment_conversation import ScriptedModel, enable_kit, machine_for, tool, wait_task
from test_experiment_inference import wait
from test_experiment_study import grouped_draft, until
from test_experiments import config_for
from test_sample_evaluation import roi_config


CPU = dict(kind='cnn1d', epochs=2, device='cpu', conv_channels=[4], kernel_sizes=[3], batch_size=4)


@pytest.fixture(scope='module')
def torch_runtime():
    torch = pytest.importorskip('torch')
    threads = torch.get_num_threads()
    torch.set_num_threads(1)
    try:
        yield torch
    finally:
        torch.set_num_threads(threads)


def test_config_and_feature_count_contract(tmp_path):
    defaults = CNN1DConfig(kind='cnn1d', epochs=1)
    assert defaults.conv_channels == [16, 32] and defaults.kernel_sizes == [5, 3]
    for kernels, channels, message in [([4], [4], '奇数'), ([3, 5], [4], '长度')]:
        with pytest.raises(ValueError, match=message):
            CNN1DConfig(kind='cnn1d', epochs=1, kernel_sizes=kernels, conv_channels=channels)
    body = config_for(tmp_path)
    for step in [dict(op='pca', n_components=3), dict(op='band_aggregate', mode='count', target_bands=3),
                 dict(op='band_select', method='spa', top_k=3)]:
        with pytest.raises(ValueError, match='至少需要 4'):
            ExperimentConfig.model_validate({**body, 'model': CPU, 'preprocessing': [step]})
    with pytest.raises(DataError, match='至少需要 4'):
        cnn1d.SpectralCNN1DClassifier().fit(np.zeros((2, 3)), [3, 7])
    with pytest.raises(DataError, match='至少需要两条'):
        cnn1d.SpectralCNN1DClassifier().fit(np.zeros((1, 4)), [3])
    with pytest.raises(DataError, match='二维实数'):
        cnn1d.SpectralCNN1DClassifier().fit(np.zeros((2, 4), dtype=complex), [3, 7])


@pytest.mark.parametrize(('channels', 'kernels'), [([4], [3]), ([16, 32], [5, 3]), ([4, 8, 12], [3, 5, 7])])
def test_layout_balanced_tiny_batches_and_reproducibility(torch_runtime, monkeypatch, tmp_path, channels, kernels):
    rng = np.random.default_rng(9)
    X = rng.normal(1e4, 140., (9, 7))
    X[:, 0] = 100.
    y = np.array([1]*7 + [8]*2)
    args = dict(conv_channels=channels, kernel_sizes=kernels, device='cpu', epochs=2, batch_size=4,
                class_weight='balanced')
    real_loss = torch_runtime.nn.CrossEntropyLoss
    weights = []

    def criterion(*args, weight=None, **kwargs):
        weights.append(weight.cpu().numpy().copy())
        return real_loss(*args, weight=weight, **kwargs)

    monkeypatch.setattr(torch_runtime.nn, 'CrossEntropyLoss', criterion)
    original = cnn1d.SpectralCNN1DClassifier(**args).fit(X, y, classes=[8, 1])
    repeat = cnn1d.SpectralCNN1DClassifier(**args).fit(X, y, classes=[8, 1])
    scores = original.decision_function(X)
    assert scores.shape == (9, 2) and scores.dtype == np.float64
    assert not original._network.training and '9 条' in original.fit_warnings_[0]
    np.testing.assert_array_equal(original.classes_, [8, 1])
    np.testing.assert_allclose(weights[0], [9/4, 9/14])
    np.testing.assert_array_equal(original.x_mean_, X.mean(axis=0))
    assert original.x_std_[0] == 1
    assert sum(isinstance(layer, torch_runtime.nn.Conv1d) for layer in original._network) == len(channels)
    np.testing.assert_array_equal(scores, repeat.decision_function(X))
    path = tmp_path/'cnn.joblib'
    joblib.dump(original, path)
    reloaded = joblib.load(path)
    assert reloaded._network is None
    assert all(isinstance(weight, np.ndarray) for weight in reloaded.weights_.values())
    np.testing.assert_array_equal(reloaded.decision_function(X), scores)


def test_training_checks_cancellation(torch_runtime):
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 3:
            raise DataError('EXPERIMENT_CANCELLED', '测试取消')

    model = cnn1d.SpectralCNN1DClassifier(device='cpu', epochs=3)
    with pytest.raises(DataError) as error:
        model.fit(np.ones((4, 5)), [1, 3, 1, 3], check=check)
    assert error.value.code == 'EXPERIMENT_CANCELLED' and len(calls) == 3
    assert not hasattr(model, 'weights_')


def test_missing_torch_and_cuda_have_bounded_errors(monkeypatch):
    real_import = builtins.__import__

    def missing(name, *args, **kwargs):
        if name == 'torch':
            raise ImportError(r'C:\private\dependency')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', missing)
    with pytest.raises(DataError, match='install_sam') as error:
        cnn1d.require_torch()
    assert error.value.code == 'CNN1D_RUNTIME_UNAVAILABLE'
    assert safe_error(error.value)['detail'] == cnn1d.RUNTIME_UNAVAILABLE

    from types import SimpleNamespace
    runtime = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
    assert cnn1d.resolve_device(runtime, 'auto') == 'cpu'
    with pytest.raises(DataError, match='CUDA GPU'):
        cnn1d.resolve_device(runtime, 'cuda')


@pytest.mark.parametrize('kind', ['npz', 'envi', 'csv'])
def test_unified_training_archive_inference_and_reports(torch_runtime, csv_env, tmp_path, kind):
    app, worker, caller = csv_env
    owner = caller.session_id
    dialogue = app.state.agent_tools.experiment_dialogue
    service = dialogue.service
    prep = [dict(op='band_aggregate', mode='count', target_bands=4)]
    if kind == 'csv':
        table = publish(csv_env, tmp_path, group='source', axis=np.arange(1100., 1145., 5.))
        prepare_from_csv(dialogue, worker.paths, owner, table)
        split_csv(dialogue, worker.paths, owner, test_numbers=[5, 6])
        view = dialogue.update(owner, DraftUpdate(expected_revision=dialogue._read(owner)['revision'],
                                                   model=CPU, preprocessing=prep))
        assert view['can_run']
        token = str(uuid4())
        dialogue.presented(owner, token)
        task = dialogue.tasks.submit_action(owner, str(uuid4()), revision=view['revision'], review_token=token)
        state = wait_task(dialogue.tasks, owner, task['task_id'])
        assert state['status'] == 'succeeded', state
        result = service.get(state['experiment_id'])
    else:
        body = roi_config(tmp_path).model_dump() if kind == 'envi' else config_for(tmp_path)
        config = ExperimentConfig.model_validate({**body, 'model': CPU, 'preprocessing': prep})
        result = service.run(config)
    identifier = result['experiment_id']
    assert result['score_definition'] == 'uncalibrated_cnn_logit'
    assert result['environment']['cnn1d_device'] == 'cpu'
    assert result['environment']['torch'] == str(torch_runtime.__version__)
    centers = [1105., 1117.5, 1127.5, 1137.5]
    assert result['processed_wavelengths_nm'] == centers
    assert 'wavelength_importance' not in result
    model = service.archive.load_model(identifier)
    assert wavelength_importance(model.estimator, centers, model.config.classes) is None
    assert cnn1d.NO_LINEAR_WEIGHTS in service.artifact(identifier, 'report.html').read_text('utf-8')
    with (np.load(service.artifact(identifier, 'test_prepared.npz')) as data,
          np.load(service.artifact(identifier, 'test_predictions.npz')) as predictions):
        X, axis = data['X'], data['wavelengths_nm']
        expected = predictions['prediction']
        np.testing.assert_array_equal(model.decision_function(X, axis), predictions['responses'])
        np.testing.assert_array_equal(model.predict(X, axis), expected)

    if kind == 'envi':
        spec = config.test
        infer = dict(kind='envi', paths=[spec.members[0].header_path], wavelength_unit='nm',
                     mapping_window_nm=spec.mapping_window_nm, nearest_tolerance_nm=spec.nearest_tolerance_nm,
                     quality=spec.quality.model_dump())
    elif kind == 'csv':
        path = tmp_path/'unlabelled.csv'
        columns = [f'b{i}' for i in range(len(axis))]
        np.savetxt(path, X, delimiter=',', header=','.join(columns), comments='')
        infer = dict(kind='csv', paths=[str(path)], spectral_columns=columns, wavelengths_nm=axis.tolist())
    else:
        path = tmp_path/'unlabelled.npz'
        np.savez(path, X=X, waves=axis)
        infer = dict(kind='npz', paths=[str(path)], spectra_key='X', wavelengths_key='waves',
                     input_stage='spectra', neighborhood=1, evaluation_unit='spectrum')
    inference = dialogue.inference.service
    request = InferenceConfig(model_id=identifier, input=infer)
    run = inference.submit(owner, request, inference.inspect(request))['inference_run_id']
    status = wait(inference, identifier, run)
    assert status['status'] == 'succeeded', status
    assert inference.result(identifier, run)['score_definition'] == 'uncalibrated_cnn_logit'
    if kind == 'csv':
        with inference.artifact(identifier, run, '0.csv').open(encoding='utf-8-sig', newline='') as stream:
            actual = [int(row['class_id']) for row in csv.DictReader(stream)]
    else:
        with np.load(inference.artifact(identifier, run, '0.npz')) as predictions:
            if kind == 'envi':
                mask = predictions['valid_mask']
                assert mask.all()
                actual = predictions['prediction_map'][mask]
                expected = expected[:mask.sum()]
            else:
                actual = predictions['prediction']
    np.testing.assert_array_equal(actual, expected)

    if kind == 'npz':
        script = ScriptedModel(enable_kit('results'),
                               tool('experiments.explain_result', {'topic':'coefficients','experiment_id':identifier}))
        events = list(machine_for(app, owner, script).message(content='解读归档实验的关键波段'))
        assert any(cnn1d.NO_LINEAR_WEIGHTS in str(row) for _, row in events), events


def test_dialogue_prompts_for_epochs(application, tmp_path):
    dialogue, owner, *_ = grouped_draft(application, tmp_path)
    revision = dialogue.view(owner)['revision']
    response = ScriptedModel(tool('experiments.draft_update', dict(expected_revision=revision, model={'kind':'cnn1d'})))
    events = list(machine_for(application, owner, response).message(content='模型改用 1D-CNN'))
    assert dialogue._read(owner)['document']['model'] == {'kind':'cnn1d'}
    assert any('训练轮数' in str(row) for _, row in events)
    assert not dialogue.view(owner)['can_run']
    view = dialogue.update(owner, DraftUpdate(expected_revision=revision+1, model={'epochs':4}))
    assert view['can_run'] and '1D-CNN：训练轮数 4' in view['plan']


def test_study_candidate_selection_and_adoption(torch_runtime, application, tmp_path):
    dialogue, owner, _, holdout = grouped_draft(application, tmp_path)
    assert study.classifier_options('模型候选：一维卷积')[0] == ['cnn1d']
    assert not study.classifier_settings({})[1]
    spec = dict(folds=2, profiles=['raw'], normalizations=['none'], center=False, model_kinds=['cnn1d'],
                cnn_epochs=[2], cnn_learning_rates=[.002])
    StudySpec.model_validate(spec)
    baseline, _ = dialogue.study.prepare_structured(owner, str(uuid4()), dict(
        folds=2, profiles=['raw'], normalizations=['none'], center=False), structured=True)
    assert 'PLS-DA 潜变量' in baseline and '1D-CNN' not in baseline
    dialogue.update(owner, DraftUpdate(expected_revision=dialogue.view(owner)['revision'], model=CPU))
    holdout.rename(hidden := holdout.with_suffix('.hidden'))
    try:
        _, card = dialogue.study.prepare_structured(owner, str(uuid4()), spec, structured=True)
        task = dialogue.study.submit_action(owner, str(uuid4()), card['study_preview_id'])
        status = until(dialogue.study, owner, task['study_id'])
        assert status['status'] == 'succeeded', status
        result = dialogue.study.result(owner, task['study_id'])
    finally:
        hidden.rename(holdout)
    candidate = next(row for row in result['candidates'] if row['id'] == result['best'])
    assert candidate['model_kind'] == 'cnn1d' and candidate['model_label'] == '1D-CNN · 2 轮 · lr=0.002'
    dialogue.study.adopt(owner, task['study_id'], candidate['id'])
    assert dialogue.view(owner)['can_run']
    document = dialogue._read(owner)['document']
    assert document['model'] == candidate['model_params']
    inherited, _ = dialogue.study.prepare_structured(owner, str(uuid4()), dict(folds=2, profiles=['raw'],
        normalizations=['none'], center=False), structured=True)
    assert '1D-CNN · 2 轮 · lr=0.002' in inherited

    options = study.classifier_settings(spec, current_model={**CPU,'dropout':.4})[1]
    assert options[0]['conv_channels'] == [4] and options[0]['dropout'] == .4
