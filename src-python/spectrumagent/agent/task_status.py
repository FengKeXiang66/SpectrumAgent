"""Local, scalar rendering. Terminal records and artifact availability are separate facts."""
from hashlib import sha256
import json

from spectrumagent import projects
from spectrumagent.storage import guard
from .task_index import INVALID, date, reading, stamp
from spectrumagent.experiments.source_use import digest

PHASE = dict(checking='核对输入', preparing='准备数据', training='训练', testing='测试',
             reporting='整理报告', predicting='预测', evaluating='评估候选', prepared='数据准备完成',
             fold_complete='折次完成', checkpoint='保存检查点', reused='复用检查点')
STATES = dict(registered='已登记', accepted='已受理', queued='已受理，排队中',
              running='最后记录为运行中，当前状态尚未核实', succeeded='已成功完成',
              completed='处理结束', failed='执行失败', interrupted='已中断，不能据此确认已取消',
              cancelled='已取消', canceled='已取消', needs_reconciliation='待对账，执行结果未核实，请勿重复提交',
              cancel_requested='已收到停止请求，还没收到停止回执', canceling='已收到停止请求，还没收到停止回执')


def _json(folder, name, limit=256*1024, signature=None):
    from spectrumagent.experiments.inference_report import archive_path
    path = archive_path(guard.resolved_path(folder), name)
    with guard.io_path(path).open('rb') as stream:
        data = stream.read(limit+1)
    if len(data)>limit or signature and sha256(data).hexdigest()!=signature:
        raise ValueError()
    return json.loads(data)


def _phase(data, result):
    phase = data.get('phase')
    if phase in PHASE:
        result['phase'] = phase
        return '阶段为'+PHASE[phase]+'。'
    return ''


def _count(value, total):
    return type(total) is int and type(value) is int and 0<=value<=total and total>0


def _terminal_error(domain, status, code, result):
    from spectrumagent.experiments.inference_errors import TASK_REASONS
    if status not in ('failed', 'cancelled', 'interrupted'):
        return ''
    fallback = f'{domain}_{status.upper()}'
    if (status != 'failed' or not isinstance(code, str) or code not in TASK_REASONS
            or not code.startswith(('EXPERIMENT_', 'CNN1D_', domain + '_'))
            or code.endswith(('_CANCELLED', '_INTERRUPTED'))):
        code = fallback
    result['error'] = code
    return f'{code} · {TASK_REASONS[code]}'


def _training(db, tools, item, result):
    f, sid = item.fact, tools.session_id
    row = db.execute("""SELECT status,snapshot FROM experiment_task WHERE session_id=?
        AND task_id=? AND revision=?""",(sid,f.reference,f.revision)).fetchone()
    state = json.loads(row[1])
    if (row[0]!=f.status or state['status']!=f.status or state['task_id']!=f.reference
            or state['session_id']!=sid or state['revision']!=f.revision
            or state.get('_project',projects.current(db))!=projects.current(db)
            or stamp(state['started_at'])!=item.start):
        raise ValueError()
    tasks = tools.experiment_dialogue.tasks
    if f.status in ('queued','running') and tasks.active(sid)==f.reference:
        view = tasks.view(sid, f.reference)
        if all(view[key]==state[key] for key in ('started_at','revision','task_id','phase','status')):
            result.update(worker=True,cancel_requested=bool(view.get('cancel_requested')))
    result['recorded_at'] = date(stamp(state.get('finished_at')))
    note = _phase(state, result) if f.status!='succeeded' else ''
    completed = state.get('completed_phases')
    if isinstance(completed,list) and all(k in PHASE for k in completed) and completed:
        result['completed_phases'] = len(completed)
        note += '已完成'+ '、'.join(PHASE[k] for k in completed)+'。'
    if f.status=='succeeded':
        identifier = state['experiment_id']
        projects.require(db,'experiment',identifier)
        folder = tools.experiment_dialogue.service.folder(identifier)
        status = _json(folder,'status.json')
        archive = _json(folder,'result.json',8*1024*1024)
        if (status['experiment_id']!=identifier or status['status']!='succeeded'
                or archive['experiment_id']!=identifier):
            raise ValueError()
        result['result_verified'] = True
        note += '训练结果摘要可读。'
    return note + _terminal_error('EXPERIMENT', f.status, state.get('error'), result)


