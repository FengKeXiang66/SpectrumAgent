"""Submitted inference plans are read-only; explicit new plans keep archived runs."""
import json

import numpy as np
import pytest

from test_experiment_conversation import application, workspace, ScriptedModel, machine_for, tool
from test_experiment_inference import train, wait
from test_experiment_study import action, envi_scene, chat
from backend.database import connect_database
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.tools.inference import InferenceUpdate
from spectrumagent.data import DataError
from spectrumagent import projects
from spectrumagent.app import create_app
from backend.identity import EngineIdentity


def completed(app, tmp_path):
    model, dialogue = train(app, tmp_path, image=True)
    header = tmp_path/'first.hdr'
    envi_scene(header, np.arange(1100, 1145, 5))
    owner = AgentStore(dialogue.database).create_session()['id']
    dialogue.capture(owner, f'使用模型 {model} 推理 "{header}"')
    settings = dict(kind='envi', source_refs=['I1'], wavelength_unit='nm', mapping_window_nm=5.,
                    nearest_tolerance_nm=2., quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None),
                    foreground=dict(mode='none'))
    dialogue.update(owner, InferenceUpdate(expected_revision=1, input=settings))
    assert dialogue.presented(owner, 'review')['can_run']
    run = dialogue.confirm(owner, '确认推理', 'execute')['inference_run_id']
    assert wait(dialogue.service, model, run)['status'] == 'succeeded'
    return model, dialogue, owner, header, run, settings


def files(dialogue, model, run):
    folder = dialogue.service.folder(model, run)
    return {str(p.relative_to(folder)):p.read_bytes() for p in folder.rglob('*') if p.is_file()}


def card(events):
    return next(json.loads(data['result_summary']['inference_card_json']) for kind, data in events
                if kind == 'step' and data['tool'] == 'experiments.inference_presentation')


def test_submitted_plan_is_readonly_and_not_inspected_again(application, tmp_path, monkeypatch):
    model, dialogue, owner, header, run, _ = completed(application, tmp_path)
    before, artifacts = dialogue.read(owner), files(dialogue, model, run)
    def forbidden(*args, **kwargs):
        raise AssertionError('A submitted record must not be inspected or probed')
    monkeypatch.setattr(dialogue.service, 'inspect', forbidden)
    monkeypatch.setattr(dialogue, 'probe', forbidden)
    shown = dialogue.presented(owner, 'show-again')
    assert shown['presentation']['editable'] is False and not shown['can_run']
    assert shown['presentation']['state'] == 'submitted' and shown['presentation']['run_id'] == run
    assert '已执行' in shown['presentation']['todo']
    for change in (
        lambda: dialogue.capture(owner, f'使用模型 {model} 推理 "{header}"'),
        lambda: dialogue.apply_inline(owner, json.dumps(dict(expected_revision=before['revision'], quality=dict(min_mean=.01)))),
        lambda: dialogue.update(owner, InferenceUpdate(expected_revision=before['revision'], input={'kind':'envi','quality':{'min_mean':.01}})),
    ):
        with pytest.raises(DataError) as failure:
            change()
        assert failure.value.code == 'INFERENCE_DRAFT_READ_ONLY'
    assert dialogue.read(owner) == before
    assert files(dialogue, model, run) == artifacts


