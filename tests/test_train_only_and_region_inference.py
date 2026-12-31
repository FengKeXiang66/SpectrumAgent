"""Compatible train-only finalization (test_usage='none') and ENVI sub-region window inference."""
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image
import pytest
from spectral.io import envi

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.experiment_flow import archive_summary, comparison_answer, explain_result
from spectrumagent.agent.tools.experiment_inputs import archived_result_facts
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.agent.tools.inference import InferenceUpdate
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.data import DataError
from spectrumagent.experiments.results import ExperimentResults
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.experiments.session_state import snapshot
from spectrumagent.experiments import spatial_split
from test_data_intake import session
from test_experiment_conversation import (
    ScriptedModel, application, confirm_current, enable_kit, machine_for, tool, wait_task, workspace,
)
from test_experiment_inference import wait as wait_inference
from test_experiment_study import chat, until as until_study
from test_experiments import config_for
from test_ui_actions import action, send as send_http, step


def _single_per_class_envi_source(tmp_path, *, height=24, width=24):
    images = tmp_path / 'single_per_class_envi'
    images.mkdir()
    headers = []
    for idx, (stem, delta) in enumerate([
        ('huangqi_a', np.array([0.15, 0.12, 0.08, 0.02, -0.02, -0.04], dtype=np.float32)),
        ('huangqi_b', np.array([-0.03, -0.01, 0.04, 0.10, 0.14, 0.18], dtype=np.float32)),
    ]):
        header = images / f'{stem}.hdr'
        rng = np.random.default_rng(7 + idx)
        cube = rng.uniform(0.25, 0.35, (height, width, 6)).astype(np.float32) + delta
        envi.save_image(
            str(header),
            cube,
            ext='.dat',
            metadata={'wavelength': [1000, 1020, 1040, 1060, 1080, 1100], 'wavelength units': 'nm'},
        )
        headers.append(header)
    return headers, images


def _import_single_per_class(app, tmp_path, *, annotate_right_half=False):
    from spectrumagent.annotation.engines.superpixels import Parameters
    from spectrumagent.annotation.labels import SimpleLabelRequest

    headers, images = _single_per_class_envi_source(tmp_path)
    owner, send = session(app)
    reply, _ = send(f'导入 "{images}"')
    intake = reply['data_intake']['id']
    send(f'选择导入方式 {intake} 未标注')
    registry = app.state.dataset_registry
    sessions = app.state.annotation_sessions
    cubes = [row['id'] for row in registry.catalog()['datasets']]
    with connect_database(registry.database) as db:
        project = projects.current(db)
    store = LabelStore(registry.database)
    labels = [
        store.add(SimpleLabelRequest(project_id=project, name='pe', color_hex='#2288cc'))['id'],
        store.add(SimpleLabelRequest(project_id=project, name='pet', color_hex='#ee5522'))['id'],
    ]
    for cube_id, label_id in zip(cubes, labels):
        app.state.segmentation_resources.prepare(cube_id, Parameters(n_segments=4, pca_components=3))

        def mark(r0, r1, c0, c1):
            mask = np.zeros((24, 24), bool)
            mask[r0:r1, c0:c1] = True
            sessions.edit(cube_id, mask, action='confirm', label_id=label_id)

        # Left half (cols 0..12): four 5x4 non-touching annotated regions (supports 3x3 neighborhoods).
        mark(1, 6, 1, 5)
        mark(1, 6, 6, 10)
        mark(13, 18, 1, 5)
        mark(13, 18, 6, 10)
        if annotate_right_half:
            mark(1, 6, 13, 17)
            mark(1, 6, 18, 22)
            mark(13, 18, 13, 17)
            mark(13, 18, 18, 22)
        sessions.save(cube_id)
    from spectrumagent.experiments.workspace_training import prepare
    prepare(app.state.agent_tools.experiment_dialogue, registry, sessions, owner, cubes)
    return owner, headers[0], images, app.state.agent_tools.experiment_dialogue


def _run_official_envi_inference(dialogue, owner, model_id, header, *, region=None, reset=False):
    inf = dialogue.inference
    row = inf.read(owner)
    if reset or not row or row['run_id'] or not row['active']:
        if row and (row['run_id'] or not row['active']):
            inf.restart(owner)
        inf.capture(owner, f'用模型 {model_id} 推理 "{header}"')
    row = inf.read(owner)
    envi_input = {
        'kind': 'envi',
        'source_refs': ['I1'],
        'wavelength_unit': 'nm',
        'mapping_window_nm': 10.0,
        'nearest_tolerance_nm': 5.0,
        'quality': {'min_mean': 0.0, 'min_std': 0.0, 'max_zero_fraction': 1.0, 'saturation': None},
        'foreground': {'mode': 'none'},
    }
    if region is not None:
        envi_input['region'] = region
    inf.update(owner, InferenceUpdate(expected_revision=row['revision'], reset=reset, model_id=model_id, input=envi_input))
    review_turn = str(uuid4())
    view = inf.presented(owner, review_turn)
    return view, review_turn


def _send_authorized(application, monkeypatch, owner, text, confirm_text, *responses):
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})
    scripted = ScriptedModel(*responses)
    monkeypatch.setattr(application.state, 'agent_llm_factory', lambda session_id: scripted)
    events = send_http(client, owner, content=text)
    assert confirm_text not in str(events[-1]), events
    return events


