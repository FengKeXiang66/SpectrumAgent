"""Exercise the real journal, step store and model boundary together."""
import json
from uuid import uuid4

import pytest

from spectrumagent.agent import step_plan
from test_request_recovery import AgentStore, SessionHistory, application, machine_for, workspace
from test_single_loop_agent import Model, say, tool

STEPS = '【第一步】解释早停的含义【第二步】说明光谱平滑的作用【第三步】比较三种波长选择方法'
PLAN = '每步确认' + STEPS
EXAMPLE = '每步确认【第一步】解释交叉验证【第二步】介绍留出法'
BUSINESS = ('分步做，每步等我确认，答复限两句话。1. 解释早停。2. 查询当前训练方案的潜变量数。'
            '3. 把当前训练方案的潜变量数改为1。4. 正式训练。')
KINDS = ['answer', 'query', 'draft', 'experiment']
NEW_STEP = '把当前训练方案的潜变量数改为3'
EDIT = f'只把第三步改成{NEW_STEP}，前两步不变，先不执行。'


def create():
    return tool('steps.change', dict(action='create', kinds=['answer'] * 3))


@pytest.fixture
def chat(application):
    base = application.state.agent_tools.experiment_dialogue
    sid = AgentStore(base.database).create_session()['id']
    application.state.agent_sessions.activate(sid)
    history = SessionHistory(application.state.agent_sessions)

    def send(text, *answers, rid=None):
        model = Model(*answers)
        events = list(history.execute(sid, {'content': text},
            lambda request: machine_for(application, sid, model, request), rid or str(uuid4())))
        return step_plan.read(base.database, sid), model.requests, events

    send.sid, send.database = sid, base.database
    yield send
    assert not base.tasks.latest(sid) and not base.study.latest(sid) and not base.confirmations(sid)
    assert not (base.inference.read(sid) or {}).get('run_id') and not (base._read(sid) or {}).get('document')


@pytest.mark.parametrize('existing', [True, False])
@pytest.mark.parametrize('question', [
    '请评价这个例子，别建立计划，也不要执行。‘' + EXAMPLE + '’',
    '我想问一下，下面是合理的写法吗？“' + EXAMPLE + '”',
    '同事写了' + EXAMPLE + '，这是什么意思？',
])
def test_discussion_preserves_plan(chat, existing, question):
    before = None
    if existing:
        before, _, _ = chat(PLAN, create(), say('早停用于避免过拟合。'))
        assert before['waiting'] and before['step'] == 0
    rid = str(uuid4())
    after, calls, events = chat(question, say('可比较两者的验证成本。'), rid=rid)
    assert before == after
    assert question in str(calls[0][0])
    assert '验证成本' in events[-1][1]['content']
    replay, more, _ = chat(question, rid=rid)
    assert replay == before and not more


@pytest.mark.parametrize('follow', ['下一步', '接下来请讲第二步吧', '确认第三步', '进入第三步', '第二步要讲什么？先别往下走。'])
def test_step_reference(chat, follow):
    before, _, _ = chat(PLAN, create(), say('早停用于避免过拟合。'))
    advance = follow in ('下一步', '接下来请讲第二步吧')
    replies = [say('先停在第一步。')] if '？' in follow else [
        tool('steps.change', dict(action='advance', step=2 if advance else 3)), say('平滑可降低噪声。')]
    after, calls, events = chat(follow, *replies)
    assert follow in str(calls[0])
    if '第三步' in follow:
        assert events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    assert after == (dict(before, step=1, revision=2) if advance else before)
    assert '比较三种波长选择方法' not in str(calls)


def test_missing_action_can_return_to_discussion_once(chat):
    before, _, _ = chat(PLAN, create(), say('早停用于避免过拟合。'))
    incomplete = tool('steps.change', dict(step=1, kinds=['answer', 'answer']))
    for reply in (say('留出法只划分一次。'), incomplete):
        same, calls, events = chat('只讨论这个例子。' + EXAMPLE, incomplete, reply)
        assert same == before and len(calls) == 2
        assert not any(k == 'step' for k, _ in events)
        if reply is incomplete:
            assert events[-1][1]['code'] == 'PLAN_SCOPE_REQUIRED'
        else:
            assert '留出法只划分一次' in events[-1][1]['content']


def test_advance_checks_supplied_kind_against_saved_target(chat):
    before, _, _ = chat(PLAN, create(), say('早停用于避免过拟合。'))
    advance = dict(action='advance', step=2, revision=1)
    same, _, events = chat('继续到下一步。', tool('steps.change', dict(advance, kind='experiment')))
    assert events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY' and same == before
    updated, _, events = chat('继续到下一步。', tool('steps.change', dict(advance, kind='answer')),
                              say('平滑可降低噪声。'))
    assert updated == dict(before, step=1, revision=2)
    assert '平滑可降低噪声' in events[-1][1]['content']


def test_paraphrase(chat):
    record, calls, _ = chat('我列三件事，做完一件先等我同意再往下走。' + STEPS, create(), say('早停用于避免过拟合。'))
    assert record and record['step'] == 0 and record['waiting']
    assert '说明光谱平滑' not in str(calls[-1])



def test_replace_cancel_and_replay(chat):
    first, _, _ = chat(PLAN, create(), say('先解释早停。'))
    rid = str(uuid4())
    text = '把当前计划整体换成下面两步。' + EXAMPLE
    changed, calls, _ = chat(text, tool('steps.change', dict(action='replace', kinds=['answer'] * 2)),
                             say('交叉验证会轮换验证集。'), rid=rid)
    assert changed['document']['plan_id'] != first['document']['plan_id']
    assert changed['document']['steps'] == ['解释交叉验证', '介绍留出法']
    assert changed['revision'] == 2 and changed['waiting']
    assert '介绍留出法' not in str(calls[-1])
    assert '比较三种波长选择方法' not in str(calls)
    assert chat('这个安排到此为止。', tool('steps.change', {'action': 'cancel'}))[0] is None
    assert chat(text, rid=rid)[:2] == (None, [])
    _, later, _ = chat('光谱是什么？', say('光谱是光强随波长的分布。'))
    assert '介绍留出法' not in str(later) and '比较三种波长选择方法' not in str(later)
    assert 'steps.change' in str(later[0][1]) and step_plan.read(chat.database, chat.sid) is None


@pytest.mark.parametrize('change', ['project', 'recreate'])
def test_recheck_after_model(chat, change):
    from spectrumagent import projects
    first, _, _ = chat(PLAN, create(), say('介绍早停。'))
    management = projects.Projects(chat.database)
    original = management.list()['current_project_id']

    def race(messages, tools):
        if change == 'project':
            management.select(management.create('临时切换')['id'])
        else:
            step_plan.prepare(chat.database, chat.sid, '取消逐步计划')
            step_plan.prepare(chat.database, chat.sid, PLAN)
            step_plan.wait(chat.database, chat.sid, step_plan.read(chat.database, chat.sid))
        return tool('steps.change', dict(action='advance', step=2))
    try:
        record, _, events = chat('接着讲第二项。', race)
        assert events[-1][0] == 'error'
        if change == 'project':
            assert events[-1][1]['code'] == 'SESSION_SCOPE_MISMATCH' and record == first
        else:
            assert events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
            assert record['document']['plan_id'] != first['document']['plan_id']
            assert record['revision'] == 1 and record['step'] == 0 and record['waiting']
    finally:
        management.select(original)


