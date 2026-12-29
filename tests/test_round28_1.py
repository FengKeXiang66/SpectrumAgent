"""Goal ordering at the actual workflow and HTTP boundaries, using synthetic sessions."""
import json
import sqlite3
from pathlib import Path

import pytest

from backend.database import connect_database
from spectrumagent.agent import conversation, goals, instructions, llm, session_migrations
from spectrumagent.agent.execution import RequestControl
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.agent.state import AgentStore, StateMachine
from test_model_planning import ScriptedModel, end, owner, run, stream, tool
from test_round28 import application, env, uid


FIRST = '只做分类比较，先保留 SVM'
SECOND = '停止 SVM，只保留 LDA'
CURRENT = '继续核对'


def users(messages):
    return [m['content'] for m in messages if m['role'] == 'user']


def register(env):
    model = ScriptedModel(tool(goals.TOOL, dict(intent='revise')))
    run(env.app, env.sid, FIRST, model)
    assert env.p()['goal_version'] == 1
    assert instructions.accept(env.h, env.sid, env.p(SECOND)) == ('effective', False)


def assert_order(messages, current):
    texts = users(messages)
    assert FIRST in texts and SECOND in texts
    assert not any(FIRST in text for text in texts[texts.index(SECOND) + 1:]), texts
    assert texts[-3:] == [FIRST, SECOND, current]
    assert not any(FIRST in str(m.get('content')) or SECOND in str(m.get('content'))
                   for m in messages if m['role'] == 'system')


def test_goal_order_and_tool_feedback(env):
    register(env)
    latest = ScriptedModel(tool('workspace.current', {}), end())
    assert run(env.app, env.sid, CURRENT, latest)[-1][0] == 'done'
    assert env.p()['goal_version'] == 2 and len(latest.requests) == 2
    for messages, _ in latest.requests:
        assert_order(messages, CURRENT)
    messages = latest.requests[1][0]
    current = messages.index(dict(role='user', content=CURRENT))
    call, result = messages[current + 1:current + 3]
    assert (call['role'], result['role']) == ('assistant', 'tool')
    assert call['tool_calls'][0]['function']['name'] == 'workspace.current'
    assert call['tool_calls'][0]['id'] == result['tool_call_id']
    assert goals.TOOL not in {t['function']['name'] for t in latest.requests[1][1]}


def live(env, text):
    rid, _ = env.h.start(env.sid, dict(content=text))
    env.h.append(env.sid, 'user', dict(content=text), rid, rid + ':input')
    return rid


def test_recovery_without_new_input_and_bounded_history(env):
    register(env)
    root = live(env, FIRST)
    env.h.finish(env.sid, root, 'interrupted', False)
    rid, _ = env.h.start(env.sid, dict(recover_request_id=root))
    try:
        history = conversation.journal_messages(env.db, env.sid, rid, budget=32)
        assert history and '超出上下文预算' in history[0]['content']
        model = ScriptedModel(end())
        machine = StateMachine(AgentStore(env.db), env.sid, model, env.registry)
        machine.control = RequestControl(rid)
        machine.control.goal = goals.load(env.db, env.sid, rid)
        # No live input. A replayed source cannot outrank the bound goal.
        list(machine._chat([*history, dict(role='user', content=FIRST)], []))
        assert users(model.requests[0][0]) == [FIRST, FIRST, SECOND]
    finally:
        env.h.finish(env.sid, rid, 'completed', True)


def test_upgrade_does_not_guess_old_source():
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TABLE agent_session(id TEXT PRIMARY KEY, created_at TEXT)')
        db.execute('CREATE TABLE agent_instruction(seq INTEGER PRIMARY KEY, session_id TEXT, status TEXT)')
        db.execute("INSERT INTO agent_instruction VALUES(1,'old','processed')")
        session_migrations.migrate(db)
        session_migrations.migrate(db)
        assert db.execute('SELECT status,active_request FROM agent_instruction').fetchall() == [('processed', None)]
    finally:
        db.close()


def test_long_background_is_bounded_and_marked():
    text = 'a' * 2048
    short = goals.background(text)
    long = goals.background(text + 'b')
    assert users(short) == users(long) == [text]
    assert long[0]['role'] == 'system' and '仅展示开头' in long[0]['content']
    assert '仅展示开头' not in short[0]['content']


def test_first_interruption_with_bound_task(env):
    rid = live(env, FIRST)
    with connect_database(env.db) as db:
        goals.enqueue(db, uid(), 'experiment', goals.load(env.db, env.sid, rid))
    data = env.p(SECOND, 'message')
    assert instructions.accept(env.h, env.sid, data) == ('accepted', True)
    # The original reply can lose its lease before the queue consumer starts.
    env.h.finish(env.sid, rid, 'interrupted', False)
    model = ScriptedModel(tool(goals.TOOL, dict(intent='revise')))
    instructions.drain(env.h, env.sid, lambda _: model, lambda: env.registry)
    state = instructions.describe(env.h, env.sid)
    assert state['goal_version'] == 1
    assert (state['objective'], state['constraints']) == (FIRST, [SECOND])
    assert users(model.requests[0][0]) == [FIRST, SECOND]
    assert instructions.accept(env.h, env.sid, data) == ('effective', False)
    with connect_database(env.db) as db:
        assert users(goals.context(db, env.sid)) == [FIRST, SECOND]
        assert goals.latest(db, env.sid)[2]['authorization_ref'] is None


