"""Pure registered field evaluation and revision-bound partial updates; no IO."""
from copy import deepcopy
from dataclasses import dataclass, field as dc_field
from typing import Any, Callable

from pydantic import TypeAdapter, ValidationError

from spectrumagent.data import DataError
from spectrumagent.agent.workflow_rules import proposal_issue
from .schema import Draft, Issue, Parameter, Patch, Problem, Proposal


def fail(code, detail):
    error = DataError(code, detail)
    error.status_code = 409
    raise error


@dataclass(frozen=True)
class Field:
    name: str
    annotation: Any
    question: str
    required: bool = True
    dependencies: tuple[str, ...] = ()
    active: Callable[[dict], bool] = lambda values: True
    validate: Callable[[Any, dict], str | None] = lambda value, values: None
    # Explicit invalidation, in addition to unconditional type/legal revalidation.
    invalidate_on: frozenset[str] = frozenset()
    explanation: str = ''
    suggestion: Any = None
    has_suggestion: bool = False
    priority: int = 100
    adapter: TypeAdapter = dc_field(init=False, repr=False, compare=False)

    def __post_init__(self):
        from .schema import Name
        TypeAdapter(Name).validate_python(self.name, strict=True)
        object.__setattr__(self, 'adapter', TypeAdapter(self.annotation))
        if not self.invalidate_on <= {'inputs', 'operation', 'definition', 'dependencies'}:
            raise ValueError('unknown invalidation rule')
        if self.has_suggestion:
            self.adapter.validate_python(self.suggestion, strict=True)


@dataclass(frozen=True)
class Provider:
    provider_id: str
    version: int
    fields: tuple[Field, ...]
    conflicts: Callable[[dict], list[Issue]] = lambda values: []


class Registry:
    """Only trusted code registers instances; no import names or model handlers."""
    def __init__(self):
        self._providers = {}

    def register(self, provider: Provider):
        from .schema import Name, Revision
        TypeAdapter(Name).validate_python(provider.provider_id, strict=True)
        TypeAdapter(Revision).validate_python(provider.version, strict=True)
        key = (provider.provider_id, provider.version)
        if key in self._providers:
            raise ValueError('provider version already registered')
        fields = {f.name: f for f in provider.fields}
        if not fields or len(fields) != len(provider.fields):
            raise ValueError('fields must be nonempty and unique')
        ordered, visiting = [], set()
        def visit(name):
            if name in visiting or name not in fields:
                raise ValueError('cyclic or unknown field dependency')
            if name in ordered:
                return
            visiting.add(name)
            for parent in fields[name].dependencies:
                visit(parent)
            visiting.remove(name)
            ordered.append(name)
        for name in fields:
            visit(name)
        self._providers[key] = (provider, tuple(fields[n] for n in ordered))

    def supports(self, identifier, version):
        return (identifier, version) in self._providers

    def get(self, identifier, version):
        if type(version) is not int or (identifier, version) not in self._providers:
            fail('DRAFT_PROVIDER_UNKNOWN', '字段提供者或定义版本未注册；请由业务服务注册。')
        return self._providers[(identifier, version)]


