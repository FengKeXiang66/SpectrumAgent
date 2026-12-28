"""Online messages use the actual scoped workflow, with a scripted model and temporary stores."""
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from spectrumagent.agent import observations, task_query
from spectrumagent.agent.llm import ChatResult, LLMError
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.agent.state import AgentStore, StateMachine
from spectrumagent.agent.tools.task_observe import TaskObserve
from test_experiment_conversation import ScriptedModel, application, enable_kit, tool, workspace


def end():
    return ChatResult(content='核对完成。', finish_reason='stop')


def stream(app, owner, body, model, request_id, *, reply_stream=False):
    state = app.state

    def make_machine(request):
        tools = ScopedToolRegistry(state.agent_tools, state.agent_sessions, owner, request_id=request,
                                   engine=state.superpixel_engine, annotations=state.annotation_sessions,
                                   batch=state.annotation_batch, tasks=state.agent_sessions.annotation_tasks)
        return StateMachine(AgentStore(state.experiments.paths.database), owner, model, tools)
    return SessionHistory(state.agent_sessions).execute(owner, body, make_machine, request_id, reply_stream=reply_stream)


def run(app, owner, content, model):
    return list(stream(app, owner, {'content': content}, model, str(uuid4())))


def offered(model, index=0):
    return {t['function']['name'] for t in model.requests[index][1]}


def steps(events):
    return [data['tool'] for kind, data in events if kind == 'step' and data['status'] == 'ok']


@pytest.fixture
def owner(application):
    sid = application.state.agent_sessions.create()['id']
    application.state.agent_sessions.activate(sid)
    return sid


def test_model_chooses_tools_after_feedback(application, owner, monkeypatch):
    from spectrumagent.agent import (band_trials, foreground_intent, preprocess_intent, router, sam_transfer,
                                      sam_intent, task_intent, training_handoff)
    def unexpected(*args, **kwargs):
        pytest.fail('ordinary online input must reach the model before intent selection')
    # The retired entry is absent on current builds. Trap any use of it
    # while still requiring all existing guards to resolve.
    monkeypatch.setattr(router, 'inquiry', unexpected, raising=False)
    for module, method in ((task_intent, 'hint'), (training_handoff, 'intent'),
                           (band_trials, 'restricted'), (sam_intent, 'relevant'),
                           (preprocess_intent, 'relevant'), (foreground_intent, 'relevant')):
        monkeypatch.setattr(module, method, unexpected)
    text = '现在已经标注完毕。'
    model = ScriptedModel(tool('workspace.current', {}), tool('experiments.draft_get', {}), end())
    events = run(application, owner, text, model)
    assert steps(events) == ['workspace.current', 'experiments.draft_get'], events
    assert len(model.requests) == 3
    assert model.requests[0][0][-1] == {'role': 'user', 'content': text}
    feedback = [m for m in model.requests[1][0] if m['role'] == 'tool']
    assert len(feedback) == 1 and 'annotated_count' in json.loads(feedback[0]['content'])
    assert not application.state.agent_tools.experiment_dialogue._read(owner)
    assert events[-1][0] == 'done'


@pytest.mark.parametrize('text', ['现在我能做什么？', '查看当前训练方案', '查询推理进度',
                                  '对比一下 SAM 内缩和波段阈值这两种方法的原理，不计算',
                                  '列出已导入的数据', '帮我建立训练方案', '确认修改训练草稿',
                                  '确认开始自动标注', '确认创建标签', '导入数据'])
def test_free_text_reaches_model_without_a_forced_tool(application, owner, text):
    answer = '你希望了解哪一部分？'
    model = ScriptedModel(ChatResult(content=answer, finish_reason='stop'))
    events = run(application, owner, text, model)
    assert len(model.requests) == 1 and model.requests[0][0][-1]['content'] == text, events
    assert 'tools.enable_kit' in offered(model) and 'tasks.observe' in offered(model)
    assert events[-1][1].get('content') == answer and not steps(events), events
    context = AgentStore(application.state.experiments.paths.database).context(owner)
    assert not context.get('operation_authorization')
    assert not application.state.agent_tools.experiment_dialogue._read(owner)
    assert application.state.agent_tools.experiment_dialogue.inference.read(owner) is None


