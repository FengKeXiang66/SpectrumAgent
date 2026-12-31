"""Session-local projections. No artifact or input files are opened by snapshot()."""
from dataclasses import dataclass, field
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.workflow_rules import inference_missing, study_exploratory, training_inspectable, training_missing


class Confirmation(BaseModel):
    kind: Literal['study', 'inference', 'experiment']
    revision: int
    review_token: str


class TrainingDraft(BaseModel):
    review_token: str | None = None
    task_type: Literal['classification','regression'] = 'classification'
    active: bool
    revision: int
    ready: bool
    awaiting_edit: bool = False
    has_preprocessing: bool
    needs_test: bool
    input_kind: str | None
    run_status: str
    experiment_id: str | None
    task_id: str | None


class Study(BaseModel):
    study_id: str
    status: str
    preview_pending: bool
    candidate_count: int | None
    exploratory: bool = False


class Inference(BaseModel):
    review_token: str | None = None
    cancel_requested: bool = False
    active: bool
    revision: int
    ready: bool
    run_status: str
    run_id: str | None
    envi: bool = False


class CsvImport(BaseModel):
    pending: bool
    ready: bool
    source_ref: str
    table_id: str | None
    operation_ref: str | None
    review_token: str | None


class Intake(BaseModel):
    intake_id: str
    stage: str
    imported_count: int
    ready_count: int
    paired_count: int
    missing_labels: list[str]


class WorkflowState(BaseModel):
    sampling: Literal['review','running','succeeded','failed'] | None = None
    stage: Literal['sampling_review','sampling_running','empty', 'data_intake', 'csv_review', 'csv_imported', 'training_draft_incomplete',
                   'training_draft_ready', 'training_running', 'study_preview', 'study_running',
                   'study_completed', 'experiment_archived', 'inference_draft_incomplete',
                   'inference_draft_ready', 'inference_running', 'inference_completed'] = 'empty'
    active_confirmation: Confirmation | None = None
    training_draft: TrainingDraft | None = None
    training_reset_revision: int | None = None
    study: Study | None = None
    inference: Inference | None = None
    csv_import: CsvImport | None = None
    data_intake: Intake | None = None
    latest_experiment_id: str | None = None


class ActionTarget(BaseModel):
    domain: str
    kind: str
    reference: str | None
    revision: int | None
    label: str


class ActionHint(BaseModel):
    action: str
    phase: str
    reason: str
    note: str
    missing: list[str]
    unchecked: list[str]
    requires_confirmation: bool
    recovery: list[str]


class ObjectActions(ActionTarget):
    status: str | None
    note: str
    primary: str
    actions: list[ActionHint]


class WorkflowActions(BaseModel):
    objects: list[ObjectActions]
    choices: list[ActionTarget]
    selection: ActionHint | None = None


class SessionWorkflowResponse(BaseModel):
    model_config = ConfigDict(extra='allow')
    workflow_state: WorkflowState
    workflow_actions: WorkflowActions | None = None


