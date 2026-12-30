"""Selection of published ENVI comparisons. Only the original user turn can commit."""
import json
import re
from time import monotonic

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.mapping_store import preview_lock
from spectrumagent.data import DataError
from spectrumagent.experiments import foreground_batch as batch, foreground_sources as src, admission
from spectrumagent.experiments.source_use import digest
from . import foreground_trials as trials, foreground_text as report
from .band_trials import checker
from .preprocess_adoption import adjacent, displayed
from .sam_snapshot import reading

TOOL = trials.TOOL
APPLIED = 'foreground.adoption'
STALE = '采用预览未完整展示、已失效或依据改变，请重新选择并核对。'
require = src.require


def shown(db, tools, request, group, answer, pending=False):
    return displayed(db,tools,request,group,tool=TOOL,field='foreground_group',answer=answer,
                     outcome='needs_input' if pending else 'observed')


def proof(entry):
    return digest([entry[k] for k in ('requests','history','row','project','manifest','numbers','total',
                  'excluded','order','plans','origins','fill','bindings','previous_results')] +
                  [sorted(entry['samples']),entry['frozen']['binding'],
                   {i:[s['operation'],s['row']] for i,s in entry['sources'].items()},
                   {k:batch.outcome(entry,k) for k in entry['order']} if not entry['pending'] else {}])


def seal(db,tools,entry):
    item = (tools.request_id,entry['group'],entry['answer'],entry['pending'])
    require(shown(db,tools,*item))
    entry['requests'].append(item)
    entry['order'] = [k for k in entry['plans'] if k!='current']
    entry['proof'] = proof(entry)


def live(tools,entry):
    cache = tools.service.foreground_trials
    require(entry and cache.latest(tools) is entry and not cache.latest(tools,True)
            and not entry['pending'] and not entry.get('blocked') and not entry.get('superseded')
            and entry['expires']>monotonic(),trials.EXPIRED)


def permission(db,tools,entry):
    live(tools,entry)
    trials.authorize(tools,db)
    tools.resolve('experiments.inference_update')
    sid,base = tools.session_id,tools.experiment_dialogue
    admission.Submission.capture(db,sid,'inference').check_session(db)
    project,_ = src.draft(base.inference,sid,db,entry['row'])
    require(project==entry['project'])
    require(not db.execute("""SELECT 1 FROM experiment_inference_task WHERE session_id=?
             AND status IN ('queued','running')""",(sid,)).fetchone(),'当前推理任务尚未结束。')
    require(entry['proof']==proof(entry) and len(entry['requests'])==len(entry['history'])
            and all(shown(db,tools,*r) for r in entry['requests']),STALE)


def checked(db,tools,entry,letter,check):
    permission(db,tools,entry)
    require(letter in entry['order'],'请先完整比较这套参数，再按展示的候选选择。')
    dialogue = tools.experiment_dialogue.inference
    require(not dialogue.service.has_active(tools.session_id),'当前推理任务尚未结束。')
    tools.service.foreground_trials.read(tools,entry['group'],check,snapshot=db)
    values = entry['plans'][letter]
    require(set(values)==set(entry['origins'][letter]))
    fill = entry['fill'].get(letter)
    if fill:
        require(fill['number'] in entry['sources'] and all(
            values[k]==fill['sample']['suggestion'][k] for k in fill['fields']))
    records = batch.coverage(entry,letter)
    document,config = batch.proposal(dialogue,tools.session_id,entry,letter)
    inputs = batch.inspect(dialogue,entry,config,check)
    # Verify the actual preset again after the potentially long directory walk.
    current = src.configuration(dialogue,tools.session_id,entry['row'],check)
    require(current['binding']==entry['frozen']['binding'])
    batch.verify_pins(inputs,check)
    final = config.model_dump(mode='json')
    fingerprint = digest([entry['proof'],letter,document,final,inputs['binding'],records,inputs['repeated']])
    return dict(document=document, final=final, inputs=inputs, records=records, binding=fingerprint)


def numbers(items):
    values = sorted(items)
    return '、'.join(map(str,values[:12]))+('等' if len(values)>12 else '')


