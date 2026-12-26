"""Persist explicitly numbered user instructions; release one step at a time."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import re
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from .execution import RequestControl
from .plan_rules import UNBOUND, execution_step, permission, reply_can_finish, requires_training, step_state


MARKER = re.compile(r'【第\s*([0-9一二三四五六七八九十]+)\s*步】')
NEXT = re.compile(r'(?:请)?(?:确认(?:第[0-9一二三四五六七八九十]+步)?[，,、\s]*(?:继续(?:下一步)?)?|继续(?:下一步)?|下一步|进入第[0-9一二三四五六七八九十]+步)[。！!\s]*')


@dataclass
class StepRequest:
    session_id: str
    record: dict | None  # None binds absence of a plan, not an unrestricted lookup.
    completed_run: str | None = None
    check_id: str | None = None
    control: RequestControl | None = None
    project: str | None = None
    desktop: str | None = None
    scope: tuple | None = None
    inference_review: tuple | None = field(default=None, repr=False)
    released_input: str | None = field(default=None, repr=False)
    draft_revision: int | None = None

    @contextmanager
    def bind(self):
        # Bind only while advancing the generator, never across a yield.
        token = _request.set(self)
        try:
            yield
        finally:
            _request.reset(token)


_request = ContextVar('step_request', default=None)


def current_request(sid):
    request = _request.get()
    if request is not None and request.session_id != sid:
        raise DataError('PLAN_STEP_BOUNDARY', '逐步计划不属于当前会话。')
    return request


def number(text):
    return int(text) if text.isdigit() else {'一':1,'二':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}.get(text)


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS agent_step_plan (
        session_id TEXT PRIMARY KEY REFERENCES agent_session(id), document_json TEXT NOT NULL,
        current_step INTEGER NOT NULL DEFAULT 0, waiting INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 1)''')


def read(database, sid):
    with connect_database(database) as db:
        return read_in(db, sid)


def read_in(db, sid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_step_plan'").fetchone():
        return None
    row = db.execute('SELECT document_json,current_step,waiting,revision FROM agent_step_plan WHERE session_id=?', (sid,)).fetchone()
    return dict(document=json.loads(row[0]), step=row[1], waiting=bool(row[2]), revision=row[3]) if row else None


def prepare(database, sid, content, busy=False, *, request_id=None):
    if content is None:
        return content, read(database, sid)
    markers = list(MARKER.finditer(content))
    if len(markers) >= 2 and re.search(r'每.*步.*(?:确认|停)|不要跳步|逐步.*确认', content):
        if busy:
            raise DataError('PLAN_BUSY', '当前任务尚未完成，请先核对任务状态')
        if [number(m[1]) for m in markers] != list(range(1,len(markers)+1)):
            raise DataError('INVALID_STEP_PLAN', '步骤编号须从第1步开始连续且唯一；未执行')
        # A cancelled plan can be recreated verbatim at revision one.
        document = dict(plan_id=uuid4().hex, source_request=request_id, preamble=content[:markers[0].start()], steps=[
            content[m.end():markers[i+1].start() if i+1 < len(markers) else len(content)].strip()
            for i,m in enumerate(markers)], no_defaults=bool(re.search(r'不要.*默认|不用默认|不使用默认', content)))
        with connect_database(database) as db:
            db.execute('INSERT INTO agent_step_plan(session_id,document_json) VALUES(?,?) '
                       'ON CONFLICT(session_id) DO UPDATE SET document_json=excluded.document_json,current_step=0,waiting=0,revision=revision+1',
                       (sid, json.dumps(document, ensure_ascii=False)))
            record = read_in(db, sid)
        return document['steps'][0], record
    record = read(database, sid)
    if not record:
        return content, None
    if content.strip().rstrip('。！!') in {'取消逐步计划', '取消分步计划'}:
        with connect_database(database) as db:
            db.execute('DELETE FROM agent_step_plan WHERE session_id=?', (sid,))
        return '逐步计划已取消。', None
    state = step_state(record)
    if state in ('waiting', 'last') and NEXT.fullmatch(content.strip()):
        if busy:
            raise DataError('PLAN_BUSY', '本步后台任务尚未结束，请先核对任务状态；没有进入下一步')
        next_step = record['step']+1
        requested = re.search(r'进入第([0-9一二三四五六七八九十]+)步', content)
        if requested and number(requested[1]) != next_step+1:
            raise DataError('PLAN_STEP_BOUNDARY', '请先确认并完成当前步骤，不能跳步')
        steps = record['document']['steps']
        if state == 'last':
            raise DataError('PLAN_FINISHED', '已到最后一步，没有后续步骤')
        with connect_database(database) as db:
            db.execute('BEGIN IMMEDIATE')
            if read_in(db, sid) != record:
                raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤')
            db.execute('UPDATE agent_step_plan SET current_step=?,waiting=0,revision=revision+1 WHERE session_id=? AND revision=?',
                       (next_step, sid, record['revision']))
            record = read_in(db, sid)
        return steps[next_step], record
    # Further details/questions refine the current step. They never release a
    # later numbered instruction merely because a future keyword appears.
    return content, record


def wait(database, sid, record):
    if record:
        with connect_database(database) as db:
            db.execute('BEGIN IMMEDIATE')
            return wait_in(db, sid, record)


def wait_in(db, sid, record):
    if not record or record['waiting'] or read_in(db, sid) != record:
        return False
    db.execute('UPDATE agent_step_plan SET waiting=1 WHERE session_id=? AND revision=?', (sid, record['revision']))
    return True


def validate_release(record, flow, *, expected=UNBOUND, admitted=UNBOUND):
    gate = permission(record, flow, expected=expected, admitted=admitted)
    if gate.allowed:
        return
    if gate.state == 'replaced':
        detail = '逐步计划已变化，请核对当前步骤后再确认。'
    elif flow == 'regression':
        detail = '当前步骤未明确允许回归训练，请核对逐步计划后再确认。'
    else:
        detail = '数值任务超出当前获准步骤；没有提交'
    raise DataError('PLAN_STEP_BOUNDARY', detail)


def validate_regression(record):
    validate_release(record, 'regression')


def validate_execution(record, flow):
    validate_release(record, flow)


def validate_tool_in(db, sid, name):
    if name not in {'modeling.regression_plan_execute', 'modeling.regress', 'experiments.study_execute',
                    'experiments.study_submit', 'workspace.preprocess'}:
        return
    record = read_in(db, sid)
    if name == 'workspace.preprocess':
        if record and re.search(r'不(?:执行|训练)|只.*(?:保存|草稿)|新建.*方案',
                                record['document']['steps'][record['step']]):
            raise DataError('PLAN_STEP_BOUNDARY', '该操作超出当前获准步骤；没有执行')
        return
    request = current_request(sid)
    flow = 'regression' if name.startswith('modeling.') else 'study'
    validate_release(record, flow, admitted=request.record if request else UNBOUND)


def validate_tool(database, sid, name):
    with connect_database(database) as db:
        validate_tool_in(db, sid, name)


def validate_operation(database, sid, flow):
    """Native numerical submission paths obey the gate too, not just tools."""
    request = current_request(sid)
    validate_release(read(database, sid), flow, admitted=request.record if request else UNBOUND)
