"""Session-local projections. No artifact or input files are opened by snapshot()."""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

from backend.database import connect_database
from spectrumagent import projects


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
    study: Study | None = None
    inference: Inference | None = None
    csv_import: CsvImport | None = None
    data_intake: Intake | None = None
    latest_experiment_id: str | None = None


class SessionWorkflowResponse(BaseModel):
    model_config = ConfigDict(extra='allow')
    workflow_state: WorkflowState


def initialize(db):
    # Study and inference originally only recorded their lifecycle in status.json.
    db.execute("""CREATE TABLE IF NOT EXISTS study_task (
        study_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_session(id),
        status TEXT NOT NULL, started_at REAL NOT NULL, candidate_count INTEGER, revision INTEGER)""")
    db.execute('CREATE INDEX IF NOT EXISTS study_task_owner ON study_task(session_id,started_at)')
    db.execute("""CREATE TABLE IF NOT EXISTS experiment_inference_task (
        run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_session(id),
        model_id TEXT NOT NULL, status TEXT NOT NULL)""")


def record_task(db, state):
    if 'study_id' in state:
        db.execute("""INSERT INTO study_task SELECT ?,id,?,?,?,? FROM agent_session WHERE id=?
            ON CONFLICT(study_id) DO UPDATE SET status=excluded.status
            WHERE study_task.session_id=excluded.session_id AND study_task.status!=excluded.status""",
            (state['study_id'], state['status'], state['started_at'], state.get('candidate_count'),
             state.get('revision'), state['session_id']))
    else:
        db.execute("""INSERT INTO experiment_inference_task SELECT ?,id,?,? FROM agent_session WHERE id=?
            ON CONFLICT(run_id) DO UPDATE SET status=excluded.status
            WHERE experiment_inference_task.session_id=excluded.session_id
            AND experiment_inference_task.model_id=excluded.model_id AND experiment_inference_task.status!=excluded.status""",
            (state['run_id'], state['model_id'], state['status'], state['owner_session_id']))


def update_task(database, state, *, claim=None, publish=None):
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
                claim.complete(db, state)
        return bool(changed.rowcount)


def restore_tasks(database, states):
    # Reuse the service's startup scan. Do not hold a write lock while reading files.
    if states:
        with connect_database(database) as db:
            for state in states:
                record_task(db, state)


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


def _intake(db, sid, project_id):
    from spectrumagent.agent.llm import ABSOLUTE_FRAGMENT
    row = db.execute('SELECT document_json FROM dataset_intake WHERE session_id=?', (sid,)).fetchone()
    if not row:
        return None
    state = json.loads(row[0])
    ids = state['imported_ids']
    ready = db.execute("""SELECT count(*) FROM annotation_confirmation_state c
        JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
        JOIN annotation_version v ON v.id=c.annotation_version_id JOIN dataset_registry r ON r.id=c.cube_id
        WHERE v.labeled_pixels>0 AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id) AND r.project_id=? AND c.cube_id IN (SELECT value FROM json_each(?))""",
        (project_id, json.dumps(ids))).fetchone()[0] if ids else 0
    missing = missing_labels(db, project_id, state['pairs']) if state['stage'] in ('review', 'imported') else []
    return Intake(intake_id=state['id'], stage=state['stage'], imported_count=len(ids), ready_count=ready,
                  paired_count=len(state['pairs']), missing_labels=[ABSOLUTE_FRAGMENT.sub('本地标签', s) for s in missing])


def _stage(s, *, interrupted_training=False):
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
    if study and study.status == 'succeeded' and (not train or train.run_status == 'idle'):
        return 'study_completed'
    if s.latest_experiment_id:
        return 'experiment_archived'
    if s.csv_import:
        return 'csv_imported'
    return 'data_intake' if s.data_intake and s.data_intake.stage == 'imported' else 'empty'


