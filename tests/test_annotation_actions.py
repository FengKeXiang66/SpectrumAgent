"""Desktop input is typed, bound to a displayed target and never a model tool."""
from types import SimpleNamespace

from pydantic import TypeAdapter, ValidationError
import pytest

from spectrumagent.agent import annotation_actions as buttons, automatic_chat, automatic_dialogue
from spectrumagent.agent.ui_actions import UiAction, label
from spectrumagent.data import DataError

ADAPTER = TypeAdapter(UiAction)
REF = 'a' * 32


def action(kind, **args):
    return ADAPTER.validate_python(dict(kind='annotation_' + kind, **args)).model_dump(exclude_unset=True)


def turn(kind, **fields):
    state = SimpleNamespace(card=dict(kind=kind, **fields), current=lambda: None,
                            view=dict(tool='references.catalog', args=dict(show='all', page=2)))
    return SimpleNamespace(state=state, check=lambda: None, service=None, sid='session')


@pytest.mark.parametrize('operation', buttons.ADJUST)
def test_adjustments_only_plan(operation):
    body = action('card', operation=operation, card_ref=REF)
    active = turn('automatic', review_ref=REF)
    with pytest.raises(DataError):
        buttons.resolve(active, body)
    active.state.current = lambda: SimpleNamespace(ref=REF)
    decision, (_, (tool, args)) = buttons.resolve(active, body)
    assert decision is None and tool == 'automatic.plan'
    state = SimpleNamespace(peek=lambda: SimpleNamespace(kind='automatic', data={}))
    text = label(body)
    assert args == (automatic_chat.parse(text, state) or automatic_dialogue.SHORT[text])
    with pytest.raises(DataError):
        buttons.resolve(turn('automatic', review_ref='b'*32), body)


@pytest.mark.parametrize('operation', ['start', 'verify', 'resegment', 'retry'])
def test_confirm_requires_separate_declaration(operation):
    for declare in (True, False):
        body = action('card', operation=operation, card_ref=REF, declare=declare)
        decision, planned = buttons.resolve(turn('automatic', review_ref=REF), body)
        assert decision == ('automatic', operation, REF, declare) and planned is None


def test_catalog_fields_are_data_and_bound_to_current_page():
    page = turn('catalog', view_ref=REF, samples=['R0123456789'], page=2)
    region = action('regions', card_ref=REF, samples=['R0123456789'], purpose='test', object_id='R9999999999')
    assert 'R9999999999' not in label(region)
    assert buttons.resolve(page, region)[1][1] == ('references.plan', dict(purpose='test', object_id='R9999999999'))
    with pytest.raises(DataError):
        buttons.resolve(page, dict(region, samples=['R9999999999']))
    for op, expected in [('previous', 1), ('next', 3)]:
        body = action('card', operation=op, card_ref=REF)
        assert buttons.resolve(page, body)[1][1] == ('references.catalog', dict(show='all', page=expected))
    rounds = turn('rounds', view_ref=REF, rounds=['B0123456789'], renew=[])
    use = action('round', card_ref=REF, operation='use', code='B0123456789')
    assert buttons.resolve(rounds, use)[1][1] == ('references.round', dict(operation='reuse'))
    with pytest.raises(DataError):
        buttons.resolve(rounds, dict(use, operation='renew'))


@pytest.mark.parametrize('op', ['progress', 'results', 'errors', 'retry_failed', 'retry_empty', 'resume', 'verify_task'])
def test_job_controls_never_switch_task(monkeypatch, op):
    body = action('task', operation=op, control_ref=REF)
    monkeypatch.setattr(automatic_dialogue, 'progress', lambda *_: dict(control_ref=REF))
    decision, (_, preview) = buttons.resolve(turn('automatic'), body)
    assert decision is None
    assert preview == (('automatic.plan', dict(operation='verify', scope='task')) if op == 'verify_task'
                       else ('automatic.task', dict(action=op)))
    with pytest.raises(DataError):
        buttons.resolve(turn('automatic'), dict(body, control_ref='e'*32))


def test_annotation_controls_reject_unknown_or_mismatched_fields():
    with pytest.raises(ValidationError):
        action('card', card_ref=REF, operation='cancel', declare=True)
    with pytest.raises(ValidationError):
        action('regions', card_ref=REF, samples=['第2张'])
    with pytest.raises(ValidationError):
        action('task', control_ref=REF, operation='stop', content='确认')
    assert buttons.resolve(turn('automatic'), action('task', control_ref=REF, operation='stop')) == (
        ('automatic', 'stop', REF, False), None)