def summary(entry,letter,edit):
    frozen,row = entry['frozen'],entry['row']
    before = frozen['incomplete'] or entry['plans']['current']
    declared = row['document']['input'].get('foreground') or {}
    values = entry['plans'][letter]
    fields = [k for k in report.screen.FIELDS if before.get(k)!=values.get(k)]
    if before['mode']!=values['mode'] or frozen['incomplete']:
        delta = report.fmt(before)+' → '+report.fmt(values)
    else:
        delta = '，'.join(f'{report.screen.FIELDS[k][0]} {before[k]} → {values[k]}' for k in fields)
    if not delta:
        delta = '固定为'+report.fmt(values)
    if not declared or (set(values)-declared.keys()) & frozen['preset'][1].get('foreground',{}).keys():
        delta += '，写成显式设置，不再随预设变化'
    if values['mode']=='none' and entry['origins'][letter].get('mode','').endswith('建议'):
        delta += '，依据'+entry['origins'][letter]['mode']
    if fill := entry['fill'].get(letter):
        delta += f"（第{fill['number']}张建议补齐"+'、'.join(report.screen.FIELDS[k][0] for k in fill['fields'])+'）'
    records = edit['records']
    zero = [i for i,v in records.items() if not v['kept']]
    total = entry['total']
    parts = [f"模型 {row['document']['model_id'][:8]} 的推理草稿修订 {row['revision']}，{letter} 相对{frozen['origin']}，{delta}。",
             f"推理区域为{report.extent(frozen)}。排除 {entry['excluded']} 张后共 {total} 张统一使用。第{numbers(records)}张共 {len(records)} 张已完整试算，"
             f"其余 {total-len(records)} 张仅核对输入，未验证动态异常列和保留率。"]
    if samples := entry['samples']-records.keys():
        parts.append(f'第{numbers(samples)}张有抽样建议，未做本方案完整试算。')
    if repeated := edit['inputs']['repeated']:
        parts.append(f'第{numbers(repeated)}张多波长命中同一通道，保留重复权重。')
    if zero:
        parts.append(f'第{numbers(zero)}张零保留，无中心可分类。可回复“已了解零保留，确认写入推理草稿”。')
    if row['review_turn']:
        parts.append('写入会使原推理审阅和确认失效。')
    parts.append('尚未写入，其他设置不变，推理另行确认。确认更新推理草稿吗？')
    return ''.join(parts),bool(zero)


def prepare(tools,letter,check):
    from .foreground_intent import validate_pick
    entry = tools.service.foreground_trials.latest(tools)
    live(tools,entry)
    require(getattr(tools,'foreground_group',None)==entry['group'],STALE)
    validate_pick(tools.annotation_original,tools,letter)
    with reading(tools) as db:
        edit = checked(db,tools,entry,letter,check)
    if edit['document']==entry['row']['document']:
        zero = [i for i,item in edit['records'].items() if not item['kept']]
        risk = f'第{numbers(zero)}张零保留，无中心可分类。' if zero else ''
        return dict(foreground_group=entry['group'],focused_plan=letter,
                    local_answer=f'{letter} 与草稿显式前景设置相同。{risk}未增加修订，原审阅及确认未变，未启动推理。')
    message,zero = summary(entry,letter,edit)
    require(len(message)<8000,'差异过长，无法完整展示，请缩小前景参数范围。')
    tools.pending_foreground_choice = dict(group=entry['group'],plan=letter,binding=edit['binding'],
        preview=tools.request_id,request=tools.request_id,answer=digest(message),summary=message,
        zero=zero,records=edit['records'],expires=min(entry['expires'],monotonic()+600))
    return dict(foreground_group=entry['group'],focused_plan=letter,adoption_pending=True,
                included=entry['total'],trial_count=len(edit['records']),zero_retained=zero,local_answer=message)


def publish(tools):
    choice = getattr(tools,'pending_foreground_choice',None)
    if not choice:
        return
    try:
        entry = tools.service.foreground_trials.latest(tools)
        with reading(tools) as db:
            permission(db,tools,entry)
            trials.revalidate(tools,entry,db)
            if (entry['group']==choice['group'] and choice['expires']>monotonic()
                    and shown(db,tools,choice['request'],choice['group'],choice['answer'])):
                entry['selection'] = choice
    except (*trials.ERRORS, trials.RequestCancelled):
        return


