"""Waveband binning, scientific axes and replay through the unified workflow."""
import csv
import json
from uuid import uuid4

import numpy as np
import pytest
from pydantic import ValidationError

from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.experiments.csv_training import prepare_from_csv, split_csv
from spectrumagent.experiments.inference import InferenceConfig
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.schema import BandAggregate, ExperimentConfig, aggregate_bins
from spectrumagent.operator_catalog import catalog, identity, parameter_model
from test_csv_unified_workflow import application, csv_env, publish, workspace
from test_experiment_conversation import ScriptedModel, session_for, tool, wait_task
from test_experiment_inference import wait
from test_experiment_study import grouped_draft, until
from test_experiments import config_for
from test_sample_evaluation import roi_config


def aggregate(**kwargs):
    return dict(op='band_aggregate', **kwargs)


@pytest.mark.parametrize(('params', 'groups', 'centers', 'mean', 'median'), [
    (dict(mode='count', target_bands=3), [[0, 1, 2], [3, 4, 5], [6, 7]],
     [910., 940., 965.], [4., 7., 8.], [2., 4., 8.]),
    (dict(mode='width_nm', width_nm=20., start_nm=908., stop_nm=968.), [[1, 2], [3, 4], [5, 6]],
     [915., 935., 955.], [5.5, 9.5, 5.], [5.5, 9.5, 5.]),
    (dict(mode='intervals', intervals=[[900., 920.], [950., 961.]]), [[0, 1, 2], [5, 6]],
     [910., 955.], [4., 5.], [2., 5.]),
])
@pytest.mark.parametrize('reducer', ['mean', 'median'])
def test_binning_modes_and_frozen_replay(params, groups, centers, mean, median, reducer):
    waves = np.arange(900., 980., 10.)
    X = np.array([[1., 2., 9., 4., 15., 2., 8., 8.]])
    step = BandAggregate.model_validate(aggregate(**params, reducer=reducer))
    assert aggregate_bins(waves, step) == (groups, centers)
    pipe = SpectralPipeline([step])
    expected = [mean if reducer == 'mean' else median]
    np.testing.assert_array_equal(pipe.fit_transform(X, wavelengths_nm=waves), expected)
    np.testing.assert_array_equal(pipe.transform(X + 2), np.asarray(expected) + 2)
    assert pipe.output_wavelengths(waves) == centers
    pipe.fitted[0] = None
    with pytest.raises(DataError, match='冻结'):
        pipe.output_wavelengths(waves)
    with pytest.raises(DataError, match='缺少'):
        pipe.transform(X)
    with pytest.raises(DataError, match='物理波长轴'):
        pipe.fit_transform(X)


def test_width_edges_and_empty_bins():
    step = BandAggregate.model_validate(aggregate(mode='width_nm', width_nm=.1))
    groups, centers = aggregate_bins([900.1, 900.2, 900.5, 900.6], step)
    assert groups == [[0], [1], [2, 3]]
    np.testing.assert_allclose(centers, [900.1, 900.2, 900.55], rtol=0, atol=1e-12)
    step = BandAggregate.model_validate(aggregate(mode='width_nm', width_nm=.1, stop_nm=900.59))
    assert aggregate_bins([900.1, 900.2, 900.5, 900.6], step) == ([[0], [1], [2]], [900.1, 900.2, 900.5])
    with pytest.raises(ValueError, match='须与输入波长有交集'):
        aggregate_bins([5., 6.], BandAggregate.model_validate(aggregate(mode='width_nm', width_nm=1., start_nm=7., stop_nm=9.)))


@pytest.mark.parametrize(('params', 'message'), [
    (dict(mode='count', target_bands=1), 'greater than or equal'),
    (dict(mode='count', target_bands=9), '小于输入波段数'),
    (dict(mode='count', target_bands=3, width_nm=5.), '与所选基准一致'),
    (dict(mode='width_nm', width_nm=80.), '至少两个非空'),
    (dict(mode='width_nm', width_nm=5., start_nm=1140., stop_nm=1120.), '起点须小于终点'),
    (dict(mode='intervals', intervals=[[1100., 1120.], [1110., 1130.]]), '严格不相交'),
    (dict(mode='intervals', intervals=[[1100., 1120.], [1120., 1130.]]), '严格不相交'),
    (dict(mode='intervals', intervals=[[1130., 1140.], [1100., 1120.]]), '按起点递增'),
    (dict(mode='intervals', intervals=[[1100., 1110.], [1102., 1102.]]), '起点须小于终点'),
    (dict(mode='intervals', intervals=[[1100., 1105.], [1106., 1109.]]), '内没有波段'),
])
def test_aggregate_config_rejects_invalid_geometry(tmp_path, params, message):
    with pytest.raises(ValidationError, match=message):
        ExperimentConfig.model_validate({**config_for(tmp_path), 'preprocessing': [aggregate(**params)]})


