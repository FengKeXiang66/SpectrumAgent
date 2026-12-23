"""Small, domain-neutral parameter contract. Only selected scalars reach the model."""
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel

Scalar = str | bool | int | float | None
Value = Scalar | list
class _Unset:
    pass


UNSET = _Unset()


@dataclass
class Constraint:
    minimum: int | float | None = None
    maximum: int | float | None = None
    exclusive_min: bool = False
    exclusive_max: bool = False
    choices: tuple[Scalar, ...] = ()
    parity: Literal['odd', 'even'] | None = None
    step: int | float | None = None
    min_items: int | None = None
    max_items: int | None = None
    requires: str = ''
    excludes: str = ''
    available: bool = True

    def describe(self):
        parts = []
        if self.choices:
            parts.append('可选 ' + '、'.join(map(str, self.choices)))
        if self.minimum is not None and self.maximum is not None and not (self.exclusive_min or self.exclusive_max):
            parts.append(f'{self.minimum}–{self.maximum}')
        else:
            if self.minimum is not None:
                parts.append(('>' if self.exclusive_min else '≥') + str(self.minimum))
            if self.maximum is not None:
                parts.append(('<' if self.exclusive_max else '≤') + str(self.maximum))
        if self.parity:
            parts.append('奇数' if self.parity == 'odd' else '偶数')
        if self.min_items is not None:
            parts.append(f'至少 {self.min_items} 项')
        if self.max_items is not None:
            parts.append(f'至多 {self.max_items} 项')
        if not self.available:
            parts.append('当前不可用')
        return '，'.join(filter(None, [*parts, self.requires, self.excludes]))


@dataclass(frozen=True)
class Recommendation:
    options: tuple[Scalar, ...]
    basis: str
    source: Literal['nearest', 'rule', 'validated'] = 'nearest'
    limitation: str = '仅依据参数合法性，未验证训练效果'
    needs_choice: bool = True
    recheck: bool = True


@dataclass
class Parameter:
    field: str
    label: str
    value_type: str
    required: bool
    constraints: Constraint
    unit: str = ''
    current: Value | _Unset = UNSET
    candidate: Value | _Unset = UNSET
    specified: Value | _Unset = UNSET
    default: Value | _Unset = UNSET
    derived: Scalar | _Unset = UNSET
    origin: Literal['configured', 'default', 'derived', 'missing'] = 'missing'

    def details(self):
        # Absence is distinct from a default of null, false or zero.
        result = {k: v for k, v in vars(self).items() if v is not UNSET}
        result['constraints'] = asdict(self.constraints)
        result['clearable'] = not self.required or self.derived is not UNSET
        if self.specified is not UNSET:
            result['intent'] = ('set' if self.specified is not None else
                                'reset_default' if self.default is not UNSET and self.default is not None else 'clear')
        elif self.origin == 'configured':
            result['intent'] = 'inherit'
        else:
            result['intent'] = 'omitted'
        return result

    def scalars(self):
        """Single-field view. Omitted keys and explicit nulls remain distinguishable."""
        details = self.details()
        result = {k: details[k] for k in ('field', 'label', 'value_type', 'required', 'clearable', 'intent', 'origin')}
        if self.unit:
            result['unit'] = self.unit
        for key in ('current', 'candidate', 'specified', 'default', 'derived'):
            if key in details:
                value = details[key]
                result[key] = display(value)[:180] if isinstance(value, list) else value
        for key, value in details['constraints'].items():
            if key == 'choices':
                if value:
                    result['choices'] = '、'.join(map(display, value))
            elif value is not None and value != '':
                result['increment' if key == 'step' else key] = value
        return result

    def describe(self):
        values = [self.label, self.value_type + (f' ({self.unit})' if self.unit else ''),
                  '必填' if self.required else '可省略', self.constraints.describe()]
        for title, value in (('正式', self.current), ('候选', self.candidate), ('指定', self.specified),
                             ('默认', self.default), ('按规则计算', self.derived)):
            if value is not UNSET:
                values.append(title + '=' + display(value))
        return '，'.join(filter(None, values))


def display(value):
    if value is None:
        return 'null'
    if type(value) is bool:
        return 'true' if value else 'false'
    if isinstance(value, list):
        return '、'.join(str(v) for v in value[:8]) + (f'…共{len(value)}项' if len(value) > 8 else '')
    return str(value)[:72]


@dataclass
class Issue:
    field: str
    code: str
    reason: str
    recommendation: Recommendation | None = None
    next_action: str = 'correct_and_preview'
    retryable: bool = False

    def details(self, parameter=None):
        result = asdict(self)
        if self.recommendation is None:
            result.pop('recommendation')
        if parameter:
            result.update(parameter.details(), allowed=parameter.constraints.describe())
        return result


def issue_text(issue):
    parts = [issue['field'], issue['reason']]
    if 'specified' in issue:
        parts.append('指定=' + display(issue['specified']))
    if rec := issue.get('recommendation'):
        parts.extend(['可选 ' + '、'.join(map(display, rec['options'])), rec['basis'], rec['limitation']])
    if issue.get('allowed') and issue['code'] != 'sg_window':
        parts.append(issue['allowed'])
    return ' · '.join(parts)


def issue_summary(issues):
    """Bound the live result and history alike. Never export nested records."""
    if not issues:
        return {}
    first = issues[0]
    result = dict(outcome='needs_input', issue_count=len(issues), issue_code=first['code'],
                issue_field=first['field'], retryable=first['retryable'], next_action=first['next_action'],
                **{f'problem_{i}': issue_text(item)[:420] for i, item in enumerate(issues[:4], 1)})
    if rec := first.get('recommendation'):
        result.update(recommendation_source=rec['source'], needs_choice=rec['needs_choice'],
                      recheck=rec['recheck'], options='、'.join(map(display, rec['options'])))
    return result


@lru_cache(maxsize=64)
def _properties(model: type[BaseModel]):
    return model.model_json_schema()['properties']


def describe_field(model: type[BaseModel], key, path, label, unit=''):
    """Derive bounds from the executable model, including nullable and literal/number unions."""
    spec = model.model_fields[key]
    prop = _properties(model)[key]
    variants = [v for v in prop.get('anyOf', [prop]) if v.get('type') != 'null']
    limits = next((v for v in variants if v.get('type') in ('integer', 'number')), variants[0])
    choices = tuple(x for v in variants for x in (v['enum'] if 'enum' in v else [v['const']] if 'const' in v else []))
    bounds = Constraint(minimum=limits.get('minimum', limits.get('exclusiveMinimum')),
                        maximum=limits.get('maximum', limits.get('exclusiveMaximum')),
                        exclusive_min='exclusiveMinimum' in limits, exclusive_max='exclusiveMaximum' in limits,
                        min_items=limits.get('minItems'), max_items=limits.get('maxItems'),
                        step=limits.get('multipleOf'), choices=choices)
    return Parameter(path, label, '|'.join(v.get('type', 'object') for v in variants),
                     spec.is_required(), bounds, unit,
                     default=UNSET if spec.is_required() else spec.get_default(call_default_factory=True))
