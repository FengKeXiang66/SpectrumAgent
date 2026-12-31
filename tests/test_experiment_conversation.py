"""Conversation integration and execution guards; no external model credentials."""
import copy
import json
from pathlib import Path
import time
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from test_experiments import workspace, config_for
from spectrumagent.app import create_app
from spectrumagent.agent.llm import ChatResult, ToolCall, _egress_blocked, _workflow_wire
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.agent.state import AgentStore, StateMachine
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.experiments.conversation import ExperimentDialogue
from spectrumagent.experiments.service import ExperimentModel
from backend.identity import EngineIdentity
from backend.database import connect_database


def draft_finish(messages):
    """One scripted final response for fixtures ending on a saved draft."""
    assert 'draft_images' not in str(messages)
    assert messages[-1]['role'] == 'tool'
    result = json.loads(messages[-1]['content'])
    assert 'draft_changed' in result or 'can_review' in result
    return ChatResult(content='已核对草稿回执。', finish_reason='stop')


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append((messages, tools))
        assert not _egress_blocked({'messages': messages, 'tools': tools})
        if not self.responses and len(self.requests) > 1:
            return draft_finish(messages)
        response = self.responses.pop(0)
        return response(messages) if callable(response) else response


def tool(name, arguments):
    return ChatResult(content=None, finish_reason='tool_calls', tool_calls=[ToolCall(
        id=str(uuid4()), name=name, arguments_json=json.dumps(arguments, ensure_ascii=False))])


def enable_kit(kit, group=None):
    return tool('tools.enable_kit', {'kit': kit, **({'group': group} if group else {})})


def patch_for(tmp_path):
    body = config_for(tmp_path)
    patch = copy.deepcopy(body)
    patch.pop('wavelengths_nm')
    for role, reference in (('train', 'S1'), ('test', 'S2')):
        patch[role].pop('paths')
        patch[role]['source_refs'] = [reference]
        patch[role].update(labels_key='y', wavelengths_key='wavelengths_nm')
    patch['classes'] = [{'label': label, 'name': name} for label, name in body['classes'].items()]
    patch.update(axis={'kind': 'archive', 'role': 'train'}, expected_revision=0)
    return body, patch


@pytest.mark.parametrize(('initial', 'missing', 'params'), [
    (dict(method='vip'), '保留波段数 或 VIP 阈值', dict(threshold=1.)),
    (dict(method='spa'), '保留波段数', dict(top_k=3)),
    ({}, '波段选择方法', dict(method='vip', top_k=3)),
])
def test_band_selection_draft_can_save_incomplete_step(application, tmp_path, initial, missing, params):
    dialogue = application.state.agent_tools.experiment_dialogue
    sid = AgentStore(dialogue.database).create_session()['id']
    body, patch = patch_for(tmp_path)
    dialogue.capture(sid, f'训练 "{body["train"]["paths"][0]}" 测试 "{body["test"]["paths"][0]}"')
    step = dict(op='band_select', **initial)
    patch['preprocessing'] = [step]
    dialogue.update(sid, DraftUpdate.model_validate(patch))
    assert dialogue._read(sid)['document']['preprocessing'] == [step]
    view = dialogue.view(sid)
    assert not view['can_run'] and missing in view['question']

    def edit(fields):
        revision = dialogue.view(sid)['revision']
        return dialogue.update(sid, DraftUpdate(expected_revision=revision, preprocessing_edit={
            'action': 'update', 'index': 1, 'step': dict(op='band_select', **fields),
        }))

    assert edit(params)['can_review'] and not dialogue.view(sid)['can_run']
    assert edit(dict(method='vip', threshold=1., n_components=1))['can_review']
    assert edit(dict(method='spa', top_k=2))['can_review']
    assert dialogue._read(sid)['document']['preprocessing'] == [dict(op='band_select', method='spa', top_k=2)]
    assert edit(dict(method='vip', top_k=2, threshold=1., n_components=1))['can_review']
    fixed = dict(method='explicit', wavelengths_nm=body['wavelengths_nm'][:2], tolerance_nm=0.)
    assert edit(fixed)['can_review']
    assert dialogue._read(sid)['document']['preprocessing'] == [dict(op='band_select', **fixed)]
    view = dialogue.view(sid)
    assert '固定波段（2 个波段，容差 0 nm）' in dialogue.draft_presentation(sid, view)['draft_summary']
    assert '1100.0、1105.0 nm' in view['plan']
    assert edit(dict(method='vip', threshold=1.))['can_review']
    assert dialogue._read(sid)['document']['preprocessing'] == [dict(op='band_select', method='vip', threshold=1.)]


def test_preprocessing_summary_includes_key_parameters():
    from spectrumagent.experiments.conversation import _preprocessing_summary_label

    assert _preprocessing_summary_label('PCA，n_components=80') == 'PCA(80维)'
    assert _preprocessing_summary_label('SG，window=7，polyorder=2，derivative=1，delta_nm=5.0，mode=interp') == 'SG(w=7, p=2, d=1, Δ=5.0nm)'
    assert _preprocessing_summary_label('训练集特征波段选择，method=vip，top_k=30') == '训练集特征波段选择(vip, top_k=30)'
    assert _preprocessing_summary_label('SNV，ddof=1') == 'SNV'
    assert _preprocessing_summary_label('SNV，ddof=0') == 'SNV(ddof=0)'
    assert _preprocessing_summary_label('L2归一化，epsilon=1e-12') == 'L2归一化'
    assert _preprocessing_summary_label('固定波段（2 个波段，容差 0 nm）：1100.0、1105.0 nm') == '固定波段（2 个波段，容差 0 nm）'


