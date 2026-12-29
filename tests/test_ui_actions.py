"""Desktop actions share the journal and execution guards with text messages."""
import json
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from test_data_intake import source
from test_experiment_conversation import application, wait_task, workspace
from test_experiment_inference import input_file, train, wait
from test_experiment_study import envi_scene, grouped_draft, until
from test_group_split import demo_data
from test_sample_evaluation import roi_config
from spectrumagent import projects
from spectrumagent.agent.tools.inference import InferenceUpdate
from spectrumagent.experiments.conversation import CONFIRM as TRAIN_CONFIRM, PATHS
from spectrumagent.experiments.group_split import answer as split_answer, current_split_id
from spectrumagent.experiments.inference_dialogue import CONFIRM as INFERENCE_CONFIRM
from spectrumagent.experiments.study import CONFIRM as STUDY_CONFIRM


@pytest.fixture
def client(application):
    return TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})


def session(client):
    return client.post('/api/v1/agent/sessions', json={'scope': {'kind': 'global'}}).json()['id']


def send(client, sid, *, request_id=None, **body):
    response = client.post(f'/api/v1/agent/sessions/{sid}/messages',
                           json={**body, 'request_id': request_id or str(uuid4())})
    assert response.status_code == 200, response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]


def action(client, sid, kind, request_id=None, **fields):
    return send(client, sid, request_id=request_id, ui_action={'kind': kind, **fields})


def step(events, name):
    return next(event['result_summary'] for event in events if event.get('tool') == name and event['status'] == 'ok')


def no_llm(monkeypatch):
    from spectrumagent.agent.llm import OpenAICompatibleClient

    def unexpected(*args, **kwargs):
        pytest.fail('structured desktop actions must never reach an LLM')

    monkeypatch.setattr(OpenAICompatibleClient, 'chat', unexpected)


def test_intake_action_replay_uses_server_label_and_does_not_duplicate_import(client, tmp_path, monkeypatch):
    no_llm(monkeypatch)
    images, _ = source(tmp_path)
    sid = session(client)
    intake = send(client, sid, content=f'导入 "{images}"')[-1]['data_intake']['id']
    assert '失效' in action(client, sid, 'intake_select_mode', intake_id=str(uuid4()), mode='unlabeled')[-1]['content']
    action(client, sid, 'intake_select_mode', intake_id=intake, mode='labeled')
    reviewed = action(client, sid, 'intake_check_same_dir', intake_id=intake)[-1]['data_intake']
    assert reviewed['paired_count'] == 0
    rid = str(uuid4())
    first = action(client, sid, 'intake_select_mode', rid, intake_id=intake, mode='unlabeled')
    assert first[-1]['data_intake']['stage'] == 'imported'
    assert action(client, sid, 'intake_select_mode', rid, intake_id=intake, mode='unlabeled')[-1] == first[-1]
    conflict = client.post(f'/api/v1/agent/sessions/{sid}/messages', json={
        'ui_action': {'kind': 'intake_cancel', 'intake_id': intake}, 'request_id': rid})
    assert conflict.status_code == 409
    history = client.get(f'/api/v1/agent/sessions/{sid}/history').json()['events']
    assert [entry['payload'] for entry in history if entry['kind'] == 'user' and entry['request_id'] == rid] == [
        {'content': '按未标注直接导入'}]


def test_csv_target_kind_contract():
    from pydantic import ValidationError
    from spectrumagent.agent.ui_actions import CsvImportUpdateAction

    fields = dict(kind='csv_import_update', source_ref='S1', expected_sha256='a'*64)
    for kind in ('classification', 'regression'):
        update = CsvImportUpdateAction(**fields, target_kind=kind)
        assert update.declarations() == {'target_kind': kind}
        with pytest.raises(ValidationError):
            CsvImportUpdateAction(**fields, target_kind=kind, unlabeled_confirmed=True)
    with pytest.raises(ValidationError):
        CsvImportUpdateAction(**fields, target_kind='unknown')


