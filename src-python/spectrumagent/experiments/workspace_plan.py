"""Workspace plan preflight. The only inputs are draft metadata and typed edits."""
from copy import deepcopy
import hashlib
import json

from pydantic import TypeAdapter, ValidationError

from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import issue_text
from . import workspace_parameters as rules
from .conversation import DraftIssue, apply_draft_patch, edit_preprocessing, merge
from .schema import ClassifierConfig, Step
from .workspace_audit import refresh

MODEL = TypeAdapter(ClassifierConfig)
STEP = TypeAdapter(Step)
SAMPLING, DEFAULTS = rules.SAMPLING, rules.DEFAULTS


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def parameters(original, previous, changes):
    """Fold one turn to bounded state, never replay an old list of operations."""
    result = deepcopy(previous)
    # Keep explicit values (including null) separately from the executable merge.
    specified = result.setdefault('specified', {})
    for key in changes.get('restore', []):
        result.pop(key, None)
        specified.pop(key, None)
        if key == 'preprocessing':
            result.pop('original_steps', None)
    if changes.get('clear_preprocessing'):
        result['preprocessing'] = []
        specified['preprocessing'] = []
        result['original_steps'] = []
    if edits := changes.get('preprocessing_edits'):
        pipeline = result.get('preprocessing', original.get('preprocessing', []))
        if previous and any(e['action'] in ('insert', 'append') and e['step'] in pipeline for e in edits):
            raise DataError('EXPERIMENT_STEP_NOT_FOUND', '候选已有相同步骤。请按序号修改现有步骤，避免重复追加。',
                            reason_code='duplicate_step_exists')
        origins = specified.setdefault('preprocessing', [{} for _ in pipeline])
        original_steps = result.setdefault('original_steps', list(range(1, len(pipeline)+1)))
        for edit in edits:
            updated = edit_preprocessing({'preprocessing': pipeline}, [edit], clear_nulls=True)
            action = edit['action']
            index = len(pipeline) if action == 'append' else edit['index'] - 1
            if action == 'remove':
                origins.pop(index)
                original_steps.pop(index)
            elif action == 'move':
                to_index = edit['to_index'] - 1
                origins.insert(to_index, origins.pop(index))
                original_steps.insert(to_index, original_steps.pop(index))
            elif action in ('insert', 'append'):
                origins.insert(index, deepcopy(edit['step']))
                original_steps.insert(index, None)
            else:
                before, after = pipeline[index], updated[index]
                if before['op'] != after['op']:
                    original_steps[index] = None
                # Fields dropped by a method or operator switch are no longer requests.
                retained = {k: v for k, v in origins[index].items()
                            if before['op'] == after['op'] and (k in after or v is None)}
                origins[index] = {**retained, **edit['step']}
            pipeline = updated
        result['preprocessing'] = pipeline
    if model := changes.get('model'):
        current = result.get('model', original.get('model', {}))
        if model.get('kind') not in (None, (current or {}).get('kind', 'plsda')):
            specified.pop('model', None)
        specified.setdefault('model', {}).update(model)
        result['model'] = merge({'model': current}, {'model': model})['model']
    if extraction := changes.get('extraction'):
        # Keep explicit null for removing a cap or returning to pixel extraction.
        result.setdefault('extraction', {}).update(extraction)
    return result


def _compose(document, params):
    patch = {}
    base = document
    if 'preprocessing' in params:
        patch['preprocessing'] = params['preprocessing']
    if 'model' in params:
        # Already merged against the previous candidate, including explicit removals.
        base = {**document, 'model': {}}
        patch['model'] = params['model']
    if extraction := params.get('extraction'):
        if any(k not in SAMPLING for k in extraction):
            raise DataError('EXPERIMENT_SAMPLING_INVALID', '只允许修改取谱和采样参数。', reason_code='sampling_fields_only')
        patch['train'] = dict(kind='roi_images', **extraction)
    return apply_draft_patch(base, patch, [], strict=True)


def _normalized(adapter, value):
    try:
        return adapter.validate_python(value).model_dump(mode='json')
    except ValidationError:
        return value