def evaluate(document: Draft, registry: Registry) -> Draft:
    d = Draft.model_validate(deepcopy(document.model_dump(mode='python')))
    if d.status == 'cancelled':
        return d
    provider, fields = registry.get(d.provider_id, d.field_version)
    issues, values, inactive = [], {}, set()
    definitions = {f.name:f for f in fields}
    if not d.inputs:
        issues.append(Issue(field='$inputs', category='missing', message='请选择固定输入引用及内容身份。', priority=-2))
    if any(i.validity == 'stale' for i in d.inputs):
        issues.append(Issue(field='$inputs', category='stale', message='固定输入已失效；请重新核验或明确选择，不能自动取最新对象。', priority=-2))
    for spec in fields:
        p = d.parameters.get(spec.name)
        # Ask upstream dependencies first; downstream conditions use only valid accepted values.
        blocked = any(parent not in values for parent in spec.dependencies)
        if any(parent in inactive for parent in spec.dependencies):
            inactive.add(spec.name)
            continue
        if blocked:
            for parent in spec.dependencies:
                if (spec.required or p is not None) and parent not in values and not any(i.field == parent for i in issues):
                    dependency = definitions[parent]
                    issues.append(Issue(field=parent, category='missing', message=dependency.question,
                                        priority=dependency.priority))
            continue
        if not spec.active(deepcopy(values)):
            inactive.add(spec.name)
            continue
        if p is None:
            if spec.required:
                issues.append(Issue(field=spec.name, category='missing', message=spec.question, priority=spec.priority))
            continue
        if p.verification in ('stale', 'proposed'):
            issues.append(Issue(field=spec.name, category='stale' if p.verification == 'stale' else 'unconfirmed',
                                message='请重新确认此字段。' if p.verification == 'stale' else '建议尚未接受；'+spec.question,
                                priority=spec.priority))
            continue
        try:
            value = spec.adapter.validate_python(deepcopy(p.value), strict=True)
            message = spec.validate(value, deepcopy(values))
        except ValidationError:
            message = '字段类型或范围不符合已注册定义；'+spec.question
        if message:
            issues.append(Issue(field=spec.name, category='invalid', message=message, priority=spec.priority))
        else:
            values[spec.name] = value
    known = {f.name for f in fields}
    issues.extend(Issue(field=n, category='invalid', message='字段已不属于当前定义；请明确清除或迁移。')
                  for n in d.parameters if n not in known)
    issues.extend(Issue.model_validate(i.model_dump()) for i in provider.conflicts(deepcopy(values)))
    if d.proposal:
        issues.append(Issue(field='$proposal', category='unconfirmed', message='自然语言更新尚待逐字段核对；未写入有效参数。', priority=-1))
        # Type/legal/conflict feedback on candidate values is NOT acceptance. The
        # current parameters/provenance stay unchanged until explicit user review.
        candidates = deepcopy(values)
        proposed = {c.field:c for c in d.proposal.changes}
        for spec in fields:
            change = proposed.get(spec.name)
            if change is None:
                continue
            candidates.pop(spec.name, None)
            if change.action == 'clear':
                continue
            try:
                value = spec.adapter.validate_python(deepcopy(change.value), strict=True)
                message = (spec.validate(value, deepcopy(candidates))
                           if all(n in candidates for n in spec.dependencies) else None)
            except ValidationError:
                message = '字段类型或范围不符合已注册定义；'+spec.question
            if message:
                issues.append(Issue(field=spec.name, category='invalid', message='待核验提议：'+message, priority=spec.priority))
            else:
                candidates[spec.name] = value
        issues.extend(Issue.model_validate(i.model_dump()) for i in provider.conflicts(deepcopy(candidates)))
    if d.problem and d.problem.category in ('missing', 'ambiguous', 'invalid', 'conflict', 'input_changed'):
        category = 'stale' if d.problem.category == 'input_changed' else d.problem.category
        issues.append(Issue(field=','.join(d.problem.fields) or '$request', category=category,
                            message=d.problem.detail, priority=-1))
    unique = {(i.field,i.category,i.message):i for i in issues}
    d.issues = sorted(unique.values(), key=lambda i: (i.priority, i.field, i.category))
    if d.problem and d.problem.category in ('resource', 'execution_failed', 'uncertain'):
        d.status = {'resource': 'resource_error', 'execution_failed': 'execution_failed', 'uncertain': 'uncertain'}[d.problem.category]
    else:
        categories = {i.category for i in issues}
        d.status = ('stale' if 'stale' in categories else 'invalid' if categories & {'invalid', 'conflict'}
                    else 'pending_review' if 'unconfirmed' in categories else 'needs_input' if issues else 'ready')
    return Draft.model_validate(d.model_dump())


def _guard(d, scope, revision):
    if d.scope != scope:
        fail('DRAFT_SCOPE_MISMATCH', '草稿不属于当前项目、会话或草稿身份。')
    if type(revision) is not int or d.revision != revision:
        fail('DRAFT_REVISION_STALE', '草稿修订已变化；请重新读取，不能合并迟到回答。')
    if d.status == 'cancelled':
        fail('DRAFT_CANCELLED', '草稿已取消；请明确新建草稿。')