def test_study_adopt_and_train_infer_actions_share_confirmation_guards(application, client, tmp_path, monkeypatch):
    no_llm(monkeypatch)
    base, sid, training, _ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    from backend.database import connect_database

    def workflow(stage):
        state = client.get(f'/api/v1/agent/sessions/{sid}').json()['workflow_state']
        assert state['stage'] == stage, state
        assert str(tmp_path) not in str(state) and training.name not in str(state)
        return state
    assert workflow('training_draft_incomplete')['training_draft']['input_kind'] == 'npz'
    revision = base._read(sid)['revision']
    rejected = action(client, sid, 'study_auto_start', revision=revision+1, folds=2)
    assert '原修订已变化' in rejected[-1]['question']
    assert not base.study.draft_summary(sid)
    preview = step(action(client, sid, 'study_auto_start', revision=revision, folds=2), 'experiments.study_preview')
    assert not base.study.has_active(sid)
    current = workflow('study_preview')
    assert current['study']['candidate_count'] > 0 and current['study']['preview_pending']
    assert current['active_confirmation']['review_token'] == preview['study_preview_id']
    action(client, sid, 'study_confirm', study_preview_id=str(uuid4()))
    assert not base.study.has_active(sid)
    with base.service.lock:
        busy = action(client, sid, 'study_confirm', study_preview_id=preview['study_preview_id'])
    retained = step(busy, 'experiments.study_preview_retained')
    assert retained['retained_study_preview_id'] == preview['study_preview_id']
    assert not base.study.has_active(sid)
    study = step(action(client, sid, 'study_confirm', study_preview_id=preview['study_preview_id']), 'experiments.study')
    study_id = study['study_id']
    assert until(base.study, sid, study_id)['status'] == 'succeeded'
    assert workflow('study_completed')['study']['status'] == 'succeeded'
    with connect_database(base.database) as db:
        db.execute('DELETE FROM study_task WHERE study_id=?',(study_id,))
    base.study.recover()
    assert workflow('study_completed')['study']['study_id'] == study_id
    result = base.study.result(sid, study_id)
    draft = step(action(client, sid, 'study_adopt', study_id=study_id, candidate_id=result['best']),
                 'experiments.draft_presentation')
    assert (draft['adopted_study_id'], draft['adopted_candidate_id']) == (study_id, result['best'])
    assert draft['draft_ready'] and draft['draft_review_token']
    assert workflow('training_draft_ready')['active_confirmation']['review_token'] == draft['draft_review_token']
    from test_single_loop_agent import Model, card, enable, say, tool, send as ask
    query = card(ask(application, sid, '查询寻优结果', Model(enable('experiment', 'study'),
                 tool('experiments.study_result', {}), say('已完成。'))), 'experiments.study_result')
    assert query['status'] == 'succeeded' and query['study_id'] == study_id
    assert json.loads(query['adopted_candidates_json']) == [result['best']]
    link, = json.loads(query['lineage_json'])
    assert link['draft_revision'] == draft['draft_revision'] and link['draft_active']
    assert link['candidate_id'] == result['best'] and link['model_and_preprocessing'] == '一致'
    assert 'experiment_id' not in link and draft['draft_review_token'] not in str(query)
    action(client, sid, 'experiment_confirm', revision=draft['draft_revision'], review_token=str(uuid4()))
    assert not base.tasks.active(sid)
    request = str(uuid4())
    fields = dict(revision=draft['draft_revision'], review_token=draft['draft_review_token'])
    action(client, sid, 'experiment_confirm', revision=fields['revision']-1, review_token=fields['review_token'])
    assert not base.tasks.latest(sid)
    assert workflow('training_draft_ready')['training_draft']['review_token'] == fields['review_token']
    started = step(action(client, sid, 'experiment_confirm', request, **fields), 'experiments.run')
    task = wait_task(base.tasks, sid, started['experiment_task_id'])
    assert task['status'] == 'succeeded', task
    assert step(action(client, sid, 'experiment_confirm', request, **fields), 'experiments.run') == started
    assert len(base.tasks.rows) == 1
    result_state = workflow('experiment_archived')
    assert result_state['latest_experiment_id'] == task['experiment_id']
    assert result_state['training_draft']['task_id'] == started['experiment_task_id']

    inference = base.inference
    inference.capture(sid, f'使用模型 {task["experiment_id"]} 推理 "{training}"')
    assert not workflow('inference_draft_incomplete')['inference']['ready']
    inference.update(sid, InferenceUpdate(expected_revision=inference.read(sid)['revision'], input={
        'kind': 'npz', 'source_refs': ['I1'], 'spectra_key': 'X', 'wavelengths_key': 'wavelengths_nm',
        'input_stage': 'spectra', 'evaluation_unit': 'spectrum'}))
    infer = inference.presented(sid, str(uuid4()))
    assert infer['can_run'], infer
    assert workflow('inference_draft_ready')['active_confirmation']['kind'] == 'inference'
    fields = {name: infer['presentation'][name] for name in ('revision', 'review_token')}
    action(client, sid, 'inference_confirm', revision=fields['revision']-1, review_token=fields['review_token'])
    action(client, sid, 'inference_confirm', revision=fields['revision'], review_token=str(uuid4()))
    assert workflow('inference_draft_ready')['inference']['review_token'] == fields['review_token']
    assert inference.read(sid)['run_id'] is None
    action(client, sid, 'inference_confirm', **fields)
    run = inference.read(sid)['run_id']
    assert run and wait(inference.service, task['experiment_id'], run)['status'] == 'succeeded'
    assert workflow('inference_completed')['inference']['run_id'] == run
    def lookup(name, arguments, *prefix):
        events = ask(application, sid, '上次寻优采用后做过推理吗？', Model(*prefix, tool(name, arguments), say('已核对。')))
        return card(events, name)
    query = lookup('experiments.study_result', {'study_id':study_id}, enable('experiment', 'study'))
    link, = json.loads(query['lineage_json'])
    assert link['candidate_id'] == result['best'] and link['experiment_id'] == task['experiment_id']
    assert link['model_and_preprocessing'] == '一致'
    assert link['successful_inferences'] == 1 and link['inference_run_ids'] == [run]
    origin = lookup('experiments.explain_result', {'topic':'inference'})['answer']
    assert all(value in origin for value in (study_id, task['experiment_id'], run, '已找到来源'))
    assert 'training_method' in origin and 'PLS-DA' in origin
    assert str(tmp_path) not in origin and training.name not in origin
    assert not lookup('experiments.session_summary', {})['pending_count']
    with connect_database(base.database) as db:
        db.execute('DELETE FROM experiment_inference_task WHERE run_id=?',(run,))
    inference.service.recover()
    assert workflow('inference_completed')['inference']['run_id'] == run
    assert action(client, sid, 'inference_view_latest')[-1]['reply_status'] == 'replied'
    new_input, _, _ = input_file(tmp_path)
    text = f'使用模型 {task["experiment_id"]} 推理 "{new_input}"'
    inference.request_restart(sid, text)
    old_card = inference.view(sid, structured=True)['presentation']
    inference.request_restart(sid, text)
    newest = inference.view(sid, structured=True)['presentation']
    assert newest['restart_token'] and newest['restart_token'] != old_card['restart_token']
    assert action(client, sid, 'inference_restart', revision=newest['revision'], token=old_card['restart_token'])[-1]['reply_status'] == 'needs_input'
    assert inference.read(sid)['run_id'] == run
    action(client, sid, 'inference_restart', revision=newest['revision'], token=newest['restart_token'])
    assert inference.read(sid)['run_id'] is None
    assert inference.read(sid)['sources'] == {'I1': str(new_input)}
    assert inference.service.status(task['experiment_id'], run)['status'] == 'succeeded'