def initialize(db):
    # Study and inference originally only recorded their lifecycle in status.json.
    db.execute("""CREATE TABLE IF NOT EXISTS study_task (
        study_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_session(id),
        status TEXT NOT NULL, started_at REAL NOT NULL, candidate_count INTEGER, revision INTEGER)""")
    db.execute('CREATE INDEX IF NOT EXISTS study_task_owner ON study_task(session_id,started_at)')
    existing = {r[1] for r in db.execute('PRAGMA table_info(study_task)')}
    for field, sql_type in (('executor','TEXT'),('cancel_requested','INTEGER NOT NULL DEFAULT 0')):
        if field not in existing:
            db.execute(f'ALTER TABLE study_task ADD COLUMN {field} {sql_type}')
    db.execute("""CREATE TABLE IF NOT EXISTS experiment_inference_task (
        run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_session(id),
        model_id TEXT NOT NULL, status TEXT NOT NULL)""")
    columns = {r[1] for r in db.execute('PRAGMA table_info(experiment_inference_task)')}
    for name, kind in (('executor','TEXT'), ('project_id','TEXT'), ('revision','INTEGER'), ('review_turn','TEXT'),
                       ('request_id','TEXT'), ('confirm_turn','TEXT'), ('started_at','REAL'), ('state_json','TEXT')):
        if name not in columns:
            db.execute(f'ALTER TABLE experiment_inference_task ADD COLUMN {name} {kind}')
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS inference_request
        ON experiment_inference_task(session_id,request_id) WHERE request_id IS NOT NULL""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS inference_review
        ON experiment_inference_task(session_id,revision,review_turn) WHERE review_turn IS NOT NULL""")


def inference_receipt(db, owner, *, request=None, turn=None, revision=None, token=None):
    """Look up an admitted request, or the exact submitted card still on this draft."""
    if not (request or turn or token):
        return None
    row = db.execute("""SELECT t.run_id,t.model_id,t.status,t.revision,t.review_turn,
        CASE WHEN json_valid(t.state_json) THEN json_extract(t.state_json,'$.cancel_requested') END
        FROM experiment_inference_task t JOIN agent_session s ON s.id=t.session_id
        WHERE t.session_id=? AND t.project_id=s.project_id AND t.project_id=?
        AND (t.request_id=? OR (t.request_id IS NULL AND ? IS NULL AND t.confirm_turn=?)
            OR (t.revision=? AND t.review_turn=? AND EXISTS (
                SELECT 1 FROM inference_draft d WHERE d.session_id=t.session_id AND d.active=0
                AND d.run_id=t.run_id AND d.revision=t.revision AND d.review_turn=t.review_turn
                AND json_extract(d.document_json,'$.model_id')=t.model_id)))
        ORDER BY t.request_id=? DESC LIMIT 1""",
        (owner, projects.current(db), request, request, turn, revision, token, request)).fetchone()
    if not row:
        return None
    projects.require(db, 'session', owner)
    projects.require(db, 'experiment', row[1])
    if token and (revision, token) != row[3:5]:
        raise projects.denied()
    return dict(inference_run_id=row[0], model_id=row[1], status=row[2], recovered=True,
                cancel_requested=bool(row[5] and row[2] in ('queued','running')))


def record_task(db, state):
    if 'study_id' in state:
        db.execute("""INSERT INTO study_task(study_id,session_id,status,started_at,candidate_count,revision)
            SELECT ?,id,?,?,?,? FROM agent_session WHERE id=?
            ON CONFLICT(study_id) DO UPDATE SET status=excluded.status
            WHERE study_task.session_id=excluded.session_id AND study_task.status!=excluded.status
            AND study_task.status IN ('queued','running') AND study_task.started_at=excluded.started_at
            AND study_task.revision IS excluded.revision AND excluded.status!='succeeded'""",
            (state['study_id'], state['status'], state['started_at'], state.get('candidate_count'),
             state.get('revision'), state['session_id']))
    else:
        # Only the worker can promote a claimed task to success. Recovery can
        # index a validated legacy archive or settle a stranded live record.
        if (state['status'] not in ('succeeded','failed','cancelled','interrupted')
                or not projects.owned(db, 'experiment', state['model_id'])):
            return
        return db.execute("""INSERT INTO experiment_inference_task
            (run_id,session_id,model_id,status,project_id,started_at,state_json)
            SELECT ?,id,?,?,project_id,?,? FROM agent_session WHERE id=? AND project_id=?
            ON CONFLICT(run_id) DO UPDATE SET status=excluded.status,state_json=excluded.state_json,
                project_id=excluded.project_id,started_at=excluded.started_at
            WHERE experiment_inference_task.session_id=excluded.session_id
            AND experiment_inference_task.model_id=excluded.model_id
            AND (experiment_inference_task.project_id IS NULL OR experiment_inference_task.project_id=excluded.project_id)
            AND (experiment_inference_task.started_at IS NULL OR experiment_inference_task.started_at=excluded.started_at)
            AND experiment_inference_task.status IN ('queued','running') AND excluded.status!='succeeded'""",
            (state['run_id'], state['model_id'], state['status'], state.get('started_at'), json.dumps(state),
             state['owner_session_id'], projects.current(db))).rowcount


def update_task(database, state, *, claim=None, publish=None, members=None):
    with connect_database(database) as db:
        if claim is None:
            record_task(db, state)
            return
        db.execute('BEGIN IMMEDIATE')
        if not claim.matches('study', state):
            return False
        if state['status'] == 'running' and db.execute("""SELECT 1 FROM study_task
                WHERE study_id=? AND session_id=? AND revision=? AND started_at=? AND status='running'""",
                (claim.task_id, state['session_id'], claim.revision, claim.started_at)).fetchone():
            if publish:
                publish()
            return True
        changed = db.execute("""UPDATE study_task SET status=? WHERE study_id=? AND session_id=?
            AND revision=? AND started_at=? AND status IN ('queued','running')
            AND (? != 'succeeded' OR status='running')""",
            (state['status'], claim.task_id, state['session_id'], claim.revision, claim.started_at, state['status']))
        if changed.rowcount:
            if publish:
                publish()
            if state.get('result_sha256') and projects.owned(db, 'study', claim.task_id):
                if state['status'] == 'succeeded' and members is not None and publish:
                    from .sources import study_result
                    study_result(db, state, members)
                claim.complete(db, state)
        return bool(changed.rowcount)


def restore_tasks(database, states):
    # Reuse the service's startup scan. Do not hold a write lock while reading files.
    settled = set()
    if states:
        with connect_database(database) as db:
            for state in states:
                if record_task(db, state) and 'run_id' in state:
                    settled.add(state['run_id'])
    return settled


def missing_labels(db, project_id, pairs):
    known = {value.casefold() for row in db.execute(
        'SELECT code,name FROM label WHERE project_id=? AND deleted_at IS NULL', (project_id,)) for value in row}
    missing = {}
    for pair in pairs:
        for name in pair['labels']:
            if name.casefold() not in known:
                missing.setdefault(name.casefold(), name)
    return sorted(missing.values(), key=str.casefold)


def candidate_count(options):
    pls = len(options.get('components', [])) if {'plsda','plsr'}.intersection(options.get('model_kinds', ['plsda'])) else 0
    return len(options.get('preparations', [])) * (pls + len(options.get('other_models', [])))


def _intake_document(db, sid):
    row = db.execute('SELECT document_json FROM dataset_intake WHERE session_id=?', (sid,)).fetchone()
    return json.loads(row[0]) if row else None


def _intake(db, sid, project_id, *, document=None, tables=None):
    from spectrumagent.agent.llm import ABSOLUTE_FRAGMENT
    state = document if document is not None else _intake_document(db, sid)
    if not state:
        return None
    ids = state['imported_ids']
    evidence = {'annotation_confirmation_state','annotation_draft','annotation_version',
                'annotation_review_open','dataset_registry'}
    ready = db.execute("""SELECT count(*) FROM annotation_confirmation_state c
        JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
        JOIN annotation_version v ON v.id=c.annotation_version_id JOIN dataset_registry r ON r.id=c.cube_id
        WHERE v.labeled_pixels>0 AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id) AND r.project_id=? AND c.cube_id IN (SELECT value FROM json_each(?))""",
        (project_id, json.dumps(ids))).fetchone()[0] if ids and (tables is None or evidence <= tables) else 0
    missing = missing_labels(db, project_id, state['pairs']) if (state['stage'] in ('review', 'imported')
        and state['pairs'] and (tables is None or 'label' in tables)) else []
    return Intake(intake_id=state['id'], stage=state['stage'], imported_count=len(ids), ready_count=ready,
                  paired_count=len(state['pairs']), missing_labels=[ABSOLUTE_FRAGMENT.sub('本地标签', s) for s in missing])


def _stage(s, *, interrupted_training=False, current_study=True):
    train, study, infer = s.training_draft, s.study, s.inference
    if train and train.run_status in ('queued', 'running'):
        return 'training_running'
    if study and study.status in ('queued', 'running'):
        return 'study_running'
    if infer and infer.run_status in ('queued', 'running'):
        return 'inference_running'
    if s.sampling in ('review','running'):
        return 'sampling_'+s.sampling
    if study and study.preview_pending:
        return 'study_preview'
    if infer and infer.active:
        return 'inference_draft_ready' if infer.ready else 'inference_draft_incomplete'
    # An interrupted task can leave its original draft editable. A new revision
    # or a fresh confirmation takes precedence over the focused inference again.
    if interrupted_training and train and train.active and not train.ready and infer and infer.run_status == 'succeeded':
        return 'inference_completed'
    if train and train.active and train.run_status == 'idle':
        return 'training_draft_ready' if train.ready else 'training_draft_incomplete'
    if s.csv_import and s.csv_import.pending:
        return 'csv_review'
    if s.data_intake and s.data_intake.stage not in ('cancelled', 'imported'):
        return 'data_intake'
    if infer and infer.run_status == 'succeeded':
        return 'inference_completed'
    if current_study and study and study.status == 'succeeded' and (not train or train.run_status == 'idle'):
        return 'study_completed'
    if s.latest_experiment_id:
        return 'experiment_archived'
    if s.csv_import:
        return 'csv_imported'
    return 'data_intake' if s.data_intake and s.data_intake.stage == 'imported' else 'empty'


def inference_confirmation(db, sid):
    row = db.execute("""SELECT c.flow,c.revision,c.plan_id,json_extract(d.document_json,'$.model_id')
        FROM experiment_confirmation c JOIN inference_draft d USING(session_id)
        WHERE c.session_id=? AND c.flow='inference' AND c.revision=d.revision AND c.plan_id=d.review_turn
        AND c.plan_id!='' AND d.active=1 AND d.run_id IS NULL AND d.reviewed_revision=d.revision
        AND CASE WHEN json_valid(d.review_json) THEN json_type(d.review_json,'$.config_sha256')='text'
            AND json_type(d.review_json,'$.model_sha256')='text' AND json_array_length(d.review_json,'$.files')>0
            AND json_type(d.review_json,'$.sources')='object' ELSE 0 END
        AND NOT EXISTS (SELECT 1 FROM experiment_inference_task t WHERE t.session_id=d.session_id
                        AND t.revision=d.revision AND t.review_turn=d.review_turn)""", (sid,)).fetchone()
    return row[:3] if row and projects.owned(db, 'experiment', row[3]) else None


def training_confirmation(db, sid):
    """Only an unclaimed review of the current, editable training revision is pending."""
    row = db.execute("""SELECT c.flow,c.revision,c.plan_id FROM experiment_confirmation c
        JOIN experiment_dialogue d ON d.session_id=c.session_id AND d.revision=c.revision
        WHERE c.session_id=? AND c.flow='experiment' AND d.active=1 AND d.run_status='idle'
        AND d.reviewed_revision=d.revision AND d.review_turn=c.plan_id AND c.plan_id!=''
        AND d.review_sources_json IS NOT NULL AND d.review_sources_json!=''
        AND json_extract(d.document_json,'$.resume_pending_revision') IS NOT d.revision
        AND NOT EXISTS (SELECT 1 FROM experiment_task t WHERE t.session_id=d.session_id AND t.revision=d.revision)
        AND NOT EXISTS (SELECT 1 FROM experiment_confirmation p WHERE p.session_id=d.session_id
                        AND p.flow='study' AND p.revision=d.revision)""", (sid,)).fetchone()
    return tuple(row) if row else None


LIVE = ('queued', 'running')


@dataclass(frozen=True)
class TaskFact:
    domain: str
    reference: str
    status: str
    revision: int | None = None
    cancel_requested: bool = False
    cancelable: bool | None = None


@dataclass
class WorkflowFacts:
    """Internal, session-scoped evidence. Never serialize this as a tool result."""
    project_id: str
    session_id: str
    tables: set[str]
    csv_bindings: dict[str, tuple[str, int, str]] = field(default_factory=dict)
    training: TrainingDraft | None = None
    training_document: dict | None = None
    training_sources: dict | None = None
    pairing_pending: bool = False
    pairing_ready: bool = False
    pairing_preview_id: str | None = None
    replay_id: str | None = None
    split_pending: bool = False
    split_available: bool = False
    training_revision: int = 0
    training_reset_revision: int | None = None
    training_missing: tuple[str, ...] = ()
    training_task: TaskFact | None = None
    preview: Study | None = None
    latest_study: Study | None = None
    study_revision: int | None = None
    inference: Inference | None = None
    inference_missing: tuple[str, ...] = ()
    inference_task: TaskFact | None = None
    focus: tuple | None = None
    tasks: list[TaskFact] = field(default_factory=list)
    sampling: str | None = None
    sampling_review: str | None = field(default=None, repr=False)
    sampling_operation: str | None = None
    sampling_draft: tuple[str, int] | None = None
    imports: list[CsvImport] = field(default_factory=list)
    intake: Intake | None = None
    intake_document: dict | None = None
    sampling_missing: str | None = None
    sampling_spec: dict | None = field(default=None, repr=False)
    patch_estimate: dict | None = field(default=None, repr=False)
    sampled_table: dict | None = field(default=None, repr=False)
    has_project_tables: bool = False
    has_saved_annotations: bool = False

    @property
    def training_needs_input(self):
        return bool(self.training_missing)

    @property
    def inference_needs_input(self):
        return bool(self.inference_missing)


def _training_in(db, facts, tables, include_document):
    sid = facts.session_id
    if include_document and 'experiment_pairing' in tables:
        pair = db.execute("""SELECT json_extract(report_json,'$.training_split_id'),
            json_array_length(report_json,'$.issues')=0 AND
            (SELECT count(DISTINCT json_extract(value,'$.role')) FROM json_each(report_json,'$.pairs')
             WHERE json_extract(value,'$.role') IN ('训练','测试'))=2,
            json_extract(report_json,'$.preview_id'), replay_id
            FROM experiment_pairing WHERE session_id=?""", (sid,)).fetchone()
        facts.pairing_pending = bool(pair and not pair[0])
        facts.pairing_ready = bool(pair and pair[1])
        if facts.pairing_ready:
            facts.pairing_preview_id, facts.replay_id = pair[2:]
    if include_document and 'experiment_pairing_intake' in tables:
        collecting = db.execute("""SELECT 1 FROM experiment_pairing_intake
            WHERE session_id=? AND json_extract(document,'$.listening')""", (sid,)).fetchone()
        if collecting:
            facts.pairing_pending, facts.pairing_ready = True, False
    if include_document and 'experiment_group_split' in tables:
        split = db.execute("""SELECT json_extract(document,'$.saved') FROM experiment_group_split
            WHERE session_id=?""", (sid,)).fetchone()
        facts.split_available = bool(split)
        facts.split_pending = bool(split and not split[0])
    row = None
    if 'experiment_dialogue' in tables:
        row = db.execute("""SELECT revision,active,run_status,experiment_id,
            json_array_length(document_json,'$.preprocessing'),json_type(document_json,'$.test'),
            json_extract(document_json,'$.train.kind'),json_type(document_json,'$.csv_selection'),
            json_extract(document_json,'$.task_type'),json_type(document_json,'$.model'),
            json_extract(document_json,'$.resume_pending_revision'),
            json_extract(document_json,'$.test_usage'),
            CASE WHEN ? THEN document_json END, CASE WHEN ? THEN sources_json END, document_json='{}'
            FROM experiment_dialogue WHERE session_id=?""", (include_document, include_document, sid)).fetchone()
        if row:
            facts.training_revision = row[0]
            if include_document:
                facts.training_document = json.loads(row[-3])
                facts.training_sources = json.loads(row[-2])
            if row[-1]:
                # Revision zero only binds sources. A reset is a receipt, never a reviewable draft.
                if row[0] > 0 and row[1] and row[2] == 'idle':
                    facts.training_reset_revision = row[0]
                row = None
    if 'experiment_task' in tables:
        for ref, status, rev, cancel, project in db.execute("""SELECT task_id,status,revision,
                CASE WHEN json_valid(snapshot) THEN json_extract(snapshot,'$.cancel_requested') END,
                CASE WHEN json_valid(snapshot) THEN json_extract(snapshot,'$._project') END
                FROM experiment_task WHERE session_id=? AND (revision=? OR status IN ('queued','running'))""",
                (sid, row[0] if row else None)):
            if project is not None and project != facts.project_id:
                continue
            task = TaskFact('training', ref, status, rev, bool(cancel and status in LIVE))
            facts.tasks.append(task)
            if row and row[0] == rev:
                facts.training_task = task
    if not row:
        return
    rev, active, status, experiment, processing, test, kind, csv, task_type, model, resume, test_usage = row[:12]
    if facts.training_task:
        status = facts.training_task.status
    if status != 'succeeded' or not projects.owned(db, 'experiment', experiment):
        experiment = None
    confirmation = (training_confirmation(db, sid)
                    if {'experiment_task', 'experiment_confirmation'} <= tables else None)
    has_test_or_none = test == 'object' or test_usage == 'none'
    facts.training_missing = training_missing(train=bool(kind), test=has_test_or_none, model=model == 'object',
        awaiting_edit=resume == rev, claimed=bool(facts.training_task and status not in LIVE))
    facts.training = TrainingDraft(task_type=task_type or 'classification', active=bool(active),
        revision=rev, ready=bool(confirmation), awaiting_edit=resume == rev, has_preprocessing=bool(processing),
        needs_test=not has_test_or_none, input_kind='csv' if csv else kind, run_status=status,
        experiment_id=experiment, task_id=facts.training_task.reference if facts.training_task else None,
        review_token=confirmation[2] if confirmation else None)


def _study_in(db, facts, tables):
    sid, train = facts.session_id, facts.training
    if 'study_task' not in tables:
        return
    fields = {c[1] for c in db.execute('PRAGMA table_info(study_task)')}
    requested = 'cancel_requested' if 'cancel_requested' in fields else '0'
    for ref, status, count, rev, cancel in db.execute(f"""SELECT study_id,status,candidate_count,revision,{requested}
            FROM study_task WHERE session_id=? AND (status IN ('queued','running') OR rowid=(
                SELECT rowid FROM study_task WHERE session_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1))
            ORDER BY started_at DESC,rowid DESC""", (sid, sid)):
        if not projects.owned(db, 'study', ref):
            continue
        facts.tasks.append(TaskFact('study', ref, status, rev, bool(cancel and status in LIVE)))
        if facts.latest_study is None:
            facts.latest_study = Study(study_id=ref, status=status, candidate_count=count, preview_pending=False)
            facts.study_revision = rev
    if not train or train.run_status != 'idle' or not {'experiment_confirmation','study_draft'} <= tables:
        return
    row = db.execute("""SELECT c.plan_id,json_extract(d.document,'$.options'),
            json_extract(d.document,'$.grouping'),json_extract(d.document,'$.config.sample_evaluation.mode'),
            json_array_length(d.document,'$.config.workspace_evidence.audit.counts.train.unknown')
        FROM study_draft d JOIN experiment_confirmation c USING(session_id)
        WHERE c.session_id=? AND c.flow='study' AND c.revision=?
        AND json_extract(d.document,'$.id')=c.plan_id AND json_extract(d.document,'$.revision')=c.revision
        AND NOT EXISTS (SELECT 1 FROM study_task WHERE study_id=c.plan_id)""",
        (sid, train.revision)).fetchone()
    if row and projects.owned(db, 'study', row[0]):
        facts.preview = Study(study_id=row[0], status='preview', preview_pending=True,
            candidate_count=candidate_count(json.loads(row[1])),
            exploratory=study_exploratory(row[2], row[3]) or bool(row[4]))


def _inference_in(db, facts, tables):
    sid, focus = facts.session_id, facts.focus
    selected = focus[1:] if focus and focus[0] == 'inference' else None
    columns = ({col[1] for col in db.execute('PRAGMA table_info(experiment_inference_task)')}
               if 'experiment_inference_task' in tables else set())
    if 'inference_draft' in tables:
        row = db.execute("""SELECT revision,active,run_id,json_extract(document_json,'$.model_id'),
                json_extract(document_json,'$.input.kind'),
                coalesce(json_array_length(document_json,'$.input.source_refs'),
                         json_array_length(document_json,'$.input.path_refs'),
                         json_array_length(document_json,'$.input.paths')),
                json_array_length(document_json,'$.input.table_ids'),
                json_extract(document_json,'$.input.spectra_key'),
                json_extract(document_json,'$.input.wavelengths_key'),
                json_extract(document_json,'$.input.input_stage')
            FROM inference_draft WHERE session_id=? AND document_json!='{}'""", (sid,)).fetchone()
        if row:
            rev, active, run_id, model, kind, paths, table_ids, spectra, waves, input_stage = row
            if run_id:
                selected = (model, run_id)
            confirmation = (inference_confirmation(db, sid) if 'experiment_confirmation' in tables
                            and {'revision','review_turn'} <= columns else None)
            facts.inference_missing = inference_missing(model=model, kind=kind, sources=paths or table_ids,
                spectra=spectra, wavelengths=waves, stage=input_stage)
            facts.inference = Inference(active=bool(active and not run_id), revision=rev,
                ready=bool(confirmation), review_token=confirmation[2] if confirmation else None,
                run_status='idle' if active and not run_id else 'closed', run_id=None, envi=kind=='envi')
    if not columns:
        return
    # Pre-migration task indexes only carried the owner, model, run and status.
    revision = 'revision' if 'revision' in columns else 'NULL'
    cancellation = ("CASE WHEN json_valid(state_json) THEN json_extract(state_json,'$.cancel_requested') END"
                    if 'state_json' in columns else 'NULL')
    scope = 'AND (project_id IS NULL OR project_id=:project)' if 'project_id' in columns else ''
    for ref, model, status, rev, cancel in db.execute(f"""SELECT run_id,model_id,status,{revision},{cancellation}
            FROM experiment_inference_task WHERE session_id=:sid {scope}
            AND (status IN ('queued','running') OR run_id=:run)""",
            {'sid':sid, 'project':facts.project_id, 'run':selected[1] if selected else None}):
        if not projects.owned(db, 'experiment', model):
            continue
        task = TaskFact('inference', ref, status, rev, bool(cancel and status in LIVE))
        facts.tasks.append(task)
        if selected == (model, ref):
            facts.inference_task = task


def _imports_in(db, facts, tables, *, include_document=False):
    sid, project = facts.session_id, facts.project_id
    if 'sampling_review' in tables:
        row = db.execute("""SELECT json_extract(state_json,'$.card.status'),
            json_extract(state_json,'$.card.review_token'),
            CASE WHEN ? AND json_extract(state_json,'$.card.status')='review'
                 AND json_type(state_json,'$.card.spec')='object' THEN json_extract(state_json,'$.card.spec') END,
            json_extract(state_json,'$.card.missing'), json_extract(state_json,'$.card.table_id'),
            json_extract(state_json,'$.card.spec.purpose'),
            json_extract(state_json,'$.card.patch_preview.recommended'),
            json_extract(state_json,'$.card.patch_preview.covered'),
            json_extract(state_json,'$.card.regions'),
            json_extract(state_json,'$.card.estimated_rows'),
            json_extract(state_json,'$.card.patch_preview.threshold'),
            json_extract(state_json,'$.card.patch_preview.meets_goal'),
            json_extract(state_json,'$.card.preset'),json_extract(state_json,'$.card.preset_revision')
            FROM sampling_review WHERE session_id=?""",
            (include_document, sid)).fetchone()
        if row:
            facts.sampling = row[0]
            facts.sampling_review = row[1]
            facts.sampling_missing = row[3]
            if row[2]:
                facts.sampling_spec = json.loads(row[2])
                # Keep local paths, image names, masks and per-block positions out of chat.
                if all(type(value) is int for value in row[6:12]):
                    facts.patch_estimate = dict(recommended=row[6], covered=row[7], regions=row[8],
                        estimated_rows=row[9], min_class_percent=row[10], meets_goal=bool(row[11]))
            if (include_document and row[0]=='succeeded' and row[4] and 'spectral_table' in tables
                    and db.execute('SELECT 1 FROM spectral_table WHERE id=? AND project_id=?',
                                   (row[4],project)).fetchone()):
                facts.sampled_table = {'table_id': row[4]}
                if row[12] in ('raw','snv','l2'):
                    facts.sampled_table.update(preset=row[12],preset_revision=row[13])
                if row[5] in ('classify','inspect','export'):
                    facts.sampled_table['purpose'] = row[5]
            if row[1] and {'csv_intake_request','csv_user_operation','configuration_draft'} <= tables:
                binding = db.execute("""SELECT r.reference,d.id,d.revision FROM csv_intake_request r
                    JOIN csv_user_operation u USING(project_id,session_id,reference)
                    JOIN configuration_draft d ON d.id=u.draft_id AND d.project_id=u.project_id
                        AND d.session_id=u.session_id
                    WHERE r.project_id=? AND r.session_id=? AND r.client_request_id=?""",
                    (project, sid, row[1])).fetchone()
                if binding:
                    facts.sampling_operation = binding[0]
                    facts.sampling_draft = binding[1:]
    if 'chat_csv_review' not in tables:
        return
    # Multiple source cards can survive a slot change. Keep each distinct source,
    # and join the native operation even when the card is still missing fields.
    linked = {'csv_user_operation','configuration_draft'} <= tables
    reviewed = linked and 'csv_intake_review' in tables
    ledger = linked and {'business_operation_intent','business_operation'} <= tables
    joins, columns = '', ['NULL,NULL,NULL', 'NULL', 'NULL']
    if linked:
        joins += """ LEFT JOIN csv_user_operation u ON u.reference=c.reference
                AND u.project_id=:project AND u.session_id=:sid
            LEFT JOIN configuration_draft d ON d.id=u.draft_id
                AND d.project_id=u.project_id AND d.session_id=u.session_id"""
        columns[0] = "d.id,d.revision,json_extract(d.document_json,'$.status')"
    if reviewed:
        joins += """ LEFT JOIN csv_intake_review r ON r.reference=u.reference AND r.token=c.token
                     AND r.revision=d.revision"""
        columns[1] = 'r.revision'
    if ledger:
        joins += """ LEFT JOIN business_operation_intent i ON i.execution_ref=u.reference
                AND i.project_id=u.project_id AND i.session_id=u.session_id
                AND json_extract(i.document_json,'$.intent.draft.draft_id')=d.id
                AND json_extract(i.document_json,'$.intent.draft.revision')=d.revision
            LEFT JOIN business_operation o ON o.operation_id=i.operation_id AND o.owner_session_id=u.session_id"""
        columns[2] = 'o.operation_id'
    rows = db.execute(f"""WITH cards AS (
        SELECT rowid AS seq, source_ref,json_extract(state_json,'$.native.imported.table_id') AS table_id,
            json_extract(state_json,'$.card.ready') AS ready,json_extract(state_json,'$.card.operation_ref') AS op,
            json_extract(state_json,'$.card.review_token') AS token,
            coalesce(json_extract(state_json,'$.native.operation_ref'),
                     json_extract(state_json,'$.card.operation_ref')) AS reference,
            json_extract(state_json,'$.card.stage') AS stage
        FROM chat_csv_review WHERE session_id=:sid)
        SELECT c.source_ref,c.table_id,c.ready,c.op,c.token,c.reference,c.stage,{','.join(columns)}
        FROM cards c {joins} WHERE c.stage IN ('review','imported')
        ORDER BY c.table_id IS NULL DESC,c.seq DESC""", {'sid':sid, 'project':project})
    for ref, table, ready, operation, token, native, stage, identifier, rev, status, review, task in rows:
        if table:
            facts.imports.append(CsvImport(pending=False, ready=False, source_ref=ref, table_id=table,
                                           operation_ref=None, review_token=None))
            continue
        if stage != 'review' or (operation and operation != native):
            continue
        if native and linked:
            if not identifier or status in ('cancelled','stale'):
                continue
            if token and reviewed and review is None:
                continue
            facts.csv_bindings[ref] = (identifier, rev, native)
            if task:
                # Only the import receipt supplies a table. A claimed card is no longer pending.
                continue
            ready = ready and status == 'ready'
        ready = bool(ready and operation and token)
        facts.imports.append(CsvImport(pending=True, ready=ready, source_ref=ref, table_id=None,
            operation_ref=operation if ready else None, review_token=token if ready else None))


def read_workflow_in(db, session_id, *, include_document=False):
    """Use the caller's transaction and trusted project binding. No recovery or file access."""
    project = projects.current(db)
    projects.require(db, 'session', session_id)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'agent_session_archive' in tables and db.execute(
            'SELECT 1 FROM agent_session_archive WHERE session_id=?', (session_id,)).fetchone():
        from spectrumagent.data import DataError
        error = DataError('SESSION_ARCHIVED', '会话已从列表移除')
        error.status_code = 404
        raise error
    facts = WorkflowFacts(project, session_id, tables=tables)
    if include_document and 'spectral_table' in tables:
        facts.has_project_tables = db.execute(
            'SELECT 1 FROM spectral_table WHERE project_id=? LIMIT 1', (project,)).fetchone() is not None
    if include_document and {'dataset_registry', 'annotation_confirmation_state'} <= tables:
        facts.has_saved_annotations = db.execute(
            """SELECT 1 FROM dataset_registry d
               JOIN annotation_confirmation_state c ON c.cube_id=d.id
               WHERE d.project_id=? LIMIT 1""", (project,)).fetchone() is not None
    if 'experiment_result_focus' in tables:
        focus = db.execute('SELECT flow,model_id,run_id FROM experiment_result_focus WHERE session_id=?',
                           (session_id,)).fetchone()
        if focus and projects.owned(db, 'experiment', focus[1]):
            facts.focus = tuple(focus)
    _training_in(db, facts, tables, include_document)
    _study_in(db, facts, tables)
    _inference_in(db, facts, tables)
    _imports_in(db, facts, tables, include_document=include_document)
    if 'dataset_intake' in tables:
        document = _intake_document(db, session_id)
        if document:
            facts.intake_document = document
            facts.intake = _intake(db, session_id, project, document=document, tables=tables)
    return facts


