"""Read one session at one SQLite revision. Evidence here never grants execution."""
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING

from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments.session_state import TaskFact, WorkflowFacts, read_workflow_in
from . import step_plan
from .local_admin import local_hint
from .tool_policy import V2_POLICIES
from .regression_admission import EXECUTE, numerical_flow
from .workflow_rules import regression_review

if TYPE_CHECKING:
    from spectrumagent.clarification.schema import Draft


@dataclass(frozen=True)
class Approval:
    round_id: str
    check_id: str | None
    kind: str
    view: dict | None
    regression_review: tuple | None = None
    flows: tuple[str, ...] = ()
    invalid_binding: bool = False
    source_current: bool | None = None


@dataclass(frozen=True)
class SessionFacts:
    workflow: WorkflowFacts
    approvals: tuple[Approval, ...]
    configuration: 'Draft | None'
    configuration_task: str | None
    regression: tuple | None
    operations: tuple[TaskFact, ...]
    annotation: dict | None
    plan: dict | None
    request: dict | None
    answer_result: str | None
    watermark: int
    stale_reviews: frozenset[str] = frozenset()


def approval_in(db, store, row, check):
    """One display card. Keep blocked references visible, including legacy incomplete rounds."""
    calls = json.loads(row['calls_json'] or '[]')
    review = None
    invalid_binding = False
    source_current = None
    if row['status'] == 'plan_check':
        effective, _ = store.effective_calls_in(db, row['id'], calls)
        view = dict(kind='plan', plan_id=row['id'], reason='恢复的执行计划，批准前将重新核验',
                    steps=[dict(seq=i, tool=c['name'], summary={}, gpu=False, estimate_ms=None)
                           for i, c in enumerate(effective, 1)])
        references = [c['arguments'] for c in effective]
        flows = tuple(dict.fromkeys(flow for c in effective
                                    if (flow := numerical_flow(c['name'], c['arguments']))))
        bindings = [regression_review(c['name'], c['arguments']) for c in effective if c['name'] == EXECUTE]
        if bindings:
            review = bindings[0]
            invalid_binding = not review or any(binding != review for binding in bindings)
    else:
        if not check:
            return Approval(row['id'], None, 'plan', dict(kind='plan', plan_id=row['id'], steps=[],
                            blocked=True, reason='旧确认缺少对应步骤，请拒绝后重新审阅。'))
        if 'arguments_json' in row:
            step = row['tool'], row['result_summary'], row['arguments_json']
        else:
            step = db.execute("""SELECT tool,result_summary,arguments_json FROM agent_step
                WHERE id=? AND session_id=? AND round_id=? AND status='human_check_pending'""",
                (check, row['session_id'], row['id'])).fetchone()
        if not step:
            return Approval(row['id'], check, 'human_check', None)
        summary = {k:v for k,v in json.loads(step[1] or '{}').items() if k in {
            'cube_id','revision','class_code','overwrite','dataset_version_id','available_members',
            'total_members','availability_checked_at'}}
        view = dict(kind='human_check', check_id=check, tool=step[0], summary=summary,
                    reason='恢复的待确认操作，批准前将重新核验')
        references = json.loads(step[2] or '{}')
        if not step[2]:
            view.update(blocked=True, reason='原确认缺少操作参数，请拒绝后重新审阅。')
        review = regression_review(step[0], references)
        invalid_binding = step[0] == EXECUTE and review is None
        flow = numerical_flow(step[0], references)
        flows = (flow,) if flow else ()
        if flow and step[2]:
            from spectrumagent.review_sources import numerical_approval_current
            source_current = numerical_approval_current(db, row['session_id'], check, step[0], references)
            if source_current is False:
                view.update(blocked=True, reason='原数值卡的输入已变化或缺少来源绑定，请拒绝后重新审阅。')
    for call in calls:
        if hint := local_hint(call['name']):
            view.update(blocked=True, reason='请拒绝这张旧卡。' + hint)
            break
        if call['name'] not in V2_POLICIES:
            view.update(blocked=True, reason='原计划包含已停用的工具，请拒绝旧卡后重新审阅。')
            break
    else:
        try:
            projects.check_document(db, references)
        except DataError:
            view.update(blocked=True, reason='资源归属或引用已变化，原确认不可执行；请拒绝旧操作后重新建立并审阅方案。')
    return Approval(row['id'], check, view['kind'], view, review, flows, invalid_binding, source_current)