def transition(document, registry, *, scope, expected_revision, changes=None, source='user', evidence=None,
               propose=None, accept_proposal=False, accept_defaults=(), cancel=False,
               inputs=None, operation=None, field_version=None, problem=None, clear_problem=False):
    """Trusted service API, never a model tool. `changes` is a validated Patch."""
    d = Draft.model_validate(deepcopy(document.model_dump()))
    _guard(d, scope, expected_revision)
    previous = deepcopy(d)
    modes = sum((changes is not None, propose is not None, accept_proposal, bool(accept_defaults), cancel))
    if modes > 1 or cancel and (inputs is not None or operation is not None or field_version is not None or problem is not None or clear_problem):
        fail('DRAFT_UPDATE_CONFLICT', '取消、提议、接受与直接补丁必须分别提交，避免忽略更新。')
    causes, changed = set(), set()
    if cancel:
        d.status, d.proposal = 'cancelled', None
        d.revision += 1
        return d
    if inputs is not None:
        d.inputs = inputs
        if inputs != previous.inputs:
            causes.add('inputs')
    if operation is not None:
        d.operation = operation
        if operation != previous.operation:
            causes.add('operation')
    if field_version is not None:
        d.field_version = field_version
        if field_version != previous.field_version:
            causes.add('definition')
    _, fields = registry.get(d.provider_id, d.field_version)
    known = {f.name for f in fields}
    if accept_proposal:
        if issue := proposal_issue(d.status != 'cancelled', d.proposal is not None):
            fail(issue, '当前修订没有待核对更新。')
        changes = Patch(scope=scope, expected_revision=expected_revision, changes=d.proposal.changes)
        source, evidence = 'user', 'user reviewed explicit field changes at revision '+str(d.revision)
    if changes is not None:
        changes = Patch.model_validate(changes.model_dump(exclude_unset=True))
        _guard(d, changes.scope, changes.expected_revision)
        if source not in ('user', 'trusted_metadata', 'deterministic') or not evidence:
            fail('DRAFT_PROVENANCE_INVALID', '参数更新必须来自可信调用方，并记录来源证据。')
        for change in changes.changes:
            if change.field not in known and change.action != 'clear':
                fail('DRAFT_FIELD_UNKNOWN', '未知字段：'+change.field)
            before = d.parameters.get(change.field)
            if change.action == 'clear':
                d.parameters.pop(change.field, None)
            else:
                origin = 'model_suggestion' if change.action == 'suggest' else source
                d.parameters[change.field] = Parameter(value=change.value, source=origin, evidence=evidence,
                    verification={'user':'accepted', 'trusted_metadata':'verified_metadata',
                                  'deterministic':'derived', 'model_suggestion':'proposed'}[origin])
            if before != d.parameters.get(change.field):
                changed.add(change.field)
        d.proposal = None
    for name in accept_defaults:
        p = d.parameters.get(name)
        if not p or p.verification != 'proposed' or p.source != 'model_suggestion':
            fail('DRAFT_DEFAULT_REQUIRED', '只能接受当前修订中明确展示的建议。')
        d.parameters[name] = Parameter(value=p.value, source='user_accepted_default',
            evidence='user accepted displayed suggestion at revision '+str(d.revision), verification='accepted')
        changed.add(name)
    # Dependencies are topologically ordered, so invalidation propagates in one pass.
    for spec in fields:
        if spec.name in d.parameters and spec.name not in changed and (
            spec.invalidate_on & causes or 'dependencies' in spec.invalidate_on and set(spec.dependencies) & changed):
            d.parameters[spec.name].verification = 'stale'
            changed.add(spec.name)
    if causes or changed:
        d.proposal = None  # A prior interpretation is bound to the previous content/configuration.
    if propose is not None:
        proposal = Proposal.model_validate(propose.model_dump(exclude_unset=True))
        Patch(scope=scope, expected_revision=expected_revision, changes=proposal.changes)
        if any(c.field not in known for c in proposal.changes):
            fail('DRAFT_FIELD_UNKNOWN', '模型提议包含未注册字段。')
        if d.proposal:
            merged = {c.field:c for c in d.proposal.changes}
            merged.update({c.field:c for c in proposal.changes})
            proposal = Proposal(changes=list(merged.values()),
                                utterance=d.proposal.utterance+'\n'+proposal.utterance)
            Patch(scope=scope, expected_revision=expected_revision, changes=proposal.changes)
        d.proposal = proposal
    if clear_problem:
        d.problem = None
    if problem is not None:
        d.problem = Problem.model_validate(problem.model_dump())
    d.revision += 1
    return evaluate(d, registry)


def view(document, registry):
    import json
    d = evaluate(document, registry)
    missing = sum(i.category == 'missing' for i in d.issues)
    question = '\n'.join(i.field+'：'+i.message for i in d.issues)
    if d.problem:
        question = d.problem.detail+'\n恢复方式：'+d.problem.recovery+'\n'+question
    if d.proposal:
        question += '\n待核对更新：'+json.dumps([c.model_dump(exclude_unset=True) for c in d.proposal.changes], ensure_ascii=False)
        question += '\n核对字段和值后回复“确认草稿更新 '+d.scope.draft_id+' 修订 '+str(d.revision)+'”。'
    for name,p in d.parameters.items():
        if p.verification == 'proposed':
            question += '\n'+name+' 建议值（未接受）：'+json.dumps(p.value, ensure_ascii=False)
            question += '；明确采用可回复“采用建议 '+name+' 草稿 '+d.scope.draft_id+' 修订 '+str(d.revision)+'”。'
    if d.status == 'ready':
        question = '草稿参数已完整；尚未核验真实数据、取得授权或执行任务。'
    if d.status == 'cancelled':
        question = '草稿已取消，未创建或重算任务。'
    return dict(draft_id=d.scope.draft_id, revision=d.revision, status=d.status,
                missing_count=missing, issue_count=len(d.issues), issues=[i.model_dump() for i in d.issues],
                parameters={k:v.model_dump() for k,v in d.parameters.items()},
                question=question, can_execute=False, data_verification=d.data_verification,
                pending_clarify={'kind':'configuration_draft', 'draft_id':d.scope.draft_id,
                                 'revision':d.revision} if d.issues else None)


def configuration_values(document, registry):
    """Complete active configuration only; still NOT authorization or an execution ticket.

    Inactive/stale historical values are retained in the draft but never flattened into
    a business request. The business caller must validate its own complete model/data.
    """
    d = evaluate(document, registry)
    if d.status != 'ready':
        fail('DRAFT_NOT_READY', '草稿尚不完整或存在待核验事项；不能生成完整配置。')
    _, fields = registry.get(d.provider_id, d.field_version)
    values = {}
    for spec in fields:
        if any(parent not in values for parent in spec.dependencies) or not spec.active(deepcopy(values)):
            continue
        p = d.parameters.get(spec.name)
        if p is not None:
            values[spec.name] = spec.adapter.validate_python(deepcopy(p.value), strict=True)
    return values