@pytest.fixture
def application(workspace):
    identity = EngineIdentity()
    app = create_app(workspace, identity)
    app.state.testing_identity = identity
    yield app
    for task_id, row in app.state.agent_tools.experiment_dialogue.tasks.rows.items():
        wait_task(app.state.agent_tools.experiment_dialogue.tasks, row['session_id'], task_id)


@pytest.mark.parametrize(('old_name', 'params', 'expected'), [
    ('当前标注 PLS-DA', dict(kind='rf', n_estimators=10), '当前标注 随机森林'),
    ('分组划分 PLS-DA 基线 01', dict(kind='svm', kernel='linear', C=1.), '分组划分 SVM 基线 01'),
    ('显式配对 PLS-DA 基线 02', dict(kind='rf', n_estimators=10), '显式配对 随机森林 基线 02'),
    ('我的自定义 PLS-DA 实验', dict(kind='rf', n_estimators=10), '我的自定义 PLS-DA 实验'),
])
def test_switching_model_synchronizes_only_default_names(application, old_name, params, expected):
    base = application.state.agent_tools.experiment_dialogue
    sid = AgentStore(base.database).create_session()['id']
    base.capture(sid, '新建实验')
    base.update(sid, DraftUpdate(expected_revision=0, name=old_name))
    revision = base._read(sid)['revision']
    base.update(sid, DraftUpdate(expected_revision=revision, model=params))
    assert base._read(sid)['document']['name'] == expected


@pytest.mark.parametrize(('steps', 'ready'), [
    (['continuum', 'absorbance'], True),
    (['l2', 'savgol'], False),
])
def test_batch_preprocessing_appends_in_user_order(application, tmp_path, steps, ready):
    base = application.state.agent_tools.experiment_dialogue
    sid = AgentStore(base.database).create_session()['id']
    body, patch = patch_for(tmp_path)
    base.capture(sid, f'训练 "{body["train"]["paths"][0]}" 测试 "{body["test"]["paths"][0]}"')
    patch['preprocessing'] = []
    base.update(sid, DraftUpdate.model_validate(patch))
    view = base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'],
        preprocessing_edits=[{'action':'append', 'step':{'op':op}} for op in steps]))
    assert [step['op'] for step in base._read(sid)['document']['preprocessing']] == steps
    assert view['can_review'] is ready and not view['can_run']


@pytest.mark.parametrize('suggestion', [r'参考 C:\data\secret.csv', '/tmp/secret.csv', r'参考 \\server\share\secret.csv'])
def test_draft_advice_rejects_local_absolute_paths(suggestion):
    from pydantic import ValidationError
    from spectrumagent.agent.tools.inference import InferenceUpdate
    from spectrumagent.experiments.schema import StudySpec

    for schema, fields in ((DraftUpdate, {'expected_revision': 0}), (StudySpec, {}),
                           (InferenceUpdate, {'expected_revision': 0})):
        with pytest.raises(ValidationError, match='方案答复须省略本机路径'):
            schema(advice=suggestion, **fields)


@pytest.mark.parametrize('fields', [
    {'preprocessing_edits': []},
    {'preprocessing_edits': [{'action':'append', 'index':1, 'step':{'op':'l2'}}]},
    {'preprocessing_edits': [{'action':'remove'}]},
    {'preprocessing_edits': [{'action':'append', 'step':{'op':'l2'}}], 'preprocessing': []},
    {'preprocessing_edit': {'action':'remove', 'index':1}, 'preprocessing_edits': [{'action':'remove', 'index':1}]},
    {'preprocessing': [], 'reset': True},
])
def test_batch_preprocessing_rejects_invalid_edits_or_combined_write_modes(fields):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        DraftUpdate(expected_revision=0, **fields)