@pytest.mark.parametrize('change_model', [False, True])
def test_repeated_request_offers_choice_then_uses_new_input(application, tmp_path, change_model):
    model, dialogue, owner, _, run, settings = completed(application, tmp_path)
    before, artifacts = dialogue.read(owner), files(dialogue, model, run)
    header = tmp_path/'second.hdr'
    envi_scene(header, np.arange(1100, 1145, 5))
    new_model = model
    if change_model:
        other = tmp_path/'other'
        other.mkdir()
        new_model, _ = train(application, other, image=True)
    events = chat(application, owner, f'使用模型 {new_model} 进行推理，数据目录 "{header}"', tool('experiments.inference_inspect', {'source_ref':'I1'}))
    shown = card(events)
    assert not shown['editable'] and shown['run_id'] == run and '暂存本次请求' in shown['todo']
    assert dialogue.read(owner) == before
    # Pending choice and its token survive an engine/session restore.
    fresh = create_app(dialogue.service.experiments.paths, EngineIdentity())
    dialogue = fresh.state.agent_tools.experiment_dialogue.inference
    assert dialogue.view(owner, structured=True)['presentation']['restart_command'] == shown['restart_command']
    events = action(fresh, owner, 'inference_restart', revision=shown['revision'], token=shown['restart_token'])
    assert card(events)['editable']
    current = dialogue.read(owner)
    scripted = ScriptedModel(tool('experiments.inference_update', {
        'expected_revision':current['revision'], 'input':settings}))
    events = list(machine_for(fresh, owner, scripted).message(content='沿用这份推理配置'))
    assert card(events)['editable'] and card(events)['ready'], events
    draft = dialogue.read(owner)
    assert draft['active'] == 1 and draft['run_id'] is None
    assert dialogue.config(owner).input.paths == [str(header)]
    assert dialogue.config(owner).model_id == new_model
    changed = action(fresh, owner, 'inference_adjust', expected_revision=draft['revision'], quality=dict(min_mean=.01))
    assert card(changed)['revision'] == draft['revision']+1 and card(changed)['editable']
    assert files(dialogue, model, run) == artifacts


def test_second_inference_stages_only_local_inputs_before_patch_validation(application, tmp_path):
    model, dialogue, owner, _, run, _ = completed(application, tmp_path)
    before, artifacts = dialogue.read(owner), files(dialogue, model, run)
    other = tmp_path / 'other'
    other.mkdir()
    new_model, _ = train(application, other, image=True)
    images = [tmp_path / 'new-a.hdr', tmp_path / 'new-b.hdr']
    for path in images:
        envi_scene(path, np.arange(1100,1145,5))
    request = f'换用 {new_model} 推理 "{images[0]}" 和 "{images[1]}"'
    batch = tool('experiments.inference_inspect', {'source_ref':'I1'})
    batch.tool_calls.extend(tool('experiments.inference_inspect', {'source_ref':'I2'}).tool_calls)
    only_model = card(chat(application, owner, f'改用模型 {new_model} 发起另一轮推理',
                           tool('experiments.inference_update', {'model_id':new_model})))
    assert only_model['restart_token'] and new_model[:8] in only_model['todo'] and '输入待选择' in only_model['todo']
    malformed = card(chat(application, owner, request, tool('experiments.inference_inspect', {'source_refs':['I1']})))
    assert malformed['restart_token'] and '2 个新输入源' in malformed['todo']
    first = card(chat(application, owner, request, batch))
    assert first['restart_token'] and not first['editable']
    update = tool('experiments.inference_update', {'model_id':new_model, 'source_refs':['I999']})
    second = card(chat(application, owner, request, update))
    assert second['restart_token'] and first['restart_token'] != second['restart_token']
    assert dialogue.read(owner) == before
    opened = card(action(application, owner, 'inference_restart', revision=second['revision'], token=second['restart_token']))
    assert opened['editable']
    row = dialogue.read(owner)
    assert row['sources'] == {'I1':str(images[0]), 'I2':str(images[1])}
    assert row['document'] == {'model_id':new_model}
    assert files(dialogue, model, run) == artifacts


def test_restart_operations_reject_a_foreign_session(application):
    dialogue = application.state.agent_tools.experiment_dialogue.inference
    project = projects.Projects(dialogue.database).create('其他项目')['id']
    owner = application.state.agent_sessions.create(project_id=project)['id']
    for change in (lambda: dialogue.request_restart(owner, '再次推理'), lambda: dialogue.restart(owner)):
        with pytest.raises(DataError) as failure:
            change()
        assert failure.value.code == 'RESOURCE_NOT_FOUND'
    assert dialogue.read(owner) is None


