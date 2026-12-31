"""Session-bound read receipts. Full reason rasters never leave this process."""
from collections import OrderedDict
from contextlib import nullcontext
from copy import deepcopy
from threading import Lock
from time import monotonic
from uuid import uuid4

import numpy as np
from backend.database import connect_database
from spectrumagent.annotation.band_trials import Problem
from spectrumagent.data import DataError
from spectrumagent.experiments import foreground_screen as screen, foreground_sources as src
from spectrumagent.experiments.foreground_probe import suggest
from spectrumagent.parameter_feedback import issue_summary, issue_text
from .band_trials import checker
from .execution import RequestCancelled
from .sam_snapshot import reading
from .sam_trials import ERRORS as COMMON_ERRORS
from . import foreground_text as report

TOOL = 'experiments.inference_foreground_preview'
ERRORS = (*COMMON_ERRORS, Problem, ArithmeticError)
EXPIRED = '没有可沿用的有效前景组，可能已过期、重启或依据变化。请按当前草稿重新比较。'
MIB = screen.MIB


def authorize(tools, db):
    tools.resolve(TOOL)
    tools.service.require_active(tools.session_id, tools.annotation_epoch)
    src.require(tools.service._scope_in(db, tools.session_id) == tools.binding and not tools.work)


def active(tools, expected=None):
    with reading(tools) as db:
        authorize(tools, db)
        return src.draft(tools.experiment_dialogue.inference, tools.session_id, db, expected)


def revalidate(tools, entry, db, check=None):
    """Recheck all members before publishing cached plans, layers or adoption evidence."""
    authorize(tools, db)
    verify_entry(tools.experiment_dialogue.inference, tools.session_id, entry, db, check)


def verify_entry(dialogue, sid, entry, db, check=None):
    project, row = src.draft(dialogue, sid, db, entry['row'])
    src.require(project == entry['project'] and entry['expires'] > monotonic(), EXPIRED)
    current = src.configuration(dialogue, sid, row, check)
    src.require(current['binding'] == entry['frozen']['binding'])
    signature = src.manifest(dialogue, sid, current, row, check, db=db, sources=entry['sources'].values())[2]
    src.require(signature == entry['manifest'])
    src.require(current.get('holdout_notice') == entry['frozen'].get('holdout_notice'))
    for i, source in entry['sources'].items():
        src.require(src.verify_source(db, dialogue, source, check, content=False) == entry['bindings'][i])


def replayable(service, sid, tool, summary):
    """The display journal records what happened. It grants no current preview."""
    base = getattr(service, 'rebuild_dialogue', None)
    if not base:
        return False
    try:
        if tool == 'experiments.foreground_probe':
            return base.inference.probe_result(sid)['probe_id'] == summary['probe_id']
        cache = service.foreground_trials
        with cache.lock:
            entry = cache.groups.get(summary['foreground_group'])
        if (not entry or entry['owner'] != sid or not entry['current']
                or entry.get('superseded') or entry.get('blocked')):
            return False
        service.require_active(sid, entry['epoch'])
        with connect_database(service.database) as db:
            db.execute('BEGIN')
            src.require(service._scope_in(db, sid) == entry['scope'])
            verify_entry(base.inference, sid, entry, db)
        return True
    except ERRORS:
        return False