def test_sample_form_action_obeys_archived_project_and_revision(application, client, tmp_path, monkeypatch):
    no_llm(monkeypatch)
    service = application.state.agent_tools.experiment_dialogue.service
    identifier = service.run(roi_config(tmp_path))['experiment_id']
    sid = session(client)
    body = dict(experiment_id=identifier, expected_revision=0, form_id=str(uuid4()),
                mode='IMAGE', minimum_valid=100, mapping=[])
    assert action(client, sid, 'sample_evaluation_submit', **body)[-1]['reply_status'] == 'replied'
    assert action(client, sid, 'sample_evaluation_submit', **{**body, 'form_id': str(uuid4())})[-1]['reply_status'] == 'needs_input'
    assert service.sample_evaluations.view(identifier)['revision'] == 1
    other = projects.Projects(service.paths.database).create('隔离项目')['id']
    other_session = client.post('/api/v1/agent/sessions', json={'project_id': other}).json()['id']
    crossed = client.post(f'/api/v1/agent/sessions/{other_session}/messages', json={'ui_action': {
        **body, 'kind': 'sample_evaluation_submit', 'expected_revision': 1, 'form_id': str(uuid4())}})
    assert crossed.status_code == 404
    assert crossed.json()['error'] == 'RESOURCE_NOT_FOUND'
    assert service.sample_evaluations.view(identifier)['revision'] == 1


