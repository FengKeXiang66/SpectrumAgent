"""Physical wavelength exclusions shared by draft, CV, training and model replay."""
from uuid import uuid4

import numpy as np
import pytest
from scipy.signal import savgol_filter

from spectrumagent.data import DataError
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments.inputs import mapping_weights, map_spectra
from spectrumagent.experiments.schema import ExperimentConfig, retained_bands
from spectrumagent.experiments.csv_training import prepare_from_csv, split_csv
from test_csv_unified_workflow import csv_env, publish
from test_sample_evaluation import roi_config
from test_experiment_conversation import application, workspace, ScriptedModel, session_for, tool
from test_experiment_inference import input_file, wait
from test_experiment_study import grouped_draft, until
from test_experiments import config_for
from test_regression_workflow import _submit_confirmed_inference
from test_workspace_training import imported


def mask(a, b):
    return [dict(start_nm=a, stop_nm=b)]


def test_physical_intervals_and_mapping():
    axis = np.linspace(874.92, 1701.41, 200)
    keep = retained_bands(axis, mask(1430, 1475)) & (axis >= 1000) & (axis <= 1685)
    np.testing.assert_array_equal(np.flatnonzero(keep), np.r_[31:134, 145:196])
    raw = np.array([[1., np.nan, 10000., 3.]])
    weights = mapping_weights([1, 2, 3, 4], [1, 4], 10, 0, mask(2, 3))
    with pytest.raises(DataError, match="没有可用通道"):
        mapping_weights([1, 2, 3], [4], 1, 10, mask(2, 3))
    np.testing.assert_array_equal(map_spectra(raw, 1, weights, masked=True), [[1., 3.]])


@pytest.mark.parametrize('excluded', [mask(1130, 1120), mask(1100, 1135), mask(800, 900)])
def test_invalid_exclusion(tmp_path, excluded):
    with pytest.raises(ValueError, match='屏蔽'):
        ExperimentConfig.model_validate(dict(config_for(tmp_path), excluded_ranges_nm=excluded))


def test_masked_sg_model_replay(application, tmp_path):
    body = config_for(tmp_path)
    sg = dict(op="savgol", window=3, polyorder=2, derivative=1, delta_nm=5.)
    body.update(preprocessing=[sg, dict(op='l2')], excluded_ranges_nm=mask(1115, 1125))
    with pytest.raises(ValueError, match='最短'):
        ExperimentConfig.model_validate(dict(body, preprocessing=[dict(sg, window=5)]))
    config = ExperimentConfig.model_validate(body)
    np.testing.assert_array_equal(config.wavelengths_nm, [1100, 1105, 1110, 1130, 1135, 1140])
    assert ExperimentConfig.model_validate(config.model_dump(mode="json")) == config
    service = application.state.experiments
    mid = service.run(config)["experiment_id"]
    assert '排除 3 个' in service.artifact(mid, "report.html").read_text("utf-8")
    model = service.archive.load_model(mid)
    path, X, waves = input_file(tmp_path)
    kept = X[:, [0, 1, 2, 6, 7, 8]]
    blocks = [savgol_filter(x, 3, 2, deriv=1, delta=5., axis=1) for x in np.split(kept, 2, axis=1)]
    expected = np.concatenate(blocks, axis=1)
    expected /= np.linalg.norm(expected, axis=1, keepdims=True)
    np.testing.assert_allclose(model.pipeline.transform(kept), expected)
    X[:, 3:6] = 1e8
    np.savez(path, X=X, wavelengths_nm=waves)
    owner = AgentStore(service.paths.database).create_session()["id"]
    dialogue = application.state.agent_tools.experiment_dialogue
    inf = dialogue.inference.service
    run = _submit_confirmed_inference(dialogue, owner, mid, path,
        dict(kind="npz", spectra_key="X", wavelengths_key="wavelengths_nm", input_stage="spectra",
             neighborhood=1, evaluation_unit="spectrum"))
    assert wait(inf, mid, run)["status"] == "succeeded"
    with np.load(inf.artifact(mid, run, "0.npz")) as pred:
        np.testing.assert_array_equal(pred["prediction"], model.predict(kept, config.wavelengths_nm))


