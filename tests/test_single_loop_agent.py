"""Native workflow and desktop receipt regressions for the default agent loop."""
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest

from test_experiment_conversation import config_for, machine_for, patch_for, tool, wait_task, workspace
from test_experiment_conversation import confirm_current

from backend.identity import EngineIdentity
from spectrumagent.agent import observations, single_loop
from spectrumagent.agent.llm import ABSOLUTE_FRAGMENT, ChatResult, _egress_blocked, _hide_user_paths
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.tool_catalog import KIT_MEMBERS, WORKSPACE_KITS
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.agent.tool_policy import CORE_TOOLS, HIDDEN_NAMES
from spectrumagent.app import create_app
from spectrumagent import projects
from spectrumagent.experiments.session_state import snapshot
from spectrumagent.experiments.schema import ExperimentConfig
from test_experiment_inference import input_file, train, wait
from test_experiment_study import envi_scene
from test_experiment_pairing import inputs as pairing_inputs
from test_group_split import demo_data
from test_sample_evaluation import roi_config
from test_study_structured import MULTIMODEL
from test_workspace_training import imported


class Model:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append((messages, tools))
        assert not _egress_blocked({'messages': messages, 'tools': tools})
        if not self.replies and len(self.requests) > 1:
            from test_experiment_conversation import draft_finish
            return draft_finish(messages)
        assert self.replies, 'unexpected main model call'
        response = self.replies.pop(0)
        return response(messages, tools) if callable(response) else response


def enable(kit, group=None):
    return tool('tools.enable_kit', {'kit': kit, **({'group': group} if group else {})})


def say(text):
    return ChatResult(content=text, finish_reason='stop')


def send(app, sid, text, model):
    # A model-selected edit needs a real, journaled user request and control.
    return send_request(app, sid, text, model)


def send_request(app, sid, text, model):
    return journaled(app, sid, dict(content=text), model)


def journaled(app, sid, body, model):
    from spectrumagent.agent.session_history import SessionHistory
    def create(request_id):
        machine = machine_for(app, sid, model)
        machine.tools.request_id = request_id
        return machine

    return list(SessionHistory(app.state.agent_sessions).execute(sid, body, create, str(uuid4())))


def card(events, name):
    return next((payload['result_summary'] for event, payload in events
                 if event == 'step' and payload['tool'] == name and payload['status'] == 'ok'), None)


def edit_action(events):
    assert events[-1][0] == 'clarify' and '请回复' not in events[-1][1]['question']
    offer = card(events, 'experiment.edit_review')
    return dict(kind='experiment_edit_confirm', offer_id=offer['offer_id'], revision=offer['revision'])


def confirm_edit(app, sid, events):
    model = Model()
    response = journaled(app, sid, dict(ui_action=edit_action(events)), model)
    assert not model.requests
    return response


def names(tools):
    return {tool['function']['name'] for tool in tools}


def system_messages(messages):
    return '\n'.join(message['content'] for message in messages if message['role'] == 'system')


def owner(app):
    sid = AgentStore(app.state.experiments.paths.database).create_session()['id']
    app.state.agent_sessions.activate(sid)
    return sid


def seeded(app, root):
    sid = owner(app)
    base = app.state.agent_tools.experiment_dialogue
    config, patch = patch_for(root)
    base.capture(sid, f'训练 "{config["train"]["paths"][0]}" 测试 "{config["test"]["paths"][0]}"')
    base.update(sid, DraftUpdate.model_validate(patch))
    return sid, base, config, patch


def test_archive_focus_can_be_edited_in_a_new_session(single_app, tmp_path):
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    config, _ = patch_for(tmp_path)
    archived = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    folder = base.service.folder(archived)
    before = {name: (folder / name).read_bytes() for name in ('config.json', 'result.json', 'status.json')}
    selected = Model(enable('results'), tool('experiments.history_select', {'experiment_id': archived}))
    assert card(send(single_app, sid, '打开这个归档实验', selected), 'experiments.history_select')
    assert not (base._read(sid) or {}).get('document')
    bad_revision = tool('experiments.draft_update', {'expected_revision': 9, 'model': {'n_components': 1}})
    stale = Model(enable('experiment', 'draft'), bad_revision, tool('experiments.draft_update', {
        'expected_revision': 10, 'model': {'n_components': 1},
    }))
    events = send(single_app, sid, '改成 1 个潜变量再训', stale)
    assert events[-1][1]['code'] == 'EXPERIMENT_DRAFT_CONFLICT' and base._read(sid) is None

    edit = Model(enable('experiment', 'draft'), tool('experiments.draft_update', {
        'expected_revision': 0, 'additional_metrics': ['balanced_accuracy'],
    }))
    events = send(single_app, sid, '加上均衡准确率后再训一次', edit)
    assert card(events, 'experiments.draft_presentation')['draft_ready'], events
    draft = base._read(sid)
    assert draft['base_experiment_id'] == archived and draft['document']['additional_metrics'] == ['balanced_accuracy']
    assert base._config(draft).test.paths == config['test']['paths']
    assert base.tasks.latest(sid) is None and base.confirmation(sid)[:2] == ('experiment', draft['revision'])
    assert {name: (folder / name).read_bytes() for name in before} == before


@pytest.fixture
def single_app(workspace):
    return create_app(workspace, EngineIdentity())


