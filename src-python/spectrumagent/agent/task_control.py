"""Local control turns in the workflow. Never registered as model-callable tools."""
import json

from . import route_trace
from .observations import CHANGED, Inquiry, TASKS, digest
from .task_control_service import Control, check_input, require
from .task_index import INVALID, LIMIT, inventory, reading, date
from .task_query import SIZE, _choose
from .task_status import STATES

PENDING = '控制回执尚未核实，请查询原任务进度。未重新派发。'
EVIDENCE = '目前不能安全更新原记录。执行者、权限或原始证据尚未核实，未重算或放弃任务。'
ALREADY = '已有停止请求，未重复发出。最终状态请继续查询。'
SUPPORTED = {'training','study','inference','classification','annotation','batch','prediction'}


def _names(tools):
    names = {t['function']['name'] for t in tools.snapshot()}
    require(TASKS in names)
    tools.resolve(TASKS)
    return names


def _matches(c,item):
    if c.domain and c.domain!=item.fact.domain:
        return False
    if c.kind in ('sam','superpixels'):
        return (item.kind=='annotation' and (item.label.startswith('SAM')==(c.kind=='sam'))
                or c.kind=='superpixels' and item.kind=='batch')
    if c.kind:
        return c.kind==item.kind
    if c.label in ('光谱提取','CSV建模','CSV导入'):
        return item.label.replace(' ','')==c.label
    return True


def _locate(machine,c,scope,rows):
    from .session_facts import machine_facts
    tools = machine.tools
    facts = machine_facts(machine,query=True)
    q = Inquiry('explicit','task',c.domain,previous=c.previous,basis=c.basis,
                ordinal=c.ordinal,revision=c.revision)
    if c.previous:
        selected = _choose(q,tools,facts,rows,scope)
        selected = [r for r in selected if _matches(c,r)]
        require(selected)
        return selected
    if c.confirmation:
        raise ValueError()
    rows = [r for r in rows if r.fact.domain!='adoption' and _matches(c,r)]
    if c.action=='reconcile' and c.basis not in ('revision','latest'):
        pending = [r for r in rows if r.fact.status=='needs_reconciliation']
        if pending:
            return pending
    return _choose(q,tools,facts,rows,scope)


def _title(item):
    return item.title + (f'（{date(item.start)}）' if item.start else '')


def _terminal(item):
    return item.fact.status in ('succeeded','failed','completed','cancelled','canceled','interrupted')


def _status(tools,item):
    if item.kind in ('operator','preprocess','operation','prediction'):
        from .task_status import render
        details = {}
        render(tools,Inquiry('explicit','task'),item,details)
        return details['local_answer']
    if item.interrupted:
        return _title(item)+'上次执行中断，未核实为已取消。'
    return _title(item)+STATES.get(item.fact.status,'状态尚未核实')+'。'


def _stop_limit(control):
    item = control.item
    if item.kind not in SUPPORTED:
        return '这个操作没有安全的后台停止协议，未改变原记录。'
    if item.kind=='prediction' and not getattr(control.service.csv_draft_protocol,'prediction',None):
        return '此会话没有独立预测控制入口，请在原预测页面核实。'
    if item.kind=='classification':
        jobs = getattr(control.service.registry,'_training_jobs',None)
        if not jobs:
            return PENDING
        with jobs.lock:
            job = jobs.jobs.get(control.ref)
            if not job or job['owner']!=control.sid:
                return '当前引擎没有持有这次训练，不能代发停止信号。'
            if not job['receipt']['cancelable']:
                return '当前训练阶段不可取消，请等待阶段结束后核实。'
    if item.kind=='prediction' and item.fact.status=='registered':
        return '尚未派发，未撤销预测草稿。'
    if item.fact.status not in ('queued','running'):
        return '当前状态不支持发送停止信号，请先核实执行记录。'
    return ''


def _check(control, result, *, ask, confirmation, previous):
    item, action = control.item,control.action
    title = _title(item)
    if _terminal(item):
        return 'terminal',_status(control.tools,item)+'未执行新的控制操作。'
    if action=='stop':
        if item.fact.cancel_requested or item.fact.status in ('canceling','cancel_requested'):
            return 'duplicate',title+ALREADY
        if reason:=_stop_limit(control):
            return 'unavailable',title+reason
        if ask:
            result['pending_control']='stop'
            return 'preview',f'要停止{title}吗？请回复“确认停止”。尚未发出请求。'
    else:
        try:
            with reading(control.tools) as (db,_):
                proof = control.reconciliation(db)
        except INVALID:
            return 'unavailable',title+EVIDENCE
        if not confirmation:
            result.update(pending_control='reconcile',control_proof=proof)
            return 'preview',f'核对{title}可能更新原任务及成员的状态记录，不会重算或派发。确认只核对原执行记录吗？'
        require(previous.get('control_proof')==proof and previous.get('pending_control')=='reconcile')
    return None


def preview(machine, query, item, result):
    # The read path cannot reach the actuator.
    from uuid import uuid4
    action = 'stop' if query.detail == 'propose_stop' else 'reconcile'
    tools = machine.tools
    with reading(tools) as (db, _):
        check_input(db, tools, tools.annotation_original)
    scope, _ = inventory(tools, _names(tools), item.fact.domain)
    require(query.target == digest([scope, [item.key], query.page]))
    control = Control(tools, tools.annotation_original, action, item, scope)
    code, answer = _check(control, result, ask=True, confirmation=False, previous={})
    if code == 'preview':
        result['control_offer'] = str(uuid4())
        if action == 'stop':
            answer = f'停止{_title(item)}后可能无法续跑。尚未发送停止请求。'
    result.update(conclusion=code, local_answer=answer)


