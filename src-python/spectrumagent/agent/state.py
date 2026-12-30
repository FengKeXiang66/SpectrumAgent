"""Session routing, durable rounds and SQLite-authoritative continuations."""
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
import json
import re
from time import perf_counter_ns
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error
from . import route_trace
from .llm import (LLMClient, OpenAICompatibleClient, _json, redact_reasoning,
                  require_safe_record, sensitive, sensitive_input, sensitive_error)
from .skill import _write, active_skill
from .local_admin import local_hint, private_history, require_agent_access
from .conversation import model_tool_content
from . import context as memory


_APPROVE = re.compile(r"(?:请)?(?:批准(?:执行)?|同意(?:执行)?|确认(?:保存|执行)?|继续(?:执行)?|保存(?:这一版)?|可以(?:执行)?|好(?:的)?|是)")
_REJECT = re.compile(r"(?:请)?(?:拒绝|取消|不同意|不批准|停止|不要(?:执行|保存)?|先别(?:执行|保存))")


def _choose_card(draft=None, *, note=None):
    response = dict(question='无法确定你要处理哪一项。请在对应卡片上选择确认或拒绝，或明确指定训练、推理或寻优方案。未执行任何操作。',
                    request_status='finished', reply_status='needs_input', task_result='needs_input')
    if note:
        response['question'] = note
    if draft is not None:
        response['draft'] = draft
    yield 'clarify', response


class State(str, Enum):
    IDLE = "IDLE"
    PARSE = "PARSE"
    CALL_TOOL = "CALL_TOOL"
    INTERPRET = "INTERPRET"
    DONE = "DONE"
    CLARIFY = "CLARIFY"
    HUMAN_CHECK = "HUMAN_CHECK"
    PLAN_CHECK = "PLAN_CHECK"
    ERROR = "ERROR"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _failure(code, detail, status=400):
    error = DataError(code, detail)
    error.status_code = status
    return error