def guard(tools, entry, check, *, initial=False, snapshot=None):
    dialogue = tools.experiment_dialogue.inference
    project, row = active(tools, entry['row'])
    src.require(project == entry['project'] and entry['expires'] > monotonic(), EXPIRED)
    frozen = src.configuration(dialogue, tools.session_id, row, check)
    src.require(frozen['binding'] == entry['frozen']['binding'])
    paths, _, signature, pairs = src.manifest(dialogue, tools.session_id, frozen, row, check,
                                              sources=entry['sources'].values())
    src.require(signature == entry['manifest'])
    for i, source in entry['sources'].items():
        scene = src.open_scene(paths[i-1], frozen, check, pairs=pairs)
        src.require(str(scene[3]) == source['binary']['path'] and scene[2] == source['header'])
        src.require(getattr(scene[0], 'bounds', None) == source['bounds'])
    with (reading(tools) if snapshot is None else nullcontext(snapshot)) as db:
        authorize(tools, db)
        src.require(src.manifest(dialogue, tools.session_id, frozen, row, check, db=db,
                                 sources=entry['sources'].values())[2] == signature)
        bindings = {i: src.verify_source(db, dialogue, source, check)
                    for i,source in entry['sources'].items()}
    if initial:
        entry['bindings'] = bindings
        if frozen.get('holdout_notice'):
            entry['frozen']['holdout_notice'] = src.HOLDOUT_NOTICE
    else:
        src.require(frozen.get('holdout_notice') == entry['frozen'].get('holdout_notice'))
        src.require(bindings == entry['bindings'])
    check()


class Cache:
    def __init__(self):
        self.lock, self.compute = Lock(), Lock()
        self.groups = OrderedDict()

    def owned(self, tools):
        for key, entry in list(self.groups.items()):
            if entry['expires'] <= monotonic():
                del self.groups[key]
        return {k:v for k,v in self.groups.items() if v['owner']==tools.session_id
                and v['epoch']==tools.annotation_epoch and v['scope']==tools.binding}

    def latest(self, tools, pending=False):
        with self.lock:
            return next((v for v in reversed(self.owned(tools).values())
                         if v['current'] and v['pending']==pending), None)

    def context(self, tools, *, pending=False):
        entry = (self.latest(tools, True) if pending else None) or self.latest(tools)
        if entry:
            try:
                with reading(tools) as db:
                    revalidate(tools, entry, db)
                return entry
            except ERRORS:
                return None

    def publish(self, tools, group, answered):
        entry = getattr(tools,'pending_foreground',None)
        if not entry or group != entry['group'] or not answered and not entry['pending']:
            return
        try:
            with reading(tools) as db:
                revalidate(tools, entry, db)
                if not db.execute("""SELECT 1 FROM agent_session_request r JOIN agent_session_event e
                    USING(session_id,request_id) WHERE r.session_id=? AND r.request_id=? AND r.boot_id=?
                    AND r.status='completed' AND r.events_complete=1 AND e.kind='step' AND e.origin='live'
                    AND json_extract(e.payload_json,'$.tool')=? AND json_extract(e.payload_json,'$.status')='ok'
                    AND json_extract(e.payload_json,'$.result_summary.foreground_group')=?""",
                    (tools.session_id, tools.request_id, tools.service.boot_id, TOOL, group)).fetchone():
                    return
                from .foreground_adoption import seal
                seal(db,tools,entry)
                with self.lock:
                    owned = self.owned(tools)
                    if entry['expires'] <= monotonic() or entry['parent'] and entry['parent'] not in owned:
                        return
                    for old in owned.values():
                        if entry['pending'] and old['current']:
                            old['blocked'] = True
                        if not entry['pending'] or old['pending']:
                            old['current'] = False
                    while len(self.groups)>=12 or sum(v['size'] for v in self.groups.values())+entry['size']>128*MIB:
                        self.groups.popitem(last=False)
                    entry['current'] = True
                    self.groups[group] = entry
        except (*ERRORS, RequestCancelled):
            return

    def read(self, tools, group, check, *, snapshot=None):
        with self.lock:
            entry = self.owned(tools).get(group)
        src.require(entry, EXPIRED)
        try:
            guard(tools, entry, check, snapshot=snapshot)
        except DataError:
            with self.lock:
                self.groups.pop(group,None)
            raise
        with self.lock:
            src.require(self.owned(tools).get(group) is entry, EXPIRED)
        return entry

    def view(self, tools, group, number, plan, reference, kind):
        with self.compute, tools.service.registry.recycle.coordinator.job():
            check = checker(tools)
            entry = self.read(tools, group, check)
            src.require(not entry['pending'] and kind in report.LAYERS)
            image = entry['images'][number]
            src.require(plan in image['results'] and 'kept' in image['results'][plan])
            if kind=='difference':
                src.require(plan != reference and 'kept' in image['results'][reference])
            data = screen.layer(image, plan, reference, kind)
            check()
            with reading(tools) as db:
                revalidate(tools, entry, db, check)
            src.require(entry['expires']>monotonic(), EXPIRED)
            return dict(png_base64=data, width=image['width'], height=image['height'],
                        expires_in=max(0,int(entry['expires']-monotonic())))