def summary(document):
    """A parameter projection without members, source identifiers or local paths."""
    train = document.get('train') or {}
    model = {'kind': 'plsda', **(document.get('model') or {})}
    return dict(model=_normalized(MODEL, model),
                extraction={k: train.get(k, DEFAULTS.get(k)) for k in SAMPLING},
                preprocessing=[_normalized(STEP, step) for step in document.get('preprocessing', [])])


def differences(before, after):
    changes = []

    def compare(prefix, left, right):
        for key in sorted(left.keys() | right.keys()):
            if left.get(key) != right.get(key):
                changes.append(dict(field=f'{prefix}.{key}', before=left.get(key), after=right.get(key)))

    old, new = summary(before), summary(after)
    for group in ('model', 'extraction'):
        compare(group, old[group], new[group])
    a, b = old['preprocessing'], new['preprocessing']
    for i in range(max(len(a), len(b))):
        compare(f'preprocessing[{i+1}]', a[i] if i < len(a) else {}, b[i] if i < len(b) else {})
    return changes


def compose(document, params):
    """Keep the full request visible even if a cross-field rule rejects the patch."""
    try:
        return _compose(document, params), None
    except DataError as error:
        candidate = deepcopy(document)
        for key in ('model', 'preprocessing'):
            if key in params:
                candidate[key] = deepcopy(params[key])
        for role in ('train', 'test'):
            if candidate.get(role):
                candidate[role] = merge(candidate[role], {
                    k: v for k, v in params.get('extraction', {}).items()
                    if k in SAMPLING and (role == 'train' or k not in ('max_per_class', 'sampling_seed'))})
        return candidate, error.code


def preflight(dialogue, record, document, params, details, used):
    """Validate the executable configuration without opening observations or fitting."""
    candidate, rejected = compose(document, params)
    original = record['document']
    moved = bool(details.get('added') or details.get('removed') or
                 details.get('shared') and 'proposed' in details)
    if not moved and original.get('test_usage') == 'development_regression' and original.get('test'):
        # Parameter changes alone cannot promote an existing development set.
        candidate['development_only'] = True
    report = refresh(candidate, exposed=used)
    details['audit'] = report
    checks = rules.inspect(candidate, original, params)
    if rejected:
        prefix = 'model' if rejected == 'EXPERIMENT_CONFIG_INVALID' else 'extraction'
        if not any(i.field.startswith(prefix) for i in checks.issues):
            checks.add(prefix, rejected, '请核对工作台分类模型或区域取谱和像元采样的互斥要求。')
    try:
        config = dialogue._config({**record, 'document': candidate})
        if config.test is not None:
            excluded = {'members', 'sampling_seed', 'max_per_class'}
            if config.train.model_dump(exclude=excluded) != config.test.model_dump(exclude=excluded):
                checks.add('extraction', 'sampling_mismatch', '训练和测试必须共用取谱、质量筛选及光谱映射参数。')
    except ValidationError as error:
        checks.schema_errors(error)
    except DataError as error:
        checks.add('config', error.code, '请重新核对工作台来源和配置。', action='check_draft')
    except (DraftIssue, OSError, KeyError, TypeError, ValueError):
        checks.add('config', 'config_incomplete', '来源或波长信息不完整，请重新核对工作台草稿。', action='check_draft')

    changes = differences(original, candidate)
    if 'preprocessing' not in original and 'preprocessing' in candidate and not candidate['preprocessing']:
        changes.append(dict(field='preprocessing', before=None, after=[]))
    if moved:
        changes.insert(0, dict(field='test_numbers', before=details['current']['test'], after=details['proposed']['test']))
    if original.get('isolation_goal', 'object') != report['goal']:
        changes.append(dict(field='isolation_goal', before=original.get('isolation_goal', 'object'), after=report['goal']))
    if changes and original.get('test_usage') != candidate.get('test_usage'):
        changes.append(dict(field='test_usage', before=original.get('test_usage'), after=candidate['test_usage']))
    if changes:
        candidate.pop('study_selection', None)
    errors = checks.details()
    details.update(changes=changes, parameter_issues=errors,
                   candidate_digest=digest(candidate), test_usage=candidate['test_usage'])
    if errors:
        return None, issue_text(errors[0])
    if report['blocked']:
        return None, report['summary']
    return candidate, ''
