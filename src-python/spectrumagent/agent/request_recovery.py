"""Resume from the original lease and immutable receipts, never from a replayed instruction."""
from contextlib import nullcontext
import json
import re

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import observations, route_trace, step_plan
from .task_index import reading
from .state import _failure, _rows


def continuation(body):
    return 'recover_request_id' in body or ('operator_prompt' not in body and bool(re.fullmatch(
        r'(?:刚才|刚刚|上次)?(?:断了|断线了?|断流了?|中断了?)?[，, ]*(?:请)?(?:接着做|继续未完成的部分|核对并继续未完成|继续刚才的请求|继续做)',
        body.get('content','').strip(' 。！!'))))


def scope_hash(db,sid,service):
    scope = service._scope_in(db,sid)
    project = db.execute('SELECT project_id FROM agent_session WHERE id=?',(sid,)).fetchone()[0]
    members = db.execute('SELECT ordinal,cube_id,content_hash FROM agent_session_member WHERE session_id=? ORDER BY ordinal',
                         (sid,)).fetchall()
    return observations.digest([project,scope,members])


def admit(db,sid,rid,body,service):
    root = rid
    if continuation(body):
        target = body.get('recover_request_id')
        if target:
            prior = db.execute("""SELECT COALESCE(p.root,r.request_id) FROM agent_session_request r
                LEFT JOIN agent_request_progress p USING(session_id,request_id)
                WHERE r.session_id=? AND r.request_id=? AND r.request_id<>? AND r.status<>'running'""",
                (sid,target,rid)).fetchone()
            if not prior:
                raise _failure('REQUEST_NOT_FOUND','请在原会话核对请求。',404)
            root = prior[0]
        else:
            candidates = db.execute("""SELECT DISTINCT COALESCE(p.root,r.request_id)
                FROM agent_session_request r LEFT JOIN agent_request_progress p USING(session_id,request_id)
                WHERE r.session_id=? AND r.status IN ('failed','interrupted')
                AND NOT EXISTS(SELECT 1 FROM agent_request_progress z JOIN agent_session_request a USING(session_id,request_id)
                    WHERE z.session_id=r.session_id AND z.root=COALESCE(p.root,r.request_id)
                    AND z.request_id<>z.root AND a.status='completed') LIMIT 2""",(sid,)).fetchall()
            # Do not resume an unrelated failure over a newer dialogue.
            last = db.execute("""SELECT COALESCE(p.root,r.request_id),r.status
                FROM agent_session_request r LEFT JOIN agent_request_progress p USING(session_id,request_id)
                WHERE r.session_id=? AND r.request_id<>? ORDER BY r.rowid DESC LIMIT 1""",
                (sid,rid)).fetchone()
            if len(candidates)==1 and last and last[0]==candidates[0][0] and last[1] in ('failed','interrupted'):
                root = candidates[0][0]
    db.execute('INSERT INTO agent_request_progress(session_id,request_id,root,scope_hash) VALUES(?,?,?,?)',
               (sid,rid,root,scope_hash(db,sid,service)))