def test_apply_bands_review_and_replace(application, client, tmp_path, monkeypatch):
    from test_experiment_conversation import patch_for
    from spectrumagent.agent.tools.experiments import DraftUpdate
    no_llm(monkeypatch)
    sid = session(client)
    dialogue = application.state.agent_tools.experiment_dialogue
    args = dict(wavelengths_nm=[1115, 1100], source_label='diff_bands')
    assert '还没有活跃训练方案' in action(client, sid, 'apply_explicit_bands', **args)[-1]['question']
    body, patch = patch_for(tmp_path)
    dialogue.capture(sid, ' '.join(f'"{body[r]["paths"][0]}"' for r in ('train', 'test')))
    steps = [dict(op='snv'), dict(op='savgol', window=5, polyorder=2, derivative=1, delta_nm=5),
             dict(op='pca', n_components=2)]
    dialogue.update(sid, DraftUpdate(**{**patch, 'preprocessing': steps}))
    for waves in ([1115, 1100], [1120, 1105]):
        events = action(client, sid, 'apply_explicit_bands', wavelengths_nm=waves, source_label='diff_bands')
        assert step(events, 'experiments.draft_presentation')['draft_ready'], events
        record = dialogue._read(sid)
        assert record['document']['preprocessing'] == [dict(steps[0], ddof=1), steps[1]] + [
            dict(op='band_select', method='explicit', wavelengths_nm=waves, tolerance_nm=1)] + steps[2:]
        assert record['run_status'] == 'idle' and dialogue.confirmation(sid)[0] == 'experiment'


@pytest.mark.parametrize('fields', [
    {}, {'top_n': 1}, {'top_n': 257}, {'top_n': 2.5}, {'top_n': 2, 'tolerance_nm': -1},
    {'top_n': 2, 'wavelengths_nm': [1100, 1115]}, {'top_n': 2, 'source': 'frozen_bands'},
    {'top_n': 2, 'source_id': 'unknown'}, {'source': 'diff_bands'},
])
def test_reuse_bands_rejects_invalid_sources_counts_and_invented_values(fields):
    from pydantic import ValidationError
    from spectrumagent.agent.tools.experiments import ReuseBands

    with pytest.raises(ValidationError):
        ReuseBands.model_validate({'source': 'key_bands', 'source_id': str(uuid4()), **fields})


