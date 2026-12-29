"""Request and step checks shared by numerical tasks. No numerical work."""
from dataclasses import dataclass, field
import json

from spectrumagent import projects
from spectrumagent.agent import step_plan
from spectrumagent.data import DataError


def desktop(db):
    row = db.execute('SELECT project_id FROM desktop_project WHERE singleton=1').fetchone()
    return row[0] if row else None


def scope(db, sid):
    return db.execute("""SELECT scope_kind,dataset_version_ref,version_content_hash,member_count
        FROM agent_session_scope WHERE session_id=?""", (sid,)).fetchone()


@dataclass(frozen=True)
class Submission:
    owner: str
    flow: str
    project: str
    selected: str
    binding: tuple
    request: step_plan.StepRequest | None
    record: dict | None

    goal: object = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, 'goal', self.request.goal if self.request else None)

    def enqueue(self, db, task):
        from spectrumagent.agent.goals import enqueue
        enqueue(db, task, self.flow, self.goal)

    @classmethod
    def capture(cls, db, owner, flow, *, draft=False):
        request = step_plan.current_request(owner, draft=draft)
        if request is None:  # Standalone domain call. Pin facts before acquiring write access.
            return cls(owner, flow, projects.current(db), desktop(db), scope(db, owner),
                       None, step_plan.read_in(db, owner))
        return cls(owner, flow, request.project, request.desktop, request.scope, request, request.record)

    def same_session(self, db):
        return (self.binding and self.binding[0] in ('global', 'dataset_version')
                and scope(db, self.owner) == self.binding
                and projects.current(db) == self.project
                and db.execute("""SELECT 1 FROM agent_session s
                    LEFT JOIN agent_session_archive a ON s.id=a.session_id
                    WHERE s.id=? AND s.project_id=? AND a.session_id IS NULL""",
                    (self.owner, self.project)).fetchone() is not None)

    def check_session(self, db):
        if self.goal:
            self.goal.verify(db)
        projects.require(db, 'session', self.owner)
        if db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (self.owner,)).fetchone():
            raise DataError('SESSION_ARCHIVED', '会话已从列表移除')
        # Independently bound local services may serve a non-default project.
        # Desktop requests must still be in the project selected at admission.
        if (step_plan.current_request(self.owner, draft=True) is not self.request or not self.same_session(db)
                or not self.selected or desktop(db) != self.selected
                or self.request and self.request.control and self.project != self.selected):
            raise DataError('SESSION_SCOPE_MISMATCH', '项目或会话范围已变化，请重新核对。')
        if self.request and self.request.control:
            self.request.control.check()
            if not db.execute("""SELECT 1 FROM agent_session_request
                    WHERE session_id=? AND request_id=? AND status='running'""",
                    (self.request.session_id, self.request.control.request_id)).fetchone():
                raise DataError('REQUEST_INTERRUPTED', '请求已结束，请重新核对。')

    def check_step(self, db):
        step_plan.validate_release(step_plan.read_in(db, self.owner), self.flow, expected=self.record,
                                   admitted=self.request.record if self.request else step_plan.UNBOUND)

    def complete_step(self, db):
        if self.goal and not self.goal.current(db):
            return
        # The desktop can change after claim, the owning session cannot.
        if (self.request and self.record and step_plan.current_request(self.owner) is self.request
                and step_plan.permission(self.record, self.flow, admitted=self.request.record).allowed
                and self.same_session(db)):
            step_plan.wait_in(db, self.owner, self.record)


@dataclass(frozen=True)
class TaskClaim:
    """Only handed to the newly started worker, never rebuilt from a receipt."""
    submission: Submission
    task_id: str
    revision: int
    started_at: float

    def matches(self, flow, row):
        key = 'study_id' if flow == 'study' else 'task_id'
        return (self.submission.flow == flow and self.submission.owner == row.get('session_id')
                and self.task_id == row.get(key) and self.revision == row.get('revision')
                and self.started_at == row.get('started_at'))

    def start(self, *, claim=False, cancelled=None):
        from spectrumagent.agent.goals import start_task
        start_task(self.submission.goal, self.task_id, claim=claim, cancelled=cancelled)

    def complete(self, db, row):
        if row['status'] == 'succeeded' and not row.get('error') and self.matches(self.submission.flow, row):
            self.submission.complete_step(db)


@dataclass(frozen=True)
class InferenceClaim(TaskClaim):
    model_id: str
    review_turn: str

    def matches(self, flow, row):
        return (flow == self.submission.flow == 'inference' and row.get('owner_session_id') == self.submission.owner
                and row.get('run_id') == self.task_id and row.get('model_id') == self.model_id
                and row.get('started_at') == self.started_at)

    def transition(self, db, state, *, publish=None):
        """Only the original worker can finish a live run and release its step."""
        s = self.submission
        if not self.matches('inference', state) or not projects.owned(db, 'experiment', self.model_id):
            return False
        status = state['status']
        if status == 'succeeded' and (not publish or not state.get('finished_at') or state.get('error')):
            return False
        changed = db.execute("""UPDATE experiment_inference_task SET status=?,state_json=CASE
            WHEN ?='running' AND json_extract(state_json,'$.cancel_requested')
            THEN json_set(?,'$.cancel_requested',json('true')) ELSE ? END
            WHERE run_id=? AND session_id=? AND model_id=? AND project_id=?
            AND revision=? AND review_turn=? AND started_at=?
            AND EXISTS (SELECT 1 FROM agent_session WHERE id=? AND project_id=?)
            AND ((status='queued' AND ? IN ('running','failed','cancelled','interrupted'))
              OR (status='running' AND ? IN ('succeeded','failed','cancelled','interrupted')))""",
            (status, status, json.dumps(state), json.dumps(state), self.task_id, s.owner, self.model_id, s.project,
             self.revision, self.review_turn, self.started_at, s.owner, s.project, status, status))
        if not changed.rowcount:
            return False
        if publish:
            publish()
        if (status == 'succeeded' and publish and state['finished_at'] and not state['error']
                and projects.owned(db, 'experiment', self.model_id)
                and db.execute("""SELECT 1 FROM inference_draft WHERE session_id=? AND run_id=?
                    AND revision=? AND reviewed_revision=revision AND review_turn=? AND active=0
                    AND json_extract(document_json,'$.model_id')=?""",
                    (s.owner, self.task_id, self.revision, self.review_turn, self.model_id)).fetchone()):
            self.complete(db, state)
        return True
