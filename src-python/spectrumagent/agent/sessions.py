"""Immutable session scope, bounded management views and availability checks."""
import base64
from contextlib import nullcontext
import hashlib
import hmac
import json
import secrets
import time
from uuid import UUID, uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from . import context as memory
from .skill import active_skill
from .state import AgentStore, _failure, _now, _rows


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError()
        return value
    except (ValueError, TypeError, AttributeError):
        raise _failure('INVALID_REQUEST', '需要明确的 UUID') from None


class SessionService:
    TOKEN_SECONDS = 300
    CACHE_SECONDS = 30

    def __init__(self, database, versions, boot_id, *, clock=time.time):
        self.database, self.versions = database, versions
        self.registry = versions.registry if versions is not None else None
        self.boot_id, self.clock = boot_id, clock
        self.secret = secrets.token_bytes(32)
        self.store = AgentStore(database)
        self.availability_cache = {}
        self.authorization_records = {}  # Engine lifetime only; never model-owned state.
        self.annotation_targets = {}  # Pending member snapshots confer no operation permission.
        from .annotation_selection import SelectionStore
        self.selections = SelectionStore(boot_id, clock)
        self.flow_requests = {}
        self.active_session = None
        from .band_trials import Cache
        self.band_trials = Cache()
        from .sam_trials import Cache as SamCache
        self.sam_trials = SamCache()
        from .foreground_trials import Cache as ForegroundCache
        self.foreground_trials = ForegroundCache()
        from .preprocess_trials import Cache as PreprocessCache
        self.preprocess_trials = PreprocessCache()
        self.annotation_epoch = 0
        self.annotation_dialogue = {}

    def require_active(self, sid, epoch=None):
        if self.active_session != sid or epoch is not None and epoch != self.annotation_epoch:
            raise DataError('SESSION_REFERENCE_INVALID', '会话已切换，请回到当前会话重新选择并预览')

    def activate(self, sid):
        from spectrumagent.annotation.mapping_store import preview_lock
        with preview_lock:
            if sid:
                self.scope(sid)
                with connect_database(self.database) as db:
                    if not db.execute('''SELECT 1 FROM desktop_project p JOIN agent_session s
                            ON s.project_id=p.project_id WHERE p.singleton=1 AND s.id=?''',(sid,)).fetchone():
                        raise DataError('SESSION_SCOPE_MISMATCH','请先切换到会话所属项目')
            if self.active_session == sid:
                return
            if self.active_session:
                self.retire_annotation(self.active_session)
            if sid:
                # Nothing persisted in a journal or a previous boot grants
                # authority on entry. Same-session refresh returned above.
                state = self.store.context(sid)
                with connect_database(self.database) as db:
                    previous_intake = db.execute("""SELECT 1 FROM dataset_intake WHERE session_id=?
                        AND json_extract(document_json,'$.stage')='imported'""",(sid,)).fetchone()
                if previous_intake or any(state.get(k) for k in ('annotation_selection','annotation_chosen',
                        'annotation_review','annotation_pending_target','operation_authorization')):
                    self.retire_annotation(sid)
            self.annotation_epoch += 1
            self.active_session = sid

    def retire_annotation(self, sid):
        from spectrumagent.annotation.mapping_store import discard_previews, preview_lock
        with preview_lock:
            self.selections.discard_session(sid)
            discard_previews(self.database,sid)
            self.annotation_targets.pop(sid,None)
            self.annotation_dialogue.pop(sid,None)
            for grant in list(self.authorization_records.values()):
                if grant.get('session_id') == sid and grant.get('status') in ('active','pending_verification'):
                    grant['status'] = 'revoked'
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT context_json FROM agent_session WHERE id=?',(sid,)).fetchone()
                if row:
                    state = json.loads(row[0])
                    for key in ('annotation_selection','annotation_chosen','annotation_pending_target',
                                'operation_authorization','annotation_review','task_target',
                                'accepted_candidate_ref','save_requested'):
                        state.pop(key,None)
                    state['annotation_scope_expired'] = True
                    db.execute('UPDATE agent_session SET context_json=? WHERE id=?',(canonical(state),sid))
                    for rid,raw in db.execute("""SELECT id,calls_json FROM agent_round
                            WHERE session_id=? AND status IN ('human_check','plan_check')""",(sid,)).fetchall():
                        calls = json.loads(raw)
                        if any(c['name'].startswith(('annotations.','labels.','references.','mapping.'))
                               or c['name']=='workspace.save_annotation' for c in calls):
                            db.execute("""UPDATE agent_step SET status='rejected' WHERE round_id=?
                                          AND status='human_check_pending'""",(rid,))
                            db.execute("UPDATE agent_round SET status='done' WHERE id=?",(rid,))

    def _sign(self, data):
        body = base64.urlsafe_b64encode(canonical(data).encode()).decode().rstrip('=')
        return body + '.' + hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()

    def _decode(self, token):
        try:
            body, signature = token.split('.')
            if not hmac.compare_digest(signature, hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()):
                raise ValueError()
            return json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        except (ValueError, TypeError, AttributeError):
            raise _failure('INVALID_REQUEST', '确认凭据无效，请重新核验', 409) from None

    def scope(self, session_id):
        with connect_database(self.database) as db:
            self.store.session_in(db, session_id)
            return self._scope_in(db, session_id)

    @staticmethod
    def _scope_in(db, session_id):
        if db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (session_id,)).fetchone():
            raise _failure('SESSION_ARCHIVED', '会话已从列表移除', 404)
        rows = _rows(db, 'SELECT * FROM agent_session_scope WHERE session_id=?', (session_id,))
        if not rows:
            raise _failure('SESSION_SCOPE_MISSING', '会话范围尚未迁移', 409)
        return rows[0]

    def _members(self, session_id):
        with connect_database(self.database) as db:
            return _rows(db, 'SELECT ordinal,cube_id,content_hash FROM agent_session_member WHERE session_id=? ORDER BY ordinal', (session_id,))

    def availability(self, cube):
        if self.registry is None:
            return {'available': False, 'reason': 'MEMBER_UNAVAILABLE'}
        try:
            self.registry.source_baseline(cube)
            return {'available': True, 'reason': None}
        except (DataError, OSError, ValueError):
            return {'available': False, 'reason': 'MEMBER_UNAVAILABLE'}

    def create(self, scope=None, request_id=None, partial_confirmation_token=None, project_id=None):
        # New sessions are global. Historical work sessions retain their fixed scope.
        # A legacy partial-member token cannot authorize creation.
        scope = scope or {'kind': 'global'}
        kind = scope['kind']
        if kind != 'global' or partial_confirmation_token is not None:
            raise _failure('INVALID_REQUEST','只支持全局会话')
        key = identifier(request_id) if request_id else None
        from spectrumagent.projects import current, require_project
        with connect_database(self.database) as db:
            project_id = require_project(db, project_id or current(db))
        payload_hash = digest({'scope':scope,'project_id':project_id,'partial_confirmation_token':partial_confirmation_token})
        # Completed idempotency precedes availability/token expiration checks.
        if key:
            with connect_database(self.database) as db:
                old = db.execute('SELECT p.session_id,p.creation_payload_hash,s.project_id FROM agent_session_scope p JOIN agent_session s ON s.id=p.session_id WHERE p.creation_key=?', (key,)).fetchone()
            if old:
                if old[1] != payload_hash and not (old[2] == project_id and old[1] == digest({'scope':scope,'partial_confirmation_token':partial_confirmation_token})):
                    raise _failure('REQUEST_ID_CONFLICT', '创建请求已用于不同范围', 409)
                return self.created(old[0])
        audit = {}
        lock = self.registry.lock if self.registry else __import__('contextlib').nullcontext()
        with lock, connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if key:
                old = db.execute('SELECT p.session_id,p.creation_payload_hash,s.project_id FROM agent_session_scope p JOIN agent_session s ON s.id=p.session_id WHERE p.creation_key=?', (key,)).fetchone()
                if old:
                    if old[1] != payload_hash and not (old[2] == project_id and old[1] == digest({'scope':scope,'partial_confirmation_token':partial_confirmation_token})):
                        raise _failure('REQUEST_ID_CONFLICT', '创建请求已用于不同范围', 409)
                    return self.created(old[0])
            version, now, sid = active_skill(db), _now(), str(uuid4())
            db.execute('INSERT INTO agent_session(id,title,skill_version_id,created_at,updated_at,project_id) VALUES (?,?,?,?,?,?)', (sid, '', version['id'], now, now, project_id))
            db.execute('INSERT INTO agent_session_scope(session_id,scope_kind,dataset_version_ref,version_content_hash,member_count,creation_key,creation_payload_hash,creation_audit_json) VALUES (?,?,?,?,?,?,?,?)',
                       (sid, kind, None, None, 0, key, payload_hash, canonical(audit)))
        return self.created(sid)

    def created(self, sid):
        with connect_database(self.database) as db:
            return self._created_in(db, self.store.session_in(db, sid))

    @staticmethod
    def _created_in(db, row):
        name = db.execute('SELECT name FROM project WHERE id=?', (row['project_id'],)).fetchone()[0]
        return {k: row[k] for k in ('id', 'title', 'skill_version_id', 'created_at', 'project_id')} | {'project_name': name}

    def members(self, sid, *, after=0, limit=50):
        self.scope(sid)
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise _failure('INVALID_REQUEST', '成员分页参数无效')
        with connect_database(self.database) as db:
            rows = _rows(db, 'SELECT ordinal,cube_id FROM agent_session_member WHERE session_id=? AND ordinal>? ORDER BY ordinal LIMIT ?', (sid, after, limit+1))
            for row in rows[:limit]:
                stored = db.execute("SELECT json_extract(payload,'$.name') FROM dataset_registry WHERE id=?", (row['cube_id'],)).fetchone()
                from spectrumagent.api.registry import safe_name
                row['display_name'] = safe_name(stored[0]) if stored else '缺失样品'
                row.update(self.availability(row['cube_id']))
                row['ref'] = 'D' + str(row['ordinal'])
        return {'members': rows[:limit], 'next_after': rows[limit-1]['ordinal'] if len(rows)>limit else None}

    def _counts(self, sid, refresh, scope, ids):
        if scope['scope_kind'] == 'global':
            count = sum(self.availability(cube)['available'] for cube in ids) if refresh else None
            return {'available_members': count, 'total_members': len(ids),
                    'availability_status': ('unknown' if count is None else 'available' if count == len(ids)
                                            else 'partial' if count else 'unavailable'),
                    'availability_checked_at': _now() if refresh else None}
        cached = self.availability_cache.get(sid)
        if not refresh:
            if cached and self.clock()-cached[0] <= self.CACHE_SECONDS:
                return cached[1]
            return {'available_members': None, 'total_members': scope['member_count'], 'availability_status': 'unknown', 'availability_checked_at': None}
        count = sum(self.availability(cube)['available'] for cube in ids)
        total=scope['member_count']
        result = {'available_members': count, 'total_members': total, 'availability_checked_at': _now(),
                  'availability_status': 'available' if count==total else 'partial' if count else 'unavailable'}
        self.availability_cache[sid] = (self.clock(), result)
        # Cache bounds are independent of total persistent session count.
        if len(self.availability_cache)>128:
            self.availability_cache.pop(next(iter(self.availability_cache)))
        return result

    def detail(self, sid, *, refresh=True, include_live=False):
        from spectrumagent import projects
        from spectrumagent.experiments.session_state import project_workflow
        from .session_facts import read_session_in
        from .workflow_display import project_actions
        drafts = getattr(self, 'clarification_drafts', None)
        lock = nullcontext()
        if include_live:
            from .annotation_dialogue import LOCK, live
            from .annotation_planner import brief_in
            lock = LOCK
        live_fields = {}
        # Acquire the preview lock before opening SQLite. Refreshing files and
        # attaching process-local controls both happen after the read commits.
        with lock:
            with connect_database(self.database) as db:
                db.execute('BEGIN')
                row = self.store.session_in(db, sid)
                scope = self._scope_in(db, sid)
                if drafts and projects.current(db) != row['project_id']:
                    raise projects.denied()
                created = self._created_in(db, row)
                if getattr(self,'regression_plans',None) and scope['scope_kind']=='global':
                    from .rebuild import link
                    if rebuild := link(db,sid):
                        live_fields['regression_rebuild'] = rebuild
                context = memory.upgrade_context(json.loads(row['context_json']))
                selected = context.get('selected_cube_id')
                stored = db.execute('SELECT cube_id FROM agent_canvas_focus WHERE session_id=?', (sid,)).fetchone()
                member = db.execute('SELECT ordinal FROM agent_session_member WHERE session_id=? AND cube_id=?',
                                    (sid, selected)).fetchone() if selected else None
                ids = []
                if scope['scope_kind'] == 'global':
                    if self.registry is not None:
                        ids = [r[0] for r in db.execute(
                            'SELECT id FROM dataset_registry WHERE project_id=? ORDER BY rowid', (row['project_id'],))]
                elif refresh:
                    ids = [r[0] for r in db.execute(
                        'SELECT cube_id FROM agent_session_member WHERE session_id=? ORDER BY ordinal', (sid,))]
                active = include_live and self.active_session == sid
                with projects.bind(row['project_id']):
                    facts = read_session_in(db, self.store, sid, drafts=drafts,
                                            plans=getattr(self, 'regression_plans', None))
                    if active:
                        base = brief_in(db, sid, row['project_id'], scope['scope_kind'], facts.workflow.intake)
                        from spectrumagent.extraction.sampling import batch_stamp, confirmed_versions, intake_scope
                        batch = intake_scope(facts.workflow.intake_document)
                        stamp = batch_stamp(batch, confirmed_versions(db, row['project_id'])) if batch else None
            if active:
                live_fields = live(self, sid, facts, context, base)
                intake = facts.workflow.intake
                if intake:
                    from .data_intake import DatasetIntake
                    live_fields['current_intake'] = DatasetIntake.present_card(
                        facts.workflow.intake_document, intake.missing_labels, intake.ready_count)
                    if stamp:
                        live_fields['current_intake']['sampling_stamp'] = stamp

        focus = ({'cube_id': stored[0]} if stored[0] else {}) if stored else context.get('canvas_focus') or {}
        if focus.get('cube_id') and not self.availability(focus['cube_id'])['available']:
            focus = {}
        if selected and ((scope['scope_kind'] == 'dataset_version' and not member)
                         or not self.availability(selected)['available']):
            selected = None
        flow = context.get('annotation_flow_request')
        if flow:
            grant = self.authorization_records.get(flow['authorization_id'], {})
            cubes = grant.get('cube_ids', []) if (grant.get('session_id') == sid
                    and grant.get('boot_id') == self.boot_id) else []
            live_fields['annotation_flow'] = dict(task_id=flow['response']['task_id'],
                request_id=flow['request_id'], cube_ids=cubes, authorization_id=flow['authorization_id'],
                mode=flow['mode'])
        if drafts and facts.configuration:
            live_fields['configuration_draft'] = drafts.present(facts.configuration)
        return {**created, 'updated_at': row['updated_at'], 'boot_id': self.boot_id, **live_fields,
                'scope': {'kind': scope['scope_kind'], 'dataset_version_id': scope['dataset_version_ref'],
                          'member_count': scope['member_count']},
                'selected_cube_id': selected, 'selected_ordinal': member[0] if selected and member else None,
                'canvas_focus': focus, 'workflow_state': project_workflow(facts.workflow).model_dump(),
                'workflow_actions': project_actions(facts),
                'history_watermark': facts.watermark, **self._counts(sid, refresh, scope, ids),
                'pending': next((card.view for card in facts.approvals if card.view), None),
                'request': facts.request}

    def pending_view(self, pending):
        if not pending:
            return None
        from spectrumagent import projects
        from .session_facts import approval_in
        row, check = pending
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            session = self.store.session_in(db, row['session_id'])
            with projects.bind(session['project_id']):
                view = approval_in(db, self.store, row, check).view
        if not view:
            raise _failure('INVALID_REQUEST', '确认引用不存在或已处理')
        return view

    def archive(self, sid, *, experiment_active=None):
        """Remove from management view without deleting any audit row."""
        identifier(sid)
        with connect_database(self.database) as db:
            original = db.execute('SELECT updated_at FROM agent_session WHERE id=?', (sid,)).fetchone()
        if not original:
            raise _failure('INVALID_REQUEST', '会话不存在', 404)
        if experiment_active and experiment_active(sid):
            raise _failure('SESSION_BUSY', '请先完成或取消本会话的训练、寻优或推理任务', 409)
        training = getattr(self.registry, '_training_jobs', None)
        if training:
            with training.lock:
                if any(j['owner'] == sid and j['receipt']['status'] in ('queued', 'running') for j in training.jobs.values()):
                    raise _failure('SESSION_BUSY', '请先完成或取消本会话的分类训练', 409)
        tasks = getattr(self, 'annotation_tasks', None)
        if tasks:
            with tasks.lock:
                if any(task['owner_session_id'] == sid and task['task_status'] in {'queued','running'} for task in tasks.receipts.values()):
                    raise _failure('SESSION_BUSY', '请先完成或取消本会话的后台任务', 409)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            # A just-finished request may have submitted work since the in-memory task check.
            updated = db.execute('SELECT updated_at FROM agent_session WHERE id=?', (sid,)).fetchone()
            from spectrumagent.projects import has_running_stage_work
            from .rebuild import pending_batch
            if getattr(self,'regression_plans',None) and pending_batch(db,sid=sid):
                raise _failure('SESSION_BUSY','请先核对回归重建中的预处理回执',409)
            if has_running_stage_work(db, session_id=sid):
                raise _failure('SESSION_BUSY','本会话有任务正在执行，请停止后移除；无需完成分析流程',409)
            if (updated != original or
                    db.execute("""SELECT 1 FROM agent_instruction WHERE session_id=?
                        AND status IN ('accepted','pending')""", (sid,)).fetchone() or
                    db.execute("SELECT 1 FROM agent_session_request WHERE session_id=? AND status='running'", (sid,)).fetchone()):
                raise _failure('SESSION_BUSY', '请先结束当前执行再移除会话', 409)
            db.execute('INSERT OR IGNORE INTO agent_session_archive(session_id,archived_at) VALUES(?,?)', (sid, _now()))
        if self.active_session == sid:
            self.activate(None)
        else:
            self.retire_annotation(sid)
        return {'session_id': sid, 'archived': True}

    def list(self, *, kind=None, dataset_version_id=None, limit=20, cursor=None, project_id=None):
        if type(limit) is not int or not 1<=limit<=50 or kind not in (None,'global','dataset_version'):
            raise _failure('INVALID_REQUEST', '会话列表参数无效')
        if dataset_version_id:
            identifier(dataset_version_id)
        from spectrumagent.projects import current, require_project
        with connect_database(self.database) as db:
            selected_project = project_id or current(db)
            if selected_project is None and project_id is None:
                return {'sessions': [], 'next_cursor': None}
            project_id = require_project(db, selected_project)
        filters = {'kind':kind,'dataset_version_id':dataset_version_id,'project_id':project_id}
        boundary = self._decode(cursor) if cursor else None
        if boundary and boundary.get('filters')!=filters:
            raise _failure('INVALID_REQUEST', '游标不属于当前查询')
        where, args = ["NOT EXISTS (SELECT 1 FROM agent_session_archive a WHERE a.session_id=s.id)"], []
        where.append('s.project_id=?');args.append(project_id)
        if kind:
            where.append('p.scope_kind=?');args.append(kind)
        if dataset_version_id:
            where.append('p.dataset_version_ref=?');args.append(dataset_version_id)
        if boundary:
            where.append('(s.updated_at,s.id)<(?,?)');args.extend(boundary['last'])
        with connect_database(self.database) as db:
            rows = _rows(db, '''SELECT s.id,s.title,s.created_at,s.updated_at,s.project_id,
                EXISTS(SELECT 1 FROM agent_round r WHERE r.session_id=s.id AND r.status IN ('human_check','plan_check')) AS pending,
                COALESCE((SELECT MAX(seq) FROM agent_session_event e WHERE e.session_id=s.id),0) AS history_watermark,
                (SELECT json_object('request_id',r.request_id,'status',r.status,'boot_id',r.boot_id,'events_complete',r.events_complete,'created_at',r.created_at)
                 FROM agent_session_request r WHERE r.session_id=s.id ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1) AS request
                FROM agent_session s JOIN agent_session_scope p ON s.id=p.session_id
                WHERE '''+' AND '.join(where)+' ORDER BY s.updated_at DESC,s.id DESC LIMIT ?', (*args,limit+1))
        items = rows[:limit]
        for item in items:
            item['pending'] = bool(item['pending'])
            item['request'] = json.loads(item['request']) if item['request'] else None
        return {'sessions':items, 'next_cursor': self._sign({'filters':filters,
                    'last':[items[-1]['updated_at'],items[-1]['id']]}) if len(rows)>limit else None}

    def select(self, sid, cube_id, *, include_live=False):
        scope = self.scope(sid)
        if cube_id is not None:
            from spectrumagent.projects import bind, require, session_project
            with bind(session_project(self.database, sid)), connect_database(self.database) as db:
                require(db, 'cube', cube_id)
        if cube_id is not None:
            identifier(cube_id)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM agent_session_request WHERE session_id=? AND status='running'", (sid,)).fetchone() or db.execute("SELECT 1 FROM agent_round WHERE session_id=? AND status IN ('running','human_check','plan_check')", (sid,)).fetchone():
                raise _failure('SESSION_BUSY','请先结束当前执行或待确认操作',409)
            if cube_id and scope['scope_kind']=='dataset_version' and not db.execute('SELECT 1 FROM agent_session_member WHERE session_id=? AND cube_id=?',(sid,cube_id)).fetchone():
                raise _failure('SESSION_SCOPE_MISMATCH','样品不属于当前会话，请进入全局或对应工作会话',409)
            if cube_id and not self.availability(cube_id)['available']:
                raise _failure('SESSION_MEMBER_UNAVAILABLE','样品当前不可用',409)
            db.execute('INSERT INTO agent_canvas_focus(session_id,cube_id,updated_at) VALUES(?,?,?) '
                       'ON CONFLICT(session_id) DO UPDATE SET cube_id=excluded.cube_id,updated_at=excluded.updated_at', (sid,cube_id,_now()))
        return self.detail(sid, include_live=include_live)

    def remember_canvas(self, sid, cube_id):
        """Canvas metadata is independent of model/task context saves."""
        with connect_database(self.database) as db:
            db.execute('INSERT INTO agent_canvas_focus(session_id,cube_id,updated_at) VALUES(?,?,?) '
                       'ON CONFLICT(session_id) DO UPDATE SET cube_id=excluded.cube_id,updated_at=excluded.updated_at',
                       (sid,cube_id,_now()))