@pytest.mark.parametrize('prior', [dict(op='pca', n_components=5), dict(op='band_select', method='spa', top_k=5)])
def test_aggregate_requires_physical_axis(tmp_path, prior):
    with pytest.raises(ValidationError, match='须在 PCA 和波段选择前'):
        ExperimentConfig.model_validate({**config_for(tmp_path), 'preprocessing': [
            prior, aggregate(mode='count', target_bands=3),
        ]})


def test_sg_and_band_selection_validate_the_aggregated_axis(tmp_path):
    body = config_for(tmp_path)
    sg = dict(op='savgol', window=3, polyorder=2, derivative=1, delta_nm=15.)
    preprocessing = [aggregate(mode='count', target_bands=3), sg]
    config = ExperimentConfig.model_validate({**body, 'preprocessing': preprocessing})
    assert config.preprocessing[1].delta_nm == 15.
    with pytest.raises(ValidationError, match='聚合后的中心波长'):
        ExperimentConfig.model_validate({**body, 'preprocessing': [aggregate(mode='count', target_bands=4), sg]})
    with pytest.raises(ValidationError, match='SG窗口不得大于输入波段数'):
        ExperimentConfig.model_validate({**body, 'preprocessing': [preprocessing[0], {**sg, 'window': 5}]})
    with pytest.raises(ValidationError, match='top_k 不得超过输入波段数'):
        ExperimentConfig.model_validate({**body, 'preprocessing': [preprocessing[0],
            dict(op='band_select', method='spa', top_k=4)]})


def test_catalog_exposes_only_the_unified_aggregation_operator():
    row = next(row for row in catalog('experiments.pipeline') if row['op'] == 'band_aggregate')
    assert row['publication']['agent'] and not row['publication']['classification_editor']
    assert row['semantics']['output_axis'] == 'aggregated_physical_bands'
    assert any(item['field'] == 'axis_values' for item in row['input_conditions'])
    assert identity('band_aggregate', 1, adapter='experiments.pipeline')['canonical_id'] == 'spectral.band_aggregate'
    assert parameter_model('experiments.pipeline', 'band_aggregate') is BandAggregate
    assert all(row['op'] != 'band_aggregate' for row in catalog('spectral_tables.modeling'))


@pytest.mark.parametrize('kind', ['npz', 'envi', 'csv'])
def test_archive_and_unlabelled_inference(csv_env, tmp_path, kind):
    app, worker, caller = csv_env
    owner = caller.session_id
    dialogue = app.state.agent_tools.experiment_dialogue
    service = dialogue.service
    aggregation = aggregate(mode='count', target_bands=3, reducer='median')
    if kind == 'csv':
        axis = np.arange(1100., 1145., 5.)
        table = publish(csv_env, tmp_path, group='source', axis=axis)
        prepare_from_csv(dialogue, worker.paths, owner, table)
        split_csv(dialogue, worker.paths, owner, test_numbers=[5, 6])
        revision = dialogue._read(owner)['revision']
        view = dialogue.update(owner, DraftUpdate(expected_revision=revision, preprocessing=[aggregation]))
        token = str(uuid4())
        assert view['can_review'] and not view['can_run']
        assert dialogue.presented(owner, token)['can_run']
        task = dialogue.tasks.submit_action(owner, str(uuid4()), revision=view['revision'], review_token=token)
        task_status = wait_task(dialogue.tasks, owner, task['task_id'])
        assert task_status['status'] == 'succeeded', task_status
        result = service.get(task_status['experiment_id'])
    else:
        body = roi_config(tmp_path).model_dump() if kind == 'envi' else config_for(tmp_path)
        config = ExperimentConfig.model_validate({**body, 'preprocessing': [aggregation]})
        result = service.run(config)
    identifier = result['experiment_id']
    assert result['processed_wavelengths_nm'] == [1105., 1120., 1135.]
    importance = json.loads(service.artifact(identifier, 'wavelength_importance.json').read_bytes())
    assert importance['wavelengths_nm'] == result['processed_wavelengths_nm']
    curves = json.loads(service.artifact(identifier, 'curves.json').read_bytes())
    assert curves['test_processed']['axis'] == result['processed_wavelengths_nm']
    model = service.archive.load_model(identifier)
    assert model.pipeline.fitted[0] == {'groups': [[0, 1, 2], [3, 4, 5], [6, 7, 8]], 'centers_nm': [1105., 1120., 1135.]}
    with (np.load(service.artifact(identifier, 'test_prepared.npz')) as prepared,
          np.load(service.artifact(identifier, 'test_predictions.npz')) as predictions):
        X, axis = prepared['X'], prepared['wavelengths_nm']
        expected = predictions['prediction']
        np.testing.assert_array_equal(model.predict(X, axis), expected)

    if kind == 'envi':
        spec = config.test
        source = spec.members[0].header_path
        infer = dict(kind='envi', paths=[source], wavelength_unit='nm', foreground={'mode':'none'},
                     mapping_window_nm=spec.mapping_window_nm, nearest_tolerance_nm=spec.nearest_tolerance_nm,
                     quality=spec.quality.model_dump())
    elif kind == 'csv':
        path = tmp_path / 'unlabelled.csv'
        columns = [f'b{i}' for i in range(len(axis))]
        np.savetxt(path, X, delimiter=',', header=','.join(columns), comments='')
        infer = dict(kind='csv', paths=[str(path)], spectral_columns=columns, wavelengths_nm=axis.tolist())
    else:
        path = tmp_path / 'unlabelled.npz'
        np.savez(path, X=X, waves=axis)
        infer = dict(kind='npz', paths=[str(path)], spectra_key='X', wavelengths_key='waves',
                     input_stage='spectra', neighborhood=1, evaluation_unit='spectrum')

    inference = dialogue.inference.service
    request = InferenceConfig(model_id=identifier, input=infer)
    with pytest.raises(DataError) as exc:
        inference.submit(owner, request, inference.inspect(request))
    assert exc.value.code == 'INFERENCE_CONFIRMATION_REQUIRED'
    from test_regression_workflow import _submit_confirmed_inference
    path, = infer.pop('paths')
    run = _submit_confirmed_inference(dialogue, owner, identifier, path, infer)
    status = wait(inference, identifier, run)
    assert status['status'] == 'succeeded', status
    assert 'accuracy' not in inference.result(identifier, run)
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