def _classification(db, tools, item, result):
    f = item.fact
    projects.require(db,'training_job',f.reference)
    boot, raw = db.execute("SELECT boot_id,snapshot FROM training_job WHERE id=? AND owner=?",
                           (f.reference,tools.session_id)).fetchone()
    state = json.loads(raw)
    if state['job_id']!=f.reference or state['status']!=f.status or state['engine_boot_id']!=boot:
        raise ValueError()
    result['interrupted'] = state.get('phase')=='interrupted'
    jobs = getattr(tools.service.registry,'_training_jobs',None)
    if jobs and jobs.boot_id==boot:
        with jobs.lock:
            job = jobs.jobs.get(f.reference)
            if job and job['owner']==tools.session_id and job['receipt']['snapshot_version']==state['snapshot_version']:
                result.update(worker=True,cancelable=bool(state.get('cancelable')))
    note = _phase(state,result)
    result['recorded_at'] = date(stamp(state.get('finished_at')))
    completed = len(set(state['completed_folds']))
    if _count(completed, state.get('total_folds')):
        result.update(done=completed,total=state['total_folds'])
        note += f"交叉验证已完成 {completed}/{state['total_folds']} 折。"
    if state.get('result_status')=='partial':
        note += '仅有部分结果。'
    elif f.status=='succeeded':
        projects.require(db,'training',state['run_id'])
        row = db.execute('SELECT status FROM training_run WHERE id=?',(state['run_id'],)).fetchone()
        if not row or row[0]!='succeeded' or state.get('result_status')!='complete':
            raise ValueError()
        note += '分类运行记录一致，模型文件未核实。'
    return note


def _study(db, tools, item, result):
    f, sid = item.fact, tools.session_id
    manager = tools.experiment_dialogue.study
    projects.require(db,'study',f.reference)
    started, total, status = db.execute("""SELECT started_at,candidate_count,status FROM study_task
        WHERE study_id=? AND session_id=? AND revision=?""",(f.reference,sid,f.revision)).fetchone()
    if stamp(started)!=item.start or f.status!=status:
        raise ValueError()
    with manager.lock:
        folder = manager.folder(f.reference)
        state = _json(folder,'status.json')
        if (state['study_id']!=f.reference or state['session_id']!=sid or state['revision']!=f.revision
                or state['started_at']!=started or state['status']!=status
                or state.get('candidate_count')!=total or state.get('total',total)!=total):
            raise ValueError()
        active = manager.active.get(f.reference)
        if active and active[0]==sid and status in ('queued','running'):
            result.update(worker=True,cancel_requested=f.cancel_requested or active[1].is_set(),
                          signal_verified=active[1].is_set())
    result['recorded_at'] = date(stamp(state.get('finished_at')))
    if status=='succeeded':
        if not state.get('result_sha256'):
            raise ValueError()
        data = _json(folder,'result.json',8*1024*1024,state['result_sha256'])
        rows = data['candidates']
        if data['study_id']!=f.reference or len(rows)!=total or {r['id'] for r in rows}!=set(range(1,total+1)):
            raise ValueError()
        failed = sum('error' in r for r in rows)
        result.update(done=len(rows),total=total,failed=failed,result_verified=True)
        return f'已记录 {len(rows)} 个候选结果，其中 {failed} 个有错误。'
    note = _phase(state,result)
    if _count(state.get('candidate'),total) and state['candidate']:
        result.update(candidate=state['candidate'],total=total)
        note += f"记录在第 {state['candidate']} 个候选"
        if _count(state.get('fold'),state.get('folds')) and state['fold']:
            note += f"的第 {state['fold']}/{state['folds']} 折"
        note += '，已完成候选数未记录。'
    return note + _terminal_error('STUDY', status, state.get('error_code'), result)