def checkpoint(machine,phase,*,stamp=None,row=None,bindings=None,facts=None):
    request = getattr(machine.tools,'request_id',None)
    if not request:
        return
    if row:
        from .query_plan import version
        saved = {}
        for call in json.loads(row['calls_json']):
            q = bindings[call['id']]
            if isinstance(q,observations.Inquiry):
                key = observations.digest([call['name'],call['arguments'],q.target,q.topic,q.detail,version(machine,q,facts)])
                saved[call['id']] = [q.target,key]
    with connect_database(machine.store.database) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""UPDATE agent_request_progress SET phase=?,stamp=COALESCE(?,stamp)
            WHERE session_id=? AND request_id=? AND phase NOT IN ('draft','sampling') AND (phase<>'acting' OR ?='acting')""",
            (phase,stamp,machine.session_id,request,phase))
        if row:
            db.execute('INSERT INTO agent_request_read VALUES(?,?,?,?)',(machine.session_id,request,row['id'],json.dumps(saved)))


def bound_stream(project,events,request=None):
    try:
        while True:
            with projects.bind(project), request.bind() if request else nullcontext():
                try:
                    event = next(events)
                except StopIteration:
                    return
            yield event
    finally:
        events.close()


def done(text,*,ask=False):
    route_trace.observation('recovery',conclusion='needs_input' if ask else 'observed')
    return 'done',dict(content=text,request_status='finished',step_count=0,topic='task_query',
                       task_result='needs_input' if ask else 'observed',reply_status='needs_input' if ask else 'replied')


def respond(machine,history):
    project = projects.session_project(machine.store.database,machine.session_id)
    return bound_stream(project,restore(machine,history))


def verify_handoff(db,tools,text):
    """A fresh continuation can release only a checked, never dispatched draft of the same scope."""
    from .experiment_authorization import require
    from .training_handoff import intent
    from spectrumagent.experiments.admission import desktop
    tools.control.check()
    tools.service.require_active(tools.session_id,tools.annotation_epoch)
    require(tools.control.request_id==tools.request_id and intent(text)=='prepare')
    require(desktop(db)==projects.current(db) and not step_plan.read_in(db,tools.session_id))
    match = db.execute("""SELECT o.scope_hash,o.stamp FROM agent_request_progress o
        JOIN agent_session_request r USING(session_id,request_id)
        JOIN agent_session_event e USING(session_id,request_id)
        JOIN agent_request_progress p ON p.session_id=o.session_id AND p.root=o.request_id
        JOIN agent_session_request n ON n.session_id=p.session_id AND n.request_id=p.request_id
        WHERE o.session_id=? AND o.request_id=? AND o.phase='checked' AND o.stopped=0 AND p.stopped=0
        AND r.input_kind='content' AND e.kind='user' AND e.origin='live' AND json_extract(e.payload_json,'$.content')=?
        AND r.status IN ('failed','interrupted') AND r.boot_id=n.boot_id AND n.boot_id=?
        AND n.status='running' AND n.request_id=? AND (julianday('now')-julianday(r.created_at))*86400 BETWEEN 0 AND 600
        AND NOT EXISTS(SELECT 1 FROM agent_request_progress x WHERE x.session_id=o.session_id AND x.root=o.request_id
            AND x.request_id<>n.request_id AND (x.phase IN ('acting','draft') OR x.stopped=1))""",
        (tools.session_id,tools.recovery_root,text,tools.service.boot_id,tools.request_id)).fetchone()
    require(match and match[0]==scope_hash(db,tools.session_id,tools.service) and match[1]==tools.handoff_stamp)


def sampling_status(db, sid, stamp):
    """Read only the current review, without projecting its token, targets or local files."""
    row = db.execute("""SELECT json_extract(state_json,'$.card.review_token'),
        json_extract(state_json,'$.card.status') FROM sampling_review WHERE session_id=?""", (sid,)).fetchone()
    if row and row[0] and observations.digest(['sampling', row[0]]) == stamp:
        return row[1]


def sampling_context(db, sid, service):
    """Join a prior goal to a live sampling review. No capability leaves the service."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sampling_review'").fetchone():
        return
    row = db.execute("""SELECT p.stamp,p.scope_hash,e.payload_json,r.status,
            json_extract(s.state_json,'$.card.table_id'),e.seq
        FROM agent_request_progress p JOIN agent_session_request r USING(session_id,request_id)
        JOIN agent_session_event e USING(session_id,request_id)
        JOIN sampling_review s USING(session_id)
        WHERE p.session_id=? AND p.phase='sampling' AND p.stopped=0 AND e.kind='user'
          AND r.input_kind='content' AND r.status<>'running' AND e.origin='live'
        ORDER BY e.seq DESC LIMIT 1""", (sid,)).fetchone()
    if not row or row[1] != scope_hash(db,sid,service):
        return
    state = sampling_status(db,sid,row[0])
    if state not in ('review','running','succeeded','failed'):
        return
    receipt = dict(domain='sampling', status=state, request_status=row[3],
                   next={'review':'await_user_review','running':'wait_for_task',
                         'failed':'check_project_tables','succeeded':'verify_table'}[state])
    if state=='succeeded':
        table = db.execute("""SELECT t.id FROM spectral_table t JOIN agent_session s
            ON t.project_id=s.project_id WHERE s.id=? AND t.id=?""", (sid,row[4])).fetchone()
        if not table:
            return
        current = db.execute("""SELECT json_extract(document_json,'$.csv_selection.table_id')
            FROM experiment_dialogue WHERE session_id=?""", (sid,)).fetchone()
        if current and current[0]==table[0]:
            return
        if db.execute("""SELECT 1 FROM agent_session_event WHERE session_id=? AND seq>?
                AND kind='step' AND json_extract(payload_json,'$.status')='ok'
                AND json_extract(payload_json,'$.tool')='experiments.csv_training_prepare'
                AND json_extract(payload_json,'$.result_summary.table_id')=?""",(sid,row[5],table[0])).fetchone():
            return
        receipt['table_id'] = table[0]
    return json.loads(row[2]), receipt