def test_study_can_score_and_adopt_current_aggregation(application, tmp_path):
    dialogue, owner, _, holdout = grouped_draft(application, tmp_path)
    step = aggregate(mode='count', target_bands=3)
    view = dialogue.update(owner, DraftUpdate(expected_revision=dialogue.view(owner)['revision'], preprocessing=[step]))
    assert view['can_study'] and not view['can_run']
    # No candidate, including current preprocessing, can read the holdout.
    hidden = holdout.with_suffix('.hidden')
    holdout.rename(hidden)
    try:
        _, card = dialogue.study.prepare_structured(owner, str(uuid4()), dict(
            folds=3, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1,
            include_current_preprocessing=True), structured=True)
        task = dialogue.study.submit_action(owner, str(uuid4()), card['study_preview_id'])
        identifier = task['study_id']
        state = until(dialogue.study, owner, identifier)
        assert state['status'] == 'succeeded', state
        result = dialogue.study.result(owner, identifier)
        choice = next(candidate for candidate in result['candidates']
                      if any(item['op'] == 'band_aggregate' for item in candidate['preprocessing']))
        assert 0 <= choice['cv_f1'] <= 1
    finally:
        hidden.rename(holdout)
    dialogue.study.adopt(owner, identifier, choice['id'])
    assert dialogue.view(owner)['can_review'] and not dialogue.view(owner)['can_run']
    assert dialogue._read(owner)['document']['preprocessing'][0] == step
    assert dialogue.tasks.latest(owner) is None


def test_main_loop_aggregation_draft_can_request_parameters_and_switch_mode(application, tmp_path):
    dialogue, owner, *_ = grouped_draft(application, tmp_path)

    def update(text, action, **fields):
        patch = {'expected_revision': dialogue.view(owner)['revision'], 'preprocessing_edit': {
            'action': action, 'step': aggregate(**fields)}}
        if action == 'update':
            patch['preprocessing_edit']['index'] = 2
        model = ScriptedModel(tool('experiments.draft_update', patch))
        events = list(session_for(application, owner, model).message(content=text))
        return next(row['result_summary'] for event, row in events
                    if event == 'step' and row['tool'] == 'experiments.draft_presentation')

    assert not update('加波段聚合', 'append')['draft_ready']
    assert '波段聚合基准' in dialogue.view(owner)['question']
    width = update('聚合用固定宽度 12 nm 取中位数，起点 1100 nm', 'update',
                   mode='width_nm', width_nm=12., start_nm=1100., reducer='median')
    assert width['draft_ready'] and '波段聚合（按宽度 12 nm，中位数 → 4 个波段）' in width['draft_summary']
    count = update('改为按目标波段数 3 聚合', 'update', mode='count', target_bands=3)
    assert count['draft_ready'] and '波段聚合（按目标波段数 3，中位数 → 3 个波段）' in count['draft_summary']
    assert dialogue._read(owner)['document']['preprocessing'][1] == aggregate(mode='count', reducer='median', target_bands=3)
    view = dialogue.update(owner, DraftUpdate(expected_revision=count['draft_revision'], preprocessing_edit={
        'action':'append', 'step':dict(op='savgol', window=3, polyorder=2, derivative=1)}))
    assert view['can_review'] and not view['can_run'] and view['auto_delta_nm'] == 15.