def test_structured_target_is_independent_of_ordinal_mentions(chat):
    first, _, _ = chat(PLAN, create(), say('先解释早停。'))
    after, _, events = chat('先不讲第三步。', tool('steps.change', dict(action='advance', step=2)), say('平滑可降低噪声。'))
    assert after == dict(first, step=1, revision=2) and events[-1][1]['step_plan']['waiting']


def test_no_implicit_action_or_completion(chat):
    record, calls, events = chat(PLAN, say('已创建计划。'))
    assert not record and len(calls) == 1 and 'task_result' not in events[-1][1]
    assert not any(kind == 'step' for kind, _ in events)
    _, _, events = chat(PLAN, tool('steps.change', dict(action='create', kinds=['answer'] * 3, approve=True)))
    assert events[-1][1]['code'] == 'INVALID_STEP_PLAN'
    text = '【第1步】保存训练方案【第2步】正式训练'
    initial, calls, _ = chat(text, tool('steps.change', dict(action='create', kinds=['draft', 'experiment'])),
                             say('已经保存。'), say('还缺少数据。'))
    assert initial and not initial['waiting'] and len(calls) == 3
    after, _, _ = chat('下一步', tool('steps.change', dict(action='advance', step=2)))
    assert after == initial
    after, _, _ = chat('解释一下划分。', say('可留出一组样品。'))
    assert after == initial


def test_numbered_turn_exposes_business_tools_but_empty_patch_cannot_write(chat):
    after, calls, events = chat('只讨论。' + EXAMPLE, tool('experiments.draft_update', {'expected_revision': 0}))
    assert after is None and 'experiments.draft_update' in str(calls[0][1])
    assert events[-1][0] == 'clarify' and not any(k == 'step' for k,_ in events)


def test_formal_step_needs_independent_confirmation(chat):
    record, calls, events = chat('分步做。【第1步】确认训练【第2步】报告结果',
        tool('steps.change', dict(action='create', kinds=['experiment', 'answer'])))
    assert len(calls) == 1 and events[-1][0] == 'clarify'
    assert not record['waiting'] and step_plan.permission(record, 'experiment').allowed
    assert step_plan.permission(record, 'regression').state == 'no_plan'
    assert not any(k == 'step' and d['tool']=='experiments.run' for k,d in events)
    assert chat('进展怎么样？', say('还没开始。'))[0] == record


def test_released_answer_keeps_tools_without_granting_execution(chat):
    record, calls, events = chat(PLAN, create(), tool('experiments.draft_update', {'expected_revision': 0}))
    assert 'experiments.draft_update' in str(calls[1][1])
    assert not record['waiting'] and events[-1][0] == 'clarify'
    assert chat('解释早停的含义', say('早停是一种正则化。'))[0] == record
    resumed, _, _ = chat('接着做刚才没完成的部分。', tool('steps.change', dict(action='resume', step=1)),
                         say('早停是一种正则化。'))
    assert resumed == dict(record, waiting=True)


def test_answer_after_switch_cannot_finish(chat):
    from spectrumagent import projects
    management = projects.Projects(chat.database)
    original = management.list()['current_project_id']

    def switch(messages, tools):
        management.select(management.create('讲解中切换')['id'])
        return say('这是早停的含义。')
    try:
        record, _, _ = chat(PLAN, create(), switch)
        assert record and not record['waiting']
    finally:
        management.select(original)


def test_step_training_and_recovery(application, tmp_path):
    model = Model(tool('steps.change', dict(action='create', kinds=['experiment', 'answer'])))
    training_and_recovery(application, tmp_path, model)
    assert len(model.requests) == 1


def training_and_recovery(app, tmp_path, model):
    from test_model_planning import stream, ScriptedModel
    from spectrumagent.agent import step_plan
    from test_single_loop_agent import seeded
    from test_csv_unified_workflow import wait_task
    from backend.database import connect_database

    sid, base, _, _ = seeded(app, tmp_path)
    app.state.agent_sessions.activate(sid)
    assert base.presented(sid, str(uuid4()))['can_run']
    target = base.confirmation(sid, 'experiment')
    body = dict(content='请按下面顺序做，每步都先停下等我确认。【第一步】正式执行训练【第二步】解释本次结果')
    events = list(stream(app, sid, body, model, str(uuid4())))
    first = step_plan.read(base.database, sid)
    assert first and not first['waiting'] and first['document']['kinds'][0] == 'experiment', events
    assert base.confirmation(sid, 'experiment') == target and not base.tasks.latest(sid)
    rid = str(uuid4())
    action = dict(ui_action=dict(kind='experiment_confirm', revision=target[1], review_token=target[2]))
    result = stream(app, sid, action, ScriptedModel(), rid)
    for event, payload in result:
        if event == 'step' and payload['tool'] == 'experiments.run':
            break
    assert event == 'step' and payload['tool'] == 'experiments.run' and payload['status'] == 'ok'
    result.close()
    task = base.tasks.latest(sid)
    assert task and wait_task(base.tasks, sid, task)['status'] == 'succeeded'
    assert step_plan.read(base.database, sid) == dict(first, waiting=True)
    for request, key in [(action, rid), (dict(recover_request_id=rid), str(uuid4()))]:
        recovered = list(stream(app, sid, request, ScriptedModel(), key))
        assert recovered[-1][0] == 'done', recovered
        receipt, = [p['result_summary'] for k,p in recovered if k == 'step']
        assert receipt['experiment_task_id'] == task and receipt['status'] == 'succeeded'
        assert step_plan.read(base.database, sid) == dict(first, waiting=True)
    with connect_database(base.database) as db:
        assert db.execute('SELECT task_id FROM experiment_task WHERE session_id=?', (sid,)).fetchall() == [(task,)]


def test_draft_disconnect_and_replay(application, tmp_path):
    from test_workspace_training import imported

    sid, base, _ = imported(application, tmp_path, 4, prepare_training=False)
    application.state.agent_sessions.activate(sid)
    history = SessionHistory(application.state.agent_sessions)
    rid = str(uuid4())
    model = Model(tool('steps.change', dict(action='create', kinds=['draft', 'study'])),
                  tool('experiments.workspace_training_prepare', dict(expected_count=4)))
    body = {'content': '逐项做完等我同意。【第1步】用当前已导入数据新建分类方案。【第2步】发起寻优'}
    result = history.execute(sid, body, lambda r: machine_for(application, sid, model, r), rid)
    for event, payload in result:
        if event == 'step' and payload.get('tool') == 'experiments.workspace_training_prepare':
            break
    result.close()
    saved = base._read(sid)
    assert saved and payload['result_summary']['revision'] == saved['revision']
    first = step_plan.read(base.database, sid)
    assert first['waiting'] and first['step'] == 0 and not base.study.latest(sid)
    for request, key in [(body, rid), (dict(recover_request_id=rid), str(uuid4()))]:
        events = list(history.execute(sid, request, lambda r: machine_for(application, sid, model, r), key))
        assert events[-1][0] == 'done' and f"第 {saved['revision']} 版" in events[-1][1]['content'], events
        assert step_plan.read(base.database, sid) == first and base._read(sid) == saved
    assert not base.study.latest(sid) and len(model.requests) == 2


def test_explanation_cannot_submit_a_task(chat):
    record, calls, events = chat(PLAN, create(), say('已提交训练。'))
    assert record['waiting'] and len(calls) == 2
    assert [p['tool'] for k,p in events if k == 'step'] == ['steps.change']
    assert 'task_result' not in events[-1][1]


