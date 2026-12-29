"""Bounded changes from the local form. No source, split, task or approval fields."""
from typing import Annotated, Literal
import numpy as np
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from spectrumagent.data import DataError
from spectrumagent.experiments.conversation import step_output_axis
from spectrumagent.experiments.schema import ClassifierConfig, Comparison, SG, SNV, masked_axis
from . import goals
from .tools.experiments import DraftUpdate
from .workflow_rules import training_editable


class Change(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)
    goal_version: Annotated[int, Field(ge=0)]
    mode: Literal['append', 'replace', 'model', 'candidate']
    index: Annotated[int, Field(ge=1, le=30)] | None = None
    value: Annotated[SG | SNV, Field(discriminator='op')] | ClassifierConfig


def _axis(dialogue, record):
    doc = record['document']
    axis = doc.get('axis') or {}
    if not axis or axis.get('role') == 'test':
        raise ValueError('Missing training axis')
    inputs = doc
    if axis['kind'] == 'archive':
        spec = doc['train']
        paths = [str(dialogue._source(record, ref)) for ref in spec['source_refs']]
        inputs = {'train': dict(spec, paths=paths)}
    waves = np.asarray(dialogue._axis_wavelengths(inputs, axis))
    excluded = doc.get('excluded_ranges_nm', [])
    return (masked_axis(waves, excluded) if excluded else waves), excluded


def _candidate(grid, change, value):
    # A grid owns presets, not arbitrary per-pair overrides. Preserve the other
    # dimension and reject any parameters that its representation would lose.
    if 'kind' in value:
        proposed = Comparison.model_validate(dict(grid, models=[value['kind']]))
        if next(proposed.combinations())['model'] != change.value.model_dump():
            raise ValueError('Unsupported model preset')
    else:
        name = 'snv' if value['op'] == 'snv' else 'sg'+str(value['derivative'])
        proposed = Comparison.model_validate(dict(grid, preprocessing=[name]))
        expected = next(proposed.combinations(value.get('delta_nm')))['preprocessing'][0]
        if type(change.value).model_validate(expected) != change.value:
            raise ValueError('Unsupported preprocessing preset')
    return {'comparison': proposed.model_dump()}


def apply_change(dialogue, sid, record, revision, change):
    if not training_editable(record) or record['revision'] != revision:
        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '当前训练草稿不可编辑或修订已变化。')
    doc = record['document']
    grid = doc.get('comparison')
    value = change.value.model_dump(mode='json', exclude_unset=True)
    if bool(grid) != (change.mode == 'candidate') or (change.index is not None) != (change.mode == 'replace'):
        raise DataError('INVALID_FORM', '请重新核对候选维度和修改位置。')
    if grid:
        patch = _candidate(grid, change, value)
    elif change.mode == 'model' and 'kind' in value:
        # Schema defaults shown in the editor are not edits. Keep the original
        # sparse document when the effective model already matches.
        prior = doc.get('model') or {}
        if prior.get('kind', 'plsda') == value['kind']:
            value = {key: v for key, v in value.items() if key in prior or
                     v != type(change.value).model_fields[key].get_default(call_default_factory=True)}
            if 'kind' not in prior and prior.get('n_components') and change.value.kind == 'plsda':
                value.pop('kind', None)
        patch = {'model': value}
    elif change.mode in ('append', 'replace') and 'op' in value:
        steps = doc.get('preprocessing') or []
        if (change.index and change.index > len(steps)) or (not change.index and len(steps) >= 30):
            raise DataError('INVALID_FORM', '请核对步骤数或位置。')
        if change.index and steps[change.index-1]['op'] == value['op']:
            original = steps[change.index-1]
            value = {k:v for k,v in value.items() if k in original or
                     v != type(change.value).model_fields[k].get_default(call_default_factory=True)}
        edit = dict(action='append', step=value) if not change.index else dict(action='update', index=change.index, step=value)
        patch = {'preprocessing_edits': [edit]}
    else:
        raise DataError('INVALID_FORM', '模型与预处理配置不匹配。')

    if isinstance(change.value, SG):
        try:
            waves, excluded = _axis(dialogue, record)
            if not grid:
                for step in (doc.get('preprocessing') or [])[:change.index-1 if change.index else None]:
                    waves = step_output_axis(waves, step)
            change.value.check_axis(waves, excluded)
        except (KeyError, OSError, ValueError, TypeError, DataError):
            raise DataError('INVALID_FORM', '请核对 SG 步骤位置、连续波段数及等距训练波长轴。') from None

    def verify(db, updated):
        if goals.pending(db, sid) or goals.latest(db, sid)[1] != change.goal_version:
            raise DataError('GOAL_CHANGED', '目标已变化，请重新核对。')
        allowed = {'name', 'workspace_audit', 'resume_pending_revision'}
        allowed.add('model' if hasattr(change.value,'kind') else 'preprocessing')
        if grid:
            allowed.add('comparison')
        if any(doc.get(k) != updated.get(k) for k in (doc.keys() | updated.keys()) - allowed):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '修改影响了其他维度，请重新核对。')
        if hasattr(change.value,'kind'):
            actual = TypeAdapter(ClassifierConfig).validate_python({'kind':'plsda', **updated['model']})
        else:
            row = updated['preprocessing'][change.index-1 if change.index else -1]
            actual = type(change.value).model_validate(row)
        if actual != change.value:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '配置与预览不一致，请重新核对。')

    return dialogue.update(sid, DraftUpdate.model_validate(dict(expected_revision=revision, **patch)), verify=verify)