def test_study_sampling_override_and_reuse(application, tmp_path, monkeypatch):
    from spectrumagent.experiments.service import write_json
    owner, _, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=False)
    application.state.agent_sessions.activate(owner)
    before = dialogue._read(owner)
    manager = dialogue.study
    manager.prepare_structured(owner, str(uuid4()), dict(folds=2, profiles=['raw'],
        normalizations=['l2'], components_min=1, components_max=1))
    for mode, size in [('block_5x5', 5), ('block_3x3', 3), ('inherit', 1)]:
        manager.prepare_structured(owner, str(uuid4()), dict(edit=True, sampling=mode))
        with connect_database(dialogue.database) as db:
            train = manager._active_preview(owner, db)['config']['train']
        assert train['neighborhood'] == size and train['non_overlapping'] == (size > 1)
    events = _send_authorized(
        application, monkeypatch, owner, '按标注区域平均取一条谱', '确认更新寻优预览',
        tool('experiments.study_prepare', dict(edit=True, sampling='region_mean')),
    )
    assert any(event.get('tool') == 'experiments.study_preview' for event in events), events
    assert dialogue._read(owner) == before
    confirm_current(application, owner, 'study')
    study_id = manager.latest(owner)['study_id']
    state = until_study(manager, owner, study_id)
    assert state['status'] == 'succeeded', state
    assert dialogue._read(owner)['document'] == before['document']
    manager.adopt(owner, study_id, None)
    assert dialogue._read(owner)['document']['train']['region_method'] == 'region_mean'
    # Simulate a terminal cancelled task with an intact, integrity-checked plan.
    folder = manager.folder(study_id)
    write_json(folder / 'status.json', dict(manager.status(owner, study_id), status='cancelled'))
    with connect_database(dialogue.database) as db:
        db.execute("UPDATE study_task SET status='cancelled' WHERE study_id=?", (study_id,))
    events = _send_authorized(
        application, monkeypatch, owner, '沿用上次取消的候选配置重新寻优', '确认更新寻优预览',
        tool('experiments.session_summary', {}),
        tool('experiments.study_prepare', dict(reuse_study_id=study_id)),
    )
    with connect_database(dialogue.database) as db:
        draft = manager._active_preview(owner, db)
    assert draft and draft['id'] != study_id, events
    assert draft['spec']['sampling'] == 'region_mean' and draft['options']['folds'] == 2
    assert manager.status(owner, study_id)['status'] == 'cancelled'
    (folder / 'plan.json').write_bytes(b'{}')
    with pytest.raises(DataError, match='核验'):
        manager.prepare_structured(owner, str(uuid4()), dict(reuse_study_id=study_id))


def test_train_only_parameter_preview(application, tmp_path):
    from spectrumagent.experiments import image_preview
    owner, _, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=False)
    application.state.agent_sessions.activate(owner)
    changes = dict(extraction=dict(region_method='region_mean', neighborhood=None, sampling_stride=None))
    assert not image_preview.preview(dialogue, owner, mode='keep', changes=changes)['can_apply']
    dialogue.update(owner, DraftUpdate(expected_revision=dialogue._read(owner)['revision'], test_usage='none'))
    events = chat(application, owner, '预检区域取谱',
                  tool('experiments.workspace_split_preview', dict(mode='keep', changes=changes)))
    with connect_database(dialogue.database) as db:
        card = image_preview.latest(db, owner)
    assert card.get('can_apply'), (card.get('issue'), events)
    image_preview.apply(dialogue, owner, card['split_preview_id'])
    doc = dialogue._read(owner)['document']
    assert doc['test_usage'] == 'none' and not doc.get('test')
    assert doc['train']['region_method'] == 'region_mean' and doc['train']['neighborhood'] == 1


