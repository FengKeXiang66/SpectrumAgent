"""Pure, object-scoped workflow decisions. Never an execution capability.

Only the server constructs targets and evidence. A caller must project public fields
explicitly: the opaque identity can include a private review binding.
"""
from dataclasses import dataclass, field
from typing import Literal, TYPE_CHECKING

from .plan_rules import UNBOUND, permission, plan_key, step_state

if TYPE_CHECKING:
    from .session_facts import SessionFacts


@dataclass(frozen=True)
class Target:
    project: str
    session: str
    domain: str
    kind: Literal['entry', 'draft', 'approval', 'task', 'archive', 'step', 'session']
    reference: str = field(repr=False)
    revision: int | None = None
    binding: tuple = field(default=(), repr=False)
    release: tuple = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class Evidence:
    """Server observations for one identity. Missing observations stay unchecked.

    Entry checks use the keys from _INPUTS. A negative result_evidence,
    source_current, model_current or unconsumed blocks reuse of a review/result.
    """
    target: Target
    checks: dict[str, bool | None] = field(default_factory=dict)
    independent_confirmation: bool = False
    exploratory_confirmation: bool = False


@dataclass(frozen=True)
class Decision:
    action: str
    target: Target | None
    phase: Literal['available', 'reviewable', 'domain_check', 'needs_input', 'choose',
                   'awaiting_confirmation', 'eligible_for_claim', 'blocked']
    reason: str
    missing: tuple[str, ...] = ()
    unchecked: tuple[str, ...] = ()
    recovery: tuple[str, ...] = ()
    choices: tuple[Target, ...] = ()
    requires_confirmation: bool = False
    status: str | None = None


@dataclass(frozen=True)
class Subject:
    target: Target
    state: str
    flows: tuple[str, ...] = ()
    cancelable: bool = False
    exploratory: bool = False
    cancel_requested: bool = False


# These are entry requirements, not a tool registry. For example Study needs
# a training side, not a holdout, and an existing model needs no new training.
_INPUTS = {
    ('intake', 'files'): ('images',),
    ('csv', 'file'): ('csv_source',),
    ('configuration', 'provider'): ('provider', 'inputs'),
    ('annotation', 'workspace'): ('images',),
    ('sampling', 'workspace'): ('images', 'annotation_version'),
    ('sampling', 'external'): ('paired_annotations',),
    ('preprocess', 'workspace'): ('images', 'annotation_version', 'recipe_version'),
    ('preprocess', 'csv'): ('table',),
    ('regression', 'workspace'): ('preprocess_runs', 'target_schema', 'measurements'),
    ('training', 'workspace'): ('images', 'annotation_version'),
    ('training', 'csv'): ('table', 'targets'),
    ('training', 'spectra'): ('training_input',),
    ('training', 'archive'): ('archive',),
    ('study', 'training'): ('training_input',),
    ('study', 'archive'): ('archive',),
    ('inference', 'archive'): ('model', 'prediction_input'),
}


def _requirements(required, checks):
    missing = tuple(key for key in required if checks.get(key) is False)
    unchecked = tuple(key for key in required if checks.get(key) is not True and key not in missing)
    return missing, unchecked


def check_inputs(domain, source, **checks):
    """Use the same named dependencies in entry advice and narrow domain preflight."""
    return _requirements(_INPUTS[domain, source], checks)


def training_missing(*, train, test, model, awaiting_edit, claimed):
    return _requirements(('training_input', 'test_input', 'model', 'draft_edit', 'new_revision'),
        dict(training_input=train, test_input=test, model=model, draft_edit=not awaiting_edit,
             new_revision=not claimed))[0]


def inference_missing(*, model, kind, sources, spectra, wavelengths, stage):
    required = ('model', 'prediction_input')
    if kind == 'npz':
        required += ('spectra_key', 'wavelengths_key', 'input_stage')
    return _requirements(required, dict(model=bool(model), prediction_input=bool(kind and sources),
        spectra_key=bool(spectra), wavelengths_key=bool(wavelengths), input_stage=bool(stage)))[0]