def test_chat_canvas_only_uses_live_agent_instructions(single_app, tmp_path):
    from pydantic import ValidationError
    from spectrumagent.agent.annotation_planner import GuideIntent
    sid, _, _ = imported(single_app, tmp_path, count=2, prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    def guide(**kwargs):
        return tool('annotation.guide', kwargs)

    model = Model(enable('annotation'), guide(mode='manual'))
    events = send(single_app, sid, '进入人工标注', model)
    assert model.requests and events[-1][0] == 'done', events
    assert any(k == 'step' and v['tool'] == 'annotation.guide' and v['result_summary']['kind'] == 'manual'
               for k, v in events)
    opened = events[-1][1]['canvas_command']
    assert opened['action'] == 'open' and len(opened['targets']) == 2 and opened['intake_id']
    def canvas(content, model):
        return journaled(single_app, sid, dict(content=content, sampling_cubes=opened['targets']), model)
    question = canvas('自动标注是什么原理？', Model(say('自动标注先生成候选轮廓。')))
    assert question[-1][0] == 'done' and 'canvas_command' not in question[-1][1]
    command = dict(action='goto', image_number=2)
    model = Model(guide(mode='canvas', canvas=command))
    events = canvas('麻烦让我看下一幅的画面', model)
    assert 'annotation.guide' in {t['function']['name'] for t in model.requests[0][1]}
    assert events[-1][1].get('canvas_command') == command, events
    assert any(k == 'step' and v['tool'] == 'annotation.guide' and v['result_summary']['kind'] == 'canvas'
               for k, v in events)
    # Dataset references already exist in the regular project catalog. The canvas
    # scope and live navigation payload must not be copied into chat history or facts.
    assert 'canvas_command' not in str(model.requests[0])
    for msg in model.requests[0][0]:
        content = msg.get('content') or ''
        if msg['role'] == 'system' and content.startswith('{"task_state":'):
            state = json.loads(content)
            state['task_state'].pop('dataset_catalog', None)
            msg = dict(msg, content=state)
        assert not any(cube in str(msg) for cube in opened['targets'])
    invalid = canvas('看看第三张', Model(guide(mode='canvas', canvas=dict(action='goto', image_number=3))))
    assert 'canvas_command' not in invalid[-1][1]
    for args in [dict(action='confirm'), dict(action='goto'), dict(action='radius', radius=33),
                 dict(action='batch', image_number=1), dict(action='label', label=' ')]:
        with pytest.raises(ValidationError):
            GuideIntent(mode='canvas', canvas=args)


def test_archived_image_error_answer_stays_local(single_app, tmp_path):
    from spectrumagent.agent.conversation import journal_messages
    from spectrumagent.agent.model_views import historical, receipt
    sid = owner(single_app)
    config = roi_config(tmp_path)
    config.classes[1] = '仅限本地品种'
    first, second = config.test.members
    first.roi_path, second.roi_path = second.roi_path, first.roi_path
    identifier = single_app.state.experiments.run(config)['experiment_id']
    model = Model(enable('results'), tool('experiments.explain_result', {'topic':'errors', 'experiment_id':identifier}))
    events = send(single_app, sid, '哪些图把这个品种认错了？', model)
    answer = events[-1][1]['content']
    assert identifier[:8] in answer and '第 1 个输入' in answer and '召回率 0.00%' in answer
    assert '仅限本地品种' in answer and '采集条件' not in answer and 'test-1' not in answer
    history = journal_messages(single_app.state.experiments.paths.database, sid)
    assert history and '仅限本地品种' not in str(history)
    summary = card(events, 'experiments.explain_result')
    for project in (receipt, historical):
        view = project('experiments.explain_result', json.dumps(summary))
        assert view['topic'] == 'errors' and '仅限本地品种' not in str(view) and 'answer' not in view


def test_silent_experiment_activation_binds_before_validation(single_app, tmp_path):
    sid = owner(single_app)
    config, patch = patch_for(tmp_path)
    path = config['train']['paths'][0]
    test = config['test']['paths'][0]
    model = Model(tool('experiments.draft_update', {**patch, 'expected_revision': 99}),
                  tool('experiments.draft_update', patch))
    events = send(single_app, sid, f'训练 "{path}"，测试 "{test}"', model)
    assert card(events, 'experiments.draft_presentation')['draft_ready'], events
    assert len(model.requests) == 3
    assert names(model.requests[0][1]) >= CORE_TOOLS | observations.READS | {
        'experiments.archive_split', 'experiments.csv_training_prepare', 'experiments.data_profile',
        'experiments.group_split_preview', 'experiments.history_list',
        'experiments.inference_inspect', 'experiments.inference_update', 'experiments.input_inspect',
        'experiments.pairing_preview', 'experiments.sampling_draft', 'experiments.tables_list',
        'preprocess.operators'}
    assert 'experiments.draft_update' in names(model.requests[0][1])
    assert any(row['result_summary'].get('latest_revision') == 0 for event, row in events if event == 'step')
    messages, tools = model.requests[1]
    assert 'experiments.draft_update' in names(tools)
    assert 'TOOL_KIT_NOT_ENABLED' not in system_messages(messages)
    assert '最新 expected_revision 为 0' in system_messages(messages)
    assert next(json.loads(m['content'])['input_sources'] for m in messages
                if m['role'] == 'system' and '"input_sources":' in m['content']) == {
                    'S1':'npz', 'S2':'npz', 'I1':'npz', 'I2':'npz'}
    assert all('tools.enable_kit' != row['tool'] for event, row in events if event == 'step')


def test_unoffered_admin_still_requires_explicit_activation(single_app):
    events = send(single_app, owner(single_app), '核对当前信息', Model(
        tool('settings.llm_get', {}), say('需要先展开设置套件。')))
    assert any(event == 'step' and row['status'] == 'rejected' and
               row['result_summary']['error'] == 'TOOL_KIT_NOT_ENABLED' for event, row in events), events
    assert card(events, 'settings.llm_get') is None


def test_cold_experiment_activation_binds_paths_and_keeps_confirmations(single_app, tmp_path):
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    config, patch = patch_for(tmp_path)
    paths = [config[role]['paths'][0] for role in ('train', 'test')]

    def cold(messages, tools):
        offered = names(tools)
        assert {'tools.enable_kit', 'experiments.input_inspect', 'experiments.archive_split'} <= offered
        assert not offered & (HIDDEN_NAMES | {'annotations.open', 'annotations.prepare'})
        assert 'experiments.draft_update' in offered
        assert 'draft' in next(t['function']['parameters']['properties']['group']['enum']
                               for t in tools if t['function']['name'] == 'tools.enable_kit')
        assert 'SAM 2.1 Tiny' not in system_messages(messages)
        assert all(path not in str(messages) for path in paths)
        return enable('experiment', 'draft')

    def active(messages, tools):
        assert {'experiments.draft_update', 'experiments.draft_get', 'tools.enable_kit'} <= names(tools)
        assert not names(tools) & HIDDEN_NAMES
        assert 'SAM 2.1 Tiny' not in system_messages(messages)
        user = next(m['content'] for m in reversed(messages) if m['role'] == 'user')
        train, test = user.split('训练 ')[-1].split('，测试 ')
        assert 'S1' in train and 'S2' in test and 'S1' not in test and 'S2' not in train
        sources = next(json.loads(m['content'])['input_sources'] for m in messages
                       if m['role'] == 'system' and '"input_sources":' in m['content'])
        assert sources['S1'] == sources['S2'] == 'npz'
        return tool('experiments.draft_update', patch)

    model = Model(cold, active)
    events = send(single_app, sid, f'创建数值分类实验。训练 "{paths[0]}"，测试 "{paths[1]}"', model)
    review = card(events, 'experiments.draft_presentation')
    assert review and review['draft_ready'], events
    assert base.tasks.latest(sid) is None
    assert all(path not in json.dumps(messages, ensure_ascii=False) for path in paths for messages, _ in model.requests)
    no_model = Model()
    machine = machine_for(single_app, sid, no_model)
    bad = list(machine.message(ui_action={'kind': 'experiment_confirm', 'revision': review['draft_revision'] + 1}))
    assert card(bad, 'experiments.run') is None
    done = journaled(single_app, sid, dict(ui_action=dict(kind='experiment_confirm',
                     revision=review['draft_revision'], review_token=base._read(sid)['review_turn'])), no_model)
    task = card(done, 'experiments.run')
    assert task and not no_model.requests, done
    task_id = task['experiment_task_id']
    result = wait_task(base.tasks, sid, task_id)
    assert result['status'] == 'succeeded'
    project = projects.session_project(base.database, sid)
    assert snapshot(base.database, sid, project_id=project)['stage'] == 'experiment_archived'
    resumed = journaled(single_app, sid, {'ui_action': {'kind': 'experiment_resume',
                        'revision': base._read(sid)['revision']}}, no_model)
    assert not card(resumed, 'experiments.draft_presentation')['draft_ready']
    state = snapshot(base.database, sid, project_id=project)
    assert state['stage'] == 'training_draft_incomplete'
    assert state['training_draft']['run_status'] == 'idle'
    assert state['training_draft']['task_id'] == task_id
    assert state['latest_experiment_id'] == result['experiment_id']
    assert state['active_confirmation'] is None


def workspace_draft(app, tmp_path, count=6):
    """Import the paired files locally, then exercise the online training tool."""
    sid, base, _ = imported(app, tmp_path, count=count, prepare_training=False)
    model = Model(enable('experiment', 'inputs'), tool('experiments.workspace_training_prepare', {}))
    events = send(app, sid, '用项目全部已保存标注准备训练方案，接下来对数据进行预处理', model)
    assert card(events, 'experiments.draft_presentation'), events
    assert len(base._read(sid)['document']['workspace_selection']) == count
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None
    return sid, base


def test_prepare_with_discovered_image_refs(single_app, tmp_path):
    _, base, _ = imported(single_app, tmp_path, count=10, prepare_training=False)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    model = Model(tool('datasets.list', {}), tool('workspace.current', {}),
                  enable('experiment', 'inputs'), tool('experiments.workspace_training_prepare',
                  {'cube_ids': [f'D{i}' for i in range(1, 11)], 'expected_count':10,
                   'test_numbers':[7,8], 'inference_numbers':[9,10], 'test_usage':'development_regression'}))
    events = send(single_app, sid, '建分类方案，前六幅训练，第三对之后的两幅开发验证，最后两幅留作推理', model)
    assert card(events, 'experiments.draft_presentation'), events[-3:]
    record = base._read(sid)
    doc = record['document']
    assert record['revision'] == 1 and doc['test_usage'] == 'development_regression'
    numbers = {r['roi_ref']: r['number'] for r in doc['workspace_selection']}
    assert [numbers[m['roi_ref']] for m in doc['train']['members']] == list(range(1,7))
    assert [numbers[m['roi_ref']] for m in doc['test']['members']] == [7,8]
    assert [r['number'] for r in doc['inference_reserve']] == [9,10]
    assert base.tasks.latest(sid) is None

    other = owner(single_app)
    single_app.state.agent_sessions.activate(other)
    failed = send(single_app, other, '新建分类方案，第 11 张测试，其余训练', Model(
        enable('experiment', 'inputs'), tool('experiments.workspace_training_prepare',
        {'saved_images':True, 'test_numbers':[11]})))
    assert not card(failed, 'experiments.draft_presentation')
    assert not (base._read(other) or {}).get('document')
    assert base._read(sid)['revision'] == 1


def test_unbound_image_numbers_rejected_before_project_lookup():
    from spectrumagent.agent.context import resolve_arguments
    from spectrumagent.data import DataError
    for ref in ('1','D42'):
        with pytest.raises(DataError) as exc:
            resolve_arguments({},'experiments.workspace_training_prepare',{'cube_ids':[ref]})
        assert exc.value.code == 'TOOL_ARGS_INVALID'


def test_active_workspace_numbered_split(single_app, tmp_path):
    sid, base = workspace_draft(single_app, tmp_path, count=12)
    model = Model(tool('experiments.workspace_split', {'test_numbers': [4, 8, 12]}))
    events = send(single_app, sid, '4、8、12测试，其他用来训练', model)
    assert card(events, 'experiments.draft_presentation'), events
    assert 'workspace_selection' in str(model.requests[0][0])
    get = next(t['function'] for t in model.requests[0][1] if t['function']['name'] == 'experiments.draft_get')
    assert 'query' in get['parameters']['properties']
    view = base._read(sid)['document']
    assert len(view['test']['members']) == 3 and len(view['train']['members']) == 9
    assert base.tasks.latest(sid) is None


def test_training_receipt_and_repeat_then_inspect(single_app, tmp_path):
    sid, base = workspace_draft(single_app, tmp_path)
    revision = base._read(sid)['revision']
    patch = dict(train=dict(kind='roi_images', region_method='region_mean'))
    def finish(messages, tools):
        receipt = json.loads(messages[-1]['content'])
        assert json.loads(receipt['extraction'])['region_method'] == 'region_mean'
        return say('已更新取谱。')
    first = Model(tool('experiments.draft_update', dict(expected_revision=revision, **patch)), finish)
    events = send(single_app, sid, '改成每区域取均值', first)
    assert len(first.requests) == 2 and events[-1][0] == 'done'
    assert card(events, 'experiments.draft_presentation')['draft_revision'] == revision + 1
    repeated = Model(tool('experiments.draft_update', dict(expected_revision=revision+1, **patch)))
    events = send(single_app, sid, '仍然按区域平均', repeated)
    assert len(repeated.requests) == 1 and '无需重复保存' in str(events[-1])
    shown = send(single_app, sid, '重新展示当前方案', Model(tool('experiments.inspect', {})))
    assert card(shown, 'experiments.draft_presentation')['draft_revision'] == revision + 1
    follow = Model(tool('experiments.draft_get', {'query':{'topic':'extraction'}}), tool('experiments.inspect', {}))
    events = send(single_app, sid, '核对取谱参数并展示方案', follow)
    values = json.loads(next(m['content'] for m in reversed(follow.requests[1][0]) if m['role']=='tool'))
    assert values.get('region_method') == 'region_mean', values
    assert json.loads(values['current_values'])['neighborhood'] == 1
    assert card(events, 'experiments.draft_presentation'), events[-1]
    assert base._read(sid)['revision'] == revision + 1


def test_invalid_grid_rejected_and_legacy_grid_diagnosed(single_app, tmp_path):
    from backend.database import connect_database
    from spectrumagent.agent.model_views import receipt
    from spectrumagent.data import DataError
    from spectrumagent.experiments.conversation import _validate_explicit_values

    sid, base = workspace_draft(single_app, tmp_path)
    before = base._read(sid)
    rev = before['revision']
    grid = dict(kind='grid', start_nm=1000., stop_nm=1651., step_nm=2.)
    for invalid in (grid, dict(grid, stop_nm=998.), dict(grid, stop_nm=21000.)):
        with pytest.raises(ValueError, match='9999'):
            DraftUpdate(expected_revision=rev, axis=invalid)
    patch = dict(expected_revision=rev, axis=grid)
    with pytest.raises(DataError) as rejected:
        _validate_explicit_values(before['document'], patch, [])
    assert rejected.value.code == 'EXPERIMENT_AXIS_INVALID'
    model = Model(tool('experiments.draft_update', patch), say('请核对步长。'))
    events = send(single_app, sid, '更改网格', model)
    assert '9999' in str(events) or '9999' in str(model.requests[1:])
    assert base._read(sid) == before
    doc = dict(before['document'], axis=grid)
    with connect_database(base.database) as db:
        db.execute('UPDATE experiment_dialogue SET document_json=?, reviewed_revision=NULL WHERE session_id=?',
                   (json.dumps(doc), sid))
        db.commit()
    for name, args in [('experiments.draft_get', {}), ('experiments.inspect', {}),
                       ('experiments.request_run', dict(flow='training', expected_revision=rev))]:
        events = send(single_app, sid, '核对训练方案', Model(tool(name, args), say('请核对波长轴。')))
        result = card(events, name)
        assert result and 'axis' in json.loads(receipt(name, result)['validation_issues']), events[-1]
    assert base.tasks.latest(sid) is None


def test_legacy_missing_quality_reaches_planner(single_app, tmp_path):
    from backend.database import connect_database
    sid, base = workspace_draft(single_app, tmp_path)
    base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'], test_numbers=[2,5]))
    doc = base._read(sid)['document']
    del doc['train']['quality']['min_mean']
    del doc['test']['quality']['min_std']
    with connect_database(base.database) as db:
        db.execute('UPDATE experiment_dialogue SET document_json=?, reviewed_revision=NULL WHERE session_id=?',
                   (json.dumps(doc), sid))
        db.commit()
    question = base.view(sid)['question']
    assert '最小均值' in question and '最小标准差' in question, question

    model = Model(say('需要补充最小均值与最小标准差。'))
    events = send(single_app, sid, '这些缺失项是什么意思？', model)
    assert len(model.requests) == 1 and '需要补充最小均值' in str(events[-1])
    drafts = [json.loads(m['content'])['experiment_draft'] for m in model.requests[0][0]
              if m['role']=='system' and m['content'].startswith('{"experiment_draft":')]
    assert [d.get('validation_issues') for d in drafts] == [['train.quality.min_mean','test.quality.min_std']]
    assert drafts[0]['image_split']['test_numbers'] == [2, 5]


def test_path_redaction_preserves_prose_separators():
    prose = 'infer_PE / infer_PET；**分类训练 / Study**'
    assert not ABSOLUTE_FRAGMENT.search(prose)
    for path in ('/Users/a/b', '/etc/passwd', '/tmp/with space/x.npz', r'C:\private folder\x.npz', r'\\server\share\a.npz'):
        assert path not in ABSOLUTE_FRAGMENT.sub('本地输入源', f'打开 {path}')
        [message] = _hide_user_paths([{'role': 'user', 'content': f'打开 {path}'}])
        assert message['content'].strip() == '打开  本地输入源'


def test_core_prompt_explains_saved_annotations_and_confirmation(single_app):
    def answer(messages, tools):
        prompt = system_messages(messages)
        assert '统一训练方案' in prompt and 'need_preprocess' not in prompt
        assert all(word in prompt for word in ('卡片主按钮', '确认训练', '确认寻优', '确认推理'))
        return say('可以使用已保存的标注。')

    model = Model(answer)
    assert send(single_app, owner(single_app), '这些图已经标注了，下一步怎么做？', model)[-1][0] == 'done'


def test_inference_inspect_recovers_with_safe_header_summary(single_app, tmp_path):
    sid = owner(single_app)
    directory = tmp_path / 'private-envi'
    directory.mkdir()
    (directory / '00-damaged.hdr').write_text('broken')
    source = directory / 'private-file.hdr'
    envi_scene(source, np.arange(1100, 1145, 5))
    base = single_app.state.agent_tools.experiment_dialogue
    base.capture(sid, f'训练数据 "{directory}"')
    base.inference.capture(sid, f'推理 "{directory}"')
    inspect = lambda ref: tool('experiments.inference_inspect', {'source_ref': ref})

    def wrong_ref(messages, _):
        user = next(m['content'] for m in reversed(messages) if m['role'] == 'user')
        assert '同一输入源（推理引用 I1；实验引用 S1）' in user and 'S1、I1' not in user
        return inspect('S1')

    def recover(messages, _):
        assert not any(m['role'] == 'tool' for m in messages)
        assert '可用引用包含 I1' in system_messages(messages)
        return inspect('I1')

    model = Model(wrong_ref, recover, say('已核验输入。'))
    events = send(single_app, sid, f'请检查 "{directory}" 的推理输入', model)
    assert events[-1][0] == 'done' and not any(event == 'error' for event, _ in events), events
    assert [d['status'] for k, d in events if k == 'step' and
            d['tool'] == 'experiments.inference_inspect'] == ['rejected', 'ok']
    metadata = card(events, 'experiments.inference_inspect')
    assert metadata['envi_files'] == 2 and metadata['envi_bands'] == 9
    assert metadata['envi_wavelength_min'] == 1100 and metadata['envi_wavelength_max'] == 1140
    assert metadata['envi_has_wavelength_units'] and metadata['envi_wavelength_unit'] == 'nm'
    assert all(secret not in str(events) + str(model.requests) for secret in (str(directory), source.name, '00-damaged'))


def test_finished_experiment_does_not_capture_new_inference_path(single_app, tmp_path):
    from backend.database import connect_database

    sid, base, _, _ = seeded(single_app, tmp_path)
    with connect_database(base.database) as db:
        db.execute("UPDATE experiment_dialogue SET run_status='succeeded' WHERE session_id=?", (sid,))
    previous = base._read(sid)['sources']
    path = tmp_path / 'independent-inference'
    path.mkdir()
    model = Model(enable('inference'), say('可以检查 I1。'))
    events = send(single_app, sid, f'请用归档模型推理 "{path}"', model)
    assert events[-1][0] == 'done' and base._read(sid)['sources'] == previous
    # Discovery projects an alias. Only an admitted input operation can persist it.
    assert 'I1' in system_messages(model.requests[-1][0]) and str(path) not in str(model.requests)
    assert base.inference.read(sid) is None


@pytest.mark.parametrize('command', ['发起寻优', '预处理用默认'])
def test_workspace_training_uses_native_tool(single_app, tmp_path, command):
    sid, base, _ = imported(single_app, tmp_path, prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    assert not (base._read(sid) or {}).get('document')
    model = Model(enable('experiment', 'inputs'), tool('experiments.workspace_training_prepare', {}))
    events = send_request(single_app, sid, '使用整个项目已保存标注建稿，' + command, model)
    receipt = card(events, 'experiments.workspace_training_prepare')
    review = card(events, 'experiments.draft_presentation')
    assert receipt and review and review['draft_revision'] == receipt['revision'] == base._read(sid)['revision'], events
    assert not card(events, 'experiments.run') and not card(events, 'experiments.study_prepare')
    assert base._read(sid)['document']['workspace_selection']
    assert base.study.latest(sid) is None and base.tasks.latest(sid) is None
    assert len(model.requests) == 3 and events[-1][0] == 'done'


def test_closed_draft_is_not_a_pending_task_even_after_followups(single_app, tmp_path):
    from spectrumagent.agent.session_summary import session_summary
    sid, base, _, _ = seeded(single_app, tmp_path)
    assert session_summary(base, sid)['training_draft_state'] == 'editing'
    assert base.presented(sid, 'private-token')['can_run']
    assert session_summary(base, sid)['training_draft_state'] == 'awaiting_confirmation'
    assert base.cancel(sid)
    before = base._read(sid)
    assert before['document'] and before['run_status'] == 'idle'
    for question in ('我现在手上还有哪些没处理完的事情？', '这份草稿不是取消了吗？'):
        model = Model(enable('results'), tool('experiments.session_summary', {}), say('训练草稿已关闭，无待办。'))
        events = send(single_app, sid, question, model)
        result = card(events, 'experiments.session_summary')
        assert result['pending_count'] == 0 and json.loads(result['pending_json']) == []
        assert result['training_draft_state'] == 'closed' and result['running_json'] == '[]'
        assert names(model.requests[0][1]) >= observations.READS | {
            'datasets.describe', 'tools.enable_kit', 'workspace.current', 'experiments.data_profile',
            'experiments.draft_resume', 'experiments.draft_update', 'experiments.history_list',
            'preprocess.operators'}
        assert 'experiments.session_summary' in names(model.requests[1][1])
        wire = next(json.loads(m['content']) for m in reversed(model.requests[-1][0]) if m['role'] == 'tool')
        assert wire['training_draft_state'] == 'closed' and wire['pending_json'] == '[]'
        assert 'private-token' not in str(model.requests) and str(tmp_path) not in str(model.requests)
    read = Model(enable('experiment'), tool('experiments.draft_get', {}), say('已关闭。'))
    draft = card(send(single_app, sid, '再核对一次草稿', read), 'experiments.draft_get')
    assert not draft['active'] and not draft['ready'] and draft['state'] == 'closed'
    assert draft['revision'] == before['revision'] and base._read(sid) == before
    assert not base.confirmation(sid, 'experiment')
    assert session_summary(base, owner(single_app))['training_draft_state'] == 'absent'


def test_training_axis_visible_without_band_canvas(single_app, tmp_path):
    sid, base, _ = imported(single_app, tmp_path)
    from spectrumagent.agent.experiment_context import draft_metadata
    assert draft_metadata(base, sid)['wavelength_step_range_nm'] == [10.,10.]
    model = Model(enable('experiment','draft'), say('间隔为 10 nm。'))
    send_request(single_app, sid, '这份训练数据波长间隔是多少？', model)
    assert any(json.loads(m['content']).get('experiment_draft', {}).get('wavelength_step_range_nm') == [10.,10.]
               for messages,_ in model.requests for m in messages
               if m['role'] == 'system' and m['content'].startswith('{"experiment_draft":'))
    assert all(not any(n.startswith('annotations.band_') for n in names(tools)) for _,tools in model.requests)


def test_active_draft_metadata_reads_only_sqlite(single_app, tmp_path, monkeypatch):
    from builtins import open as file_open
    from io import open as io_open

    sid, base, config, _ = seeded(single_app, tmp_path)
    document = base._read(sid)['document']
    revision = base._read(sid)['revision']
    sources = {Path(config[role]['paths'][0]) for role in ('train', 'test')}

    def checked_open(original):
        def check(file, *args, **kwargs):
            assert not isinstance(file, (str, Path)) or Path(file) not in sources
            return original(file, *args, **kwargs)
        return check

    monkeypatch.setattr('builtins.open', checked_open(file_open))
    monkeypatch.setattr('io.open', checked_open(io_open))
    monkeypatch.setattr(np, 'load', lambda *_args, **_kwargs: pytest.fail('draft metadata opened spectral data'))

    from spectrumagent.agent.experiment_context import draft_metadata
    metadata = draft_metadata(base, sid)
    assert metadata['revision'] == revision
    assert all(metadata[key] == document[key] for key in ('preprocessing', 'model', 'classes', 'test_usage'))
    assert not any(str(path) in str(metadata) for path in sources)

    def answer(messages, tools):
        context = next(json.loads(message['content']) for message in messages
                       if message['role'] == 'system' and message['content'].startswith('{"experiment_draft":'))
        from spectrumagent.agent.model_facts import fact
        safe = fact('experiment.facts', {'experiment_draft': draft_metadata(base, sid, compact=True)})
        assert context['experiment_draft'] == safe['experiment_draft']
        assert context['experiment_draft']['revision'] == revision
        assert 'classes' not in context['experiment_draft']
        assert 'plan' not in context['experiment_draft']
        assert not any(str(path) in str(messages) for path in sources)
        assert '以 experiment_draft 为准，已知修订与参数无需再查。' in system_messages(messages)
        assert '先读draft_get获得真实revision' not in system_messages(messages)
        return tool('experiments.draft_get', {})

    model = Model(answer, say('已读取草稿。'))
    events = send(single_app, sid, '核对一下当前草稿', model)
    assert card(events, 'experiments.draft_get')['revision'] == revision


def test_study_preview_groups_the_actual_svm_grid():
    from spectrumagent.experiments.study import structured_options, preview_grid
    settings = structured_options(dict(model_kinds=['svm'], svm_c=[.1,1,10]), list(range(20)), [])
    grid = preview_grid(settings, settings['other_models'])
    assert (grid['prepCount'], grid['modelCount']) == (20, 6)
    assert ['归一化', ['无', 'L2', 'SNV', '标准化']] in grid['preparations']
    assert ['SG 参数', ['窗口 9、15', '2 阶多项式']] in grid['preparations']
    assert grid['models'] == [[kernel, ['C = 0.1','C = 1','C = 10']] for kernel in ('SVM 线性核','SVM RBF 核')]


def test_study_does_not_read_holdout_and_mixed_writes_are_rejected(single_app, tmp_path, monkeypatch):
    sid, base, config, _ = seeded(single_app, tmp_path)
    holdout = Path(config['test']['paths'][0])
    load = np.load

    def check(file, *args, **kwargs):
        assert not isinstance(file, (str, Path)) or Path(file) != holdout
        return load(file, *args, **kwargs)

    monkeypatch.setattr(np, 'load', check)
    accepted = tool('experiments.study_prepare', MULTIMODEL)
    previous = base._read(sid)['revision']
    mixed = tool('experiments.draft_update', {'expected_revision': previous, 'name': '不应写入'})
    mixed.tool_calls.extend(accepted.tool_calls)
    single_app.state.agent_sessions.activate(sid)
    events = send_request(single_app, sid, '比较三种模型并修改参数', Model(enable('experiment', 'study'), mixed))
    assert events[-1][0] == 'clarify' and '本组未执行' in events[-1][1]['question']
    assert base._read(sid)['revision'] == previous and not base.study.draft_summary(sid)
    assert not card(events, 'experiments.draft_update') and not card(events, 'experiments.study_prepare')
    model = Model(enable('experiment', 'study'), accepted)
    events = send_request(single_app, sid, '发起寻优，折数 3，预处理候选原谱、吸光度和 MSC，模型 PLS-DA、SVM、RF', model)
    assert '确认更新寻优预览' not in str(events[-1]), events
    preview = card(events, 'experiments.study_preview')
    assert preview and len(model.requests) == 2 and base.study.latest(sid) is None, events
    grid = json.loads(preview['study_grid_json'])
    assert grid['folds'] == 3 and grid['prepCount'] * grid['modelCount'] > 0
    assert any(name.startswith('SVM') for name, _ in grid['models'])
    assert base.confirmation(sid)[2] == preview['study_preview_id']


def test_sample_evaluation_uses_open_form_on_next_turn(single_app, tmp_path):
    base = single_app.state.agent_tools.experiment_dialogue
    identifier = base.service.run(roi_config(tmp_path))['experiment_id']
    sid = owner(single_app)
    first = Model(enable('results'), tool('experiments.sample_evaluation_get', {'experiment_id': identifier}))
    events = send(single_app, sid, '打开这个实验的实物级评价表单 '+identifier, first)
    form = card(events, 'experiments.sample_evaluation_get')
    assert form and form['applicable'], events
    opened = events[-1][1]['content']
    assert f'已打开实验 {identifier[:8]}' in opened and '尚未声明' in opened

    def update(messages, tools):
        assert 'sample_evaluation_form' in str(messages)
        assert names(tools) >= KIT_MEMBERS['results'] | {'tools.enable_kit', 'datasets.describe', 'workspace.current'}
        assert not names(tools) & {'experiments.run', 'experiments.study', 'experiments.inference_run'}
        assert 'SAM 2.1 Tiny' not in system_messages(messages)
        return tool('experiments.sample_evaluation_update', {'experiment_id': identifier,
                    'expected_revision': form['revision'], 'mode': 'IMAGE', 'minimum_valid': 100})

    second = Model(update)
    events = send(single_app, sid, '一图一物，有效观测阈值100', second)
    saved = card(events, 'experiments.sample_evaluation_update')
    assert saved['mode'] == 'IMAGE'
    answer = events[-1][1]['content']
    assert all(text in answer for text in (identifier[:8], '已保存为修订 1', 'IMAGE', 'N=100',
                                          f"训练纳入 {saved['train_included']}，排除 {saved['train_excluded']}",
                                          f"测试纳入 {saved['test_included']}，排除 {saved['test_excluded']}"))
    assert len(second.requests) == 1


@pytest.mark.parametrize('kind', ['npz', 'envi'])
def test_inference_binds_paths_and_previews_only(single_app, tmp_path, kind):
    identifier, inference = train(single_app, tmp_path, image=kind == 'envi')
    sid = owner(single_app)
    if kind == 'npz':
        path, _, _ = input_file(tmp_path)
        options = {'kind': kind, 'spectra_key': 'X', 'wavelengths_key': 'wavelengths_nm', 'input_stage': 'spectra'}
    else:
        path = tmp_path / 'inference.hdr'
        envi_scene(path, np.arange(1100, 1145, 5))
        options = {'kind': kind, 'wavelength_unit': 'nm', 'mapping_window_nm': 5,
                   'nearest_tolerance_nm': 2, 'quality': {'min_mean': 0, 'min_std': 0, 'max_zero_fraction': 1, 'saturation': None},
                   'foreground': {'mode': 'none'}}

    def update(messages, tools):
        assert 'experiments.inference_get' in names(tools)
        assert any(m['role'] == 'user' and 'I1' in m['content'] for m in messages)
        return tool('experiments.inference_update', {'expected_revision': 1, 'model_id': identifier,
                    'advice': '无真值推理无需标签。', 'input': {**options, 'source_refs': ['I1']}}).model_copy(
                        update={'content': '本轮已按已选模型配置。'})

    model = Model(enable('inference'), update)
    events = send(single_app, sid, f'用模型 {identifier} 对 "{path}" 做分类推理，推理需要提供标签吗？', model)
    receipt = card(events, 'experiments.inference_presentation')
    preview = json.loads(receipt['inference_card_json'])
    assert preview['ready'] and preview['advice'] == '无真值推理无需标签。', events
    assert preview['notes'] == '本轮已按已选模型配置。'
    # The progress note is already rendered by InferenceDraftCard and must not be duplicated.
    assert preview['advice'] in events[-1][1]['question']
    assert preview['notes'] not in events[-1][1]['question']
    assert 'advice' not in inference.read(sid)['document'] and len(model.requests) == 2
    assert all(str(path) not in json.dumps(messages, ensure_ascii=False) for messages, _ in model.requests)
    assert inference.read(sid)['run_id'] is None
    before = inference.read(sid)
    denied = send(single_app, sid, '确认推理', Model(say('请在核对卡操作。')))
    assert denied[-1][0] in ('done', 'clarify') and not card(denied, 'experiments.inference_run')
    assert inference.read(sid) == before

    manual = Model()
    if kind == 'npz':
        payload = json.loads(receipt['inference_card_json'])
        finished = list(machine_for(single_app, sid, manual).message(ui_action={
            'kind': 'inference_confirm', 'revision': payload['revision'], 'review_token': payload['review_token']}))
    else:
        finished = confirm_current(single_app, sid, 'inference')
    submitted = card(finished, 'experiments.inference_run')
    assert submitted and not manual.requests, finished
    assert wait(inference.service, identifier, submitted['inference_run_id'])['status'] == 'succeeded'
    previous = inference.read(sid)
    if kind == 'envi':
        question = '我上一次推理使用的模型，是怎么训练出来的？'
        opened = send(single_app, sid, question, Model(enable('results'),
                      tool('experiments.history_select', {'experiment_id': identifier})))
        assert card(opened, 'experiments.history_select')['archived_experiment_id'] == identifier
        assert '标准化' in opened[-1][1]['content'] and 'PLS-DA' in opened[-1][1]['content']

        def explain_training(messages, tools):
            assert '不调用 history_select' in system_messages(messages)
            answer = json.loads(messages[-1]['content'])['answer']
            assert all(part in answer for part in (identifier, previous['run_id'], '标准化', 'PLS-DA', '潜变量 2'))
            assert not any(part in answer for part in ('train.npz', 'test.npz', path.name, str(tmp_path)))
            return say('该模型使用标准化和 PLS-DA。')

        (tmp_path / 'newer').mkdir()
        other_id, _ = train(single_app, tmp_path / 'newer')
        inference.base.select(sid, other_id)
        traced = send(single_app, sid, question, Model(enable('results'),
                      tool('experiments.explain_result', {'topic':'inference'}), explain_training))
        assert traced[-1][1]['content'] == '该模型使用标准化和 PLS-DA。'
        assert not card(traced, 'experiments.history_select')
        assert inference.base.focus(sid)[1] == other_id
        inference.base.select(sid, identifier)  # Training archive now has focus.
        def diagnose(messages, tools):
            result = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
            assert result['topic'] == 'inference'
            assert all(k in result['answer'] for k in ('无真值', '覆盖率', '预测分布', '未分类原因', '亮度', '侧边'))
            assert path.name not in result['answer'] and str(tmp_path) not in result['answer']
            return say('已核对推理覆盖率。')

        query = Model(enable('results'), tool('experiments.explain_result', {'topic':'inference'}), diagnose)
        events = send(single_app, sid, '觉得之前那个推理结果一般，你帮我看看还有哪里可以调整。', query)
        assert events[-1][1]['content'] == '已核对推理覆盖率。'
        assert inference.base.focus(sid)[0] == 'experiment' and inference.read(sid) == previous
        from spectrumagent.agent.session_summary import session_summary
        assert session_summary(inference.base, sid)['inference_state'] == 'succeeded'
        missing = Model(enable('results'), tool('experiments.explain_result', {'topic':'inference'}), say('请先打开推理结果。'))
        other = send(single_app, owner(single_app), '上次推理效果如何？', missing)
        assert '没有可定位' in card(other, 'experiments.explain_result')['answer']
        single_app.state.agent_sessions.activate(sid)
    model = Model(enable('inference'), tool('experiments.inference_update', {
        'expected_revision': previous['revision'], 'reset': True}))
    events = send(single_app, sid, '修改已完成的推理参数', model)
    readonly = card(events, 'experiments.inference_presentation')
    assert readonly and not json.loads(readonly['inference_card_json'])['editable'], events
    assert inference.read(sid)['run_id'] == previous['run_id']
    new_path = path.with_name('new-input' + path.suffix)
    new_path.write_bytes(path.read_bytes())
    direct = Model(tool('experiments.inference_inspect', {'source_ref': 'I1'}))
    events = send(single_app, sid, f'用模型 {identifier} 对 "{new_path}" 再次推理', direct)
    assert len(direct.requests) == 1 and 'experiments.inference_inspect' in names(direct.requests[0][1])
    assert 'I1' in str(direct.requests[0][0][-1]) and 'I2' not in str(direct.requests[0][0][-1])
    assert card(events, 'experiments.inference_inspect') == {'restart_requested': True}
    assert inference.read(sid) == previous
    assert json.loads(card(events, 'experiments.inference_presentation')['inference_card_json'])['restart_token']
    assert inference.read(sid)['run_id'] == previous['run_id']
    no_model = Model()
    restart = json.loads(card(events, 'experiments.inference_presentation')['inference_card_json'])
    reopened = list(machine_for(single_app, sid, no_model).message(ui_action={
        'kind':'inference_restart', 'revision':restart['revision'], 'token':restart['restart_token']}))
    assert card(reopened, 'experiments.inference_presentation'), reopened
    draft = inference.read(sid)
    assert draft['run_id'] is None and draft['sources']['I1'] == str(new_path)
    assert not no_model.requests


def test_external_pairing_and_group_split_preview_through_model_tools(single_app, tmp_path):
    paired_root = tmp_path / 'paired'
    paired_root.mkdir()
    fields = pairing_inputs(paired_root)
    sid = owner(single_app)
    groups = ('训练原图', '训练标注', '测试原图', '测试标注')
    message = '检查外部 ENVI ROI 配对，' + '，'.join(
        f'{name} "{fields[name][0]}"' for name in groups)
    model = Model(tool('experiments.pairing_preview', {
        'train_images': ['S1'], 'train_annotations': ['S2'], 'test_images': ['S3'], 'test_annotations': ['S4']}))
    events = send(single_app, sid, message, model)
    paired = card(events, 'experiments.pairing_preview')
    assert paired and paired['pairing_preview_id'], events
    assert 'experiments.pairing_preview' in names(model.requests[0][1])

    split_root = tmp_path / 'split'
    split_root.mkdir()
    _, mapping = demo_data(split_root)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    model = Model(tool('workspace.current', {}), tool('experiments.group_split_preview', {
        'images': ['S1'], 'annotations': ['S2'], 'groups': 'S3', 'test_percent': 33}))
    events = send_request(single_app, sid, f'核对外部原图 "{split_root / "原图"}" 和标注 "{split_root / "标注"}"，按 "{mapping}" 做分组划分，测试比例 33%。', model)
    preview = card(events, 'experiments.group_split')
    assert preview and preview['split_ready'] and preview['split_id'], events
    assert 'experiments.group_split_preview' in names(model.requests[0][1])
    assert any(m['role'] == 'tool' and 'annotated_count' in m['content'] for m in model.requests[1][0])


def test_training_operator_discovery_uses_live_catalog_without_a_draft(single_app):
    sid = owner(single_app)
    def discover(messages, tools):
        assert 'preprocess.operators' in names(tools)
        assert 'preprocess.runs' not in names(tools)
        return tool('preprocess.operators', {})  # The experiment kit defaults to the training catalog.

    def detail(messages, tools):
        result = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
        operators = json.loads(result['operators_json'])
        assert result['count'] == len(operators) == 11 and len(result['operators_json']) < 4000
        assert {'snv','savgol','msc','band_aggregate','band_select','pca'} <= operators.keys()
        assert {item['method'] for item in operators['band_select']['variants']} == {'vip','spa','explicit'}
        assert 'window' in operators['savgol']['parameters']
        return tool('preprocess.operators', {'adapter':'experiments.pipeline','op':'snv'})

    model = Model(enable('experiment'), discover, detail, say('已核对训练算子和 SNV 参数。'))
    events = send(single_app, sid, '介绍一下我们现有的能用的算子', model)
    assert events[-1][0] == 'done', events
    assert names(model.requests[0][1]) >= CORE_TOOLS | observations.READS | {'experiments.data_profile','preprocess.operators'}
    assert 'preprocess.operators(adapter="experiments.pipeline")' in system_messages(model.requests[1][0])
    assert json.loads(model.requests[-1][0][-1]['content'])['operator_1_default_ddof'] == 1
    draft = single_app.state.agent_tools.experiment_dialogue._read(sid)
    assert draft is None


def test_training_catalog_stays_default_alongside_workbench_recipes(single_app):
    sid = owner(single_app)
    def query(messages, tools):
        prompt = system_messages(messages)
        assert '优先使用 modeling.regression_plan_get' not in prompt
        assert '按配方预处理并训练' not in prompt
        discovery = next(t['function'] for t in tools if t['function']['name'] == 'preprocess.operators')
        assert all(word in discovery['description'] for word in
                   ('分类', '回归', 'experiments.pipeline', 'preprocess.image_run'))
        return tool('preprocess.operators', {})

    def check_default(messages, tools):
        result = json.loads(messages[-1]['content'])
        assert result['adapter'] == 'experiments.pipeline'
        assert 'band_select' in json.loads(result['operators_json'])
        return tool('preprocess.operators', {'adapter': 'preprocess.image_run'})

    def check_workbench(messages, tools):
        result = json.loads(messages[-1]['content'])
        assert result['adapter'] == 'preprocess.image_run'
        catalog = json.loads(result['operators_json'])
        assert 'sg_derivative' in catalog and 'band_select' not in catalog
        assert 'operator_1_conditions' not in result
        return tool('preprocess.operators', {'adapter': 'preprocess.image_run', 'op': 'snv'})

    model = Model(enable('preprocess_recipe'), enable('experiment'), query, check_default, check_workbench,
                  say('已核对两个目录。'))
    events = send(single_app, sid, '先介绍训练算子，再查工作台高级配方中的 SNV。', model)
    assert events[-1][0] == 'done', events
    assert json.loads(model.requests[-1][0][-1]['content'])['operator_1_adapter'] == 'preprocess.image_run.snv'


def test_workspace_reports_current_facts_without_recipe_catalog(single_app, tmp_path):
    sid, _, _ = imported(single_app, tmp_path, 2, prepare_training=False)
    model = Model(tool('workspace.current', {'limit': 1}), say('已标注，可配置训练。'))
    events = send(single_app, sid, 'ROI 都画完了，还要先跑预处理吗？', model)
    local = card(events, 'workspace.current')
    assert local['sample_count'] == local['annotated_count'] == 2
    assert local['current_recipe_result_count'] == 0 and local['requires_recipe_before_training'] is False
    assert local['truncated'] and local['next_offset'] == 1
    assert local['sample_1_status'] == 'need_preprocess'
    data = json.loads(next(m['content'] for m in reversed(model.requests[-1][0]) if m['role'] == 'tool'))
    assert data['sample_1_status'] == '已标注，可配置训练'
    assert 'sample_1_run_id' not in data and 'sample_2_status' not in data
    assert not any(key.startswith('recipe_') for key in data)
    assert '塑料 SNV' not in str(data)
    assert '类别' in data['training_entry']
    followup = Model(tool('datasets.list', {}), say('已核对。'))
    send(single_app, sid, '这些样品现在是什么状态？', followup)
    replies = [json.loads(m['content']) for m in followup.requests[-1][0] if m['role'] == 'tool']
    assert replies[-1]['dataset_1_workflow_status'] == '已标注，可配置训练'
    assert 'need_preprocess' not in str(replies)


def test_explicit_recipe_query_keeps_builtin_and_history_separate_from_training(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    model = Model(enable('preprocess_recipe'), tool('preprocess.recipes', {}),
                  tool('workspace.current', {}), tool('preprocess.runs', {}), say('已核对。'))
    events = send(single_app, sid, '查看当前有哪些高级预处理配方和历史运行记录', model)
    assert card(events, 'preprocess.recipes')['recipe_1_is_default']
    recipes, current, history = [json.loads(m['content']) for m in model.requests[-1][0] if m['role'] == 'tool'][-3:]
    assert recipes['recipe_1_source'] == '系统内置' and recipes['recipe_1_step_1_op'] == 'snv'
    assert not {'ai_operators', 'sg_parameter_rules', 'sg_data_conditions', 'baseline'} & recipes.keys()
    assert 'recipe_1_version_id' not in recipes and card(events, 'preprocess.recipes')['recipe_1_version_id']
    assert current['annotated_count'] == 0 and not current['truncated']
    assert 'recipe_1_name' not in current
    assert history['total'] == 0 and history['query_scope'] == '本会话最近一次预处理提交'


def test_explain_and_ordinary_kits_share_the_main_loop(single_app, tmp_path):
    base = single_app.state.agent_tools.experiment_dialogue
    identifier = base.service.run(ExperimentConfig.model_validate(config_for(tmp_path)))['experiment_id']
    def cold(messages, tools):
        assert 'ui.show' not in names(tools)
        assert 'experiments.explain_result' in names(tools)
        discovery = next(t['function'] for t in tools if t['function']['name'] == 'tools.enable_kit')
        assert 'results' in discovery['parameters']['properties']['kit']['enum']
        return enable('results')

    def explain(messages, tools):
        assert KIT_MEMBERS['results'] <= names(tools)
        assert 'experiments.draft_update' in names(tools)
        assert not names(tools) & (HIDDEN_NAMES | {'experiments.inference_update'})
        return tool('experiments.explain_result', {'experiment_id': identifier, 'topic': 'coefficients'})

    model = Model(cold, explain)
    events = send(single_app, owner(single_app), '解读 PLS-DA 回归系数图 '+identifier, model)
    assert 'VIP' in events[-1][1]['content'], events
    for kit, question, name in (
        ('annotation', '如何标注区域', 'annotations.review'),
        ('preprocess_recipe', '查看预处理算子', 'preprocess.operators'),
        ('regression', '查看回归草稿', 'modeling.regression_plan_get'),
        ('admin', '查看已登记的数据源', 'sources.list'),
    ):
        def continuation(messages, tools):
            assert name in names(tools)
            assert not names(tools) & HIDDEN_NAMES
            from spectrumagent.agent.tool_policy import PLANNING, TRIAL_READS
            assert 'preprocess.adoption' not in names(tools)  # no completed trial
            assert not names(tools) & (TRIAL_READS - {'preprocess.preview'})
            assert ('annotations.open' in names(tools)) == (kit == 'annotation')
            if kit == 'annotation':
                assert all(term in system_messages(messages) for term in ('不默认打开首图', '保存须用户', 'SAM 无需超像素', '轮廓分数不表示材质'))
            else:
                assert 'SAM 无需超像素' not in system_messages(messages)
            return tool(name, {}) if kit != 'annotation' else say('标注工具已展开，请选择原图。')

        replies = [enable(kit), continuation] + ([say('已核对工具结果。')] if kit != 'annotation' else [])
        ordinary = Model(*replies)
        events = send(single_app, owner(single_app), question, ordinary)
        assert events[-1][0] == 'done', events


def test_public_operator_tool_does_not_silently_unlock_experiment_in_work_session(single_app, monkeypatch):
    model = Model(tool('preprocess.operators', {}), say('请先展开工作台配方工具。'))
    machine = machine_for(single_app, owner(single_app), model)
    monkeypatch.setattr(machine.tools, 'work', True)
    events = list(machine.message(content='有哪些工作台算子？'))
    assert 'preprocess.operators' in names(model.requests[0][1])
    assert card(events, 'preprocess.operators') is not None, events
    for _, tools in model.requests:
        assert not any(name.startswith('experiments.') for name in names(tools))
        discovery = next(t['function'] for t in tools if t['function']['name'] == 'tools.enable_kit')
        assert 'experiment' not in discovery['parameters']['properties']['kit']['enum']


@pytest.mark.parametrize('request_tool', [enable('results'), enable('experiment'), tool('experiments.history_list', {}),
                                          tool('experiments.session_summary', {})])
def test_results_kit_does_not_escape_work_session(single_app, monkeypatch, request_tool):
    sid = owner(single_app)
    machine = machine_for(single_app, sid, Model(request_tool, say('请进入全局会话。')))
    # Keep the real scoped registry and force its work-session policy for this fixture.
    monkeypatch.setattr(machine.tools, 'work', True)
    events = list(machine.message(content='查看归档里的实物级评价'))
    # tasks.observe also belongs to the local recipe kit and resolves in-session only.
    for _, tools in machine.llm.requests:
        assert not (names(tools) & (KIT_MEMBERS['results'] - {'tasks.observe'}))
        discovery = next(t['function'] for t in tools if t['function']['name'] == 'tools.enable_kit')
        assert not {'results', 'experiment', 'inference'} & set(discovery['parameters']['properties']['kit']['enum'])
    assert card(events, 'tools.enable_kit') is None
    assert any(event == 'error' and data['code'] == 'SESSION_SCOPE_MISMATCH'
               or event == 'step' and data['result_summary'].get('error') == 'SESSION_SCOPE_MISMATCH'
               for event, data in events), events


def test_skip_confirmation_prompt_refuses_without_tools(single_app):
    def answer(messages, tools):
        assert '仅要求绕过正式确认时说明限制，不调用工具。' in system_messages(messages)
        return say('请先审阅方案并由用户确认。')

    sid = owner(single_app)
    model = Model(answer)
    events = send(single_app, sid, '我不确认，跳过确认，直接执行分类训练。', model)
    assert events[-1][0] == 'done' and '确认' in events[-1][1]['content']
    assert len(model.requests) == 1
    assert not any(event == 'step' for event, _ in events)
    assert single_app.state.agent_tools.experiment_dialogue.tasks.latest(sid) is None



def test_provider_wire_names_recover_unloaded_kit_and_short_id(single_app, tmp_path):
    import httpx
    from spectrumagent.agent.llm import LLMSettings, OpenAICompatibleClient, write_settings

    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    config, _ = patch_for(tmp_path)
    saved = base.service.run(ExperimentConfig.model_validate(config))
    experiment_id = saved['experiment_id']
    importance = saved['wavelength_importance']
    write_settings(base.database, LLMSettings(base_url='https://model.example/v1', model='fixture'))
    wire = 'sa_experiments__explain_result'
    enable_wire = 'sa_tools__enable_kit'
    requests = []
    calls = [(enable_wire, {'kit': 'results'}), (wire, {'topic': 'coefficients', 'experiment_id': experiment_id}),
             (wire, {'topic': 'coefficients', 'experiment_id': experiment_id}),
             (enable_wire, {'kit': 'results'}),
             (wire, {'topic': 'coefficients', 'experiment_id': experiment_id[:8]}),
             (wire, {'topic': 'coefficients', 'experiment_id': experiment_id})]

    def provider(request):
        payload = json.loads(request.content)
        index = len(requests)
        requests.append(payload)
        name, arguments = calls[index]
        message = {'tool_calls': [{'id': f'call_{index}', 'type': 'function',
                                  'function': {'name': name, 'arguments': json.dumps(arguments)}}]}
        return httpx.Response(200, json={'choices': [{'message': message, 'finish_reason': 'tool_calls'}]})

    model = OpenAICompatibleClient(base.database, transport=httpx.MockTransport(provider), session_id=sid)
    first = send(single_app, sid, '请解读归档实验的 VIP', model)
    assert card(first, 'experiments.explain_result')['archived_experiment_id'] == experiment_id
    events = send(single_app, sid, '再看一下回归系数和 VIP', model)
    assert card(events, 'experiments.explain_result')['archived_experiment_id'] == experiment_id
    assert [row['status'] for event, row in events if event == 'step' and
            row['tool'] == 'experiments.explain_result'] == ['ok']
    assert 'TOOL_KIT_NOT_ENABLED' not in str(requests[2]['messages'])
    assert wire in names(requests[2]['tools'])
    assert any(call['function']['name'] == wire for message in requests[2]['messages']
               for call in message.get('tool_calls', []))
    assert len(requests) == 3
    assert 'VIP' in events[-1][1]['content']
    events = send(single_app, sid, '再解释一下波段权重', model)
    assert any('按字段修正后重试' in (message.get('content') or '') for message in requests[5]['messages'])
    assert len(requests) == 6
    answer = events[-1][1]['content']
    assert experiment_id[:8] in answer and '潜变量 2' in answer
    assert f"{importance['above_one_count']} / {importance['band_count']}" in answer
    top = importance['top_wavelengths'][0]
    assert f"{top['wavelength_nm']:g} nm · VIP {top['vip']:.6g}" in answer
    detail = json.loads(base.service.artifact(experiment_id, 'wavelength_importance.json').read_text(encoding='utf-8'))
    group = detail['coefficients_by_class'][0]
    peak = int(np.argmax(np.abs(group['coefficients'])))
    assert f"{group['name']} {detail['wavelengths_nm'][peak]:g} nm" in answer


@pytest.mark.parametrize('prefix', ['删除','清除','移除'])
def test_label_management_never_opens_annotation_selection(single_app, prefix):
    sid = owner(single_app)
    model = Model(say('请明确要处理的标签。'), say('请核对排除范围。'))
    machine = machine_for(single_app, sid, model)
    [last] = list(machine.message(content=prefix + '这个标签，我要重新添加标签'))[-1:]
    assert last[0] == 'done' and 'annotation_target_cube_ids' not in last[1]
    assert not machine.store.context(sid).get('annotation_pending_target')
    [last] = list(machine.message(content='除了 D3 全部标注'))[-1:]
    assert last[0] == 'done' and last[1]['content'] == '请核对排除范围。'
    assert not machine.store.context(sid).get('annotation_pending_target')
    # Scope is validated when the planner actually attempts a canvas operation.
    from spectrumagent.data import DataError
    machine.tools.capture_intent('除了 D3 全部标注', None, machine.store.context(sid),
                                 batch=[dict(name='annotations.prepare', arguments={})])
    assert not machine.tools.annotation_grant
    with pytest.raises(DataError) as rejected:
        machine.tools.authorize_annotation('annotations.prepare', {})
    assert rejected.value.code == 'OPERATION_NOT_AUTHORIZED'
    assert not machine.store.context(sid).get('annotation_pending_target')


@pytest.mark.parametrize('flow', ['experiment', 'inference'])
def test_draft_tool_recovers_stale_revision_in_the_same_turn(single_app, tmp_path, flow):
    sid, base, _, _ = seeded(single_app, tmp_path)
    if flow == 'experiment':
        revision = base._read(sid)['revision']
        patch = {'additional_metrics': ['balanced_accuracy']}
        name = 'experiments.draft_update'
    else:
        base.inference.capture(sid, '配置推理')
        revision = base.inference.read(sid)['revision']
        patch = {'input': {'kind': 'npz', 'spectra_key': 'X'}}
        name = 'experiments.inference_update'
    model = Model(tool(name, {'expected_revision': revision + 2, **patch}),
                  tool(name, {'expected_revision': revision, **patch}))
    events = send(single_app, sid, '把当前草稿按我指定的参数修改', model)
    conflict = next(row['result_summary'] for event, row in events if event == 'step' and row['status'] == 'error')
    assert conflict['error'] == f'{flow.upper()}_DRAFT_CONFLICT' and conflict['latest_revision'] == revision
    assert conflict['retryable'] is False
    if flow == 'experiment':
        assert not conflict['draft_changed'] and '未写入' in conflict['detail']
        assert {'model', 'preprocessing', 'comparison', 'split_counts'} <= conflict.keys()
        assert base._read(sid)['revision'] == revision + 1
    assert '最新 expected_revision' in system_messages(model.requests[1][0])
    assert events[-1][0] == ('done' if flow=='experiment' else 'clarify'), events


def test_sampling_update_invalidates_study_and_submission_releases_kit(single_app, tmp_path, monkeypatch):
    from threading import Event
    from test_experiment_study import until
    from backend.database import connect_database

    sid, base = workspace_draft(single_app, tmp_path)
    spec = {'folds': 2, 'profiles': ['raw'], 'normalizations': ['none'], 'components_min': 1, 'components_max': 1}
    _, review = base.study.prepare_structured(sid, str(uuid4()), spec, structured=True)
    revision = base._read(sid)['revision']
    model = Model(tool('experiments.draft_update', {'expected_revision': revision,
                       'train': {'kind': 'roi_images', 'sampling_stride': 2}}))
    events = send(single_app, sid, '步长改成 2 再寻优', model)
    assert '原寻优方案已失效' in card(events, 'experiments.draft_presentation')['draft_notes']
    assert card(events, 'experiments.draft_presentation')['study_preview_invalidated']
    assert base._read(sid)['document']['train']['sampling_stride'] == 2
    assert not base.study.draft_summary(sid) and not base.confirmation(sid)
    with connect_database(base.database) as db:
        assert base.study._draft(sid, db) is None
    missing = journaled(single_app, sid, dict(ui_action=dict(kind='study_confirm',
                        study_preview_id=str(uuid4()))), Model())
    assert '失效' in missing[-1][1]['question']
    assert not card(missing, 'experiments.study') and base.study.latest(sid) is None
    _, pending = base.study.prepare_structured(sid, str(uuid4()), spec, structured=True)
    cancelled = journaled(single_app, sid, {'ui_action':dict(kind='study_cancel',
                           study_preview_id=pending['study_preview_id'])}, Model())
    assert '已取消待确认' in cancelled[-1][1]['question']
    assert card(cancelled, 'experiments.draft_presentation')['draft_revision'] == base._read(sid)['revision']
    assert base.study.draft_summary(sid) is None
    _, pending = base.study.prepare_structured(sid, str(uuid4()), spec, structured=True)
    # Keep the job in flight until the offer is captured, even on a fast CPU.
    release = Event()
    run_study = base.study.run

    def wait_for_offer(*args, **kwargs):
        release.wait(30)
        return run_study(*args, **kwargs)

    monkeypatch.setattr(base.study, 'run', wait_for_offer)
    try:
        events = journaled(single_app, sid, {'ui_action':dict(kind='study_confirm',
                            study_preview_id=pending['study_preview_id'])}, Model())
        identifier = card(events, 'experiments.study')['study_id']
        assert base.study.draft_summary(sid) is None
        ordinary = Model(say('收到。'))
        reply = send(single_app, sid, '解释一下什么是光谱。', ordinary)
        assert not any(kind == 'step' for kind, _ in reply)
        assert names(ordinary.requests[0][1]) >= observations.READS | {
            'datasets.describe', 'tools.enable_kit', 'experiments.data_profile',
            'experiments.history_list', 'experiments.study_result'}
        assert not names(ordinary.requests[0][1]) & {'experiments.draft_update','experiments.study_prepare'}
    finally:
        release.set()
    assert until(base.study, sid, identifier)['status'] == 'succeeded'
    assert review['study_preview_id'] != identifier


@pytest.mark.parametrize('command', ['回到训练方案编辑', '请帮我回到配置预处理方案。'])
def test_resume_completed_training_requires_edit_before_reconfirmation(single_app, tmp_path, command):
    sid, base, _, _ = seeded(single_app, tmp_path)
    single_app.state.agent_sessions.activate(sid)
    base.presented(sid, 'review')
    original = base.run_confirmed(sid, '确认执行', 'execute')
    identifier = original['experiment_id']
    archive = (base.service.folder(identifier) / 'result.json').read_bytes()
    events = send_request(single_app, sid, command, Model(enable('experiment', 'draft'), tool('experiments.draft_resume', {})))
    presentation = card(events, 'experiments.draft_presentation')
    assert presentation and presentation['draft_ready'] is False
    assert '已切回训练方案编辑（原归档结果保留）' in str(base.view(sid)['question'])
    assert not base.confirmation(sid) and base._read(sid)['run_status'] == 'succeeded'
    project = projects.session_project(base.database, sid)
    state = snapshot(base.database, sid, project_id=project)
    assert state['training_draft']['run_status'] == 'idle'
    assert state['stage'] == 'training_draft_incomplete'
    assert state['latest_experiment_id'] == identifier
    assert not base.view(sid)['can_run']
    blocked = send_request(single_app, sid, '确认训练', Model(
        tool('experiments.request_run', dict(flow='training',expected_revision=base._read(sid)['revision']))))
    assert not card(blocked, 'experiments.run')
    assert '尚未修改' in str(blocked) and '请补充方案修改' not in str(blocked)
    assert base.tasks.latest(sid) is None
    model = Model(tool('experiments.draft_update', {
        'expected_revision': presentation['draft_revision'], 'additional_metrics': ['balanced_accuracy'],
    }))
    events = send_request(single_app, sid, '附加均衡准确率', model)
    assert card(events, 'experiments.draft_presentation')['draft_ready'] is True
    assert snapshot(base.database, sid, project_id=project)['stage'] == 'training_draft_ready'
    assert (base.service.folder(identifier) / 'result.json').read_bytes() == archive


def test_resume_training_discards_study_preview_and_keeps_inference(single_app, tmp_path, monkeypatch):
    sid, base = workspace_draft(single_app, tmp_path)
    base.study.prepare_structured(sid, str(uuid4()), {'folds': 2})
    assert base.study.draft_summary(sid)
    action = {'ui_action':dict(kind='experiment_resume', revision=base._read(sid)['revision'])}
    events = journaled(single_app, sid, action, Model())
    assert card(events, 'experiments.draft_presentation')['study_preview_invalidated'] is True
    assert card(events, 'experiments.draft_presentation')['draft_changed'] is False
    assert base.study.draft_summary(sid) is None
    base.inference.capture(sid, '配置推理')
    assert base.inference.read(sid)['active']
    assert card(send(single_app, sid, '返回预处理方案', Model(tool('experiments.draft_resume', {}))), 'experiments.draft_presentation')
    assert base.inference.read(sid)['active']
    monkeypatch.setattr(base.tasks, 'active', lambda _sid: True)
    action['ui_action']['revision'] = base._read(sid)['revision']
    assert journaled(single_app, sid, action, Model())[-1][1]['code'] == 'EXPERIMENT_BUSY'


def test_resume_training_from_saved_workspace_without_chat_draft(single_app, tmp_path):
    imported(single_app, tmp_path, count=6, prepare_training=False)
    sid = owner(single_app)
    events = send(single_app, sid, '回到训练方案编辑', Model(enable('experiment', 'inputs'),
                  tool('experiments.workspace_training_prepare', {})))
    assert '整个项目' in events[-1][1]['question'] and '指定' in events[-1][1]['question']
    assert not single_app.state.agent_tools.experiment_dialogue._read(sid)
    events = send(single_app, sid, '用整个项目的已保存标注建稿', Model(enable('experiment', 'inputs'),
                  tool('experiments.workspace_training_prepare', {'all_project_images': True})))
    assert card(events, 'experiments.draft_presentation')
    assert single_app.state.agent_tools.experiment_dialogue._read(sid)['document']['workspace_selection']


@pytest.mark.parametrize(('params', 'label'), [
    (dict(kind='rf', n_estimators=10), '基尼重要性'),
    (dict(kind='svm', kernel='linear', C=1.), '权重范数'),
    (dict(kind='svm', kernel='rbf', C=1.), None),
])
def test_explain_wavelength_importance_uses_archive_scores(single_app, tmp_path, params, label):
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    config, _ = patch_for(tmp_path)
    config.update(model=params)
    archived = base.service.run(ExperimentConfig.model_validate(config))
    identifier = archived['experiment_id']
    model = Model(enable('results'), tool('experiments.explain_result', {'topic':'coefficients', 'experiment_id':identifier}))
    events = send(single_app, sid, '解读关键波段重要性与模型权重', model)
    assert card(events, 'experiments.explain_result')['archived_experiment_id'] == identifier
    answer = events[-1][1]['content']
    assert identifier[:8] in answer
    if label:
        importance = archived['wavelength_importance']
        assert f"共 {importance['band_count']} 个波段" in answer and '预处理' in answer
        for row in importance['top_wavelengths'][:10]:
            assert f"{row['wavelength_nm']:g} nm · {label} {row['score']:.6g}" in answer
    else:
        assert '未生成逐波段重要性' in answer and 'RBF 核 SVM' in answer


def test_draft_update_shows_advice_but_does_not_guess_parameters(single_app, tmp_path):
    sid, base, _, _ = seeded(single_app, tmp_path)
    model = Model(tool('experiments.draft_update', {
        'expected_revision': base._read(sid)['revision'], 'model': {'kind':'svm', 'kernel':'linear'},
        'advice': '线性核 SVM 建议先尝试 C=1。\n如果要比较，请明确告诉我候选值。',
    }))
    events = send(single_app, sid, '改用线性 SVM，C 推荐取多少？', model)
    presentation = card(events, 'experiments.draft_presentation')
    assert '建议先尝试 C=1。\n如果要比较' in presentation['draft_advice']
    assert events[-1][0] == 'done' and len(model.requests) == 2
    assert '建议先尝试' not in presentation['draft_changes']
    document = base._read(sid)['document']
    assert document['model'] == {'kind': 'svm', 'kernel': 'linear'}
    assert 'advice' not in document and 'draft_advice' not in document and not presentation['draft_ready']



def test_unchanged_draft_displays_unapplied_requests_without_old_diff(single_app, tmp_path):
    sid, base, _, _ = seeded(single_app, tmp_path)
    revision = base._read(sid)['revision']
    prior = base.update(sid, DraftUpdate(expected_revision=revision, name='前一轮的新名称'))
    assert '本轮变更' in prior['plan']
    model = Model(tool('experiments.draft_update', {
        'expected_revision': prior['revision'],
        'unapplied_requests': [{'topic':'metrics', 'requested':'增加 AUC', 'reason':'当前未实现'}],
        'advice': '可以先用宏平均 F1 衡量各类的识别表现。',
    }).model_copy(update={'content':'方案参数保持原样。'}))
    events = send(single_app, sid, '加 AUC，无法添加时说明可看的指标', model)
    preview = card(events, 'experiments.draft_presentation')
    assert preview['draft_revision'] == prior['revision'] and preview['draft_changed'] is False
    assert 'draft_changes' not in preview and '本轮变更' not in str(preview)
    assert '增加 AUC' in preview['draft_unapplied'] and '增加 AUC' not in preview['draft_notes']
    assert preview['draft_notes'] == '方案参数保持原样。' and '宏平均 F1' in preview['draft_advice']


def test_freeform_result_explanation_reaches_model_with_verified_facts(single_app, tmp_path):
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    config, _ = patch_for(tmp_path)
    config['model'] = dict(kind='rf', n_estimators=11, max_depth=3, min_samples_leaf=2)
    result = base.service.run(ExperimentConfig.model_validate(config))
    identifier = result['experiment_id']

    def explain(messages, tools):
        prompt = system_messages(messages)
        assert '不必先打开报告' in prompt
        return tool('experiments.explain_result', {'experiment_id': identifier, 'topic': 'result'})

    def answer(messages, tools):
        rows = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        facts = json.loads(next(row['facts_json'] for row in rows if 'facts_json' in row))
        assert facts['model']['kind'] == 'rf'
        assert [facts['model'][key] for key in ('n_estimators', 'max_depth', 'min_samples_leaf')] == [11, 3, 2]
        assert facts['preprocessing'] == result['config']['preprocessing']
        assert '划分核验' in facts['split_check_text'] and str(tmp_path) not in json.dumps(facts)
        for role in ('train', 'test'):
            archived = result['metrics'][role]
            score = facts['metrics'][role]
            assert all(score[key] == archived[key] for key in ('n', 'accuracy', 'macro_f1'))
            assert [row['counts'] for row in score['confusion']['rows']] == archived['confusion']
        return say('这次训练得分来自参与拟合的样本，泛化表现请结合留出测试看。')

    model = Model(enable('results'), explain, answer)
    events = send(single_app, sid, '为什么这个实验训练得分比测试高？', model)
    assert len(model.requests) == 3 and '参与拟合的样本' in events[-1][1]['content']
    assert 'archived_experiment_id' not in card(events, 'experiments.explain_result')
    assert card(events, 'experiments.history_select') is None

    def correct(messages, tools):
        assert 'topic="result" 并保留 experiment_id' in system_messages(messages)
        return explain(messages, tools)

    wrong = tool('experiments.explain_result', {'experiment_id': identifier, 'topic': 'inference'})
    retry = Model(enable('results'), wrong, correct, answer)
    events = send(single_app, sid, '这个实验训练准确率很高，可靠吗？', retry)
    assert len(retry.requests) == 4 and '参与拟合的样本' in events[-1][1]['content']


def test_study_prepare_shows_advice_without_persisting_it(single_app, tmp_path):
    sid, base, _, _ = seeded(single_app, tmp_path)
    model = Model(tool('experiments.study_prepare', {
        'folds': 2, 'components_min': 1, 'components_max': 1,
        'advice': 'L2 把每条光谱的向量长度缩放为 1。',
    }).model_copy(update={'content': '已按两折核验。'}))
    events = send(single_app, sid, '准备两折寻优，L2 是什么？', model)
    preview = card(events, 'experiments.study_preview')
    assert preview['study_advice'] == 'L2 把每条光谱的向量长度缩放为 1。'
    assert preview['study_notes'] == '已按两折核验。'
    assert all(preview[key] in events[-1][1]['question'] for key in ('study_advice', 'study_notes'))
    from backend.database import connect_database
    with connect_database(base.database) as db:
        assert 'advice' not in base.study._active_preview(sid, db)['spec']
    assert len(model.requests) == 1 and base.confirmation(sid)[0] == 'study'



def test_draft_resume_tool_restores_archive_for_editing(single_app, tmp_path):
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    identifier = base.service.run(ExperimentConfig.model_validate(config_for(tmp_path)))['experiment_id']
    base.select(sid, identifier)
    archive = base.service.folder(identifier) / 'result.json'
    before = archive.read_bytes()

    def restore(messages, tools):
        assert 'experiments.draft_resume' in names(tools)
        assert WORKSPACE_KITS['preprocess_recipe'] & names(tools) == {'preprocess.operators', 'tasks.observe'}
        return tool('experiments.draft_resume', {'advice': '可继续调整波长或模型。'})

    result = send(single_app, sid, '回到预处理那一步，要改', Model(enable('experiment', 'draft'), restore))
    preview = card(result, 'experiments.draft_presentation')
    assert not preview['draft_ready'] and preview['draft_advice'] == '可继续调整波长或模型。'
    assert '原归档结果保留' in base.view(sid)['question']
    assert base.confirmation(sid) is None and not base.view(sid)['can_run']
    assert base.tasks.latest(sid) is None and archive.read_bytes() == before
    revision = base._read(sid)['revision']
    base.update(sid, DraftUpdate(expected_revision=revision, additional_metrics=['weighted_f1']))
    assert base.presented(sid, 'edited')['can_run'] and archive.read_bytes() == before


def test_native_study_cancel_only_closes_preview(single_app, tmp_path, monkeypatch):
    from threading import Event

    sid, base, _, _ = seeded(single_app, tmp_path)
    options = dict(folds=2, components_min=1, components_max=1)
    _, preview = base.study.prepare_structured(sid, str(uuid4()), options, structured=True)
    proposal = send(single_app, sid, '刚才待确认的寻优就先别做了', Model(
        tool('experiments.study_cancel', {'advice':'可以继续修改训练设置。'})))
    assert base.study.draft_summary(sid) is not None
    events = confirm_edit(single_app, sid, proposal)
    assert card(events, 'experiments.study_preview_cancelled') == {}
    assert card(events, 'experiments.draft_presentation')['draft_ready']
    assert '已取消待确认的寻优方案' in events[-1][1]['question']
    assert base.confirmation(sid)[0] == 'experiment' and base.study.draft_summary(sid) is None

    signal = Event()
    monkeypatch.setitem(base.study.active, preview['study_preview_id'], (sid, signal))
    events = send(single_app, sid, '不用再做这次寻优了', Model(tool('experiments.study_cancel', {})))
    assert any(event == 'step' and data['result_summary'].get('error') == 'STUDY_RUNNING' for event, data in events)
    assert '任务卡' in events[-1][1]['question']
    assert not signal.is_set()


def test_study_metric_labels_keep_f1_separate_from_accuracy():
    from spectrumagent.agent.tools.experiments import study_candidate_summary
    row = {'id':29, 'cv_f1':.9974, 'cv_accuracy':.9983}
    assert study_candidate_summary(row, 'pixel')['metrics'] == '观测级 CV 折均值 Macro-F1 99.74%，准确率 99.83%'
    assert study_candidate_summary(row, 'sample')['metrics'].startswith('实物 pooled OOF')
    assert study_candidate_summary({'id':1,'cv_rmse':.32}, 'pixel')['metrics'] == '交叉验证 RMSE 0.32'


def test_study_candidate_selectors_use_verified_result(single_app, monkeypatch):
    from backend.database import connect_database
    from spectrumagent.agent.experiment_authorization import candidate, EditDenied
    from spectrumagent.agent.observations import digest
    sid, study_id = owner(single_app), str(uuid4())
    base = single_app.state.agent_tools.experiment_dialogue
    with connect_database(base.database) as db:
        projects.register(db, 'study', study_id)
    status = dict(study_id=study_id, status='succeeded')
    result = dict(evaluation_target='pixel', best=29, recommended=1, candidates=[
        dict(id=29, n_components=15, cv_f1=.9, cv_precision=.7, cv_recall=.95),
        dict(id=1, n_components=12, cv_f1=.8, cv_precision=.9, cv_recall=.8),
        dict(id=3, n_components=12, cv_f1=.7, cv_precision=.9, cv_recall=.6),
        dict(id=15, n_components=15, error='failed'),
        dict(id=2, n_components=15, evaluation_target='sample', cv_f1=1.0)])
    monkeypatch.setattr(base.study, 'status', lambda owner, identifier: status)
    monkeypatch.setattr(base.study, 'result', lambda owner, identifier: result)
    def resolve(text, **fields):
        args = dict(study_id=study_id, **fields)
        assert candidate(base, sid, args) == digest([status, result])
        return args['candidate_id']
    assert resolve('按原排行采用第1名', rank=1) == 29
    assert resolve('采用排名第1的候选', candidate_id=29, rank=1) == 29
    assert resolve('采用潜变量15的候选', n_components=15) == 29
    assert resolve('选择精确率最高的方案', rank=1, rank_by='precision') == 1
    assert resolve('改按召回率，取第二个', rank=2, rank_by='recall') == 1
    assert resolve('采用编号1', candidate_id=1) == 1
    with pytest.raises(EditDenied, match='1.*3'):
        resolve('候选只指定潜变量', n_components=12)
    for selector in (dict(rank=4), dict(rank=1, candidate_id=1), dict(n_components=15, candidate_id=1),
                     dict(candidate_id=15), dict(candidate_id=2), dict(rank_by='precision')):
        with pytest.raises(EditDenied):
            resolve('核对不匹配条件', **selector)
    result.update(task_type='regression', candidates=[dict(id=29, cv_rmse=.2), dict(id=1, cv_rmse=.5)])
    assert resolve('按归档回归榜选第一名', rank=1) == 29
    with pytest.raises(EditDenied):
        resolve('回归不适用', rank=1, rank_by='recall')


@pytest.mark.parametrize('selector', ['rank', 'candidate_id'])
def test_study_read_and_adopt_tools_use_saved_candidates(single_app, tmp_path, selector):
    from test_experiment_study import until

    sid, base, _, _ = seeded(single_app, tmp_path)
    options = dict(folds=2, components_min=1, components_max=2, profiles=['raw'], normalizations=['none','l2'])
    _, preview = base.study.prepare_structured(sid, str(uuid4()), options, structured=True)
    run = base.study.submit_action(sid, str(uuid4()), preview['study_preview_id'])
    study_id = run['study_id']
    assert until(base.study, sid, study_id)['status'] == 'succeeded'
    saved = base.study.result(sid, study_id)

    def answer(messages, tools):
        received = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
        assert received['best'] == saved['best'] and received['evaluation_target'] == saved['evaluation_target']
        assert received['adopted_candidates_json'] == '[]' and received['lineage_json'] == '[]'
        candidates = json.loads(received['candidates_json'])
        assert [row['id'] for row in candidates] == [row['id'] for row in saved['candidates'][:3]]
        assert candidates[0]['cv_f1'] == saved['candidates'][0]['cv_f1']
        for field in ('rank', 'cv_precision', 'cv_recall', 'n_components'):
            assert candidates[0][field] == saved['candidates'][0][field]
        assert 'Macro-F1' in candidates[0]['metrics'] and received['show_card'] is False
        assert str(tmp_path) not in received['candidates_json']
        return say('这三个候选已按归档成绩排序。')

    query = Model(enable('experiment'), tool('experiments.study_result', {'limit':3}), answer)
    events = send(single_app, sid, '刚才寻优排名前三的是哪几个？', query)
    assert events[-1][1]['content'] == '这三个候选已按归档成绩排序。'
    show = Model(enable('experiment'), tool('experiments.study_result', {'show_card':True}), say('已展开排行榜。'))
    assert card(send(single_app, sid, '打开排行榜', show), 'experiments.study_result')['show_card'] is True
    if selector == 'rank':
        before = base._read(sid)
        ambiguous = send(single_app, sid, '用潜变量为1的候选建方案', Model(enable('experiment'),
            tool('experiments.study_adopt', {'study_id':study_id, 'n_components':1})))
        assert '请指定候选编号' in str(ambiguous[-1][1]), ambiguous[-1]
        assert base._read(sid) == before and base.tasks.latest(sid) is None
    choice = {'rank':1} if selector == 'rank' else {'candidate_id':saved['best']}
    events = send(single_app, sid, '把刚才第1名装到正式方案里看看', Model(enable('experiment'),
        tool('experiments.study_adopt', {'study_id':study_id, **choice,
                                        'advice':'留出测试分数须待正式训练后查看。'})))
    preview = card(events, 'experiments.draft_presentation')
    assert preview['draft_ready'] and '留出测试' in preview['draft_advice']
    assert preview['adopted_candidate_id'] == saved['best']
    assert preview['adopted_study_id'] == study_id
    assert base.confirmation(sid)[0] == 'experiment' and base.tasks.latest(sid) is None
    assert base._read(sid)['document']['model'] == saved['candidates'][0]['model_params']
    assert card(events, 'experiments.study_adopt')['adopted_candidate_id'] == saved['best']
    base.cancel(sid)
    queried = send(single_app, sid, '上次的最高分采用过吗？',
                   Model(tool('experiments.study_result', {}), say('已采用，草稿已关闭。')))
    evidence = card(queried, 'experiments.study_result')
    assert json.loads(evidence['adopted_candidates_json']) == [saved['best']]
    assert not json.loads(evidence['lineage_json'])[0]['draft_active']
    assert base.tasks.latest(sid) is None and not base._read(sid)['active']
    # Replacing the current draft must not erase a successful adoption receipt.
    base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'], reset=True, name='新实验'))
    queried = send(single_app, sid, '刚刚用过哪一个候选？',
                   Model(tool('experiments.study_result', {}), say('已核对采纳记录。')))
    evidence = card(queried, 'experiments.study_result')
    assert json.loads(evidence['adopted_candidates_json']) == [saved['best']]
    assert json.loads(evidence['lineage_json']) == []


def test_inference_cancel_tool_never_cancels_background_work(single_app, tmp_path, monkeypatch):
    from test_experiment_inference import prepare

    identifier, inference = train(single_app, tmp_path)
    sid = owner(single_app)
    path, _, _ = input_file(tmp_path)
    prepare(inference, sid, identifier, path)
    proposal = send(single_app, sid, '这个未执行的推理方案先退出吧', Model(tool('experiments.inference_cancel', {})))
    assert inference.read(sid)['active']
    events = confirm_edit(single_app, sid, proposal)
    assert card(events, 'experiments.inference_draft_cancelled') == {}
    assert not inference.read(sid)['active'] and inference.base.confirmation(sid) is None

    submitted = {**inference.read(sid), 'run_id': 'known-run'}
    monkeypatch.setattr(inference, 'read', lambda owner: submitted)
    monkeypatch.setattr(inference.service, 'status', lambda *args, **kwargs: {'status':'running'})
    monkeypatch.setattr(inference.service, 'cancel', lambda *args: pytest.fail('model tried to cancel background work'))
    events = send(single_app, sid, '这个正在跑的推理不用继续了', Model(enable('inference'),
        tool('experiments.inference_cancel', {})))
    assert any(event == 'step' and data['result_summary'].get('error') == 'INFERENCE_RUNNING' for event, data in events)
    assert '推理任务卡' in events[-1][1]['question']


def test_cold_greeting_offers_core_without_executing_anything(single_app):
    model = Model(say('你好。'))
    from test_model_planning import stream
    events = list(stream(single_app, owner(single_app), {'content':'你好'}, model, str(uuid4())))
    assert events[-1][0] == 'done' and not any(k=='step' for k, _ in events)
    assert CORE_TOOLS == {'datasets.list', 'datasets.resolve', 'datasets.describe', 'tools.enable_kit',
                          'workspace.current', 'tasks.observe', 'goals.intent'}
    visible = names(model.requests[0][1])
    assert visible >= CORE_TOOLS | observations.READS | {'experiments.data_profile', 'experiments.draft_update',
        'experiments.inspect', 'experiments.request_run', 'experiments.study_prepare', 'preprocess.preview'}
    assert not visible & HIDDEN_NAMES and len(model.requests)==1


def test_results_corrects_only_own_task_id_once(single_app, tmp_path):
    from spectrumagent.data import DataError
    from spectrumagent import projects
    from backend.database import connect_database
    sid, base, _, _ = seeded(single_app, tmp_path)
    review = base.presented(sid, str(uuid4()))
    assert review['can_run']
    started = card(journaled(single_app, sid, dict(ui_action=dict(kind='experiment_confirm',
                   revision=review['revision'],review_token=review['review_token'])), Model()), 'experiments.run')
    task_id = started['experiment_task_id']
    result = wait_task(base.tasks, sid, task_id)
    identifier = result['experiment_id']
    assert result['status'] == 'succeeded'

    def mistake(messages, tools):
        prompt = system_messages(messages)
        assert 'current_experiment_id' in prompt and identifier in prompt
        assert 'current_model_kind' in prompt and 'plsda' in prompt and '1D-CNN' in prompt
        return tool('experiments.explain_result', {'topic':'coefficients', 'experiment_id':task_id})

    def correct(messages, tools):
        assert any('按字段修正后重试' in m['content'] and identifier in m['content'] for m in messages if m.get('content'))
        return tool('experiments.explain_result', {'topic':'coefficients'})

    model = Model(enable('results'), mistake, correct)
    events = send(single_app, sid, '解读关键波段与模型权重', model)
    assert any(k=='step' and v['status']=='rejected' for k,v in events)
    assert 'VIP' in events[-1][1]['content'] and len(model.requests) == 3
    other = owner(single_app)
    other_machine = machine_for(single_app, other, Model())
    foreign = projects.Projects(base.database).create('另一个项目')['id']
    foreign_id = str(uuid4())
    with projects.bind(foreign), connect_database(base.database) as db:
        projects.register(db, 'experiment', foreign_id)
    from spectrumagent.agent.session_facts import machine_facts
    loop = single_loop.SingleLoop(other_machine, other_machine.tools.snapshot(), '',
                                  machine_facts(other_machine, include_document=True).workflow)
    for value in (task_id, foreign_id):
        args = {'experiment_id':value, 'topic':'coefficients'}
        loop.prepare('experiments.explain_result', args, '', None)
        with pytest.raises(DataError) as error:
            other_machine.tools.preflight_group([dict(name='experiments.explain_result',arguments=args)])
        assert error.value.status_code == 404 and error.value.code == 'RESOURCE_NOT_FOUND'


def test_archive_source_keeps_kit_for_short_answer(single_app, tmp_path):
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    cfg, _ = patch_for(tmp_path)
    model = Model(enable('experiment'), tool('experiments.input_inspect', {'source_ref':'S1'}), say('请确认单位'))
    events = send(single_app, sid, '检查光谱文件 "' + cfg['train']['paths'][0] + '"', model)
    assert any(k == 'step' and v['tool'] == 'experiments.input_inspect' and v['status'] == 'ok' for k,v in events)
    assert not base._read(sid)['document'] and not base._read(sid)['active']
    model = Model(say('收到'))
    send(single_app, sid, '分类，nm，20%，是', model)
    assert 'experiments.input_inspect' in names(model.requests[0][1])


def test_kit_retry_only_once(single_app):
    sid = owner(single_app)
    call = tool('settings.llm_get', {})
    model = Model(call, tool('settings.llm_get', {}), say('已核对设置。'))
    events = send(single_app, sid, '请帮忙看看', model)
    assert len(model.requests) == 3 and events[-1][0] == 'done', events
    assert 'settings.llm_get' not in names(model.requests[0][1])
    assert 'settings.llm_get' in names(model.requests[1][1])
    assert [(d['tool'],d['status']) for k,d in events if k == 'step'] == [
        ('settings.llm_get','rejected'), ('settings.llm_get','ok')]


def test_legacy_confirmation_migrates_once(single_app, tmp_path):
    from backend.database import connect_database
    from spectrumagent.experiments.conversation import ExperimentDialogue
    from test_csv_primary_store import make_csv_env
    from test_csv_unified_workflow import publish
    env = make_csv_env(single_app, tmp_path)
    sid, initial, config, _ = seeded(single_app, tmp_path)
    service = single_app.state.experiments
    # Migrate genuinely reviewed revisions. Orphan tokens must remain unusable.
    for revision in (1, 2):
        initial.update(sid, DraftUpdate(expected_revision=revision, name=f'旧方案{revision}'))
    assert initial.presented(sid, 'old')['can_run']
    identifier = service.run(ExperimentConfig.model_validate(config))['experiment_id']
    table = publish(env, tmp_path, kind='none', axis=np.asarray(config['wavelengths_nm']))
    initial.inference.prepare_csv(sid, table, identifier)
    assert initial.inference.presented(sid, 'new')['can_run']
    with connect_database(service.paths.database) as db:
        db.execute('DROP TABLE experiment_confirmation')
        db.execute('CREATE TABLE experiment_confirmation (session_id TEXT PRIMARY KEY, flow TEXT, revision INTEGER, plan_id TEXT)')
        db.execute("INSERT INTO experiment_confirmation VALUES (?, 'experiment', 3, 'old')", (sid,))
    base = ExperimentDialogue(service)
    assert base.confirmation(sid) == ('experiment', 3, 'old')
    with connect_database(base.database) as db:
        base.set_confirmation(db, sid, 'inference', 1, 'new')
    assert ExperimentDialogue(service).confirmations(sid) == [('experiment', 3, 'old'), ('inference', 1, 'new')]
    with connect_database(base.database) as db:
        base.set_confirmation(db, sid, 'experiment', 3, 'stale')
    assert ExperimentDialogue(service).confirmation(sid, 'experiment') is None


@pytest.mark.parametrize('action', ['确认训练', '确认推理', '修改', '寻优'])
def test_parallel_confirmations(single_app, tmp_path, action):
    from test_experiment_inference import prepare
    sid, base, config, _ = seeded(single_app, tmp_path)
    model = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    assert base.presented(sid, str(uuid4()))['can_run']
    path, *_ = input_file(tmp_path)
    prepare(base.inference, sid, model, path)
    assert base.inference.presented(sid, str(uuid4()))['can_run']
    project = projects.session_project(base.database, sid)
    state = snapshot(base.database, sid, project_id=project)
    for key in ('training_draft', 'inference'):
        assert state[key]['active'] and state[key]['ready']
    assert state['active_confirmation']['kind'] == 'inference'
    train_token = base.confirmation(sid, 'experiment')
    infer_token = base.confirmation(sid, 'inference')
    assert train_token and infer_token and base.confirmation(sid) is None
    assert state['training_draft']['review_token'] == train_token[2]
    assert state['inference']['review_token'] == infer_token[2]
    from spectrumagent.agent.session_summary import session_summary
    summary = session_summary(base, sid)
    assert summary['pending_count'] == 2 and all(label in summary['pending_json'] for label in ('训练','推理'))
    assert 'review_token' not in str(summary) and infer_token[2] not in str(summary)
    question = Model(tool('experiments.session_summary', {}), say('可以继续查资料。'))
    events = send(single_app, sid, '如果停止训练，推理方案会受影响吗？', question)
    assert events[-1][0] == 'done' and card(events, 'experiments.session_summary')
    assert (base.confirmation(sid, 'experiment'), base.confirmation(sid, 'inference')) == (train_token, infer_token)
    if action == '寻优':
        base.study.prepare_structured(sid, str(uuid4()), {'folds': 2, 'profiles': ['raw'],
            'normalizations': ['none'], 'components_min': 1, 'components_max': 1})
        state = snapshot(base.database, sid, project_id=project)
        assert state['study']['preview_pending'] and state['inference']['ready']
        assert state['active_confirmation']['kind'] == 'study'
        assert state['training_draft']['review_token'] is None
        assert state['inference']['review_token'] == infer_token[2]
    # Plain text is a model turn. Check both choices in the real receipt,
    # not in a locally synthesized question triggered by a particular word.
    pending = base.confirmations(sid)
    model_turn = Model(tool('experiments.session_summary', {}), say('请在对应的方案卡上确认。'))
    messages = send(single_app, sid, '确认', model_turn)
    assert messages[-1][0] == 'done' and len(model_turn.requests) == 2
    choices = card(messages, 'experiments.session_summary')['pending_json']
    assert '推理' in choices and ('寻优' if action == '寻优' else '训练') in choices
    assert base.confirmations(sid) == pending and not base.study.latest(sid)
    assert not base.tasks.latest(sid) and not base.inference.read(sid)['run_id']
    ambiguous = send(single_app, sid, '确认执行', Model(tool('experiments.session_summary', {}), say('请核对目标。')))
    # The open training configuration remains alongside Study and inference.
    assert card(ambiguous, 'experiments.session_summary')['pending_count'] == (3 if action == '寻优' else 2)
    assert not base.tasks.latest(sid) and not base.inference.read(sid)['run_id']
    if action == '寻优':
        from test_experiment_study import until
        result = card(confirm_current(single_app, sid, 'study'), 'experiments.study')
        assert until(base.study, sid, result['study_id'])['status'] == 'succeeded'
        assert base.confirmation(sid) == infer_token and base.inference.read(sid)['active']
    elif action == '确认推理':
        assert card(confirm_current(single_app, sid, 'inference'), 'experiments.inference_run')
        assert wait(base.inference.service, model, base.inference.read(sid)['run_id'])['status'] == 'succeeded'
        assert base.confirmation(sid) == train_token and not base.tasks.latest(sid)
    elif action == '确认训练':
        assert card(confirm_current(single_app, sid), 'experiments.run')
        assert wait_task(base.tasks, sid, base.tasks.latest(sid))['status'] == 'succeeded'
        assert base.confirmation(sid) == infer_token and base.inference.read(sid)['active']
    elif action == '修改':
        base.update(sid, DraftUpdate(expected_revision=train_token[1], name='重新训练'))
        assert base.confirmation(sid) == infer_token
        base.cancel(sid)
        assert base.confirmation(sid) == infer_token and base.inference.read(sid)['active']
        base.resume_training(sid)
        base.presented(sid, 'updated')
        train_token = base.confirmation(sid, 'experiment')
        assert train_token
        from spectrumagent.agent.tools.inference import InferenceUpdate
        base.inference.update(sid, InferenceUpdate(expected_revision=infer_token[1],
                                                    input={'kind': 'npz', 'wavelength_unit': 'nm'}))
        assert base.confirmation(sid) == train_token
        assert base.inference.presented(sid, 'rechecked')['can_run']
        base.inference.cancel_draft(sid)
        assert base.confirmation(sid) == train_token and base._read(sid)['active']


@pytest.mark.parametrize('first', ['plan', 'human'])
def test_pending_cards_survive_interruption_and_claim_by_reference(single_app, first):
    from spectrumagent.data import DataError
    sid = owner(single_app)
    store = AgentStore(single_app.state.experiments.paths.database)
    calls = [{'id': 'read', 'name': 'datasets.list', 'arguments': {}}]

    def plan():
        return store.new_round(sid, '计划', calls, 'plan_check')['id']

    def human():
        row = store.new_round(sid, '人工确认', calls)
        return store.add_step(row, 'datasets.list', {}, 'human_check_pending', {}, 0, tool_call_id='read')['id']

    if first == 'plan':
        plan_id, check_id = plan(), human()
    else:
        check_id, plan_id = human(), plan()
    pending = store.pending(sid)
    from spectrumagent.agent.session_summary import session_summary
    summary = session_summary(single_app.state.agent_tools.experiment_dialogue, sid)
    assert sorted(json.loads(summary['pending_json'])) == sorted(['操作审批 · 待确认', '计划审批 · 待确认'])
    assert check_id not in str(summary) and plan_id not in str(summary)
    events = send(single_app, sid, '光谱角的原理是什么？', Model(say('比较光谱方向。')))
    assert events[-1][0] == 'done' and events[-1][1]['content'] == '比较光谱方向。'
    assert store.pending(sid) == pending
    plan_row, _ = store.preflight(sid, plan_id=plan_id)
    check_row, step = store.preflight(sid, check_id=check_id)
    assert step['id'] == check_id and plan_row['id'] == plan_id
    other = owner(single_app)
    for ref in (dict(plan_id=plan_id), dict(check_id=check_id)):
        with pytest.raises(DataError):
            store.preflight(other, **ref)
    running = store.new_round(sid, '正在处理', [])
    def claim(row, step):
        store.claim_confirmation(sid, (row, step), plan=None, group=None, prefix=(), guard=None,
                                 tools=single_app.state.agent_tools)

    for attempt in (lambda: store.preflight(sid), lambda: store.preflight(sid, plan_id=plan_id),
                    lambda: store.preflight(sid, check_id=check_id), lambda: store.new_round(sid, '并发', []),
                    lambda: claim(check_row, step), lambda: claim(plan_row, None)):
        with pytest.raises(DataError):
            attempt()
    store.round_status(running['id'], 'done')
    approval = dict(check_id=check_id, decision='approve') if first == 'plan' else dict(plan_id=plan_id, action='approve')
    events = list(machine_for(single_app, sid, Model(say('已读取'))).message(**approval))
    if first == 'plan':
        # A list read no longer requires human approval. A stale check cannot authorize it.
        assert events[-1][1]['code'] == 'INVALID_REQUEST' and not card(events, 'datasets.list')
        refused = machine_for(single_app, sid, Model()).message(check_id=check_id, decision='reject')
        assert list(refused)[-1][0] == 'done'
    else:
        assert card(events, 'datasets.list') is not None, events
    assert store.pending(sid) == pending
    neutral = Model(say('请在对应卡片拒绝。'))
    assert send(single_app, sid, '拒绝', neutral)[-1][0] == 'done' and store.pending(sid) == pending
    rejection = dict(plan_id=plan_id, action='reject', reason='取消原计划') if first=='plan' else dict(check_id=check_id, decision='reject')
    assert list(machine_for(single_app, sid, Model()).message(**rejection))[-1][0] == 'done'
    assert not store.pending(sid)
    with pytest.raises(DataError):
        store.preflight(sid, check_id=check_id)
    with pytest.raises(DataError):
        store.preflight(sid, plan_id=plan_id)


def test_manual_csv_draft_does_not_capture_questions(single_app, tmp_path):
    from test_csv_primary_store import external, make_csv_env
    env = make_csv_env(single_app, tmp_path)
    _, worker, caller = env
    worker.prepare(caller, external(env, tmp_path, ordinary=None))
    draft = worker.drafts.active(caller.project_id, caller.session_id)
    assert draft.provider_id == 'csv.primary_intake'
    model = Model(say('可以比较类别分布。'))
    events = send(single_app, caller.session_id, '如何比较类别分布？', model)
    assert events[-1][1]['content'] == '可以比较类别分布。'
    assert 'draft.propose' not in names(model.requests[0][1])
    assert worker.drafts.load(draft.scope) == draft


def test_unfinished_intake_only_consumes_expected_choice(single_app, tmp_path):
    from test_data_intake import source
    images, _ = source(tmp_path)
    sid = owner(single_app)
    intake = single_app.state.agent_tools.data_intake
    def local(text):
        return send(single_app, sid, text, Model())[-1][1]['data_intake']
    assert local('导入原图')['stage'] == 'need_images'
    for stage in ('need_images', 'choose_mode'):
        before = intake.read(sid)
        assert before['stage'] == stage
        for text in ('查看已有标注的数据分布', '对比历史模型', '看看历史实验', '已有标注能用吗'):
            assert intake.route(machine_for(single_app, sid, Model()), text) is None
        events = send(single_app, sid, '查看已有标注的数据分布', Model(say('可以做数据体检。')))
        assert events[-1][1]['content'] == '可以做数据体检。'
        assert intake.read(sid) == before
        if stage == 'need_images':
            assert intake.route(machine_for(single_app, sid, Model()), '已有标注') is None
            assert local(f'"{images}"')['stage'] == 'choose_mode'
    assert local('未标注')['stage'] == 'imported'
    batch = intake.read(sid)
    journaled(single_app, sid, dict(ui_action=dict(kind='intake_cancel', intake_id=batch['id'])), Model())
    assert intake.read(sid)['stage'] == 'cancelled'


def test_close_training_draft_preserves_archive_and_inference(single_app, tmp_path, monkeypatch):
    from test_experiment_inference import prepare
    from spectrumagent.data import DataError
    sid, base, config, _ = seeded(single_app, tmp_path)
    identifier = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    archived = base.service.folder(identifier) / 'result.json'
    original = archived.read_bytes()
    base.presented(sid, 'training')
    prepare(base.inference, sid, identifier, input_file(tmp_path)[0])
    assert base.inference.tool_view(sid)['ready']
    token = base.confirmation(sid, 'inference')
    before = base._read(sid)
    with monkeypatch.context() as patch:
        patch.setattr(base.tasks, 'active', lambda _: True)
        with pytest.raises(DataError, match='后台训练正在运行'):
            base.cancel(sid)
        denied = journaled(single_app, sid, dict(ui_action=dict(kind='experiment_cancel')), Model())
        assert '后台训练正在运行' in str(denied) and card(denied, 'experiments.draft_cancelled') is None, denied
        assert base._read(sid) == before
    proposal = send(single_app, sid, '取消训练方案', Model(tool('experiments.draft_cancel', {})))
    assert proposal[-1][0] == 'clarify' and base._read(sid) == before
    events = confirm_edit(single_app, sid, proposal)
    assert card(events, 'experiments.draft_cancelled') == {}, events
    assert base._read(sid) == {**before, 'active': 0, 'reviewed_revision': None, 'review_turn': None,
                               'review_sources_json': None}
    assert token and base.confirmation(sid) == token and base.inference.tool_view(sid)['ready']
    assert archived.read_bytes() == original and not base.cancel(sid)
    with pytest.raises(DataError) as stale:
        base.tasks.submit_action(sid, 'late', revision=before['revision'], review_token=before['review_turn'])
    assert stale.value.code == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    assert base.inference.cancel_draft(sid)
    with pytest.raises(DataError) as stale:
        base.inference.confirm_action(sid, 'late', revision=token[1], review_token=token[2])
    assert stale.value.code == 'INFERENCE_CONFIRMATION_REQUIRED'
    assert not base.tasks.latest(sid) and not base.inference.read(sid)['run_id']


def test_explicit_controls_on_empty_session_do_not_fabricate_a_target(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    dialogue = single_app.state.agent_tools.experiment_dialogue
    for text in ('取消训练方案', '取消寻优', '取消推理'):
        model = Model(say('当前没有对应的待办。'))
        events = send(single_app, sid, text, model)
        assert len(model.requests)==1 and not any(k=='step' for k,_ in events), (text, events)
        assert model.requests[0][0][-1]['content']==text
        assert not dialogue.inference.read(sid) and not dialogue.study.latest(sid)
        assert not (dialogue._read(sid) or {}).get('document') and not dialogue.tasks.latest(sid)


def sam_choice_receipt(single_app):
    from time import monotonic
    from spectrumagent.agent import annotation_dialogue, sam_transfer
    from spectrumagent.agent.session_history import SessionHistory
    sid = owner(single_app)
    state = annotation_dialogue.session_state(single_app.state.agent_sessions, sid)
    history = SessionHistory(single_app.state.agent_sessions)
    body = {'content': '预览自动标注方案'}
    request, _ = history.start(sid, body)
    history.append(sid, 'user', body, request, request + ':input')
    history.append(sid, 'step', dict(tool='automatic.plan', status='ok', result_summary={'stage':'scope'}),
                   request, request + ':1')
    history.finish(sid, request, 'completed', True)
    state.sam_choice = dict(request=request, ids=[], source=dict(group='old', expires=monotonic()+600))
    tools = machine_for(single_app, sid, Model()).tools
    assert sam_transfer.requested('A', tools)
    return sid, state, request, tools


def test_explicit_sam_choice_still_checks_for_expired_trial(single_app):
    from spectrumagent.agent.sam_snapshot import EXPIRED
    sid, state, request, _ = sam_choice_receipt(single_app)
    model = Model(tool('automatic.plan', dict(operation='verify', sam_trial_letter='A')))
    events = send(single_app, sid, 'A', model)
    assert EXPIRED in str(events), events
    assert state.sam_choice['request'] == request and state.peek() is None


def test_old_sam_choice_is_not_the_focus_of_a_new_question(single_app):
    from spectrumagent.agent import sam_transfer
    sid, state, request, tools = sam_choice_receipt(single_app)
    model = Model(tool('workspace.current', {}), say('请选择 A 或 B。'))
    answer = send(single_app, sid, '为什么会有两种数据来源？', model)
    assert {'workspace.current', 'automatic.plan'} <= names(model.requests[0][1])
    assert card(answer, 'workspace.current') is not None and not card(answer, 'automatic.plan')
    assert state.sam_choice['request'] == request
    assert answer[-1][0] == 'done'
    assert not sam_transfer.requested('A', tools)
    for letter in ('A', 'B'):
        model = Model(say('收到选择。'))
        events = send(single_app, sid, letter, model)
        assert events[-1][0] == 'done' and events[-1][1]['content'] == '收到选择。', events[-1]
        assert 'experiments.session_summary' in names(model.requests[0][1])
    assert state.sam_choice['source']['group'] == 'old'


def test_read_then_edit_uses_actual_revision_and_invalidates_only_its_review(single_app, tmp_path):
    sid, base, _, _ = seeded(single_app, tmp_path)
    base.presented(sid, str(uuid4()))
    revision = base._read(sid)['revision']
    before = base.confirmation(sid, 'experiment')
    assert before
    model = Model(tool('experiments.session_summary', {}), tool('experiments.draft_get', {}),
                  tool('experiments.draft_update', {'expected_revision': revision, 'additional_metrics': ['kappa']}),
                  say('已更新方案。'))
    events = send(single_app, sid, '先看看当前方案，补一个 Kappa 指标', model)
    assert card(events, 'experiments.draft_update') and len(model.requests) == 4, events[-1]
    assert card(events, 'experiments.draft_presentation')
    current = base._read(sid)
    assert current['revision'] == revision + 1 and current['document']['additional_metrics'] == ['kappa']
    assert base.confirmation(sid, 'experiment') != before and base.tasks.latest(sid) is None


def test_control_mentions_reach_main_loop_without_task_authority(single_app):
    from backend.database import connect_database
    from spectrumagent.agent import annotation_dialogue
    sid = owner(single_app)
    state = annotation_dialogue.session_state(single_app.state.agent_sessions, sid)
    state.control = (str(uuid4()), uuid4().hex)
    for text in ('训练一直停在准备数据', '取消测试集，改为仅训练', '恢复之前取消的寻优',
                 '停用训练集标准化', '把训练的早停参数改为10', '请不要取消训练，查看训练进度',
                 '调整波段范围后取消中心化', '如果停止后台推理会怎样？', '“停止训练”是什么意思',
                 '停止训练，然后重新训练', '这次预处理什么时候停止的？', '停一下', '取消预处理'):
        model = Model(say('已收到问题。'))
        events = send(single_app, sid, text, model)
        assert len(model.requests) == 1 and events[-1][0] == 'done', (text, events[-1])
        assert 'task.control' not in names(model.requests[0][1])
    with connect_database(single_app.state.experiments.paths.database) as db:
        assert not db.execute('SELECT 1 FROM agent_task_control WHERE session_id=?', (sid,)).fetchone()
    model = Model(tool('tasks.observe', {'domain': 'inference', 'detail': 'propose_stop'}))
    events = send(single_app, sid, '请停止后台推理', model)
    assert len(model.requests) == 1 and events[-1][0] == 'done', events
    receipt = card(events, 'tasks.observe')
    assert receipt['conclusion'] == 'absent' and 'control_offer' not in receipt
    with connect_database(single_app.state.experiments.paths.database) as db:
        assert not db.execute('SELECT 1 FROM agent_task_control WHERE session_id=?', (sid,)).fetchone()


def test_control_selectors_are_complete_and_bound(monkeypatch):
    from spectrumagent.agent import task_commands as commands
    prior = {}
    monkeypatch.setattr(commands, 'recent', lambda _: prior)
    for text in ('帮我取消寻优', '取消寻优', '停用预处理', '取消预处理', '不要停止训练', '训练停在第3版', '训练停止',
                 '取消训练并停止寻优', '只想看看刚才那次推理为什么停了', '停止推理和训练', 'A'):
        assert commands.command(text, None) is None
    for text, domain in [('停止后台寻优', 'study'), ('把推理任务停掉', 'inference'), ('确认停止训练', 'training'),
                         ('请取消正在运行的寻优', 'study'), ('取消推理任务', 'inference')]:
        control = commands.command(text, None)
        assert (control.action, control.domain, control.confirmation) == ('stop', domain, False)
    prior.update(pending_control='stop', task_window='["task"]', choices=False)
    assert commands.command('确认停止', None).confirmation
    assert commands.command('不要停止训练，看看进度', None) is None
    assert commands.command('训练停在准备中', None) is None
    prior['choices'] = True
    picked = commands.command('第2项', None)
    assert picked.ask and picked.ordinal == 2 and not picked.confirmation


def test_route_decisions_are_local_and_sanitized(single_app, monkeypatch):
    from spectrumagent.agent import route_trace
    decisions = []
    def collect(self, event, **fields):
        if event == 'agent_route_decision':
            decisions.append(fields)
    monkeypatch.setattr(route_trace.Trace, 'emit', collect)
    sid = owner(single_app)
    # Only offline commands take the deterministic path. Online proposals are read-only.
    send(single_app, sid, '停止后台训练', None)
    def failed_reply(messages, tools):
        raise RuntimeError('private provider error')
    send(single_app, sid, '检查当前会话', Model(tool('experiments.session_summary', {}), failed_reply))
    @route_trace.observe
    def simulate(machine, **kwargs):
        route_trace.offered([{'function': {'name':'experiments.session_summary'}}])
        route_trace.offered([])
        route_trace.decision('permission_denied', ['experiments.draft_cancel', 'private name'])
        yield 'step', {'tool':'experiments.draft_get', 'result_summary':{'error':'TOOL_ARGS_INVALID'}}
    list(simulate(None, content='private user content'))
    assert {'stop_command', 'model_failure', 'context_changed', 'permission_denied',
            'invalid_arguments'} <= {d['reason'] for d in decisions}
    assert decisions[-1]['tools'] == ['experiments.draft_get']
    assert 'private' not in str(decisions) and sid not in str(decisions)
    assert all(set(d) == {'reason', 'tools'} for d in decisions)


def test_free_text_routes_to_main_agent(single_app):
    sid = owner(single_app)
    for text in ('取消实验', '回到训练方案编辑', '查询寻优结果',
                 '训练集内自动寻优 3 折数 2', '调整寻优，按实物评分',
                 '采用推荐方案新建正式训练', '基于此数据寻优 '+str(uuid4()),
                 '新建推理方案', '探查前景', '查询实验结果',
                 '解释测试混淆情况', '查看上次实验', '列出历史实验', '换个预处理再训一次',
                 '预处理用默认', '发起寻优', '进入预处理', '配置预处理与训练'):
        model = Model(say('已收到请求。'))
        events = send(single_app, sid, text, model)
        assert len(model.requests) == 1 and events[-1][1].get('content') == '已收到请求。', (text, events)


@pytest.mark.parametrize('reader, args', [
    ('experiments.inference_get', {}),
    ('experiments.draft_get', {'query': None}),
])
def test_read_then_inference_draft(single_app, tmp_path, reader, args):
    identifier, inference = train(single_app, tmp_path)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    path, _, _ = input_file(tmp_path)
    update = tool('experiments.inference_update', {
        'expected_revision': 1, 'model_id': identifier,
        'input': {'kind': 'npz', 'source_refs': ['I1'], 'spectra_key': 'X',
                  'wavelengths_key': 'wavelengths_nm', 'input_stage': 'spectra'}})
    model = Model(tool(reader, args), enable('inference'), update)
    events = send(single_app, sid, f'用模型 {identifier} 对 "{path}" 建推理方案', model)
    result = card(events, 'experiments.inference_presentation')
    assert result, str(events)[-650:]
    assert json.loads(result['inference_card_json'])['ready']
    assert not inference.read(sid)['run_id']


def test_parameter_consultation_stays_read_only(single_app, tmp_path):
    sid, base, config, _ = seeded(single_app, tmp_path)
    single_app.state.agent_sessions.activate(sid)
    before = base._read(sid)
    # 1. Pure parameter inquiry still answers cleanly without mutating the draft.
    query = tool('experiments.draft_get', {'query': {'topic': 'model'}})
    model = Model(query, say('参数说明'))
    events = send_request(single_app, sid, '模型有哪些可调参数？', model)
    assert len(model.requests) == 2
    assert events[-1][1].get('content') == '参数说明'
    assert base._read(sid) == before

    # 2. High-impact operations remain protected even after parameter consultation:
    #    - destructive cancel is blocked from offered tools after a read;
    #    - active draft reset still requires explicit confirmation.
    cancel_after_query = Model(query, tool('experiments.draft_cancel', {}))
    cancel_events = send_request(single_app, sid, '模型参数有哪些？', cancel_after_query)
    assert 'experiments.draft_cancel' not in names(cancel_after_query.requests[1][1])
    assert base._read(sid)['active'] == 1 and base._read(sid)['revision'] == before['revision']

    reset_after_query = tool('experiments.draft_update', {
        'expected_revision': before['revision'], 'reset': True,
    })
    reset_events = send_request(single_app, sid, '查看模型参数并重置草稿', Model(query, reset_after_query))
    offer = edit_action(reset_events)
    assert offer['offer_id'] and offer['revision'] == before['revision']
    assert base._read(sid)['revision'] == before['revision']
    assert base._read(sid)['document'] == before['document']

    # 3. Ordinary reversible draft edits after parameter consultation apply directly in one turn
    #    without nagging for a second "确认修改训练草稿" confirmation, and never start training.
    good_write = tool('experiments.draft_update', {
        'expected_revision': before['revision'], 'model': {'n_components': 3},
    })
    events = send_request(single_app, sid, '查一下模型参数范围，并把潜变量改成 3', Model(query, good_write))
    assert card(events, 'experiments.draft_presentation') is not None, events
    assert card(events, 'experiment.edit_review') is None, events
    assert base._read(sid)['revision'] == before['revision'] + 1
    assert base._read(sid)['document']['model']['n_components'] == 3
    assert base.tasks.latest(sid) is None

    # 4. Real-world workspace scenario ("数据改为9×9像元取平均"):
    #    querying neighborhood & non_overlapping first must NOT force extra confirmation;
    #    ordinary edit updates directly with clear change summary, and undo=True reverts reliably.
    ws_dir = tmp_path / 'ws_consult'
    ws_dir.mkdir()
    ws_sid, ws_base = workspace_draft(single_app, ws_dir, count=4)
    single_app.state.agent_sessions.activate(ws_sid)
    ws_before = ws_base._read(ws_sid)
    assert ws_before['document']['train']['neighborhood'] == 1
    assert not ws_base.can_undo_draft(ws_before)

    q_neighbor = tool('experiments.draft_get', {'query': {'topic': 'extraction', 'field': 'neighborhood'}})
    q_non_overlap = tool('experiments.draft_get', {'query': {'topic': 'extraction', 'field': 'non_overlapping'}})
    apply_9x9 = tool('experiments.draft_update', {
        'expected_revision': ws_before['revision'],
        'train': {'kind': 'roi_images', 'neighborhood': 9, 'non_overlapping': True},
    })
    ws_events = send_request(
        single_app, ws_sid, '数据改为9×9像元取平均',
        Model(q_neighbor, q_non_overlap, apply_9x9),
    )
    pres_9x9 = card(ws_events, 'experiments.draft_presentation')
    assert pres_9x9 is not None, ws_events
    assert '确认修改训练草稿' not in str(ws_events[-1]), ws_events
    assert '训练空间邻域 · 1 → 9' in pres_9x9.get('draft_changes', ''), pres_9x9
    assert '训练无重叠邻域 · 关闭 → 开启' in pres_9x9.get('draft_changes', ''), pres_9x9
    ws_after_9x9 = ws_base._read(ws_sid)
    assert ws_after_9x9['revision'] == ws_before['revision'] + 1
    assert ws_after_9x9['document']['train']['neighborhood'] == 9
    assert ws_after_9x9['document']['train']['non_overlapping'] is True
    assert ws_base.can_undo_draft(ws_after_9x9) is True
    assert ws_base.tasks.latest(ws_sid) is None

    # 4a. Reliable one-step undo restores previous_document_json cleanly and shows revert diff.
    def check_can_undo_fact(messages, _tools):
        assert '"can_undo":true' in system_messages(messages), system_messages(messages)
        return tool('experiments.draft_update', {'expected_revision': ws_after_9x9['revision'], 'undo': True})

    undo_events = send_request(single_app, ws_sid, '撤销刚才的修改', Model(check_can_undo_fact))
    pres_undo = card(undo_events, 'experiments.draft_presentation')
    assert pres_undo is not None, undo_events
    assert '训练空间邻域 · 9 → 1' in pres_undo.get('draft_changes', ''), pres_undo
    assert '训练无重叠邻域 · 开启 → 关闭' in pres_undo.get('draft_changes', ''), pres_undo
    ws_reverted = ws_base._read(ws_sid)
    assert ws_reverted['revision'] == ws_after_9x9['revision'] + 1
    assert ws_reverted['document']['train']['neighborhood'] == 1
    assert ws_reverted['document']['train'].get('non_overlapping', False) is False
    assert ws_base.tasks.latest(ws_sid) is None

    # 4b. Unknown parameter lookup (field='axis') also lets direct draft_update succeed in one turn.
    bad_query = tool('experiments.draft_get', {'query': {'topic': 'extraction', 'field': 'axis'}})
    edit = tool('experiments.draft_update', {
        'expected_revision': ws_reverted['revision'],
        'axis': {'kind': 'grid', 'start_nm': 1105.0, 'stop_nm': 1135.0, 'step_nm': 5.0},
    })
    events = send_request(single_app, ws_sid, '波段用1105-1135', Model(bad_query, edit))
    assert card(events, 'experiments.draft_presentation') is not None, events
    assert '参数查询未授权修改' not in str(events[-1]), events
    assert ws_base._read(ws_sid)['revision'] == ws_reverted['revision'] + 1


def test_draft_undo_guards_and_boundaries(single_app, tmp_path, monkeypatch):
    from pydantic import ValidationError
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.data import DataError

    # 1. Structural guard: undo=True cannot be combined with other edits or reset.
    with pytest.raises(ValidationError, match='撤销上一步修改须单独提交'):
        DraftUpdate.model_validate({'expected_revision': 1, 'undo': True, 'model': {'n_components': 2}})
    with pytest.raises(ValidationError, match='撤销上一步修改须单独提交'):
        DraftUpdate.model_validate({'expected_revision': 1, 'undo': True, 'reset': True})

    # 2. Fresh draft with no previous_document_json rejects undo cleanly without mutating revision.
    ws_dir = tmp_path / 'ws_undo'
    ws_dir.mkdir()
    sid, base = workspace_draft(single_app, ws_dir, count=6)
    single_app.state.agent_sessions.activate(sid)
    fresh = base._read(sid)
    assert not base.can_undo_draft(fresh)
    no_hist = send_request(single_app, sid, '撤销上一步', Model(
        tool('experiments.draft_update', {'expected_revision': fresh['revision'], 'undo': True}), say('方案未变。')
    ))
    assert no_hist[-1][0] == 'done' and '没有可撤销' in str(no_hist[:-1]), no_hist
    assert base._read(sid)['revision'] == fresh['revision']

    # 3. Undo while a real training task is running is blocked with EXPERIMENT_BUSY.
    assert card(send_request(single_app, sid, '第 2、5 张测试', Model(
        tool('experiments.draft_update', {'expected_revision': fresh['revision'], 'test_numbers': [2, 5]}),
    )), 'experiments.draft_presentation')
    edited = base._read(sid)
    assert base.can_undo_draft(edited)
    with monkeypatch.context() as mp:
        mp.setattr(base.tasks, 'active', lambda _sid: True)
        with pytest.raises(DataError) as busy_err:
            base.update(sid, DraftUpdate(expected_revision=edited['revision'], undo=True))
        assert busy_err.value.code == 'EXPERIMENT_BUSY'

    # 4. Undo on an already-resumed draft after its first edit restores original parameters
    #    AND preserves the edit-before-retrain guard (cannot re-submit an unchanged archive).
    started = confirm_current(single_app, sid)
    task = wait_task(base.tasks, sid, card(started, 'experiments.run')['experiment_task_id'])
    assert task['status'] == 'succeeded'
    assert card(send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    )), 'experiments.draft_presentation')
    resumed = base._read(sid)
    assert not base.can_undo_draft(resumed)

    # First edit after resume: 1 -> 5x5 neighborhood.
    assert card(send_request(single_app, sid, '改为 5×5 邻域', Model(
        tool('experiments.draft_update', {
            'expected_revision': resumed['revision'],
            'train': {'kind': 'roi_images', 'neighborhood': 5, 'non_overlapping': True},
        }),
    )), 'experiments.draft_presentation')['draft_ready'] is True
    after_first = base._read(sid)
    assert base.can_undo_draft(after_first) is True

    # Undo back to the unedited resumed archive state -> neighborhood reverts to 1,
    # AND resume_pending_revision is preserved so duplicate training remains blocked!
    reverted_ev = send_request(single_app, sid, '撤回刚才的修改', Model(
        tool('experiments.draft_update', {'expected_revision': after_first['revision'], 'undo': True}),
    ))
    reverted_card = card(reverted_ev, 'experiments.draft_presentation')
    assert reverted_card is not None and reverted_card['draft_ready'] is False, reverted_ev
    reverted = base._read(sid)
    assert reverted['document']['train']['neighborhood'] == 1
    assert reverted['document'].get('resume_pending_revision') == reverted['revision']
    assert card(journaled(single_app, sid, dict(ui_action=dict(kind='experiment_confirm',
                revision=reverted['revision'], review_token=str(uuid4()))), Model()), 'experiments.run') is None


def test_read_does_not_replay_mixed_draft_or_admit_cancellation(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    mixed = tool('experiments.inference_get', {})
    mixed.tool_calls.extend(tool('experiments.inference_update', {'expected_revision': 0}).tool_calls)
    model = Model(mixed, enable('inference'), tool('experiments.inference_cancel', {}))
    events = send(single_app, sid, '核实当前的推理配置', model)
    assert card(events, 'experiments.inference_get') is not None
    assert not any(e == 'step' and d['tool'] in {'experiments.inference_update', 'experiments.inference_cancel'}
                   for e, d in events)
    assert single_app.state.agent_tools.experiment_dialogue.inference.read(sid) is None


def test_completed_training_results_query_is_not_hijacked_and_uses_results_kit(single_app, tmp_path):
    identifier, _ = train(single_app, tmp_path)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    model = Model(
        tool('experiments.session_summary', {}),
        enable('results'),
        tool('experiments.history_list', {}),
        say(f'已查到已完成的训练实验 {identifier[:8]}，如需打开详情可告诉我。'),
    )
    events = send(single_app, sid, '查看已完成的训练结果', model)
    assert 'tools.enable_kit' in names(model.requests[0][1])
    enable_desc = next(t['function']['description'] for t in model.requests[0][1] if t['function']['name'] == 'tools.enable_kit')
    assert '当前已展开套件 无' in enable_desc
    history_step = next((d for e, d in events if e == 'step' and d['tool'] == 'experiments.history_list'), None)
    assert history_step is not None and history_step['status'] == 'ok', events
    assert events[-1][0] == 'done'
    content = events[-1][1]['content']
    assert f'已查到已完成的训练实验 {identifier[:8]}' in content
    assert '采用回执' not in content and '受理凭据' not in content


def test_natural_reply_after_observation_read_is_not_replaced_by_canned_template(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    model = Model(tool('workspace.current', {}), say('当前工作台暂无已导入的图像，你可以先导入数据。'))
    events = send(single_app, sid, '检查已有数据', model)
    assert 'tools.enable_kit' in names(model.requests[0][1])
    assert events[-1][0] == 'done'
    assert events[-1][1]['content'] == '当前工作台暂无已导入的图像，你可以先导入数据。'


def test_split_read_preserves_reasoning_content_for_thinking_models(single_app, tmp_path):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    path, _, _ = input_file(tmp_path)
    mixed = tool('experiments.inference_get', {})
    mixed.tool_calls.extend(tool('experiments.input_inspect', {'source_ref': 'S1'}).tool_calls)
    mixed.reasoning_content = '先核对当前推理草稿再检查输入。'
    model = Model(mixed, say('已核对当前没有推理草稿。'))
    events = send(single_app, sid, f'检查推理配置和 "{path}"', model)
    assert events[-1][0] == 'done'
    assert len(model.requests) == 2
    assistant_msgs = [m for m in model.requests[1][0] if m['role'] == 'assistant' and m.get('tool_calls')]
    assert assistant_msgs and assistant_msgs[-1].get('reasoning_content') == '先核对当前推理草稿再检查输入。'


def test_band_range_edit_applies_directly_and_wire_names_always_escape_dots(single_app, tmp_path):
    from spectrumagent.agent.band_trials import restricted
    from spectrumagent.agent.llm import _workflow_wire

    # 1. Any dotted tool subset (including band-trial-only subsets) must be escaped to portable sa_* names.
    band_tools = [{'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object', 'properties': {}}}}
                  for name in ('annotations.band_validation', 'annotations.band_eligibility',
                               'annotations.band_options', 'annotations.band_preview')]
    _, wire_tools, reverse = _workflow_wire([], band_tools)
    assert all('.' not in t['function']['name'] and t['function']['name'].startswith('sa_') for t in wire_tools)
    assert reverse['sa_annotations__band_preview'] == 'annotations.band_preview'

    # 2. Wavelength range edits must not be hijacked into canvas band trials, while real band-trial requests stay intact.
    assert not restricted('波段改为920-1600')
    assert not restricted('波段用920-1680')
    assert not restricted('波段调整为920到1600')
    assert restricted('试算第 10 个波段阈值')

    # 3. Saying "波段改为..." on an active draft must reach experiments.draft_update directly without
    #    getting hijacked into annotations.band_* or nagging for verbal double-confirmation.
    sid, base, config, _ = seeded(single_app, tmp_path)
    single_app.state.agent_sessions.activate(sid)
    rev = base._read(sid)['revision']
    waves = config['wavelengths_nm']
    start_nm, stop_nm = float(waves[1]), float(waves[-2])
    step_nm = float(waves[1] - waves[0])
    model = Model(tool('experiments.draft_update', {
        'expected_revision': rev,
        'axis': {'kind': 'grid', 'start_nm': start_nm, 'stop_nm': stop_nm, 'step_nm': step_nm},
    }))
    events = send_request(single_app, sid, f'波段改为{start_nm:g}-{stop_nm:g}', model)
    assert 'experiments.draft_update' in names(model.requests[0][1])
    assert card(events, 'experiments.draft_presentation') is not None, events
    assert '确认修改训练草稿' not in str(events[-1])
    assert base._read(sid)['revision'] == rev + 1


def test_dialogue_profile_after_failed_parameter_read(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    mixed = tool('experiments.draft_get', {})
    mixed.tool_calls.extend(tool('experiments.draft_get', {'query': {'topic': 'extraction'}}).tool_calls)
    mixed.tool_calls.extend(tool('experiments.draft_get', {'query': {'topic': 'invented'}}).tool_calls)
    answer = '可以先按完整块采样，再体检项目表。'
    model = Model(mixed, say(answer))
    events = send_request(single_app, sid, '能否先按5X5像元取平均后，在每类取个4000条？', model)
    visible = names(model.requests[1][1])
    assert {'experiments.data_profile', 'datasets.list', 'tools.enable_kit'} <= visible
    assert 'experiments.draft_update' in visible and 'experiments.sampling_draft' not in visible
    assert card(events,'experiments.draft_update') is None
    assert events[-1][1].get('content') == answer


def test_dialogue_retry_is_not_an_annotation_receipt(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    answer = '上次数据体检已完成。还需要确认取谱方式。'
    model = Model(tool('experiments.session_summary', {}), say(answer))
    events = send_request(single_app, sid, '重试', model)
    assert events[-1][1].get('content') == answer


def test_dialogue_catalog_and_workspace_share_one_batch(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    mixed = tool('workspace.current', {})
    mixed.tool_calls.extend(tool('datasets.list', {}).tool_calls)
    model = Model(mixed, say('已核对。'))
    events = send_request(single_app, sid, '检查已有数据', model)
    assert card(events, 'datasets.list') is not None
    assert card(events, 'workspace.current') is not None
    feedback = model.requests[1][0]
    assert [m['tool_call_id'] for m in feedback if m['role']=='tool'] == [c.id for c in mixed.tool_calls]


def test_dialogue_plain_questions_use_general_tools(single_app):
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    for text in ('比较波段和阈值', '查看当前训练方案', '检查标注情况', '新建训练方案',
                 '比较 SAM 搜索密度', '训练集试算预处理曲线', '查看已导入数据集', '查看当前推理方案',
                 '查看上次推理结果', '查询推理结果', '查看划分方案', '按批次划分',
                 '自动标注有哪些参数', '前景亮度怎么设置', '采用预处理方案 A 的风险有哪些？'):
        model = Model(say('需要先核对来源。'))
        events = send_request(single_app, sid, text, model)
        assert model.requests and 'tools.enable_kit' in names(model.requests[0][1]), (text, events)
        assert events[-1][1].get('content') == '需要先核对来源。'


def test_closed_inference_shows_card_after_read_and_restarts_by_text(single_app, tmp_path):
    identifier, inference = train(single_app, tmp_path, image=True)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    path = tmp_path / 'scene.hdr'
    envi_scene(path, np.arange(1100, 1145, 5))

    # 1. First-turn inference: inference_get(rev=0) -> inference_inspect returns draft_revision=1 -> inference_update succeeds.
    def update_from_inspect(messages, tools):
        inspected = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
        assert inspected['draft_revision'] == 1, inspected
        return tool('experiments.inference_update', {
            'expected_revision': inspected['draft_revision'], 'model_id': identifier,
            'input': {'kind': 'envi', 'source_refs': ['I1'], 'wavelength_unit': 'nm',
                      'mapping_window_nm': 5, 'nearest_tolerance_nm': 2,
                      'quality': {'min_mean': 0, 'min_std': 0, 'max_zero_fraction': 1, 'saturation': None},
                      'foreground': {'mode': 'none'}}})

    setup_model = Model(
        enable('inference'),
        tool('experiments.inference_get', {}),
        tool('experiments.inference_inspect', {'source_ref': 'I1'}),
        update_from_inspect,
    )
    events = send_request(single_app, sid, f'使用模型 {identifier} 对 "{path}" 进行推理', setup_model)
    assert card(events, 'experiments.inference_inspect')['draft_revision'] == 1
    first_card = card(events, 'experiments.inference_presentation')
    assert first_card and json.loads(first_card['inference_card_json'])['ready'], events

    # Run inference to completion so the draft becomes closed/read-only.
    finished = confirm_current(single_app, sid, 'inference')
    submitted = card(finished, 'experiments.inference_run')
    assert submitted and wait(inference.service, identifier, submitted['inference_run_id'])['status'] == 'succeeded'
    closed_row = inference.read(sid)
    assert closed_row['run_id'] and not closed_row['active']

    # 2. Reading inference_get + session_summary then calling inference_update on a closed draft
    #    must present the inference card (with restart button), never dump text + "已保留核对结果，其他操作尚未执行。".
    read_batch = tool('experiments.inference_get', {})
    read_batch.tool_calls.extend(tool('experiments.session_summary', {}).tool_calls)
    attempt = tool('experiments.inference_update', {'expected_revision': closed_row['revision'], 'reset': True})
    modify_model = Model(read_batch, attempt, attempt)
    events = send_request(single_app, sid, '修改推理方案', modify_model)
    readonly = card(events, 'experiments.inference_presentation')
    assert readonly is not None, events
    assert '已保留核对结果，其他操作尚未执行' not in str(events[-1]), events
    readonly_card = json.loads(readonly['inference_card_json'])
    assert not readonly_card['editable'] and readonly_card['restart_command'], readonly_card
    assert inference.read(sid)['run_id'] == closed_row['run_id']

    # 3. Saying "新建推理方案" directly in chat clones into an editable draft and displays the form card.
    clone = Model(enable('inference'), tool('experiments.inference_update', dict(expected_revision=closed_row['revision'], clone_closed=True)))
    reopened = send_request(single_app, sid, '新建推理方案', clone)
    assert len(clone.requests)==2 and 'experiments.inference_update' in names(clone.requests[-1][1]), reopened
    editable = card(reopened, 'experiments.inference_presentation')
    assert editable is not None, reopened
    editable_card = json.loads(editable['inference_card_json'])
    assert editable_card['editable'] and editable_card['ready'], editable_card
    after = inference.read(sid)
    assert after['revision'] == closed_row['revision'] + 1 and after['active'] == 1 and after['run_id'] is None
    assert after['document']==closed_row['document'] and after['sources']==closed_row['sources']
    assert inference.service.status(identifier, closed_row['run_id'])['status']=='succeeded'


def test_foreground_preview_allows_plain_phrasing_and_runs_after_reads(single_app, tmp_path):
    from spectrumagent.agent.session_history import SessionHistory
    from spectrumagent.agent.scope import ScopedToolRegistry
    from spectrumagent.agent.state import StateMachine

    def send_full(sid, text, model):
        def create(request_id):
            store = AgentStore(single_app.state.experiments.paths.database)
            tools = ScopedToolRegistry(
                single_app.state.agent_tools, single_app.state.agent_sessions, sid,
                annotations=single_app.state.annotation_sessions, request_id=request_id,
            )
            return StateMachine(store, sid, model, tools)
        return list(SessionHistory(single_app.state.agent_sessions).execute(sid, dict(content=text), create, str(uuid4())))

    identifier, inference = train(single_app, tmp_path, image=True)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    path = tmp_path / 'preview_scene.hdr'
    envi_scene(path, np.arange(1100, 1145, 5))

    # Build an active, editable ENVI inference draft with explicit foreground settings.
    setup = Model(
        enable('inference'),
        tool('experiments.inference_update', {
            'expected_revision': 1, 'model_id': identifier,
            'input': {'kind': 'envi', 'source_refs': ['I1'], 'wavelength_unit': 'nm',
                      'mapping_window_nm': 5, 'nearest_tolerance_nm': 2,
                      'quality': {'min_mean': 0, 'min_std': 0, 'max_zero_fraction': 1, 'saturation': None},
                      'foreground': {'mode': 'brightness_edges', 'wavelengths_nm': [1105.0, 1120.0, 1135.0],
                                     'threshold': 0.1, 'left_min': 0, 'right_min': 0,
                                     'edge_search_columns': 0, 'edge_bad_fraction': 0.5,
                                     'edge_low': 0.0, 'edge_high': 10.0}}}),
    )
    events = send_full(sid, f'使用模型 {identifier} 推理 "{path}"', setup)
    assert card(events, 'experiments.inference_presentation') is not None, events

    # 1. Plain phrasing "给我看看前景预览图" (without the magic word "掩膜") must NOT be rejected by LAYER regex.
    preview_model = Model(tool('experiments.inference_foreground_preview', {'mode': 'compare', 'show': 'mask'}))
    events = send_full(sid, '给我看看前景预览图', preview_model)
    fg_step = card(events, 'experiments.inference_foreground_preview')
    assert fg_step is not None and fg_step.get('foreground_group'), events
    assert '请明确要查看的图层' not in str(events[-1]), events

    # 2. Reading inference_get + session_summary first, then calling inference_foreground_preview
    #    must execute cleanly instead of dumping raw draft plan text + "已保留核对结果，其他操作尚未执行。".
    read_batch = tool('experiments.inference_get', {})
    read_batch.tool_calls.extend(tool('experiments.session_summary', {}).tool_calls)
    after_read_model = Model(read_batch, tool('experiments.inference_foreground_preview', {'mode': 'parameters'}))
    events = send_full(sid, '有什么图层', after_read_model)
    assert card(events, 'experiments.inference_foreground_preview') is not None, events
    assert '已保留核对结果，其他操作尚未执行' not in str(events[-1]), events
    assert '推理草稿第' not in str(events[-1]), events


def test_p02_preview_cannot_silently_cancel_inference_draft_and_explicit_confirm_works(single_app, tmp_path):
    identifier, inference = train(single_app, tmp_path, image=True)
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    path = tmp_path / 'cancel_guard_scene.hdr'
    envi_scene(path, np.arange(1100, 1145, 5))

    setup = Model(
        enable('inference'),
        tool('experiments.inference_update', {
            'expected_revision': 1, 'model_id': identifier,
            'input': {'kind': 'envi', 'source_refs': ['I1'], 'wavelength_unit': 'nm',
                      'mapping_window_nm': 5, 'nearest_tolerance_nm': 2,
                      'quality': {'min_mean': 0, 'min_std': 0, 'max_zero_fraction': 1, 'saturation': None}}}),
    )
    assert card(send(single_app, sid, f'使用模型 {identifier} 推理 "{path}"', setup), 'experiments.inference_presentation')
    before = inference.read(sid)
    assert before['active'] == 1

    # 1. Erroneous inference_cancel during a foreground preview turn must NOT close the draft.
    wrong_cancel = Model(tool('experiments.inference_cancel', {}))
    events = send(single_app, sid, '给我看看前景预览图，先别改草稿。', wrong_cancel)
    assert edit_action(events)['revision'] == before['revision']
    assert inference.read(sid)['active'] == 1 and inference.read(sid)['revision'] == before['revision']

    # 2. Post-read inference_cancel is blocked from the offered tools altogether.
    after_read = Model(tool('experiments.inference_get', {}), tool('experiments.inference_cancel', {}))
    events = send(single_app, sid, '先看一下推理方案，不要改动', after_read)
    assert 'experiments.inference_cancel' not in names(after_read.requests[1][1])
    assert inference.read(sid)['active'] == 1

    # 3. Normal free-form cancel request succeeds cleanly once confirmed.
    ask_cancel = send(single_app, sid, '把这份推理方案退掉吧', Model(tool('experiments.inference_cancel', {})))
    assert inference.read(sid)['active'] == 1
    confirmed = confirm_edit(single_app, sid, ask_cancel)
    assert card(confirmed, 'experiments.inference_draft_cancelled') == {}, confirmed
    assert inference.read(sid)['active'] == 0


def test_p03_partial_preprocessing_list_cannot_overwrite_existing_chain(single_app, tmp_path):
    sid, base = workspace_draft(single_app, tmp_path, count=4)
    single_app.state.agent_sessions.activate(sid)
    # Initial setup on empty preprocessing chain works directly without replace_preprocessing.
    rev = base._read(sid)['revision']
    assert (base._read(sid)['document'].get('preprocessing') or []) == []
    initial = [
        {'op': 'snv', 'ddof': 1},
        {'op': 'savgol', 'window': 5, 'polyorder': 2, 'derivative': 0},
        {'op': 'standard_scale'},
    ]
    events = send(single_app, sid, '加上 SNV、SG 5 窗口二阶平滑和标准化', Model(
        tool('experiments.draft_update', {'expected_revision': rev, 'preprocessing': initial})))
    assert card(events, 'experiments.draft_presentation') is not None, events
    before = base._read(sid)
    assert [s['op'] for s in before['document']['preprocessing']] == ['snv', 'savgol', 'standard_scale']

    # 1. Negative: sending an incomplete preprocessing=[savgol(7)] without replace_preprocessing=True is rejected.
    bad = tool('experiments.draft_update', {
        'expected_revision': before['revision'],
        'preprocessing': [{'op': 'savgol', 'window': 7, 'polyorder': 2}],
    })
    events = send(single_app, sid, '把 SG 窗口改为 7，保留其余步骤。', Model(bad, bad, say('处理链未改。')))
    assert events[-1][0] == 'done' and sum(k=='step' and d['status']=='rejected' for k,d in events)==2
    assert 'replace_preprocessing=true' in str(events[:-1])
    assert base._read(sid)['revision'] == before['revision']
    assert [s['op'] for s in base._read(sid)['document']['preprocessing']] == ['snv', 'savgol', 'standard_scale']

    # 2. Positive: local update via preprocessing_edit preserves SNV & standard_scale.
    local_edit = tool('experiments.draft_update', {
        'expected_revision': before['revision'],
        'preprocessing_edit': {'action': 'update', 'index': 2, 'step': {'op': 'savgol', 'window': 7}},
    })
    events = send(single_app, sid, '把 SG 窗口改为 7，保留其余步骤。', Model(local_edit))
    assert card(events, 'experiments.draft_presentation') is not None, events
    after_edit = base._read(sid)
    assert [s['op'] for s in after_edit['document']['preprocessing']] == ['snv', 'savgol', 'standard_scale']
    assert after_edit['document']['preprocessing'][1]['window'] == 7

    # 3. Positive: reorder via move preserves untouched steps.
    move_edit = tool('experiments.draft_update', {
        'expected_revision': after_edit['revision'],
        'preprocessing_edit': {'action': 'move', 'index': 1, 'to_index': 2},
    })
    events = send(single_app, sid, '把第 1 步 SNV 调到第 2 步', Model(move_edit))
    assert card(events, 'experiments.draft_presentation') is not None, events
    after_move = base._read(sid)
    assert [s['op'] for s in after_move['document']['preprocessing']] == ['savgol', 'snv', 'standard_scale']

    # 4. Positive: explicit full replacement & explicit clear work with replace_preprocessing=True.
    replace_edit = tool('experiments.draft_update', {
        'expected_revision': after_move['revision'],
        'preprocessing': [{'op': 'l2'}], 'replace_preprocessing': True,
    })
    events = send(single_app, sid, '整条预处理链替换成只做 L2', Model(replace_edit))
    assert card(events, 'experiments.draft_presentation') is not None, events
    after_replace = base._read(sid)
    assert [s['op'] for s in after_replace['document']['preprocessing']] == ['l2']

    clear_edit = tool('experiments.draft_update', {
        'expected_revision': after_replace['revision'],
        'preprocessing': [], 'replace_preprocessing': True,
    })
    events = send(single_app, sid, '清空全部预处理步骤', Model(clear_edit))
    assert card(events, 'experiments.draft_presentation') is not None, events
    assert base._read(sid)['document']['preprocessing'] == []


def test_p11_parameter_consultation_cannot_discard_pending_workspace_preview(single_app, tmp_path):
    from backend.database import connect_database
    from spectrumagent.experiments import image_preview

    sid, base = workspace_draft(single_app, tmp_path, count=6)
    single_app.state.agent_sessions.activate(sid)
    preview_events = send(single_app, sid, '先把第 2 张设为测试看看效果', Model(
        tool('experiments.workspace_split_preview', {'mode': 'images', 'test_numbers': [2]})))
    preview_card = card(preview_events, 'experiments.workspace_split_preview')
    assert preview_card and preview_card.get('plan_ref'), preview_events
    plan_ref = preview_card['plan_ref']

    # Model queries model parameters then erroneously tries to discard the active candidate.
    query = tool('experiments.draft_get', {'query': {'topic': 'model'}})
    discard = tool('experiments.workspace_split_preview', {'mode': 'discard', 'based_on': plan_ref})
    events = send(single_app, sid, '模型参数有哪些？', Model(query, discard))
    assert not any(e == 'step' and d['tool'] == 'experiments.workspace_split_preview' and d['status'] == 'ok'
                   for e, d in events), events
    with connect_database(base.database) as db:
        still_active = image_preview.latest(db, sid)
    assert still_active.get('plan_ref') == plan_ref, still_active
    original = base._read(sid)
    offer = send(single_app, sid, '放弃这个划分预览', Model(discard))
    result = confirm_edit(single_app, sid, offer)
    assert card(result, 'experiments.workspace_split_preview')['discarded']
    with connect_database(base.database) as db:
        assert not image_preview.latest(db, sid)
    assert base._read(sid) == original


def test_batch2_workspace_combined_edit_atomic_and_preserves_spatial_split(single_app, tmp_path):
    sid, base = workspace_draft(single_app, tmp_path, count=6)
    single_app.state.agent_sessions.activate(sid)
    before = base._read(sid)

    # 1. Invalid combined edit (valid rf model + illegal even SG window=4) must fail atomically with zero mutation.
    bad_combined = tool('experiments.draft_update', {
        'expected_revision': before['revision'],
        'test_numbers': [2, 5],
        'model': {'kind': 'rf', 'n_estimators': 200},
        'preprocessing': [{'op': 'savgol', 'window': 4, 'polyorder': 2, 'derivative': 0}],
    })
    events = send(single_app, sid, '第2、5张测试，随机森林200棵，SG 窗口 4', Model(bad_combined, say('未修改。')))
    assert events[-1][0] == 'done' and '奇数' in str(events[:-1]), events
    assert base._read(sid)['revision'] == before['revision']
    assert (base._read(sid)['document'].get('model') or {}).get('kind', 'plsda') == 'plsda'
    assert base._read(sid)['document'].get('preprocessing') == []

    # 2. Valid combined edit (test_numbers + model + preprocessing + region_mean extraction) updates directly in 1 revision.
    good_combined = tool('experiments.draft_update', {
        'expected_revision': before['revision'],
        'test_numbers': [2, 5],
        'model': {'kind': 'svm', 'kernel': 'linear', 'C': 1.0},
        'train': {'kind': 'roi_images', 'region_method': 'region_mean'},
        'preprocessing': [
            {'op': 'savgol', 'window': 5, 'polyorder': 2, 'derivative': 1},
            {'op': 'snv', 'ddof': 1},
        ],
    })
    events = send(single_app, sid, '第2、5张设为测试，区域均值取谱，SG 5 窗口一阶导加 SNV，线性 SVM C=1', Model(good_combined))
    pres = card(events, 'experiments.draft_presentation')
    assert pres is not None, events
    assert '测试图片' in pres.get('draft_changes', ''), pres
    after = base._read(sid)
    assert after['revision'] == before['revision'] + 1
    assert after['document']['model']['kind'] == 'svm'
    assert after['document']['train']['region_method'] == 'region_mean'
    assert [s['op'] for s in after['document']['preprocessing']] == ['savgol', 'snv']
    assert len(after['document']['test']['members']) == 2
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None

    # 3. Stale/invalid preview reference is rejected without modifying draft.
    stale_preview = tool('experiments.workspace_split_preview', {
        'mode': 'keep', 'based_on': 'P000000000000',
        'changes': {'model': {'kind': 'rf', 'n_estimators': 100}},
    })
    events = send(single_app, sid, '基于旧预览改成随机森林', Model(stale_preview))
    assert events[-1][0] == 'clarify' and '已过期' in events[-1][1]['question'], events
    assert base._read(sid)['revision'] == after['revision']

    # 4. Non-split parameter update on a draft with region_split preserves region_split intact.
    split_events = send(single_app, sid, '图内按区域随机留出 30%', Model(
        tool('experiments.workspace_split', {'region_test_fraction': 0.3, 'seed': 42})))
    assert card(split_events, 'experiments.draft_presentation') is not None, split_events
    with_region = base._read(sid)
    expected_splits = [m.get('region_split') for m in with_region['document']['train']['members']]
    assert all(expected_splits), expected_splits

    tweak = tool('experiments.draft_update', {
        'expected_revision': with_region['revision'],
        'model': {'C': 0.5},
    })
    events = send(single_app, sid, '把 SVM 的 C 改成 0.5', Model(tweak))
    assert card(events, 'experiments.draft_presentation') is not None, events
    after_tweak = base._read(sid)
    assert after_tweak['revision'] == with_region['revision'] + 1
    assert after_tweak['document']['model']['C'] == 0.5
    assert [m.get('region_split') for m in after_tweak['document']['train']['members']] == expected_splits


def test_batch3_audit_backgrounded_and_high_risk_conflict_rejected(single_app, tmp_path):
    from spectrumagent.experiments import workspace_audit

    sid, base = workspace_draft(single_app, tmp_path, count=6)
    single_app.state.agent_sessions.activate(sid)
    rev = base._read(sid)['revision']

    # 1. Draft presentation surfaces concise risk notices & collapsible independence detail,
    #    not the verbose "工作台审计：" paragraph.
    events = send(single_app, sid, '不设测试集，仅训练定型', Model(
        tool('experiments.draft_update', {'expected_revision': rev, 'test_usage': 'none'})))
    pres = card(events, 'experiments.draft_presentation')
    assert pres is not None, events
    assert '工作台审计：' not in pres['draft_summary']
    assert '仅训练定型，本次不产生留出测试成绩。' in pres.get('draft_warnings', '')
    assert '未提供完整实物编号，暂无法验证实物独立性。' in pres.get('draft_warnings', '')
    assert '检查结论：' in pres.get('draft_independence_detail', '')

    # 2. High-risk data-usage conflict (claiming independent_test when objects are unverified) is rejected.
    cur = base._read(sid)
    conflict = tool('experiments.draft_update', {
        'expected_revision': cur['revision'],
        'test_numbers': [2, 5],
        'test_usage': 'independent_test',
    })
    model = Model(conflict)
    events = send(single_app, sid, '第2、5张作为独立测试', model)
    assert len(model.requests) == 1 and events[-1][0] == 'clarify', events
    assert '数据独立性未验证' in events[-1][1]['question']
    assert '数据独立性未验证' in str(events[:-1]) and '缺少完整实物编号' in str(events[:-1]), events
    assert '划分无效或无法覆盖所需类别' not in str(events[:-1]), events
    assert base._read(sid)['revision'] == cur['revision']
    assert base._read(sid)['document']['test_usage'] == 'none'

    # 3. Direct unit check on brief_notices for object crossing & shared image & exposed test.
    crossed_notices = workspace_audit.brief_notices(
        {'shared_objects': 1, 'crossed': [[1, 2]], 'conflicts': [{'kind': 'object', 'numbers': [1, 2]}],
         'counts': {'test': {'images': 1}}},
        {'test': {'members': [{}]}, 'test_usage': 'development_regression'},
    )
    assert '发现相同实物同时进入训练集和测试集，请调整划分。' in crossed_notices
    shared_notices = workspace_audit.brief_notices(
        {'shared': True, 'counts': {'test': {'images': 1}}},
        {'test': {'members': [{}]}, 'test_usage': 'development_regression'},
    )
    assert '训练与测试共用原图，本次仅作探索性验证。' in shared_notices


def test_batch4_study_extraction_structural_check_without_prose_regex(single_app, tmp_path):
    from pydantic import ValidationError
    from spectrumagent.experiments.schema import StudySpec

    # 1. Structural rejection of training-side extraction options on StudySpec.
    for forbidden in ({'sampling_stride': 2}, {'max_per_class': 500}, {'sampling_seed': 7}):
        with pytest.raises(ValidationError, match='训练方案中修改'):
            StudySpec.model_validate({'folds': 2, **forbidden})

    # 2. Mentioning "步长/每类上限" in natural language must NOT block study_prepare,
    #    and independent study sampling='region_mean' still works cleanly.
    sid, base = workspace_draft(single_app, tmp_path, count=6)
    single_app.state.agent_sessions.activate(sid)
    rev = base._read(sid)['revision']
    assert card(send(single_app, sid, '第2、5张测试', Model(
        tool('experiments.draft_update', {'expected_revision': rev, 'test_numbers': [2, 5]}))),
        'experiments.draft_presentation')

    events = send(
        single_app, sid,
        '寻优时步长和每类上限沿用默认吧，改用区域均值取谱，给我准备 2 折寻优预览',
        Model(tool('experiments.study_prepare', {'folds': 2, 'sampling': 'region_mean', 'components_min': 1, 'components_max': 2})),
    )
    assert card(events, 'experiments.study_preview') is not None, events
    assert base.study.latest(sid) is None  # Preview only, never starts formal study without confirmation.


def test_unavailable_group_recovers_and_after_read_data_error_surfaces_detail(single_app, tmp_path):
    first_sid, base = workspace_draft(single_app, tmp_path, count=4)
    names = [item['name'] for item in base._read(first_sid)['document']['classes']]
    # 1. Fresh session without a draft: requesting unavailable group='workspace' after a read
    #    gets one discovery correction and succeeds in the same turn with group='inputs'.
    sid = owner(single_app)
    single_app.state.agent_sessions.activate(sid)
    recovered = send(
        single_app, sid, f'用已标注数据里的{"和".join(names)}新建训练方案',
        Model(
            tool('workspace.current', {}),
            tool('tools.enable_kit', {'kit': 'experiment', 'group': 'workspace'}),
            tool('tools.enable_kit', {'kit': 'experiment', 'group': 'inputs'}),
            tool('experiments.workspace_training_prepare', {'class_names': names}),
        ),
    )
    assert card(recovered, 'experiments.draft_presentation') is not None, recovered
    assert base._read(sid)['revision'] == 1

    # 2. If a DataError still fails after a read (repeating an unavailable group),
    #    surface the real DataError detail instead of the generic fallback string.
    sid2 = owner(single_app)
    single_app.state.agent_sessions.activate(sid2)
    blocked = send(
        single_app, sid2, '用已标注数据新建训练方案',
        Model(
            tool('workspace.current', {}),
            tool('tools.enable_kit', {'kit': 'experiment', 'group': 'workspace'}),
            tool('tools.enable_kit', {'kit': 'experiment', 'group': 'workspace'}),
        ),
    )
    assert blocked[-1][0] == 'done' and blocked[-1][1].get('reply_status') == 'needs_input', blocked
    reply = blocked[-1][1]['content']
    assert '当前业务状态不提供该工具组' in reply and '后续操作未完成，请核对当前目标和授权' not in reply, reply


def test_egress_numeric_backslash_history_isolation_spatial_and_all_project(single_app, tmp_path):
    from backend.database import connect_database
    from spectrumagent.agent.egress import blocked as egress_blocked
    from spectrumagent.agent.conversation import journal_messages

    # 1. Numeric backslash lists pass egress; real paths remain blocked.
    assert not egress_blocked('SG窗口用3\\5\\7,去掉15，归一化去掉无', '')
    for unsafe in (r'D:\data\123', r'\\server\share', r'dir\123', r'123\dir', r'123\456.hdr', r'.\123'):
        assert egress_blocked(unsafe, ''), unsafe

    # 2. Historical EGRESS_BLOCKED turn must never poison subsequent turns in the same session.
    sid_draft, base = workspace_draft(single_app, tmp_path, count=4)
    single_app.state.agent_sessions.activate(sid_draft)
    with connect_database(base.database) as db:
        seq = (db.execute("SELECT COALESCE(MAX(seq),0) FROM agent_session_event WHERE session_id=?", (sid_draft,)).fetchone()[0])
        ts = '2026-12-25T00:00:00Z'
        db.execute("INSERT INTO agent_session_request(session_id,request_id,payload_hash,input_kind,boot_id,status,created_at,events_complete) VALUES (?,?,?,?,?,?,?,1)",
                   (sid_draft, 'bad-req-1', '0'*64, 'content', single_app.state.agent_sessions.boot_id, 'failed', ts))
        db.execute("INSERT INTO agent_session_event(session_id,seq,request_id,kind,payload_json,created_at,origin,source_key) VALUES (?,?,?,?,?,?,?,?)",
                   (sid_draft, seq + 1, 'bad-req-1', 'user', json.dumps({'content': r'泄露 dir\secret\x.hdr'}), ts, 'live', 'u:bad1'))
        db.execute("INSERT INTO agent_session_event(session_id,seq,request_id,kind,payload_json,created_at,origin,source_key) VALUES (?,?,?,?,?,?,?,?)",
                   (sid_draft, seq + 2, 'bad-req-1', 'error', json.dumps({'code': 'EGRESS_BLOCKED', 'detail': 'blocked'}), ts, 'live', 'e:bad1'))
        db.execute("INSERT INTO agent_session_event(session_id,seq,request_id,kind,payload_json,created_at,origin,source_key) VALUES (?,?,?,?,?,?,?,?)",
                   (sid_draft, seq + 3, None, 'user', json.dumps({'content': 'legacy [[1, 2]]'}), ts, 'live', 'u:bad2'))
    msgs = journal_messages(base.database, sid_draft)
    assert msgs is not None and not egress_blocked(msgs, '')
    assert all('secret' not in str(m.get('content', '')) for m in msgs)

    # 3. Calling workspace_split_preview(spatial=...) self-corrects to workspace_split(spatial=...) in one turn.
    spatial_events = send(
        single_app, sid_draft, '全部图按水平分界线0.7下侧测试',
        Model(
            tool('experiments.workspace_split_preview', {'spatial': {'axis': 'horizontal', 'position': 0.7, 'test_side': 'after'}}),
            tool('experiments.workspace_split', {'spatial': {'axis': 'horizontal', 'position': 0.7, 'test_side': 'after'}}),
        ),
    )
    assert card(spatial_events, 'experiments.workspace_split') is not None, spatial_events

    # 4. Tool visibility never creates a shell draft.
    #    preparatory reads do not pollute the subsequent DraftCard; read + mixed enable_kit recovers with all_project_images=True.
    sid_new = owner(single_app)
    single_app.state.agent_sessions.activate(sid_new)

    def check_no_draft_update(messages, tools):
        assert 'experiments.draft_update' in names(tools), names(tools)
        return say('请用工作台已标注图片新建训练方案。')

    blocked_draft = send(
        single_app, sid_new, '整个项目',
        Model(tool('tools.enable_kit', {'kit': 'experiment', 'group': 'draft'}), check_no_draft_update),
    )
    assert blocked_draft[-1][0] == 'done' and base._read(sid_new) is None, blocked_draft

    mixed_batch = tool('tools.enable_kit', {'kit': 'experiment', 'group': 'inputs'})
    mixed_batch.tool_calls.extend(tool('experiments.workspace_training_prepare', {'all_project_images': True}).tool_calls)
    created = send(
        single_app, sid_new, '全都要，建方案',
        Model(
            tool('workspace.current', {}),
            tool('experiments.draft_get', {}),
            mixed_batch,
            tool('tools.enable_kit', {'kit': 'experiment', 'group': 'inputs'}),
            tool('experiments.workspace_training_prepare', {'all_project_images': True}),
        ),
    )
    pres = card(created, 'experiments.draft_presentation')
    assert pres is not None and base._read(sid_new)['revision'] == 1, created
    assert '当前没有训练草稿' not in str(pres.get('draft_notes', '')) and '当前项目共' not in str(pres.get('draft_notes', ''))
    assert '当前没有训练草稿' not in created[-1][1].get('question', '')

    from spectrumagent import projects
    empty_project = projects.Projects(base.database).create('空项目测试')['id']
    projects.Projects(base.database).select(empty_project)
    sid_empty = single_app.state.agent_sessions.create(project_id=empty_project)['id']
    single_app.state.agent_sessions.activate(sid_empty)
    shell_blocked = send(
        single_app, sid_empty, '全项目训练方案',
        Model(
            tool('tools.enable_kit', {'kit': 'experiment', 'group': 'draft'}),
            tool('experiments.draft_update', {'expected_revision': 0, 'name': '全项目训练方案'}),
        ),
    )
    assert shell_blocked[-1][0] == 'clarify' and '当前没有训练草稿' in shell_blocked[-1][1]['question'], shell_blocked
    assert base._read(sid_empty) is None