def test_single_image_train_only_study_finalize_and_subregion_inference(application, tmp_path, monkeypatch):
    owner, header, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=False)
    application.state.agent_sessions.activate(owner)
    database = dialogue.database
    with connect_database(database) as db:
        project = projects.current(db)

    # 1. Default standard preserved: without test set, Study works, formal training stays blocked.
    view = dialogue.view(owner)
    assert view['can_study'] is True
    assert view['can_review'] is False and view['can_run'] is False
    assert snapshot(database, owner, project_id=project)['training_draft']['needs_test'] is True

    # 2. Run Study CV without any test set and adopt best candidate.
    _send_authorized(
        application,
        monkeypatch,
        owner,
        '准备两折寻优',
        '确认更新寻优预览',
        enable_kit('experiment', 'study'),
        tool('experiments.study_prepare', {'folds': 2, 'components_min': 1, 'components_max': 2}),
    )
    confirm_current(application, owner, 'study')
    study_id = dialogue.study.latest(owner)['study_id']
    assert until_study(dialogue.study, owner, study_id)['status'] == 'succeeded'
    _send_authorized(
        application,
        monkeypatch,
        owner,
        '采用最佳候选',
        '确认采用寻优候选',
        enable_kit('experiment', 'study'),
        tool('experiments.study_adopt', dict(study_id=study_id,
            candidate_id=dialogue.study.result(owner, study_id)['best'])),
    )
    # Still blocked by default until user explicitly opts into test_usage='none'.
    assert dialogue.view(owner)['can_review'] is False

    # 3. Explicitly opt into train-only finalization (test_usage='none') and confirm formal training.
    rev = dialogue._read(owner)['revision']
    dialogue.update(owner, DraftUpdate(expected_revision=rev, test_usage='none'))
    state = snapshot(database, owner, project_id=project)
    assert state['training_draft']['needs_test'] is False
    presented = dialogue.presented(owner, str(uuid4()))
    assert presented['can_review'] is True and presented['can_run'] is True
    assert '不设测试集' in presented['plan']

    confirm_current(application, owner)
    task = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    model_id = task['experiment_id']
    record = dialogue.service.get(model_id)
    assert record['config']['test'] is None
    assert record['config']['test_usage'] == 'none'
    assert set(record['metrics']) == {'train'}
    assert record['split_checks']['status'] == 'no_test'

    # 4. Downstream archive/report/result/comparison helpers all tolerate missing test metrics cleanly.
    results = ExperimentResults(dialogue)
    summary = results.summary(owner, experiment_id=model_id)
    assert set(summary['metrics']) == {'train'}
    report_html = results.export(owner, None, 'report', experiment_id=model_id).decode('utf-8')
    assert '仅训练拟合定型（无留出测试集）' in report_html
    assert results.export(owner, None, 'bundle', experiment_id=model_id)
    assert dialogue.service.archive.item(model_id)['test_usage'] == 'none'
    assert '无留出测试集' in archive_summary(record)
    assert '无留出测试集' in explain_result(dialogue, owner, '解释结果', experiment_id=model_id)
    assert set(archived_result_facts(record)['metrics']) == {'train'}

    # Compare train-only archive with a regular with-test archive without crashing.
    other_dir = tmp_path / 'other_exp'
    other_dir.mkdir()
    other_body = config_for(other_dir)
    other_id = dialogue.service.run(ExperimentConfig.model_validate(other_body))['experiment_id']
    comp = dialogue.compare(model_id, other_id)
    assert comp['comparable'] is False
    assert '无留出测试集' in comparison_answer(comp)

    # 5a. Sub-region ENVI inference on right half (unannotated region, col 8..16): probe + infer.
    inf = dialogue.inference
    inf.capture(owner, f'用模型 {model_id} 推理 "{header}"')
    inf.update(
        owner,
        InferenceUpdate(
            expected_revision=inf.read(owner)['revision'],
            model_id=model_id,
            input={
                'kind': 'envi',
                'source_refs': ['I1'],
                'wavelength_unit': 'nm',
                'mapping_window_nm': 10.0,
                'nearest_tolerance_nm': 5.0,
                'quality': {'min_mean': 0.0, 'min_std': 0.0, 'max_zero_fraction': 1.0, 'saturation': None},
                'region': {'mode': 'split', 'axis': 'vertical', 'position': 0.5, 'side': 'after'},
            },
        ),
    )
    probe = inf.probe(owner)
    assert probe['width'] == 12  # Probed strictly inside right-half window!

    view, review_turn = _run_official_envi_inference(
        dialogue,
        owner,
        model_id,
        header,
        region={'mode': 'split', 'axis': 'vertical', 'position': 0.5, 'side': 'after'},
    )
    assert view['can_run'] is True, view
    assert '行 0–24，列 12–24' in view['plan'] and '与模型训练标注区无像元重叠' in view['plan']
    run_id = inf.confirm_action(
        owner,
        str(uuid4()),
        revision=inf.read(owner)['revision'],
        review_token=review_turn,
    )['inference_run_id']
    assert wait_inference(inf.service, model_id, run_id)['status'] == 'succeeded'
    inf_result = inf.service.result(model_id, run_id)
    file_row = inf_result['files'][0]
    assert file_row['shape'] == [24, 12] and file_row['total'] == 288
    assert file_row['region'] == {
        'mode': 'split',
        'row_start': 0,
        'row_end': 24,
        'col_start': 12,
        'col_end': 24,
        'full_shape': [24, 24],
        'shape': [24, 12],
        'training_overlap_pixels': 0,
    }
    # Output staining map and input preview are strictly cropped to (width=12, height=24).
    with Image.open(inf.service.artifact(model_id, run_id, '0.png')) as staining_map:
        assert staining_map.size == (12, 24)
    with Image.open(inf.service.artifact(model_id, run_id, '0_input.png')) as input_preview:
        assert input_preview.size == (12, 24)
    with np.load(inf.service.artifact(model_id, run_id, '0.npz')) as arrays:
        assert arrays['prediction_map'].shape == (24, 12)
        assert arrays['valid_mask'].shape == (24, 12)
        np.testing.assert_array_equal(arrays['crop_box'], [0, 24, 12, 24])
        np.testing.assert_array_equal(arrays['full_shape'], [24, 24])
    assert inf.service.prepare_report(model_id, run_id) == {'ready': True}
    inf_report = (inf.service.folder(model_id, run_id) / 'report.html').read_text('utf-8')
    assert '行 0–24，列 12–24' in inf_report and '与训练标注区无重叠' in inf_report

    # 5b. Box region intentionally overlapping left training annotations surfaces overlap count.
    view_overlap, review_turn_overlap = _run_official_envi_inference(
        dialogue,
        owner,
        model_id,
        header,
        region={'mode': 'box', 'row_start': 0, 'row_end': 24, 'col_start': 6, 'col_end': 20},
    )
    assert view_overlap['can_run'] is True
    assert '像元重叠' in view_overlap['plan']
    run_box = inf.confirm_action(
        owner,
        str(uuid4()),
        revision=inf.read(owner)['revision'],
        review_token=review_turn_overlap,
    )['inference_run_id']
    assert wait_inference(inf.service, model_id, run_box)['status'] == 'succeeded'
    box_row = inf.service.result(model_id, run_box)['files'][0]
    assert box_row['shape'] == [24, 14] and box_row['region']['training_overlap_pixels'] > 0
    with Image.open(inf.service.artifact(model_id, run_box, '0.png')) as staining_box:
        assert staining_box.size == (14, 24)

    # 5c. Resetting region with mode='full' returns to full 24x24 image inference.
    view_full, review_turn_full = _run_official_envi_inference(
        dialogue, owner, model_id, header, region={'mode': 'full'},
    )
    assert view_full['can_run'] is True
    run_full = inf.confirm_action(
        owner,
        str(uuid4()),
        revision=inf.read(owner)['revision'],
        review_token=review_turn_full,
    )['inference_run_id']
    assert wait_inference(inf.service, model_id, run_full)['status'] == 'succeeded'
    full_row = inf.service.result(model_id, run_full)['files'][0]
    assert full_row['shape'] == [24, 24] and 'region' not in full_row

    # 5d. Requesting model_holdout on a model without a spatial split fails explicitly (never falls back).
    view_invalid, _ = _run_official_envi_inference(
        dialogue, owner, model_id, header, region={'mode': 'model_holdout'},
    )
    assert view_invalid['can_run'] is False
    assert '图内空间分界线' in view_invalid['question']