def test_advance_after_session_read(chat):
    first, _, _ = chat(PLAN, create(), say('早停用于防止过拟合。'))
    record, calls, events = chat('接下来请讲第二步吧', tool('experiments.session_summary', {}),
        tool('steps.change', dict(action='advance', step=2)), say('平滑有助降低噪声。'))
    assert record == dict(first, step=1, revision=2), events
    assert 'steps.change' in str(calls[1][1]) and '说明光谱平滑' not in str(calls[1])
    assert '说明光谱平滑' in str(calls[2]) and '比较三种波长选择方法' not in str(calls)


def test_mixed_read_and_advance_replans_without_dispatch_or_replay(chat):
    first, _, _ = chat(PLAN, create(), say('早停可减轻过拟合。'))
    mixed = tool('experiments.session_summary', {})
    advance = tool('steps.change', dict(action='advance'))
    mixed.tool_calls.extend(advance.tool_calls)
    same, calls, events = chat('只说进度。', mixed, say('第一步已结束。'))
    assert first == same and len(calls) == 2 and not any(k == 'step' for k, _ in events)
    same, calls, events = chat('接着做。', mixed, mixed)
    assert first == same and len(calls) == 2 and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    after, calls, events = chat('好，接着往下做。', mixed, advance, say('平滑可以减少噪声。'))
    assert after == dict(first, step=1, revision=2) and len(calls) == 3
    assert [p['tool'] for k, p in events if k == 'step'] == ['steps.change']


def test_preview_with_pending_reviews_keeps_both_targets(application, tmp_path):
    from test_a01_admission import card, state
    from test_single_loop_agent import seeded

    sid, base, _, _ = seeded(application, tmp_path)
    service = application.state.agent_sessions
    service.activate(sid)
    history = SessionHistory(service)
    model = Model(create(), say('早停可避免过拟合。'), say('这两个步骤可以先预览。'))

    def send(text):
        return list(history.execute(sid, dict(content=text),
                    lambda r: machine_for(application, sid, model, r), str(uuid4())))

    assert send(PLAN)[-1][1]['step_plan']['waiting']
    assert base.presented(sid, str(uuid4()))['can_run']
    token = base.confirmation(sid, 'experiment')
    check = card(service.store, sid, 'check')
    before = state(service.store, sid)
    preview = '只预览以下安排，不做改动。每步确认【第一步】修改训练方案【第二步】确认训练'
    assert send(preview)[-1][1]['content'] == '这两个步骤可以先预览。'
    messages, offered = model.requests[-1]
    assert preview in str(messages)
    assert {'steps.change', 'experiments.draft_update'} <= {item['function']['name'] for item in offered}
    assert state(service.store, sid) == before and not base.tasks.latest(sid)
    assert base.confirmation(sid, 'experiment') == token and service.store.pending(sid)[1] == check


@pytest.mark.parametrize('existing', [False, True])
def test_numeric_parameters_survive_history_without_becoming_steps(chat, existing):
    before = chat(PLAN, create(), say('先介绍早停。'))[0] if existing else None
    text = '图片 #6、#12、#18；窗口 5、 7、 9。'
    for example in (text, '窗口 5、 7、 9', '编号 1、 2、 3', '图片 #1、#2、#3', '步长 1.5、2.0'):
        assert step_plan.numbered(example) is None
    after, calls, events = chat(text, say('已了解范围。'))
    assert after == before
    # A plan tool may be offered on any turn. Numeric parameters must not invoke it.
    assert len(calls) == 1 and not any(kind == 'step' for kind, _ in events)
    assert text in [m['content'] for m in calls[0][0] if m['role'] == 'user']
    after, calls, _ = chat('刚才这组值有哪些？', say('仅核对，不执行。'))
    assert after == before
    assert text in [m['content'] for m in calls[0][0] if m['role'] == 'user']


def test_numbered_discussion_without_a_plan_keeps_original_message(chat):
    text = '1. 解释平滑。2. 说明求导。'
    assert chat(text, say('可以分别讨论。'))[0] is None
    record, calls, _ = chat('上面第二项是什么？', say('求导。'))
    assert record is None
    assert text in [m['content'] for m in calls[0][0] if m['role'] == 'user']


def test_released_instruction_excludes_discussion_answers(chat):
    first, _, _ = chat(PLAN, create(), say('早停用于避免过拟合。'))
    question = '评价这个例子。' + EXAMPLE
    unchanged, discussion, replies = chat(question, say('第二步可以介绍留出法。'))
    assert unchanged == first and question in str(discussion) and '留出法' in replies[-1][1]['content']
    record, calls, events = chat('接下来请讲第二步吧', tool('steps.change', dict(action='advance', step=2)),
                                 say('平滑能降低随机噪声。'))
    assert record == dict(first, step=1, revision=2), events
    # The general turn retains discussion. Only a released step receives isolated instructions.
    assert question in [m['content'] for m in calls[0][0] if m['role']=='user']
    assert '说明光谱平滑的作用' in str(calls[1][0])
    assert '留出法' not in str(calls[1][0]) and '波长选择' not in str(calls[1][0])


def test_result_question_requires_observation_and_answer(chat):
    plan = '按步骤来，每步等确认。【第1步】查当前会话还有哪些待办【第2步】介绍寻优'
    initial, _, _ = chat(plan, tool('steps.change', dict(action='create', kinds=['query', 'answer'])),
                         say('我猜没有待办。'), say('尚未查实。'))
    assert not initial['waiting']
    record, _, events = chat('再核实一下本步。', tool('steps.change', dict(action='resume', step=1)),
        tool('experiments.session_summary', {}), say('按会话摘要，当前没有业务审批。'))
    assert record == dict(initial, waiting=True), events


def test_omitted_index_uses_real_progress_and_boolean_is_not_an_index(chat):
    first, _, _ = chat(PLAN, create(), say('早停降低过拟合风险。'))
    for args in (dict(action='advance',step=3), dict(action='advance', step=True)):
        record, _, events = chat('进入第三步', tool('steps.change', args))
        assert record == first and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    record, _, _ = chat('接着往下讲吧', tool('steps.change', dict(action='advance')), say('平滑可降低噪声。'))
    assert record == dict(first, step=1, revision=2)
    record, _, _ = chat('第三步呢，接着讲。', tool('steps.change', dict(action='advance')), say('可比较三种波长选择方法。'))
    assert record == dict(first, step=2, revision=3)


@pytest.mark.parametrize('text,omitted', [
    ('接下来请讲第二步。', False),
    ('第一步讲得很好，接下来请讲第二步。', False),
    ('先别讲第三步，先讲第二步。', False),
    ('第一步讲得很好，接下来请讲第二步。', True),
    ('第三步先等等，还是先讲第二步。', False),
    ('我刚才说的“第三步”有误，继续第二步吧。', False),
    ('请讲第二步，第三步先放一放。', False),
])
def test_referenced_target(chat, text, omitted):
    first, _, _ = chat(PLAN, create(), say('早停能减轻过拟合。'))
    rid = str(uuid4())
    choose = tool('steps.change', dict(action='advance', step=2))
    if omitted:
        choose = tool('steps.change', dict(action='advance'))
    answer = '光谱平滑通过邻域拟合减小随机噪声，也可能削弱窄峰。'
    record, calls, events = chat(text, choose, say(answer), rid=rid)
    assert record == dict(first, step=1, revision=2), events
    assert len(calls) == 2
    assert '说明光谱平滑的作用' in str(calls[-1]) and '比较三种波长' not in str(calls)
    assert events[-1][1]['content'] == answer
    assert events[-1][1]['step_plan']['advanced'] and events[-1][1]['step_plan']['waiting']
    assert [p['tool'] for k, p in events if k == 'step'] == ['steps.change']
    replay, more, result = chat(text, rid=rid)
    assert replay == record and not more and result[-1] == events[-1]


