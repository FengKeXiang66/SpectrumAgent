"""Resume from the original lease and immutable receipts, never from a replayed instruction."""
from contextlib import nullcontext
import json

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import observations, route_trace, step_plan
from .task_index import reading
from .state import _failure, _rows


def scope_hash(db,sid,service):
    scope = service._scope_in(db,sid)
    project = db.execute('SELECT project_id FROM agent_session WHERE id=?',(sid,)).fetchone()[0]
    members = db.execute('SELECT ordinal,cube_id,content_hash FROM agent_session_member WHERE session_id=? ORDER BY ordinal',
                         (sid,)).fetchall()
    return observations.digest([project,scope,members])


def admit(db,sid,rid,body,service):
    root = rid
    if 'recover_request_id' in body:
        prior = db.execute("""SELECT COALESCE(p.root,r.request_id) FROM agent_session_request r
            LEFT JOIN agent_request_progress p USING(session_id,request_id)
            WHERE r.session_id=? AND r.request_id=? AND r.request_id<>? AND r.status<>'running'""",
            (sid,body['recover_request_id'],rid)).fetchone()
        if not prior:
            raise _failure('REQUEST_NOT_FOUND','请在原会话核对请求。',404)
        root = prior[0]
    from .goals import admit as bind_goal
    bind_goal(db, sid, rid, root)
    db.execute('INSERT INTO agent_request_progress(session_id,request_id,root,scope_hash) VALUES(?,?,?,?)',
               (sid,rid,root,scope_hash(db,sid,service)))


def interrupted_facts(db, sid, request, status):
    row = db.execute('''SELECT p.phase,p.stopped,p.revision,a.source,a.revision
        FROM agent_request_progress p LEFT JOIN preprocess_adoption a USING(session_id,request_id)
        WHERE p.session_id=? AND p.request_id=?''', (sid,request)).fetchone()
    facts = dict(prior_request_status=status, execution_policy='已完成操作保留，未知结果先查回执，停止后不续办。历史请求不授予执行权限。')
    if row:
        phase, stopped, revision, source, adopted = row
        facts.update(phase=phase, stopped=bool(stopped))
        if phase == 'csv_branch':
            facts['separate_draft'] = dict(saved_revision=revision)
        elif adopted is not None or revision is not None:
            facts['verified_draft'] = dict(source=source or 'training', revision=adopted or revision)
        elif phase in ('acting','dispatch','sampling'):
            facts.update(write_status='unknown', next_action='check_request', retryable=False)
    return facts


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
            WHERE session_id=? AND request_id=? AND phase NOT IN ('draft','sampling','csv_branch') AND (phase<>'acting' OR ?='acting')""",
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


def sampling_status(db, sid, stamp):
    """Read only the current review, without projecting its token, targets or local files."""
    row = db.execute("""SELECT json_extract(state_json,'$.card.review_token'),
        json_extract(state_json,'$.card.status'),json_extract(state_json,'$.card.missing'),
        json_extract(state_json,'$.card.table_id'),json_extract(state_json,'$.card.preset_revision'),
        json_extract(state_json,'$.card.preset') FROM sampling_review WHERE session_id=?""", (sid,)).fetchone()
    if row and row[1]=='succeeded' and row[5] and observations.digest(['preset',row[0],*row[3:]])==stamp:
        return 'preset'
    if row and row[0] and observations.digest(['sampling', row[0]]) == stamp:
        return 'input' if row[2] else row[1]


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
    if state not in ('input','review','running','succeeded','failed'):
        return
    receipt = dict(domain='sampling', status=state, request_status=row[3],
                   next={'input':'ask_sampling_parameters','review':'await_user_review','running':'wait_for_task',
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
    'preset':'已核实采样表预设选择，未试算、建方案或训练。',
    'input':'采样参数尚未补齐，请按采样卡提示在对话中补充。',
    'review':'已核实采样方案待确认，请在当前卡片核对。',
    'running':'采样正在执行，请查看任务进度。',
    'succeeded':'采样已完成，请核对项目光谱表后继续。',
    'failed':'采样任务已中断或失败，请先核对项目光谱表。',
}


def training_receipt(db, sid, request, service):
    """Recover the committed claim even if the stream closed before its first event."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_task'").fetchone():
        return
    rows = db.execute("""SELECT t.task_id,t.revision,t.status FROM experiment_task t
        JOIN agent_session s ON s.id=t.session_id
        JOIN agent_request_progress p ON p.session_id=t.session_id
        WHERE t.session_id=? AND p.request_id=? AND p.scope_hash=?
          AND json_extract(t.snapshot,'$._request_id')=p.request_id
          AND json_extract(t.snapshot,'$._project')=s.project_id
          AND json_extract(t.snapshot,'$.session_id')=s.id
          AND json_extract(t.snapshot,'$.task_id')=t.task_id
          AND json_extract(t.snapshot,'$.revision')=t.revision""",
        (sid,request,scope_hash(db,sid,service))).fetchall()
    if len(rows) == 1:
        task, revision, status = rows[0]
        summary = dict(experiment_task_id=task, revision=revision, status=status, recovered=True)
        event = 'step', dict(seq=1, tool='experiments.run', status='ok', operation_receipt=True,
                             result_summary=summary)
        state = '训练已成功完成' if status == 'succeeded' else f'当前状态为 {status}'
        return [event, done(f'原请求已提交第 {revision} 版训练，{state}。未重复提交。')]


