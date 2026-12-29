"""Session-owned numerical tasks with persistent receipts and cooperative cancellation."""
from contextlib import ExitStack
from copy import deepcopy
import json
from threading import Event, RLock, Thread
from time import time
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.execution_owner import EXECUTOR, may_be_active
from spectrumagent.agent.workflow_rules import review_issue
from spectrumagent.data import DataError
from spectrumagent.agent.goals import worker_context
from .admission import Submission, TaskClaim
from .conversation import CONFIRM, RESUME_TRAINING
from .confirmation import TextConfirmation, UNBOUND, matches


PHASES = ('checking', 'preparing', 'training', 'testing', 'reporting')
TERMINAL = {'succeeded', 'failed', 'cancelled', 'interrupted'}


class ExperimentTasks:
    def __init__(self, dialogue):
        self.dialogue = dialogue
        self.lock = RLock()
        self.rows = {}
        with connect_database(dialogue.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_task (
                task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_session(id),
                revision INTEGER NOT NULL, status TEXT NOT NULL, snapshot TEXT NOT NULL,
                UNIQUE(session_id, revision))''')

    @staticmethod
    def _save(db, row):
        snapshot = json.dumps({key:value for key,value in row.items() if key != 'cancel'}, ensure_ascii=False)
        db.execute('INSERT INTO experiment_task VALUES (?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE '
                   'SET status=excluded.status,snapshot=excluded.snapshot',
                   (row['task_id'], row['session_id'], row['revision'], row['status'], snapshot))

    def _persist(self, row, claim=None, *, result=None):
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if claim:
                if not claim.matches('experiment', row):
                    raise DataError('EXPERIMENT_TASK_NOT_FOUND', '实验任务身份已变化')
                saved = db.execute("""SELECT status,snapshot FROM experiment_task
                    WHERE task_id=? AND session_id=? AND revision=?""",
                    (claim.task_id, row['session_id'], claim.revision)).fetchone()
                previous = json.loads(saved[1]) if saved else None
                if (not saved or saved[0] not in ('queued', 'running')
                        or not claim.matches('experiment', previous)
                        or previous.get('_review_turn') != row['_review_turn']
                        or previous.get('_project') != claim.submission.project):
                    # Recovery or another terminal writer already settled the task.
                    if saved:
                        row.update(previous)
                    if row['status'] not in TERMINAL:
                        raise DataError('EXPERIMENT_INTERRUPTED', '原实验任务记录已变化')
                    return
            self._save(db, row)
            if claim and row['status'] == 'succeeded':
                if (saved[0] == 'running' and previous['experiment_id'] == row['experiment_id']
                        and db.execute('''SELECT 1 FROM project_resource WHERE kind='experiment'
                            AND resource_id=? AND project_id=?''', (row['experiment_id'], claim.submission.project)).fetchone()
                        and db.execute("""SELECT 1 FROM experiment_dialogue WHERE session_id=?
                            AND revision=? AND review_turn=? AND run_status='succeeded' AND experiment_id=?""",
                            (row['session_id'], claim.revision, row['_review_turn'], row['experiment_id'])).fetchone()):
                    if result is not None and result['experiment_id'] == row['experiment_id']:
                        from .sources import published
                        published(db, result)
                    claim.complete(db, row)

    def recover(self):
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            for ref, owner, revision, saved, project in db.execute("""SELECT t.task_id,t.session_id,t.revision,
                    t.snapshot,s.project_id FROM experiment_task t JOIN agent_session s ON t.session_id=s.id
                    WHERE t.status IN ('queued','running')""").fetchall():
                row = json.loads(saved)
                if (ref in self.rows or may_be_active(row.get('_executor'))
                        or (row.get('task_id'),row.get('session_id'),row.get('revision')) != (ref,owner,revision)
                        or row.get('_project',project)!=project or row.get('status') not in ('queued','running')
                        or not projects._maintenance.get() and project!=projects.current(db)):
                    continue
                row.update(status='interrupted', finished_at=time(), failed_phase=row['phase'],
                           error='EXPERIMENT_INTERRUPTED', subprogress=None)
                self._save(db, row)

    def view(self, owner, task_id):
        with self.lock:
            row = self.rows.get(task_id)
            if row is None:
                with connect_database(self.dialogue.database) as db:
                    saved = db.execute('SELECT snapshot FROM experiment_task WHERE task_id=? AND session_id=?',
                                       (task_id, owner)).fetchone()
                row = json.loads(saved[0]) if saved else None
            if row is None or row['session_id'] != owner:
                error = DataError('EXPERIMENT_TASK_NOT_FOUND', '本会话没有该实验任务记录')
                error.status_code = 404
                raise error
            result = deepcopy({key: value for key, value in row.items() if key != 'cancel' and not key.startswith('_')})
        result['elapsed_seconds'] = max(0, (result['finished_at'] or time()) - result['started_at'])
        return result

    def active(self, owner):
        with self.lock:
            return next((row['task_id'] for row in self.rows.values()
                         if row['session_id'] == owner and row['status'] not in TERMINAL), None)

    def latest(self, owner):
        with connect_database(self.dialogue.database) as db:
            row = db.execute('SELECT task_id FROM experiment_task WHERE session_id=? ORDER BY rowid DESC LIMIT 1', (owner,)).fetchone()
        return row[0] if row else None

    def cancel(self, owner, task_id, *, guard=None):
        with self.lock:
            self.view(owner, task_id)
            row = self.rows.get(task_id)
            if row and row['status'] not in TERMINAL and not row['cancel_requested']:
                with connect_database(self.dialogue.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    projects.require(db, 'session', owner)
                    if guard:
                        guard(db, row)
                    saved = db.execute("""SELECT snapshot,status FROM experiment_task
                        WHERE session_id=? AND task_id=? AND revision=?""",
                        (owner,task_id,row['revision'])).fetchone()
                    state = json.loads(saved[0]) if saved else {}
                    if (not saved or saved[1] not in ('queued','running')
                            or state.get('_executor')!=EXECUTOR or state.get('_project')!=projects.current(db)
                            or any(state.get(k)!=row[k] for k in ('task_id','session_id','started_at','revision','status'))):
                        raise DataError('EXPERIMENT_TASK_NOT_FOUND','原训练状态已变化，请重新核对。')
                    if not state.get('cancel_requested'):
                        self._save(db, dict(row,cancel_requested=True))
                    else:
                        return self.view(owner,task_id)
                row['cancel_requested'] = True
                row['cancel'].set()
        return self.view(owner, task_id)

    def submit(self, owner, content, turn, *, confirmation=UNBOUND):
        if not CONFIRM.fullmatch(content.strip()):
            raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '请先核对完整实验方案，再单独回复“确认执行”')
        return self._submit(owner, content, turn, confirmation=confirmation)

    def submit_action(self, owner, turn, *, revision=None, review_token=None, confirmation=UNBOUND):
        return self._submit(owner, None, turn, revision=revision, review_token=review_token, confirmation=confirmation)

    @staticmethod
    def _receipt(db, owner, record):
        if record and record['reviewed_revision'] == record['revision'] and record['review_turn']:
            row = db.execute("""SELECT task_id,snapshot FROM experiment_task
                WHERE session_id=? AND revision=?""", (owner, record['revision'])).fetchone()
            if row:
                saved = json.loads(row[1])
                if (saved.get('_review_turn') == record['review_turn'] and saved['session_id'] == owner
                        and saved.get('_project') == projects.current(db)
                        and saved['revision'] == record['revision'] and saved['task_id'] == row[0]):
                    return row[0]

    def reviewed_task(self, owner):
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN')
            return self._receipt(db, owner, self.dialogue._read(owner, db))

    def _submit(self, owner, content, turn, *, confirmation=UNBOUND, revision=None, review_token=None):
        def review(db, submission):
            submission.check_session(db)
            record = self.dialogue._read(owner, db)
            if record and not record['active'] and record['run_status'] == 'idle' and not self._receipt(db, owner, record):
                raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', RESUME_TRAINING)
            if content is None and (revision is None or not review_token):
                raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '原卡片缺少修订或审阅凭据，请使用最新训练方案卡。')
            if (not record or revision is not None and revision != record['revision']
                    or review_token is not None and review_token != record['review_turn']
                    or record['reviewed_revision'] != record['revision'] or record['review_turn'] == turn
                    or not record['review_sources_json']):
                raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '请先核对完整实验方案，再单独回复“确认执行”')
            target = ('experiment', record['revision'], record['review_turn'])
            receipt = self._receipt(db, owner, record)
            if receipt and (content is None or
                    confirmation is UNBOUND and submission.request is None
                    or isinstance(confirmation, TextConfirmation) and confirmation.target is None
                    and confirmation.receipt_id == receipt):
                return record, target, receipt
            submission.check_step(db)
            if (confirmation is UNBOUND and submission.request is not None
                    or not matches(db, self.dialogue, owner, confirmation, target)
                    # The current confirmation query excludes consumed revisions, closed
                    # drafts and Study previews on this same connection.
                    or review_issue(target, self.dialogue.confirmation(owner, 'experiment', db),
                                    active=record['active'] and record['run_status'] == 'idle')):
                raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '当前训练方案没有等待确认，请重新审阅。')
            return record, target, None

        with self.lock, ExitStack() as reservation:
            with connect_database(self.dialogue.database) as db:
                db.execute('BEGIN')
                submission = Submission.capture(db, owner, 'experiment')
                record, target, receipt = review(db, submission)
                if receipt:
                    return {**self.view(owner, receipt), 'existing_task': True}
            from .inputs import pin_reviewed_inputs, verify_input_stamps
            from .workspace_evidence import recheck, check_files
            reviewed = json.loads(record['review_sources_json'])
            report = reviewed.pop('workspace_review', None)
            try:
                config = self.dialogue._config(record)
            except (OSError, ValueError, KeyError) as exc:
                raise DataError('EXPERIMENT_INPUT_CHANGED', '输入或划分已变化，请重新审阅。') from exc
            control = submission.request.control if submission.request else None
            check = control.check if control else None
            pinned = check_files(record, check=check) if config.workspace_evidence else None
            stamps = pin_reviewed_inputs(config, reviewed, exports=self.dialogue.service.paths.exports,
                                        pinned=pinned, check=check, local=self.dialogue.service.paths)
            task_id = str(uuid4())
            task_type = record['document'].get('task_type') or ('classification' if record['document'].get('classes') else None)
            row = dict(task_id=task_id, session_id=owner, revision=record['revision'], task_type=task_type,
                       status='queued', phase=None, completed_phases=[], started_at=time(), finished_at=None,
                       cancel_requested=False, cancel=Event(), experiment_id=None, error=None, failed_phase=None,
                       train_accuracy=None, test_accuracy=None, subprogress=None,
                       _review_turn=target[2], _project=submission.project, _executor=EXECUTOR,
                       _request_id=(submission.request.control.request_id
                                    if submission.request and submission.request.control else None))
            claim = TaskClaim(submission, task_id, record['revision'], row['started_at'])
            with connect_database(self.dialogue.database) as db:
                db.execute('BEGIN IMMEDIATE')
                if record['document'].get('workspace_selection') and recheck(db, deepcopy(record['document'])) != report:
                    raise DataError('EXPERIMENT_INPUT_CHANGED', '用途或映射已变化，请重新审阅。')
                from .csv_usage import check_experiment
                check_experiment(db, self.dialogue, record)
                if review(db, submission) != (record, target, None):
                    raise DataError('EXPERIMENT_DRAFT_CONFLICT', '实验方案已变更，请重新审阅后确认。')
                if db.execute("SELECT 1 FROM experiment_task WHERE status IN ('queued','running')").fetchone():
                    raise DataError('EXPERIMENT_BUSY', '已有数值实验正在运行，请先完成或取消该任务')
                verify_input_stamps(stamps)
                self.dialogue.service.acquire_compute()
                reservation.callback(self.dialogue.service.lock.release)
                self.dialogue.study.discard_preview(db, owner)
                self.dialogue.clear_confirmation(db, owner, 'experiment')
                submission.enqueue(db, task_id)
                self._save(db, row)
                from spectrumagent.provenance import Sources, ref
                Sources(db, submission.project, owner=owner).record(
                    ref('experiment_task', task_id), dict(revision=row['revision']), private=True)
                # A failed thread start rolls back both the receipt and confirmation.
                with projects.bind(submission.project):
                    Thread(target=projects.worker(self._work), args=(claim, content, turn, target), daemon=True).start()
            self.rows[task_id] = row
            reservation.pop_all()  # Worker owns the reservation after commit.
            return self.view(owner, task_id)

    @worker_context()
    def _work(self, claim, content, turn, accepted_plan):
        with self.lock:
            row = self.rows.get(claim.task_id)
            if row is None:  # transaction failed after thread start
                return
        try:
            self._run(row, content, turn, accepted_plan, claim)
        finally:
            self.dialogue.service.lock.release()

    def _run(self, row, content, turn, accepted_plan, claim):
        def on_detail(**details):
            with self.lock:
                if row['cancel'].is_set():
                    raise DataError('EXPERIMENT_CANCELLED', '实验已取消，已完成产物保留')
                if 'experiment_id' in details:
                    row['experiment_id'] = details['experiment_id']
                    self._persist(row, claim)
                elif details:
                    row['subprogress'] = details

        def progress(phase):
            with self.lock:
                on_detail()
                if row['phase'] and row['phase'] != phase:
                    row['completed_phases'].append(row['phase'])
                row.update(status='running', phase=phase, subprogress=None)
                self._persist(row, claim)
                if row['status'] != 'running':
                    raise DataError('EXPERIMENT_INTERRUPTED', '原实验任务已结束')
        try:
            claim.start(claim=True, cancelled=row['cancel'])
            claim.start(cancelled=row['cancel'])
            result = self.dialogue.run_confirmed(row['session_id'], content, turn,
                         progress=progress, on_detail=on_detail, expected_revision=row['revision'], accepted_plan=accepted_plan)
            test_metrics = result['metrics'].get('test') or {}
            with self.lock:
                row.update(status='succeeded', finished_at=time(), completed_phases=list(PHASES), experiment_id=result['experiment_id'],
                           train_accuracy=result['metrics']['train'].get('accuracy'), test_accuracy=test_metrics.get('accuracy'),
                           test_r2=test_metrics.get('r2'), test_rmse=test_metrics.get('rmse'))
                self._persist(row, claim, result=result)
        except Exception as error:
            with self.lock:
                code = error.code if isinstance(error, DataError) else 'EXPERIMENT_FAILED'
                row.update(status='cancelled' if code == 'EXPERIMENT_CANCELLED' else 'failed', finished_at=time(), failed_phase=row['phase'],
                           error=code, experiment_id=error.payload.context.get('experiment_id') if isinstance(error, DataError) else None)
                self._persist(row, claim)