def test_study_exclusion_and_clear(csv_env, tmp_path):
    dialogue, sid, *_ = grouped_draft(csv_env[0], tmp_path)
    view = dialogue.update(sid, DraftUpdate(expected_revision=1, excluded_ranges_nm=mask(1115, 1125)))
    assert '保留 6/9' in view['plan']
    receipt = dialogue.data_profiles.run(sid, 'active_draft')
    profile = dialogue.data_profiles.summary(sid, receipt['profile_id'])
    assert not profile['equidistant'] and profile['sg_ready']
    assert '按 2 段' in profile['sg_note'] and '最多 3' in profile['sg_note']
    reply, card = dialogue.study.prepare_structured(sid, str(uuid4()), dict(
        folds=3, profiles=['raw', 'sg1'], normalizations=['none'], components_min=1, components_max=1), structured=True)
    assert '保留 6/9' in reply
    task = dialogue.study.submit_action(sid, str(uuid4()), card['study_preview_id'])
    identifier = task['study_id']
    state = until(dialogue.study, sid, identifier)
    assert state['status'] == 'succeeded', state
    result = dialogue.study.result(sid, identifier)
    assert len(result['candidates']) == 2
    assert all(0 <= candidate['cv_f1'] <= 1 for candidate in result['candidates'])
    dialogue.study.adopt(sid, identifier, result['best'])
    assert '保留 6/9' in dialogue.view(sid)['plan']
    view = dialogue.update(sid, DraftUpdate(expected_revision=dialogue.view(sid)['revision'], excluded_ranges_nm=[]))
    assert '保留 6/9' not in view['plan']
    assert len(dialogue._config(dialogue._read(sid)).wavelengths_nm) == 9


def test_workspace_crop_and_mask(application, tmp_path):
    sid, dialogue, _ = imported(application, tmp_path)
    view = dialogue.update(sid, DraftUpdate(expected_revision=dialogue._read(sid)['revision'],
        axis=dict(kind='crop', start_nm=1010, stop_nm=1050),
        excluded_ranges_nm=mask(1020, 1020)+mask(1040, 1040)))
    assert '保留 3/5' in view['plan']
    config = dialogue._config(dialogue._read(sid), training_only=True)
    assert config.wavelengths_nm == [1010., 1030., 1050.]
    with pytest.raises(DataError, match='至少保留'):
        dialogue.update(sid, DraftUpdate(expected_revision=view['revision'], excluded_ranges_nm=mask(1010, 1050)))
    assert dialogue._read(sid)['revision'] == view['revision']

def test_dialogue_mask_and_receipt(application, tmp_path):
    dialogue, sid, *_ = grouped_draft(application, tmp_path)
    proposal = dict(expected_revision=1, excluded_ranges_nm=mask(1115, 1125))
    model = ScriptedModel(tool('experiments.draft_update', proposal))
    events = list(session_for(application, sid, model).message(content='训练时排除 1115–1125 nm 这段波长'))
    assert dialogue._read(sid)['document'].get('excluded_ranges_nm') == proposal['excluded_ranges_nm']
    assert any(row.get('tool') == 'experiments.draft_presentation' and '保留 6/9' in row['result_summary']['draft_summary']
               for event, row in events if event == 'step')
    schema = next(t['function']['parameters'] for t in model.requests[0][1] if t['function']['name'] == 'experiments.draft_update')
    assert 'excluded_ranges_nm' in schema['properties']

def test_envi_train_and_predict_masked(application, tmp_path):
    dialogue = application.state.agent_tools.experiment_dialogue
    service = dialogue.service
    body = roi_config(tmp_path).model_dump()
    config = ExperimentConfig.model_validate(dict(body, excluded_ranges_nm=mask(1115, 1125)))
    result = service.run(config)
    mid = result['experiment_id']
    with np.load(service.folder(mid) / 'test_prepared.npz') as prepared:
        assert prepared['X'].shape[1] == 6
    owner = AgentStore(service.paths.database).create_session()['id']
    spec = config.test
    run = _submit_confirmed_inference(dialogue, owner, mid, spec.members[0].header_path,
        dict(kind='envi', wavelength_unit='nm', foreground={'mode':'none'},
             mapping_window_nm=spec.mapping_window_nm, nearest_tolerance_nm=spec.nearest_tolerance_nm,
             quality=spec.quality.model_dump()))
    assert wait(dialogue.inference.service, mid, run)['status'] == 'succeeded'


def test_csv_mask_and_restore(csv_env, tmp_path):
    app, worker, caller = csv_env
    sid = caller.session_id
    dialogue = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source', axis=np.arange(1100., 1145., 5.))
    prepare_from_csv(dialogue, worker.paths, sid, table)
    split_csv(dialogue, worker.paths, sid, test_numbers=[5, 6])
    dialogue.update(sid, DraftUpdate(expected_revision=dialogue._read(sid)['revision'],
                                     excluded_ranges_nm=mask(1115, 1125)))
    dialogue.presented(sid, str(uuid4()))
    dialogue.run_confirmed(sid, '确认执行', str(uuid4()))
    dialogue.resume_training(sid, require_edit=True)
    saved = dialogue._read(sid)
    assert saved['run_status'] == 'succeeded'
    assert len(dialogue._config(saved).wavelengths_nm) == 6
    dialogue.update(sid, DraftUpdate(expected_revision=saved['revision'], excluded_ranges_nm=[]))
    assert len(dialogue._config(dialogue._read(sid)).wavelengths_nm) == 9
