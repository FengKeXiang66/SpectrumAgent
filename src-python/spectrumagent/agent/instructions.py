"""Durable, ordered interruptions. Only the head can make a model request.
A separate intent-only lease cannot dispatch a business tool or resume a plan.
"""
from backend.database import connect_database
from . import goals
from .execution import RequestControl, RequestCancelled
from .llm import sensitive_input
from .sessions import digest
from .state import _failure, _rows


def recover(db, boot):
    db.execute("""UPDATE agent_instruction SET status='interrupted'
        WHERE status IN ('pending','accepted') AND boot_id<>?""", (boot,))


def live_tasks(db, sid, project):
    tasks = []
    for flow, table, key in [('experiment','experiment_task','task_id'), ('study','study_task','study_id'),
                             ('inference','experiment_inference_task','run_id')]:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            continue
        model = 't.model_id' if flow == 'inference' else 'NULL'
        tasks.extend(_rows(db, f"""SELECT ? AS flow,t.{key} AS task_id,t.status,{model} AS model_id,
            g.goal_version FROM {table} t LEFT JOIN agent_goal_task g
            ON g.task_id=t.{key} AND g.session_id=t.session_id AND g.project_id=? AND g.flow=?
            WHERE t.session_id=? AND t.status IN ('queued','running')""", (flow,project,flow,sid)))
    return tasks


def describe(history, sid, *, receipt=None):
    history.service.scope(sid)
    with connect_database(history.database) as db:
        db.execute('BEGIN')
        project = db.execute('SELECT project_id FROM agent_session WHERE id=?', (sid,)).fetchone()[0]
        if not goals.owned(db, sid, project):
            raise _failure('SESSION_SCOPE_MISMATCH', '当前项目已切换。', 409)
        gid, version, doc = goals.latest(db, sid)
        rows = _rows(db, """SELECT seq,request_id,mode,content,status,result_version,answer
            FROM agent_instruction WHERE session_id=? AND project_id=?
            ORDER BY seq DESC LIMIT 50""", (sid, project))
        return dict(session_id=sid, project_id=project, goal_id=gid, goal_version=version,
                    objective=doc.get('objective'), constraints=doc.get('constraints', []),
                    tasks=live_tasks(db,sid,project), paused=bool(goals.pending(db, sid)), instructions=rows[::-1], receipt=receipt)