def review_issue(expected, current, *, active=True, consumed=False, independent=True):
    """Compare exact domain bindings, after any legal receipt lookup."""
    if consumed:
        return 'REVIEW_CONSUMED'
    if not active:
        return 'DRAFT_CLOSED'
    if expected is None or current is None:
        return 'REVIEW_REQUIRED'
    if expected != current:
        return 'REVIEW_STALE'
    if not independent:
        return 'INDEPENDENT_CONFIRMATION_REQUIRED'
    return None


def unique_target(candidates, *, competing=False):
    """Bare confirmations must count blocked and independent cards as well."""
    return len(candidates) == 1 and not competing


def proposal_issue(active, has_proposal):
    if not active:
        return 'DRAFT_CANCELLED'
    if not has_proposal:
        return 'DRAFT_PROPOSAL_REQUIRED'


def training_inspectable(*, active, status):
    """Reopened drafts retain the previous run status until the first edit."""
    return bool(active and status in ('idle', 'succeeded', 'failed', 'cancelled', 'interrupted'))


def training_editable(record):
    """Terminal failed/cancelled/interrupted drafts remain editable; succeeded runs need explicit reopen."""
    return bool(record and record['active'] and (
        record['run_status'] in ('idle', 'failed', 'cancelled', 'interrupted') or
        (record['run_status'] == 'succeeded' and
         record['document'].get('resume_pending_revision') == record['revision'])))


def training_reviewable(*, active, status, claimed, preview, awaiting_edit):
    return bool(active and status == 'idle' and not claimed and not preview and not awaiting_edit)


def study_exploratory(grouping, evaluation_mode):
    return grouping in ('region', 'exploratory') or grouping == 'image' and evaluation_mode in (None, 'MIXED')


def valid_study_candidate(row, evaluation_target):
    return (('cv_f1' in row or 'cv_rmse' in row) and 'error' not in row
            and row.get('evaluation_target', 'pixel') == evaluation_target)


def regression_review(name, arguments):
    if (name == 'modeling.regression_plan_execute' and isinstance(arguments, dict)
            and set(arguments) == {'expected_revision', 'review_digest'}
            and type(arguments['expected_revision']) is int
            and isinstance(arguments['review_digest'], str) and arguments['review_digest']):
        return arguments['expected_revision'], arguments['review_digest']


_LIVE = ('queued', 'running', 'registered', 'canceling')
_TERMINAL = ('succeeded', 'failed', 'cancelled', 'interrupted', 'completed')


def task_phase(status, cancel_requested=False):
    if status == 'cancel_requested' or status in _LIVE and (cancel_requested or status == 'canceling'):
        return 'cancel_requested'
    if status == 'canceled':
        return 'cancelled'
    if status in _LIVE or status in _TERMINAL:
        return status
    return 'needs_reconciliation'


def workspace_stage_block(state, name):
    """Check requested and completed stages, independent of user consent and access mode."""
    requested = set(state.get('requested_stages') or ())
    manual_missing = (requested & {'annotation', 'save'}) - set(state.get('stages_done') or ())
    if name in {'workspace.preprocess', 'preprocess.run', 'preprocess.run_default', 'preprocess.run_batch'}:
        if manual_missing and 'modeling' in requested:
            return 'manual_required'
        if requested and 'preprocess' not in requested:
            return 'outside_preprocess'
    if name in {'modeling.classify', 'modeling.preflight'}:
        if manual_missing:
            return 'manual_required'
        if state.get('intent') == 'modeling_query' or state.get('modeling_denied') or 'modeling' not in requested:
            return 'modeling_not_requested'
    return None


def receipt_outcome(status, cancel_requested=False):
    phase = task_phase(status, cancel_requested)
    if phase in (*_LIVE, 'cancel_requested'):
        return 'working'
    if phase in ('needs_reconciliation', 'interrupted', 'completed'):
        return 'needs_review'
    return phase