def _history_in(db, workflow):
    sid, tables = workflow.session_id, workflow.tables
    request, result, watermark = None, None, 0
    if 'agent_session_request' in tables:
        row = db.execute("""SELECT request_id,status,boot_id,events_complete,created_at FROM agent_session_request
            WHERE session_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1""", (sid,)).fetchone()
        if row:
            request = dict(zip(('request_id','status','boot_id','events_complete','created_at'), row))
    if 'agent_session_event' in tables:
        watermark = db.execute('SELECT COALESCE(MAX(seq),0) FROM agent_session_event WHERE session_id=?',
                               (sid,)).fetchone()[0]
        if request and request['events_complete']:
            # An answer belongs to its own request, even if a worker settled later.
            event = db.execute("""SELECT json_extract(payload_json,'$.task_result')
                FROM agent_session_event WHERE session_id=? AND request_id=? AND kind IN ('done','clarify')
                AND origin='live' AND json_valid(payload_json) ORDER BY seq DESC LIMIT 1""",
                (sid, request['request_id'])).fetchone()
            result = event[0] if event else None
    return request, result, watermark


def _regression_in(db, workflow, plans):
    if 'agent_regression_plan' not in workflow.tables:
        return None
    row = db.execute("""SELECT revision,status,digest,run_id FROM agent_regression_plan
        WHERE session_id=?""", (workflow.session_id,)).fetchone()
    if not row:
        return None
    revision, status, digest, run = row
    if status == 'reviewed' and not digest:
        status = 'draft'
    if status == 'running':
        if plans is None or 'training_run' not in workflow.tables:
            status = 'needs_reconciliation'
        else:
            # The normal form read may reconcile. Use only its read-only evidence check.
            try:
                status = plans.status_in(db, workflow.session_id)
            except DataError:
                status = 'needs_reconciliation'
    return revision, status, digest, run


def _operations_in(db, workflow, draft):
    tables, sid = workflow.tables, workflow.session_id
    if 'business_operation' not in tables:
        return (), None
    task_ref = draft.problem.task_ref if draft and draft.problem else None
    active = "(o.status IN ('registered','running','needs_reconciliation') OR o.operation_id=?)"
    params = (sid, task_ref)
    if 'business_operation_intent' in tables:
        sql = f"""SELECT o.operation_id,o.status,i.execution_ref,
                CASE WHEN json_valid(i.document_json) THEN json_extract(i.document_json,'$.intent.draft') END
            FROM business_operation o LEFT JOIN business_operation_intent i USING(operation_id)
            WHERE o.owner_session_id=? AND (i.operation_id IS NULL OR (i.session_id=? AND i.project_id=?))
            AND ({active} OR (? IS NOT NULL AND json_valid(i.document_json)
                AND json_extract(i.document_json,'$.intent.draft.draft_id')=?))"""
        identifier = draft.scope.draft_id if draft else None
        params = (sid, sid, workflow.project_id, task_ref, identifier, identifier)
    else:
        sql = f"""SELECT o.operation_id,o.status,NULL,NULL FROM business_operation o
                  WHERE o.owner_session_id=? AND {active}"""
    csv_operations = {operation for _, _, operation in workflow.csv_bindings.values()}
    tasks, bound = [], None
    for ref, status, execution, raw in db.execute(sql, params):
        binding = json.loads(raw) if raw else {}
        if not isinstance(binding, dict):
            binding = {}
        current = draft and binding == dict(draft_id=draft.scope.draft_id, revision=draft.revision,
            provider_id=draft.provider_id, field_version=draft.field_version)
        if current or task_ref == ref:
            bound = ref
        if execution and execution == workflow.sampling_operation:
            domain = 'sampling'
        elif execution in csv_operations:
            domain = 'csv'
        elif current:
            domain = 'configuration'
        else:
            domain = 'operation'
        tasks.append(TaskFact(domain, ref, status, binding.get('revision')))
    return tuple(tasks), bound