@pytest.mark.parametrize('args', [dict(action='advance', step=3), dict(action='advance', step=0)])
def test_cannot_skip_or_rewind_by_structured_target(chat, args):
    first, _, _ = chat(PLAN, create(), say('早停能减轻过拟合。'))
    record, calls, events = chat('进入第三步。', tool('steps.change', args))
    assert record == first and len(calls) == 1 and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'


@pytest.mark.parametrize('text', [
    '只把第三步改成比较主成分分析和偏最小二乘法，前两步不变，先不执行。',
    '把【第三步】改成比较主成分分析和偏最小二乘法，其余不动。',
])
def test_future_edit(chat, text):
    first, _, _ = chat(PLAN, create(), say('早停能减轻过拟合。'))
    rid = str(uuid4())
    body = '比较主成分分析和偏最小二乘法'
    edit = tool('steps.change', dict(action='edit', step=3, text=body, kind='answer'))
    record, calls, events = chat(text, edit, rid=rid)
    assert record == dict(first, revision=2, document=dict(first['document'],
        steps=[*first['document']['steps'][:2], body], sources={'3': rid})), events
    assert len(calls) == 1 and 'edit' in str(calls[0][1])
    assert '未执行' in events[-1][1]['content']
    assert chat(text, rid=rid)[:2] == (record, [])
    assert chat(text, edit)[0] == record
    second, calls, _ = chat('接着讲', tool('steps.change', dict(action='advance')), say('平滑减小噪声。'))
    assert second == dict(record, revision=3, step=1)
    assert body not in str(calls) and '比较三种波长' not in str(calls)
    last, calls, _ = chat('继续', tool('steps.change', dict(action='advance')), say('两种方法的目标不同。'))
    assert last == dict(second, revision=4, step=2)
    assert body in str(calls[-1]) and '比较三种波长' not in str(calls)


@pytest.mark.parametrize('text,action', [
    ('分步做，每步等我确认。1. 解释 SNV。2. 解释 MSC。', 'create'),
    ('分步做，每步等我确认。【第1步】解释 SNV。【第2步】解释 MSC。', 'create'),
    ('整体替换。【第一步】解释 SNV【第二步】解释 MSC', 'replace'),
])
def test_plan_formats(chat, text, action):
    if action == 'replace':
        chat(PLAN, create(), say('早停能减轻过拟合。'))
    record, calls, events = chat(text, tool('steps.change', dict(action=action, kinds=['answer'] * 2)),
                                 say('SNV 对单条光谱做标准化。'))
    assert record and record['waiting'] and record['step'] == 0, events
    assert [s.rstrip('。') for s in record['document']['steps']] == ['解释 SNV', '解释 MSC']
    assert 'steps.change' in str(calls[0][1]) and '解释 MSC' not in str(calls[-1])


def test_read_before_edit_is_local_and_scoped(chat):
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    preview = tool('steps.change', dict(action='preview', step=3))
    text = '第二步不动，第三步改成介绍留出法，先不执行。'
    for name, args in [('steps.change', dict(action='edit', step=2, text='介绍留出法')),
                       ('steps.change', dict(action='advance', step=2))]:
        same, calls, events = chat(text, preview, tool(name, args))
        assert same == first and len(calls) == 2 and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    change = tool('steps.change', dict(action='edit', step=3, text='介绍留出法'))
    rid = str(uuid4())
    after, calls, events = chat(text, preview, change, rid=rid)
    messages, offered = calls[-1]
    assert len(calls) == 2 and {'steps.change', 'experiments.draft_update'} <= {t['function']['name'] for t in offered}
    assert messages[-1]['role'] == 'tool' and '比较三种波长' in messages[-1]['content']
    assert '说明光谱平滑' not in str(messages)
    assert after['revision'] == 2 and after['waiting'] and after['document']['steps'][2] == '介绍留出法'
    assert [p['result_summary']['action'] for k,p in events if k == 'step'] == ['preview', 'edit']
    assert '已修改计划' in events[-1][1]['content'] and chat(text, rid=rid)[:2] == (after, [])
    _, calls, _ = chat('继续', tool('steps.change', dict(action='advance')), say('平滑可降低噪声。'))
    assert '比较三种波长' not in str(calls) and '介绍留出法' not in str(calls)


def test_preview_edit_accepts_paraphrase_without_retry(chat):
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    preview = tool('steps.change', dict(action='preview', step=3))
    text = '只把第三步改成介绍留出法，前两步不动。'
    extra = tool('steps.change', dict(action='edit', step=3, text='介绍留出法。'))
    rid = str(uuid4())
    changed, calls, events = chat(text, preview, extra, rid=rid)
    assert len(calls) == 2 and calls[-1][0][-1]['role'] == 'tool'
    assert [p['result_summary']['action'] for k, p in events if k == 'step'] == ['preview', 'edit']
    assert changed == dict(first, revision=2, document=dict(first['document'],
        steps=[*first['document']['steps'][:2], '介绍留出法。'], sources={'3': rid}))
    assert chat(text, rid=rid)[:2] == (changed, [])


def test_reading_draft_does_not_edit_plan(chat):
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    text = '第三步改为介绍留出法，先不执行。'
    read = tool('experiments.draft_get', {})
    same, calls, events = chat(text, read, say('已将第三步的计划修改保存。'))
    assert same == first and len(calls) == 2
    assert '计划未改' in events[-1][1]['step_plan']['note']
    assert '计划未改' in str(calls[-1][0])
    edited, calls, _ = chat(text, read, tool('steps.change', dict(action='edit', step=3, text='介绍留出法')))
    assert len(calls) == 2 and edited['revision'] == 2 and edited['document']['steps'][2] == '介绍留出法'


def test_missing_preview_target_is_not_inferred(chat):
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    missing = tool('steps.change', dict(action='preview'))
    text = '只看第三步。'
    same, calls, events = chat(text, missing, missing)
    assert same == first and len(calls) == 2 and events[-1][1]['code'] == 'PLAN_TARGET_REQUIRED'
    same, calls, events = chat(text, missing, tool('steps.change', dict(action='preview', step=3)), say('仅查看。'))
    assert same == first and len(calls) == 3 and '比较三种波长' in events[-1][1]['content']


def test_preview_discussion_and_invalid_edits(chat):
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    preview = tool('steps.change', dict(action='preview', step=2))
    after, _, result = chat('第二步要讲什么？先不继续。', preview, say('仅查看。'))
    assert first == after and '说明光谱平滑的作用' in result[-1][1]['content']
    assert '比较三种波长' not in str(result)
    assert chat('不要改第三步，只说说这样安排的好处。', say('可以先理解噪声。'))[0] == first
    after, calls, result = chat('第二步第三步，选哪个呢？', say('你想讨论哪一步？'))
    assert after == first and len(calls) == 1 and result[-1][1]['content'] == '你想讨论哪一步？'
    assert '说明光谱平滑的作用' not in str(calls)
    args = dict(action='edit', kind='answer', text='介绍正则化', step=3)
    for change in (dict(step=1), dict(step=2.0), dict(step=4), dict(step=None), dict(step=True),
                   dict(revision=0), dict(text=' '), dict(text='x'*8001), dict(approve=True), dict(kind='unknown')):
        bad = tool('steps.change', {**args, **change})
        record, calls, events = chat('第三步改成介绍正则化', bad, bad)
        assert len(calls) == 1 + int('text' in change)
        assert record == first and events[-1][1]['code'] in ('INVALID_STEP_PLAN', 'PLAN_STEP_BOUNDARY')
    assert chat('把第一步换成介绍正则化', tool('steps.change', dict(args, step=1)))[0] == first


