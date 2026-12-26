"""Wire diagnostics retain field names and constraints, never raw sensitive values."""
import json
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter, ValidationError

from spectrumagent.agent.argument_debug import record_rejection, rejected_calls
from spectrumagent.agent.tools import _parameters
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error, validation_error


def feedback(**args):
    adapter = TypeAdapter(DraftUpdate)
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python(dict(expected_revision=1) | args)
    result = safe_error(validation_error('TOOL_ARGS_INVALID', caught.value, schema=_parameters(adapter)))
    assert result['retryable'] is True and result['outcome'] == 'invalid_arguments'
    assert result['next_action'] == 'fix_arguments_and_retry'
    return result


def test_nested_extra():
    result = feedback(model={'kind': 'lda', 'shrinkage_mode': 'private_value'})
    assert result['field_1_location'] == 'model.shrinkage_mode'
    assert '未声明字段 shrinkage_mode' in result['field_1_message']
    assert {'kind', 'shrinkage', 'solver'} <= set(json.loads(result['field_1_expected']))
    assert 'private_value' not in str(result)


def test_invalid_kind():
    result = feedback(model={'kind': 'private_value'})
    assert result['field_1_location'] == 'model.kind'
    assert {'lda', 'svm'} <= set(json.loads(result['field_1_expected']))
    assert 'private_value' not in str(result)
    result = feedback(axis={'kind': 'private_value'})
    assert {'grid', 'crop'} <= set(json.loads(result['field_1_expected']))
    assert 'private_value' not in str(result)


def test_out_of_bounds():
    result = feedback(expected_revision=-2)
    assert result['field_1_expected'] == '>= 0' and result['field_1_actual'] == -2
    assert 'field_1_actual' not in feedback(expected_revision='private_value')


def test_candidate_conflict():
    result = feedback(comparison=dict(preprocessing=['sg1'], models=['lda']), preprocessing=['snv'])
    assert '并列候选使用 comparison，单个配置使用 preprocessing 与 model，请勿同时指定' in result['field_1_message']


def test_private_debug_context():
    raw = json.dumps(dict(model=dict(kind='bad-kind', extra_key=7), api_key='private-api',
                          token='private-token', source=r'E:\secret\file', path='/tmp/report'))
    error = DataError('TOOL_ARGS_INVALID', 'invalid')
    call = SimpleNamespace(name='experiments.draft_update', id='one', arguments_json=raw)
    assert rejected_calls.get() is None
    logs = []
    token = rejected_calls.set(logs)
    try:
        record_rejection(call, error)
    finally:
        rejected_calls.reset(token)
    assert rejected_calls.get() is None
    assert json.loads(logs[0]['arguments_json'])['model'] == {'kind':'bad-kind', 'extra_key':7}
    assert all(key not in str(logs) for key in ('private-api', 'private-token', 'secret', '/tmp'))
    assert 'bad-kind' not in str(safe_error(error))


@pytest.mark.parametrize('code', ['SESSION_SCOPE_MISMATCH', 'OPERATION_NOT_AUTHORIZED',
                                  'EXPERIMENT_DRAFT_CONFLICT'])
def test_hard_boundary_is_not_retryable(code):
    result = safe_error(DataError(code, 'private_value'))
    assert result['retryable'] is False and 'private_value' not in str(result)
