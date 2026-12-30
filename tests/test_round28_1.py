"""Goal ordering at the actual workflow and HTTP boundaries, using synthetic sessions."""
import json
from pathlib import Path

import pytest

from spectrumagent.agent import goals, llm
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
    env.change(SECOND)
    assert env.p()['goal_version'] == 2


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
        from spectrumagent.agent import conversation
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


@pytest.fixture
def wire_probe(env, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / 'fixtures'))
    import a01_local_admin_probe as probe
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(tmp_path / 'cfg'))
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    monkeypatch.setattr(env.app.state, 'agent_llm_factory', None, raising=False)
    probe.configure(env.db)
    return probe


def test_wire_planning(env, wire_probe):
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
    probe.check_catalog(sent[0], env.sid, rid, expanded=False, goal=True, preview=True)
    assert not ScopedToolRegistry(env.registry, env.h.service, env.sid).allowed(goals.TOOL)