def test_repeated_discovery_gets_one_replan_without_replaying_operations(application, owner):
    model = ScriptedModel(enable_kit('experiment'), enable_kit('experiment'),
                          enable_kit('experiment', 'draft'), tool('experiments.history_list', {}), end())
    events = run(application, owner, '找找历史实验', model)
    assert events[-1][0] == 'done' and steps(events) == [
        'tools.enable_kit', 'tools.enable_kit', 'experiments.history_list'], events
    feedback = str([m['content'] for m in model.requests[2][0] if m['role'] == 'system'])
    assert '勿重复展开' in feedback and 'draft' in feedback and 'preprocess.operators' in feedback
    assert not application.state.agent_tools.experiment_dialogue._read(owner)


def test_unavailable_name_can_be_corrected_to_a_real_preview(application, owner):
    from test_chat_labels import rows
    model = ScriptedModel(tool('labels.unknown', {'names': ['PVC']}),
                          enable_kit('annotation'), tool('labels.plan', {'names': ['PET', 'PE']}))
    events = run(application, owner, '为 PET 和 PE 准备两个标签', model)
    assert steps(events) == ['tools.enable_kit', 'labels.plan'], events[-1]
    assert len(model.requests) == 3 and 'PVC' not in str(model.requests[1][0])
    assert '确认创建标签' in str(events) and not rows(application)
    assert application.state.agent_sessions.annotation_dialogue[owner].card['total'] == 2


def test_repeated_discovery_is_bounded(application, owner):
    model = ScriptedModel(*(enable_kit('experiment') for _ in range(3)))
    events = run(application, owner, '帮我看看训练相关工具', model)
    assert len(model.requests) == 3 and steps(events) == ['tools.enable_kit'], events
    assert events[-1][0] == 'clarify' and '未修改数据' in events[-1][1]['question']
    assert not application.state.agent_tools.experiment_dialogue._read(owner)


def test_task_read_locks_down_replanning_and_drops_write_tail(application, owner):
    read = tool('tasks.observe', {'domain': 'training', 'basis': 'request'})
    write = tool('experiments.draft_update', {'name': '不应写入', 'expected_revision': 0})
    read.tool_calls.extend(write.tool_calls)
    model = ScriptedModel(read, write, ChatResult(content='', finish_reason='stop'))
    text = '刚才安排的那件事有下文了么'
    events = run(application, owner, text, model)
    assert steps(events) == ['tasks.observe'], events
    assert model.requests[0][0][-1]['content'] == text
    assert {'tasks.observe','experiments.draft_update','experiments.inspect'} <= offered(model, 1)
    assert '不应写入' not in str(model.requests[1][0])
    assert not application.state.agent_tools.experiment_dialogue._read(owner)
    assert not any(event=='step' and d['tool']=='experiments.draft_update' and d['status']=='ok'
                   for event,d in events)


def test_followup_pins_displayed_order_across_discovery(application, owner, monkeypatch):
    from spectrumagent.agent import task_index, task_status
    rows = [task_index.record('training', str(uuid4()), 'succeeded', 100-i, [i], revision=i)
            for i in (1, 2)]
    monkeypatch.setattr(task_query, 'inventory', lambda *args: ('scope', list(rows)))
    seen = []
    def display(tools, query, row, result):
        seen.append(row.fact.revision)
        result.update(local_answer='已查到原记录。', conclusion='observed')
    monkeypatch.setattr(task_status, 'render', display)
    # Use the backend's displayed list when the model has no reply of its own.
    first = ScriptedModel(tool('tasks.observe', {'domain': 'training', 'basis': 'history'}),
                          ChatResult(content='', finish_reason='stop'))
    events = run(application, owner, '之前交给你的活儿都摊开给我看看', first)
    assert '第 2 版' in events[-1][1]['content'], events
    rows.reverse()
    model = ScriptedModel(enable_kit('results'), tool('tasks.observe', {'ordinal': 2}),
                          ChatResult(content='', finish_reason='stop'))
    events = run(application, owner, '中间跳过一项，从第二个说起', model)
    assert seen == [2], events
    assert 'previous_query' in str(model.requests[0][0])
    for row in rows:
        assert row.key not in str(model.requests) and row.fact.reference not in str(model.requests)
    assert '已查到原记录' in events[-1][1]['content']