@pytest.mark.parametrize('drop_test_eval', [False, True])
def test_single_image_spatial_split_model_holdout_inference_and_boundary_isolation(
    application, tmp_path, drop_test_eval,
):
    owner, header, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=True)
    application.state.agent_sessions.activate(owner)
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})

    # Apply vertical spatial split at 50% of image width (left=train, right=held-out test).
    model = ScriptedModel(tool('experiments.workspace_split', {
        'spatial': dict(axis='vertical', basis='image', position=0.5, test_side='after'),
    }))
    list(machine_for(application, owner, model).message(content='按原图右半边留出'))
    card = spatial_split.latest(dialogue, owner, dialogue._read(owner)['revision'])
    action(client, owner, 'spatial_apply', preview_id=card['spatial_id'])

    # Study overrides operate on the existing training regions, never on the holdout.
    original = dialogue._read(owner)
    dialogue.study.prepare_structured(owner, str(uuid4()), dict(
        folds=2, profiles=['raw'], components_min=1, components_max=1,
        sampling='region_median' if drop_test_eval else 'eroded_mean'))
    with connect_database(dialogue.database) as db:
        draft = dialogue.study._active_preview(owner, db)
    assert draft['grouping'] == 'region' and 'test' not in draft['config']
    assert draft['config']['train']['evaluation_unit'] == 'region'
    from spectrumagent.experiments.schema import RegionSplit
    assert [m['region_split'] for m in draft['config']['train']['members']] == [
        RegionSplit.model_validate(m['region_split']).model_dump(mode='json')
        for m in original['document']['train']['members']]
    assert dialogue._read(owner)['document'] == original['document']
    dialogue.study.cancel_preview(owner)

    # Use 3x3 neighborhood to verify strict sub-window boundary isolation (no cross-border reads).
    rev = dialogue._read(owner)['revision']
    patch = {'expected_revision': rev, 'train': {'kind': 'roi_images', 'neighborhood': 3}}
    if drop_test_eval:
        patch['test_usage'] = 'none'
    dialogue.update(owner, DraftUpdate.model_validate(patch))

    presented = dialogue.presented(owner, str(uuid4()))
    assert presented['can_run'] is True
    confirm_current(application, owner)
    task = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    model_id = task['experiment_id']
    record = dialogue.service.get(model_id)
    if drop_test_eval:
        assert record['config']['test'] is None and record['config']['test_usage'] == 'none'
        # Training-side spatial split MUST stay frozen (never merged with held-out right half!).
        assert record['config']['train']['members'][0]['region_split']['spatial']['test_side'] == 'after'
        assert set(record['metrics']) == {'train'}
    else:
        assert record['config']['test'] is not None and set(record['metrics']) == {'train', 'test'}

    # Inherit the model's frozen held-out test side automatically via mode='model_holdout'.
    view, review_turn = _run_official_envi_inference(
        dialogue, owner, model_id, header, region={'mode': 'model_holdout'},
    )
    assert view['can_run'] is True, view
    assert '行 0–24，列 12–24' in view['plan'] and '与模型训练标注区无像元重叠' in view['plan']
    inf = dialogue.inference
    run_id = inf.confirm_action(
        owner,
        str(uuid4()),
        revision=inf.read(owner)['revision'],
        review_token=review_turn,
    )['inference_run_id']
    assert wait_inference(inf.service, model_id, run_id)['status'] == 'succeeded'
    file_row = inf.service.result(model_id, run_id)['files'][0]
    assert file_row['shape'] == [24, 12]
    assert file_row['region']['mode'] == 'model_holdout'
    assert file_row['region']['training_overlap_pixels'] == 0
    with Image.open(inf.service.artifact(model_id, run_id, '0.png')) as staining_map:
        assert staining_map.size == (12, 24)
    with np.load(inf.service.artifact(model_id, run_id, '0.npz')) as arrays:
        reasons = arrays['exclusion_reason']
        assert reasons.shape == (24, 12)
        # Outer 1-pixel border (including col 0, adjacent to training side!) is image_boundary (4).
        assert np.all(reasons[:, 0] == 4) and np.all(reasons[:, -1] == 4)
        assert np.all(reasons[0, :] == 4) and np.all(reasons[-1, :] == 4)
        assert arrays['valid_mask'][1:-1, 1:-1].all()