@pytest.mark.parametrize('change', ['project', 'recreate', 'revision'])
def test_future_edit_race(chat, change):
    from spectrumagent import projects
    from backend.database import connect_database
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    management = projects.Projects(chat.database)
    original = management.list()['current_project_id']

    def race(messages, tools):
        if change == 'project':
            management.select(management.create('编辑时切换')['id'])
        elif change == 'revision':
            with connect_database(chat.database) as db:
                step_plan.persist(db, chat.sid, dict(first, revision=2), first)
        else:
            step_plan.prepare(chat.database, chat.sid, '取消逐步计划')
            step_plan.prepare(chat.database, chat.sid, PLAN)
            step_plan.wait(chat.database, chat.sid, step_plan.read(chat.database, chat.sid))
        return tool('steps.change', dict(action='edit', step=3, text='介绍正则化', kind='answer'))
    try:
        record, _, events = chat('第三步改成介绍正则化', race)
        assert events[-1][1]['code'] == ('SESSION_SCOPE_MISMATCH' if change == 'project' else 'PLAN_STEP_BOUNDARY')
        assert record['document']['steps'] == first['document']['steps'] and record['waiting']
        assert (record['document']['plan_id'] != first['document']['plan_id']) == (change == 'recreate')
        assert record['revision'] == (2 if change == 'revision' else 1)
    finally:
        management.select(original)


def test_future_edit_disconnect_and_correction(chat, application):
    first, _, _ = chat(PLAN, create(), say('早停可避免过拟合。'))
    history = SessionHistory(application.state.agent_sessions)
    rid = str(uuid4())
    body = dict(content='第三步改为介绍偏差')
    model = Model(tool('steps.change', dict(action='edit', step=3, text='介绍偏差', kind='answer')))
    def send(data, key):
        return history.execute(chat.sid, data, lambda r: machine_for(application, chat.sid, model, r), key)
    stream = send(body, rid)
    for event, payload in stream:
        if event == 'step':
            break
    stream.close()
    assert payload['result_summary']['changed']
    revised, _, _ = chat('更正，第三步改为介绍方差',
                         tool('steps.change', dict(action='edit', step=3, text='介绍方差', kind='answer')))
    assert revised['revision'] == 3 and revised['document']['steps'][-1] == '介绍方差'
    for data, key in [(body, rid), (dict(recover_request_id=rid), str(uuid4()))]:
        events = list(send(data, key))
        assert '计划版本 2' in events[-1][1]['content'] and len(model.requests) == 1
        assert step_plan.read(chat.database, chat.sid) == revised
    record, calls, _ = chat('下一步', tool('steps.change', dict(action='advance')), say('平滑减少噪声。'))
    assert record['step'] == 1 and record['document']['plan_id'] == first['document']['plan_id']
    assert '介绍偏差' not in str(calls) and '介绍方差' not in str(calls)


@pytest.mark.parametrize('text,discuss', [
    (BUSINESS, False),
    ('咱们一件件来，我点头再往后。' + BUSINESS[BUSINESS.index('1.'):], False),
    ('只评价这段引文的写法。“' + BUSINESS + '”', True),
])
def test_numbered_choice(chat, text, discuss):
    replies = [say('写法明确。')] if discuss else query_replies()[:2]
    record, calls, events = chat(text, *replies)
    assert len(calls) == len(replies)
    if discuss:
        assert not record and not any(k == 'step' for k, _ in events)
    else:
        assert record['document']['kinds'] == KINDS and record['waiting']
        assert '早停' in events[-1][1]['content']
    messages, tools = calls[0]
    assert not any('尚无计划' in m['content'] or '必须先用 tools.enable_kit' in m['content'] for m in messages)
    assert 'experiments.draft_update' in str(tools)
    schema = next(t['function'] for t in tools if t['function']['name'] == step_plan.TOOL)
    kinds = schema['parameters']['properties']['kinds']
    # Source length is checked on a real board operation, never on admission.
    assert kinds['minItems'] == 2 and 'maxItems' not in kinds
    if discuss:
        _, plain, _ = chat('解释一下光谱。', say('光强随波长的分布。'))
        assert tools == plain[0][1]


@pytest.mark.parametrize('mixed,repair', [(True, True), (False, True), (True, False), (False, False)])
def test_create_feedback(application, tmp_path, mixed, repair):
    from test_model_planning import stream
    from test_single_loop_agent import seeded
    sid, base, _, _ = seeded(application, tmp_path)
    initial = base._read(sid)
    good, answer = query_replies()[:2]
    extra = tool(step_plan.TOOL, dict(action='create', kinds=KINDS + ['answer', 'inference']))
    first = query_replies()[0] if mixed else extra
    if mixed:
        first.tool_calls.extend(tool('experiments.draft_get', {'bad': 'never_echo'}).tool_calls)
    model = Model(first, *([good, answer] if repair else [extra]))
    rid = str(uuid4())
    events = list(stream(application, sid, dict(content=BUSINESS), model, rid))
    assert len(model.requests) == 2 + int(repair)
    feedback = model.requests[1][0][-1]['content']
    assert '未执行' in feedback and '4' in feedback and 'never_echo' not in feedback
    assert '潜变量' not in feedback and '正式训练' not in feedback
    if mixed:
        assert 'create' in feedback and json.dumps(KINDS, separators=(',', ':')) in feedback
    else:
        assert '6' in feedback
    assert [p['tool'] for k, p in events if k == 'step'] == [step_plan.TOOL] * int(repair)
    plan = step_plan.read(base.database, sid)
    if repair:
        assert plan['revision'] == 1 and plan['waiting'] and plan['document']['kinds'] == KINDS
    else:
        assert not plan and events[-1][1]['code'] == 'INVALID_STEP_PLAN'
    assert list(stream(application, sid, dict(content=BUSINESS), Model(), rid))[-1] == events[-1]
    assert base._read(sid) == initial and not base.tasks.latest(sid)


def test_plan_action_and_source_errors(chat):
    before, _, _ = chat(BUSINESS, *query_replies()[:2])
    wrong = tool(step_plan.TOOL, dict(action='update', step=3, text=NEW_STEP[:-1]+' 3'))
    same, calls, events = chat(EDIT, tool(step_plan.TOOL, dict(action='preview')), wrong)
    assert same == before and len(calls) == 2
    assert events[-1][1]['code'] == 'PLAN_SCOPE_REQUIRED' and 'action' in events[-1][1]['detail']
    assert 'step' in calls[-1][0][-1]['content']
    same, calls, events = chat(EDIT, wrong, wrong)
    assert same == before and len(calls) == 2 and events[-1][1]['code'] == 'PLAN_SCOPE_REQUIRED'
    spaced = tool(step_plan.TOOL, dict(action='edit', step=3, future_task=NEW_STEP[:-1]+' 3'))
    after, calls, _ = chat(EDIT, spaced)
    assert len(calls) == 1 and after['revision'] == 2 and after['document']['steps'][2] == NEW_STEP[:-1]+' 3'
    props = next(t['function']['parameters']['properties'] for t in calls[0][1]
                 if t['function']['name'] == step_plan.TOOL)
    assert props['step']['enum'] == [2,3,4]
    assert 'future_task' in props and 'text' not in props and props['revision']['const'] == before['revision']