def test_expired_ordinal_never_falls_back_to_latest(application, owner, monkeypatch):
    monkeypatch.setattr(observations, 'recent', lambda _: {'expired': True})
    model = ScriptedModel(tool('tasks.observe', {'ordinal': 2}), tool('tasks.observe', {'basis': 'latest'}), end())
    events = run(application, owner, '再瞧瞧第二个', model)
    assert not steps(events) and events[-1][1]['task_result'] == 'needs_input', events
    assert len(model.requests) == 1


def test_model_can_select_an_isolated_trial(application, owner):
    model = ScriptedModel(enable_kit('preprocess_recipe'),
                          tool('preprocess.preview', {'mode': 'clarify', 'question': 'target'}))
    events = run(application, owner, '我想让尖尖的地方柔和点，先给我看看', model)
    assert 'preprocess.preview' in offered(model, 1)
    assert steps(events) == ['tools.enable_kit', 'preprocess.preview'], events
    assert events[-1][1]['topic'] == 'preprocess_trial'


def test_inventory_and_workspace_reads_keep_annotation_planning_live(application, owner, tmp_path):
    from test_data_intake import source
    from test_chat_labels import rows

    images, _ = source(tmp_path)
    run(application, owner, f'导入未标注的数据 "{images}"', None)
    before = application.state.agent_tools.data_intake.read(owner)
    assert len(before['imported_ids']) == 2
    text = '创建标签：PE、PET，先看目前导进来多少张，再给我看方案'
    model = ScriptedModel(tool('datasets.list', {}), tool('workspace.current', {}),
                          enable_kit('annotation'), tool('labels.plan', {'names': ['PE', 'PET']}))
    events = run(application, owner, text, model)
    assert steps(events) == ['datasets.list', 'workspace.current', 'tools.enable_kit', 'labels.plan'], events
    assert model.requests[0][0][-1]['content'] == text and 'labels.plan' in offered(model, 3)
    assert not rows(application) and not model.responses
    card = application.state.agent_sessions.annotation_dialogue[owner].card
    assert card['total'] == 2 and card['review_ref']
    run(application, owner, '确认创建标签 #' + card['review_ref'], ScriptedModel())
    assert [r[2] for r in rows(application)] == ['PE', 'PET']


@pytest.mark.parametrize('text', ['修改完取消', '改了再取消，这种情况下原来的方案还在吗'])
def test_unbound_cancellation_does_not_claim_a_background_task(application, owner, text):
    planner = ScriptedModel(end())
    events = run(application, owner, text, planner)
    assert len(planner.requests)==1 and planner.requests[0][0][-1]['content']==text
    assert not steps(events) and events[-1][0]=='done'
    assert not application.state.agent_tools.experiment_dialogue.tasks.latest(owner)