def accept(history, sid, payload):
    history.service.scope(sid)
    if history.service.active_session is not None:
        history.service.require_active(sid)
    project, rid = payload['project_id'], payload['request_id']
    if payload.get('references') is None:
        payload = {k:v for k,v in payload.items() if k!='references'}
    content = payload['content'].strip()
    if sensitive_input(payload) or not content:
        raise _failure('INVALID_REQUEST', '内容为空或含敏感信息。')
    fingerprint = digest(payload)
    with connect_database(history.database) as db:
        db.execute('BEGIN IMMEDIATE')
        if not goals.owned(db, sid, project):
            raise _failure('SESSION_SCOPE_MISMATCH', '插话与当前项目或会话不符。', 409)
        old = db.execute('SELECT payload_hash,status FROM agent_instruction WHERE session_id=? AND request_id=?',
                         (sid, rid)).fetchone()
        if old and old[0] == fingerprint:
            return old[1], False
        if old or db.execute('SELECT 1 FROM agent_session_request WHERE session_id=? AND request_id=?',
                             (sid, rid)).fetchone():
            raise _failure('REQUEST_ID_CONFLICT','请求号已用于其他内容。',409)
        gid, version, _ = goals.latest(db, sid)
        status = 'accepted' if (gid, version) == (payload['goal_id'],payload['goal_version']) else 'conflict'
        from .object_catalog import admit_references
        admit_references(db, sid, rid, payload)
        mode = payload['mode']
        if payload.get('references') or '@' in content:
            content = payload['content']
        # Pin the interrupted lease under the acceptance lock. By drain time
        # the old response may already have been discarded as obsolete.
        active = db.execute("""SELECT r.request_id FROM agent_session_request r
            JOIN agent_goal_binding b USING(session_id,request_id)
            WHERE r.session_id=? AND r.status='running' AND r.input_kind='content'
            AND r.boot_id=? AND b.project_id=? AND b.goal_id IS ? AND b.goal_version=?""",
            (sid, history.boot_id, project, gid, version)).fetchone()
        db.execute("""INSERT INTO agent_instruction(session_id,project_id,request_id,payload_hash,expected,
            goal_id,mode,content,status,boot_id,created_at,active_request) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, project, rid, fingerprint, payload['goal_version'], payload['goal_id'], mode, content,
             status, history.boot_id, goals.now(), active[0] if active and status == 'accepted' else None))
        db.execute('UPDATE agent_session SET updated_at=? WHERE id=?', (goals.now(),sid))
        if status == 'accepted' and mode != 'message' and not db.execute("""SELECT 1 FROM agent_instruction
                WHERE session_id=? AND request_id<>? AND status IN ('accepted','pending')""", (sid,rid)).fetchone():
            status = apply(db, sid, project, rid, mode, content, None)
    return status, status == 'accepted'


def apply(db, sid, project, rid, mode, content, answer):
    if mode == 'revise':
        from .object_catalog import ID
        version = goals.revise(db, sid, project, rid, goals.safe_text(ID.sub('[本机编号]',content)), 'instruction')
        status = 'effective'
    else:
        version = goals.latest(db, sid)[1]
        status = 'clarify' if mode == 'clarify' else 'processed'
    if mode in ('revise','keep'):
        db.execute("""UPDATE agent_instruction SET status='resolved' WHERE session_id=?
            AND status IN ('interrupted','clarify')""", (sid,))
    db.execute("""UPDATE agent_instruction SET status=?,answer=?,result_version=?
        WHERE session_id=? AND request_id=?""", (status,answer,version,sid,rid))
    return status


def take(history, sid):
    with connect_database(history.database) as db:
        db.execute('BEGIN IMMEDIATE')
        head = _rows(db, """SELECT * FROM agent_instruction WHERE session_id=?
            AND status IN ('pending','accepted') ORDER BY seq LIMIT 1""", (sid,))
        if not head or head[0]['status'] != 'accepted':
            return
        item = head[0]
        if item['boot_id'] != history.boot_id:
            return
        db.execute("UPDATE agent_instruction SET status='pending' WHERE seq=?", (item['seq'],))
        item['binding'] = goals.latest(db,sid)[:2]
        return item


def verify(db, item):
    sid = item['session_id']
    if (not goals.owned(db, sid, item['project_id']) or goals.latest(db,sid)[:2] != item['binding']
            or not db.execute("""SELECT 1 FROM agent_instruction WHERE seq=? AND status='pending'
                             AND boot_id=?""", (item['seq'], item['boot_id'])).fetchone()):
        raise goals.Obsolete()
    from .object_catalog import saved, resolve, public_refs
    if refs := saved(db, sid, item['request_id']):
        return public_refs(resolve(db,sid,item['project_id'],item['content'],refs))


def drain(history, sid, factory, tools):
    while item := take(history, sid):
        project, rid = item['project_id'], item['request_id']
        control = RequestControl(rid)
        mode, answer = item['mode'], None
        try:
            if mode == 'message':
                with history.lock:
                    history.controls[sid,rid] = control

                def check():
                    with connect_database(history.database) as db:
                        db.execute('BEGIN')
                        verify(db, item)
                control.intent_check = check
                with connect_database(history.database) as db:
                    db.execute('BEGIN')
                    refs = verify(db, item)
                    messages = goals.context(db, sid)
                    if refs:
                        messages.append(dict(role='system',content='仅限本次插话的对象，未授权操作：'+refs))
                    tasks = live_tasks(db, sid, project)
                    if tasks:
                        import json
                        facts = [{k:task[k] for k in ('flow','goal_version','status')} for task in tasks]
                        messages.append(dict(role='system', content=json.dumps(dict(active_tasks=facts))))
                    # A prior queued revision may have superseded this lease.
                    active = (goals.interrupted_input(db, sid, rid)
                              if item['binding'] == (item['goal_id'], item['expected']) else None)
                    previous = db.execute("""SELECT content FROM agent_instruction WHERE session_id=?
                        AND status='clarify' ORDER BY seq DESC LIMIT 1""", (sid,)).fetchone()
                from .object_catalog import ID
                if active:
                    messages.extend(goals.background(active[0]))
                if previous:
                    messages.append(dict(role='user', content=goals.safe_text(ID.sub('[本机编号]',previous[0]))))
                messages.extend([dict(role='system', content='当前是插话。按最后一条用户消息自主决策。'
                    '科普问题直接回答。明确更改科研目标用 goals.intent 的 revise，歧义用 clarify 并在正文提问。'
                    '本次不能操作数据或停止计算。不要声称已执行。'),
                    dict(role='user',content=goals.safe_text(ID.sub('[本机编号]',item['content'])))])
                registry = tools()
                offer = [t for t in registry.snapshot() if t['function']['name'] == goals.TOOL]
                if len(offer) != 1 or not registry.workflow_bound:
                    raise goals.Obsolete()
                client = factory(sid)
                control.begin('model')
                chat = getattr(client,'chat_cancellable',None)
                reply = chat(messages, offer, control) if callable(chat) else client.chat(messages, offer)
                control.check_goal()
                from .llm import validate_tool_response
                validate_tool_response(reply)
                mode = goals.decision(registry, reply) if reply.tool_calls else 'question'
                if refs:
                    answer = {'revise':'已按插话更新目标。引用未触发任务。',
                              'clarify':'请明确要变更的目标。插话未操作引用对象。',
                              'question':'已核对插话引用的版本和权限。插话期间未查询结果或执行任务。'}[mode]
                else:
                    answer = goals.safe_text(reply.content or '')[:4096]
                if mode == 'question' and not answer.strip():
                    mode = 'clarify'
            with connect_database(history.database) as db:
                db.execute('BEGIN IMMEDIATE')
                verify(db, item)
                control.check()
                apply(db, sid, project, rid, mode, item['content'], answer)
        except (Exception, RequestCancelled):
            with connect_database(history.database) as db:
                db.execute("""UPDATE agent_instruction SET status='interrupted'
                    WHERE seq=? AND status='pending' AND boot_id=?""", (item['seq'],history.boot_id))
        finally:
            with history.lock:
                history.controls.pop((sid,rid), None)