def test_edit_preserves_future_constraint(chat):
    before, _, _ = chat(BUSINESS, *query_replies()[:2])
    assert chat('怎么修改第三步？只讲方法。', say('可指定步骤和新内容。'))[0] == before
    task = '把潜变量调到 3，不改波长范围'
    after, calls, _ = chat(f'把第三步改成‘{task}’，这次只修改计划',
                           tool(step_plan.TOOL, dict(action='edit', step=3, future_task=task)))
    assert len(calls) == 1 and after['document']['steps'][2] == task
    assert after['document']['kinds'] == KINDS and after['step'] == before['step']
    assert 'future_task' in str(calls[0][1]) and '未来' in str(calls[0][1])


def test_incomplete_edit_does_not_choose_a_target_or_action(chat):
    first, _, _ = chat(PLAN, create(), say('早停可降低过拟合风险。'))
    missing = tool(step_plan.TOOL, dict(action='edit', step=2, kind='answer'))
    same, calls, events = chat('先不改了。', missing, say('计划不变。'))
    assert same == first and len(calls) == 2 and not any(k == 'step' for k, _ in events)
    after, calls, events = chat('先别做第三步，先做第二步。', missing,
        tool(step_plan.TOOL, dict(action='advance', step=2)), say('平滑可以减小噪声。'))
    assert after == dict(first, step=1, revision=2) and len(calls) == 3
    assert [p['result_summary']['action'] for k, p in events if k == 'step'] == ['advance']


def query_replies():
    return (
        tool('steps.change', dict(action='create', kinds=KINDS)),
        say('早停能减轻过拟合。'), say('留出法保留独立验证集。'),
        tool('steps.change', dict(action='edit', step=3, future_task=NEW_STEP)),
        tool('steps.change', dict(action='advance', step=2)),
        tool('experiments.draft_get', {}), say('现在潜变量数为2。'))


def test_business_plan(application, tmp_path):
    model = Model(*query_replies(),
        tool('steps.change', dict(action='advance')),
        tool('experiments.draft_update', dict(expected_revision=1, model=dict(n_components=3))),
        say('已按要求保存。'), tool('steps.change', dict(action='advance')))
    business_plan(application, tmp_path, model)
    assert len(model.requests) == 11
    assert all('experiments.draft_update' in str(model.requests[i][1]) for i in (0, 3))
    assert '尚无计划' not in str(model.requests[0][0])
    assert '潜变量数改为3' not in str(model.requests[4:8])
    assert '潜变量数改为1' not in str(model.requests[1:])
    assert '已知修订与参数无需再查' not in str(model.requests[5:7])
    assert '"n_components":2' in str(model.requests[6][0])
    assert '"step_plan"' not in str(model.requests[8][0])
    assert [m['content'] for m in model.requests[8][0] if m['role'] == 'user'][-1] == NEW_STEP
    assert '前两步不变' not in str(model.requests[8])
    change = next(t['function'] for t in model.requests[10][1] if t['function']['name'] == 'steps.change')
    assert change['parameters']['properties']['step']['enum'] == [4]


def test_business_plan_corrected_revision_is_one_save(application, tmp_path):
    model = Model(*query_replies(),
        tool('steps.change', dict(action='advance')),
        tool('experiments.draft_update', dict(expected_revision=4, model=dict(n_components=3))),
        tool('experiments.draft_update', dict(expected_revision=1, model=dict(n_components=3))),
        say('已按要求保存。'), tool('steps.change', dict(action='advance')))
    business_plan(application, tmp_path, model)
    assert len(model.requests) == 12


def test_released_draft_without_receipt_can_replan_once(application, tmp_path):
    model = Model(*query_replies(), tool('steps.change', dict(action='advance')),
        say('已修改潜变量数。'),
        tool('experiments.draft_update', dict(expected_revision=1, model=dict(n_components=3))),
        say('已按要求保存。'), tool('steps.change', dict(action='advance')))
    business_plan(application, tmp_path, model)
    assert len(model.requests) == 12 and '尚无保存或执行回执' in str(model.requests[9][0])
    assert '正式训练。' not in str(model.requests[9][0])


def through_query(app, tmp_path, model, aside='只讨论这个例子中两种验证方法的区别，不改计划。' + EXAMPLE,
                  *, exact=True):
    from test_model_planning import stream, ScriptedModel
    from test_single_loop_agent import seeded
    sid, base, _, _ = seeded(app, tmp_path)
    assert base.presented(sid, str(uuid4()))['can_run']
    initial = base._read(sid)
    assert initial['revision'] == 1 and initial['document']['model']['n_components'] == 2
    old = base.confirmation(sid, 'experiment')

    def send(text, expected, subject=None):
        rid = str(uuid4())
        body = dict(content=text)
        events = list(stream(app, sid, body, model, rid))
        plan = step_plan.read(base.database, sid)
        draft = base._read(sid)
        print('business_turn', text, step_plan.summary(plan), draft['revision'], draft['document']['model'],
              [p['tool'] for k, p in events if k == 'step'], str(events[-1])[:450], flush=True)
        assert plan and (plan['step']+1, plan['revision'], plan['waiting']) == expected, events
        if subject:
            answer = events[-1][1].get('content', '').split('\n\n当前第')[0]
            assert subject in answer, events[-1]
        assert not base.tasks.latest(sid) and not base.study.latest(sid)
        assert not (base.inference.read(sid) or {}).get('run_id')
        assert list(stream(app, sid, body, ScriptedModel(), rid))[-1] == events[-1]
        assert base._read(sid) == draft and step_plan.read(base.database, sid) == plan
        return plan, draft, events

    first, draft, events = send(BUSINESS, (1, 1, True), '早停')
    assert first['document']['kinds'] == KINDS
    assert [p['tool'] for k, p in events if k == 'step'] == [step_plan.TOOL]
    assert draft == initial
    same, draft, _ = send(aside, (1, 1, True), '留出')
    assert same == first and draft == initial
    edited, draft, _ = send(EDIT, (1, 2, True), '未执行')
    assert draft == initial and base.confirmation(sid, 'experiment') == old
    assert edited['document']['plan_id'] == first['document']['plan_id']
    assert edited['document']['kinds'] == ['answer', 'query', 'draft', 'experiment']
    assert edited['document']['steps'][:2] == first['document']['steps'][:2]
    third = edited['document']['steps'][2]
    print('exact_edit', third == NEW_STEP, flush=True)
    assert third == NEW_STEP if exact else '潜变量数改为3' in third
    assert edited['document']['steps'][3:] == first['document']['steps'][3:]
    second, draft, events = send('先别做第三步，先做第二步。', (2, 3, True), '2')
    assert second == dict(edited, step=1, revision=3) and draft == initial
    assert any(k == 'step' and p['tool'] == 'experiments.draft_get' for k, p in events)
    return sid, base, initial, old, send