def focused(db,tools,entry,choice):
    require(choice and entry.get('selection') is choice and choice['group']==entry['group']
            and choice['request']==adjacent(db,tools) and choice['expires']>monotonic()
            and shown(db,tools,choice['request'],entry['group'],choice['answer'])
            and shown(db,tools,choice['preview'],entry['group'],digest(choice['summary'])),STALE)


def repeat(tools,choice,result=None):
    entry = tools.service.foreground_trials.latest(tools)
    with reading(tools) as db:
        permission(db,tools,entry)
        focused(db,tools,entry,choice)
        trials.revalidate(tools,entry,db,checker(tools))
    from .foreground_intent import image_numbers
    letter = choice['plan']
    if result is None:
        text = tools.annotation_original
        lines = []
        for i in image_numbers(text):
            if not 1<=i<=entry['total']:
                lines.append(f'第{i}张不在排除后的编号范围内。')
            elif fact := choice['records'].get(i):
                lines.append(f"第{i}张推理区域按 {letter} 保留 {fact['kept']}/{fact['total']}。")
            else:
                note = '另有抽样建议，' if i in entry['samples'] else ''
                lines.append(f'第{i}张{note}仅做输入兼容性核验，未按 {letter} 完整试算。')
        if re.search('参数|来源|详情|明细|阈值|波长|设置',text):
            lines.append('全批同一套固定参数，'+report.fmt(entry['plans'][letter])+'。')
            if '来源' in text and entry['plans'][letter]['mode']!='none':
                lines.append('，'.join(report.screen.FIELDS[k][0]+'来自'+origin for k,origin
                             in entry['origins'][letter].items() if k!='mode')+'。')
        if '确认推理' in text or '开始推理' in text:
            lines.append('未启动旧推理方案。')
        result = dict(local_answer=''.join(lines),foreground_group=entry['group'])
    message = result['local_answer']+choice['summary']
    tools.pending_foreground_choice = dict(choice,request=tools.request_id,answer=digest(message))
    return dict(result,local_answer=message,adoption_pending=True,focused_plan=letter)


def authorization(db,machine,entry,choice,text):
    from .foreground_intent import consent, references
    tools = machine.tools
    permission(db,tools,entry)
    focused(db,tools,entry,choice)
    sid = tools.session_id
    actual = db.execute("""SELECT json_extract(e.payload_json,'$.content') FROM agent_session_event e
        JOIN agent_session_request r USING(session_id,request_id)
        WHERE e.session_id=? AND e.request_id=? AND e.origin='live' AND e.kind='user'
        AND r.input_kind='content' AND r.boot_id=? AND r.status='running'""",
        (sid,tools.request_id,tools.service.boot_id)).fetchone()
    require(actual and actual[0]==text==tools.annotation_original and consent(text,choice['zero']),STALE)
    require(not references(text,entry)-{choice['plan']},STALE)
    if not re.search('推理草稿|前景',text):
        state = tools.service.annotation_dialogue.get(sid)
        other = [item for item in tools.experiment_dialogue.confirmations(sid,db) if item[0]!='inference']
        require(not (machine.store.pending_candidates(sid,db) or other
                     or state and state.peek() or tools.clarification_drafts and
                     tools.clarification_drafts.read_active_in(db,entry['project'],sid)),
                '另有待办，请明确确认将前景参数写入推理草稿。')