def test_ranked_bands_match_button_without_model_supplied_wavelengths(application, client, tmp_path):
    from test_experiments import config_for
    from test_single_loop_agent import Model, card, send as ask, tool
    from spectrumagent.experiments.schema import ExperimentConfig

    dialogue = application.state.agent_tools.experiment_dialogue
    config = config_for(tmp_path)
    config['preprocessing'] = [dict(op='snv'), dict(op='band_select', method='explicit', wavelengths_nm=[1100, 1115, 1140])]
    result = dialogue.service.run(ExperimentConfig.model_validate(config))
    identifier = result['experiment_id']
    importance = result['wavelength_importance']
    for source, waves in [('key_bands', [item['wavelength_nm'] for item in importance['top_wavelengths'][:2]]),
                          ('frozen_bands', importance['selected_wavelengths_nm'])]:
        button, chat = session(client), session(client)
        expected = step(action(client, button, 'apply_explicit_bands', source_label=source, wavelengths_nm=waves,
                               tolerance_nm=0, source_experiment_id=identifier), 'experiments.draft_presentation')
        # “刚才的波段” refers to an archive opened in the active chat.
        application.state.agent_sessions.activate(chat)
        dialogue.select(chat, identifier)
        assert not (dialogue._read(chat) or {}).get('document')
        args = dict(source=source, source_id=identifier, tolerance_nm=0)
        if source == 'key_bands':
            args['top_n'] = 2
        model = Model(tool('experiments.reuse_bands', args))
        events = ask(application, chat, '用刚才的波段重新建方案', model)
        actual = card(events, 'experiments.draft_presentation')
        assert actual and len(model.requests) == 2 and events[-1][0] == "done", events
        assert actual['draft_ready'] == expected['draft_ready'] and actual['draft_review_token']
        assert dialogue._read(chat)['document'] == dialogue._read(button)['document']
        assert dialogue._read(chat)['base_experiment_id'] == identifier
        assert dialogue.tasks.latest(chat) is None
    before = dialogue._read(chat)
    previous_confirmation = dialogue.confirmation(chat)
    events = ask(application, chat, '用前八个', Model(tool('experiments.reuse_bands',
                 dict(source='key_bands', source_id=identifier, top_n=8))))
    assert '不足' in events[-1][1]['question'], events
    assert dialogue._read(chat) == before
    assert dialogue.confirmation(chat) == previous_confirmation
    mixed = tool('experiments.reuse_bands', dict(source='key_bands', source_id=identifier, top_n=2))
    mixed.tool_calls.extend(tool('experiments.draft_cancel', {}).tool_calls)
    assert ask(application, chat, '更新后取消', Model(mixed))[-1][1]['code'] == 'EXPERIMENT_TOOL_PROTOCOL'
    assert dialogue._read(chat) == before


def test_bands_from_archive_is_project_scoped(application, client, tmp_path, monkeypatch):
    from test_experiments import config_for
    from spectrumagent.experiments.schema import ExperimentConfig
    no_llm(monkeypatch)
    dialogue = application.state.agent_tools.experiment_dialogue
    service = dialogue.service
    identifier = service.run(ExperimentConfig.model_validate(config_for(tmp_path)))['experiment_id']
    original = service.folder(identifier) / 'config.json'
    before = original.read_bytes()
    sid = session(client)
    args = dict(source_experiment_id=identifier, wavelengths_nm=[1100, 1110], tolerance_nm=0, source_label='key_bands')
    events = action(client, sid, 'apply_explicit_bands', **args)
    assert step(events, 'experiments.draft_presentation')['draft_ready'], events
    record = dialogue._read(sid)
    assert record['base_experiment_id'] == identifier and record['run_status'] == 'idle'
    assert record['document']['preprocessing'][-1]['tolerance_nm'] == 0
    assert original.read_bytes() == before
    other = projects.Projects(service.paths.database).create('隔离项目')['id']
    other_sid = client.post('/api/v1/agent/sessions', json={'project_id': other}).json()['id']
    response = client.post(f'/api/v1/agent/sessions/{other_sid}/messages',
                           json={'ui_action': dict(kind='apply_explicit_bands', **args)})
    assert 'RESOURCE_NOT_FOUND' in response.text, response.text
    projects.Projects(service.paths.database).select(other)
    application.state.agent_sessions.activate(other_sid)
    from test_single_loop_agent import Model, enable, send as ask, tool
    other = ask(application, other_sid, '复用关键波段', Model(enable('experiment', 'draft'), tool('experiments.reuse_bands',
                dict(source='key_bands', source_id=identifier, top_n=2))))
    assert any(k == 'step' and p['result_summary'].get('error') == 'RESOURCE_NOT_FOUND' for k, p in other), other
    assert not (dialogue._read(other_sid) or {}).get('document')