def _inference(db, tools, item, result, *, export_card=False):
    sid, f = tools.session_id, item.fact
    model, status, start, rev = db.execute("""SELECT model_id,status,started_at,revision
        FROM experiment_inference_task WHERE session_id=? AND run_id=? AND project_id=?""",
        (sid,f.reference,projects.current(db))).fetchone()
    if (status,stamp(start),rev)!=(f.status,item.start,f.revision):
        raise ValueError()
    service = tools.experiment_dialogue.inference.service
    data = service.observe(sid,model,f.reference, bounded=True)
    if data['status'] not in (status,'cancel_requested'):
        raise ValueError()
    result.update(worker=data.get('worker',False), cancel_requested=data['status']=='cancel_requested')
    if data.get('error'):
        from spectrumagent.experiments.inference_errors import failure_text
        result['error'] = data['error']
        return failure_text(data['error'])
    if status=='succeeded':
        result['result_verified'] = data.get('result_verified') is True
        if not result['result_verified']:
            return '结果文件不可访问或未通过本次有限核验。'
        result.update(done=data['file_count'],total=data['file_count'])
        if export_card:
            result.update(export_card=True, model_id=model, inference_run_id=f.reference)
            return (data.get('prediction_summary') or '已核对推理结果。') + '请在任务卡点击导出并选择保存位置，尚未写入文件。'
        if data.get('prediction_summary'):
            return data['prediction_summary']
        return f"结果可读，共 {data['file_count']} 个文件，预测 {data['predictions']} 条，排除 {data['excluded']} 条。"
    note = _phase(data,result)
    parts = []
    for key,label in (('checked_files','已检查'),('completed_files','已处理')):
        if key in data:
            result.update({key:data[key], 'total_files':data['total_files']})
            parts.append(f"{label} {data[key]}/{data['total_files']} 个文件")
    if 'completed_files' in data and data.get('phase')!='reporting':
        parts.append(f"尚未处理完 {data['total_files']-data['completed_files']} 个")
    if data.get('phase') in ('preparing','predicting') and 'completed_rows' in data:
        result.update(completed_rows=data['completed_rows'],total_rows=data['total_rows'])
        parts.append(f"单文件行进度 {data['completed_rows']}/{data['total_rows']}")
    if data.get('phase')=='reporting':
        parts.append('尚无结果发布回执')
    return note+'，'.join(parts)+('。' if parts else '')


def _adoption(db, tools, item):
    from . import preprocess_adoption, foreground_adoption
    sid = tools.session_id
    if item.kind=='adoption':
        return (preprocess_adoption.receipt(db, sid, request=item.request)[0]
                + '该采用回执无法证明后续执行使用了这版配置。')
    message = foreground_adoption.receipt(db,sid,request=item.request, task_query=True)[0]
    model, signature = db.execute("""SELECT model_id,configuration FROM foreground_adoption
        WHERE session_id=? AND request_id=? AND project_id=?""",
        (sid,item.request,projects.current(db))).fetchone()
    projects.require(db,'experiment',model)
    row = db.execute("""SELECT run_id,status FROM experiment_inference_task
        WHERE session_id=? AND project_id=? AND model_id=? AND revision=? LIMIT 2""",
        (sid,projects.current(db),model,item.fact.revision)).fetchall()
    if len(row)==1:
        try:
            folder = tools.experiment_dialogue.inference.service.folder(model,row[0][0])
            if digest(_json(folder,'config.json',4*1024*1024))==signature:
                phase = STATES.get(row[0][1],'状态待核实')
                return message+'同版推理已另行受理，归档配置与采用时一致，'+phase+'。'
        except INVALID:
            pass
        return message+'另有同版推理记录，实际配置尚未核实。'
    return message+'未核实到唯一对应的正式执行。'


