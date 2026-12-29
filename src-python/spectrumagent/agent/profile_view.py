"""Small, typed projections of local profile reports for model messages."""
import json
from .egress import _DECODER
import math
import re


def _object(value):
    for _ in range(4):
        if isinstance(value, dict):
            return value
        if not isinstance(value, str) or len(value) > 256_000:
            break
        try:
            value = _DECODER.decode(value)
        except (ValueError, RecursionError):
            break
    return {}


def _number(value):
    return (type(value) is int and abs(value) <= 10**15
            or type(value) is float and math.isfinite(value))


def _stats(source, fields):
    obj = _object(source)
    return {key: obj[key] for key in fields.split() if _number(obj.get(key))}


def profile_view(result):
    """Never copy strings from names, errors, labels, plots or free-form JSON."""
    data = _object(result)
    if data.get('status') != 'succeeded' or data.get('source_kind') != 'active_draft':
        return dict(status='needs_source', reason='仅可核验当前训练侧，请检查草稿、来源权限与版本。')
    output = dict(status='succeeded', source_kind='active_draft',
                  **_stats(data, 'revision total_count valid_count'))
    ref = data.get('profile_id')
    if isinstance(ref, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', ref):
        output['profile_id'] = ref
    facts = _object(data.get('facts_json'))
    safe = _stats(facts, 'feature_count cap_per_class class_count imbalance_ratio')
    safe['quality'] = _stats(facts.get('quality'), 'nan_rows inf_rows zero_variance_rows all_zero_rows small_norm_rows')
    for key in ('sampled', 'sg_ready', 'equidistant', 'imbalanced'):
        if type(facts.get(key)) is bool:
            safe[key] = facts[key]
    waves = facts.get('wavelength_range_nm')
    if isinstance(waves, list) and len(waves) == 2 and all(map(_number, waves)):
        safe['wavelength_range_nm'] = waves
    groups = facts.get('classes')
    if isinstance(groups, list):
        safe['classes'] = [dict(group=i, **_stats(row, 'count valid_count selected_count'))
                           for i, row in enumerate(groups[:12], 1)]
    if 'target_distribution' in facts:
        safe['target_distribution'] = _stats(facts['target_distribution'], 'n missing nonfinite mean std min median max')
    comp = _object(facts.get('preprocessing_comparison'))
    if comp:
        metrics = _object(comp.get('metrics'))
        fields = 'mean_separability_before mean_separability_after delta_mean_separability'
        safe['preprocessing_comparison'] = dict(available=comp.get('available') is True, metrics={
            key: _stats(metrics[key], fields) for key in ('sam_deg', 'cosine', 'euclidean') if key in metrics})
    output['facts_json'] = json.dumps(safe, separators=(',', ':'))
    if len(output['facts_json']) > 3000:
        output.pop('facts_json')
    return output


def profile_context(value, depth=0):
    """Project legacy system events too, including stringified nested envelopes."""
    if depth > 12:
        return None
    if isinstance(value, str):
        if not value.lstrip().startswith(('{', '[', '"')):
            return value
        try:
            if len(value) <= 256_000:
                return json.dumps(profile_context(_DECODER.decode(value), depth+1), ensure_ascii=False)
        except (ValueError, RecursionError):
            pass
        return '' if 'data_profile' in value or 'facts_json' in value else value
    if isinstance(value, list):
        return [profile_context(v, depth+1) for v in value]
    if not isinstance(value, dict):
        return value
    if value.get('tool') in ('experiments.data_profile', 'experiments.data_profile_presentation'):
        summary = _object(value.get('summary', value.get('result_summary', value)))
        projected = profile_view(summary)
        if summary.get('historical') is True:
            projected['historical'] = True
        return dict(tool='experiments.data_profile', summary=projected)
    if 'facts_json' in value or 'profile_id' in value and 'source_kind' in value:
        return profile_view(value)
    return {k: (profile_view(v) if k in ('experiments.data_profile', 'data_profile')
                else profile_context(v, depth+1)) for k, v in value.items()}