def project_workflow(facts):
    """Choose one navigation focus without dropping coexisting drafts or task evidence."""
    train, infer, study = facts.training, facts.inference, facts.latest_study
    interrupted = bool(train and train.run_status in ('cancelled', 'failed', 'interrupted'))
    if train and training_inspectable(active=train.active, status=train.run_status):
        train = train.model_copy(update={'run_status': 'idle'})
    current_study = bool(train and facts.study_revision == train.revision)
    if study and study.status not in LIVE and train and facts.study_revision not in (None, train.revision):
        study = None
    task = facts.inference_task
    if task and not (infer and infer.active):
        infer = Inference(active=False, revision=infer.revision if infer else task.revision or 0, ready=False,
            cancel_requested=task.cancel_requested, run_status=task.status, run_id=task.reference,
            envi=bool(infer and infer.envi))
    confirmation = None
    if facts.preview:
        confirmation = Confirmation(kind='study', revision=train.revision, review_token=facts.preview.study_id)
    elif infer and infer.ready:
        confirmation = Confirmation(kind='inference', revision=infer.revision, review_token=infer.review_token)
    elif train and train.ready:
        confirmation = Confirmation(kind='experiment', revision=train.revision, review_token=train.review_token)
    state = WorkflowState(training_draft=train, training_reset_revision=facts.training_reset_revision,
        inference=infer, study=facts.preview or study,
        active_confirmation=confirmation, sampling=facts.sampling, data_intake=facts.intake,
        csv_import=next(iter(facts.imports), None),
        latest_experiment_id=facts.focus[1] if facts.focus else train.experiment_id if train else None)
    state.stage = _stage(state, interrupted_training=interrupted, current_study=current_study)
    return state


def snapshot(database, session_id, *, project_id, dialogue=None):
    with projects.bind(project_id), connect_database(database) as db:
        db.execute('BEGIN')
        facts = read_workflow_in(db, session_id)
    return project_workflow(facts).model_dump()