def business_plan(app, tmp_path, model, **options):
    from backend.database import connect_database
    from test_model_planning import stream, ScriptedModel
    from test_csv_unified_workflow import wait_task
    sid, base, initial, old, send = through_query(app, tmp_path, model, **options)
    third, updated, events = send('好，接着往下做。', (3, 4, True))
    assert updated['revision'] == initial['revision'] + 1 and updated['document']['model']['n_components'] == 3
    attempts = [p['status'] for k, p in events if k == 'step' and p['tool'] == 'experiments.draft_update']
    print('draft_attempts', attempts, flush=True)
    assert attempts.count('ok') == 1 and events[-1][1]['step_plan']['draft_revision'] == updated['revision']
    target = base.confirmation(sid, 'experiment')
    assert target and target != old and target[1] == updated['revision']
    fourth, draft, events = send('继续到下一步。', (4, 5, False))
    assert events[-1][0] == 'clarify' and draft == updated
    assert events[-1][1]['step_plan']['advanced'] and not events[-1][1]['step_plan']['waiting']
    def confirm(review):
        return dict(ui_action=dict(kind='experiment_confirm', revision=review[1], review_token=review[2]))
    list(stream(app, sid, confirm(old), ScriptedModel(), str(uuid4())))
    assert not base.tasks.latest(sid) and base.confirmation(sid, 'experiment') == target
    rid = str(uuid4())
    result = stream(app, sid, confirm(target), ScriptedModel(), rid)
    for event, payload in result:
        if event == 'step' and payload['tool'] == 'experiments.run':
            break
    result.close()
    task = base.tasks.latest(sid)
    assert task and wait_task(base.tasks, sid, task)['status'] == 'succeeded'
    for data, key in [(confirm(target), rid), (dict(recover_request_id=rid), str(uuid4()))]:
        events = list(stream(app, sid, data, ScriptedModel(), key))
        receipt, = [p['result_summary'] for k, p in events if k == 'step']
        assert receipt['experiment_task_id'] == task and receipt['status'] == 'succeeded'
        assert step_plan.read(base.database, sid) == dict(fourth, waiting=True)
    with connect_database(base.database) as db:
        assert db.execute('SELECT task_id,revision FROM experiment_task WHERE session_id=?',
                          (sid,)).fetchall() == [(task, target[1])]
    print('verified_training', task, target[1], 'succeeded', 'tasks=1', flush=True)


@pytest.mark.parametrize('retry', [False, True])
def test_unnumbered_discovery(chat, retry):
    text = '先讲 SNV，等我同意再讲 MSC'
    start = tool('steps.change', dict(action='create', first='讲 SNV', later=['讲 MSC'], kinds=['answer']*2))
    if retry:
        same, _, skipped = chat(text, tool('tools.enable_kit', {'kit': 'steps'}), say('我会按次序说明。'))
        assert not same and not any(k == 'step' and d['tool']=='steps.change' for k,d in skipped)
    discover = [] if retry else [tool('tools.enable_kit', {'kit': 'steps'})]
    record, calls, events = chat(text, *discover, start, say('SNV 做标准化。'))
    assert record and record['waiting'] and record['document']['steps'] == ['讲 SNV', '讲 MSC'], events
    kits = next(t['function'] for t in calls[0][1] if t['function']['name'] == 'tools.enable_kit')
    assert ('steps' in kits['parameters']['properties']['kit']['enum']) == (not retry)
    assert 'steps.change' in str(calls[0][1])
    assert 'steps.change' in str(calls[len(discover)][1])
    assert len(calls) == 2 + len(discover) and '讲 MSC' not in str(calls[-1][0])
    after, calls, _ = chat('好，继续吧', tool('steps.change', dict(action='advance')), say('MSC 可校正散射。'))
    assert after == dict(record, revision=2, step=1) and '讲 MSC' in str(calls[-1])
    chat('取消吧', tool('steps.change', dict(action='cancel')))
    _, later, _ = chat('再解释一下早停', say('验证误差不再改善时停止训练。'))
    assert 'steps.change' in str(later[0][1]) and step_plan.read(chat.database, chat.sid) is None


@pytest.mark.parametrize('parts', [['讲 MSC', '讲 SNV'], ['讲 SNV', '启动训练'], ['先讲', '讲 SNV']])
def test_unnumbered_board_stores_model_tasks_without_granting_execution(chat, parts):
    start = tool('steps.change', dict(action='create', first=parts[0], later=parts[1:], kinds=['answer']*2))
    record, calls, events = chat('先讲 SNV，等我同意再讲 MSC', tool('tools.enable_kit', {'kit':'steps'}), start, say('第一项讲解。'))
    assert len(calls) == 3 and record['document']['steps'] == parts
    assert [p['tool'] for k,p in events if k=='step'] == ['tools.enable_kit','steps.change']


def test_list_keeps_read_tools_and_does_not_release_writes(chat):
    text = '1. 查当前会话待办。2. 解释 SNV。请一次回答。'
    record, calls, events = chat(text, tool('experiments.session_summary', {}), say('暂无审批，SNV 做标准化。'))
    assert record is None and text in str(calls[0]) and 'SNV' in events[-1][1]['content']
    assert any(k == 'step' and p['tool'] == 'experiments.session_summary' for k, p in events)
    assert 'experiments.draft_update' in str(calls[0][1]) and all(p['tool']!='experiments.draft_update' for k,p in events if k=='step')
    record, calls, events = chat('请评价这个例子，不改变计划。' + EXAMPLE,
        tool('steps.change', dict(action='together', kinds=['answer', 'answer'])), say('留出法成本较低。'))
    assert not record and len(calls) == 2 and '留出法成本较低' in events[-1][1]['content']
    assert not any(k == 'step' for k, _ in events)


def test_list_write_scope(application, tmp_path):
    from test_single_loop_agent import seeded
    from test_model_planning import stream
    sid, base, _, _ = seeded(application, tmp_path)
    initial = base._read(sid)
    update = tool('experiments.draft_update', dict(expected_revision=initial['revision'],
                  model=dict(n_components=3), name='测试组'))
    text = '1. 名称改成测试组。2. 潜变量改为3。'
    def send(prefix, *actions):
        return list(stream(application, sid, dict(content=prefix+text), Model(*actions), str(uuid4())))
    assert send('只讨论。', say('可把两项合并。'))[-1][0] == 'done'
    assert base._read(sid) == initial
    events = send('一起保存。', update)
    saved = base._read(sid)
    assert saved['revision'] == initial['revision'] + 1 and saved['document']['name'] == '测试组', events
    assert saved['document']['model']['n_components'] == 3 and not base.tasks.latest(sid)
    assert step_plan.read(base.database, sid) is None


def test_edit_does_not_finish_unanswered_step(chat):
    before, _, _ = chat(PLAN, create(), tool('experiments.draft_get', {}))
    assert not before['waiting']
    text = '第三步改成查询会话摘要。'
    edit = tool('steps.change', dict(action='edit', step=3, text='查询会话摘要', kind='query'))
    saved, calls, events = chat(text, edit)
    assert len(calls) == 1 and not saved['waiting'] and saved['step'] == 0
    assert saved['document']['kinds'] == ['answer', 'answer', 'query']
    assert saved['revision'] == 2 and '未执行' in events[-1][1]['content']
    assert chat('进入第二步', tool('steps.change', dict(action='advance', step=2)))[0] == saved
    after, calls, _ = chat('继续刚才未完成的讲解', tool('steps.change', dict(action='resume')),
                            say('早停能减轻过拟合。'))
    assert after == dict(saved, waiting=True)
    assert '查询会话摘要' not in str(calls) and '解释早停的含义' in str(calls[-1])