SAMPLING_NOTES = {
    'review':'已核实采样方案待确认，请在当前卡片核对。',
    'running':'采样正在执行，请查看任务进度。',
    'succeeded':'采样已完成，请核对项目光谱表后继续。',
    'failed':'采样任务已中断或失败，请先核对项目光谱表。',
}


def interrupted_receipt(db, sid, request, service):
    """A committed checkpoint can precede the first visible step."""
    row = db.execute("""SELECT phase,stamp,revision,scope_hash FROM agent_request_progress
        WHERE session_id=? AND request_id=? AND phase IN ('sampling','draft')""", (sid,request)).fetchone()
    if not row or row[3] != scope_hash(db,sid,service):
        return
    if row[0] == 'sampling':
        status = sampling_status(db,sid,row[1])
        if status in SAMPLING_NOTES:
            return done(SAMPLING_NOTES[status]+'本次没有重新开卡或执行采样。', ask=status in ('review','failed'))
    elif row[2] is not None:
        current = db.execute("SELECT revision FROM experiment_dialogue WHERE session_id=?", (sid,)).fetchone()
        if current and current[0] >= row[2]:
            return done(f'原请求已核实训练草稿第 {row[2]} 版，当前第 {current[0]} 版。请核对当前方案，未重新执行。')


def restore(machine,history):
    from .training_handoff import configuration, intent, respond as handoff
    from .session_facts import machine_facts
    from .task_query import read
    from .workflow import generate
    from .router import inquiry
    sid,tools = machine.session_id,machine.tools
    with reading(tools) as (db,project):
        root = db.execute('SELECT root FROM agent_request_progress WHERE session_id=? AND request_id=?',
                          (sid,tools.request_id)).fetchone()[0]
        original = _rows(db,"""SELECT r.*,p.phase,p.scope_hash,p.stopped,p.stamp FROM agent_session_request r
            LEFT JOIN agent_request_progress p USING(session_id,request_id)
            WHERE r.session_id=? AND r.request_id=?""",(sid,root))[0]
        events = [(kind,json.loads(raw)) for kind,raw in db.execute("""SELECT kind,payload_json FROM agent_session_event
            WHERE session_id=? AND request_id=? AND origin='live' ORDER BY seq""",(sid,root))]
        changed = original['scope_hash'] and original['scope_hash']!=scope_hash(db,sid,tools.service)
        sampling = sampling_status(db, sid, original['stamp']) if original['phase']=='sampling' else None
        draft = db.execute("""SELECT revision FROM agent_request_progress WHERE session_id=? AND root=?
            AND phase='draft' ORDER BY rowid LIMIT 1""",(sid,root)).fetchone()
        record = tools.experiment_dialogue._read(sid,db) if draft and not tools.work else None
        plan = step_plan.read_in(db,sid)
        saved_reads = original['phase'] == 'reading' and db.execute(
            'SELECT 1 FROM agent_request_read WHERE session_id=? AND request_id=? LIMIT 1',
            (sid, root)).fetchone()
    if root==tools.request_id or changed:
        yield done('无法唯一核实原请求或范围已变化。你想继续哪项任务？',ask=True)
        return
    tools.recovery_root = root
    route_trace.observation('restore',reason='restore',conclusion=original['status'])
    if original['phase']=='sampling':
        yield done(SAMPLING_NOTES.get(sampling, '原采样卡已变化，请核对当前方案。')+'本次没有重新开卡或执行采样。',
                   ask=sampling not in ('running','succeeded'))
        return
    if draft:
        note = configuration(record) if record and record['revision']==draft[0] else '当前草稿已变化，保留后续修改。'
        yield done(f'已核实原请求写入第 {draft[0]} 版。'+note+'本次没有再次建稿或启动训练。')
        return
    names = {item['function']['name'] for item in tools.snapshot()}
    if observations.TASKS in names and original['phase'] not in ('admitted','inspected','checked','planning','reading'):
        query = observations.Inquiry('explicit','task',basis='request',tool=observations.TASKS)
        q = observations.resolve(machine,query,machine_facts(machine,query=True),names)
        if q.blocked:
            yield done(observations.CHANGED,ask=True)
            return
        if q.records:
            result = read(machine,q)
            row = machine.store.new_round(sid,'',[],'running')
            step = machine.store.add_step(row,observations.TASKS,{},'ok',result,0)
            machine.store.save_answer(row['id'],result['local_answer'])
            machine.store.round_status(row['id'],'done')
            yield machine._step_event(step)
            yield done(result['local_answer'])
            return
    if original['stopped'] or any(k=='error' and v.get('code')=='REQUEST_STOPPED' for k,v in events):
        yield done('原请求已主动停止。已完成的结果保留，未继续执行。')
        return
    if machine.store.pending(sid) or any(k in ('human_check','plan') for k,_ in events):
        yield done('原请求有待确认步骤，请先核对原方案和当前待办。未代为确认或提交。',ask=True)
        return
    answer = next((v.get('content') or v.get('question') for k,v in reversed(events) if k in ('done','clarify')),None)
    if answer:
        yield done('原请求当时的答复如下。\n'+answer+'\n本次没有重复执行。')
        return
    content = next((v['content'] for k,v in events if k=='user'),None)
    if content and original['input_kind']=='content' and original['status'] in ('failed','interrupted'):
        if saved_reads and not plan:
            # Replay only the validated local bindings. A changed or missing target
            # must not become a new selection by reinterpreting the original prose.
            tools.annotation_original = content
            machine.store.preflight(sid)
            yield from generate(machine, content=content, read_only=True)
            return
        mode = intent(content) if original['phase'] in ('inspected', 'checked') else None
        if mode and tools.data_intake and tools.experiment_dialogue:
            from spectrumagent.experiments.admission import desktop, scope
            tools.annotation_original = content
            with reading(tools) as (db,_):
                request = step_plan.StepRequest(sid,plan,control=tools.control,project=project,desktop=desktop(db),scope=scope(db,sid))
            release = original['phase']=='checked' and mode=='prepare' and not plan
            yield from bound_stream(project,handoff(machine,content,mode,recovery=not release),request)
            return
        if original['phase'] in ('reading','admitted','planning') and not plan:
            primary = inquiry(content,machine)
            if isinstance(primary,observations.Inquiry) and not (primary.previous or primary.ordinal or primary.basis=='request'):
                tools.annotation_original = content
                machine.store.preflight(sid)
                yield from generate(machine,content=content,inquiry=primary,read_only=True)
                return
            # No tool call was dispatched (acting is checkpointed before any call),
            # but a read-only replay cannot carry out an edit or a follow-up answer.
            # Report the failure instead of replacing the request with a summary.
            yield done('原请求未执行：模型请求失败或中断，草稿、任务和确认均未改变。请重新发送刚才的要求。',ask=True)
            return
    # Old leases may have durable task/adoption receipts without a linked step.
    recovered = list(history.replay(sid,root,original))
    for kind,payload in reversed(recovered):
        if kind=='done' and payload.get('content'):
            yield done(payload['content'])
            return
    count = sum(k=='step' and v.get('status')=='ok' for k,v in events)
    prefix = f'原请求已有 {count} 项成功回执。' if count else ''
    yield done(prefix+'尚不能核实其余操作的执行结果，未重新提交。请说明要核对的业务对象。',ask=True)