def test_rejected_lookup_gives_actionable_feedback_without_leaking_arguments(application, owner):
    from test_chat_labels import rows

    batch = tool('workspace.current', {})
    batch.tool_calls.extend(tool('annotations.observe', {'topic':'results','page':1,'category':'private-input'}).tool_calls)

    def repair(messages):
        assert 'private-input' not in str(messages)
        assert 'annotations.observe 查询参数未通过校验' in messages[-1]['content']
        assert any(m['role']=='tool' and 'annotated_count' in m['content'] for m in messages)
        return tool('annotations.observe', {'topic':'results'})

    planner = ScriptedModel(batch, repair, end())
    events = run(application, owner, '查看工作台和自动标注的保存状态。', planner)
    assert len(planner.requests)==3 and not planner.responses, events[-1]
    assert steps(events).count('workspace.current')==1
    assert any(k=='step' and d['tool']=='annotations.observe' and d['status']=='rejected' for k,d in events)
    assert 'private-input' not in str(events) and not rows(application)


def test_colloquial_label_preview_requires_real_names_and_confirmation(application, owner):
    from test_chat_labels import rows

    def preview(text, names):
        model = ScriptedModel(enable_kit('annotation'), tool('labels.plan', {'names': names}))
        return run(application, owner, text, model)

    for text in ['先别给 PE 和 PET 做标签', '给 PE 和 PVC 做俩标签吧']:
        assert '确认创建标签' not in str(preview(text, ['PE', 'PET']))
        assert not rows(application)
    events = preview('给 PE 和 PET 做俩标签吧', ['PE', 'PET'])
    assert '确认创建标签' in str(events) and not rows(application), events


def test_workspace_then_operator_lookup_then_isolated_trial(application, owner):
    model = ScriptedModel(tool('workspace.current', {}), enable_kit('preprocess_recipe'),
                          tool('preprocess.operators', {'adapter': 'preprocess.image_run'}),
                          tool('preprocess.preview', {'mode': 'clarify', 'question': 'target'}))
    events = run(application, owner, '核对工作台和算子，再预览下平滑', model)
    assert steps(events) == ['workspace.current', 'tools.enable_kit', 'preprocess.operators',
                             'preprocess.preview'], events
    assert events[-1][1]['topic'] == 'preprocess_trial'
    assert not application.state.agent_tools.experiment_dialogue._read(owner)


def test_export_requires_a_verified_inference_and_no_model_destination(application, owner):
    from spectrumagent.agent.observations import allowed, INFERENCE
    assert not allowed(INFERENCE, dict(query='draft',export_card=True))
    assert not allowed(INFERENCE, dict(query='latest',export_card=True,destination='unsafe'))
    model = ScriptedModel(tool(INFERENCE, dict(query='latest',export_card=True)), end())
    events = run(application, owner, '导出最近的推理结果', model)
    assert INFERENCE in steps(events)
    assert not any(k=='step' and v['result_summary'].get('inference_run_id') for k,v in events)
    assert not application.state.agent_tools.experiment_dialogue.inference.read(owner)


def test_inference_progress_read_does_not_admit_cancellation(application, owner):
    model = ScriptedModel(tool('tasks.observe', {'domain': 'inference'}),
                          enable_kit('inference'), tool('experiments.inference_cancel', {}), end())
    events = run(application, owner, '查询推理进度', model)
    assert 'tasks.observe' in steps(events), events
    assert not any(k == 'step' and d['tool'] == 'experiments.inference_cancel' for k, d in events)
    assert application.state.agent_tools.experiment_dialogue.inference.read(owner) is None


def test_interrupted_model_read_restores_the_recorded_call(application, owner, monkeypatch):
    from spectrumagent.agent import router

    def unexpected(*args):
        pytest.fail('a recorded read must not be reclassified from the original message')

    monkeypatch.setattr(router, 'inquiry', unexpected, raising=False)
    original = str(uuid4())
    model = ScriptedModel(tool('tasks.observe', {'domain': 'training', 'basis': 'history'}))
    pending = stream(application, owner, {'content': '把前面折腾过的那些活儿列一下'}, model, original)
    for kind, data in pending:
        if kind == 'step':
            assert data['tool'] == 'tasks.observe' and data['status'] == 'ok'
            break
    else:
        pytest.fail('expected a persisted read before interruption')
    pending.close()
    resumed = ScriptedModel(end())
    events = list(stream(application, owner, {'recover_request_id': original}, resumed, str(uuid4())))
    assert steps(events) == ['tasks.observe'], events
    assert len(resumed.requests) == 1 and offered(resumed) <= observations.READS and events[-1][0] == 'done'