def test_train_only_set_before_spatial_split_preserves_no_test_and_unified_labels(application, tmp_path):
    owner, header, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=True)
    application.state.agent_sessions.activate(owner)
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})

    # 1. Opt into test_usage='none' FIRST, then request spatial split preview.
    dialogue.update(owner, DraftUpdate(expected_revision=dialogue._read(owner)['revision'], test_usage='none'))
    model = ScriptedModel(tool('experiments.workspace_split', {
        'spatial': dict(axis='vertical', basis='image', position=0.5, test_side='after'),
    }))
    events = list(machine_for(application, owner, model).message(content='按整幅图纵向50%空间划分，右侧留出'))
    reply_text = events[-1][1].get('question') or events[-1][1].get('content') or ''
    assert '留出 8 个区域（不设测试集，留出区仅保留供推理）' in reply_text
    assert '测试 8 个区域' not in reply_text

    card = spatial_split.latest(dialogue, owner, dialogue._read(owner)['revision'])
    assert card['no_test'] is True

    # 2. Applying spatial split MUST keep test_usage='none' and test=None (never silently re-enable test set).
    action(client, owner, 'spatial_apply', preview_id=card['spatial_id'])
    doc = dialogue._read(owner)['document']
    assert doc['test_usage'] == 'none'
    assert doc.get('test') is None
    assert all(m['region_split']['role'] == 'train' and m['region_split'].get('spatial')
               for m in doc['train']['members'])

    # 3. Formal training generates spatial report maps with holdout-only captions (no "测试" labels).
    presented = dialogue.presented(owner, str(uuid4()))
    assert presented['can_run'] is True
    confirm_current(application, owner)
    task = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    model_id = task['experiment_id']
    record = dialogue.service.get(model_id)
    assert record['config']['test'] is None and record['config']['test_usage'] == 'none'
    assert set(record['metrics']) == {'train'}

    report_html = ExperimentResults(dialogue).export(owner, None, 'report', experiment_id=model_id).decode('utf-8')
    assert '右侧留出（不设测试集，可供推理）' in report_html
    assert '右侧测试' not in report_html

    # 4. model_holdout inference still inherits the frozen held-out right half cleanly.
    view, review_turn = _run_official_envi_inference(
        dialogue, owner, model_id, header, region={'mode': 'model_holdout'},
    )
    assert view['can_run'] is True, view
    assert '行 0–24，列 12–24' in view['plan'] and '与模型训练标注区无像元重叠' in view['plan']


