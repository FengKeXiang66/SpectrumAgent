"""Bounded correction through the journaled model loop."""
import json
from types import SimpleNamespace

import pytest

from spectrumagent.agent import workbench_turn
from spectrumagent.agent.automatic_dialogue import PlanIntent, resolve_root
from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error
from test_model_planning import application, workspace, owner, run, steps, tool, enable_kit, ScriptedModel, end


@pytest.mark.parametrize('code,action', [
    ('OPERATION_NOT_AUTHORIZED', 'check_scope'), ('EXPERIMENT_SOURCE_INVALID', 'check_sources'),
    ('TASK_TARGET_REQUIRED', 'clarify_scope'), ('REQUEST_INTERRUPTED', 'stop'),
    ('AGENT_BUDGET_EXCEEDED', 'stop'), ('WRITE_RESULT_UNKNOWN', 'reconcile'),
    ('AUTO_COMPLEX', 'preview_failed'),
])
def test_terminal_diagnostics(code, action):
    result = safe_error(DataError(code, r'Traceback D:\private\x.csv'))
    assert result['retryable'] is False and result['next_action'] == action
    assert not any(s in str(result) for s in ('Traceback', 'private'))


def test_complex_count_and_source_failure_are_sanitized():
    from spectrumagent.agent.conversation import model_tool_content
    from spectrumagent.agent.single_loop import SingleLoop
    raw = json.dumps(dict(auto_complex_count=2, failed=2, detail='private_marker'))
    view = json.loads(model_tool_content('annotations.observe', raw))
    assert view['issue_code'] == 'AUTO_COMPLEX' and view['auto_complex_count'] == 2
    assert 'private_marker' not in str(view)
    error = DataError('TOOL_ARGS_INVALID', '输入引用不属于当前来源 private_marker')
    assert 'private_marker' not in SingleLoop.correction_hint(error)


@pytest.mark.parametrize('result', [dict(empty=True), dict(clarification='同名')])
def test_unresolved_scope_is_not_selection(result):
    args = dict(scope='project', directory='one')
    name = 'annotations.status_batch'
    assert workbench_turn.scope_feedback(dict(name=name, arguments=args), result, None)['next_action'] == 'clarify_scope'
    for change, allowed in [({'page': 2}, True), ({'select':'all'}, False), ({'directory':'two'}, False)]:
        assert workbench_turn.same_scope(args, tool(name, dict(args, **change)).tool_calls) is allowed


def test_failed_only_preview_root(monkeypatch):
    from spectrumagent.agent import automatic_dialogue as auto
    turn = SimpleNamespace(service=None, sid='s', selections=SimpleNamespace(freeze=lambda *a, **kw: 'frozen'),
                           memory={}, text='重试失败图片', machine=SimpleNamespace(tools=SimpleNamespace(work=False)),
                           check=lambda: None)
    items = [dict(cube_id=str(i), status=s) for i, s in enumerate(('failed','ready','no_candidates'))]
    monkeypatch.setattr(auto, 'owned_job', lambda _: dict(status='completed', items=items))
    monkeypatch.setattr(auto, 'read_rows', lambda *a, requested, **kw: ('origin', requested))
    args = PlanIntent(operation='start', scope='failed', method='screen', minimum=32, polarity='dark')
    assert resolve_root(turn, None, args, None) == ('frozen', ['0'])
    items.pop(0)
    with pytest.raises(DataError):
        resolve_root(turn, None, args, None)


@pytest.mark.parametrize('read_first', [True, False])
def test_mixed_plan_reproposal_only(application, owner, read_first):
    from test_chat_labels import rows
    preview = lambda: tool('labels.plan', {'names':['PE','PET']})
    mixed = preview()
    mixed.tool_calls.extend(tool('workspace.current', {}).tool_calls)
    reads = [tool('workspace.current', {})] if read_first else []
    model = ScriptedModel(*reads, enable_kit('annotation'), mixed, preview())
    events = run(application, owner, '创建标签 PE、PET，先看方案', model)
    assert 'INVALID_BATCH' in str(model.requests[-1][0])
    assert steps(events).count('workspace.current') == int(read_first)
    assert steps(events).count('labels.plan') == 1 and not rows(application)