def test_model_timeout_does_not_reinterpret_request(application, owner):
    def timeout(_):
        raise LLMError('LLM_TRANSPORT', 'transport_error')
    model = ScriptedModel(timeout)
    events = run(application, owner, '下一步做什么？', model)
    assert len(model.requests) == 1 and not steps(events)
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'LLM_TRANSPORT'


@pytest.mark.parametrize('claim', ['已为你创建标签 PE。', '请回复“确认创建标签”', '已提交训练任务。',
                                   '请确认后我再使用该表建立草稿。是否按此执行？'])
@pytest.mark.parametrize('read_first', [False, True])
def test_model_prose_is_not_a_receipt(application, owner, claim, read_first):
    sequence = [tool('workspace.current', {})] if read_first else []
    model = ScriptedModel(*sequence, ChatResult(content=claim, finish_reason='stop'))
    events = run(application, owner, '看看当前项目', model)
    assert len(model.requests) == 1 + read_first
    assert events[-1][1]['content'] == claim
    assert events[-1][1].get('task_result') == ('observed' if read_first else None)
    base = application.state.agent_tools.experiment_dialogue
    assert not base.tasks.latest(owner) and not base.study.latest(owner)
    assert not base._read(owner) and not base.inference.read(owner)
    assert steps(events) == (['workspace.current'] if read_first else [])
    assert not AgentStore(application.state.experiments.paths.database).pending(owner)


@pytest.mark.parametrize('answer', [
    '“确认创建标签”是标注卡上的操作，查看列表无需执行。',
    '“确认修改训练草稿”与启动正式训练是两个不同操作。',
])
def test_explanation_is_not_a_command_or_receipt(application, owner, answer):
    model = ScriptedModel(ChatResult(content=answer, finish_reason='stop'))
    events = run(application, owner, '这些状态和按钮分别代表什么？', model)
    assert events[-1][1].get('content') == answer, events
    assert len(model.requests) == 1 and not steps(events)
    assert not AgentStore(application.state.experiments.paths.database).pending(owner)


@pytest.mark.parametrize('answer', [
    '工作台共 0 张，已保存标注 0 张。',
    '工作台共 0 张，已保存标注 7 张。',
    '已保存标注 0 张，已提交训练任务。',
])
def test_model_claim_does_not_change_read_receipt(application, owner, answer):
    model = ScriptedModel(tool('workspace.current', {}), ChatResult(content=answer, finish_reason='stop'))
    events = run(application, owner, '核对当前标注情况', model)
    assert steps(events) == ['workspace.current']
    assert events[-1][1]['task_result'] == 'observed', events
    assert len(model.requests) == 2
    assert not application.state.agent_tools.experiment_dialogue.tasks.latest(owner)
    assert not AgentStore(application.state.experiments.paths.database).pending(owner)


def test_discovery_does_not_start_a_task(application, owner):
    model = ScriptedModel(enable_kit('experiment', 'inputs'), end())
    events = run(application, owner, '看看可以用什么输入', model)
    assert steps(events) == ['tools.enable_kit']
    assert events[-1][1]['step_count'] == 1 and 'task_result' not in events[-1][1]


@pytest.mark.parametrize('answer', ['SG 通过局部多项式拟合实现平滑。', '已保存的模型可以用于推理。', '已完成的训练可以查看结果。'])
def test_plain_answer_does_not_claim_task_success(application, owner, answer):
    events = run(application, owner, 'SG 是啥', ScriptedModel(ChatResult(content=answer, finish_reason='stop')))
    assert events[-1][1]['content'] == answer and events[-1][1]['reply_status'] == 'replied'
    assert 'task_result' not in events[-1][1]


