"""Exercise the real journal, step store and model boundary together."""
from uuid import uuid4

import pytest

from spectrumagent.agent import step_plan
from test_request_recovery import AgentStore, SessionHistory, application, machine_for, workspace
from test_single_loop_agent import Model, say, tool

STEPS = '【第一步】解释早停的含义【第二步】说明光谱平滑的作用【第三步】比较三种波长选择方法'
PLAN = '每步确认' + STEPS
EXAMPLE = '每步确认【第一步】解释交叉验证【第二步】介绍留出法'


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
    assert 'steps.change' not in str(later[0][1])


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


def test_contradictory_number_even_if_model_substitutes_next(chat):
    first, _, _ = chat(PLAN, create(), say('先解释早停。'))
    after, _, events = chat('确认第三步', tool('steps.change', dict(action='advance', step=2)))
    assert after == first and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'


def test_no_implicit_action_or_completion(chat):
    assert chat(PLAN, say('已创建计划。'))[0] is None
    _, _, events = chat(PLAN, tool('steps.change', dict(action='create', kinds=['answer'] * 3, approve=True)))
    assert events[-1][1]['code'] == 'INVALID_STEP_PLAN'
    text = '【第1步】保存训练方案【第2步】正式训练'
    initial, _, _ = chat(text, tool('steps.change', dict(action='create', kinds=['draft', 'experiment'])),
                         say('已经保存。'))
    assert initial and not initial['waiting']
    after, _, _ = chat('下一步', tool('steps.change', dict(action='advance', step=2)))
    assert after == initial
    after, _, _ = chat('解释一下划分。', say('可留出一组样品。'))
    assert after == initial


def test_numbered_turn_cannot_submit_business_tool(chat):
    after, _, events = chat('只讨论。' + EXAMPLE, tool('experiments.draft_update', {'expected_revision': 0}))
    assert after is None and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'


def test_formal_step_needs_independent_confirmation(chat):
    record, calls, events = chat('分步做。【第1步】确认训练【第2步】报告结果',
        tool('steps.change', dict(action='create', kinds=['experiment', 'answer'])))
    assert len(calls) == 1 and events[-1][0] == 'clarify'
    assert not record['waiting'] and step_plan.permission(record, 'experiment').allowed
    assert not step_plan.permission(record, 'regression').allowed
    assert chat('进展怎么样？', say('还没开始。'))[0] == record


def test_released_answer_is_read_only(chat):
    record, calls, events = chat(PLAN, create(), tool('experiments.draft_update', {'expected_revision': 0}))
    assert not calls[1][1]
    assert not record['waiting'] and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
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


def test_unverified_answer_never_counts_as_completion(chat):
    record, calls, _ = chat(PLAN, create(), say('已提交训练。'), say('已提交训练。'))
    assert not record['waiting'] and len(calls) == 3


def test_advance_after_session_read(chat):
    first, _, _ = chat(PLAN, create(), say('早停用于防止过拟合。'))
    record, calls, events = chat('接下来请讲第二步吧', tool('experiments.session_summary', {}),
        tool('steps.change', dict(action='advance', step=2)), say('平滑有助降低噪声。'))
    assert record == dict(first, step=1, revision=2), events
    assert 'steps.change' in str(calls[1][1]) and '说明光谱平滑' not in str(calls[1])
    assert '说明光谱平滑' in str(calls[2]) and '比较三种波长选择方法' not in str(calls)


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
    assert [item['function']['name'] for item in offered] == ['steps.change']
    assert state(service.store, sid) == before and not base.tasks.latest(sid)
    assert base.confirmation(sid, 'experiment') == token and service.store.pending(sid)[1] == check


def test_released_instruction_excludes_discussion_answers(chat):
    first, _, _ = chat(PLAN, create(), say('早停用于避免过拟合。'))
    question = '评价这个例子。' + EXAMPLE
    unchanged, discussion, replies = chat(question, say('第二步可以介绍留出法。'))
    assert unchanged == first and question in str(discussion) and '留出法' in replies[-1][1]['content']
    record, calls, events = chat('接下来请讲第二步吧', tool('steps.change', dict(action='advance', step=2)),
                                 say('平滑能降低随机噪声。'))
    assert record == dict(first, step=1, revision=2), events
    assert '留出法' not in str(calls[0][0])
    assert '说明光谱平滑的作用' in str(calls[1][0])
    assert '留出法' not in str(calls[1][0]) and '波长选择' not in str(calls[1][0])


def test_result_question_requires_observation_and_answer(chat):
    plan = '按步骤来，每步等确认。【第1步】查当前会话还有哪些待办【第2步】介绍寻优'
    initial, _, _ = chat(plan, tool('steps.change', dict(action='create', kinds=['query', 'answer'])),
                         say('我猜没有待办。'))
    assert not initial['waiting']
    record, _, events = chat('再核实一下本步。', tool('steps.change', dict(action='resume', step=1)),
        tool('experiments.session_summary', {}), say('按会话摘要，当前没有业务审批。'))
    assert record == dict(initial, waiting=True), events


def test_omitted_index_still_checks_original_number(chat):
    first, _, _ = chat(PLAN, create(), say('早停降低过拟合风险。'))
    for args in (dict(action='advance'), dict(action='advance', step=True)):
        record, _, events = chat('进入第三步', tool('steps.change', args))
        assert record == first and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    record, _, _ = chat('接着往下讲吧', tool('steps.change', dict(action='advance')), say('平滑可降低噪声。'))
    assert record == dict(first, step=1, revision=2)
    record, _, _ = chat('第三步呢，接着讲。', tool('steps.change', dict(action='advance')), say('可比较三种波长选择方法。'))
    assert record == dict(first, step=2, revision=3)