def message(exc):
    if isinstance(exc, Problem):
        return str(exc)
    if isinstance(exc, DataError):
        if exc.code == 'MANAGED_HOLDOUT':
            return '留出凭据无法核验，请检查托管数据来源。'
        if exc.code == 'EXTRACTION_SCOPE':
            return '来源已排除、身份声明冲突或项目登记已改变，请核对输入。'
        if exc.code in ('FOREGROUND_SOURCE','INFERENCE_AXIS_INVALID','INFERENCE_PROBE_EMPTY',
                        'EXPERIMENT_AXIS_INVALID','CSV_PREVIEW_SCOPE') or exc.payload.detail in (
                src.source_use.CHANGED,src.source_use.RESERVED,src.source_use.UNRECORDED):
            return exc.payload.detail
        if exc.code.startswith('EXPERIMENT'):
            return '请核对成功归档模型、配置及访问权限。'
    if isinstance(exc, MemoryError) or getattr(exc,'code','')=='CACHE_MEMORY_BUDGET':
        return '临时内存不足，请减少图片或方案。'
    return '请核对活动草稿、模型、输入引用、HDR 配对、单位和完整参数。'


def base_plans(args, parent, baseline, seed):
    if args.mode=='suggest':
        return {}
    if parent:
        plans = deepcopy(parent['plans'])
        if args.plan:
            src.require(args.plan in plans,'上组没有这个候选，请核对方案。')
        if args.images and args.plan and not args.change:
            return {k:v for k,v in plans.items() if k in ('current',args.plan,args.reference)}
        if args.change:
            change = args.change.model_dump(exclude_unset=True)
            if change.get('mode')=='none':
                plans[args.plan] = change
            else:
                before = plans[args.plan]
                if before['mode']=='none':
                    before = seed
                plans[args.plan] = {**before, 'mode':'brightness_edges', **change}
        return plans
    plans = {'current':baseline}
    for letter,patch in zip('ABC',args.plans or []):
        supplied = patch.model_dump(exclude_unset=True)
        plans[letter] = (dict(mode='none') if patch.mode=='none' else
                         {**seed, 'mode':'brightness_edges', **supplied} if supplied else dict(seed))
    return plans