def subjects(facts: 'SessionFacts'):
    """One projection per business identity, including terminal and closed records."""
    w = facts.workflow
    sid = w.session_id
    release = plan_key(facts.plan)

    def target(domain, kind, ref, revision=None, *binding):
        return Target(w.project_id, sid, domain, kind, ref, revision, binding, release)

    for domain, draft, incomplete, flow in (
            ('training', w.training, w.training_needs_input, 'experiment'),
            ('inference', w.inference, w.inference_needs_input, 'inference')):
        if not draft:
            continue
        if draft.run_status in _LIVE:
            if not any(t.domain == domain and t.revision == draft.revision for t in w.tasks):
                yield Subject(target(domain, 'task', sid, draft.revision), draft.run_status)
            continue
        if not draft.active:
            state = 'closed'
        elif domain == 'training' and (w.training_task or draft.run_status != 'idle'):
            state = 'input'
        elif domain == 'training' and w.preview:
            state = 'input' if incomplete else 'review'
        elif draft.ready and draft.review_token:
            state = 'confirmation'
        else:
            state = 'input' if incomplete else 'review'
        yield Subject(target(domain, 'draft', sid, draft.revision, draft.review_token), state, (flow,))
    if w.preview and w.training and w.training.run_status == 'idle' and w.preview.preview_pending:
        yield Subject(target('study', 'draft', w.preview.study_id, w.training.revision),
                      'confirmation', ('study',), exploratory=w.preview.exploratory)
    for task in (*w.tasks, *facts.operations):
        yield Subject(target(task.domain, 'task', task.reference, task.revision), task.status,
                      cancelable=task.domain in ('training','study','inference','classification')
                      and task.cancelable is not False, cancel_requested=task.cancel_requested)
    if w.sampling and not any(t.domain == 'sampling' for t in facts.operations):
        if w.sampling == 'review':
            yield Subject(target('sampling', 'draft', sid, None, w.sampling_review), 'confirmation')
        else:
            yield Subject(target('sampling', 'task', w.sampling_operation or sid, None, w.sampling_review),
                          w.sampling)
    seen = set()
    for card in w.imports:
        binding = w.csv_bindings.get(card.source_ref)
        if binding and binding in seen:
            continue
        if binding:
            seen.add(binding)
        if card.pending:
            yield Subject(target('csv', 'draft', card.source_ref, binding[1] if binding else None,
                                 binding, card.operation_ref, card.review_token),
                          'confirmation' if card.ready else 'input')
        elif card.table_id:
            yield Subject(target('csv', 'archive', card.table_id), 'imported')
    intake = w.intake
    if intake:
        state = intake.stage
        if state not in ('cancelled', 'imported'):
            state = 'check' if state == 'review' and intake.paired_count else 'input'
        yield Subject(target('intake', 'draft', intake.intake_id,
                             (w.intake_document or {}).get('mapping_revision'), intake.stage), state)

    draft = facts.configuration
    if draft and not facts.configuration_task:
        key = draft.scope.draft_id, draft.revision
        represented = any((identifier, rev) == key for identifier, rev, _ in w.csv_bindings.values())
        if not represented and key != w.sampling_draft:
            state = {'cancelled':'closed', 'stale':'stale', 'execution_failed':'failed',
                     'pending_review':'review', 'ready':'review', 'uncertain':'check',
                     'resource_error':'check'}.get(draft.status, 'input')
            yield Subject(target('configuration', 'draft', *key, draft.status, draft.provider_id,
                                 draft.field_version), state)
    reviewed = None
    if facts.regression:
        rev, status, digest, run = facts.regression
        if status == 'reviewed' and digest:
            reviewed = rev, digest
            if not any(c.kind == 'human_check' and c.regression_review == reviewed for c in facts.approvals):
                yield Subject(target('regression', 'draft', sid, rev, digest), 'confirmation', ('regression',))
        elif status == 'draft':
            yield Subject(target('regression', 'draft', sid, rev), 'review', ('regression',))
        else:
            yield Subject(target('regression', 'task', run or sid, rev), status)
    for card in facts.approvals:
        blocked = card.invalid_binding or not card.view or card.view.get('blocked')
        stale = card.source_current is False or card.regression_review is not None and (
            card.regression_review != reviewed or 'regression' in facts.stale_reviews)
        revision = card.regression_review[0] if card.regression_review else None
        yield Subject(target(card.kind, 'approval', card.check_id or card.round_id, revision,
                             card.round_id, card.regression_review),
                      'stale' if stale else 'blocked' if blocked else 'confirmation', card.flows)
    if facts.annotation:
        task = facts.annotation
        yield Subject(target('annotation', 'task', task['job_ref']), task['status'], cancelable=True,
                      cancel_requested=task['status'] == 'canceling')
    if w.focus or w.training and w.training.experiment_id:
        model = w.focus[1] if w.focus else w.training.experiment_id
        yield Subject(target('training', 'archive', model), 'archived')
    if facts.plan:
        plan = facts.plan
        doc = plan['document']
        yield Subject(target('plan', 'step', doc.get('plan_id') or sid, plan['revision'], plan['step']),
                      step_state(plan))
    yield Subject(target('session', 'session', sid), 'open')
    for domain, source in _INPUTS:
        if (domain, source) == ('study', 'training'):
            yield Subject(target(domain, 'entry', source, w.training_revision), 'entry')
        else:
            yield Subject(target(domain, 'entry', source), 'entry')