def test_first_interruption_unconfirmed_source(env):
    run(env.app, env.sid, 'SG 平滑做什么', ScriptedModel(end()))
    rid = live(env, FIRST)
    try:
        assert instructions.accept(env.h, env.sid, env.p(SECOND)) == ('effective', False)
    finally:
        env.h.finish(env.sid, rid, 'interrupted', False)
    with connect_database(env.db) as db:
        messages = goals.context(db, env.sid)
        assert users(messages) == [FIRST, SECOND]
        assert 'SG 平滑做什么' not in str(messages)
        assert goals.latest(db, env.sid)[2]['objective'] != FIRST
        assert FIRST not in str(goals.latest(db, env.sid)[2])


@pytest.mark.parametrize('stopped', [False, True])
def test_first_interruption_draft_scope_and_redaction(env, stopped):
    rid = live(env, FIRST + ' "E:\\private\\example.csv"')
    try:
        with connect_database(env.db) as db:
            db.execute("UPDATE agent_request_progress SET phase='draft',revision=1,stopped=? "
                       "WHERE session_id=? AND request_id=?", (stopped, env.sid, rid))
        assert instructions.accept(env.h, env.sid, env.p(SECOND)) == ('effective', False)
        with connect_database(env.db) as db:
            messages = goals.context(db, env.sid)
            assert 'example.csv' not in str(messages) and 'private' not in str(messages)
            assert (FIRST in str(messages)) == (not stopped)
            assert users(messages)[-1] == SECOND
            assert goals.latest(db, env.sid)[2]['constraints'] == ([] if stopped else [SECOND])
    finally:
        env.h.finish(env.sid, rid, 'interrupted', False)


def test_drain_stale_lease_and_revisions(env):
    run(env.app, env.sid, FIRST, ScriptedModel(tool(goals.TOOL, dict(intent='revise'))))
    rid = live(env, FIRST)
    try:
        assert instructions.accept(env.h, env.sid, env.p(SECOND)) == ('effective', False)
        third = '暂缓分类，先解释指标'
        for text in (third, 'SG 平滑做什么'):
            assert instructions.accept(env.h, env.sid, env.p(text, 'message')) == ('accepted', True)
        model = ScriptedModel(tool(goals.TOOL, dict(intent='revise')), end())
        instructions.drain(env.h, env.sid, lambda _: model, lambda: env.registry)
        assert env.p()['goal_version'] == 3
        assert users(model.requests[0][0]) == [FIRST, SECOND, third]
        assert users(model.requests[1][0]) == [FIRST, SECOND, third, 'SG 平滑做什么']
    finally:
        env.h.finish(env.sid, rid, 'interrupted', False)
    next_model = ScriptedModel(tool(goals.TOOL, dict(intent='revise')))
    run(env.app, env.sid, '改用 QDA', next_model)
    assert users(next_model.requests[0][0])[-4:] == [FIRST, SECOND, third, '改用 QDA']
    assert env.p()['goal_version'] == 4
    assert instructions.describe(env.h, env.sid)['constraints'] == [SECOND, third, '改用 QDA']


@pytest.fixture
def wire_probe(env, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / 'fixtures'))
    import a01_local_admin_probe as probe
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(tmp_path / 'cfg'))
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    monkeypatch.setattr(env.app.state, 'agent_llm_factory', None, raising=False)
    probe.configure(env.db)
    return probe


def test_wire_planning_and_interruption(env, wire_probe):
    probe = wire_probe
    register(env)
    rid = uid()
    sent = probe.model(env.app, [])
    factory = env.app.state.agent_llm_factory
    events = list(stream(env.app, env.sid, dict(content=CURRENT), factory(env.sid), rid, reply_stream=True))
    assert events[-1][0] == 'done' and len(sent) == 1
    body = json.loads(sent[0].content)
    assert body['stream']
    assert_order(body['messages'], CURRENT)
    assert instructions.accept(env.h, env.sid, env.p('SG 平滑做什么', 'message')) == ('accepted', True)
    instructions.drain(env.h, env.sid, factory, lambda: env.registry)
    assert len(sent) == 2 and env.p()['goal_version'] == 2
    assert_order(json.loads(sent[1].content)['messages'], 'SG 平滑做什么')
    probe.check_catalog(sent[0], env.sid, rid, expanded=False, goal=True, preview=True)
    probe.check_catalog(sent[1], env.sid, None, expanded=False, goal=True, interrupt=True)
    assert not ScopedToolRegistry(env.registry, env.h.service, env.sid).allowed(goals.TOOL)