def _classification_in(db, workflow):
    if 'training_job' not in workflow.tables:
        return ()
    rows = db.execute("""SELECT id,json_extract(snapshot,'$.status'),json_extract(snapshot,'$.cancel_requested'),
        json_extract(snapshot,'$.cancelable')
        FROM training_job WHERE owner=? AND json_valid(snapshot)
        AND json_extract(snapshot,'$.status') IN ('queued','running')""", (workflow.session_id,))
    return tuple(TaskFact('classification', ref, status, cancel_requested=bool(cancel), cancelable=bool(cancelable))
                 for ref, status, cancel, cancelable in rows if projects.owned(db, 'training_job', ref))


def read_session_in(db, store, sid, *, drafts=None, plans=None, include_document=False):
    """Caller owns the transaction. All persisted fields use its project and session."""
    workflow = read_workflow_in(db, sid, include_document=include_document)
    tables = workflow.tables
    draft = None
    if {'configuration_draft_active','configuration_draft'} <= tables:
        if drafts is not None:
            draft = drafts.active_slot(db, workflow.project_id, sid)
        else:
            from spectrumagent.clarification.store import DraftService
            draft = DraftService.read_active_in(db, workflow.project_id, sid)
    operations, bound = _operations_in(db, workflow, draft)
    operations += _classification_in(db, workflow)
    approvals = ()
    if {'agent_round','agent_step'} <= tables:
        approvals = tuple(approval_in(db, store, row, row['check_id'])
                          for row in store._pending_rows(db, sid, display=True))
    annotation = None
    if 'annotation_preparation' in tables and {'owner_session','progress'} <= {
            col[1] for col in db.execute('PRAGMA table_info(annotation_preparation)')}:
        from spectrumagent.annotation.progress import owned_progress_in
        annotation = owned_progress_in(db, sid)
    request, result, watermark = _history_in(db, workflow)
    from spectrumagent.review_sources import stale_reviews
    regression = _regression_in(db, workflow, plans)
    return SessionFacts(workflow=workflow, approvals=approvals, configuration=draft,
                        configuration_task=bound, regression=regression,
                        stale_reviews=stale_reviews(db,workflow,regression),
                        operations=operations, annotation=annotation, plan=step_plan.read_in(db, sid),
                        request=request, answer_result=result, watermark=watermark)


def machine_facts(machine, *, include_document=False, query=False):
    """Use only for read-side advice. Claims reread narrow facts in their own transaction."""
    from backend.database import connect_database
    tools = machine.tools
    with connect_database(machine.store.database) as db:
        if query:
            db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        if query:
            # No approval reconstruction, input verification or numerical plan recovery.
            import sqlite3
            try:
                workflow = read_workflow_in(db, machine.session_id)
            except (sqlite3.OperationalError, ValueError, TypeError, KeyError):
                projects.require(db, 'session', machine.session_id)
                workflow = WorkflowFacts(projects.current(db), machine.session_id, set())
            return SessionFacts(workflow, (), None, None, None, (), None, None, None, None, 0)
        return read_session_in(db, machine.store, getattr(tools, 'training_target', machine.session_id),
            drafts=getattr(tools, 'clarification_drafts', None),
            plans=getattr(getattr(tools, 'base', tools), 'regression_plans', None),
            include_document=include_document)