def test_split_buttons_use_the_reviewed_manifest(application, client, tmp_path, monkeypatch):
    no_llm(monkeypatch)
    sid = session(client)
    message, mapping = demo_data(tmp_path)
    base = application.state.agent_tools.experiment_dialogue
    assert split_answer(base, sid, message, PATHS)[1] == 'needs_input'
    assert split_answer(base, sid, f'提供分组表 "{mapping}"', PATHS)[1] == 'ready'
    split_id = current_split_id(base, sid)
    assert '第 1/2 页' in action(client, sid, 'split_action', action='view', split_id=split_id)[-1]['content']
    assert '更新' in action(client, sid, 'split_action', action='confirm', split_id=str(uuid4()))[-1]['question']
    saved = step(action(client, sid, 'split_action', action='confirm', split_id=split_id), 'experiments.group_split')
    assert saved['split_saved'] and saved['split_id'] == split_id
    events = action(client, sid, 'split_action', action='baseline', split_id=split_id)
    assert step(events, 'experiments.draft_presentation')['draft_revision'] >= 1
    assert application.state.agent_tools.experiment_dialogue._read(sid)['document']['split_id'] == split_id


def test_foreground_and_inline_actions_use_current_revision(application, client, tmp_path, monkeypatch):
    no_llm(monkeypatch)
    # Only an image model can probe ENVI foreground. A spectrum model with
    # center-pixel labels is still an NPZ model.
    model = application.state.experiments.run(roi_config(tmp_path))['experiment_id']
    inference = application.state.agent_tools.experiment_dialogue.inference
    sid = session(client)
    path = tmp_path / 'raw.hdr'
    envi_scene(path, np.arange(1100, 1145, 5))
    inference.capture(sid, f'使用模型 {model} 推理 "{path}"')
    inference.update(sid, InferenceUpdate(expected_revision=1, input={
        'kind': 'envi', 'source_refs': ['I1'], 'wavelength_unit': 'nm', 'mapping_window_nm': 5.,
        'nearest_tolerance_nm': 2., 'quality': {'min_mean': 0., 'min_std': 0., 'max_zero_fraction': 1., 'saturation': 1.}}))
    revision = inference.read(sid)['revision']
    probe = step(action(client, sid, 'inference_probe', action='probe', revision=revision), 'experiments.foreground_probe')
    missing = action(client, sid, 'inference_probe', action='adopt', revision=revision)
    assert missing[-1]['code']=='INFERENCE_PROBE_REQUIRED' and inference.read(sid)['revision']==revision
    events = action(client, sid, 'inference_probe', action='adopt', revision=revision, probe_id=probe['probe_id'])
    card = json.loads(step(events, 'experiments.inference_presentation')['inference_card_json'])
    assert card['ready'] and card['revision'] > revision
    bad = action(client, sid, 'inference_probe', action='disable', revision=revision)
    assert bad[-1]['code'] == 'INFERENCE_DRAFT_CONFLICT'
    edited = action(client, sid, 'inference_adjust', expected_revision=card['revision'],
                    quality={'saturation': None}, foreground={'mode':'none'})
    updated = json.loads(step(edited, 'experiments.inference_presentation')['inference_card_json'])
    assert updated['ready'] and updated['revision'] > card['revision']
    assert inference.config(sid).input.quality.saturation is None
    assert inference.config(sid).input.foreground.mode == 'none'