@dataclass(frozen=True)
class WorkItem:
    domain: str
    reference: str
    status: str
    revision: int | None = None
    cancel_requested: bool = False


def work_items(facts: 'SessionFacts'):
    """Keep the existing display contract independent of eligibility for a new claim."""
    pending, running = [], []
    for node in subjects(facts):
        if node.target.kind not in ('task', 'draft', 'approval'):
            continue
        decision = _inspect(node)
        t, state = decision.target, decision.status
        if t.kind == 'task':
            if state in (*_LIVE, 'cancel_requested'):
                running.append(WorkItem(t.domain, t.reference, node.state, t.revision, state == 'cancel_requested'))
            elif state == 'needs_reconciliation':
                pending.append(WorkItem(t.domain, t.reference, 'check', t.revision))
        elif t.kind in ('draft', 'approval') and state in ('input','review','confirmation','check','blocked','stale'):
            if state == 'stale':
                if t.kind != 'approval':
                    continue
                state = 'confirmation'  # The old card remains visible, never executable.
            revision = None if t.kind == 'approval' or t.domain in ('csv', 'intake') else t.revision
            pending.append(WorkItem(t.domain, t.reference, state, revision))
    return pending, running


def _busy(facts, domain):
    """Only tasks sharing this editable slot can prevent changes to it."""
    w = facts.workflow
    if domain in ('training', 'study'):
        return bool(w.training and w.training.run_status in _LIVE or
                    any(t.domain in ('training', 'study') and t.status in _LIVE for t in w.tasks))
    if domain == 'inference':
        return any(t.domain == 'inference' and t.status in _LIVE for t in w.tasks)
    if domain == 'sampling':
        return w.sampling in _LIVE or any(t.domain == domain and t.status in _LIVE for t in facts.operations)
    if domain == 'annotation':
        return bool(facts.annotation and facts.annotation['status'] in _LIVE)
    if domain == 'regression':
        return bool(facts.regression and facts.regression[1] in _LIVE)
    return False