def csv_receipt(db, sid, request, service):
    """A creation key proves identity only. Only the save transaction can attest a revision."""
    row = db.execute("""SELECT p.scope_hash,p.revision,s.id,d.revision,d.document_json
        FROM agent_request_progress p JOIN agent_session origin ON origin.id=p.session_id
        LEFT JOIN agent_session_scope t ON t.creation_key=p.stamp AND t.scope_kind='global'
        LEFT JOIN agent_session s ON s.id=t.session_id AND s.project_id=origin.project_id AND s.id<>origin.id
          AND NOT EXISTS (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)
        LEFT JOIN experiment_dialogue d ON d.session_id=s.id
        WHERE p.session_id=? AND p.request_id=? AND p.phase='csv_branch'""", (sid, request)).fetchone()
    if not row:
        return
    scope, saved, target, current, raw = row
    if scope != scope_hash(db, sid, service) or not target:
        return done('未能核实新会话，未重新建案。请核对项目和会话列表。', ask=True)
    if not saved:
        return done(f'已创建会话 {target[:8]}，本请求未保存方案。请打开该会话核对后继续。', ask=True)
    if not current or current < saved:
        return done('新方案现状无法核实，请查看会话列表。未重新建案。', ask=True)
    from .training_handoff import configuration
    doc = json.loads(raw) if raw else {}
    note = (configuration(dict(document=doc, revision=current)) if current == saved else
            f'当前第 {current} 版，保留后续修改。')
    return done(f'新会话 {target[:8]} 已保存第 {saved} 版。{note}请在新会话继续。未重复建案或启动训练。')


def interrupted_receipt(db, sid, request, service):
    """A committed checkpoint can precede the first visible step."""
    row = db.execute("""SELECT phase,stamp,revision,scope_hash FROM agent_request_progress
        WHERE session_id=? AND request_id=? AND phase IN ('sampling','draft','plan_edit','csv_branch')""", (sid,request)).fetchone()
    if row and row[0] == 'csv_branch':
        return csv_receipt(db, sid, request, service)
    if not row or row[3] != scope_hash(db,sid,service):
        return
    if row[0] == 'plan_edit':
        return done('原请求回执　' + step_plan.edit_note(json.loads(row[1])))
    if row[0] == 'sampling':
        status = sampling_status(db,sid,row[1])
        if status in SAMPLING_NOTES:
            return done(SAMPLING_NOTES[status]+'本次没有重新开卡或执行采样。', ask=status in ('input','review','failed'))
    elif row[2] is not None:
        current = db.execute("SELECT revision FROM experiment_dialogue WHERE session_id=?", (sid,)).fetchone()
        if current and current[0] >= row[2]:
            return done(f'原请求已核实训练草稿第 {row[2]} 版，当前第 {current[0]} 版。请核对当前方案，未重新执行。')