def test_explicit_new_from_record_clones_plan_and_rejects_stale_action(application, tmp_path):
    model, dialogue, owner, _, run, _ = completed(application, tmp_path)
    before, artifacts = dialogue.read(owner), files(dialogue, model, run)
    command = dialogue.view(owner, structured=True)['presentation']
    events = action(application, owner, 'inference_restart', revision=command['revision'], token=command['restart_token'])
    assert card(events)['editable'] and card(events)['ready']
    draft = dialogue.read(owner)
    assert draft['revision'] == before['revision']+1 and draft['run_id'] is None and draft['active'] == 1
    assert draft['document'] == before['document'] and draft['sources'] == before['sources']
    result = action(application, owner, 'inference_view_latest')
    archived = next(data['result_summary'] for kind, data in result if kind=='step' and data['tool']=='experiments.inference_status')
    assert archived['inference_run_id'] == run
    action(application, owner, 'inference_restart', revision=command['revision'], token=command['restart_token'])
    assert dialogue.read(owner) == draft
    changed = action(application, owner, 'inference_adjust', expected_revision=draft['revision'], quality=dict(min_mean=.01))
    assert card(changed)['revision'] == draft['revision']+1
    assert files(dialogue, model, run) == artifacts


def test_latest_restart_choice_and_viewing_results_preserve_old_run(application, tmp_path):
    model, dialogue, owner, header, run, _ = completed(application, tmp_path)
    before, artifacts = dialogue.read(owner), files(dialogue, model, run)
    first = card(chat(application, owner, f'使用模型 {model} 推理 "{header}"', tool('experiments.inference_inspect', {'source_ref':'I1'})))
    second = card(chat(application, owner, f'使用模型 {model} 再次推理 "{header}"', tool('experiments.inference_inspect', {'source_ref':'I1'})))
    assert first['restart_command'] != second['restart_command']
    events = action(application, owner, 'inference_restart', revision=first['revision'], token=first['restart_token'])
    assert events[-1][0] == 'clarify' and '新建请求已更新' in events[-1][1]['question']
    assert dialogue.read(owner) == before
    # Read-only status and browsing an archive do not choose either button.
    dialogue.observe_run(owner, 'latest')
    dialogue.focus_run(owner, model, run)
    assert dialogue.view(owner, structured=True)['presentation']['restart_token'] == second['restart_token']
    events = action(application, owner, 'inference_view_latest')
    assert any(kind == 'step' and data['tool'] == 'experiments.inference_status' for kind, data in events)
    with connect_database(dialogue.database) as db:
        assert db.execute('SELECT count(*) FROM inference_restart_request WHERE session_id=?', (owner,)).fetchone()[0] == 0
    events = action(application, owner, 'inference_restart', revision=second['revision'], token=second['restart_token'])
    assert events[-1][0] == 'clarify' and '新建请求已更新' in events[-1][1]['question']
    assert dialogue.read(owner) == before
    assert files(dialogue, model, run) == artifacts


def test_view_latest_cannot_dismiss_a_newer_restart_request(application, tmp_path, monkeypatch):
    model, dialogue, owner, header, run, _ = completed(application, tmp_path)
    dialogue.request_restart(owner, f'使用模型 {model} 推理 "{header}"')
    first = dialogue.view(owner, structured=True)['presentation']
    status = dialogue.service.status

    def replace_during_read(*args, **kwargs):
        result = status(*args, **kwargs)
        dialogue.request_restart(owner, f'使用模型 {model} 再次推理 "{header}"')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(dialogue.service, 'status', replace_during_read)
        dialogue.focus_run(owner, model, run, view_latest=True)
    current = dialogue.view(owner, structured=True)['presentation']
    assert current['revision'] == first['revision']
    assert current['restart_token'] != first['restart_token']
    assert dialogue.read(owner)['run_id'] == run


def test_projected_inference_revision_conflict_reports_latest():
    from spectrumagent.agent.experiment_context import ExperimentContext
    from spectrumagent.data.validation import safe_error

    context = object.__new__(ExperimentContext)
    context.image_read_only = False
    context.captured = set()
    context.projected = {'revision': 1, 'sources': {'I1': 'x'}, 'document': {'model_id': 'm'}}
    with pytest.raises(DataError) as failure:
        ExperimentContext.bind(context, 'experiments.inference_update', {'expected_revision': 0})
    assert failure.value.code == 'INFERENCE_DRAFT_CONFLICT'
    assert safe_error(failure.value)['latest_revision'] == 1