@pytest.mark.parametrize('body', [
    {'ui_action': {'kind': 'unknown'}},
    {'ui_action': {'kind': 'inference_from_csv', 'table_id':str(uuid4()), 'model_id':'invalid'}},
    {'ui_action': {'kind': 'inference_from_files', 'model_id':str(uuid4()), 'paths':[]}},
    {'ui_action': {'kind': 'inference_from_holdout', 'model_id':str(uuid4()), 'paths':['x.hdr']}},
    {'ui_action': {'kind': 'annotation_complete', 'cube_ids': []}},
    {'ui_action': {'kind': 'study_auto_start', 'revision': '1', 'folds': 2}},
    {'ui_action': {'kind': 'study_auto_start', 'revision': 1, 'folds': 11}},
    {'ui_action': {'kind': 'study_confirm', 'study_preview_id': '123'}},
    {'ui_action': {'kind': 'inference_probe', 'action': 'invalid'}},
    {'ui_action': {'kind': 'experiment_confirm', 'unexpected': True}},
    {'ui_action': {'kind': 'experiment_confirm'}, 'content': '确认执行'},
    {'ui_action': {'kind': 'inference_adjust', 'expected_revision': 2, 'quality': {'max_zero_fraction': 1.1}}},
])
def test_action_message_rejects_unknown_mixed_or_out_of_range_input(client, body):
    response = client.post(f'/api/v1/agent/sessions/{session(client)}/messages', json=body)
    assert response.status_code == 400
    assert response.json()['error'] == 'INVALID_REQUEST'


@pytest.mark.parametrize(('pattern', 'text'), [
    (TRAIN_CONFIRM, '好的，确认训练吧'),
    (STUDY_CONFIRM, '嗯，确认寻优'),
    (INFERENCE_CONFIRM, '没问题，确认推理'),
    (TRAIN_CONFIRM, 'OK 开始训练'),
    (TRAIN_CONFIRM, 'okay，确认训练'),
    (STUDY_CONFIRM, '可以，确认寻优'),
    (INFERENCE_CONFIRM, '行，确认推理'),
])
def test_polite_confirmation_still_requires_complete_explicit_command(pattern, text):
    assert pattern.fullmatch(text)
    assert not pattern.fullmatch('还没准备好，' + text)
    assert not pattern.fullmatch(text + '，先不要执行')
    assert all(not pattern.fullmatch(prefix) for prefix in ('OK', '好的', '可以', 'OK 但把窗口改 9'))


def test_label_action_names_are_echoed_and_limited():
    from spectrumagent.agent.ui_actions import label

    action = {'kind': 'intake_create_labels', 'names': ['PE', 'PA/PE', 'PET']}
    assert label(action) == '创建标签：PE、PA/PE、PET'
    names = [str(i) for i in range(11)]
    assert label({**action, 'names': names}) == '创建标签：' + '、'.join(names[:10]) + ' 等 11 个'


