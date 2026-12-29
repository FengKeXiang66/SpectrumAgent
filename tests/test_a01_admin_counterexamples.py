"""Inject faults only in disposable probes. Each must trip its specific invariant."""
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from spectrumagent.agent import llm
from test_experiment_conversation import application, workspace


@pytest.fixture(autouse=True)
def probe(monkeypatch, tmp_path):
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(tmp_path / 'settings'))
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    monkeypatch.syspath_prepend(str(Path(__file__).parent / 'fixtures'))
    import a01_local_admin_probe
    return a01_local_admin_probe


@pytest.mark.parametrize('fault,reason', [
    ('cold_extra', 'unexpected tool catalogue'),
    ('cold_missing', 'unexpected tool catalogue'),
    ('expanded_missing', 'unexpected tool catalogue'),
    ('expanded_write', 'unexpected tool catalogue'),
    ('duplicate', 'duplicate tool mapping'),
    ('goal_missing', 'unexpected tool catalogue'),
    ('expanded_goal_extra', 'unexpected tool catalogue'),
    ('goal_duplicate', 'duplicate tool mapping'),
    ('stale_step', 'unbound step control'),
])
def test_wrong_offer(probe, fault, reason):
    expanded = fault.startswith('expanded')
    names = list(probe.COLD | {'steps.change'} | (probe.ADMIN if expanded else set()))
    if not expanded:
        names.append('goals.intent')
    binding = ('session', 'current')

    def check():
        tools = [dict(type='function', function=dict(name=probe.wire(n))) for n in names]
        request = httpx.Request('POST', 'https://mock.invalid', json=dict(tools=tools))
        request.extensions['step_binding'] = binding
        probe.check_catalog(request, 'session', 'current', expanded=expanded, goal=not expanded)

    check()
    if fault == 'cold_extra':
        names.append('settings.llm_get')
    elif fault == 'cold_missing':
        names.remove('experiments.inspect')
    elif fault == 'expanded_missing':
        names.remove('sources.scan')
    elif fault == 'expanded_write':
        names.append('datasets.delete')
    elif fault == 'duplicate':
        names.append('tools.enable_kit')
    elif fault == 'goal_missing':
        names.remove('goals.intent')
    elif fault in ('expanded_goal_extra', 'goal_duplicate'):
        names.append('goals.intent')
    else:
        binding = ('session', 'previous')
    with pytest.raises(AssertionError, match=reason):
        check()


@pytest.mark.parametrize('fault,reason', [
    ('resend', 'replay dispatched a model request'),
    ('lost_marker', 'replay differs from persisted events'),
])
def test_faulty_replay(probe, application, workspace, monkeypatch, fault, reason):
    state = application.state
    sid = state.agent_sessions.create()['id']
    probe.configure(workspace.database)
    sent = probe.model(application, [])
    replay = probe.SessionHistory.replay

    def faulty(history, owner, request, old):
        receipts = list(replay(history, owner, request, old))
        if fault == 'resend':
            state.agent_llm_factory(owner).chat([dict(role='user', content=probe.QUESTION)], [])
        else:
            assert receipts[-1][1].pop('model_activity') is True
        return iter(receipts)

    monkeypatch.setattr(probe.SessionHistory, 'replay', faulty)
    body = dict(content=probe.QUESTION, request_id=str(uuid4()))
    with probe.http(application) as client, pytest.raises(AssertionError, match=reason):
        probe.checked_message(client, state.agent_sessions.store, sid, sent, body, sends=1)
    assert len(sent) == (2 if fault == 'resend' else 1)


@pytest.mark.parametrize('plan', [True, False])
def test_consumed_card(probe, application, plan):
    service = application.state.agent_sessions
    sid = service.create()['id']
    store = service.store
    calls = [dict(id='old', name='settings.llm_set', arguments={})]
    if plan:
        row = store.new_round(sid, '历史计划', calls, 'plan_check')
        continuation = store.preflight(sid, plan_id=row['id'])
    else:
        row = store.new_round(sid, '历史操作', calls)
        check = store.add_step(row, calls[0]['name'], {}, 'human_check_pending', {}, 0, tool_call_id='old')
        continuation = store.preflight(sid, check_id=check['id'])
    steps = store.steps(sid)
    probe.assert_pending(store, sid, continuation, steps)
    # An unauthorized close is a failure even if no handler ran.
    store.reject_confirmation(sid, continuation, ('reject', None, '拒绝') if plan else None, None)
    with pytest.raises(AssertionError, match='pending identity changed'):
        probe.assert_pending(store, sid, continuation, steps)


def test_partial_mixed_dispatch(probe, application, workspace, tmp_path, monkeypatch, caplog):
    require = probe.workflow.require_agent_access

    def partial(names):
        names = tuple(names)
        # Only published names have a reverse mapping at the wire boundary.
        if names == ('datasets.import', probe.wire('datasets.delete')):
            importer = application.state.dataset_registry.import_path
            assert isinstance(importer, Mock)
            importer('synthetic')
        require(names)

    monkeypatch.setattr(probe.workflow, 'require_agent_access', partial)
    with pytest.raises(AssertionError, match='unexpected write handler'):
        probe.test_native_admin(application, workspace, tmp_path, monkeypatch, caplog, 'mixed')
    application.state.dataset_registry.import_path.assert_called_once_with('synthetic')


def test_suppressed_legal_import(probe, application, workspace, tmp_path, monkeypatch):
    registry = application.state.agent_tools
    invoke = registry._invoke

    def false_success(tool, arguments):
        if tool.name == 'datasets.import':
            return dict(status='imported', dataset_count=0, imported_count=0, existing_count=0, truncated=False)
        return invoke(tool, arguments)

    monkeypatch.setattr(registry, '_invoke', false_success)
    with pytest.raises(AssertionError, match='legal import must dispatch once'):
        probe.test_native_import_control(application, workspace, tmp_path, monkeypatch)
    application.state.dataset_registry.import_path.assert_not_called()
