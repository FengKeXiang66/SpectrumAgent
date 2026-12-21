"""Request and step checks shared by training and Study. No numerical work."""
from dataclasses import dataclass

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

    @classmethod
    def capture(cls, db, owner, flow):
        request = step_plan.current_request(owner)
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
        projects.require(db, 'session', self.owner)
        if db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (self.owner,)).fetchone():
            raise DataError('SESSION_ARCHIVED', '会话已从列表移除')
        # Independently bound local services may serve a non-default project.
        # Desktop requests must still be in the project selected at admission.
        if (step_plan.current_request(self.owner) is not self.request or not self.same_session(db)
                or not self.selected or desktop(db) != self.selected
                or self.request and self.request.control and self.project != self.selected):
            raise DataError('SESSION_SCOPE_MISMATCH', '项目或会话范围已变化，请重新核对。')
        if self.request and self.request.control:
            self.request.control.check()
            if not db.execute("""SELECT 1 FROM agent_session_request
                    WHERE session_id=? AND request_id=? AND status='running'""",
                    (self.owner, self.request.control.request_id)).fetchone():
                raise DataError('REQUEST_INTERRUPTED', '请求已结束，请重新核对。')

    def check_step(self, db):
        if step_plan.read_in(db, self.owner) != self.record:
            raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤后再确认。')
        step_plan.validate_execution(self.record, self.flow)


@dataclass(frozen=True)
class TaskClaim:
    """Only handed to the newly started worker, never rebuilt from a receipt."""
    submission: Submission
    task_id: str
    revision: int
    started_at: float

    def matches(self, flow, row):
        key = 'study_id' if flow == 'study' else 'task_id'
        return (self.submission.flow == flow and self.submission.owner == row['session_id']
                and self.task_id == row[key] and self.revision == row['revision']
                and self.started_at == row['started_at'])

    def complete(self, db, row):
        # Called only after the live task's conditional terminal write. The
        # selected desktop can change after claim, the owning project cannot.
        s = self.submission
        if (row['status'] == 'succeeded' and s.request and s.record
                and step_plan.current_request(s.owner) is s.request
                and step_plan.execution_step(s.record) == s.flow and s.same_session(db)):
            step_plan.wait_in(db, s.owner, s.record)