def _options(node):
    t, state = node.target, node.state
    if t.kind == 'session':
        return ('chat', 'history')
    if t.kind == 'entry':
        return ('prepare',)
    if t.kind == 'step':
        return ('inspect', 'next') if state == 'waiting' else ('inspect',)
    if t.kind == 'archive':
        return ('inspect', 'result')
    if t.kind == 'task':
        phase = task_phase(state, node.cancel_requested)
        if phase in _LIVE and node.cancelable:
            return ('inspect', 'cancel')
        if phase == 'needs_reconciliation':
            return ('inspect', 'check')
        if phase == 'succeeded':
            return ('inspect', 'result', 'adopt') if t.domain == 'study' else ('inspect', 'result')
        if phase == 'completed':
            return ('inspect', 'check')
        if phase in ('failed', 'interrupted', 'cancelled'):
            if t.domain == 'regression':
                return ('inspect', 'review')
            if t.domain == 'annotation':
                return ('inspect', 'preview_retry')
        return ('inspect',)
    if t.kind == 'approval':
        return ('inspect', 'reject', 'confirm', 'submit')
    if state == 'closed':
        return ('inspect', 'resume') if t.domain == 'training' else ('inspect',)
    if state in ('stale','failed','cancelled'):
        return ('inspect',)
    if state == 'imported':
        return ('inspect', 'annotate')
    if state == 'check' and t.domain == 'intake':
        return ('inspect', 'check', 'edit', 'close')
    if state == 'check':
        return ('inspect', 'check')
    options = ['inspect', 'edit']
    if t.domain in ('training','study','inference','configuration','intake'):
        options.append('close')
    if state == 'review':
        options.append('accept_changes' if t.domain == 'configuration' and t.binding[0] == 'pending_review'
                       else 'review')
    if state == 'input':
        options.append('review')
    if state == 'confirmation':
        options.extend(('confirm', 'submit'))
    return tuple(options)


def _inspect(node):
    """Expose the observed state even when inspection is the only safe action."""
    t = node.target
    state = task_phase(node.state, node.cancel_requested) if t.kind == 'task' else node.state
    recovery = ()
    if t.kind == 'task':
        if state in ('needs_reconciliation', 'completed'):
            recovery = ('check',)
        elif state == 'succeeded':
            recovery = ('result',)
        elif state in ('failed', 'cancelled', 'interrupted'):
            recovery = {'training': ('edit', 'review'), 'study': ('resume',),
                        'inference': ('prepare', 'review'), 'regression': ('review',),
                        'annotation': ('preview_retry',), 'sampling': ('prepare',)}.get(t.domain, ())
    return Decision('inspect', t, 'available', 'READ_ONLY', status=state, recovery=recovery)