def install_guards(db):
    for table, columns in (
        ("agent_session", "id,created_at"),
        ("agent_round", "id,session_id,seq,user_message,calls_json,created_at,turn_id,draft_bindings_json"),
        ("agent_step", "id,session_id,round_id,seq,tool,arguments_json,created_at,tool_call_id"),
        ("agent_plan_action", "id,session_id,round_id,action,seq_ref,reason,created_at"),
    ):
        db.execute(f"DROP TRIGGER IF EXISTS {table}_immutable")
        db.execute(f"""CREATE TRIGGER {table}_immutable
            BEFORE UPDATE OF {columns} ON {table}
            BEGIN SELECT RAISE(ABORT,'AGENT_IMMUTABLE'); END""")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table}
            BEGIN SELECT RAISE(ABORT,'AGENT_IMMUTABLE'); END""")
    # skill_version_id moves only through the sanctioned built-in v1 -> v2 upgrade.
    # It is guarded separately: the update is allowed only while the upgrade guard row
    # exists and only toward the active built-in skill. Every other attempt aborts.
    db.execute("""CREATE TABLE IF NOT EXISTS skill_upgrade_guard (
        id INTEGER PRIMARY KEY CHECK (id = 1))""")
    db.execute("DROP TRIGGER IF EXISTS agent_session_skill_upgrade")
    db.execute("""CREATE TRIGGER agent_session_skill_upgrade
        BEFORE UPDATE OF skill_version_id ON agent_session
        WHEN NOT EXISTS (SELECT 1 FROM skill_upgrade_guard)
          OR NEW.skill_version_id NOT IN (SELECT id FROM skill_version WHERE status='active')
        BEGIN SELECT RAISE(ABORT,'AGENT_IMMUTABLE'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS skill_upgrade_guard_once
        BEFORE INSERT ON skill_upgrade_guard
        WHEN (SELECT COUNT(*) FROM skill_upgrade_guard) >= 1
        BEGIN SELECT RAISE(ABORT,'AGENT_IMMUTABLE'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS agent_title_once BEFORE UPDATE OF title ON agent_session
        WHEN NOT (OLD.title='' AND NEW.title IS NOT NULL AND length(NEW.title)>0)
        BEGIN SELECT RAISE(ABORT,'AGENT_IMMUTABLE'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS agent_step_transition
        BEFORE UPDATE OF status,result_digest,result_summary,latency_ms ON agent_step
        WHEN NOT (OLD.status='human_check_pending' AND NEW.status IN ('ok','rejected','error'))
        BEGIN SELECT RAISE(ABORT,'AGENT_TRANSITION_INVALID'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS agent_answer_once
        BEFORE UPDATE OF assistant_content ON agent_round
        WHEN OLD.assistant_content IS NOT NULL OR NEW.assistant_content IS NULL
        BEGIN SELECT RAISE(ABORT,'AGENT_IMMUTABLE'); END""")
    db.execute("DROP TRIGGER IF EXISTS agent_round_transition")
    db.execute("""CREATE TRIGGER agent_round_transition BEFORE UPDATE OF status ON agent_round
        WHEN NOT ((OLD.status='running' AND NEW.status IN ('human_check','done','error'))
               OR (OLD.status='human_check' AND NEW.status IN ('running','done','error'))
               OR (OLD.status='plan_check' AND NEW.status IN ('running','done','error')))
        BEGIN SELECT RAISE(ABORT,'AGENT_TRANSITION_INVALID'); END""")


def _rows(db, sql, args=()):
    cursor = db.execute(sql, args)
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


class AgentStore:
    def __init__(self, database):
        self.database = database

    def session(self, identifier):
        with connect_database(self.database) as db:
            return self.session_in(db, identifier)

    @staticmethod
    def session_in(db, identifier):
        rows = _rows(db, "SELECT * FROM agent_session WHERE id=?", (identifier,))
        if rows and rows[0].get('project_id'):
            from spectrumagent.projects import require_project
            require_project(db, rows[0]['project_id'])
        if not rows:
            raise _failure("SESSION_NOT_FOUND", "会话不存在", 404)
        return rows[0]

    def create_session(self):
        with connect_database(self.database) as db, _write(db):
            try:
                version = active_skill(db)
            except DataError as error:
                error.status_code = 409
                raise
            identifier, timestamp = str(uuid4()), _now()
            columns = {r[1] for r in db.execute('PRAGMA table_info(agent_session)')}
            if 'project_id' in columns:
                from spectrumagent.projects import current, require_project
                db.execute("INSERT INTO agent_session (id,title,skill_version_id,created_at,updated_at,project_id) VALUES (?,?,?,?,?,?)",
                           (identifier, "", version["id"], timestamp, timestamp, require_project(db, current(db))))
            else:
                db.execute("INSERT INTO agent_session (id,title,skill_version_id,created_at,updated_at) VALUES (?,?,?,?,?)",
                           (identifier, "", version["id"], timestamp, timestamp))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_session_scope'").fetchone():
                db.execute("INSERT INTO agent_session_scope(session_id,scope_kind,member_count) VALUES (?,'global',0)", (identifier,))
        return {"id": identifier, "title": "", "skill_version_id": version["id"], "created_at": timestamp}

    def skill(self, session_id):
        session = self.session(session_id)
        with connect_database(self.database) as db:
            return _rows(db, "SELECT * FROM skill_version WHERE id=?", (session["skill_version_id"],))[0]

    def steps(self, session_id, round_id=None):
        self.session(session_id)
        with connect_database(self.database) as db:
            if round_id is not None:
                return _rows(db, "SELECT * FROM agent_step WHERE session_id=? AND round_id=? ORDER BY seq", (session_id, round_id))
            return _rows(db, "SELECT * FROM agent_step WHERE session_id=? ORDER BY seq", (session_id,))

    def rounds(self, session_id, *, exclude_round_id=None, limit=None, include_incomplete=False):
        """Latest completed user turns, including all their dependent batches."""
        self.session(session_id)
        with connect_database(self.database) as db:
            status_filter = "" if include_incomplete else " AND status='done'"
            sql = "SELECT * FROM agent_round WHERE session_id=?" + status_filter
            args = [session_id]
            if exclude_round_id is not None:
                sql += " AND id<>?"
                args.append(exclude_round_id)
            if limit is not None:
                sql += " AND COALESCE(turn_id,id) IN (SELECT COALESCE(turn_id,id) FROM agent_round WHERE session_id=?" + status_filter + " GROUP BY COALESCE(turn_id,id) ORDER BY MAX(seq) DESC LIMIT ?)"
                args.extend((session_id, max(0, int(limit))))
            return _rows(db, sql + " ORDER BY seq", args)

    def context(self, session_id):
        return json.loads(self.session(session_id)["context_json"])

    def save_context(self, session_id, context):
        with connect_database(self.database) as db, _write(db):
            self.save_context_in(db, session_id, context)

    @staticmethod
    def save_context_in(db, session_id, context):
        require_safe_record(context)
        value = _json(context)
        if len(value.encode("utf-8")) > memory.CONTEXT_BYTES:
            raise _failure("AGENT_CONTEXT_LIMIT", "任务上下文过大，请缩小数据范围")
        db.execute("UPDATE agent_session SET context_json=? WHERE id=?", (value, session_id))

    def save_answer(self, round_id, content):
        require_safe_record(content)
        with connect_database(self.database) as db, _write(db):
            db.execute("UPDATE agent_round SET assistant_content=? WHERE id=? AND assistant_content IS NULL", (content, round_id))

    def turn_rounds(self, session_id, turn_id):
        with connect_database(self.database) as db:
            return _rows(db, "SELECT * FROM agent_round WHERE session_id=? AND COALESCE(turn_id,id)=? ORDER BY seq", (session_id, turn_id))

    @staticmethod
    def _require_idle(db, session_id):
        if db.execute("SELECT 1 FROM agent_round WHERE session_id=? AND status='running'", (session_id,)).fetchone():
            raise _failure("INVALID_REQUEST", "本轮尚未结束")

    def preflight(self, session_id, check_id=None, plan_id=None):
        self.session(session_id)
        with connect_database(self.database) as db:
            self._require_idle(db, session_id)
            if plan_id is not None:
                rounds = _rows(db, """SELECT * FROM agent_round r WHERE id=? AND session_id=?
                    AND (status='plan_check' OR (status='human_check' AND NOT EXISTS (
                        SELECT 1 FROM agent_step s WHERE s.round_id=r.id AND s.session_id=r.session_id
                        AND s.status='human_check_pending')))""", (plan_id, session_id))
                if rounds:
                    return rounds[0], None
            elif check_id is not None:
                steps = _rows(db, "SELECT * FROM agent_step WHERE id=? AND session_id=? AND status='human_check_pending'",
                              (check_id, session_id))
                if steps:
                    rounds = _rows(db, "SELECT * FROM agent_round WHERE id=? AND session_id=? AND status='human_check'",
                                   (steps[0]["round_id"], session_id))
                    if rounds:
                        return rounds[0], steps[0]
            else:
                return None
        raise _failure("INVALID_REQUEST", "确认引用不存在或已处理")

    def pending(self, session_id):
        """Legacy single-card display and busy flag. Never selects an approval."""
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            self.session_in(db, session_id)
            rows = self._pending_rows(db, session_id, single=True)
            if not rows:
                return None
            check = rows[0].pop('check_id')
            return rows[0], check

    @staticmethod
    def _check_confirmation_owner(db, session_id):
        from spectrumagent import projects
        if any(col[1] == 'project_id' for col in db.execute('PRAGMA table_info(agent_session)')):
            projects.require(db, 'session', session_id)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_session_archive'").fetchone() and db.execute(
                    'SELECT 1 FROM agent_session_archive WHERE session_id=?', (session_id,)).fetchone():
                raise _failure('SESSION_ARCHIVED', '会话已从列表移除', 404)

    def pending_candidates(self, session_id, db=None):
        """Keep blocked cards visible to disambiguation, including incomplete legacy rows."""
        if db is None:
            with connect_database(self.database) as connection:
                return self.pending_candidates(session_id, connection)
        self._check_confirmation_owner(db, session_id)
        return self._pending_rows(db, session_id)

    @staticmethod
    def _pending_rows(db, session_id, *, single=False, display=False):
        columns = 'r.*' if single else 'r.id,r.status,s.tool,s.arguments_json'
        if display:
            columns += ',r.session_id,r.calls_json,s.result_summary'
        return _rows(db, f"""SELECT {columns},s.id AS check_id
            FROM agent_round r LEFT JOIN agent_step s ON r.status='human_check'
                AND s.session_id=r.session_id AND s.round_id=r.id AND s.status='human_check_pending'
            WHERE r.session_id=? AND r.status IN ('plan_check','human_check') ORDER BY r.seq,s.seq
            {'LIMIT 1' if single else ''}""", (session_id,))

    def new_round(self, session_id, content, calls, status="running", *, turn_id=None, draft_bindings=None):
        require_safe_record([content, calls])
        with connect_database(self.database) as db, _write(db):
            self._require_idle(db, session_id)
            identifier, timestamp = str(uuid4()), _now()
            seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM agent_round WHERE session_id=?", (session_id,)).fetchone()[0]
            db.execute("INSERT INTO agent_round (id,session_id,seq,user_message,calls_json,status,created_at,turn_id,draft_bindings_json) VALUES (?,?,?,?,?,?,?,?,?)",
                       (identifier, session_id, seq, content, _json(calls), status, timestamp, turn_id or identifier,
                        _json(draft_bindings) if draft_bindings else None))
            if any(c['name'] == 'workspace.preprocess' for c in calls):
                from .preprocess_authorization import bind_waiting_inputs
                bind_waiting_inputs(db, session_id, identifier, calls, waiting=status == 'plan_check')
            if content and db.execute("SELECT title FROM agent_session WHERE id=?", (session_id,)).fetchone()[0] == "":
                db.execute("UPDATE agent_session SET title=? WHERE id=?", (' '.join(content.split())[:40], session_id))
            db.execute("UPDATE agent_session SET updated_at=? WHERE id=?", (timestamp, session_id))
            return _rows(db, "SELECT * FROM agent_round WHERE id=?", (identifier,))[0]

    def round_status(self, round_id, status):
        with connect_database(self.database) as db, _write(db):
            db.execute("UPDATE agent_round SET status=? WHERE id=?", (status, round_id))
            db.execute("UPDATE agent_session SET updated_at=? WHERE id=(SELECT session_id FROM agent_round WHERE id=?)", (_now(), round_id))

    def _pending_in(self, db, session_id, continuation, guard):
        row, pending = continuation
        self._check_confirmation_owner(db, session_id)
        self._require_idle(db, session_id)
        live = _rows(db, "SELECT * FROM agent_round WHERE id=? AND session_id=? AND status=?",
                     (row['id'], session_id, row['status']))
        if not live or live[0] != row:
            raise _failure('INVALID_REQUEST', '确认已处理或已变化，请核对当前卡片')
        if pending and not db.execute(
                "SELECT 1 FROM agent_step WHERE session_id=? AND round_id=? AND id=? AND status='human_check_pending'",
                (session_id, row['id'], pending['id'])).fetchone():
            raise _failure('INVALID_REQUEST', '人工确认已变化，请核对当前卡片')
        if not pending and row['status'] == 'human_check' and db.execute(
                "SELECT 1 FROM agent_step WHERE round_id=? AND status='human_check_pending'", (row['id'],)).fetchone():
            raise _failure('INVALID_REQUEST', '请在对应人工确认卡片上处理。')
        if guard:
            guard(db)

    @staticmethod
    def _record_action(db, row, plan):
        if plan:
            action, ref, reason = plan
            require_safe_record(reason)
            # Record new approvals too. Absence of a legacy action cannot prove
            # that a multi-write plan passed the current scheduling gate.
            db.execute("INSERT INTO agent_plan_action (id,session_id,round_id,action,seq_ref,reason,created_at) VALUES (?,?,?,?,?,?,?)",
                       (str(uuid4()), row['session_id'], row['id'], action, ref,
                        '批准原计划' if action == 'approve' else reason, _now()))

    def reject_confirmation(self, session_id, continuation, plan, guard):
        """Close exactly this card without requiring obsolete handlers or live inputs."""
        row, pending = continuation
        answer = '已拒绝、未执行后续操作' if pending else '计划已拒绝、未执行'
        with connect_database(self.database) as db, _write(db):
            self._pending_in(db, session_id, continuation, guard)
            self._record_action(db, row, plan)
            step, count = None, 0
            if pending:
                step = self._finish_step_in(db, pending, 'rejected', {'error': 'HUMAN_REJECTED'}, 0)
                count = db.execute("SELECT COUNT(*) FROM agent_step WHERE session_id=? AND round_id=?",
                                   (session_id, row['id'])).fetchone()[0]
            db.execute("UPDATE agent_round SET status='done' WHERE id=?", (row['id'],))
            db.execute("UPDATE agent_round SET assistant_content=? WHERE id=? AND assistant_content IS NULL",
                       (answer, row['id']))
            db.execute("UPDATE agent_session SET updated_at=? WHERE id=?", (_now(), session_id))
            return step, {'content': answer, 'step_count': count}

    def claim_confirmation(self, session_id, continuation, *, plan, group, prefix, guard, tools):
        """Only the checked effective plan can transition to running."""
        from .effects import review_calls, resume_offset
        row, pending = continuation
        with connect_database(self.database) as db, _write(db):
            self._pending_in(db, session_id, continuation, guard)
            original = review_calls(tools, row)
            actions = db.execute("SELECT session_id,action,seq_ref FROM agent_plan_action WHERE round_id=?",
                                 (row['id'],)).fetchall()
            if pending:
                if len(actions) > 1 or actions and (
                        actions[0][0] != session_id or actions[0][1] not in {'approve', 'skip', 'rollback'}
                        or actions[0][1] != 'approve' and not 1 <= (actions[0][2] or 0) <= len(original)):
                    raise _failure('INVALID_REQUEST', '原计划的处理记录异常，请拒绝后重新审阅。')
            elif actions or row['status'] != 'plan_check':
                raise _failure('INVALID_REQUEST', '该计划无法继续，请拒绝后重新审阅。')
            calls, info = self.effective_calls_in(db, row['id'], original, plan=plan)
            if calls != group.calls or (info['rolled_back_from'] or 1) - 1 != group.start:
                raise _failure('INVALID_REQUEST', '确认计划已变化，请核对当前卡片')
            steps = _rows(db, "SELECT * FROM agent_step WHERE session_id=? AND round_id=? ORDER BY seq",
                          (session_id, row['id']))
            if steps != prefix:
                raise _failure('INVALID_REQUEST', '执行记录已变化，请核对当前卡片')
            offset = resume_offset(db, row, pending, group, steps)
            tools.recheck_confirmation(db, row['id'], original, group, offset, pending)
            self._record_action(db, row, plan)
            db.execute("UPDATE agent_round SET status='running' WHERE id=?", (row['id'],))
            return offset

    def effective_calls(self, round_id, db=None, *, plan=None):
        if db is None:
            with connect_database(self.database) as connection:
                return self.effective_calls(round_id, connection, plan=plan)
        calls = json.loads(db.execute("SELECT calls_json FROM agent_round WHERE id=?", (round_id,)).fetchone()[0])
        return self.effective_calls_in(db, round_id, calls, plan=plan)

    @staticmethod
    def effective_calls_in(db, round_id, calls, *, plan=None):
        actions = _rows(db, "SELECT * FROM agent_plan_action WHERE round_id=? ORDER BY rowid DESC LIMIT 1", (round_id,))
        action = actions[0] if actions else None
        if plan and plan[0] in {"skip", "rollback", "reject"}:
            action = {"action": plan[0], "seq_ref": plan[1]}
        start, stop = 0, len(calls)
        if action:
            if action["action"] == "reject":
                stop = 0
            elif action["action"] == "skip":
                stop = action["seq_ref"] - 1
            elif action["action"] == "rollback":
                start = action["seq_ref"] - 1
        skipped = [{"seq": index + 1, "tool": call["name"]} for index, call in enumerate(calls) if not start <= index < stop]
        return calls[start:stop], {"skipped": skipped,
            "rolled_back_from": action["seq_ref"] if action and action["action"] == "rollback" else None}

    def cancel_running(self, round_id):
        from backend.database import guarded_by
        with guarded_by(None), connect_database(self.database) as db, _write(db):
            row = db.execute("UPDATE agent_round SET status='error' WHERE id=? AND status='running'", (round_id,))
            if row.rowcount:
                db.execute("UPDATE agent_session SET updated_at=? WHERE id=(SELECT session_id FROM agent_round WHERE id=?)", (_now(), round_id))

    def add_step(self, round_, tool, arguments, status, summary, latency, *, tool_call_id=None):
        with connect_database(self.database) as db, _write(db):
            return self.add_step_in(db, round_, tool, arguments, status, summary, latency, tool_call_id)

    @staticmethod
    def add_step_in(db, round_, tool, arguments, status, summary, latency, tool_call_id):
        from .experiment_authorization import TRAINING_WRITES
        if status == 'rejected' and tool in TRAINING_WRITES:
            summary = dict(summary, operation='write', committed=False, draft_changed=False)
        if summary.get('operation') in ('read', 'write', 'preflight') and summary.get('object_ref'):
            # A subsequent lookup or no-op cannot undo a verified commit.
            changed = summary.get('committed') is True or db.execute("""
                SELECT 1 FROM agent_step s JOIN agent_round r ON r.id=s.round_id
                WHERE s.session_id=? AND COALESCE(r.turn_id,r.id)=? AND s.status='ok'
                AND json_extract(s.result_summary,'$.object_ref')=?
                AND json_extract(s.result_summary,'$.committed')=1 LIMIT 1""",
                (round_['session_id'], round_.get('turn_id') or round_['id'], summary['object_ref'])).fetchone() is not None
            summary = dict(summary, turn_draft_changed=changed)
        require_safe_record([tool, arguments, summary, tool_call_id])
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM agent_step WHERE session_id=?", (round_["session_id"],)).fetchone()[0]
        identifier = str(uuid4())
        text = _json(summary)
        digest = None if status == "rejected" else sha256(text.encode("utf-8")).hexdigest()
        db.execute("INSERT INTO agent_step (id,session_id,round_id,seq,tool,arguments_json,result_digest,result_summary,status,latency_ms,created_at,tool_call_id) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (identifier, round_["session_id"], round_["id"], seq, tool,
                    _json(arguments), digest, text, status, latency, _now(), tool_call_id))
        if status == "human_check_pending":
            if tool in ('modeling.regress','modeling.infer'):
                from spectrumagent.review_sources import numerical_current
                numerical_current(db,round_['session_id'],identifier,tool,arguments,issue=True)
            db.execute("UPDATE agent_round SET status='human_check' WHERE id=?", (round_["id"],))
            db.execute("UPDATE agent_session SET updated_at=? WHERE id=?", (_now(), round_["session_id"]))
        return _rows(db, "SELECT * FROM agent_step WHERE id=?", (identifier,))[0]

    def finish_step(self, step, status, summary, latency):
        with connect_database(self.database) as db, _write(db):
            return self._finish_step_in(db, step, status, summary, latency)

    @staticmethod
    def _finish_step_in(db, step, status, summary, latency):
        require_safe_record(summary)
        text = _json(summary)
        digest = None if status == 'rejected' else sha256(text.encode('utf-8')).hexdigest()
        row = db.execute("UPDATE agent_step SET status=?,result_summary=?,result_digest=?,latency_ms=? WHERE id=? AND status='human_check_pending'",
                         (status, text, digest, latency, step['id']))
        if row.rowcount != 1:
            raise _failure('INVALID_REQUEST', '确认已处理')
        return _rows(db, "SELECT * FROM agent_step WHERE id=?", (step['id'],))[0]


class StateMachine:
    def __init__(self, store: AgentStore, session_id: str, llm: LLMClient, tools):
        self.store, self.session_id, self.llm, self.tools = store, session_id, llm, tools
        self.state = State.IDLE  # Request-local execution phase, never a recovery source.

    def _short_target(self, db, text, *, initial=False):
        """A bare decision can only consume a unique, still-pending generic card."""
        from . import step_plan
        from .workflow_rules import regression_review, unique_target
        from spectrumagent.projects import current
        sid = self.session_id
        cards = self.store.pending_candidates(sid, db)
        dialogue = getattr(self.tools, 'experiment_dialogue', None)
        drafts = getattr(self.tools, 'clarification_drafts', None)
        domains = dialogue.confirmations(sid, db) if dialogue else []
        if cards and domains:
            raise _failure('CONFIRMATION_AMBIGUOUS', '另有业务方案等待确认，请在对应卡片上选择操作。')
        if initial and cards:
            # The streaming guard runs inside a write transaction and uses
            # only the narrow, live comparisons below.
            from .session_facts import read_session_in
            from .workflow_rules import decide
            from .workflow_display import choice_note
            facts = read_session_in(db, self.store, sid, drafts=drafts,
                plans=getattr(getattr(self.tools, 'base', self.tools), 'regression_plans', None))
            choice = decide(facts, 'confirm')
            if (not choice.target or choice.target.kind != 'approval'
                    or choice.phase == 'blocked' and _APPROVE.fullmatch(text)):
                raise _failure('CONFIRMATION_AMBIGUOUS', choice_note(choice) + '\n请在对应卡片上选择操作。')
            if (facts.configuration or facts.plan and (text.removeprefix('请') == '继续'
                    or facts.plan['waiting'] and step_plan.NEXT.fullmatch(text))):
                raise _failure('CONFIRMATION_AMBIGUOUS', '当前还有配置或逐步计划，请指定要处理的卡片。')
            card = cards[0]
            if card['status'] == 'human_check' and not card['check_id']:
                raise _failure('INVALID_REQUEST', '确认已失效')
            return card['id'], card['check_id'], facts.plan
        record = step_plan.read_in(db, sid)
        advances = record and record['waiting'] and step_plan.NEXT.fullmatch(text)
        if not cards and not (domains and advances):
            return None
        if (not unique_target(cards, competing=domains or advances or record and text.removeprefix('请') == '继续')
                or drafts and drafts.active_slot(db, current(db), sid)):
            raise _failure('CONFIRMATION_AMBIGUOUS', '请指定要处理的卡片')
        card = cards[0]
        if card['status'] == 'human_check' and not card['check_id']:
            raise _failure('INVALID_REQUEST', '确认已失效')
        # The regression form and a numerical check for that very review
        # are two projections of one target.
        if getattr(getattr(self.tools, 'base', self.tools), 'regression_plans', None):
            review = db.execute("SELECT revision,digest FROM agent_regression_plan WHERE session_id=? AND status='reviewed'",
                                (sid,)).fetchone()
            if review and regression_review(card['tool'], json.loads(card['arguments_json'] or '{}')) != tuple(review):
                raise _failure('CONFIRMATION_AMBIGUOUS', '请指定要处理的卡片')
        return card['id'], card['check_id'], record

    @route_trace.observe
    def message(self, **kwargs):
        if sensitive_input(kwargs):
            return iter([sensitive_error()])
        # Dedicated planners and mapping registries own their own dispatch.
        # Filtering a published catalogue changes visibility only.
        from .scope import ScopedToolRegistry
        closing = (kwargs.get('content') is None and kwargs.get('ui_action') is None
                   and (kwargs.get('decision') == 'reject' or kwargs.get('action') == 'reject'))
        if (not isinstance(self.tools, ScopedToolRegistry) or self.tools.session_id != self.session_id
                or not closing and not self.tools.workflow_bound):
            return self._unavailable()
        from spectrumagent.projects import bind, session_project
        project = session_project(self.store.database, self.session_id)
        from . import step_plan
        dialogue = getattr(self.tools, 'experiment_dialogue', None)
        from .annotation_planner import enabled
        self.tools.online = bool(dialogue and enabled(self.llm))
        online = self.tools.online and bool(kwargs.get('content'))
        selected = binding = None
        inference_review = inference_plan = None
        if dialogue:
            from spectrumagent.experiments import admission
            from spectrumagent.experiments.inference_dialogue import CONFIRM as infer_confirm
            with bind(project), connect_database(self.store.database) as db:
                db.execute('BEGIN')
                selected = admission.desktop(db)
                binding = admission.scope(db, self.session_id)
                if ((kwargs.get('ui_action') or {}).get('kind') == 'inference_confirm'
                        or not online and infer_confirm.fullmatch((kwargs.get('content') or '').strip())):
                    inference_review = dialogue.inference.review_snapshot(db, self.session_id)
                    inference_plan = step_plan.read_in(db, self.session_id)
        # Local constraint only. Never append canvas members to the user prompt.
        self.sampling_cubes = kwargs.pop('sampling_cubes', None)
        self.sampling_stamp = kwargs.pop('sampling_stamp', None)
        if kwargs.get('references'):
            from .object_tools import referenced_turn
            from .request_recovery import bound_stream
            self.store.preflight(self.session_id)
            request = step_plan.StepRequest(self.session_id, step_plan.read(self.store.database, self.session_id),
                control=getattr(self,'control',None), project=project, desktop=selected, scope=binding)
            return bound_stream(project, referenced_turn(self, kwargs['content'], kwargs['references']), request)
        busy = bool(self.store.pending(self.session_id) or dialogue and (dialogue.tasks.active(self.session_id) or dialogue.study.has_active(self.session_id)))
        with bind(project):
            original = kwargs.get('content')
            if hasattr(self.tools, 'annotation_original'):
                self.tools.annotation_original = original.removeprefix('切换到普通对话：') if original else original
                self.tools.annotation_workspace = dict(kwargs.get('workspace') or {})
                if self.tools.annotation_workspace.keys() & {'band_canvas', 'canvas_detached'}:
                    # Coordinates and configuration stay request-local, outside shared canvas memory.
                    kwargs['workspace'] = {k: v for k, v in self.tools.annotation_workspace.items()
                                           if k not in ('band_canvas', 'canvas_detached')}
            text = (original or '').strip().strip("。！! ")
            from .task_commands import Command, command
            from .clarification_flow import bound_reply
            from .training_handoff import intent as handoff_intent
            handoff = handoff_intent(original) if not online and dialogue and self.tools.data_intake else None
            if handoff:
                from .training_handoff import respond
                from .request_recovery import bound_stream
                self.store.preflight(self.session_id)
                request = step_plan.StepRequest(self.session_id, step_plan.read(self.store.database,self.session_id),
                    control=getattr(self,'control',None), project=project, desktop=selected, scope=binding)
                return bound_stream(project,respond(self,original,handoff),request)
            # Explicit local ENVI imports must not be consumed by an incidental
            # query signal in a filename or in the word “已有标注”.
            from .data_intake import IMPORT_REQUEST, PATHS
            local_import = bool(not online and original and PATHS.search(original) and
                                IMPORT_REQUEST.search(PATHS.sub(' ', original).strip()))
            task_read = (command(original, self) if not online and original and not local_import and not bound_reply(original)
                         and all(v is None for k,v in kwargs.items() if k not in ('content','workspace')) else None)
            if isinstance(task_read,Command):
                from .task_control import pin
                route_trace.decision('stop_command' if task_read.action == 'stop' else 'reconcile_command')
                task_read = pin(self,original,task_read)
            from . import foreground_intent
            foreground = not task_read and not kwargs.get('ui_action') and (
                foreground_intent.bound_control(self, original) if online else
                foreground_intent.admit(self, original) or foreground_intent.relevant(original, self.tools))
            self.tools.foreground_turn = foreground
            from . import automatic_dialogue as automatic
            from .annotation_dialogue import LOCK as annotation_lock
            with annotation_lock:
                state = self.tools.service.annotation_dialogue.get(self.session_id)
                auto_control = not task_read and original and automatic.decision(original.strip(),state,online=online)
                pending_auto = state and state.peek() and state.peek().kind=='automatic'
                if (not online and not task_read and original and state and state.control and not busy and not pending_auto
                        and not (dialogue and dialogue.inference.service.has_active(self.session_id))
                        and text in ('停下','停下来','先停下','先停下来','停止','停止当前任务','停一下','停止这个任务')):
                    auto_control = ('automatic','stop',state.control[1],False)
            if foreground:
                auto_control = pending_auto = None
            if auto_control and auto_control[1] not in ('stop','cancel') and busy:
                return _choose_card(note='另有待办或运行中的任务，请先核对要处理的对象。')
            if not online and pending_auto and text in ('好','好的','可以','就这样','同意','是','确认','别启动','先别启动','不要启动','先不跑'):
                return iter([('clarify',dict(topic='sam_trial',request_status='finished',reply_status='needs_input',
                    task_result='needs_input',question='尚未执行，已保留方案。可以先问范围和参数，或明确说明要开始的操作。'))])
            # A bare confirmation cannot choose between multiple pending approvals.
            if online and busy and text == '确认' and len(self.store.pending_candidates(self.session_id)) > 1:
                return _choose_card()
            approve = not online and _APPROVE.fullmatch(text)
            from .band_trials import restricted
            if not online and not foreground and text in ('好', '好的', '可以', '就这样') and getattr(self.tools, 'service', None):
                from .band_eligibility import previous
                if previous(self.tools, 'preprocess.preview'):
                    self.store.preflight(self.session_id)
                    return iter([('clarify', dict(topic='preprocess_trial', request_status='finished',
                        reply_status='needs_input', task_result='needs_input', question='预处理试算未写入配方或草稿，也未启动训练。'))])
                if previous(self.tools, 'annotations.sam_preview'):
                    self.store.preflight(self.session_id)
                    return iter([('clarify', dict(topic='sam_trial', request_status='finished', reply_status='needs_input',
                        task_result='needs_input', question='本轮 SAM 仅供试算。若要继续，请指定字母和要改的数值。'))])
            if not online and not foreground and text in ('好', '好的', '可以', '就这样') and restricted(text, self):
                self.store.preflight(self.session_id)
                return iter([('clarify', dict(topic='band_trial', request_status='finished',
                    reply_status='needs_input', task_result='needs_input',
                    question='草稿未变。验证请在准备卡核对声明并点击“开始开发验证”。应用请在原对比卡点击“应用到当前草稿”。'))])
            if (not online and not task_read and not foreground and not auto_control and (approve or _REJECT.fullmatch(text))
                    and all(v is None for k, v in kwargs.items() if k not in ('content', 'workspace'))):
                self.store.preflight(self.session_id)
                try:
                    with connect_database(self.store.database) as db:
                        db.execute('BEGIN')
                        target = self._short_target(db, text, initial=True)
                except DataError as error:
                    # Keep a visible configuration draft without granting a bare approval.
                    if error.code == 'CONFIRMATION_AMBIGUOUS':
                        from .clarification_flow import active
                        service, draft = active(self)
                        if draft is not None:
                            return _choose_card(service.present(draft), note=error.payload.detail)
                        return _choose_card(note=error.payload.detail)
                    return _choose_card()
                if target:
                    def guard(db):
                        if self._short_target(db, text) != target:
                            raise _failure('CONFIRMATION_AMBIGUOUS', '待确认对象已变化')

                    rid, check, _ = target
                    action = 'approve' if approve else 'reject'
                    kwargs = dict(workspace=kwargs.get('workspace'), guard=guard)
                    if check:
                        kwargs.update(check_id=check, decision=action)
                    else:
                        kwargs.update(plan_id=rid, action=action, reason=None if approve else original)
            from .annotation_dialogue import route as annotation_route
            from .clarification_flow import active as active_configuration, bound_reply
            # Even a replaced or cancelled draft owns its revision-bound reply.
            bound = bound_reply(kwargs.get('content') or '')
            from .band_eligibility import relevant
            from .sam_intent import relevant as sam_read
            from .sam_transfer import requested
            from .preprocess_intent import relevant as image_read
            # Only a bound trial control or offline fallback can preselect a tool.
            local_trial = bool(kwargs.get('content')) and not local_import and not online and not task_read and not bound
            image = foreground or local_trial and image_read(original, self.tools)
            transfer = local_trial and not image and requested(original, self.tools)
            sam = local_trial and not image and sam_read(original, self.tools)
            eligibility = local_trial and not sam and not transfer and relevant(original, self)
            query = task_read
            trial = image or sam or local_trial and not transfer and restricted(original, self)
            trial_topic = ('foreground' if foreground else 'preprocess' if image else 'sam' if sam else 'bands') if trial else None
            if auto_control and not image:
                from .annotation_dialogue import generate as control_events
                annotation = control_events(self,original.strip(),auto_control)
                trial,query = False,None
            else:
                annotation = None if bound or query or eligibility or sam or image else annotation_route(
                    self, kwargs.get('content'), online=online)
            configuration = None if query else active_configuration(self)[1]
            # A CSV import can leave a configuration open. Only a reply bound
            # to it owns this online turn. Keep ordinary tools discoverable.
            direct_turn = bool(query) or trial or bound is not None or annotation is not None or (
                configuration is not None and not online)
            plan_busy = busy or bool(dialogue and dialogue.inference.service.has_active(self.session_id))
            content, record = ((kwargs.get('content'), None) if direct_turn else
                               (original, step_plan.read(self.store.database, self.session_id)) if online else
                               step_plan.prepare(self.store.database, self.session_id, kwargs.get('content'), plan_busy,
                                                 request_id=getattr(self.tools, 'request_id', None)))
            if record and content and content != original:
                from .router import confirmation_command
                from .regression_plan import PREFIX
                if confirmation_command(content) or content.startswith(PREFIX):
                    # Releasing a stored instruction is not fresh user consent.
                    return _choose_card()
            admitted = step_plan.read(self.store.database, self.session_id) if direct_turn else record
            if inference_review is not None and admitted != inference_plan:
                return iter([('error', {'code': 'PLAN_STEP_BOUNDARY', 'detail': '逐步计划已变化，请核对当前步骤后再确认。'})])
            request = step_plan.StepRequest(
                self.session_id, admitted, control=getattr(self, 'control', None),
                project=project, desktop=selected, scope=binding,
                inference_review=inference_review, online=online and not direct_turn,
                released_input=original if record and content != original else None,
                check_id=kwargs.get('check_id') if kwargs.get('decision') == 'approve' else None)
            rejected = kwargs.get('decision') == 'reject' or kwargs.get('action') == 'reject'
            # Only original, independent composer turns may create annotation previews.
            self.allow_annotation_planning = bool(
                content and content == kwargs.get('content') and not direct_turn and configuration is None
                and not busy and not content.startswith('切换到普通对话：')
                and getattr(self.tools, 'data_intake', None) and hasattr(self.tools, 'annotation_epoch'))
            if kwargs.get('content') is not None:
                kwargs['content'] = content
            if annotation is not None:
                route_trace.mark("annotation_control")
                self.store.preflight(self.session_id)
                events = annotation
            elif transfer:
                self.store.preflight(self.session_id)
                if not self.allow_annotation_planning:
                    return _choose_card(note='请先核对当前待办，再单独预览 SAM 方案。')
                self.tools.check_workspace(kwargs.get('workspace'),bind=False)
                from .annotation_planner import route_request
                from .workflow import generate
                events = route_request(self, content, lambda **extra: generate(
                    self,content=content,workspace=kwargs.get('workspace'),**extra))
            else:
                try:
                    with request.bind():
                        events = self._project_message(**kwargs, admitted_query=query if content == original else None,
                                                       trial_topic=trial_topic if content == original else None)
                except DataError as error:
                    if error.code == 'LOCAL_ADMIN_REQUIRED':
                        events = iter([('error', {'code': error.code, 'detail': error.payload.detail})])
                    elif 'guard' in kwargs:
                        return _choose_card()
                    else:
                        raise
        def stream():
            nonlocal record
            plan_action, read_only = None, True
            receipt_only = bool(trial or query or
                                (kwargs.get('ui_action') or {}).get('kind') in ('band_trial_apply', 'band_trial_select', 'band_validation_start'))
            # An unrelated follow-up or an ordinary chat answer is not evidence
            # that the current instruction was handled.
            step_answer = bool(record and content and (content != original or
                               content == record['document']['steps'][record['step']]))
            while True:
                with bind(project), request.bind():
                    try:
                        item = next(events)
                    except StopIteration:
                        return
                # Model prefixes have already passed ReplyPreview across chunks.
                # They are never inputs to plan advancement or receipt detection.
                if item[0] in ('reply_delta', 'round_state'):
                    try:
                        yield item
                    except GeneratorExit:
                        with bind(project), request.bind():
                            events.close()
                        raise
                    continue
                if sensitive(item[1]):
                    events.close()
                    yield sensitive_error()
                    return
                if request.online and request.released_input:
                    record = request.record
                if request.online and item[0] == 'step':
                    from .observations import READS
                    if item[1].get('tool') == step_plan.TOOL:
                        plan_action = item[1]['result_summary']['action']
                    elif item[1].get('tool') not in READS:
                        read_only = False
                if record and not step_plan.kind(record) and item[0] == 'step':
                    result = item[1].get('result_summary', {})
                    from .observations import READS, INFERENCE
                    from .tool_policy import TRIAL_READS
                    tool = item[1].get('tool')
                    if tool in READS | TRIAL_READS and (tool != INFERENCE or result.get('query')):
                        receipt_only = True
                    if item[1].get('status') == 'ok' and (kwargs.get('action') == 'approve'
                            or kwargs.get('decision') == 'approve'
                            or result.get('regression_plan') and result.get('plan_status') in ('draft', 'reviewed')):
                        step_answer = True
                    if item[1].get('tool') in {'experiments.run', 'experiments.study', 'experiments.inference_run',
                                               'experiments.inference_status', 'modeling.infer',
                                               'modeling.classification_infer', 'modeling.classification_task'}:
                        # Only the worker that claimed this task may release its step.
                        receipt_only = True
                    if (item[1].get('tool') == 'modeling.regress' or result.get('regression_plan')) and result.get('run_id'):
                        # Replaying a previous run cannot complete a newly released step.
                        receipt_only = receipt_only or result['run_id'] != request.completed_run
                if record and request.draft_revision and (request.released_input or step_answer) and item[0] == 'clarify' and 'guard' not in kwargs:
                    after = dialogue._read(self.session_id)
                    if after and after['revision'] == request.draft_revision:
                        item = ('done', {**item[1], 'content':item[1].get('question',item[1].get('content','')),
                                         'request_status':'finished','reply_status':'replied'})
                if (item[0] == 'done' and step_plan.reply_can_finish(record, completed_run=request.completed_run,
                        receipt_only=receipt_only, rejected=rejected,
                        step_answer=request.answered if step_plan.kind(record) else step_answer,
                        saved=bool(request.draft_revision and request.released_input),
                        needs_input=item[1].get('reply_status') == 'needs_input')
                        and step_plan.wait(self.store.database, self.session_id, record,
                                tools=self.tools if request.online and request.released_input else None)):
                    record = dict(record, waiting=True)
                    if not request.online or not step_plan.kind(record):
                        item = (item[0], {**item[1], 'content': item[1].get('content','')+f"\n\n当前第{record['step']+1}步的处理结果已报告。等待你确认后进入下一步。",
                                         'step_plan': dict(step=record['step']+1, total=len(record['document']['steps']), waiting=True, revision=record['revision'])})
                if (request.online and step_plan.kind(record) and item[0] in ('done', 'clarify', 'error')
                        and plan_action not in ('edit', 'preview') and item[1].get('code') != 'SESSION_SCOPE_MISMATCH'
                        and step_plan.read(self.store.database, self.session_id) == record):
                    snapshot = step_plan.progress(record, plan_action, request.draft_revision, read_only=read_only)
                    item = (item[0], {**item[1], 'step_plan': snapshot})
                yield item
        return stream()

    @staticmethod
    def _unavailable():
        yield 'error', {'code': 'TOOL_NOT_IMPLEMENTED', 'detail': '当前会话没有可用的流程工具目录，请重新打开会话。'}

    def _project_message(self, *, content=None, check_id=None, decision=None, plan_id=None, action=None, step_ref=None, reason=None, workspace=None, ui_action=None, guard=None, admitted_query=None, trial_topic=None):
        def check_approval(row, check=None):
            require_agent_access(call['name'] for call in json.loads(row["calls_json"]))
            require_safe_record(row["calls_json"])
            from .session_facts import machine_facts
            from .workflow_rules import decide, subjects
            from .workflow_display import describe
            from . import step_plan
            facts = machine_facts(self)
            target = next((n.target for n in subjects(facts) if n.target.kind == 'approval'
                           and n.target.reference == (check or row['id']) and n.target.binding[0] == row['id']), None)
            if not target:
                raise _failure('INVALID_REQUEST', '原确认已处理或不存在。')
            request = step_plan.current_request(self.session_id)
            gate = decide(facts, 'confirm', target, expected_plan=request.record if request else step_plan.UNBOUND)
            if gate.phase == 'blocked':
                # An exact old regression receipt may be read, never re-claimed.
                # The original numerical preflight verifies the run and digest.
                if (gate.reason == 'REVIEW_STALE' and facts.regression and facts.regression[1] in ('running','succeeded')
                        and target.binding[1] == (facts.regression[0], facts.regression[2])):
                    return
                code = 'PLAN_STEP_BOUNDARY' if gate.reason.startswith('PLAN_') else 'PROJECT_RECONFIRM_REQUIRED'
                raise _failure(code, describe(gate), 409)

        if content is not None and all(v is None for v in (ui_action, check_id, decision, plan_id, action, step_ref, reason)):
            from .clarification_flow import bound_reply
            if query := admitted_query:
                self.store.preflight(self.session_id)
                from .task_commands import Command
                route_trace.mark('workflow_control' if isinstance(query,Command) else 'workflow_query')
                route_trace.observation('admitted', origin=query.origin, topic=query.topic)
                from .workflow import generate
                return generate(self, content=content.removeprefix('切换到普通对话：'), inquiry=query)
            from .data_intake import IMPORT_REQUEST, PATHS
            local_import = bool(trial_topic and PATHS.search(content) and IMPORT_REQUEST.search(PATHS.sub(' ', content).strip()))
            plain = content.removeprefix('切换到普通对话：')
            if trial_topic and not local_import and not bound_reply(content) and plain == self.tools.annotation_original:
                self.store.preflight(self.session_id)
                route_trace.mark('workflow_query')
                route_trace.observation('admitted', origin='natural', topic=trial_topic)
                from .workflow import generate
                return generate(self, content=plain, workspace=workspace, trial_only=True)
        if hasattr(self.tools, 'check_workspace') and (ui_action or {}).get('kind') not in (
                'band_trial_apply', 'band_trial_select', 'band_validation_start'):
            # The workflow will bind on the first non-observation operation.
            defer = getattr(self, 'allow_annotation_planning', False) or self.tools.defer_context(content)
            self.tools.check_workspace(workspace, bind=not defer)
        if ui_action is not None:
            from .ui_actions import dispatch
            self.store.preflight(self.session_id)
            route_trace.mark("ui_action")
            return dispatch(self, ui_action)
        if plan_id is not None and content is None and check_id is None and decision is None:
            if action not in {"approve", "reject", "skip", "rollback"}:
                raise _failure("INVALID_REQUEST", "计划动作不合法")
            if action == "approve":
                if step_ref is not None or reason is not None:
                    raise _failure("INVALID_REQUEST", "批准不能携带步骤或原因")
            elif not isinstance(reason, str) or not reason.strip():
                raise _failure("INVALID_REQUEST", "计划动作必须填写原因")
            continuation = self.store.preflight(self.session_id, plan_id=plan_id)
            if continuation[0]['status'] != 'plan_check' and action != 'reject':
                raise _failure('INVALID_REQUEST', '旧确认缺少对应步骤，只能拒绝后重新审阅。')
            if action in {"skip", "rollback"}:
                if type(step_ref) is not int or not 1 <= step_ref <= len(json.loads(continuation[0]["calls_json"])):
                    raise _failure("INVALID_REQUEST", "计划步骤引用不合法")
            elif step_ref is not None:
                raise _failure("INVALID_REQUEST", "计划动作不接受步骤引用")
            if action != "reject":
                check_approval(continuation[0])
            return self._dispatch(continuation=continuation, plan=(action, step_ref, reason), guard=guard)
        if any(value is not None for value in (plan_id, action, step_ref, reason)):
            raise _failure("INVALID_REQUEST", "消息形态不合法")
        if content is not None and check_id is None and decision is None:
            self.store.preflight(self.session_id)
            from .clarification_flow import retry_receipt, route
            # Explicit composer mode only changes routing, never grants execution.
            # Keep the original draft/task persisted while chatting or accessing history.
            ordinary = content.startswith('切换到普通对话：')
            if ordinary:
                content = content.removeprefix('切换到普通对话：')
            elif not self.tools.online or bound_reply(content) or retry_receipt(content):
                routed = route(self, content)
                if routed is not None:
                    route_trace.mark("clarification")
                    return routed
            return self._dispatch(content=content, workspace=workspace)
        if content is None and check_id is not None and decision in {"approve", "reject"}:
            continuation = self.store.preflight(self.session_id, check_id)
            if decision == "approve":
                check_approval(continuation[0], check_id)
            return self._dispatch(continuation=continuation, decision=decision, guard=guard)
        raise _failure("INVALID_REQUEST", "消息形态不合法")

    def _dispatch(self, **kwargs):
        if kwargs.get('content') and getattr(self.tools, 'data_intake', None):
            from .sample_evaluation import route as sample_route
            routed = sample_route(self, kwargs['content'])
            if routed is not None:
                route_trace.mark("sample_evaluation")
                return routed
            from .regression_plan import route as regression_route
            routed = regression_route(self, kwargs['content'])
            if routed is not None:
                route_trace.mark("regression_plan")
                return routed
            from .preprocessing_editor import route as editor_route
            routed = editor_route(self, kwargs['content'])
            if routed is not None:
                route_trace.mark("preprocessing_editor")
                return routed
        intake = getattr(self.tools, 'data_intake', None)
        if intake and kwargs.get('content'):
            routed = intake.route(self, kwargs['content'])
            if routed is not None:
                route_trace.mark("intake")
                return routed
        dialogue = getattr(self.tools, 'experiment_dialogue', None)
        if dialogue and kwargs.get('content'):
            from .router import direct
            routed = direct(self, dialogue, kwargs['content'])
            if routed is not None:
                route_trace.mark("direct")
                return routed
        route_trace.mark("workflow")
        from .workflow import generate
        def with_reply_state(**extra):
            events=generate(self,**kwargs,**extra)
            try:
                for kind,payload in events:
                    if kind in {'done','clarify','plan','human_check'}:
                        payload={'request_status':'finished','reply_status':
                                 'needs_confirmation' if kind in {'plan','human_check'} else 'needs_input' if kind=='clarify' else 'replied',**payload}
                    yield kind,payload
            finally:
                events.close()
        if kwargs.get('content') and getattr(self, 'allow_annotation_planning', False):
            from .annotation_planner import route_request
            return route_request(self, kwargs['content'], with_reply_state)
        return with_reply_state()

    @staticmethod
    def _step_event(step):
        from .execution import public_summary
        return "step", {"seq": step["seq"], "tool": step["tool"], "status": step["status"],
                        "result_summary": public_summary(json.loads(step["result_summary"]))}

    @staticmethod
    def _assistant_tool_message(calls, reasoning_content=None):
        from .conversation import model_arguments
        from .model_views import canonical
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"id": call["id"], "type": "function", "function": {"name": canonical(call["name"]),
             "arguments": _json(model_arguments(call))}} for call in calls]}
        if reasoning_content is not None:
            message["reasoning_content"] = redact_reasoning(reasoning_content)
        return message

    def _round_messages(self, round_, *, reasoning_content=None, historical=False):
        from . import model_views as views
        calls, plan_summary = self.store.effective_calls(round_["id"])
        remaining = [step for step in self.store.steps(self.session_id, round_["id"])
                     if not private_history(step['tool'], views.record(step['result_summary']))]
        pairs = []
        for call in calls:
            if local_hint(call['name']):
                continue
            step = next((step for step in remaining if step.get("tool_call_id") == call["id"] and step['tool'] == call['name']), None)
            if step is None:
                # Legacy rows have no call id. Match name AND validated args;
                # rejected raw-argument audit rows can never steal this slot.
                step = next((step for step in remaining if step.get("tool_call_id") is None
                             and step["tool"] == call["name"]
                             and views.decode(step["arguments_json"]) == call["arguments"]), None)
            if step is not None and step["status"] != "human_check_pending":
                pairs.append((call, step))
                remaining.remove(step)
        messages = []
        if pairs:
            messages.append(self._assistant_tool_message((call for call, _ in pairs), reasoning_content))
            # Only a published review for this exact revision proves readiness.
            reviews = {card.get('draft_revision', card.get('revision')): card['draft_ready'] for step in remaining
                       if step['tool'] in {'experiments.draft_presentation', 'experiments.csv_training_created'}
                       and step['status'] == 'ok' and type((card := views.record(step['result_summary'])).get('draft_ready')) is bool
                       and views.count(card.get('draft_revision', card.get('revision'))) is not None}
            for call, step in pairs:
                content = model_tool_content(call["name"], step["result_summary"])
                if step['status'] in ('rejected', 'error'):
                    failure = views.error_view(views.record(step['result_summary']))
                    failure.setdefault('error', 'TOOL_FAILED')
                    content = _json(failure)
                if reviews and step['status'] == 'ok':
                    result = json.loads(content)
                    if result.get('operation') in ('write', 'preflight') and result.get('revision') in reviews:
                        result.update(can_run=reviews[result['revision']], submitted=False)
                        if result.get('operation') == 'preflight':
                            result['preflight'] = 'rechecked'
                        content = _json(result)
                if historical:
                    from .conversation import _historical_result
                    content = _json(_historical_result(call['name'], json.loads(content)))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        rejected = [dict(tool=views.canonical(step['tool']), status=step['status'],
                         **views.error_view(views.decode(step['result_summary']) or {}))
                    for step in remaining if step['status'] in ('rejected', 'error')][:32]
        if rejected:
            messages.append({"role": "system", "content": _json({"rejected": rejected, "historical": historical})})
        if plan_summary["skipped"] or plan_summary["rolled_back_from"] is not None:
            safe_plan = dict(skipped=views.many(views.obj(dict(seq=views.count, tool=views.canonical)), 32)(plan_summary['skipped']),
                             rolled_back_from=views.count(plan_summary['rolled_back_from']), historical=historical)
            messages.append({"role": "system", "content": _json(safe_plan)})
        return messages

    def _history_messages(self, version, *, exclude_round_id=None, exclude_turn_id=None, limit=10):
        """Replay actual answers and only complete call/result pairs."""
        from .conversation import journal_messages, reference_message
        journal = journal_messages(self.store.database, self.session_id, getattr(self, 'request_id', None), machine=self)
        if journal is not None:
            return self._pairing_history(journal)
        prior = self.store.rounds(self.session_id, exclude_round_id=exclude_round_id, limit=limit, include_incomplete=True)
        messages = []
        seen_turns = set()
        business_turns = {r.get('turn_id') or r['id'] for r in prior
                          if self.store.steps(self.session_id, r['id'])}
        for prior_round in prior:
            turn_id = prior_round.get("turn_id") or prior_round["id"]
            if turn_id == exclude_turn_id:
                continue
            if turn_id not in seen_turns:
                messages.append({"role": "user", "content": reference_message(prior_round["user_message"])})
                seen_turns.add(turn_id)
            messages.extend(self._round_messages(prior_round, historical=True))
            if prior_round.get("assistant_content") and turn_id not in business_turns:
                from .conversation import _message
                if answer := _message('done', dict(content=prior_round['assistant_content'])):
                    messages.append(answer)
            if prior_round['status'] == 'error':
                messages.append({'role': 'system', 'content': '该轮失败或中断；已记录的工具结果保留，未记录的结果未知。重试前须核对真实状态，不得自动重复写操作。'})
        return self._pairing_history(messages)

    @staticmethod
    def _pairing_history(messages):
        # These local inventory pages include user paths and discovered filenames.
        from pathlib import PureWindowsPath
        from spectrumagent.experiments.language import PATHS, pairing_requested as requested, split_requested
        from .observations import PRIVATE_HANDLE
        for message in messages:
            text = message.get('content')
            if not isinstance(text, str):
                continue
            # A legacy sensitive value can resemble a local handle. Leave it for
            # the audited gateway to reject, before the provider is contacted.
            # Injected clients have the same preflight in _chat.
            if message['role'] == 'user' and sensitive(text):
                continue
            if message['role'] == 'user' and PRIVATE_HANDLE.search(text):
                message['content'] = '此前输入包含本地引用，请按当前授权重新核对。'
            elif message['role'] == 'user' and (requested(text, PATHS) or split_requested(text, PATHS)):
                message['content'] = '查看本地原图与标注配对预览'
            elif message['role'] == 'assistant' and text.startswith('标注查询 ·'):
                message['content'] = '已展示本地标注查询结果，后续需重新核实。'
            elif message['role'] == 'assistant' and text.startswith((
                    'ENVI 原图与标注配对预览', '配对明细 ·', '未配对原图 ·', '配对异常 ·', '未生成新的配对预览。',
                    '中心取谱核验通过', '中心取谱核验未完成', '数据划分 ·','原图与标注目录用途')):
                message['content'] = '本地配对信息已展示给用户。'
            elif message['role'] == 'assistant' and '按范围排除 ' in text:
                # Inference review lists local filenames and exclusion rules. Keep only
                # the count for the model, preserving the original UI and journal.
                message['content'] = re.sub(r'(?m)^(按范围排除 [0-9]+ 幅。)(?:\n• [^\n]*)+', r'\1', text)
            elif message['role'] == 'assistant' and '当前实验方案（修订' in text and '项目 CSV' in text:
                message['content'] = '项目 CSV 训练方案已在本机展示，按当前草稿核对。'
            elif message['role'] == 'user' and PATHS.search(text):
                # CSV training replaces the original S references with frozen NPZ snapshots.
                names = {PureWindowsPath(m['quoted'] or m['bare']).name for m in PATHS.finditer(text)}
                safe = PATHS.sub('本地输入源', text)
                for name in sorted(names, key=len, reverse=True):
                    if name.lower().endswith('.csv'):
                        safe = re.sub(re.escape(name), '本地 CSV 文件', safe, flags=re.I)
                message['content'] = safe
        return messages

    def _chat(self, messages, tools, *, available_names=(), filenames=(), replay_scope=None, input_start=None, stream_reply=True):
        # Injected clients also see replayed history. The HTTP client applies
        # its own audited checks after the egress switch.
        control = getattr(self, 'control', None)
        if control and control.goal and control.goal.version:
            # A resumed exchange may have no new user input. Never infer a
            # boundary from the last user role in compressed history.
            at = len(messages) if input_start is None else input_start
            messages = [*messages[:at], *control.goal.context(), *messages[at:]]
        if not isinstance(self.llm, OpenAICompatibleClient):
            require_safe_record(messages)
        options = (dict(available_names=available_names, replay_scope=replay_scope)
                   if isinstance(self.llm, OpenAICompatibleClient) else {})
        if control is not None:
            control.begin('model')
            control.model_seq += 1
            if self.streaming and stream_reply:
                result = yield from control.stream_model(lambda emit: self.llm.chat_cancellable(
                    messages, tools, control, on_delta=emit, filenames=filenames, **options))
                control.check_goal()
                return result
            cancellable = getattr(self.llm, 'chat_cancellable', None)
            result = cancellable(messages, tools, control, **options) if callable(cancellable) else self.llm.chat(messages, tools, **options)
            control.check_goal()
            return result
        return self.llm.chat(messages, tools, **options)

    @property
    def streaming(self):
        return (isinstance(self.llm, OpenAICompatibleClient)
                and getattr(getattr(self, 'control', None), 'reply_stream', False))

    def _execute(self, round_, call, pending=None, *, binding=None, draft_context=None):
        if getattr(self, 'control', None) is not None:
            self.control.begin('tool')
        started = perf_counter_ns()
        returned = False
        try:
            if hasattr(self.tools, 'begin_call'):
                self.tools.begin_call(round_, call)
            from .tool_context import draft_binding
            token = draft_binding.set(binding)
            try:
                summary = self.tools.invoke(call["name"], call["arguments"])
                returned = True
                if draft_context and not summary.get('spatial_id'):
                    from .experiment_receipts import saved_configuration
                    edit = draft_context.edit
                    record = draft_context.dialogue._read(edit.owner)
                    before = 0 if edit.branch else edit.revision
                    if not record or record['revision'] != summary.get('revision') or record['revision'] < before:
                        raise DataError('TOOL_RESULT_INVALID', '提交结果待核对')
                    summary = {k: v for k, v in summary.items() if k not in ('plan', 'status', 'can_run')}
                    if summary.get('can_review'):
                        summary.pop('question', None)
                    previous = {} if edit.branch else draft_context.initial_training['record'].get('document') or {}
                    summary.update(saved_configuration(record, previous))
                    changed = record['revision'] > before
                    summary.update(operation='write', previous_revision=before, committed=changed, draft_changed=changed,
                                   submitted=False, run_status=record['run_status'],
                                   object_ref='training' if edit.owner == self.session_id else 'new_training')
                elif ((call['name'] == 'experiments.draft_get' and not call['arguments'].get('query'))
                      or (call['name'] in ('experiments.inspect', 'experiments.request_run')
                          and summary.get('flow') == 'training')):
                    read = call['name'] == 'experiments.draft_get'
                    summary.update(operation='read' if read else 'preflight', committed=False,
                                   object_ref='new_training' if getattr(self.tools, 'training_target', None) else 'training')
                    if read:
                        summary.update(draft_changed=False)
                        if summary.get('ready'):
                            summary['preflight'] = 'existing'
                    else:
                        summary['preflight'] = 'requested'
            finally:
                draft_binding.reset(token)
            from .tool_context import annotation_request
            planning = annotation_request.get()
            if planning:
                from .annotation_publication import publish
                step = publish(planning.prepared, round_, call['name'], call['arguments'], summary,
                               planning.answer, (perf_counter_ns() - started) // 1_000_000, call['id'])
                return step, None
            status, error = "ok", None
        except Exception as exc:
            error = exc if isinstance(exc, DataError) else DataError("TOOL_FAILED", "工具执行失败")
            if error.code == "DRAFT_BINDING_CHANGED":
                error = DataError(error.code, "当前草稿或来源已变化，请重新核对方案")
            status, summary = "error", safe_error(error)
            if (draft_context and call['name'] == 'experiments.draft_update'
                    and error.code == 'EXPERIMENT_CONFIG_INVALID'):
                # A failed validation can follow an earlier successful write in
                # this turn. Only attest to the draft we can still verify.
                from .experiment_authorization import pin
                current = pin(draft_context)
                if current == draft_context.initial_training:
                    summary.update(latest_revision=current['record'].get('revision', 0), draft_changed=False)
            if error.code in {'SESSION_RESULT_SCOPE_MISMATCH', 'TOOL_RESULT_INVALID'}:
                summary.update(handler_completed=True, effects_rolled_back=False)
            if draft_context:
                summary.update(operation='write', object_ref='new_training' if draft_context.edit.branch
                               or draft_context.edit.owner != self.session_id else 'training')
                if returned or summary.get('handler_completed') or error.code in ('TOOL_FAILED', 'WRITE_RESULT_UNKNOWN'):
                    summary.update(write_status='unknown', next_action='check_request', retryable=False)
                else:
                    summary.update(committed=False, draft_changed=False)
        elapsed = (perf_counter_ns() - started) // 1_000_000
        if status == 'ok' and call['name'] == 'experiments.workspace_split_preview' and summary.get('discarded'):
            # Closing the candidate IS the business mutation. Compare and append under one lock.
            from spectrumagent.experiments import image_preview
            from .tool_context import experiment_inputs
            context = experiment_inputs.get()
            with connect_database(self.store.database) as db, _write(db):
                context.edit.verify(db)
                args = call['arguments']
                image_preview.check_discard(context.dialogue, db, self.session_id, based_on=args['based_on'],
                                            revision=args['expected_revision'])
                step = self.store.add_step_in(db, round_, call['name'], args, status, summary, elapsed, call['id'])
                return step, None
        if pending is None:
            step = self.store.add_step(round_, call["name"], call["arguments"], status, summary, elapsed, tool_call_id=call["id"])
        else:
            step = self.store.finish_step(pending, status, summary, elapsed)
        return step, error
