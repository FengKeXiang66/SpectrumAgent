"""Server-bound goals. A model proposal has no execution or authorization fields."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from threading import Event
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from backend.database import connect_database, guarded_by, write_guard
from spectrumagent.data import DataError
from .execution import RequestCancelled

TOOL = 'goals.intent'


class Intent(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    intent: Literal['question', 'revise', 'clarify']


def propose(args):
    return {'intent': args.intent}


def decision(registry, reply):
    from .llm import check_reply, validate_tool_response
    from .tool_policy import Caller
    check_reply(reply)
    validate_tool_response(reply)
    if len(reply.tool_calls) != 1 or reply.tool_calls[0].name != TOOL:
        raise DataError('GOAL_INTENT_INVALID', '指令存在歧义，请核对。')
    tool = registry.resolve(TOOL)
    tool.policy.authorize(Caller.MODEL, {})
    return registry._invoke(tool, reply.tool_calls[0].arguments_json)['intent']


def now():
    return datetime.now(timezone.utc).isoformat()


def latest(db, sid):
    row = db.execute("""SELECT goal_id,goal_version,document FROM agent_goal
        WHERE session_id=? ORDER BY goal_version DESC LIMIT 1""", (sid,)).fetchone()
    return (row[0], row[1], json.loads(row[2])) if row else (None, 0, {})


def pending(db, sid):
    return db.execute("""SELECT status FROM agent_instruction WHERE session_id=?
        AND status IN ('accepted','pending','clarify','interrupted') ORDER BY seq LIMIT 1""", (sid,)).fetchone()


def owned(db, sid, project):
    return db.execute("""SELECT 1 FROM agent_session s JOIN desktop_project d ON d.singleton=1
        AND d.project_id=s.project_id WHERE s.id=? AND s.project_id=?
        AND NOT EXISTS (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)""",
        (sid, project)).fetchone()


class Obsolete(RequestCancelled):
    pass


@dataclass(frozen=True)
class Binding:
    database: object
    sid: str
    project: str
    gid: str | None
    version: int
    request: str

    def current(self, db):
        # An execution lease belongs to the session's bound project, not to the
        # singleton project currently selected on the desktop. Selecting another
        # project must not abort running session writes or card reviews.
        session_bound = db.execute("""SELECT 1 FROM agent_session s
            WHERE s.id=? AND s.project_id=?
            AND NOT EXISTS (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)""",
            (self.sid, self.project)).fetchone()
        return bool(session_bound) and latest(db, self.sid)[:2] == (self.gid, self.version)

    def verify(self, db):
        if not self.current(db) or pending(db, self.sid):
            raise Obsolete()

    def check(self):
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            self.verify(db)

    def context(self):
        if not self.version:
            return []
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            self.verify(db)
            return context(db, self.sid)


def admit(db, sid, rid, root):
    from .state import _failure
    project = db.execute('SELECT project_id FROM agent_session WHERE id=?', (sid,)).fetchone()[0]
    gid, version, _ = latest(db, sid)
    if pending(db, sid):
        raise _failure('GOAL_PENDING', '插话待处理，请先核对目标。', 409)
    if root != rid:
        original = db.execute("""SELECT goal_id,goal_version FROM agent_goal_binding
            WHERE session_id=? AND request_id=?""", (sid, root)).fetchone()
        if (original or (None, 0)) != (gid, version):
            raise _failure('GOAL_CHANGED', '目标已更新，旧请求仅供查阅。', 409)
    db.execute('INSERT INTO agent_goal_binding VALUES(?,?,?,?,?)', (sid, rid, project, gid, version))


def load(database, sid, rid):
    with connect_database(database) as db:
        row = db.execute("""SELECT project_id,goal_id,goal_version FROM agent_goal_binding
            WHERE session_id=? AND request_id=?""", (sid, rid)).fetchone()
        return Binding(database, sid, *row, rid)


def safe_text(text):
    from .llm import _egress_blocked, _mask_drive_paths
    from .observations import PRIVATE_HANDLE
    import re
    value = PRIVATE_HANDLE.sub('[本机引用]', _mask_drive_paths(text))
    value = re.sub(r'(?i)[^\s，。；、"<>]+\.(?:csv|xlsx?|npz|npy|mat|hdr|img|raw|json)\b', '[本机文件]', value)
    if _egress_blocked(value):
        raise DataError('EGRESS_BLOCKED', '目标含不可外发内容，请移除敏感信息。')
    return value


def interrupted_input(db, sid, instruction):
    """Only the exact live input pinned at admission, never a nearby chat turn."""
    row = db.execute("""SELECT json_extract(e.payload_json,'$.content'),
        (p.phase='draft' AND p.revision IS NOT NULL) OR EXISTS (
            SELECT 1 FROM agent_goal_task t WHERE t.session_id=i.session_id AND t.project_id=i.project_id
            AND t.request_id=i.active_request AND t.goal_id IS i.goal_id AND t.goal_version=i.expected
            AND t.state IN ('queued','claimed','started'))
        FROM agent_instruction i JOIN agent_session_event e
        ON e.session_id=i.session_id AND e.request_id=i.active_request
        JOIN agent_request_progress p ON p.session_id=e.session_id AND p.request_id=e.request_id
        WHERE i.session_id=? AND i.request_id=? AND e.kind='user' AND e.origin='live'
        AND e.source_key=i.active_request||':input' AND p.stopped=0 AND p.root=i.active_request
        AND NOT EXISTS (SELECT 1 FROM agent_session_event x WHERE x.session_id=e.session_id
            AND x.request_id=e.request_id AND x.kind='error' AND json_extract(x.payload_json,'$.code')='EGRESS_BLOCKED')
        """, (sid, instruction)).fetchone()
    if row and row[0]:
        return safe_text(row[0]), bool(row[1])


def background(text):
    # Keep the interruption channel's existing bound. Never treat a prefix
    # as the full request when a trailing correction may be missing.
    note = '下一条为插话时的请求，仅供核对上下文，不代表已确认目标或授权。范围不明时先澄清。'
    if len(text) > 2048:
        note += '原文过长，仅展示开头，涉及未展示的范围或限制请先澄清。'
    return [dict(role='system', content=note), dict(role='user', content=text[:2048])]


def context(db, sid):
    _, version, doc = latest(db, sid)
    if not version:
        return []
    # No internal ids, budget references, credentials or arbitrary stored fields.
    items = []
    if doc.get('background_from'):
        prior = interrupted_input(db, sid, doc['background_from'])
        if prior:
            items.extend(background(prior[0]))
    items.append(dict(role='system', content=f'科研目标 v{version}，以下为历次用户目标及约束，后文更正优先。'
                      '目标不提供执行许可，历史动作与旧卡片不可复用。'))
    for text in [doc['objective'], *doc['constraints']]:
        items.append(dict(role='user', content=safe_text(text)))
    return items


def invalidate(db, sid):
    tables = {t[0] for t in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # Keep historical inputs/receipts intact. Retire only outstanding capabilities.
    if 'agent_step' in tables:
        from .state import AgentStore, _rows
        for step in _rows(db, "SELECT * FROM agent_step WHERE session_id=? AND status='human_check_pending'", (sid,)):
            AgentStore._finish_step_in(db, step, 'rejected', {'error': 'GOAL_CHANGED'}, 0)
        db.execute("UPDATE agent_round SET status='error' WHERE session_id=? AND status IN ('plan_check','human_check')", (sid,))
    db.execute("""UPDATE agent_session SET context_json=json_remove(context_json,'$.operation_authorization',
        '$.annotation_pending_target','$.task_target') WHERE id=? AND json_valid(context_json)""", (sid,))
    for table in ('experiment_confirmation', 'study_draft', 'agent_step_plan'):
        if table in tables:
            db.execute(f'DELETE FROM {table} WHERE session_id=?', (sid,))
    if 'experiment_dialogue' in tables:
        db.execute("""UPDATE experiment_dialogue SET reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL
            WHERE session_id=? AND run_status='idle' AND NOT EXISTS
            (SELECT 1 FROM agent_goal_task WHERE session_id=? AND flow='experiment' AND state='started'
             AND task_id IN (SELECT task_id FROM experiment_task WHERE status IN ('queued','running')))""", (sid, sid))
    if 'inference_draft' in tables:
        db.execute("""UPDATE inference_draft SET reviewed_revision=NULL,review_turn=NULL,review_json=NULL
            WHERE session_id=? AND active=1""", (sid,))
    if 'sampling_review' in tables:
        db.execute("""DELETE FROM sampling_review WHERE session_id=?
            AND json_extract(state_json,'$.card.status')='review'""", (sid,))


def revise(db, sid, project, rid, text, source):
    gid, version, old = latest(db, sid)
    obj = db.execute("""SELECT scope_kind,dataset_version_ref FROM agent_session_scope WHERE session_id=?""",
                     (sid,)).fetchone()
    evidence = [r[0] for r in db.execute("""SELECT id FROM agent_step WHERE session_id=? AND status='ok'
                           ORDER BY rowid DESC LIMIT 8""", (sid,))]
    # Policy and budget pointers are read-only. No token, quota or executable payload is copied.
    auth = db.execute("""SELECT json_extract(context_json,'$.operation_authorization.source_request_id')
        FROM agent_session WHERE id=? AND json_valid(context_json)""", (sid,)).fetchone()
    from .open_access import MAX_TOOL_CALLS, MAX_WORKFLOW_BATCHES, MAX_WORKFLOW_STEPS
    budget = dict(policy='open_access', calls=MAX_TOOL_CALLS, batches=MAX_WORKFLOW_BATCHES,
                  steps=MAX_WORKFLOW_STEPS)
    prior = interrupted_input(db, sid, rid) if not version and source == 'instruction' else None
    # A live message alone proves authorship, not scientific intent. Keep
    # only its reference unless the server bound a draft or task to it.
    objective = prior[0] if prior and prior[1] else old.get('objective')
    doc = dict(object=obj, objective=objective or text,
               constraints=[*old.get('constraints', []), text] if objective else [],
               evidence=evidence, authorization_ref=auth[0] if auth else None,
               budget_ref=budget)
    if prior and not prior[1]:
        doc['background_from'] = rid
    elif old.get('background_from'):
        doc['background_from'] = old['background_from']
    if len(json.dumps(doc, ensure_ascii=False)) > 16384:
        raise DataError('GOAL_LIMIT', '累计目标过长，请新建会话。')
    invalidate(db, sid)
    db.execute("INSERT INTO agent_goal VALUES(?,?,?,?,?,?,?,?)",
               (sid, project, gid or str(uuid4()), version+1, rid, source, json.dumps(doc), now()))
    return version+1


def record_message(binding, registry, reply):
    # This can only consume the server-journalled user turn, never model text.
    binding.check()
    action = decision(registry, reply)
    if action != 'revise':
        return dict(intent=action, goal_version=binding.version)
    with guarded_by(None), connect_database(binding.database) as db:
        db.execute('BEGIN IMMEDIATE')
        binding.verify(db)
        row = db.execute("""SELECT json_extract(e.payload_json,'$.content') FROM agent_session_event e
            JOIN agent_session_request r USING(session_id,request_id)
            WHERE e.session_id=? AND e.request_id=? AND e.kind='user' AND e.origin='live'
            AND r.status='running' AND r.input_kind='content'
            AND EXISTS (SELECT 1 FROM agent_request_progress p WHERE p.request_id=r.request_id
                AND p.session_id=r.session_id AND p.stopped=0)""", (binding.sid, binding.request)).fetchone()
        if not row or not row[0]:
            raise Obsolete()
        version = revise(db, binding.sid, binding.project, binding.request, safe_text(row[0]), 'message')
    return dict(intent=action, goal_version=version)


@contextmanager
def worker_context():
    # Workers own an immutable submission. Never inherit the conversational write lease.
    with guarded_by(None):
        yield


def enqueue(db, task, flow, binding=None):
    binding = binding or write_guard.get()
    if binding:
        binding.verify(db)
        db.execute("INSERT INTO agent_goal_task VALUES(?,?,?,?,?,?,?,'queued')",
                   (task, binding.sid, binding.project, flow, binding.gid, binding.version, binding.request))


def start_task(binding, task, *, claim=False, cancelled=None):
    if not binding:
        return
    before, after = ('queued','claimed') if claim else ('claimed','started')
    # A question must not consume the reservation. Wait without a SQLite or service lock.
    with guarded_by(None):
        while True:
            with connect_database(binding.database) as db:
                db.execute('BEGIN IMMEDIATE')
                saved = db.execute("""SELECT session_id,project_id,goal_id,goal_version,request_id,state,flow
                    FROM agent_goal_task WHERE task_id=?""", (task,)).fetchone()
                if not saved or saved[:6] != (binding.sid, binding.project, binding.gid, binding.version, binding.request, before):
                    raise DataError('GOAL_TASK_CONFLICT', '任务领取记录不匹配。')
                if cancelled and (cancelled() if callable(cancelled) else cancelled.is_set()):
                    raise DataError(saved[6].upper()+'_CANCELLED', '任务已取消。')
                stale = not binding.current(db)
                if stale or not pending(db, binding.sid):
                    db.execute('UPDATE agent_goal_task SET state=? WHERE task_id=?',
                               ('obsolete' if stale else after, task))
                    break
            Event().wait(.1)
    if stale:
        raise DataError('GOAL_CHANGED', '科研目标已更新，旧任务未执行。')