def test_region_mean_train_only_spatial_split_envi_holdout_inference_and_draft_facts(application, tmp_path):
    from spectrumagent.agent.experiment_context import draft_metadata

    owner, header, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=True)
    application.state.agent_sessions.activate(owner)
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})

    # 1. Switch to train-only (test_usage='none') + region_mean extraction, then apply spatial split.
    dialogue.update(owner, DraftUpdate.model_validate({
        'expected_revision': dialogue._read(owner)['revision'],
        'test_usage': 'none',
        'train': {
            'kind': 'roi_images',
            'neighborhood': 1,
            'sampling_stride': 1,
            'non_overlapping': False,
            'max_per_class': None,
            'region_method': 'region_mean',
            'evaluation_unit': 'region',
        },
    }))
    model = ScriptedModel(tool('experiments.workspace_split', {
        'spatial': dict(axis='vertical', basis='image', position=0.5, test_side='after'),
    }))
    split_events = list(machine_for(application, owner, model).message(content='按原图纵向50%划分，右侧留出'))
    card = spatial_split.latest(dialogue, owner, dialogue._read(owner)['revision'])
    assert card, str(split_events)[-500:]
    action(client, owner, 'spatial_apply', preview_id=card['spatial_id'])

    # 2. Verify draft_get / prompt metadata explicitly reports held-out region counts and spatial holdout.
    for compact in (False, True):
        meta = draft_metadata(dialogue, owner, compact=compact)
        split_info = meta['image_split']
        assert split_info['shared_images'] is True
        assert split_info['training_regions'] == 8
        assert split_info['held_out_regions'] == 8
        assert split_info['held_out_purpose'] == 'inference_only'
        assert split_info['spatial_holdout_saved'] is True
        assert split_info['spatial_split'] == {
            'axis': 'vertical', 'basis': 'image', 'position': 0.5, 'test_side': 'after',
        }

    # 3. Formal training finishes as a region_mean train-only model; archived draft still exposes holdout facts.
    presented = dialogue.presented(owner, str(uuid4()))
    assert presented['can_run'] is True
    confirm_current(application, owner)
    task = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    model_id = task['experiment_id']
    record = dialogue.service.get(model_id)
    assert record['config']['test'] is None and record['config']['test_usage'] == 'none'
    assert record['config']['train']['evaluation_unit'] == 'region'
    assert record['config']['train']['region_method'] == 'region_mean'

    archived_meta = draft_metadata(dialogue, owner, compact=False)
    assert archived_meta['state'] == 'succeeded'
    assert archived_meta['image_split']['training_regions'] == 8
    assert archived_meta['image_split']['held_out_regions'] == 8
    assert archived_meta['image_split']['held_out_purpose'] == 'inference_only'
    assert archived_meta['image_split']['spatial_holdout_saved'] is True

    # Archive history_list must also surface spatial holdout availability for train-only models,
    # and input_inspect on an ENVI directory must steer inference callers to the inference kit.
    history = dialogue.history_list()
    assert history['item_1_experiment_id'] == model_id
    assert history['item_1_spatial_holdout_regions'] == 8
    assert history['item_1_model_holdout_available'] is True
    from spectrumagent.experiments.results import ExperimentResults
    from test_model_planning import stream
    other = application.state.agent_sessions.create()['id']
    summary = ExperimentResults(dialogue).summary(other, experiment_id=model_id)
    assert summary['model_holdout_available'] and summary['spatial_holdout_regions'] == 8
    model_stub = ScriptedModel()
    review = list(stream(application, other, {'ui_action':dict(kind='inference_from_holdout', model_id=model_id)},
                         model_stub, str(uuid4())))
    assert not model_stub.requests
    assert any(k == 'step' and v['tool']=='experiments.inference_presentation' for k,v in review), review[-1]
    selected = dialogue.inference.read(other)
    assert not selected['run_id'] and len(selected['sources']) == 2
    assert selected['document']['model_id'] == model_id
    assert selected['document']['input']['region'] == {'mode':'model_holdout'}
    local = application.state.agent_sessions.create()['id']
    events = list(stream(application, local, {'ui_action':dict(kind='inference_from_files', model_id=model_id,
                         paths=[str(header)])}, model_stub, str(uuid4())))
    assert not model_stub.requests and any(k == 'step' and v['tool']=='experiments.inference_presentation'
                                           for k,v in events), events[-1]
    config = dialogue.inference.config(local)
    assert config.model_id == model_id and config.input.kind == 'envi' and config.input.paths == [str(header)]
    assert config.input.mapping_window_nm == record['config']['train']['mapping_window_nm']
    assert not dialogue.inference.read(local)['run_id']
    from pathlib import Path
    dialogue.capture(owner, f'"{header.parent}"')
    envi_ref = next(k for k, v in dialogue._read(owner)['sources'].items() if Path(v) == header.parent.resolve())
    envi_inspect = dialogue.inspect(owner, envi_ref)
    assert envi_inspect['available'] is False and envi_inspect['kind'] == 'envi_directory'
    assert 'inference' in envi_inspect['detail'] and 'experiments.inference_inspect' in envi_inspect['detail']

    # 3b. Path-free inference: reserved_images on a holdout-only model surfaces its real error (not masked);
    #     ENVI region=model_holdout without attached paths auto-binds the archived model's original images.
    inf = dialogue.inference
    wrong_reserved = list(machine_for(application, owner, ScriptedModel(
        enable_kit('inference'),
        tool('experiments.inference_update', {
            'expected_revision': 0, 'reset': True, 'model_id': model_id,
            'input': {'kind': 'reserved_images'},
        }),
    )).message(content='用该模型对预留仅推理图片准备推理草稿'))
    assert wrong_reserved[-1][0] == 'clarify' and '没有预留仅推理整图' in wrong_reserved[-1][1]['question'], wrong_reserved
    assert not (inf.read(owner) or {}).get('document')

    def check_holdout_facts(messages):
        facts = next(json.loads(m['content']) for m in messages
                     if m['role'] == 'system' and '"model_inference_sources"' in m['content'])
        src = facts['model_inference_sources']['session_training']
        assert src['model_holdout_available'] is True and src['spatial_holdout_regions'] == 8
        return tool('experiments.inference_update', {
            'expected_revision': 0, 'model_id': model_id,
            'input': {'kind': 'envi', 'region': {'mode': 'model_holdout'}, 'foreground': {'mode': 'none'}},
        })

    path_free = list(machine_for(application, owner, ScriptedModel(
        enable_kit('inference'), check_holdout_facts,
    )).message(content='OK，就用这批留出区域建推理草稿'))
    pres_step = next(d['result_summary'] for e, d in path_free
                     if e == 'step' and d['tool'] == 'experiments.inference_presentation')
    pres_card = json.loads(pres_step['inference_card_json'])
    assert pres_card['ready'] is True and pres_card['checked_files'] == 2, pres_card
    bound = inf.read(owner)
    assert bound and len(bound['sources']) == 2 and bound['document']['input']['region'] == {'mode': 'model_holdout'}
    inf.cancel_draft(owner)
    inf.restart(owner)
    with connect_database(dialogue.database) as db:
        db.execute('DELETE FROM inference_draft WHERE session_id=?', (owner,))

    # 4. Never tune foreground on a holdout. Fixed ENVI inference still works with the region_mean note.
    model = ScriptedModel(
        tool('experiments.inference_get', {}),
        enable_kit('inference'),
        tool('experiments.inference_inspect', {'source_ref': 'I1'}),
        tool('experiments.inference_update', {
            'expected_revision': 1, 'model_id': model_id,
            'input': {
                'kind': 'envi', 'source_refs': ['I1'], 'wavelength_unit': 'nm',
                'mapping_window_nm': 10.0, 'nearest_tolerance_nm': 5.0,
                'quality': {'min_mean': 0.0, 'min_std': 0.0, 'max_zero_fraction': 1.0, 'saturation': None},
                'region': {'mode': 'model_holdout'},
            },
        }),
    )
    events = list(machine_for(application, owner, model).message(
        content=f'用模型 {model_id} 推理 "{header}"，只用原图空间分界线的留出侧'))
    assert any(e == 'step' and d['tool'] == 'experiments.inference_presentation'
               for e, d in events), str(events)[-800:]
    assert inf.read(owner)['run_id'] is None
    assert inf.read(owner)['document']['input']['region']['mode'] == 'model_holdout'
    snapshot = inf.read(owner)
    probe = inf.probe(owner)
    assert probe['brightness_preview'] and '开发验证' in probe['holdout_notice']
    assert inf.read(owner)['document'] == snapshot['document'] and not inf.read(owner)['review_turn']

    view, review_turn = _run_official_envi_inference(
        dialogue, owner, model_id, header, region={'mode': 'model_holdout'},
    )
    assert view['can_run'] is True, view
    assert '区域均值' in view['plan'] and '逐像元（1×1）' in view['plan']
    assert '逐像元（1×1）' in view['presentation']['science']
    group_fields = {
        field['label']: field['value']
        for group in view['presentation']['groups']
        for field in group['fields']
    }
    assert group_fields['评价单位'] == '标注区域（训练）→ 单像元染色（推理）'
    assert '留出侧矩形窗口' in group_fields['推理区域'] and '跨线标注' in group_fields['推理区域']

    run_id = inf.confirm_action(
        owner, str(uuid4()), revision=inf.read(owner)['revision'], review_token=review_turn,
    )['inference_run_id']
    assert wait_inference(inf.service, model_id, run_id)['status'] == 'succeeded'
    inf_result = inf.service.result(model_id, run_id)
    assert inf_result['evaluation_unit'] == 'region'
    assert '区域均值' in inf_result['training_unit_note'] and '逐像元（1×1）' in inf_result['training_unit_note']
    file_row = inf_result['files'][0]
    assert file_row['shape'] == [24, 12]
    assert file_row['region']['training_overlap_pixels'] == 0
    with Image.open(inf.service.artifact(model_id, run_id, '0.png')) as staining_map:
        assert staining_map.size == (12, 24)
    assert inf.service.prepare_report(model_id, run_id) == {'ready': True}
    inf_report = (inf.service.folder(model_id, run_id) / 'report.html').read_text('utf-8')
    assert inf_result['training_unit_note'] in inf_report
    explanation = explain_result(dialogue, owner, '解释推理结果', inference_only=True)
    assert inf_result['training_unit_note'] in explanation

    # 5. Pure tabular/NPZ spectrum models remain strictly rejected from ENVI pixel staining,
    #    and tampering an archived source image blocks path-free prepare_holdout with INFERENCE_SOURCE_CHANGED.
    npz_dir = tmp_path / 'npz_spectrum_model'
    npz_dir.mkdir()
    npz_model_id = dialogue.service.run(ExperimentConfig.model_validate(config_for(npz_dir)))['experiment_id']
    rejected_view, _ = _run_official_envi_inference(dialogue, owner, npz_model_id, header)
    assert rejected_view['can_run'] is False
    assert '不能直接冒充整图像元分类模型' in rejected_view['question']
    with pytest.raises(DataError, match='未记录图内空间分界线留出区'):
        inf.prepare_holdout(owner, npz_model_id)

    header.write_text(header.read_text('utf-8') + '\n', encoding='utf-8')
    tamper_owner, _ = session(application)
    with pytest.raises(DataError) as tampered:
        inf.prepare_holdout(tamper_owner, model_id)
    assert tampered.value.code == 'INFERENCE_SOURCE_CHANGED' and inf.read(tamper_owner) is None