def compute(tools, args, check):
    cache = tools.service.foreground_trials
    dialogue, sid = tools.experiment_dialogue.inference, tools.session_id
    if args.mode=='clarify':
        return report.clarify(args.question)
    if args.mode=='prepare':
        from .foreground_adoption import prepare
        return prepare(tools,args.plan,check)
    if args.mode=='cancel':
        with cache.lock:
            for key in cache.owned(tools):
                del cache.groups[key]
        return dict(local_answer='已结束前景试算，原推理草稿、审阅和确认未变。')
    project,row = active(tools, getattr(tools,'foreground_row',None))
    if hasattr(tools,'foreground_row'):
        src.require(row == tools.foreground_row)
    if args.mode=='parameters':
        frozen = src.configuration(dialogue,sid,row,check)
        return report.parameters(dialogue,sid,frozen,row,args.images,check)
    parent = None
    suggestion = None
    if args.suggested_image:
        prior = cache.latest(tools)
        src.require(prior and not prior.get('blocked') and not cache.latest(tools,True), EXPIRED)
        parent = cache.read(tools,prior['group'],check)
        suggestion = parent['images'].get(args.suggested_image,{}).get('sample')
        src.require(suggestion, '所选图没有有效抽样建议，请先按图号估算。')
    if args.mode in ('revise','correct','inspect'):
        pending = cache.latest(tools,True)
        if pending and args.mode!='correct':
            return report.fail('上次调整尚未通过，请先修正或重新比较。未套用旧字母。')
        parent = pending if args.mode=='correct' else cache.latest(tools)
        src.require(parent, EXPIRED)
        src.require(not parent.get('blocked'),'上次请求未通过参数检查，请按原始数值重新比较。')
        parent = cache.read(tools,parent['group'],check)
        if args.mode=='inspect':
            return report.receipt(parent,args)
        src.require(parent['plans'],'上次仅抽样建议，请明确要比较的参数。')
    frozen = src.configuration(dialogue,sid,row,check)
    spec,meta = frozen['config'].input,frozen['meta']
    paths,excluded,signature,pairs = src.manifest(dialogue,sid,frozen,row,check)
    if parent:
        src.require(signature==parent['manifest'] and frozen['binding']==parent['frozen']['binding'])
    numbers = args.images or (parent['numbers'] if parent else [1])
    src.require(max(numbers)<=len(paths),f'排除后共 {len(paths)} 张，请指定其中 1–3 张。')
    baseline = spec.foreground.model_dump()
    seed = suggestion['suggestion'] if suggestion else frozen['incomplete'] or baseline
    if suggestion and seed['mode']=='none':
        src.require(not any(p.model_fields_set - {'mode'} for p in args.plans),
                    '该图建议关闭，请提供完整亮度筛选参数。')
    plans = base_plans(args,None if suggestion else parent,baseline,seed)
    if key := getattr(tools,'threshold_only',None):
        src.require(parent and key==args.plan and baseline['mode']=='brightness_edges')
        plans[key] = {**baseline,'threshold':parent['plans'][key]['threshold']}
    src.require(args.reference=='current' or args.reference in plans, '请指定本组已有的参考方案。')
    now = monotonic()
    entry = dict(group=str(uuid4()), parent=parent and parent['group'], owner=sid, project=project,
        scope=tools.binding, epoch=tools.annotation_epoch, row=row, frozen=frozen, manifest=signature,
        numbers=numbers, total=len(paths), excluded=len(excluded), default=not args.images and not parent,
        plans=plans, images={}, sources=dict(parent['sources']) if parent else {}, size=0, pending=False,
        expires=parent['expires'] if parent else now+1800,
        requests=list(parent['requests']) if parent else [],
        previous_results=deepcopy(parent['previous_results']) if parent else {},
        samples=set(parent['samples']) if parent else set(),
        fill=deepcopy(parent['fill']) if parent else {}, history=(parent['history'] if parent else [])+
            [args.model_dump(exclude_unset=True)])
    if parent and not parent['pending']:
        from spectrumagent.experiments.foreground_batch import outcome
        for key,values in parent['plans'].items():
            if key!='current':
                entry['previous_results'][src.source_use.digest(values)] = outcome(parent,key)
    entry['fill'] = {k:v for k,v in entry['fill'].items() if k in plans}
    supplied = row['document']['input'].get('foreground') or {}
    def origin(field):
        if field in supplied:
            return '草稿指定'
        if field in frozen['preset'][1].get('foreground',{}):
            return '继承上次成功推理'
        return frozen['origin']
    entry['origins'] = deepcopy(parent['origins']) if parent and not suggestion else {
        k:{key:origin(key) for key in values} for k,values in plans.items()}
    for k,patch in zip('ABC',args.plans or []):
        if suggestion:
            entry['origins'][k] = {key:f'第{args.suggested_image}张建议' for key in plans[k]}
        entry['origins'][k].update(dict.fromkeys(patch.model_fields_set,'本轮指定'))
    if args.change:
        entry['origins'][args.plan].update(dict.fromkeys(args.change.model_fields_set,'续改指定'))
    if key := getattr(tools,'threshold_only',None):
        entry['origins'][key] = {field:origin(field) for field in baseline}
        entry['origins'][key]['threshold'] = parent['origins'][key]['threshold']
        entry['fill'].pop(key,None)
    entry['origins'] = {k:{field:entry['origins'][k].get(field, '启用亮度筛选') for field in values}
                        for k,values in plans.items()}
    if suggestion:
        entry['fill'] = {k:dict(number=args.suggested_image,fields=sorted(screen.FIELDS.keys()-patch.model_fields_set),
                                sample=suggestion) for k,patch in zip('ABC',args.plans)
                         if patch.mode!='none' and seed['mode']!='none'}
    if args.change and args.plan in entry['fill']:
        item = entry['fill'][args.plan]
        item['fields'] = [k for k in item['fields'] if k not in args.change.model_fields_set]
        if not item['fields'] or args.change.mode=='none':
            del entry['fill'][args.plan]
    if args.show=='difference':
        src.require(len(plans)>1 and args.plan!=args.reference,'差异图需要同一原图上的两个不同方案。')
    src.require(len(entry['history'])<=64,'续改已达 64 次，请重新比较。')

    def stage(issue=None):
        entry['pending'] = issue is not None
        entry['samples'].update(i for i,im in entry['images'].items() if 'sample' in im)
        if issue:
            entry['images'] = {}
            entry['size'] = 0
            entry['issue'] = issue
        guard(tools,entry,check,initial=True)
        result = (dict(foreground_group=entry['group'], local_answer=issue_text(issue)+'。请修正后再比，推理未变。',
                       **issue_summary([issue])) if issue else report.receipt(entry,args))
        entry['answer'] = src.source_use.digest(result['local_answer'])
        tools.pending_foreground = entry
        return result

    for letter,values in plans.items():
        issue = screen.validate(values, plans['current'], partial=True)
        if issue:
            issue['reason'] = letter+' '+issue['reason']
            return stage(issue)
    needs = {k: sorted(screen.FIELDS.keys()-v.keys()) for k,v in plans.items()
             if v['mode']!='none' and screen.FIELDS.keys()-v.keys()}
    seen = set()
    byte_count = sum(source['binary']['stat']['size'] for index,source in entry['sources'].items() if index not in numbers)
    selected = [paths[number-1] for number in numbers]
    byte_count += sum(pairs[path].stat().st_size for path in selected)
    src.require(byte_count<=4*1024**3, '所选原图与继承来源合计超过 4 GiB，请缩小范围重新比较。')
    pins = src.preview_pins(dialogue, sid, row, frozen, pairs, selected, check)
    for number in numbers:
        check()
        path = paths[number-1]
        with reading(tools) as db:
            authorize(tools, db)
            src.draft(dialogue, sid, db, row)
            src.protect_group(db, dialogue, project, pairs, entry['sources'].values(), frozen)
        image = entry['images'][number] = {}
        try:
            scene = src.open_scene(path,frozen,check,pairs=pairs)
            ds = scene[0]
            h,w = ds.shape[:2]
            image.update(width=w,height=h,scale=float(ds.metadata['scale_factor']))
            wave = np.asarray(ds.wavelengths)*(1000 if spec.wavelength_unit=='um' else 1)
            issues = {k:issue for k,v in plans.items() if (
                issue:=screen.validate(v,plans['current'],w,wave,spec.nearest_tolerance_nm,partial=True))}
            if issues and (len(numbers)==1 and len(plans)<=2 or len(issues)==len(plans)):
                letter,issue = next(iter(issues.items()))
                issue['reason'] = letter+' '+issue['reason']
                if len(numbers)==1:
                    return stage(issue)
                image['error'] = issue_text(issue)
                continue
            amount = screen.memory(scene,frozen,len(plans))
            size = h*w*len(plans)+min(h*w,800**2)*3
            src.require(not plans or entry['size']+size<=64*MIB, '组缓存上限 64 MiB，请减少图片或候选。')
            source = src.identity(scene,check,project,pins[path])
            fingerprint = source['row']['source_hash']
            src.require(fingerprint not in seen,'与本组其他图的原始二进制重复，未重复计数。')
            seen.add(fingerprint)
            resources = tools.annotations.resources
            budget = resources.validation_budget(amount) if resources else nullcontext()
            with budget:
                access = src.exposure(dialogue,sid,project,row,source,
                    [sid,row['revision'],number,frozen['binding'],signature],
                    lambda db: authorize(tools,db), frozen, signature)
                check()
                access.start()
                trial_plans = plans.copy()
                if needs or args.mode=='suggest':
                    sample = image['sample'] = suggest(spec,meta['wavelengths_nm'],prepared=(ds,path,[]),
                                                       check=check,render=False)
                    if needs:
                        src.require(sample['suggestion']['mode']!='none',
                            '采样亮度近乎均匀，建议关闭。请明确给出缺少的 '+ '、'.join(
                                screen.FIELDS[k][0] for k in next(iter(needs.values())))+'。')
                        for k in needs:
                            trial_plans[k] = {**sample['suggestion'], **plans[k]}
                if plans:
                    image.update(screen.screen(scene,frozen,trial_plans,check))
                check()
                access.finish()
                source.update(operation=access.operation)
                entry['sources'][number] = source
                if plans:
                    entry['size'] += size
                if needs:
                    plans.update(trial_plans)
                    for k,fields in needs.items():
                        entry['fill'][k] = dict(number=number,fields=fields,sample=sample)
                        entry['origins'][k].update(dict.fromkeys(fields,f'第{number}张建议'))
                    needs.clear()
        except (DataError, ValueError, TypeError, OSError, ArithmeticError, KeyError) as exc:
            image.clear()
            image['error'] = message(exc)
        check()
    if not any('results' in im or 'sample' in im for im in entry['images'].values()):
        return report.fail('；'.join(f'第{i}张 {im["error"]}' for i,im in entry['images'].items()))
    if plans:
        successful = {k for im in entry['images'].values() for k,v in im.get('results',{}).items() if 'kept' in v}
        # A failed reference or sibling cannot erase a different candidate's full result.
        if not successful or len(plans)>1 and not successful-{'current'}:
            k = next((key for key in plans if key!='current'),'current')
            reason = next((im['results'][k]['error'] for im in entry['images'].values() if 'results' in im), '无法筛选')
            return stage(dict(field=k,code='invalid_screen',reason=reason,retryable=False,next_action='correct_and_preview'))
    return stage()