def test_parameterless_draft_actions_and_work_scope(application, client, tmp_path, monkeypatch):
    from test_experiment_conversation import machine_for, ScriptedModel
    from spectrumagent.agent.ui_actions import dispatch
    from spectrumagent.data import DataError
    no_llm(monkeypatch)
    base, sid, training, _ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    base.inference.capture(sid, f'配置推理 "{training}"')
    base.inference.update(sid, InferenceUpdate(expected_revision=base.inference.read(sid)['revision'], input={
        'kind':'npz', 'source_refs':['I1'], 'spectra_key':'X', 'wavelengths_key':'wavelengths_nm',
        'input_stage':'spectra', 'evaluation_unit':'spectrum'}))
    assert base.inference.read(sid)['active'] and base.inference.read(sid)['revision'] > 0
    base.study.prepare_structured(sid, str(uuid4()), dict(folds=2, profiles=['raw'],
        normalizations=['none'], components_min=1, components_max=1), structured=True)
    machine = machine_for(application, sid, ScriptedModel())
    with monkeypatch.context() as patch:
        patch.setattr(machine.tools, 'work', True)
        for kind in ('experiment_cancel', 'experiment_resume', 'study_cancel', 'inference_cancel'):
            with pytest.raises(DataError) as error:
                dispatch(machine, {'kind':kind})
            assert error.value.code == 'SESSION_SCOPE_MISMATCH'
    old_preview = base.confirmation(sid, 'study')[2]
    assert step(action(client,sid,'study_cancel'), 'experiments.study_preview_cancelled') == {}
    assert not base.study.draft_summary(sid)
    with pytest.raises(DataError) as stale:
        base.study.submit_action(sid, str(uuid4()), old_preview)
    assert stale.value.code == 'STUDY_CONFIRMATION_REQUIRED'
    assert not base.study.has_active(sid)
    assert step(action(client,sid,'inference_cancel'), 'experiments.inference_draft_cancelled') == {}
    assert not base.inference.read(sid)['active']
    base.study.prepare_structured(sid, str(uuid4()), dict(folds=2), structured=True)
    assert step(action(client,sid,'experiment_cancel'), 'experiments.draft_cancelled') == {}
    assert not base._read(sid)['active'] and not base.study.draft_summary(sid)
    assert not base.confirmations(sid)
    assert step(action(client,sid,'experiment_resume'), 'experiments.draft_presentation')['draft_ready']
    assert base._read(sid)['active'] and not base.tasks.latest(sid)


def test_direct_annotation_attachment_and_selected_preview(application, client, tmp_path, monkeypatch):
    no_llm(monkeypatch)
    images, _ = source(tmp_path)
    sid = session(client)
    intake = send(client, sid, content=f'导入 "{images}"')[-1]['data_intake']['id']
    action(client, sid, 'intake_select_mode', intake_id=intake, mode='unlabeled')
    application.state.agent_sessions.activate(sid)
    assert '失效' in str(action(client, sid, 'intake_preview_chosen', intake_id=str(uuid4())))
    cube = next(application.state.agent_tools.data_intake.catalog_rows())['id']
    other = session(client)
    application.state.agent_sessions.activate(other)
    result = action(client, other, 'attach_annotations', cube_id=cube)
    assert result[-1]['data_intake']['stage'] == 'need_annotations'
    assert application.state.agent_tools.data_intake.read(other)['images'] == [
        str(application.state.agent_tools.data_intake.registry.get(cube)[0].header_path)]


def test_real_study_progress_and_stop_receipt(application, client, tmp_path, monkeypatch):
    from threading import Event
    from test_experiment_study import SpectralPipeline

    no_llm(monkeypatch)
    base, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    entered, release = Event(), Event()
    original = SpectralPipeline.fit_transform

    def pause(pipe, *args, **kwargs):
        entered.set()
        assert release.wait(30)
        return original(pipe, *args, **kwargs)

    monkeypatch.setattr(SpectralPipeline, 'fit_transform', pause)
    preview = step(action(client, sid, 'study_auto_start', revision=base._read(sid)['revision'],
                          folds=3), 'experiments.study_preview')
    rid = str(uuid4())
    fields = dict(study_preview_id=preview['study_preview_id'])
    task = step(action(client, sid, 'study_confirm', rid, **fields), 'experiments.study')
    key = task['study_id']
    try:
        assert entered.wait(30)
        assert step(action(client, sid, 'study_confirm', rid, **fields), 'experiments.study')['study_id'] == key
        current = base.study.status(sid, key)
        assert current['fold_stage'] == 'preprocessing'
        assert current['candidate'] == current['fold'] == 1
        assert current['folds'] == 3 and current['total'] >= 2
        receipt = base.study.cancel(sid, key)
        assert receipt['cancel_requested'] and receipt['status'] == 'running'
    finally:
        release.set()
    assert until(base.study, sid, key)['status'] == 'cancelled'