def _held_out_draft(application, tmp_path, tmp_path_factory):
    registry = projects.Projects(application.state.agent_tools.experiment_dialogue.database)
    # Keep the segmentation cache's versioned filenames within Win32 path limits.
    registry.select(registry.create('留出核验', output_root=str(tmp_path_factory.mktemp('roi')))['id'])
    owner, header, _, dialogue = _import_single_per_class(application, tmp_path, annotate_right_half=True)
    application.state.agent_sessions.activate(owner)
    dialogue.update(owner, DraftUpdate(expected_revision=dialogue._read(owner)['revision'], test_usage='none'))
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})
    model = ScriptedModel(tool('experiments.workspace_split', {
        'spatial': dict(axis='vertical', basis='image', position=0.5, test_side='after'),
    }))
    list(machine_for(application, owner, model).message(content='按整幅图纵向50%空间划分，右侧留出'))
    card = spatial_split.latest(dialogue, owner, dialogue._read(owner)['revision'])
    action(client, owner, 'spatial_apply', preview_id=card['spatial_id'])
    assert card['test_regions'] == 8 and not dialogue._read(owner)['document'].get('test')
    return owner, header, dialogue


def test_holdout_profile(application, tmp_path, tmp_path_factory):
    owner, _, dialogue = _held_out_draft(application, tmp_path, tmp_path_factory)
    profiles = dialogue.data_profiles
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})
    events = action(client, owner, 'data_profile_run', source_kind='active_draft')
    training = step(events, 'experiments.data_profile_presentation')
    assert profiles.summary(owner, training['profile_id'])['total_count'] == 160
    model = ScriptedModel(tool('experiments.data_profile', {'source_kind': 'active_draft'}))
    events = list(machine_for(application, owner, model).message(content='查看当前训练侧的数据分布'))
    result = step([data for event, data in events if event == 'step'], 'experiments.data_profile_presentation')
    assert result['source_kind'] == 'active_draft' and result['total_count'] == 160
    with pytest.raises(DataError, match='图内留出'):
        profiles.run(owner, 'workspace_annotations')
    other, _ = session(application)
    with pytest.raises(DataError, match='图内留出'):
        profiles.run(other, 'workspace_annotations')