def commit(machine,text,entry,choice):
    tools = machine.tools
    sid, dialogue = tools.session_id, tools.experiment_dialogue.inference
    check = checker(tools)
    with connect_database(tools.service.database) as db:
        db.execute('BEGIN')
        version = db.execute('PRAGMA data_version').fetchone()
        authorization(db,machine,entry,choice,text)
        edit = checked(db,tools,entry,choice['plan'],check)
        require(edit['binding']==choice['binding'] and edit['document']!=entry['row']['document'],STALE)
        require(summary(entry,choice['plan'],edit)==(choice['summary'],choice['zero']),STALE)
        db.rollback()
        trials.revalidate(tools,entry,db,check)
        batch.verify_pins(edit['inputs'],check,verify_content=True)
        require(dialogue.preset(edit['final']['model_id'])==entry['frozen']['preset'])
        with dialogue.lock, preview_lock:
            require(not dialogue.service.has_active(sid))
            db.execute('BEGIN IMMEDIATE')
            until = monotonic()+2
            def quick():
                check()
                require(monotonic()<until,'文件复核超出短事务预算，整批尚未核完。')
            require(version==db.execute('PRAGMA data_version').fetchone(),STALE)
            authorization(db,machine,entry,choice,text)
            trials.revalidate(tools,entry,db,quick)
            batch.verify_pins(edit['inputs'],quick)
            batch.verify_members(entry,edit['inputs'],quick)
            # Source-use and CSV checks ran on this connection at the identical DB version.
            dialogue.replace_document(db,sid,entry['row'],edit['document'])
            stored = dialogue.read(sid,db)
            require(stored['revision']==entry['row']['revision']+1 and stored['document']==edit['document']
                    and stored['sources']==entry['row']['sources'] and not stored['review_turn']
                    and not stored['run_id'] and stored['active'])
            actual = stored['document']['input']['foreground']
            from spectrumagent.experiments.inference import InferenceConfig
            merged = entry['frozen']['config'].model_dump(mode='json')
            merged['input']['foreground'] = actual
            final = InferenceConfig.model_validate(merged).model_dump(mode='json')
            require(final==edit['final'] and digest(final)==digest(edit['final']))
            db.execute("""INSERT INTO foreground_adoption
                (session_id,request_id,project_id,preview_request,display_request,trial_request,evidence,
                 model_id,revision,plan,configuration,foreground_json,included) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid,tools.request_id,entry['project'],choice['preview'],choice['request'],entry['requests'][-1][0],
                 edit['binding'],final['model_id'],stored['revision'],choice['plan'],digest(final),
                 json.dumps(actual),entry['total']))
            quick()
            require(monotonic()<choice['expires'],STALE)
            with tools.control.lock:
                tools.control.check()
                db.commit()


def receipt(db,sid,request=None,dialogue=None,*,task_query=False):
    sql = """SELECT project_id,model_id,revision,plan,configuration,foreground_json,included
             FROM foreground_adoption WHERE session_id=?"""
    args = (sid,)
    if request:
        sql += ' AND request_id=?'
        args += (request,)
    record = db.execute(sql+' ORDER BY rowid DESC LIMIT 1',args).fetchone()
    if not record:
        return None
    project,model,revision,letter,signature,raw,total = record
    require(project==projects.current(db))
    projects.require(db,'session',sid)
    values = json.loads(raw)
    message = f'{letter} 已写入模型 {model[:8]} 的推理草稿修订 {revision}，当时共 {total} 张，{report.fmt(values)}。'
    if task_query:
        message = f'{letter} 已写入推理草稿第 {revision} 版，采用本身未启动推理。'
    row = db.execute('SELECT revision,document_json,active,run_id FROM inference_draft WHERE session_id=?',
                     (sid,)).fetchone()
    if not row:
        message += '当前已找不到原草稿。'
    else:
        doc = json.loads(row[1])
        explicit = (doc.get('input') or {}).get('foreground')
        same = row[0]==revision and doc.get('model_id')==model and explicit==values
        if task_query:
            if same:
                message += '当前草稿的显式前景仍一致。'
                if row[2] and not row[3]:
                    message += '草稿未提交。'
            else:
                message += '当前草稿已变化。'
            return message,dict(revision=revision,adoption_plan=letter,included=total)
        if not same:
            message += f'后来已变化，当前修订 {row[0]}。'
        if dialogue and (doc.get('input') or {}).get('kind')=='envi':
            try:
                current = dialogue.config(sid,row=dialogue.read(sid,db))
                actual = current.input.foreground.model_dump()
                if not same:
                    if not explicit and not dialogue.preset(doc['model_id'])[1].get('foreground'):
                        message += '当前前景未配置，仍待核对。'
                    else:
                        message += '当前前景为'+report.fmt(actual)+'。'
                elif digest(current.model_dump(mode='json'))!=signature:
                    message += '当前合并配置已变化，请重新审阅。'
                else:
                    message += '已从当前草稿核实。'
            except trials.ERRORS:
                message += '当前生效配置暂无法核实。'
        elif not same:
            message += '请另查当前生效配置。'
        if row[3]:
            status = db.execute("""SELECT status FROM experiment_inference_task WHERE session_id=?
                AND project_id=? AND run_id=?""",(sid,project,row[3])).fetchone()
            states = {'queued':'排队中','running':'执行中','failed':'失败','succeeded':'已完成',
                      'cancelled':'已取消','interrupted':'已中断'}
            message += ('当前推理已另行提交，'+states.get(status[0],'状态待核对')+'。'
                        if status else '当前推理任务状态待核对。')
        elif not row[2]:
            message += '当前草稿已关闭。'
        else:
            message += '当前草稿未提交。'
    return message+'本次采用未启动推理。',dict(revision=revision,adoption_plan=letter,included=total)


def recovered(service,sid,request):
    with projects.bind(projects.session_project(service.database,sid)),connect_database(service.database) as db:
        db.execute('BEGIN')
        found = receipt(db,sid,request)
        if found:
            message,result = found
            return [('step',dict(seq=1,tool=APPLIED,status='ok',operation_receipt=True,
                                 result_summary=dict(result,recovered=True))),
                    ('done',dict(content=message,topic='foreground_trial',step_count=1,
                                 request_status='finished',reply_status='replied'))]


def respond(machine,text):
    tools = machine.tools
    control = tools.foreground_control
    choice = tools.foreground_choice
    cache = tools.service.foreground_trials
    entry = cache.latest(tools)
    sid,store = tools.session_id,machine.store
    row = store.new_round(sid,text,[],'running')
    tool,result,outcome = TOOL,{},'observed'
    def readback(request=None):
        with reading(tools) as db:
            trials.authorize(tools,db)
            return receipt(db,sid,request,tools.experiment_dialogue.inference)
    try:
        if control=='cancel':
            if choice and entry and entry.get('selection') is choice:
                entry.pop('selection')
                message = '已取消本次采用，比较结果仍可回看，推理草稿和原审阅未变。'
                result['foreground_group'] = entry['group']
            else:
                message = '没有待取消的前景采用，推理草稿未变。'
        elif control=='status':
            found = readback()
            if found:
                message,result = found
                message = '最近一次成功记录显示，'+message
                tool = APPLIED
                result['readback'] = True
            else:
                message = '未查到前景采用的写入回执，未重发。'
            if choice:
                tool = TOOL
                result = repeat(tools,choice,dict(local_answer=message,foreground_group=choice['group']))
                message = result.pop('local_answer')
        elif control=='confirm':
            tools.control.begin('tool')
            require(cache.compute.acquire(blocking=False),'正在核验前景，请稍后重新选择。')
            try:
                with tools.service.registry.recycle.coordinator.job():
                    commit(machine,text,entry,choice)
            finally:
                cache.compute.release()
            message,result = readback(tools.request_id)
            tool = APPLIED
            entry.pop('selection',None)
        elif control=='repeat' and choice:
            result = repeat(tools,choice)
            message = result.pop('local_answer')
        else:
            message = getattr(tools,'foreground_note',STALE)
            result = dict(issue_code='foreground_selection')
            outcome = 'needs_input'
    except trials.RequestCancelled:
        store.cancel_running(row['id'])
        raise
    except (*trials.ERRORS,RuntimeError) as exc:
        outcome = 'needs_input'
        message = trials.message(exc)
        if control=='confirm':
            try:
                found = readback(tools.request_id)
                if found:
                    message,result = found
                    tool,outcome = APPLIED,'observed'
                else:
                    message += ' 未写入，请重新核对。'
            except (*trials.ERRORS,RuntimeError):
                message = '写入结果暂无法核实，请稍后查询前景采用结果，不会自动重发。'
    step = store.add_step(row,tool,{},'ok',result,0)
    store.save_answer(row['id'],message)
    store.round_status(row['id'],'done')
    yield machine._step_event(step)
    yield 'done',dict(content=message,step_count=1,topic='foreground_trial',request_status='finished',
                      reply_status='needs_input' if outcome=='needs_input' else 'replied',task_result=outcome)
