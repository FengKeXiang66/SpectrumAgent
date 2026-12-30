"""Display journal and finite request leases, separate from execution ledgers."""
import json
import sqlite3
from threading import RLock
from uuid import uuid4

from backend.database import connect_database, guarded_by
from . import goals
from .sessions import canonical, digest, identifier
from .state import _failure, _now, _rows
from .execution import RequestCancelled, RequestControl
from .llm import sensitive, sensitive_input, sensitive_error


MAX_EVENT_BYTES = 256 * 1024
PAGE_BYTES = 1024 * 1024
EVENTS = {'step','plan','human_check','workspace','clarify','done','error','progress'}
EPHEMERAL_EVENTS = {'reply_delta', 'round_state'}


class SessionHistory:
    def __init__(self, service):
        self.service, self.database, self.boot_id = service, service.database, service.boot_id
        self.controls = {}
        self.lock = RLock()

    def request_state(self, sid, request):
        self.service.scope(sid)
        with connect_database(self.database) as db:
            rows = _rows(db, 'SELECT request_id,status,events_complete,boot_id FROM agent_session_request WHERE session_id=? AND request_id=?', (sid, request))
            if not rows:
                rows = _rows(db, """SELECT request_id,boot_id,0 AS events_complete,
                    CASE status WHEN 'pending' THEN 'running' WHEN 'interrupted' THEN 'interrupted'
                    ELSE 'completed' END AS status FROM agent_instruction WHERE session_id=? AND request_id=?""",
                    (sid,request))
        if not rows:
            raise _failure('REQUEST_NOT_FOUND', '请求不存在', 404)
        with self.lock:
            control = self.controls.get((sid, request))
            return {'session_id': sid, **rows[0], 'cancel_requested': bool(control and control.cancelled.is_set()),
                    'phase': control.phase if control else rows[0]['status']}

    def cancel(self, sid, request):
        self.service.scope(sid)
        with self.lock:
            state = self.request_state(sid, request)
            if state['status'] == 'running':
                control = self.controls.get((sid, request))
                if control is None:
                    if state['boot_id'] != self.boot_id:
                        self._recover_departed(sid, request)
                        state = self.request_state(sid, request)
                        if state['status'] != 'running':
                            return state
                    raise _failure('REQUEST_NOT_CANCELABLE', '请求执行状态未知，请核对执行记录', 409)
                with connect_database(self.database) as db:
                    db.execute("UPDATE agent_request_progress SET stopped=1 WHERE session_id=? AND request_id=?",(sid,request))
                control.cancel()
            return self.request_state(sid, request)

    @staticmethod
    def _append(db, sid, kind, payload, request=None, *, origin='live', source_key):
        if sensitive(payload):
            kind, payload = sensitive_error()
        text=canonical(payload)
        if len(text.encode())>MAX_EVENT_BYTES:
            # Never silently persist a partially reconstructable executable card.
            raise _failure('SESSION_EVENT_LIMIT','显示记录超过单项上限，执行状态须从账本核对',409)
        if db.execute('SELECT 1 FROM agent_session_event WHERE session_id=? AND source_key=?',(sid,source_key)).fetchone():return
        seq=db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM agent_session_event WHERE session_id=?',(sid,)).fetchone()[0]
        db.execute('INSERT INTO agent_session_event(session_id,seq,request_id,kind,payload_json,created_at,origin,source_key) VALUES (?,?,?,?,?,?,?,?)',
                   (sid,seq,request,kind,text,_now(),origin,source_key))

    def append(self, sid, kind, payload, request, source_key):
        # A concurrent reader can block COMMIT. Release the failed transaction
        # before retrying only the keyed journal entry, never the tool call.
        for attempt in range(2):
            try:
                with connect_database(self.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    self._append(db,sid,kind,payload,request,source_key=source_key)
                return
            except sqlite3.OperationalError as error:
                if attempt or not source_key or getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                    raise

    def _recover_departed(self, sid=None, request=None):
        """Only close requests whose own engine is known to have exited."""
        from spectrumagent.execution_owner import may_be_active

        with connect_database(self.database) as db:
            rows = db.execute("""SELECT r.session_id,r.request_id,e.executor
                FROM agent_session_request r JOIN engine_instance e ON e.boot_id=r.boot_id
                WHERE r.status='running' AND r.boot_id<>?
                AND (? IS NULL OR (r.session_id=? AND r.request_id=?))""",
                (self.boot_id, sid, sid, request)).fetchall()
            pending = db.execute("""SELECT i.seq,e.executor FROM agent_instruction i
                JOIN engine_instance e ON i.boot_id=e.boot_id WHERE i.status IN ('pending','accepted')
                AND i.boot_id<>?""", (self.boot_id,)).fetchall()
            for seq, executor in pending:
                if executor and not may_be_active(executor):
                    db.execute("""UPDATE agent_instruction SET status='interrupted'
                        WHERE seq=? AND status IN ('pending','accepted')""", (seq,))
        for session_id, request_id, executor in rows:
            if executor and not may_be_active(executor):
                self.finish(session_id, request_id, 'interrupted', False)

    def startup(self):
        """Old running requests are unknown, not rolled back or re-executed."""
        if not getattr(self.service, 'exclusive_startup', True):
            self._recover_departed()
            return
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            from .instructions import recover
            recover(db, self.boot_id)
            db.execute("UPDATE agent_session_request SET status='interrupted',finished_at=?,events_complete=0 WHERE status='running' AND boot_id<>?",(_now(),self.boot_id))
            db.execute("""UPDATE agent_round SET status='error' WHERE status='running' AND NOT EXISTS
                       (SELECT 1 FROM agent_session_request r WHERE r.session_id=agent_round.session_id
                        AND r.status='running')""")
            # Project a missing receipt after a crash. Never recreate a trial or consent.
            missing_controls = db.execute("""SELECT c.session_id,c.request_id,c.action,
                    MAX(c.phase='signal'),MAX(c.phase='checked')
                FROM agent_task_control c JOIN agent_session_request r USING(session_id,request_id)
                JOIN agent_session s ON s.id=c.session_id AND s.project_id=c.project_id
                WHERE r.status!='running' AND NOT EXISTS (
                    SELECT 1 FROM agent_session_event e WHERE e.session_id=c.session_id
                    AND e.request_id=c.request_id AND e.kind='step'
                    AND json_extract(e.payload_json,'$.tool')='task.control')
                GROUP BY c.session_id,c.request_id,c.action""").fetchall()
            for sid, request, action, signal, checked in missing_controls:
                payload = dict(seq=1,tool='task.control',status='ok',operation_receipt=True,
                    result_summary=dict(action=action,recovered=True,
                        conclusion='signal' if signal else 'checked' if checked else 'accepted'))
                self._append(db,sid,'step',payload,request,origin='business_receipt',
                             source_key='task.control:'+request)
            missing_adoptions = db.execute("""SELECT a.session_id,a.request_id,a.source,a.revision,a.plan
                FROM preprocess_adoption a JOIN agent_session_request r USING(session_id,request_id)
                JOIN agent_session s ON s.id=a.session_id AND s.project_id=a.project_id
                WHERE r.status!='running' AND NOT EXISTS (
                    SELECT 1 FROM agent_session_event e WHERE e.session_id=a.session_id
                    AND e.request_id=a.request_id AND e.kind='step'
                    AND json_extract(e.payload_json,'$.tool')='preprocess.adoption')""").fetchall()
            for sid, request, source, revision, plan in missing_adoptions:
                payload = dict(seq=1, tool='preprocess.adoption', status='ok', operation_receipt=True,
                    result_summary=dict(preview_source=source,revision=revision,adoption_plan=plan,recovered=True))
                self._append(db,sid,'step',payload,request,origin='business_receipt',
                             source_key='preprocess.adoption:'+request)
            for sid, request, revision, plan in db.execute("""SELECT a.session_id,a.request_id,a.revision,a.plan
                FROM foreground_adoption a JOIN agent_session_request r USING(session_id,request_id)
                JOIN agent_session s ON s.id=a.session_id AND s.project_id=a.project_id
                WHERE r.status!='running' AND NOT EXISTS (
                    SELECT 1 FROM agent_session_event e WHERE e.session_id=a.session_id
                    AND e.request_id=a.request_id AND e.kind='step'
                    AND json_extract(e.payload_json,'$.tool')='foreground.adoption')""").fetchall():
                payload = dict(seq=1,tool='foreground.adoption',status='ok',operation_receipt=True,
                    result_summary=dict(revision=revision,adoption_plan=plan,recovered=True))
                self._append(db,sid,'step',payload,request,origin='business_receipt',
                             source_key='foreground.adoption:'+request)
        # Best-effort legacy projection: only actual user/answer/status/step
        # fields; never provider responses, arguments or invented old events.
        with connect_database(self.database) as db:
            sessions=[r[0] for r in db.execute('SELECT id FROM agent_session ORDER BY id')]
        for sid in sessions:self.project_legacy(sid)
        # The claim can survive a crash before the UI receives a task card.
        # Restore only that missing step, never an answer or confirmation.
        with connect_database(self.database) as db:
            if 'request_id' not in {r[1] for r in db.execute('PRAGMA table_info(experiment_inference_task)')}:
                return
            missing = db.execute("""SELECT t.session_id,t.request_id FROM experiment_inference_task t
                JOIN agent_session_request r USING(session_id,request_id)
                JOIN agent_session s ON s.id=t.session_id AND s.project_id=t.project_id
                WHERE r.status!='running' AND NOT EXISTS (
                    SELECT 1 FROM agent_session_event e WHERE e.session_id=t.session_id AND e.request_id=t.request_id
                    AND e.kind='step' AND json_extract(e.payload_json,'$.tool')='experiments.inference_run')""").fetchall()
        from spectrumagent.data import DataError
        for sid, request in missing:
            try:
                self.inference_receipt(sid, request)
            except DataError:
                continue

    def project_legacy(self, sid):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            last=0
            while True:
                rounds=_rows(db,'SELECT id,seq,turn_id,user_message,assistant_content,status FROM agent_round WHERE session_id=? AND seq>? ORDER BY seq LIMIT 100',(sid,last))
                if not rounds:break
                for row in rounds:
                    turn=row['turn_id'] or row['id']
                    # Live turns already have their true display records.
                    if db.execute("SELECT 1 FROM agent_session_event WHERE session_id=? AND origin='live'",(sid,)).fetchone():
                        return
                    if row['user_message']:
                        self._append(db,sid,'user',{'content':row['user_message'],'incomplete':True},origin='legacy_projection',source_key='legacy:user:'+turn)
                    steps=_rows(db,'SELECT id,seq,tool,status,result_summary FROM agent_step WHERE round_id=? ORDER BY seq',(row['id'],))
                    for step in steps:
                        # Old execution records are a partial projection, never
                        # a claim that every original display event was saved.
                        from .execution import public_summary
                        value = public_summary(json.loads(step['result_summary']))
                        from .llm import _egress_blocked
                        summary={k:v for k,v in value.items() if type(v) in (str,int,float,bool) or v is None}
                        summary={k:v for k,v in summary.items() if k not in {'path','filename','partial_confirmation_token','geometry','spectra'} and not _egress_blocked({k:v})}
                        self._append(db,sid,'step',{'seq':step['seq'],'tool':step['tool'],'status':step['status'],
                            'result_summary':summary,'incomplete':True},origin='legacy_projection',source_key='legacy:step:'+step['id'])
                    if row['assistant_content'] is not None:
                        self._append(db,sid,'done',{'content':row['assistant_content'],'incomplete':True},origin='legacy_projection',source_key='legacy:answer:'+row['id'])
                    elif row['status']=='error':
                        self._append(db,sid,'error',{'code':'LEGACY_INCOMPLETE','detail':'旧账本未保存完整显示记录，请查看执行记录','incomplete':True},origin='legacy_projection',source_key='legacy:state:'+row['id'])
                last=rounds[-1]['seq']

    def page(self, sid, *, before=None, after=None, limit=50):
        self.service.scope(sid)
        if before is not None and after is not None or type(limit) is not int or not 1<=limit<=100:
            raise _failure('INVALID_REQUEST','历史游标互斥且须有界')
        if any(x is not None and (type(x) is not int or x<0) for x in (before,after)):
            raise _failure('INVALID_REQUEST','历史游标无效')
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            watermark=db.execute('SELECT COALESCE(MAX(seq),0) FROM agent_session_event WHERE session_id=?',(sid,)).fetchone()[0]
            condition=' AND seq>?' if after is not None else ' AND seq<?'
            boundary=after if after is not None else before if before is not None else watermark+1
            rows=_rows(db,'SELECT seq,request_id,kind,payload_json,created_at,origin FROM agent_session_event WHERE session_id=?'+condition+' ORDER BY seq '+('ASC' if after is not None else 'DESC')+' LIMIT ?', (sid,boundary,limit+1))
        selected=[];size=0
        for row in rows[:limit]:
            length=len(row['payload_json'].encode())
            if size+length>PAGE_BYTES:break
            size+=length;row['payload']=json.loads(row.pop('payload_json'));selected.append(row)
        has_more=len(selected)<len(rows)
        if after is None:selected.reverse()
        return {'session_id':sid,'events':selected,'watermark':watermark,'has_more':has_more,
                'next_before':selected[0]['seq'] if selected and after is None and has_more else None,
                'next_after':selected[-1]['seq'] if selected and after is not None else None}

    def start(self, sid, body, request_id=None):
        self.service.scope(sid)
        request=identifier(request_id) if request_id else str(uuid4())
        hashed=digest(body)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (sid,)).fetchone():
                raise _failure('SESSION_ARCHIVED','会话已从列表移除',404)
            if db.execute('SELECT 1 FROM agent_instruction WHERE session_id=? AND request_id=?', (sid,request)).fetchone():
                raise _failure('REQUEST_ID_CONFLICT','请求号已用于插话。',409)
            old=_rows(db,'SELECT * FROM agent_session_request WHERE session_id=? AND request_id=?',(sid,request))
            if old:
                row=old[0]
                if row['payload_hash']!=hashed:
                    raise _failure('REQUEST_ID_CONFLICT','请求编号已用于不同消息',409)
                return request,row
            if db.execute("SELECT 1 FROM agent_session_request WHERE session_id=? AND status='running'",(sid,)).fetchone():
                raise _failure('SESSION_BUSY','当前会话仍在执行',409)
            now = _now()
            db.execute('INSERT INTO agent_session_request(session_id,request_id,payload_hash,input_kind,boot_id,status,created_at) VALUES (?,?,?,?,?,?,?)',
                       (sid,request,hashed,'ui_action' if 'ui_action' in body else 'content' if 'content' in body else 'decision',self.boot_id,'running',now))
            from .request_recovery import admit
            admit(db,sid,request,body,self.service)
            if 'content' in body and not body.get('operator_prompt') and not sensitive_input(body):
                from .object_catalog import admit_references
                admit_references(db, sid, request, body)
            db.execute('UPDATE agent_session SET updated_at=? WHERE id=?', (now,sid))
        return request,None

    def finish(self, sid, request, status, complete):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE agent_session_request SET status=?,finished_at=?,events_complete=? WHERE session_id=? AND request_id=? AND status='running'",(status,_now(),int(complete),sid,request))
            if status != 'running':
                db.execute("""UPDATE agent_round SET status='error' WHERE session_id=? AND status='running'
                    AND NOT EXISTS (SELECT 1 FROM agent_session_request r WHERE r.session_id=agent_round.session_id
                                    AND r.status='running')""", (sid,))

    def replay(self, sid, request, old):
        # start() already compared the original payload hash. The numerical
        # claim may have committed before the first step reached the stream.
        if old['input_kind'] == 'ui_action':
            from .band_application import committed
            if events := committed(self.database, sid, request):
                return iter(events)
        if old['input_kind'] in ('content','ui_action') and old['status'] != 'running':
            with connect_database(self.database) as db:
                phases = set(db.execute("""SELECT c.action,c.phase FROM agent_task_control c
                    JOIN agent_session s ON s.id=c.session_id AND s.project_id=c.project_id
                    WHERE c.session_id=? AND c.request_id=?""",(sid,request)))
                original = db.execute("""SELECT json_extract(payload_json,'$.content') FROM agent_session_event
                    WHERE session_id=? AND request_id=? AND kind='done' AND origin='live'
                    AND json_extract(payload_json,'$.topic')='task_control'""",(sid,request)).fetchone()
            if phases:
                if original and original[0]:
                    answer = '原请求回执（当时状态）　'+original[0]+' 如需最新状态，请重新查询。'
                elif ('stop','signal') in phases:
                    answer = '原请求已发出停止信号，最终状态请重新查询。'
                elif ('stop','accepted') in phases:
                    answer = '原停止请求已接收，信号是否送达及任务终态请重新核实。'
                else:
                    answer = ('原对账请求已处理。' if ('reconcile','checked') in phases else '原对账结果尚待核实。')
                    answer += '请查询原记录，未重新执行。'
                return iter([('done',dict(content=answer,topic='task_control',step_count=0,
                     request_status='finished',reply_status='replied',task_result='observed'))])
        if old['input_kind'] == 'content' and old['status'] != 'running':
            from .foreground_adoption import recovered as foreground_receipt
            if receipt := foreground_receipt(self.service, sid, request):
                return iter(receipt)
            from .preprocess_adoption import recovered
            if receipt := recovered(self.database, sid, request):
                return iter(receipt)
        if receipt := self.inference_receipt(sid, request):
            return iter(receipt)
        if old['status'] not in {'completed','failed'} or not old['events_complete']:
            if old['status'] != 'running' and old['input_kind'] in ('content', 'ui_action'):
                from .request_recovery import interrupted_receipt, training_receipt
                with connect_database(self.database) as db:
                    db.execute('BEGIN')
                    if receipt := training_receipt(db, sid, request, self.service):
                        return iter(receipt)
                    # UI edits commit the same scoped draft checkpoint as model edits.
                    if receipt := interrupted_receipt(db, sid, request, self.service):
                        return iter([receipt])
            recovered = self.project_receipts(sid, request)
            if recovered:
                return iter(recovered)
            return iter([('error',{'code':'REQUEST_'+old['status'].upper(),'detail':'请求状态需核对，请读取详情和历史；不会自动重做'})])
        with connect_database(self.database) as db:
            rows=db.execute("SELECT kind,payload_json FROM agent_session_event WHERE session_id=? AND request_id=? AND kind NOT IN ('user','decision') ORDER BY seq",(sid,request)).fetchall()
        events = [(kind,json.loads(payload)) for kind,payload in rows]
        for kind, payload in events:
            if kind != 'step' or payload.get('status') != 'ok':
                continue
            tool = payload.get('tool')
            summary = payload.get('result_summary') or {}
            if tool == 'experiments.foreground_probe' or (
                    tool == 'experiments.inference_foreground_preview' and summary.get('foreground_group')):
                from .foreground_trials import replayable
                if not replayable(self.service, sid, tool, summary):
                    return iter([('done', dict(content='原请求已记录，前景预览已失效。请核对数据用途后重新探查，未重复执行。',
                        step_count=0, request_status='finished', reply_status='needs_input', task_result='needs_input'))])
        return iter(events)

    def inference_receipt(self, sid, request):
        from spectrumagent import projects
        from spectrumagent.experiments.session_state import inference_receipt
        with connect_database(self.database) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_inference_task'").fetchone():
                return None
            with projects.bind(projects.session_project(self.database, sid)):
                result = inference_receipt(db, sid, request=request)
            if not result:
                return None
            payload = dict(seq=1, tool='experiments.inference_run', status='ok',
                           operation_receipt=True, result_summary=result)
            if (sid, request) not in self.controls:
                db.execute('BEGIN IMMEDIATE')
                if not db.execute("""SELECT 1 FROM agent_session_event WHERE session_id=? AND request_id=?
                        AND kind='step' AND json_extract(payload_json,'$.tool')='experiments.inference_run'""",
                        (sid, request)).fetchone():
                    self._append(db, sid, 'step', payload, request, origin='business_receipt',
                                 source_key='inference:' + request)
        from .inference_flow import task_answer
        text, outcome = task_answer(result)
        return [('step', payload), ('done', dict(content=text, task_result=outcome, step_count=1,
                                                request_status='finished', reply_status='replied'))]

    def project_receipts(self, sid, request):
        """Only committed business facts; never reconstruct a lost model reply."""
        preparation = getattr(self.service,'preparation',None)
        if preparation and request:
            from spectrumagent import projects
            with projects.bind(projects.session_project(self.database,sid)):
                task = preparation.read(None,owner=sid,source_request=request)
            if task:
                from .automatic_dialogue import summary
                from .annotation_dialogue import reply_state
                result = summary(task)
                answer = result.pop('message')
                payload = dict(seq=1,tool='automatic.task',status='ok',operation_receipt=True,
                               result_summary=dict(result,recovered=True))
                with connect_database(self.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    self._append(db,sid,'step',payload,request,origin='business_receipt',
                                 source_key='preparation:'+task['job_ref'])
                return [('step',payload),('done',dict(content='已恢复自动标注任务回执。'+answer,
                    step_count=1,request_status='finished',**reply_state(result)))]
        with connect_database(self.database) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='business_submission'").fetchone():
                return []
            rows = _rows(db, 'SELECT o.* FROM business_operation o JOIN business_submission s USING(submission_ref) '
                         'WHERE o.owner_session_id=? AND s.source_request_id=? ORDER BY o.created_at,o.action_ref', (sid,request))
        events = []
        for index, row in enumerate(rows, 1):
            summary = {'operation_id':row['operation_id'], 'status':row['status'], 'recovered':True}
            result = json.loads(row['receipt_json']) if row['receipt_json'] else {}
            if row['run_id']:
                summary['run_id'] = row['run_id']
            if row['kind'] == 'preprocess.recipe_create' and result:
                summary['recipe_id'] = result['id']
                summary['recipe_version_id'] = result['versions'][0]['id']
            elif row['kind'] == 'preprocess.recipe_version_add' and result:
                summary.update(recipe_id=result['recipe_id'], recipe_version_id=result['id'])
            elif row['kind'] == 'preprocess.draft_save' and result:
                summary.update(recipe_id=result['recipe_id'],recipe_version_id=result['recipe_version_id'],revision=result['revision'])
            elif row['kind'] == 'preprocess.draft_execute' and result:
                summary.update(succeeded=result['succeeded'],failed=result['failed'])
            payload = {'seq':index, 'tool':row['kind'], 'status':'ok' if row['status']=='succeeded' else 'error' if row['status']=='failed' else 'pending', 'result_summary':summary, 'operation_receipt':True}
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                self._append(db, sid, 'step', payload, request, origin='business_receipt',
                             source_key='operation:' + row['operation_id'] + ':' + row['status'])
            events.append(('step',payload))
        if events:
            terminal = all(row['status'] in {'succeeded','failed'} for row in rows)
            events.append(('done',{'content':'已恢复业务回执；原始助手回复未完整保存。' + ('请核对执行日志。' if terminal else '部分操作需要核对，不会自动重做。'),
                                  'step_count':len(rows), 'request_status':'finished', 'reply_status':'replied'}))
        return events

    def execute(self, sid, body, make_machine, request_id=None, *, reply_stream=False):
        with self.lock:
            request,old=self.start(sid,body,request_id)
            if old:return self.replay(sid,request,old)
            control = RequestControl(request)
            control.goal = goals.load(self.database, sid, request)
            control.reply_stream = reply_stream
            self.controls[sid, request] = control
        try:
            # start() hashes the unmodified input for conflict detection. A
            # refusal is a complete, replayable request with no input event,
            # model call, executable card or title derived from that input.
            if sensitive_input(body):
                event, payload = sensitive_error()
                self.append(sid, event, payload, request, request + ':blocked')
                self.finish(sid, request, 'failed', True)
                with self.lock:
                    self.controls.pop((sid, request), None)
                return iter([(event, payload)])
            if 'check_id' in body or 'plan_id' in body:
                # Card ownership and pending state precede goal-version checks:
                # a foreign or stale card is INVALID_REQUEST, never GOAL_CHANGED.
                self.service.store.preflight(
                    sid, check_id=body.get('check_id'), plan_id=body.get('plan_id'))
            from .request_recovery import respond, checkpoint
            restore = 'recover_request_id' in body
            if 'recover_request_id' in body:
                kind,shown = 'decision', {'recover_request_id':body['recover_request_id']}
            elif 'ui_action' in body:
                from .ui_actions import label
                kind, shown = 'user', {'content': label(body['ui_action'])}
            elif 'content' in body:
                kind, shown = 'user', {'content': body['content']}
                from .object_catalog import saved
                with connect_database(self.database) as db:
                    refs = saved(db, sid, request)
                if refs:
                    shown['references'] = refs
                    body = dict(body, references=refs)
            else:
                kind = 'decision'
                shown = {k:v for k,v in body.items() if k in {'check_id','decision','plan_id','action','step_ref','reason'}}
            # Persist admission before the first generator advance: disconnects
            # during setup must not erase the user's interrupted instruction.
            self.append(sid,kind,shown,request,request+':input')
            machine=make_machine(request)
            machine.control = control
            machine.request_id = request
            if hasattr(machine.tools, 'request_id'):
                machine.tools.control = control
            # Request-id duplicate lookup above precedes AgentStore.preflight.
            with guarded_by(control.goal):
                if restore:
                    events = respond(machine,self)
                else:
                    if hasattr(machine.tools,'request_id'):
                        checkpoint(machine,'dispatch')
                    events=machine.message(**body)
        except goals.Obsolete:
            self.finish(sid, request, 'interrupted', False)
            with self.lock:
                self.controls.pop((sid,request),None)
            return iter([('error',dict(code='GOAL_CHANGED',detail='目标已更新或待核对，本次请求已中断。'))])
        except BaseException:
            self.finish(sid,request,'failed',False)
            with self.lock:self.controls.pop((sid, request), None)
            raise
        def close_events():
            close = getattr(events, 'close', None)
            if close:
                with guarded_by(control.goal):
                    try:
                        close()
                    except goals.Obsolete:
                        # The unguarded lease finalizer below settles interrupted rounds.
                        pass

        def stream():
            complete=False;failed=False
            foreground_group = band_group = sam_group = preprocess_group = None
            answered = False
            model_activity = False
            try:
                control.check()
                index = -1
                source = iter(events)
                while True:
                    with guarded_by(control.goal):
                        try:
                            event, payload = next(source)
                        except StopIteration:
                            break
                    if event in EPHEMERAL_EVENTS:
                        if event == 'round_state':
                            control.check_goal()
                        # Only ReplyPreview emits text. A fragment alone is not
                        # a record. Keep progress in the legacy numbering.
                        if reply_stream:
                            yield event, payload
                        continue
                    index += 1
                    if event not in EVENTS:raise _failure('SESSION_EVENT_INVALID','未知显示事件')
                    if sensitive(payload):
                        event, payload = sensitive_error()
                        self.append(sid, event, payload, request, request + ':blocked')
                        failed = complete = True
                        yield event, payload
                        return
                    # Keep a public activity marker on the next receipt. Progress,
                    # streamed text and model internals are never history records.
                    if event == 'progress' and payload.get('phase') == 'model':
                        model_activity = True
                    elif model_activity and event not in ('progress', 'workspace'):
                        payload = dict(payload, model_activity=True)
                        model_activity = False
                    if event != 'progress':
                        self.append(sid,event,payload,request,request+':'+str(index))
                    if event == 'step' and payload.get('status') == 'ok' and payload.get('tool') in (
                            'annotations.band_preview', 'band_trial_select'):
                        band_group = payload['result_summary'].get('band_group')
                    if event == 'step' and payload.get('status') == 'ok' and payload.get('tool') == 'annotations.sam_preview':
                        sam_group = payload['result_summary'].get('sam_group')
                    if event == 'step' and payload.get('status') == 'ok' and payload.get('tool') == 'preprocess.preview':
                        preprocess_group = payload['result_summary'].get('preprocess_group')
                    if event == 'step' and payload.get('status') == 'ok' and payload.get('tool') == 'experiments.inference_foreground_preview':
                        foreground_group = payload['result_summary'].get('foreground_group')
                    if event == 'done' and payload.get('task_result') == 'observed':
                        answered = True
                    failed=failed or event=='error'
                    yield event,payload
                complete=True
            except goals.Obsolete:
                payload = dict(code='GOAL_CHANGED', detail='目标已更新或插话待核对。旧计划已中断，已提交操作保留。')
                self.append(sid,'error',payload,request,request+':obsolete')
                yield 'error', payload
            except RequestCancelled:
                payload = {'code': 'REQUEST_INTERRUPTED', 'detail': '本次回复已中断。已完成的操作保留，不会自动重发。'}
                with connect_database(self.database) as db:
                    stopped = db.execute("SELECT stopped FROM agent_request_progress WHERE session_id=? AND request_id=?",(sid,request)).fetchone()
                if stopped and stopped[0]:
                    payload = {'code':'REQUEST_STOPPED','detail':'已停止本次回复。已完成操作保留。'}
                self.append(sid,'error',payload,request,request+':cancelled')
                yield 'error',payload
            finally:
                close_events()
                with self.lock:
                    self.finish(sid,request,'failed' if failed else 'completed' if complete else 'interrupted',complete)
                    self.controls.pop((sid, request), None)
                    if complete and not failed and (foreground_group or band_group or sam_group or preprocess_group):
                        try:
                            control.goal.check()
                        except goals.Obsolete:
                            foreground_group = band_group = sam_group = preprocess_group = None
                    if complete and not failed and foreground_group and not control.cancelled.is_set():
                        self.service.foreground_trials.publish(machine.tools, foreground_group, answered)
                        if answered:
                            from .foreground_adoption import publish
                            publish(machine.tools)
                    if complete and not failed and answered and band_group and not control.cancelled.is_set():
                        self.service.band_trials.publish(machine.tools, band_group)
                    if complete and not failed and answered and sam_group and not control.cancelled.is_set():
                        self.service.sam_trials.publish(machine.tools, sam_group)
                    if complete and not failed and preprocess_group and not control.cancelled.is_set():
                        trial = getattr(machine.tools, 'pending_preprocess', None)
                        if trial and (answered or 'outputs' not in trial):
                            self.service.preprocess_trials.publish(machine.tools, preprocess_group)
        iterator=stream()
        outer=self
        class LeasedStream:
            started=False
            closed=False
            next_lock=RLock()
            def __iter__(self):return self
            def __next__(self):
                with self.next_lock:
                    if self.closed:raise StopIteration
                    self.started=True
                    try:return next(iterator)
                    finally:
                        if self.closed:iterator.close()
            def close(self):
                if self.closed:return
                self.closed=True
                control.cancel()
                # A disconnect may arrive while next() waits on HTTP or a tool.
                # The worker closes itself after recording the operation result.
                if not self.next_lock.acquire(blocking=False):return
                try:
                    iterator.close()
                    if not self.started:
                        close_events()
                        outer.finish(sid,request,'interrupted',False)
                        with outer.lock:outer.controls.pop((sid, request), None)
                finally:self.next_lock.release()
        return LeasedStream()