def test_holdout_pair(application, tmp_path, tmp_path_factory):
    owner, header, dialogue = _held_out_draft(application, tmp_path, tmp_path_factory)
    assert dialogue.presented(owner, str(uuid4()))['can_run']
    confirm_current(application, owner)
    task = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert task['status'] == 'succeeded'
    model_id = task['experiment_id']
    restored, _ = session(application)
    dialogue.resume_training(restored, archive_id=model_id)
    profiles = dialogue.data_profiles
    assert profiles.run(restored, 'active_draft')['total_count'] == 160
    with pytest.raises(DataError, match='图内留出'):
        profiles.run(restored, 'workspace_annotations')
    copied = tmp_path / 'copy' / header.name
    copied.parent.mkdir()
    copied.write_bytes(header.read_bytes())
    binary = header.with_suffix('.dat')
    dat = copied.with_suffix('.dat')
    dat.write_bytes(bytes(binary.stat().st_size))

    def review(path, region):
        sid, _ = session(application)
        view, token = _run_official_envi_inference(dialogue, sid, model_id, path, region=region)
        return sid, view, token

    holdout = {'mode': 'model_holdout'}
    _, wrong, _ = review(copied, holdout)
    assert not wrong['can_run'] and '原图' in wrong['question']
    box_sid, box, box_token = review(copied, dict(mode='box', row_start=0, row_end=24, col_start=12, col_end=24))
    assert box['can_run'] and '未核验' in box['plan'] and '无像元重叠' not in box['plan']
    inf = dialogue.inference
    run_id = inf.confirm_action(box_sid, str(uuid4()), revision=inf.read(box_sid)['revision'],
                                review_token=box_token)['inference_run_id']
    assert wait_inference(inf.service, model_id, run_id)['status'] == 'succeeded'
    assert inf.service.prepare_report(model_id, run_id) == {'ready': True}
    report = (inf.service.folder(model_id, run_id) / 'report.html').read_text('utf-8')
    assert '重叠情况未核验' in report and '与训练标注区无重叠' not in report
    dat.write_bytes(binary.read_bytes())
    sid, valid, token = review(copied, holdout)
    assert valid['can_run'] and '无像元重叠' in valid['plan']
    dat.write_bytes(bytes(binary.stat().st_size))
    with pytest.raises(DataError) as changed_after_review:
        inf.confirm_action(sid, str(uuid4()), revision=inf.read(sid)['revision'], review_token=token)
    assert changed_after_review.value.code == 'INFERENCE_SOURCE_CHANGED'
    assert inf.read(sid)['review'] is None and not inf.service.has_active(sid)
    binary.write_bytes(dat.read_bytes())
    _, changed, _ = review(header, holdout)
    assert not changed['can_run'] and '原图' in changed['question']


def test_matching_image_needs_unique_archived_pair(tmp_path):
    from spectrumagent.experiments.inference import matching_train_member
    from spectrumagent.experiments.inputs import record_source

    sources, members = {}, []
    for stem in ('first', 'second', 'copy'):
        header, data = tmp_path / (stem + '.hdr'), tmp_path / (stem + '.dat')
        header.write_bytes(b'common header')
        data.write_bytes(b'first' if stem == 'first' else b'second')
        if stem != 'copy':
            members.append(dict(header_path=str(header), data_path=str(data)))
            record_source(header, sources)
            record_source(data, sources)
    record = dict(config=dict(train=dict(kind='roi_images', members=members)))
    assert matching_train_member(header, data, record, sources) == members[1]
    assert matching_train_member(header, data, record, None) is None
    incomplete = dict(sources)
    incomplete.pop(members[1]['data_path'])
    assert matching_train_member(header, data, record, incomplete) is None
    (tmp_path / 'first.dat').write_bytes(b'second')
    assert matching_train_member(members[0]['header_path'], members[0]['data_path'], record, sources) is None
    sources[members[0]['data_path']] = dict(sources[members[1]['data_path']])
    assert matching_train_member(header, data, record, sources) is None
    assert matching_train_member(members[1]['header_path'], members[1]['data_path'], record, sources) == members[1]


@pytest.mark.parametrize('counts', [(0, None), (3, None), (None, None), (0, 0), (0, 3)])
def test_region_review_reports_each_window_and_unknowns(counts):
    from spectrumagent.experiments.inference_dialogue import InferenceDialogue
    images = {}
    for i, count in enumerate(counts):
        start = 12 + i * 3
        region = dict(row_start=0, row_end=24, col_start=start, col_end=24,
                      shape=[24, 24-start], full_shape=[24, 24])
        if count is not None:
            region['training_overlap_pixels'] = count
        images[f'private-{i}'] = dict(region=region)
    view = dict(plan='', presentation=dict(groups=[]))
    InferenceDialogue._review_details(view, dict(files=list(images), images=images, model_sha256='test'),
                                      'envi', 'turn')
    for summary in (view['plan'], str(view['presentation'])):
        assert '列 12–24' in summary and '列 15–24' in summary and 'private' not in summary
        assert ('无像元重叠' in summary) == (counts == (0, 0))
        assert ('未核验' in summary) == (None in counts)
        assert ('3 个像元重叠' in summary) == (3 in counts)
