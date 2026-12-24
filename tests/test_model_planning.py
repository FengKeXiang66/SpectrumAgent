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


def stream(app, owner, body, model, request_id):
    state = app.state

    def make_machine(request):
        tools = ScopedToolRegistry(state.agent_tools, state.agent_sessions, owner, request_id=request,
                                   engine=state.superpixel_engine, annotations=state.annotation_sessions,
                                   batch=state.annotation_batch, tasks=state.agent_sessions.annotation_tasks)
        return StateMachine(AgentStore(state.experiments.paths.database), owner, model, tools)
    return SessionHistory(state.agent_sessions).execute(owner, body, make_machine, request_id)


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
    from spectrumagent.agent import (band_trials, foreground_intent, preprocess_intent, router,
                                      sam_intent, task_intent, training_handoff)
    def unexpected(*args, **kwargs):
        pytest.fail('ordinary online input must reach the model before intent selection')
    for module, method in ((router, 'inquiry'), (task_intent, 'hint'), (training_handoff, 'intent'),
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
                                  '列出已导入的数据', '帮我建立训练方案'])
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


def test_task_read_locks_down_replanning_and_drops_write_tail(application, owner):
    read = tool('tasks.observe', {'domain': 'training', 'basis': 'request'})
    write = tool('experiments.draft_update', {'name': '不应写入', 'expected_revision': 0})
    read.tool_calls.extend(write.tool_calls)
    model = ScriptedModel(read, write, ChatResult(content='', finish_reason='stop'))
    text = '刚才安排的那件事有下文了么'
    events = run(application, owner, text, model)
    assert steps(events) == ['tasks.observe'], events
    assert model.requests[0][0][-1]['content'] == text
    assert offered(model, 1) <= observations.READS | {
        'tools.enable_kit', 'datasets.list', 'datasets.resolve', 'datasets.describe', 'experiments.data_profile'}
    assert '不应写入' not in str(model.requests[1][0])
    assert not application.state.agent_tools.experiment_dialogue._read(owner)
    assert '未查到' in events[-1][1]['content']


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

    monkeypatch.setattr(router, 'inquiry', unexpected)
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
    assert offered(resumed) <= observations.READS and events[-1][0] == 'done'


def test_model_timeout_does_not_reinterpret_request(application, owner):
    def timeout(_):
        raise LLMError('LLM_TRANSPORT', 'transport_error')
    model = ScriptedModel(timeout)
    events = run(application, owner, '下一步做什么？', model)
    assert len(model.requests) == 1 and not steps(events)
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'LLM_TRANSPORT'


@pytest.mark.parametrize('arguments', [{'ordinal': 0}, {'ordinal': 6}, {'ordinal': True},
                                       {'ordinal': 1, 'basis': 'latest'}, {'page': -1},
                                       {'letter': 'A'}, {'source': 'batch', 'domain': 'training'},
                                       {'revision': 8, 'basis': 'prior'}, {'task_id': str(uuid4())},
                                       {'action': 'cancel'}, {'authorization_source': 'user'}])
def test_selectors_cannot_claim_authority(arguments):
    with pytest.raises(ValidationError):
        TaskObserve.model_validate(arguments)


def test_sam_comparison_accepts_paraphrases_but_preserves_numeric_evidence():
    from spectrumagent.agent import sam_intent
    from spectrumagent.data import DataError

    args = {'mode': 'compare', 'plans': [{'radius': 1}, {'radius': 3}]}
    sam_intent.validate('SAM 的边往里让 1 和 3 个像素，各给一版', args, None)
    for text in ('缩进 3 和 1', '缩进 1 和 4', '缩进 1.5 和 3', '缩进 1、3、5', '缩进一点'):
        with pytest.raises(DataError):
            sam_intent.validate(text, args, None)
    args['plans'] = [{'minimum': 24, 'radius': r} for r in (1, 3)]
    for text in ('边缘留 1 或 3，面积统一 24', '面积 24 缩 1，面积 24 缩 3'):
        sam_intent.validate(text, args, None)
