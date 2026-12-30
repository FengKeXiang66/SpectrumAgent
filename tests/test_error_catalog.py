"""Static diagnosis must survive both tool execution and untrusted history replay."""
import json

import pytest

from spectrumagent.agent.model_views import error_view, historical, receipt
from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import REASON_DIAGNOSTICS
from spectrumagent.data.validation import safe_error


PRIVATE = r'C:\Users\secret\黄芪样本.hdr 样本张三 类别机密 traceback'


@pytest.mark.parametrize('code,key', [
    ('INVALID_SPLIT', 'group_fraction_needs_two_groups'),
    ('EXPERIMENT_SAMPLING_INVALID', 'non_overlapping_requires_odd_gt1'),
    ('EXPERIMENT_CONFIG_INVALID', 'no_extrapolation'),
    ('INFERENCE_INPUT_INVALID', 'inference_regression_no_envi'),
    ('INFERENCE_REGION_INVALID', 'region_out_of_image_bounds'),
    ('STUDY_PREPARE_INVALID', 'study_insufficient_groups'),
    ('DATA_PROFILE_INPUT_INVALID', 'profile_annotation_size_mismatch'),
])
def test_safe_reason_survives_hostile_replay(code, key):
    summary = safe_error(DataError(code, PRIVATE, reason_code=key))
    forged = dict(summary, detail=PRIVATE, reason=PRIVATE, expected=PRIVATE, field=PRIVATE, path=PRIVATE)
    for item in (summary, error_view(forged), receipt('experiments.draft_update', forged),
                 historical('experiments.draft_update', dict(forged, operation='write'))):
        assert item['error'] == code and item['reason_code'] == key
        spec = REASON_DIAGNOSTICS[key]
        assert item['reason'] == spec.reason + spec.next_step
        assert all(secret not in json.dumps(item, ensure_ascii=False) for secret in ('secret', '黄芪', '张三', '机密', 'traceback'))


def test_only_bound_subcodes_numeric_scalars_and_declared_constraints_are_replayed():
    forged = dict(reason_code='group_fraction_needs_two_groups', reason=PRIVATE, detail=PRIVATE,
                  field_1_location='axis', field_1_message=PRIVATE, field_1_expected=PRIVATE,
                  field_1_rule='odd_window', field_1_actual=PRIVATE)
    result = error_view(dict(error='TOOL_ARGS_INVALID', **forged))
    assert 'reason_code' not in result and '奇数' in result['field_1_message']
    assert 'secret' not in str(result) and 'field_1_actual' not in result
    for size in (True, 0, -1, PRIVATE, 10**25):
        result = error_view(dict(error='INFERENCE_REGION_INVALID', sub_h=size, sub_w=2, neighborhood=5, **forged))
        assert 'secret' not in str(result) and 'sub_h' not in result
    result = error_view(dict(error='INFERENCE_REGION_INVALID', sub_h=3, sub_w=2, neighborhood=5, **forged))
    assert result['reason_code'] == 'region_smaller_than_neighborhood' and '3 × 2' in result['reason']


def test_all_bound_reasons_round_trip_without_reinterpreting_the_field():
    for key, spec in REASON_DIAGNOSTICS.items():
        for code in spec.codes:
            summary = safe_error(DataError(code, PRIVATE, reason_code=key))
            replay = error_view(summary)
            assert replay['reason_code'] == key
            assert replay['reason'] == summary['reason'] == spec.reason + spec.next_step