def snapshot(database, session_id, *, project_id, dialogue=None):
    s = WorkflowState()
    interrupted_training = False
    sid = session_id
    with projects.bind(project_id), connect_database(database) as db:
        db.execute('BEGIN')
        projects.require(db, 'session', sid)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'experiment_dialogue' not in tables:
            return s.model_dump()
        focus = db.execute('SELECT flow,model_id,run_id FROM experiment_result_focus WHERE session_id=?', (sid,)).fetchone()
        if focus and projects.owned(db, 'experiment', focus[1]):
            s.latest_experiment_id = focus[1]
        else:
            focus = None
        confirmations = {row[0]: tuple(row) for row in db.execute(
            'SELECT flow,revision,plan_id FROM experiment_confirmation WHERE session_id=?', (sid,))}
        train = db.execute("""SELECT revision,active,reviewed_revision,review_turn,run_status,experiment_id,
            json_array_length(document_json,'$.preprocessing'),json_type(document_json,'$.test'),
            json_extract(document_json,'$.train.kind'),json_type(document_json,'$.csv_selection'),json_extract(document_json,'$.task_type')
            FROM experiment_dialogue WHERE session_id=? AND document_json!='{}'""", (sid,)).fetchone()
        if train:
            rev, active, reviewed, token, status, experiment, processing, test, kind, csv, task_type = train
            task = db.execute('SELECT task_id,status FROM experiment_task WHERE session_id=? AND revision=?',
                              (sid, rev)).fetchone()
            status = task[1] if task else status
            interrupted_training = status in ('cancelled', 'failed', 'interrupted')
            experiment = experiment if status == 'succeeded' and projects.owned(db, 'experiment', experiment) else None
            s.latest_experiment_id = s.latest_experiment_id or experiment
            if active and status not in ('queued', 'running'):
                status = 'idle'
            ready = bool(active and status == 'idle' and reviewed == rev and confirmations.get('experiment') == ('experiment', rev, token))
            s.training_draft = TrainingDraft(task_type=task_type or 'classification', active=bool(active), revision=rev, ready=ready, has_preprocessing=bool(processing),
                needs_test=test != 'object', input_kind='csv' if csv else kind, run_status=status,
                experiment_id=experiment, task_id=task[0] if task else None, review_token=token if ready else None)
            if ready:
                s.active_confirmation = Confirmation(kind='experiment', revision=rev, review_token=token)
        confirm = confirmations.get('study')
        if confirm and train and train[0] == confirm[1]:
            preview = db.execute("""SELECT json_extract(document,'$.options'),json_extract(document,'$.grouping'),
                json_extract(document,'$.config.sample_evaluation.mode') FROM study_draft WHERE session_id=?
                AND json_extract(document,'$.id')=? AND json_extract(document,'$.revision')=?""",
                (sid, confirm[2], confirm[1])).fetchone()
            if preview and projects.owned(db, 'study', confirm[2]):
                s.study = Study(study_id=confirm[2], status='preview', preview_pending=True,
                    candidate_count=candidate_count(json.loads(preview[0])),
                    exploratory=preview[1]=='exploratory' or preview[1]=='image' and preview[2] in (None, 'MIXED'))
                s.active_confirmation = Confirmation(kind='study', revision=confirm[1], review_token=confirm[2])
        if not s.study:
            task = db.execute("""SELECT study_id,status,candidate_count,revision FROM study_task
                WHERE session_id=? ORDER BY started_at DESC LIMIT 1""", (sid,)).fetchone()
            if task and projects.owned(db, 'study', task[0]) and (
                    task[1] in ('queued', 'running') or not train or task[3] in (None, train[0])):
                s.study = Study(study_id=task[0], status=task[1], candidate_count=task[2], preview_pending=False)
        inference = db.execute("""SELECT revision,active,reviewed_revision,review_turn,run_id,
            json_extract(document_json,'$.model_id'),json_extract(document_json,'$.input.kind')
            FROM inference_draft WHERE session_id=? AND document_json!='{}'""", (sid,)).fetchone()
        if inference:
            rev, active, reviewed, token, run_id, model_id, kind = inference
            ready = bool(active and not run_id and reviewed == rev and confirmations.get('inference') == ('inference', rev, token))
            if ready and not (s.study and s.study.preview_pending):
                s.active_confirmation = Confirmation(kind='inference', revision=rev, review_token=token)
            s.inference = Inference(active=bool(active and not run_id), revision=rev, ready=ready,
                                    review_token=token if ready else None,
                                    run_status='idle' if active else 'closed', run_id=None, envi=kind=='envi')
        if focus and focus[0] == 'inference' and not (s.inference and s.inference.active):
            task = db.execute('SELECT status FROM experiment_inference_task WHERE session_id=? AND run_id=? AND model_id=?',
                              (sid, focus[2], focus[1])).fetchone()
            if task:
                s.inference = Inference(active=False, revision=inference[0] if inference else 0, ready=False,
                                        run_status=task[0], run_id=focus[2])
        if 'sampling_review' in tables:
            sample=db.execute("SELECT json_extract(state_json,'$.card.status') FROM sampling_review WHERE session_id=?",(sid,)).fetchone()
            if sample:s.sampling=sample[0]
        if 'chat_csv_review' in tables:
            csv = db.execute("""SELECT source_ref,json_extract(state_json,'$.native.imported.table_id'),
                json_extract(state_json,'$.card.ready'),json_extract(state_json,'$.card.operation_ref'),
                json_extract(state_json,'$.card.review_token') FROM chat_csv_review WHERE session_id=?
                AND json_extract(state_json,'$.card.stage') IN ('review','imported')
                ORDER BY json_extract(state_json,'$.native.imported') IS NULL DESC,rowid DESC LIMIT 1""", (sid,)).fetchone()
            if csv:
                ref, table, ready, operation, token = csv
                s.csv_import = CsvImport(pending=not table, ready=bool(ready and not table), source_ref=ref,
                    table_id=table, operation_ref=None if table else operation, review_token=None if table else token)
        if 'dataset_intake' in tables:
            s.data_intake = _intake(db, sid, project_id)
        s.stage = _stage(s, interrupted_training=interrupted_training)
        return s.model_dump()