def execute(tools,args):
    cache = tools.service.foreground_trials
    if args.mode in ('compare','revise','correct','suggest','prepare'):
        if prior := cache.latest(tools):
            prior.pop('selection',None)
            if args.mode!='prepare':
                # A failed or interrupted revision must never expose an older letter for adoption.
                prior['superseded'] = True
    if not cache.compute.acquire(blocking=False):
        return report.fail('另一项前景核验正在运行，请稍后再试。')
    try:
        with tools.service.registry.recycle.coordinator.job():
            result = compute(tools,args,checker(tools))
            if args.mode=='inspect' and not result.get('issue_code') and (choice := getattr(tools,'foreground_choice',None)):
                from .foreground_adoption import repeat
                result = repeat(tools,choice,result)
            if result.get('issue_code') and not result.get('foreground_group') and args.mode in ('compare','revise','correct'):
                if prior := cache.latest(tools):
                    prior['blocked'] = True
            return result
    except ERRORS as exc:
        note = message(exc)
        if args.mode=='prepare' and isinstance(exc,(Problem,MemoryError)):
            note = '整批兼容性尚未核完。'+note
        if args.mode in ('compare','revise','correct') and (prior := cache.latest(tools)):
            prior['blocked'] = True
        if args.mode=='parameters':
            note = report.CAPABILITY+' '+note
        return report.fail(note)
    finally:
        cache.compute.release()