def wait_task(tasks, session, task_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        row = tasks.view(session, task_id)
        if row['status'] in {'succeeded', 'failed', 'cancelled'}:
            return row
        time.sleep(.02)
    raise AssertionError('后台实验未及时结束')


def machine_for(app, session, model):
    store = AgentStore(app.state.experiments.paths.database)
    return StateMachine(store, session, model, ScopedToolRegistry(
        app.state.agent_tools, app.state.agent_sessions, session))


def session_for(app, session, model):
    from types import SimpleNamespace
    from test_model_planning import stream

    def message(**body):
        app.state.agent_sessions.activate(session)
        return stream(app, session, body, model, str(uuid4()))
    return SimpleNamespace(message=message)


def confirm_current(app, session, flow='experiment'):
    """Click the current review. No text command or additional model call."""
    base = app.state.agent_tools.experiment_dialogue
    _, revision, token = base.confirmation(session, flow)
    action = dict(kind=flow+'_confirm')
    if flow == 'study':
        action.update(study_preview_id=token)
    else:
        action.update(revision=revision, review_token=token)
    return list(session_for(app, session, ScriptedModel()).message(ui_action=action))



def test_metric_update_keeps_same_reply_explanation(application):
    store = AgentStore(application.state.experiments.paths.database)
    session = store.create_session()['id']
    update = tool('experiments.draft_update', {'expected_revision': 0, 'additional_metrics': ['kappa']})
    path = r'E:\private\data.npz'
    update.content = f'已加入 Kappa。AUC 尚未实现。输入位置：{path}'
    model = ScriptedModel(enable_kit('experiment', 'draft'), update,
                          ChatResult(content='已加入 Kappa，AUC 尚未实现。', finish_reason='stop'))
    machine = session_for(application, session, model)

    events = list(machine.message(content='请附加 Kappa 和 AUC。'))

    card = next(payload['result_summary'] for kind, payload in events
                if kind == 'step' and payload['tool'] == 'experiments.draft_presentation')
    assert card['draft_notes'] == '已加入 Kappa。AUC 尚未实现。输入位置：本地输入源'
    assert events[-1][0] == 'done' and 'Kappa' in events[-1][1]['content']
    assert 'draft_images' not in str(model.requests[-1][0])
    assert path not in str(events)
    dialogue = application.state.agent_tools.experiment_dialogue
    assert dialogue._read(session)['document']['additional_metrics'] == ['kappa']


def test_unapplied_metric_report_is_shown_and_is_not_part_of_the_draft(application):
    store = AgentStore(application.state.experiments.paths.database)
    session = store.create_session()['id']
    model = ScriptedModel(enable_kit('experiment', 'draft'), tool('experiments.draft_update', {
        'expected_revision': 0, 'additional_metrics': ['kappa'],
        'unapplied_requests': [{'topic': 'metrics', 'requested': 'AUC', 'reason': '当前未实现'}],
    }))
    events = list(session_for(application, session, model).message(content='加上 kappa 和 AUC'))
    card = next(payload['result_summary'] for kind, payload in events
                if kind == 'step' and payload['tool'] == 'experiments.draft_presentation')
    assert events[-1][0] == 'done' and 'AUC' in str(model.requests[-1][0])
    assert card['draft_changed'] and all(value in card['draft_unapplied'] for value in ('AUC', '未实现', 'balanced_accuracy'))
    assert 'draft_notes' not in card
    dialogue = application.state.agent_tools.experiment_dialogue
    assert dialogue._read(session)['document'] == {'additional_metrics': ['kappa']}


def test_multi_turn_partial_patch_review_execute_and_query(tmp_path, application):
    body, patch = patch_for(tmp_path)
    app = application
    store = AgentStore(app.state.experiments.paths.database)
    session = store.create_session()['id']
    with connect_database(app.state.experiments.paths.database) as db:
        db.execute('UPDATE agent_session SET title=? WHERE id=?',('仅侧栏显示的会话标题',session))
    partial = copy.deepcopy(patch)
    partial['preprocessing'] = [{'op': 'savgol', 'derivative': 2}]
    model = ScriptedModel(enable_kit('experiment', 'draft'), tool('experiments.draft_update', partial),
        ChatResult(content='请提供窗口长度、多项式阶数和步长。', finish_reason='stop'),
        tool('experiments.draft_update', {'expected_revision': 1, 'replace_preprocessing': True,
             'preprocessing': [{'op': 'savgol', 'derivative': 2, 'window': 5, 'polyorder': 2, 'delta_nm': 5.}, {'op': 'center'}]}))
    first = list(session_for(app, session, model).message(content='PLSDA训练与测试，训练数据“' + body['train']['paths'][0]
                 + '”，测试数据“' + body['test']['paths'][0] + '”，用SG二阶导数，训练后输出实验结果。'))
    assert first[-1][0] == 'done', first
    assert '窗口长度' in first[-1][1]['content'] and '窗口长度' in str(first[:-1])
    assert not list(app.state.experiments.root.glob('*'))
    sent = json.dumps(model.requests[1][0], ensure_ascii=False)
    assert str(tmp_path) not in sent and 'S1' in sent
    second = list(session_for(app, session, model).message(content='窗口5、多项式2阶、步长5nm，再中心化。'))
    assert second[-1][0] == 'done', second
    assert not app.state.agent_tools.experiment_dialogue.tasks.latest(session)
    draft = app.state.agent_tools.experiment_dialogue
    assert '仅侧栏显示的会话标题' not in json.dumps(model.requests,ensure_ascii=False)
    assert draft._read(session)['document']['train']['source_refs'] == ['S1']
    assert draft._read(session)['document']['model']['n_components'] == 2
    # A new service instance sees the same draft and review, not a process-only dictionary.
    reloaded = ExperimentDialogue(app.state.experiments)
    assert reloaded.view(session)['can_run']
    confirmed = confirm_current(app, session)
    assert confirmed[-1][0] == 'done', confirmed
    assert confirmed[-1][1]['task_result'] == 'working'
    task = wait_task(draft.tasks, session, draft.tasks.latest(session))
    assert task['status'] == 'succeeded', task
    result = draft.result(session)
    assert result['config']['classes'] == {'1': 'A', '2': 'B'}
    assert result['metrics']['test']['n'] == 18
    assert app.state.experiments.artifact(result['experiment_id'], 'report.html').is_file()
    assert any(step['tool'] == 'experiments.run' and step['tool_call_id'] is None for step in store.steps(session))
    repeated = list(session_for(app, session, ScriptedModel()).message(content='确认'))
    assert repeated[-1][0] == 'clarify' and not draft.confirmation(session, 'experiment')
    assert draft.tasks.latest(session) == task['task_id']
    query = ScriptedModel(tool('experiments.history_select', {'experiment_id': result['experiment_id']}))
    queried = list(session_for(app, session, query).message(content='查询实验结果'))
    assert queried[-1][0] == 'done' and draft.result(session)['status'] == 'succeeded'
    assert len(list(app.state.experiments.root.iterdir())) == 1
    # Repeated delivery cannot retrain the same confirmed revision.
    again = draft.run_confirmed(session, '确认执行', str(uuid4()))
    assert again['experiment_id'] == result['experiment_id']
    assert len(list(app.state.experiments.root.iterdir())) == 1


def test_stale_review_negation_and_model_cannot_execute(tmp_path, application):
    body, patch = patch_for(tmp_path)
    store = AgentStore(application.state.experiments.paths.database)
    session = store.create_session()['id']
    draft = application.state.agent_tools.experiment_dialogue
    draft.capture(session, '训练测试 "' + body['train']['paths'][0] + '" "' + body['test']['paths'][0] + '"')
    draft.update(session, DraftUpdate.model_validate(patch))
    with pytest.raises(DataError) as caught:
        draft.run_confirmed(session, '确认执行', 'before-review')
    assert caught.value.code == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    draft.presented(session, 'review-one')
    for text in ('不要确认执行', '确认执行，但把潜变量改成3', '请问能否确认执行？'):
        with pytest.raises(DataError) as caught:
            draft.run_confirmed(session, text, 'later-turn')
        assert caught.value.code == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    draft.update(session, DraftUpdate(expected_revision=1, model={'n_components': 3}))
    with pytest.raises(DataError) as caught:
        draft.run_confirmed(session, '确认执行', 'later-turn')
    assert caught.value.code == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    with pytest.raises(DataError) as caught:
        draft.update(session, DraftUpdate(expected_revision=1, name='stale'))
    assert caught.value.code == 'EXPERIMENT_DRAFT_CONFLICT'
    injected = ScriptedModel(tool('experiments.run', {}), ChatResult(content='需要用户确认。', finish_reason='stop'))
    events = list(session_for(application, session, injected).message(content='先讨论一下训练方案'))
    assert not draft.tasks.latest(session)
    assert len(injected.requests) == 2 and 'experiments.run' not in {
        f['function']['name'] for _,defs in injected.requests for f in defs}
    assert all(d['status'] != 'ok' for k,d in events if k == 'step' and d['tool']=='experiments.run')
    assert draft._read(session)['revision'] == 2
    assert not list(application.state.experiments.root.glob('*'))


def test_split_conflict_blocks_confirmation_and_survives_export(tmp_path, application):
    body, patch = patch_for(tmp_path)
    draft = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(draft.database).create_session()['id']
    path = body['train']['paths'][0]
    draft.capture(owner, f'训练和测试目录均使用 "{path}"')
    patch['test']['source_refs'] = ['S1']
    draft.update(owner, DraftUpdate.model_validate(patch))
    with connect_database(draft.database) as db:
        db.execute('INSERT INTO inference_draft(session_id) VALUES (?)', (owner,))
        draft.set_confirmation(db, owner, 'inference', 1, 'older-inference-plan')
    assert draft.confirmation(owner, 'inference') is None
    from test_experiment_inference import train, prepare, input_file
    model_dir = tmp_path/'independent_model'
    model_dir.mkdir()
    identifier, inference = train(application, model_dir)
    prepare(inference, owner, identifier, input_file(model_dir)[0])
    ticket = draft.confirmation(owner, 'inference')
    assert ticket and ticket[0] == 'inference'
    blocked = draft.presented(owner, 'independent')
    assert not blocked['can_run'] and '同一文件 train.npz' in blocked['plan']
    assert blocked['split_checks']['duplicate_test_spectra'] is None
    assert draft.confirmation(owner, 'experiment') is None
    assert draft.confirmation(owner) == ticket
    denied = list(session_for(application, owner, ScriptedModel()).message(
        ui_action=dict(kind='experiment_confirm',revision=1,review_token=str(uuid4()))))
    assert denied[-1][0] == 'error' and denied[-1][1]['code'] == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    assert draft.tasks.latest(owner) is None
    change = ScriptedModel(tool('experiments.draft_update', {'expected_revision':1, 'test_usage':'development_regression'}))
    revised = list(session_for(application, owner, change).message(content='改作开发复现核验'))
    assert revised[-1][0] == 'done' and draft.view(owner)['can_run']
    review = draft.presented(owner, str(uuid4()))
    assert review['can_run'] and review['split_checks']['conflicts'] == blocked['split_checks']['conflicts']
    assert '实物独立性未知' in review['plan']
    assert draft.confirmation(owner, 'inference') == ticket
    ambiguous = list(session_for(application, owner, ScriptedModel()).message(content='确认'))
    assert ambiguous[-1][0] == 'clarify' and draft.tasks.latest(owner) is None
    confirm_current(application, owner)
    task = wait_task(draft.tasks, owner, draft.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    with TestClient(application) as client:
        client.headers['Authorization'] = 'Bearer ' + application.state.testing_identity.token
        prefix = f'/api/v1/agent/sessions/{owner}/experiments/{task["task_id"]}'
        result = client.get(prefix+'/result').json()
        response = client.get(prefix+'/export/report')
        assert response.status_code == 200
        report = response.content.decode('utf-8')
    checks = result['split_checks']
    assert checks['conflicts'] == review['split_checks']['conflicts']
    assert checks['status'] == 'completed' and checks['duplicate_test_spectra'] == 36
    assert '测试侧有 36 条光谱' in result['split_check_text'] and '测试侧有 36 条光谱' in report
    assert '实物独立性未知' in report
    assert 'data-split-warning' not in report


def test_split_conflict_inside_directories_never_exposes_full_paths_to_model(tmp_path,application):
    training = tmp_path/'secret parent train'
    training.mkdir()
    _,patch = patch_for(training)
    holdout = tmp_path/'secret parent test'
    holdout.mkdir()
    (holdout/'copy with spaces.npz').write_bytes((training/'train.npz').read_bytes())
    (training/'test.npz').unlink()
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    create = ScriptedModel(enable_kit('experiment', 'draft'), tool('experiments.draft_update',patch))
    message = f'PLS-DA 训练目录在 "{training}"，测试目录在 "{holdout}"'
    first = list(session_for(application,owner,create).message(content=message))
    assert first[-1][0] == 'done'
    assert 'train.npz 与 copy with spaces.npz' in base.presented(owner, 'split-check')['plan']
    rename = ScriptedModel(tool('experiments.draft_update',{'expected_revision':1,'name':'预查'}))
    list(session_for(application,owner,rename).message(content='改一下实验名称为预查'))
    outbound = json.dumps(rename.requests[0][0],ensure_ascii=False)
    assert 'draft_images' not in outbound
    assert all(root not in str(create.requests) for root in ['secret parent train','secret parent test'])
    assert all(root not in outbound for root in ['secret parent train','secret parent test',tmp_path.as_posix()])
    assert '\\\\secret parent' not in outbound


def test_independent_exact_duplicates_warn_in_result_and_exports(tmp_path,application):
    body,patch = patch_for(tmp_path)
    train,test = (Path(body[role]['paths'][0]) for role in ('train','test'))
    with np.load(train) as original, np.load(test) as held:
        values = {key:held[key].copy() for key in held.files}
        values['X'][0] = original['X'][0]
    np.savez(test,**values)
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    base.capture(owner,f'训练测试 "{train}" "{test}"')
    base.update(owner,DraftUpdate.model_validate(patch))
    base.presented(owner,'review')
    recorded = base.run_confirmed(owner,'确认执行','run')
    identifier = recorded['experiment_id']
    from spectrumagent.experiments.results import ExperimentResults
    results = ExperimentResults(base)
    warning = results.summary(owner,experiment_id=identifier)['split_warning']
    assert '独立测试中存在与训练侧精确相同的光谱（1 条）' in warning
    report = results.export(owner,None,'report',experiment_id=identifier).decode()
    assert report.count('data-split-warning="true"') == 1 and warning in report
    from spectrumagent.experiments.service import write_json
    del recorded['artifacts']['test_processed.png']
    write_json(base.service.folder(identifier)/'result.json',recorded)
    for kind in ('report', 'bundle'):
        with pytest.raises(DataError) as error:
            results.export(owner,None,kind,experiment_id=identifier)
        assert error.value.code=='EXPERIMENT_ARTIFACT_NOT_FOUND'


def test_preprocessing_edit_retries_once_preserves_steps_and_shows_diff(tmp_path, application):
    body, patch = patch_for(tmp_path)
    draft = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(draft.database).create_session()['id']
    train, test = body['train']['paths'][0], body['test']['paths'][0]
    draft.capture(owner, f'训练数据 "{train}" 测试数据 "{test}"')
    patch['preprocessing'] = [{'op':'savgol','window':7,'polyorder':2,'derivative':2,'delta_nm':5.},
                              {'op':'l2'}, {'op':'center'}]
    draft.update(owner, DraftUpdate.model_validate(patch))
    draft.presented(owner, 'prior-review')

    def edit(window, revision=1):
        return tool('experiments.draft_update', {'expected_revision':revision, 'preprocessing_edit':
            {'action':'update','index':1,'step':{'op':'savgol','window':window}}})

    model = ScriptedModel(edit('5'), edit(5))
    result = list(session_for(application,owner,model).message(content='分析一下为什么准确率低，把 SG 窗口改成 5 再训一次'))
    assert result[-1][0] == 'done', result
    changes = next(d['result_summary']['draft_changes'] for k,d in result if k == 'step' and d['tool']=='experiments.draft_presentation')
    assert '7' in changes and '5' in changes and draft._read(owner)['document']['preprocessing'][0]['window'] == 5
    assert not draft.tasks.latest(owner) and draft.view(owner)['can_run']
    assert [step['op'] for step in draft._read(owner)['document']['preprocessing']] == ['savgol','l2','center']
    correction_message = next(message['content'] for message in model.requests[1][0] if '上一组工具参数' in (message.get('content') or ''))
    assert 'preprocessing_edits.0.step.savgol.window' in correction_message
    model = ScriptedModel(edit('7',2), edit('9',2), ChatResult(content='参数错误。', finish_reason='stop'))
    result = list(session_for(application,owner,model).message(content='把 SG 窗口改成 7'))
    assert result[-1][0] == 'done' and 'window' in str(model.requests[-1][0])
    assert len(model.requests) == 3 and draft._read(owner)['revision'] == 2
    draft.update(owner, DraftUpdate(expected_revision=2, preprocessing_edit={'action':'remove','index':2}))
    assert [item['op'] for item in draft._read(owner)['document']['preprocessing']] == ['savgol','center']

    other = AgentStore(draft.database).create_session()['id']
    model = ScriptedModel(enable_kit('experiment', 'draft'), tool('experiments.draft_update', patch))
    new = list(session_for(application,other,model).message(content=f'重新训练，训练数据在 "{train}" 测试数据在 "{test}"'))
    assert new[-1][0] == 'done' and draft.view(other)['can_run'] and not draft.tasks.latest(other), new


def test_tool_invalid_arguments_keep_schema_paths_without_echoing_unknown_fields():
    """Do not echo unknown field values. Schema feedback now keeps the names."""
    from pydantic import ValidationError
    from spectrumagent.data.validation import validation_error, safe_error

    with pytest.raises(ValidationError) as invalid:
        DraftUpdate.model_validate({'expected_revision':5,
            'axis':{'kind':'grid','start_nm':1100,'stop_nm':1650,'workstation_private_key':123},
            'train':{'kind':'roi_images','quality':{'min_std':'private_value'}},
            'model':{'n_components':'9'},'preprocessing':[{'op':'savgol','derivative':'2'}]})
    summary = safe_error(validation_error('TOOL_ARGS_INVALID',invalid.value))
    locations = {value for field,value in summary.items() if field.endswith('_location')}
    assert {'axis.grid.step_nm','axis.grid.workstation_private_key','train.roi_images.quality.min_std',
            'model.n_components','preprocessing.0.savgol.derivative'} <= locations
    assert 'workstation_private_key' in str(summary) and 'private_value' not in str(summary)
    from spectrumagent.data.validation import parameter_answer
    answer = parameter_answer(validation_error('TOOL_ARGS_INVALID',invalid.value))
    assert 'axis.grid.step_nm' in answer and 'private_value' not in answer and 'workstation_private_key' in answer


def test_retraining_finished_draft_uses_new_focused_archive(application,tmp_path):
    draft = application.state.agent_tools.experiment_dialogue
    body, patch = patch_for(tmp_path)
    owner = AgentStore(draft.database).create_session()['id']
    draft.capture(owner, '训练测试 "' + body['train']['paths'][0] + '" "' + body['test']['paths'][0] + '"')
    draft.update(owner, DraftUpdate.model_validate(patch))
    draft.presented(owner, 'earlier')
    first = draft.run_confirmed(owner, '确认执行', 'run-first')
    body['name'] = '另一项归档'
    body['preprocessing'] = [{'op':'l2'}]
    from spectrumagent.experiments.schema import ExperimentConfig
    second = draft.service.run(ExperimentConfig.model_validate(body))
    draft.select(owner, second['experiment_id'])
    events = list(session_for(application,owner,ScriptedModel(tool('experiments.draft_resume', {}))).message(content='换个预处理再训一次'))
    assert events[-1][0] == 'done', events
    text = draft.view(owner)['plan']
    assert second['experiment_id'] in text and first['experiment_id'] not in text and '另一项归档' in text
    assert [step['op'] for step in draft._read(owner)['document']['preprocessing']] == ['l2']
    assert draft.confirmation(owner) is None


@pytest.mark.parametrize(("request_text", "steps", "expected_text"), [
    ("把预处理改成 L2 + 标准化", ["l2", "standard_scale"], "训练集标准化"),
    ("把预处理改成先吸光度再MSC，最后做连续统去除", ["absorbance", "msc", "continuum"], "连续统去除"),
    ("把预处理改成先做SG一阶导数，再用VIP选4个波段",
     ["savgol", "band_select"], "训练集特征波段选择"),
])
def test_change_one_operator_and_explicitly_replace_multiple_steps(application,tmp_path,request_text,steps,expected_text):
    body, patch = patch_for(tmp_path)
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    base.capture(owner, '训练测试 "'+body['train']['paths'][0]+'" "'+body['test']['paths'][0]+'"')
    patch['preprocessing'] = [{'op':'l2'},{'op':'center'}]
    base.update(owner,DraftUpdate.model_validate(patch))
    single = ScriptedModel(tool('experiments.draft_update',{'expected_revision':1,'preprocessing_edit':
        {'action':'update','index':1,'step':{'op':'snv'}}}))
    events = list(session_for(application,owner,single).message(content='把第 1 步 L2 换成 SNV'))
    assert events[-1][0]=='done'
    card = next(data['result_summary'] for kind,data in events
                if kind=='step' and data['tool']=='experiments.draft_presentation')
    assert card['draft_ready'] and '移除原第 1 步 l2' in card['draft_changes'] and '加入第 1 步 snv' in card['draft_changes']
    assert [row['op'] for row in base._read(owner)['document']['preprocessing']]==['snv','center']
    parameters = {'savgol': {'window': 5, 'polyorder': 2, 'derivative': 1, 'delta_nm': 5},
                  'band_select': {'method': 'vip', 'top_k': 4}}
    multiple = ScriptedModel(tool('experiments.draft_update',{'expected_revision':2, 'replace_preprocessing':True,
        'preprocessing':[{'op':op, **parameters.get(op,{})} for op in steps]}))
    events = list(session_for(application,owner,multiple).message(content=request_text))
    assert events[-1][0]=='done' and expected_text in base.view(owner)['plan']
    assert [row['op'] for row in base._read(owner)['document']['preprocessing']]==steps


def test_composite_edit_can_replace_two_steps_with_one_absorbance(application, tmp_path):
    body, patch = patch_for(tmp_path)
    train = Path(body['train']['paths'][0])
    with np.load(train) as archive:
        values = {key: archive[key] for key in archive.files}
    np.savez(train, **values, X1=values['X'])
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    base.capture(owner, f'训练数据 "{train}" 测试数据 "{body["test"]["paths"][0]}"')
    patch['preprocessing'] = [{'op':'l2'}, {'op':'center'}]
    base.update(owner, DraftUpdate.model_validate(patch))
    update = dict(expected_revision=1, train=dict(kind='npz', spectra_key='X1'),
                  preprocessing=[dict(op='absorbance', clip=False)], replace_preprocessing=True)
    model = ScriptedModel(tool('experiments.draft_update', update))
    events = list(session_for(application,owner,model).message(
        content='把训练集特征键改为 X1，预处理只做吸光度变换（clip 设为 false）'))
    assert events[-1][0]=='done' and base.view(owner)['can_run'],events
    document = base._read(owner)['document']
    assert document['train']['spectra_key']=='X1'
    assert document['preprocessing']==[dict(op='absorbance',clip=False)]

    # A local edit still rejects an unintended full replacement, including on retry.
    update = dict(expected_revision=2, preprocessing=[dict(op='snv')])
    model = ScriptedModel(tool('experiments.draft_update', update), tool('experiments.draft_update', update),
                          ChatResult(content='未覆盖原处理链。', finish_reason='stop'))
    events = list(session_for(application,owner,model).message(content='把第1步的 clip 改为 true'))
    assert events[-1][0]=='done' and len(model.requests)==3
    assert base._read(owner)['revision'] == 2 and not base.tasks.latest(owner)
    assert 'replace_preprocessing' in str(model.requests[-1][0])
    assert base._read(owner)['document'] == document


def test_classifier_switch_and_partial_edits_do_not_mix_parameter_blocks(application,tmp_path):
    body, patch = patch_for(tmp_path)
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    base.capture(owner, f'训练数据 "{body["train"]["paths"][0]}" 测试数据 "{body["test"]["paths"][0]}"')
    base.update(owner,DraftUpdate.model_validate(patch))
    view = base.update(owner,DraftUpdate.model_validate(dict(expected_revision=1, model=dict(kind="svm", C=2.))))
    assert not view["can_run"] and "核函数 待补充" in view["plan"] and "kernel" in view["question"]
    view = base.update(owner,DraftUpdate.model_validate(dict(expected_revision=2, model=dict(kernel="rbf"))))
    assert view['can_review'] and not view['can_run']
    assert base._config(base._read(owner)).model.model_dump() == dict(
        kind="svm", kernel="rbf", C=2., gamma="scale", class_weight=None, max_iter=20_000)
    view = base.update(owner,DraftUpdate(expected_revision=3, model={'max_iter':500}))
    assert view['can_review'] and not view['can_run'] and '最大迭代 500' in view['plan']
    assert base._config(base._read(owner)).model.max_iter == 500
    for method in ('linear', None):
        with pytest.raises(DataError, match='只有项目 CSV'):
            base.update(owner,DraftUpdate(expected_revision=4,axis=dict(kind='grid',
                start_nm=1100.,stop_nm=1140.,step_nm=5.,method=method)))
    view = base.update(owner,DraftUpdate.model_validate(dict(expected_revision=4, model=dict(kind="rf", n_estimators=10,max_depth=3))))
    assert view['can_review'] and not view['can_run'] and "随机森林" in view["plan"]
    base.update(owner,DraftUpdate.model_validate(dict(expected_revision=5, model=dict(max_depth=None))))
    assert base._config(base._read(owner)).model.model_dump() == dict(
        kind="rf", n_estimators=10, max_depth=None, min_samples_leaf=1, class_weight=None, random_state=42)


def test_input_inspection_directory_and_session_isolation(tmp_path, application):
    body, patch = patch_for(tmp_path)
    store = AgentStore(application.state.experiments.paths.database)
    first, second = [store.create_session()['id'] for _ in range(2)]
    draft = application.state.agent_tools.experiment_dialogue
    assert draft.handles(first, f'训练数据目录是“{tmp_path}”')
    assert draft.handles(first, f'测试集在“{tmp_path}”')
    assert not draft.handles(first, '对D1训练PLSDA')
    safe = draft.capture(first, f'训练测试目录 "{tmp_path}"')
    assert str(tmp_path) not in safe
    inspected = draft.inspect(first, 'S1')
    assert inspected['file_count'] == 2
    assert 'X' in inspected['file_1_keys'] and inspected['file_1_field_1_shape']
    draft.capture(second, '数值实验')
    assert not draft.inspect(second, 'S1')['available']
    assert draft.view(second)['revision'] == 0
    # Source stage, material names and preprocessing are not inferred from field names.
    assert draft._read(first)['document'] == {}
    draft.cancel(first)
    assert not draft.handles(first, '你好')
    assert draft.handles(first, '继续数值实验')
    assert not draft.handles(first, '对当前数据进行标注')


def test_http_chat_uses_registered_tools_and_no_external_model(tmp_path, application):
    body, patch = patch_for(tmp_path)
    calls = ScriptedModel(enable_kit('experiment', 'inputs'), tool('experiments.input_inspect', {'source_ref': 'S1'}),
                          enable_kit('experiment', 'draft'),
                          tool('experiments.draft_update', patch))
    app, engine = application, application.state.testing_identity
    app.state.agent_llm_factory = lambda session_id: calls
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer ' + engine.token
        created = client.post('/api/v1/agent/sessions', json={})
        assert created.status_code == 200, created.text
        session = created.json()['id']
        app.state.agent_sessions.activate(session)
        url = '/api/v1/agent/sessions/' + session + '/messages'
        response = client.post(url, json={'content': 'PLSDA训练测试 "' + body['train']['paths'][0]
                             + '" "' + body['test']['paths'][0] + '"', 'request_id': str(uuid4())})
        assert response.status_code == 200 and 'experiments.draft_presentation' in response.text, response.text
        base = app.state.agent_tools.experiment_dialogue
        saved = base._read(session)
        assert base.view(session)['can_run'] and not base.tasks.latest(session)
        response = client.post(url, json={'ui_action': dict(kind='experiment_confirm', revision=saved['revision'],
                               review_token=saved['review_turn']), 'request_id': str(uuid4())})
        assert 'event: error' not in response.text and '实验任务已受理' in response.text, response.text
        tasks = app.state.agent_tools.experiment_dialogue.tasks
        task_id = tasks.latest(session)
        task = wait_task(tasks, session, task_id)
        assert task['status'] == 'succeeded', task
        task_url = '/api/v1/agent/sessions/' + session + '/experiments/' + task_id
        assert client.get(task_url).json()['completed_phases'] == ['checking','preparing','training','testing','reporting']
        assert client.post(task_url + '/cancel').json()['status'] == 'succeeded'
        history = client.get('/api/v1/agent/sessions/' + session + '/history')
        assert history.status_code == 200
        record = app.state.agent_tools.experiment_dialogue.result(session)
        artifact = client.get('/api/v1/experiments/' + record['experiment_id'] + '/artifacts/report.html')
        assert artifact.status_code == 200 and b'<html' in artifact.content
    # Provider names also work after the experiment kit is expanded.
    messages, tools = calls.requests[-1]
    _, wire, reverse = _workflow_wire(messages, tools)
    assert all('.' not in entry['function']['name'] for entry in wire)
    assert 'experiments.draft_update' in reverse.values()


def test_changed_source_after_review_is_rejected_before_fit(tmp_path, application, monkeypatch):
    body, patch = patch_for(tmp_path)
    store = AgentStore(application.state.experiments.paths.database)
    session = store.create_session()['id']
    draft = application.state.agent_tools.experiment_dialogue
    draft.capture(session, '训练测试 "' + body['train']['paths'][0] + '" "' + body['test']['paths'][0] + '"')
    draft.update(session, DraftUpdate.model_validate(patch))
    draft.presented(session, 'review-turn')
    file = body['train']['paths'][0]
    with np.load(file) as archive:
        arrays = {key: archive[key].copy() for key in archive.files}
    arrays['X'][0, 0] += .25
    np.savez(file, **arrays)
    fits = []
    monkeypatch.setattr(ExperimentModel, 'fit', lambda *args: fits.append(True))
    with pytest.raises(DataError) as caught:
        draft.run_confirmed(session, '确认执行', 'next-turn')
    assert caught.value.code == 'EXPERIMENT_INPUT_CHANGED'
    assert not fits
    assert draft.result(session)['status'] == 'failed'
    assert not list(application.state.experiments.root.rglob('model.joblib'))


def test_raw_image_refs_include_implicit_binary_and_explicit_null_saturation(tmp_path, application):
    config = config_for(tmp_path)
    draft = application.state.agent_tools.experiment_dialogue
    session = AgentStore(application.state.experiments.paths.database).create_session()['id']
    patch = {'expected_revision': 0, 'name': '原图显式配对',
             'classes': [{'label': 1, 'name': 'A'}, {'label': 2, 'name': 'B'}],
             'axis': {'kind': 'grid', 'start_nm': 1100., 'stop_nm': 1140., 'step_nm': 5.},
             'model': config['model'], 'preprocessing': [], 'test_usage': 'independent_test'}
    paths = []
    for index, role in enumerate(('train', 'test')):
        header, roi = tmp_path / (role + '.hdr'), tmp_path / (role + '.json')
        header.with_suffix('.img').write_bytes(np.full((3, 3, 9), index+1, dtype=np.uint16).tobytes())
        header.write_text('ENVI\nlines=3\nsamples=3\nbands=9\ndata type=12\ninterleave=bip\nbyte order=0\n'
                          'wavelength units=nm\nwavelength={' + ','.join(map(str, config['wavelengths_nm'])) + '}\n')
        roi.write_text('{}')
        paths.extend((str(header), str(roi)))
        patch[role] = {'kind': 'roi_images', 'members': [{'header_ref': 'S' + str(index*2+1), 'roi_ref': 'S' + str(index*2+2), 'sample_id': role}],
                       'neighborhood': 1, 'wavelength_unit': 'nm', 'mapping_window_nm': 5., 'nearest_tolerance_nm': 5.,
                       'quality': {'min_mean': .02, 'min_std': .002, 'max_zero_fraction': .05, 'saturation': None}}
    draft.capture(session, '数值实验，原图与ROI ' + ' '.join('"' + value + '"' for value in paths))
    view = draft.update(session, DraftUpdate.model_validate(patch))
    assert view['can_review'] and not view['can_run'], view
    assert draft.presented(session, 'review-raw')['can_run']
    record = draft._read(session)
    assert record['document']['train']['quality']['saturation'] is None
    hashes = json.loads(record['review_sources_json'])
    assert len(hashes) == 6 and any(value.endswith('.img') for value in hashes)
    assert '中心像元' in view['plan'] and str(tmp_path) not in view['plan']



@pytest.mark.parametrize('case', ['grid', 'archive', 'irregular', 'explicit_mismatch'])
def test_savgol_delta_follows_the_confirmed_grid_only_when_omitted(application, tmp_path, case):
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    body, patch = patch_for(tmp_path)
    paths = [body[role]['paths'][0] for role in ('train', 'test')]
    base.capture(owner, f'训练 "{paths[0]}" 测试 "{paths[1]}"')
    if case == 'irregular':
        with np.load(paths[0]) as source:
            arrays = {key: source[key] for key in source.files}
        arrays['wavelengths_nm'][1] += .5
        np.savez(paths[0], **arrays)
    elif case in {'grid', 'explicit_mismatch'}:
        patch['axis'] = {'kind': 'grid', 'start_nm': 1100, 'stop_nm': 1140, 'step_nm': 5}
    base.update(owner, DraftUpdate.model_validate(patch))
    sg = {'op': 'savgol', 'window': 5, 'polyorder': 2, 'derivative': 1}
    if case == 'explicit_mismatch':
        sg['delta_nm'] = 4
    model = ScriptedModel(tool('experiments.draft_update', {
        'expected_revision': 1, 'preprocessing_edit': {'action': 'insert', 'index': 1, 'step': sg}}))
    events = list(session_for(application, owner, model).message(content='在最前面加一个 SG 一阶导'))
    card = next(payload['result_summary'] for kind, payload in events
                if kind == 'step' and payload['tool'] == 'experiments.draft_presentation')
    step = base._read(owner)['document']['preprocessing'][0]
    if case in {'grid', 'archive'}:
        assert step['delta_nm'] == 5
        assert '按当前等间隔波长轴自动填入波长步长 5 nm' in card['draft_changes']
    elif case == 'irregular':
        assert step.get('delta_nm') is None
        assert '波长步长' in str(base.view(owner)['question']) and not card['draft_ready']
    else:
        assert step['delta_nm'] == 4
        assert 'SG的delta_nm须匹配等间隔波长轴' in str(base.view(owner)['question'])