def _evaluate(facts, node, action, evidence, expected_plan, original=None):
    t, state = node.target, node.state
    if evidence and evidence.target != t and action in ('submit', 'confirm', 'accept_changes'):
        return Decision(action, t, 'blocked', 'REVIEW_STALE', recovery=('inspect',))
    evidence = evidence if evidence and evidence.target == t else Evidence(t)

    def result(phase, reason, **fields):
        return Decision(action, t, phase, reason, **fields)

    def blocked(reason, *recovery):
        return result('blocked', reason, recovery=recovery)

    if action == 'inspect' and action in _options(node):
        return _inspect(node)
    if action in ('chat', 'history') and action in _options(node):
        return result('available', 'READ_ONLY')
    if action == 'next' or action in ('submit', 'confirm') and node.flows:
        if (original and original.release != t.release or evidence.target.release != t.release
                or expected_plan is not UNBOUND and expected_plan != facts.plan):
            return blocked('PLAN_REPLACED', 'inspect')
    if (action in ('prepare', 'resume', 'adopt', 'edit', 'review', 'confirm', 'submit')
            and t.kind in ('entry', 'draft', 'task') and _busy(facts, t.domain)):
        return blocked('TASK_IN_PROGRESS', 'inspect')
    if t.kind == 'entry' and action == 'prepare':
        checks = dict(evidence.checks)
        if t.domain == 'regression' and facts.regression and facts.regression[1] == 'needs_reconciliation':
            return blocked('TASK_NEEDS_RECONCILIATION', 'check')
        if (t.domain, t.reference) == ('study', 'training'):
            training = facts.workflow.training
            if training and not training.active:
                return blocked('DRAFT_CLOSED', 'resume')
            if training and 'training_input' in facts.workflow.training_missing:
                checks['training_input'] = False
            if not training and 'experiment_dialogue' in facts.workflow.tables:
                checks['training_input'] = False
        missing, unchecked = check_inputs(t.domain, t.reference, **checks)
        if missing:
            return result('needs_input', 'INPUT_REQUIRED', missing=missing, unchecked=unchecked,
                          recovery=('prepare',))
        return result('domain_check' if unchecked else 'reviewable',
                      'VERIFY_INPUTS' if unchecked else 'INPUTS_PRESENT', unchecked=unchecked)
    if t.kind == 'step' and action == 'next':
        if facts.approvals or _busy(facts, 'training') or _busy(facts, 'inference'):
            return blocked('PLAN_BUSY', 'inspect')
        if state != 'waiting':
            return blocked('PLAN_FINISHED' if state == 'last' else 'STEP_NOT_COMPLETE', 'inspect')
        return result('awaiting_confirmation', 'NEXT_STEP_CONFIRMATION', requires_confirmation=True)
    if t.kind == 'task':
        phase = task_phase(state, node.cancel_requested)
        if action not in _options(node):
            return blocked('TASK_' + phase.upper(), *_options(node))
        if action == 'adopt':
            if evidence.checks.get('result_evidence') is False:
                return blocked('RESULT_UNVERIFIED', 'inspect')
            valid = evidence.checks.get('valid_candidate')
            study = facts.workflow.latest_study
            if valid is False or study and study.study_id == t.reference and study.candidate_count == 0:
                return blocked('STUDY_CHOICE_INVALID', 'result')
            return result('domain_check', 'ADOPT_TO_DRAFT', unchecked=() if valid else ('valid_candidate',),
                          recovery=('review',), requires_confirmation=True)
        if action == 'check':
            return result('available', 'CHECK_ORIGINAL_TASK')
        if action == 'preview_retry':
            return result('domain_check', 'VERIFY_RETRY_MEMBERS', unchecked=('retry_members',))
        if action == 'cancel':
            return result('domain_check', 'CHECK_LIVE_TASK')
    if action == 'result' and t.kind in ('task', 'archive'):
        if evidence.checks.get('result_evidence') is False:
            return blocked('RESULT_UNVERIFIED', 'inspect')
        if evidence.checks.get('result_evidence') is True:
            return result('available', 'RESULT_VERIFIED')
        return result('domain_check', 'VERIFY_RESULT', unchecked=('result_evidence',))
    if action == 'reject' and t.kind == 'approval':
        return result('domain_check', 'REJECT_ORIGINAL_CARD')
    if state == 'blocked':
        return blocked('CARD_BLOCKED', 'reject')
    if state == 'stale':
        return blocked('REVIEW_STALE', 'reject' if t.kind == 'approval' else 'inspect')
    if state == 'closed' and action != 'resume':
        return blocked('DRAFT_CLOSED', *_options(node))
    if action == 'accept_changes' and action in _options(node):
        draft = facts.configuration
        issue = proposal_issue(draft.status != 'cancelled', draft.proposal is not None)
        if issue:
            return blocked(issue, 'inspect')
        if not evidence.independent_confirmation:
            return result('awaiting_confirmation', 'PROPOSAL_CONFIRMATION_REQUIRED', requires_confirmation=True)
        return result('domain_check', 'VERIFY_PROPOSAL_REVISION', recovery=('review',))
    if action in ('submit', 'confirm', 'review') and state == 'input':
        missing = {'training': facts.workflow.training_missing,
                   'inference': facts.workflow.inference_missing}.get(t.domain)
        return result('needs_input', 'DRAFT_INCOMPLETE', missing=missing or ('draft_inputs',), recovery=('edit',))
    if action in ('submit', 'confirm') and state == 'review':
        return blocked('REVIEW_REQUIRED', 'accept_changes' if 'accept_changes' in _options(node) else 'review')
    if action not in _options(node):
        return blocked('ACTION_UNAVAILABLE', *_options(node))
    if action == 'annotate':
        missing, _ = check_inputs('annotation', 'workspace', images=bool(facts.workflow.intake.imported_count))
        if missing:
            return result('needs_input', 'NO_IMPORTED_IMAGES', missing=missing)
        return result('domain_check', 'VERIFY_ANNOTATION_SCOPE')
    if action == 'review':
        if t.domain == 'training' and facts.workflow.preview:
            return blocked('STUDY_PREVIEW_PENDING', 'inspect')
        return result('reviewable', 'VERIFY_DRAFT', unchecked=('domain_inputs',))
    if action == 'resume':
        return result('domain_check', 'RESUME_TO_DRAFT', recovery=('edit', 'review'), requires_confirmation=True)
    if action == 'check':
        return result('available', 'MANUAL_CHECK')
    if action in ('confirm', 'submit'):
        checks = evidence.checks
        if t.kind == 'draft' and t.domain in facts.stale_reviews:
            checks = {**checks, 'model_current' if t.domain == 'inference' else 'source_current': False}
        if evidence.checks.get('unconsumed') is False:
            return blocked('REVIEW_CONSUMED', 'inspect')
        if checks.get('source_current') is False or checks.get('model_current') is False:
            return blocked('REVIEW_STALE', 'reject' if t.kind == 'approval' else 'edit')
        for flow in node.flows:
            gate = permission(facts.plan, flow, expected=expected_plan)
            if not gate.allowed:
                if gate.state == 'waiting' and step_state(facts.plan) == 'waiting':
                    return blocked('PLAN_WAITING', 'inspect', 'next')
                return blocked('PLAN_' + gate.state.upper(), 'inspect')
        if t.domain == 'sampling' and not t.binding[0]:
            return blocked('REVIEW_REQUIRED', 'edit')
        if node.exploratory and not evidence.exploratory_confirmation:
            return result('awaiting_confirmation', 'EXPLORATORY_CONFIRMATION_REQUIRED',
                          requires_confirmation=True, recovery=('confirm',))
        if action == 'confirm' or not evidence.independent_confirmation:
            return result('awaiting_confirmation', 'INDEPENDENT_CONFIRMATION_REQUIRED',
                          requires_confirmation=True, recovery=('confirm',))
        # Only the domain can check the live request, consumed proof, source/model
        # fingerprints, project, idempotency and CAS inside its own transaction.
        required = ('unconsumed', 'source_current') if t.kind == 'draft' else ('unconsumed',)
        if 'inference' in node.flows:
            required += ('model_current',)
        _, unchecked = _requirements(required, evidence.checks)
        return result('eligible_for_claim', 'DOMAIN_RECHECK_REQUIRED', unchecked=unchecked + ('transaction',))
    return result('domain_check', 'DOMAIN_RECHECK_REQUIRED')