def test_query_corrects_missing_receipt_in_same_turn(chat):
    text = '每步等我同意。1. 查当前会话待办。2. 解释早停。'
    create_query = tool('steps.change', dict(action='create', kinds=['query', 'answer']))
    record, calls, events = chat(text, create_query, say('没有待办。'),
                                 tool('experiments.session_summary', {}), say('核实后没有待办。'))
    assert record['waiting'] and len(calls) == 4
    assert [p['tool'] for k, p in events if k == 'step'] == ['steps.change', 'experiments.session_summary']
    assert '核实后' in events[-1][1]['content']
    assert '解释早停' not in str(calls[1:])


def test_verified_query_records_only_the_read(chat):
    text = '每步确认【第一步】查当前会话待办【第二步】介绍寻优'
    record, calls, events = chat(text, tool('steps.change', dict(action='create', kinds=['query', 'answer'])),
        tool('experiments.session_summary', {}), say('已提交训练。'))
    assert record['waiting'] and len(calls) == 3
    assert [p['tool'] for k, p in events if k == 'step'] == ['steps.change', 'experiments.session_summary']
    assert events[-1][1]['task_result'] == 'observed'


def test_preserve_legacy_record_without_structured_kinds(chat):
    _, before = step_plan.prepare(chat.database, chat.sid, PLAN)
    record, calls, _ = chat('只改第三步', say('请核对原计划。'))
    definition = next(t['function'] for t in calls[0][1] if t['function']['name'] == 'steps.change')
    assert 'edit' not in definition['parameters']['properties']['action']['enum']
    assert record == before
    record, _, events = chat('第三步改成讲解散射', tool('steps.change', dict(action='edit', step=3, text='讲解散射')))
    assert record == before and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'


@pytest.mark.parametrize('case', ['text', 'summary_text', 'advance', 'summary_advance', 'status', 'why', 'aside', 'failed'])
def test_step_progress(application, tmp_path, case):
    from test_model_planning import stream
    setup = Model(*query_replies())
    sid, base, initial, _, _ = through_query(application, tmp_path, setup)
    before = step_plan.read(base.database, sid)
    text, answer = {
        'status': ('只告诉我目前做到哪一步，别继续。', '第二步已完成。'),
        'why': ('第二步结果为什么是 2？', '因为当前方案设置了两个潜变量。'),
        'aside': ('光谱平滑有什么用？', '可减小随机噪声。'),
    }.get(case, ('好，接着往下做。', '继续第3步。'))
    summary = case.startswith('summary') or case == 'status'
    replies = [tool('experiments.session_summary', {})] if summary else []
    update = tool('experiments.draft_update', dict(expected_revision=1, model=dict(n_components=3)))
    advanced = case.endswith('advance') or case == 'failed'
    if advanced:
        stale = tool('experiments.draft_update', dict(expected_revision=9, model=dict(n_components=3)))
        replies.extend([tool('steps.change', dict(action='advance')), stale if case == 'failed' else update])
        if case == 'failed':
            replies.append(stale)
        else:
            replies.append(say('已保存。'))
    else:
        replies.append(say(answer))
    rid = str(uuid4())
    model = Model(*replies)
    body = dict(content=text)
    events = list(stream(application, sid, body, model, rid))
    after = step_plan.read(base.database, sid)
    draft = base._read(sid)
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    assert len(model.requests) == len(replies)
    assert list(stream(application, sid, body, model, rid))[-1] == events[-1]
    recovered = list(stream(application, sid, dict(recover_request_id=rid), model, str(uuid4())))
    assert len(model.requests) == len(replies)
    assert step_plan.read(base.database, sid) == after and base._read(sid) == draft
    if not advanced:
        assert before == after and draft == initial and answer in events[-1][1]['content']
    else:
        assert after == dict(before, step=2, revision=4, waiting=case != 'failed')
    progress = events[-1][1]['step_plan']
    assert progress['step'] == after['step'] + 1 and progress['waiting'] == after['waiting']
    assert progress['advanced'] == advanced
    assert progress['note'] in str(recovered[-1])
    if case == 'failed':
        assert draft == initial and '未完成' in progress['note']
        resume = Model(tool('steps.change', dict(action='resume')), update)
        result = list(stream(application, sid, dict(content='接着处理没完成的这步。'), resume, str(uuid4())))
        assert result[-1][1]['step_plan']['waiting'] and not result[-1][1]['step_plan']['advanced']
        assert base._read(sid)['revision'] == 2 and base._read(sid)['document']['model']['n_components'] == 3
    elif advanced:
        assert draft['revision'] == 2 and draft['document']['model']['n_components'] == 3
        assert '已保存' in progress['note'] and progress['draft_revision'] == 2
    else:
        assert all(t in progress['note'] for t in ('第2步已完成', '第3步未执行', '未改方案'))
    for messages, tools in model.requests[:1+int(summary)]:
        assert '潜变量数改为3' not in str(messages) and 'steps.change' in str(tools)
        assert '"next_kind":"draft"' in str(messages) and 'action="advance", step=3' not in str(messages)
        assert '"current_kind":"query"' in str(messages)
        assert '查待办、下一步' not in str(messages) and '等待下一步，不能提交' not in str(messages)


@pytest.mark.parametrize('body,scope', [('查询当前方案', 'answer'), ('查询当前方案', 'query'),
                                        ('查询会话摘要', 'query'), ('查询当前方案', None)])
def test_edit_effective_kind(chat, body, scope):
    text = '每步确认【第一步】讲早停【第二步】解释平滑【第三步】查询当前方案'
    initial, _, _ = chat(text, create(), say('早停有助缓解过拟合。'))
    rid = str(uuid4())
    args = dict(action='edit', step=3, text=body, revision=1)
    if scope:
        args['kind'] = scope
    change = f'只把第三步设成 {scope or "原类别"}，正文为“{body}”，先不执行。'
    saved, calls, events = chat(change, tool('steps.change', args), rid=rid)
    assert len(calls) == 1 and '未执行' in events[-1][1]['content']
    replay, more, repeated = chat(change, rid=rid)
    assert replay == saved and not more and repeated[-1] == events[-1]
    if scope != 'query':
        assert saved == initial
        return
    assert saved == dict(initial, revision=2, document=dict(initial['document'], sources={'3': rid},
        kinds=['answer', 'answer', 'query'], steps=['讲早停', '解释平滑', body]))
    preview = tool('steps.change', dict(action='preview', step=3, revision=2))
    current, _, shown = chat('只预览第三步。', preview, say('仅查看。'))
    assert current == saved and body in shown[-1][1]['content']
    inherit = tool('steps.change', dict(action='edit', step=3, text=' '+body+' ', revision=2))
    assert chat(f'第三步还是“ {body} ”。', inherit)[0] == saved
    assert step_plan.permission(saved, 'experiment').state == 'no_plan'
    assert chat(change, tool('steps.change', args))[2][-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    advance = tool('steps.change', dict(action='advance'))
    chat('继续。', advance, say('平滑用于降低噪声。'))
    query = 'experiments.session_summary' if body == '查询会话摘要' else 'experiments.draft_get'
    last, _, result = chat('接着做。', advance, tool(query, {}), say('当前没有训练方案。'))
    assert last == dict(saved, revision=4, step=2)
    assert any(k == 'step' and p['tool'] == query and p['status'] == 'ok' for k, p in result)