@pytest.mark.parametrize('arguments', [{'ordinal': 0}, {'ordinal': 6}, {'ordinal': True},
                                       {'ordinal': 1, 'basis': 'latest'}, {'page': -1},
                                       {'letter': 'A'}, {'source': 'batch', 'domain': 'training'},
                                       {'revision': 8, 'basis': 'prior'}, {'task_id': str(uuid4())},
                                       {'action': 'cancel'}, {'authorization_source': 'user'}])
def test_selectors_cannot_claim_authority(arguments):
    with pytest.raises(ValidationError):
        TaskObserve.model_validate(arguments)


@pytest.mark.parametrize('picks,options,expected', [
    ([], {}, 0), ([], {'keep_picks':True}, None), ([], {'keep_picks':False}, 0),
    ([[2,3]], {}, 1), ([[2,3]], {'keep_picks':True}, 1), ([[2,3]], {'keep_picks':False}, 0),
])
def test_band_preview_uses_canvas_and_structured_selection(monkeypatch, picks, options, expected):
    from types import SimpleNamespace
    from spectrumagent.agent import band_trials
    from spectrumagent.agent.tools.band_trials import BandPreview
    call = SimpleNamespace(name='annotations.band_preview', arguments_json=json.dumps(options))
    band_trials.validate_input(call, options)
    args = BandPreview.model_validate(options)
    snapshot = dict(canvas={'selection':{'picks':picks}}, ds=None, info={'reading':'raw'}, before_read=None)
    monkeypatch.setattr(band_trials.trials, 'resolve', lambda *a: {'index':1})
    monkeypatch.setattr(band_trials.band_snapshot, 'occupancy', lambda *a: (b'', ''))
    def compute(ds, plans, configs, *a, **kw):
        assert configs['A']['picks'] == (picks if expected else [])
        return {'common':1}, {'A':{}}
    monkeypatch.setattr(band_trials.trials, 'compute', compute)
    if expected is None:
        with pytest.raises(band_trials.trials.Problem, match='点选'):
            band_trials.preview(args, snapshot, [1], 1, None)
    else:
        result, _ = band_trials.preview(args, snapshot, [1], 1, None)
        assert result['selection']['picks'] == expected


def test_sam_capabilities_after_read_does_not_create_a_plan(application, owner, monkeypatch):
    sessions = application.state.agent_sessions
    monkeypatch.setattr(sessions.automatic.sam, 'status', lambda: {'available': False})
    model = ScriptedModel(tool('workspace.current', {}), enable_kit('annotation'),
                          tool('automatic.plan', dict(operation='capabilities')))
    events = run(application, owner, 'SAM 的搜索密度能调吗，试算有哪些参数？', model)
    assert steps(events)[-1:] == ['automatic.plan'], events
    assert 'SAM' in events[-1][1]['content']
    state = sessions.annotation_dialogue.get(owner)
    assert not state or state.peek() is None


def test_sam_comparison_accepts_paraphrases_and_enforces_real_bounds():
    import json
    from types import SimpleNamespace
    from spectrumagent.agent import sam_intent
    from spectrumagent.data import DataError

    def call_for(payload):
        return SimpleNamespace(arguments_json=json.dumps(payload, ensure_ascii=False))

    args = {'mode': 'compare', 'plans': [{'radius': 1}, {'radius': 3}]}
    sam_intent.precheck(call_for(args))
    args['plans'] = [{'minimum': 24, 'radius': r} for r in (1, 3)]
    sam_intent.precheck(call_for(args))
    for bad in (
        {'mode': 'compare', 'plans': [{'density': 24}]},
        {'mode': 'compare', 'plans': [{'radius': 1.5}]},
        {'mode': 'compare', 'plans': [{'radius': 11}]},
        {'mode': 'compare', 'plans': [{'minimum': 2}]},
        {'mode': 'compare', 'note': 'x' * 4100},
    ):
        with pytest.raises(DataError):
            sam_intent.precheck(call_for(bad))