def _candidates(facts, domain):
    for node in subjects(facts):
        if domain is None or domain == node.target.domain or (
                node.target.kind == 'approval' and domain in node.flows):
            yield node


def list_actions(facts: 'SessionFacts', *, domain=None, evidence=None, expected_plan=UNBOUND):
    """Include unavailable candidates with their reason, e.g. a blocked legacy approval."""
    return tuple(_evaluate(facts, node, action, evidence, expected_plan)
                 for node in _candidates(facts, domain)
                 for action in _options(node))


def decide(facts: 'SessionFacts', action, target=None, *, domain=None, evidence=None, expected_plan=UNBOUND):
    """A stale explicit target never falls through to another draft or a newer review."""
    candidates = list(_candidates(facts, domain))
    matches = [node for node in candidates
               if (node.target == target if target is not None else action in _options(node))]
    if not matches and target is None and action == 'next':
        matches = [node for node in candidates if node.target.kind == 'step']
    if not matches and target is None and domain and action in ('review', 'confirm', 'submit'):
        # Explain why a named draft cannot yet be submitted without letting
        # incomplete drafts compete with a bare confirmation of another card.
        matches = [node for node in candidates if node.target.kind == 'draft']
        if not matches:
            matches = [node for node in candidates if node.target.kind == 'task']
    if not matches:
        return Decision(action, target, 'blocked', 'TARGET_STALE' if target else 'TARGET_REQUIRED',
                        recovery=('inspect',))
    if not unique_target(matches):
        return Decision(action, None, 'choose', 'TARGET_AMBIGUOUS',
                        choices=tuple(n.target for n in matches))
    return _evaluate(facts, matches[0], action, evidence, expected_plan, original=target)