def restore(machine,history):
    from .training_handoff import configuration, intent, respond as handoff
    from .session_facts import machine_facts
    from .task_query import read
    from .workflow import generate
    sid,tools = machine.session_id,machine.tools
    with reading(tools) as (db,project):
        root = db.execute('SELECT root FROM agent_request_progress WHERE session_id=? AND request_id=?',
                          (sid,tools.request_id)).fetchone()[0]
        original = _rows(db,"""SELECT r.*,p.phase,p.scope_hash,p.stopped,p.stamp FROM agent_session_request r
            LEFT JOIN agent_request_progress p USING(session_id,request_id)
            WHERE r.session_id=? AND r.request_id=?""",(sid,root))[0]
        events = [(kind,json.loads(raw)) for kind,raw in db.execute("""SELECT kind,payload_json FROM agent_session_event
            WHERE session_id=? AND request_id=? AND origin='live' ORDER BY seq""",(sid,root))]
        from .object_catalog import saved
        referenced = saved(db, sid, root)
        changed = original['scope_hash'] and original['scope_hash']!=scope_hash(db,sid,tools.service)
        branch = csv_receipt(db, sid, root, tools.service) if original['phase'] == 'csv_branch' else None
        sampling = sampling_status(db, sid, original['stamp']) if original['phase']=='sampling' else None
        draft = db.execute("""SELECT revision FROM agent_request_progress WHERE session_id=? AND root=?
            AND phase='draft' ORDER BY rowid LIMIT 1""",(sid,root)).fetchone()
        record = tools.experiment_dialogue._read(sid,db) if draft and not tools.work else None
        plan = step_plan.read_in(db,sid)
        saved_reads = original['phase'] == 'reading' and db.execute(
            'SELECT 1 FROM agent_request_read WHERE session_id=? AND request_id=? LIMIT 1',
            (sid, root)).fetchone()
    if referenced:
        yield done('原引用请求不会重做。请核对历史回执和对应方案版本，若需操作请重新选择。',ask=True)
        return
    if root==tools.request_id or changed:
        yield done('无法唯一核实原请求或范围已变化。你想继续哪项任务？',ask=True)
        return
    if branch:
        yield branch
        return
    if original['phase'] == 'plan_edit':
        yield done('原请求回执　' + step_plan.edit_note(json.loads(original['stamp'])))
        return
    if original['status'] == 'interrupted':
        with reading(tools) as (db, _):
            receipt = training_receipt(db, sid, root, tools.service)
        if receipt:
            yield from receipt
            return
    tools.recovery_root = root
    route_trace.observation('restore',reason='restore',conclusion=original['status'])
    from .preprocess_adoption import recovered as adoption_receipt
    if receipt := adoption_receipt(tools.service.database, sid, root):
        yield from receipt
        return
    if original['phase']=='sampling':
        yield done(SAMPLING_NOTES.get(sampling, '原采样卡已变化，请核对当前方案。')+'本次没有重新开卡或执行采样。',
                   ask=sampling not in ('running','succeeded','preset'))
        return
    terminal = next((v for k,v in reversed(events) if k in ('done','clarify','error')), {})
    progress = terminal.get('step_plan', {}).get('note')
    if draft:
        note = configuration(record) if record and record['revision']==draft[0] else '当前草稿已变化，保留后续修改。'
        prefix = '原请求进度 · ' + progress + '\n' if progress else ''
        yield done(prefix+f'已核实原请求写入第 {draft[0]} 版。'+note+'本次没有再次建稿或启动训练。')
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
    answer = terminal.get('content') or terminal.get('question')
    if progress:
        answer = progress + ('\n' + answer if answer else '')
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
            yield from bound_stream(project,handoff(machine,content,mode,recovery=True),request)
            return
        if original['phase'] in ('reading','admitted','planning') and not plan:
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