def confirm(machine, text, action):
    from .observations import recent
    from .task_commands import Command
    previous = recent(machine)
    operation = 'stop' if action['kind'] == 'task_stop_confirm' else 'reconcile'
    valid = (previous.get('control_offer') == action['offer_id']
             and previous.get('pending_control') == operation and not previous.get('choices'))
    command = Command(operation, previous if valid else {}, basis='prior', confirmation=True)
    return respond(machine, text, pin(machine, text, command, action) if valid else command, action)


def _outcome(machine,control,c,result):
    item, action = control.item, c.action
    if outcome := _check(control, result, ask=c.ask, confirmation=c.confirmation, previous=c.previous):
        return outcome
    proof = c.previous.get('control_proof')
    title = _title(item)
    control.record('accepted')
    try:
        if action=='stop':
            control.stop(machine)
            if control.signaled:
                control.record('signal')
        else:
            control.reconcile(proof)
            control.record('checked')
    except INVALID:
        # A domain may have committed before returning. Only read back, never retry.
        pass
    scope,rows = inventory(control.tools,_names(control.tools),item.fact.domain)
    require(scope==control.scope)
    fresh = next((r for r in rows if r.key==item.key),None)
    require(fresh)
    if _terminal(fresh):
        return 'terminal',_status(control.tools,fresh)+('没有重新执行。' if action=='reconcile' else '以最终回执为准。')
    if action=='reconcile':
        from .task_status import render
        details = {}
        render(control.tools,Inquiry('explicit','task'),fresh,details)
        return 'unverified',details['local_answer']+'仍缺少可信终态。没有重新执行。'
    if control.signaled:
        return 'signal',title+'已请求停止，正在等待任务结束。'
    if fresh.fact.cancel_requested or fresh.fact.status=='canceling':
        return 'duplicate',title+ALREADY
    return 'unverified',title+'已接收停止指令，信号送达和最终状态尚未核实。'


def pin(machine,text,c,ui_action=None):
    """Materialize the order at admission, before the first stream advance."""
    from dataclasses import replace
    try:
        with reading(machine.tools) as (db,_):
            check_input(db,machine.tools,text,ui_action)
        scope,rows = inventory(machine.tools,_names(machine.tools))
        selected = _locate(machine,c,scope,rows)
        return replace(c,scope=scope,pinned=tuple(r.key for r in selected))
    except INVALID:
        return c if ui_action else Inquiry('explicit','task',blocked=CHANGED)


def _respond(machine,text,c,result,ui_action):
    tools = machine.tools
    with reading(tools) as (db,_):
        check_input(db,tools,text,ui_action)
    names = _names(tools)
    scope,rows = inventory(tools,names)
    require(c.scope==scope and (not ui_action or len(c.pinned)==1))
    lookup = {r.key:r for r in rows}
    selected = [lookup[key] for key in c.pinned]
    if not selected:
        return 'absent','本会话未定位到对应的后台执行，草稿和待确认方案未改变。请核对原会话或任务类型。'
    keys = [r.key for r in selected]
    pages = (len(keys)+SIZE-1)//SIZE
    require(len(set(keys))==len(keys) and 1<=c.page<=pages)
    result.update(page=c.page,pages=pages,task_window=json.dumps(keys),query_request=tools.request_id,
                  query_binding=digest([scope,keys,c.page]),choices=len(keys)>1,
                  query_domain=selected[0].fact.domain if len(keys)==1 else c.domain)
    if len(keys)>1:
        result['pending_control']=c.action
        action = '停止' if c.action=='stop' else '核对'
        lines = [f'要{action}哪一项？尚未执行。'+(f'第 {c.page}/{pages} 页。' if pages>1 else '')]
        lines.extend(f'{n}. {_title(r)}' for n,r in enumerate(selected[(c.page-1)*SIZE:c.page*SIZE],1))
        return 'ambiguous','\n'.join(lines)
    item = selected[0]
    if item.fact.domain=='adoption':
        return 'unavailable','这是草稿采用记录，没有可停止或对账的后台执行。'
    if (not c.previous and sum(r.kind==item.kind for r in rows)>=LIMIT
            and c.basis not in ('revision','current') and c.action=='stop' and not _terminal(item)):
        result['pending_control']=c.action
        return 'preview',f'历史记录较多。请核对是否指{_title(item)}，可明确回复“确认停止”或重新指定任务。'
    return _outcome(machine,Control(tools,text,c.action,item,scope,ui_action),c,result)


def respond(machine,text,c,ui_action=None):
    from .execution import RequestCancelled
    from .state import State
    store = machine.store
    row = store.new_round(machine.session_id,text,[],'running')
    result = dict(topic='task',detail='progress',action=c.action)
    try:
        code,answer = _respond(machine,text,c,result,ui_action)
    except RequestCancelled:
        store.cancel_running(row['id'])
        raise
    except INVALID:
        code,answer = 'changed',CHANGED+'请先核实原任务，未自动重发。'
        result = dict(topic='task',action=c.action)
    except Exception:
        store.cancel_running(row['id'])
        raise
    result.update(local_answer=answer,conclusion=code)
    route_trace.task_control(c.action,result.get('query_domain'),c.basis,code)
    step = store.add_step(row,'task.control',{},'ok',result,0)
    store.save_answer(row['id'],answer)
    store.round_status(row['id'],'done')
    machine.state = State.DONE
    yield machine._step_event(step)
    needs = code in ('changed','unavailable','ambiguous','preview','absent','unverified')
    yield 'done',dict(content=answer,topic='task_control',step_count=1,request_status='finished',
                      task_result='needs_input' if needs else 'observed',reply_status='needs_input' if needs else 'replied')