def _batch(db, tools, item, result):
    from collections import Counter
    tasks = tools.tasks
    with tasks.lock:
        task = tasks._owned(tools.session_id,item.fact.reference)
        counts = Counter(m['status'] for m in task['items'])
        result.update(total=len(task['items']),worker=task['task_status']=='running',
                      done=counts['ready']+counts['failed'],failed=counts['failed'],
                      ready=counts['ready'],untouched=counts['not_attempted'],
                      pending=counts['pending'],processing=counts['processing'],conflict=counts['conflict'])
    return (f"就绪 {result['ready']}/{result['total']} 张，失败 {result['failed']}，"
            f"冲突 {result['conflict']}，待处理 {result['pending']}，处理中 {result['processing']}，未尝试 {result['untouched']}。")


def render(tools, inquiry, item, result):
    from .operation_observation import details
    f = item.fact
    status = f.status
    result.update(raw_status=status if status in STATES else 'unknown',cancel_requested=f.cancel_requested,
                  accepted=status!='adopted', started_at=date(item.start))
    if f.revision is not None:
        result['revision'] = f.revision
    adapters = dict(training=_training, classification=_classification, study=_study,
                    batch=_batch)
    try:
        with reading(tools) as (db, _):
            if f.domain=='adoption':
                result.update(conclusion='observed',local_answer=_adoption(db, tools, item))
                return
            if item.kind == 'inference':
                note = _inference(db, tools, item, result,
                                  export_card=inquiry.params.get('export_card') is True)
            elif item.kind in adapters:
                note = adapters[item.kind](db,tools,item,result)
            else:
                note = details(db,tools,item,inquiry,result)
    except INVALID:
        if f.domain=='adoption':
            result.update(conclusion='unverified',local_answer='有采用记录，当前草稿和正式执行尚未核实。')
            return
        note = '明细或归档缺失、不一致或超出核验范围，请稍后重新查询。'
        if status=='succeeded':
            result['result_verified'] = False
    if result['cancel_requested'] and status in ('queued','running'):
        status = 'cancel_requested'
    state = STATES.get(status,'状态尚未核实')
    if status=='cancel_requested' and not result.get('signal_verified',result.get('worker')):
        state = '有停止请求记录，信号送达与最终状态待核实'
    if item.kind=='classification' and result.get('interrupted'):
        state = '上次引擎退出时中断，未核实为已取消'
    if status=='running' and result.get('worker'):
        state = '正在运行'
    if inquiry.detail=='stop' and status in ('running','queued','registered','accepted'):
        state += '，未核实到停止回执'
        if item.kind in ('operator','preprocess','operation'):
            note += '此操作没有安全停止入口。'
        elif item.kind=='classification' and not result.get('cancelable'):
            note += '当前未核实为可取消阶段。'
        elif item.kind=='prediction' and not getattr(tools.service.csv_draft_protocol,'prediction',None):
            note += '请到原预测入口核对控制权限。'
        else:
            note += '可单独请求停止，须等待执行器到达安全边界。'
    if inquiry.detail=='errors' and 'failed' not in result and not result.get('error'):
        note += '没有可核实的逐项失败明细。'
    if inquiry.detail=='empty':
        note += '此记录没有未检出统计。'
    if result.get('evidence_conflict'):
        state = '的操作回执与关联记录不一致，最终结果待核实'
        result['conclusion'] = 'unverified'
    elif result.get('page_changed'):
        result['conclusion'] = 'changed'
    elif result.get('result_verified') is False:
        result['conclusion'] = 'result_invalid'
    else:
        result['conclusion'] = status if status in STATES else 'unverified'
    time = result.get('recorded_at') or result['started_at']
    when = ('（'+('记录于' if result.get('recorded_at') else '受理于')+time+'）') if time else ''
    result['local_answer'] = inquiry.note+item.title+state+when+'。'+note
