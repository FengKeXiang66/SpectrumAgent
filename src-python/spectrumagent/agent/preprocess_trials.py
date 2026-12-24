"""Only completed live requests can publish or replace paired spectra."""
from collections import OrderedDict
from contextlib import nullcontext
from threading import Lock
from time import monotonic
from uuid import uuid4

from spectrumagent.annotation.band_trials import Problem
from spectrumagent.data import DataError
from spectrumagent.experiments import source_use
from spectrumagent.parameter_feedback import issue_summary, issue_text
from spectrumagent.preprocess import preview as calc
from . import preprocess_snapshot as snapshot, spectral_snapshot, spectral_trials
from .band_trials import checker
from .band_eligibility import previous
from .execution import RequestCancelled
from .sam_snapshot import reading, SCOPE
from .sam_trials import ERRORS
from .tools.preprocess_preview import TOOL

FAILURES = (*ERRORS, Problem, ArithmeticError)
QUESTIONS = dict(target='要比较工作台单图、训练草稿还是项目开发表？',
                 table='要用哪张项目开发表？', position='想在哪一步后追加？',
                 image='想用当前图，还是哪份清单的第几张？', plan='要看预处理的哪个方案？',
                 baseline='从校正后输入、当前影像草稿还是哪份已保存配方开始？',
                 region='要比较已保存的标注区域，还是已保存无标签图的有效区域？',
                 step='想改第几步？')


def parameters(steps):
    labels = dict(sg_smooth='SG 平滑', sg_derivative='SG 导数', snv='SNV', standardize='标准化')
    names = dict(window='窗口', polyorder='多项式阶', order='求导阶', method='方法', mode='边界', zero_std='零分母')
    return ' → '.join(labels[s['op']] + ' ' + '、'.join(names[k]+str(v) for k,v in s['params'].items())
                      for s in steps) or '仅校正'


def differences(before, after):
    names = dict(window='窗口', polyorder='多项式阶', order='求导阶', mode='边界', method='方法', zero_std='零分母')
    result = []
    for i,step in enumerate(after):
        if i >= len(before):
            result.append('追加'+parameters([step]))
        else:
            orig = before[i]['params']
            for key,value in step['params'].items():
                if orig.get(key) != value:
                    result.append(f"第{i+1}步{names[key]} {orig.get(key,'默认')} → {value}")
    return '、'.join(result)


def describe(entry, args):
    axis, rows = calc.metrics(entry, args.nm)
    plans = entry['plans']
    if args.plan and args.plan not in plans:
        raise calc.Invalid(QUESTIONS['plan'], 'plan')
    n = int(entry['common'].sum())
    total = len(entry['common'])
    scope = entry['label']
    if args.nm:
        scope += f'，{axis[0]:g}–{axis[-1]:g} nm'
    parts = []
    for name, r in rows.items():
        if name == '输入':
            continue
        brief = name
        if len(plans[name]) == 1 and 'window' in plans[name][0]['params']:
            brief += f"（窗口 {plans[name][0]['params']['window']}）"
        if 'rms' in r:
            brief += f" 反射率 RMS 改变量 {r['rms']:.4g}"
            if 'delta' in r:
                brief += f"，起伏变化 {r['delta']:+.4g}"
        else:
            brief += ' ' + r['unit'] + (f" 起伏 {r['rough']:.4g}" if 'rough' in r else '')
        parts.append(brief)
    prefix = f'{scope}，抽取 {total} 条，共同有效 {n} 条'
    if n < total:
        prefix += '（各自有效 ' + '、'.join(f'{k} {v}' for k,v in entry['counts'].items()) + '，排除全谱含非有限值者）'
    if len(entry['strata']) > 1:
        prefix += '，分层后逐谱等权'
    if len(axis)<3:
        prefix += '，不足三波段，起伏不可比'
    if entry.get('change'):
        prefix += '，' + entry['change']
    if entry.get('new_input'):
        prefix += '，已换输入，不与上轮配对'
    comment = '仅描述局部起伏，不能证明降噪、真实细节保留或精度改善'
    if len(set(entry['units'].values())) > 1:
        comment = '量纲或归一化口径不同，分开描述，不作跨组排名'
    elif args.show == 'closest' or len(plans)>1 and args.show=='summary':
        best = min(rows[k]['rms'] for k in plans)
        closest = '、'.join(k for k in plans if rows[k]['rms'] == best)
        comment = f'{closest} 改动最小，不能据此判断降噪、细节保留或精度'
    if entry['notes']:
        comment += '。' + ('。'.join(entry['notes']) if args.show == 'details' else
            '，'.join(dict.fromkeys('样本拟合可能与全量不同' if '拟合' in note else note for note in entry['notes'])))
    if args.plan and args.mode == 'inspect':
        comment = f"{args.plan} 为 {parameters(plans[args.plan])}。"+comment
    text = prefix + '，' + '，'.join(parts) + '（逐谱中位数）。' + comment + '，未写入配方或草稿。'
    if args.show in ('details','parameters'):
        text += '\n' + '\n'.join(f'{k} {parameters(v)}' for k,v in plans.items())
        text += '\n包含全部后续步骤。'
        ops = {s['op'] for steps in plans.values() for s in steps}
        if ops & {'sg_smooth','sg_derivative'}:
            text += '窗口越宽覆盖的邻域越大，窄峰也可能被削弱。多项式阶数控制局部拟合，导数另选 1 或 2 阶，按波段序号求导。'
        if ops & {'snv','standardize'}:
            text += 'SNV 按逐谱均值和标准差校正，area、vector 按每条谱的面积、向量长度归一。standard、minmax 按波段在各方案前序输出上独立拟合。'
    if args.show == 'details':
        strata = '、'.join(f'类别索引 {k} 抽 {take}/{size}' for k,size,take in entry['strata'])
        text += (f"\n{strata}。每类尽量等额，无放回，按行列排序。种子 {calc.SEED}，最多 min(2048, ⌊1048576/波段数⌋) 条。"
                 f"不确定像素不参与。校正 {entry['branch']} / clip，负值截断 {entry['clipped']} 个。"
                 f"按完整 {len(axis)} 个波段逐谱计算 RMS，起伏为相邻序号二阶差分绝对值均值（分母为波段数减二）。"
                 '变化为逐谱相对输入的差再取中位数，所有统计共用配对分母。')
        for k,r in rows.items():
            text += f"\n{k} 有效 {r['valid']}/{total} · {r['unit']} · 起伏 " + (
                f"{r['rough']:.6g}" if 'rough' in r else '波段不足')
    return dict(local_answer=text, preprocess_group=entry['group'], paired=n, sampled=total,
                show_curves=args.show == 'curves', **({'nm_low':args.nm[0], 'nm_high':args.nm[1]} if args.nm else {}))


class Cache:
    def __init__(self):
        self.lock = Lock()
        self.compute = Lock()
        self.entries = OrderedDict()

    def latest(self, tools, *, correction=False, source='image'):
        with self.lock:
            for k,v in list(self.entries.items()):
                if monotonic() >= v['expires']:
                    del self.entries[k]
            return self.entries.get((tools.session_id, tools.annotation_epoch, source, correction))

    def publish(self, tools, group):
        trial = getattr(tools, 'pending_preprocess', None)
        if not trial or trial['group'] != group:
            return
        try:
            with reading(tools) as db:
                if not db.execute("""SELECT 1 FROM agent_session_request r JOIN agent_session_event e
                      USING(session_id,request_id) WHERE r.session_id=? AND r.request_id=? AND r.boot_id=?
                      AND r.status='completed' AND r.events_complete=1 AND e.kind='step' AND e.origin='live'
                      AND json_extract(e.payload_json,'$.tool')=? AND json_extract(e.payload_json,'$.status')='ok'
                      AND json_extract(e.payload_json,'$.result_summary.preprocess_group')=?""",
                      (tools.session_id,tools.request_id,tools.service.boot_id,TOOL,group)).fetchone():
                    return
                check = trial.pop('check')
                if trial['source'] == 'image':
                    meta = snapshot.verify(db, tools, tools.annotation_workspace or {}, trial, check)
                else:
                    meta = spectral_snapshot.verify(db, tools, trial, check)
                if 'outputs' in trial:
                    from .preprocess_adoption import seal
                    seal(db, tools, trial, meta)
                key = tools.session_id, tools.annotation_epoch, trial['source']
                correction = 'outputs' not in trial
                with self.lock:
                    current = self.entries.get((*key,False), {})
                    if current.get('group') != trial['previous'] or monotonic() >= trial['expires']:
                        return
                    self.entries.pop((*key,True),None)
                    self.entries[(*key,correction)] = trial
                    self.entries.move_to_end((*key,correction))
                    while len(self.entries)>12 or sum(v['size'] for v in self.entries.values()) > 128*1024**2:
                        self.entries.popitem(last=False)
        except (*FAILURES, RequestCancelled):
            return

    def view(self, tools, workspace, group, nm, step=None):
        with tools.service.registry.recycle.coordinator.job():
            for source in ('training','table'):
                candidate = self.latest(tools, source=source)
                if candidate and candidate['group'] == group:
                    return spectral_trials.view(tools,candidate,checker(tools),nm,step)
            entry = self.latest(tools)
            if step or not entry or entry['group'] != group:
                raise calc.Invalid(snapshot.STALE)
            check = checker(tools)
            with reading(tools) as db:
                snapshot.verify(db,tools,workspace,entry,check)
            axis, rows = calc.metrics(entry,nm,curves=True)
            lines = [dict(name=k, unit=v['unit'], values=v['values'],
                          parameters=parameters(entry['plans'][k]) if k in entry['plans'] else entry['branch']+' / clip')
                     for k,v in rows.items()]
            with reading(tools) as db:
                snapshot.verify(db,tools,workspace,entry,check)
            if self.latest(tools) is not entry:
                raise calc.Invalid(snapshot.STALE)
            return dict(axis=axis.tolist(), axis_unit=entry['axis_unit'], lines=lines, scope=entry['label'],
                        paired=int(entry['common'].sum()), sampled=len(entry['common']),
                        expires_in=max(0,int(entry['expires']-monotonic())))


def compute(tools, args, check):
    cache, workspace = tools.service.preprocess_trials, tools.annotation_workspace or {}
    runner = tools.base.preview_runner
    source = getattr(args, 'source', 'image')
    spectral = source != 'image'
    latest = cache.latest(tools, source=source)
    stale = spectral_snapshot.STALE if spectral else snapshot.STALE
    if getattr(tools, 'preview_focus', {}).get(source) != (latest and latest['group']):
        raise calc.Invalid(stale)
    if source == 'native':
        raise calc.Invalid('原生 CSV 建模冻结计划尚无独立的训练侧读取路径，核验需整表。未读取、重划或训练。')
    def verify(db, item):
        if spectral:
            return spectral_snapshot.verify(db, tools, item, check)
        return snapshot.verify(db, tools, workspace, item, check)
    prior = previous(tools, TOOL)
    parent = None
    if args.mode == 'compare':
        if spectral:
            frozen = tools.preview_sources
            spec = dict(source=source, table=args.table, prefix=args.prefix,
                        repeat=getattr(tools, 'preview_repeat', False),
                        candidate=frozen['candidate'] if args.candidate else None)
            with reading(tools) as db:
                now = spectral_snapshot.freeze(db, tools)
                key = 'tables' if source == 'table' else 'draft'
                spectral_snapshot.require(now[key] == frozen[key] and (not args.candidate or spec['candidate']))
                meta = spectral_snapshot.metadata(db, tools, spec, check)
        else:
            spec = {k:getattr(args,k) for k in ('scope','image','baseline','recipe','region')}
            with reading(tools) as db:
                meta = snapshot.metadata(db, tools, workspace, spec)
            if any(s['op'] not in calc.LEGACY_AI for s in meta['steps']):
                calc.validate(runner.operators, {'原链':meta['steps']}, meta['bands'])
        edits = {letter:plan.changes for letter, plan in zip('ABC',args.plans)}
        plans = dict.fromkeys(edits, meta['steps'])
    else:
        correcting = args.mode == 'correct'
        base = cache.latest(tools, correction=True, source=source) if correcting else latest
        if not base or correcting and prior.get('preprocess_group') != base['group']:
            raise calc.Invalid(stale)
        with reading(tools) as db:
            meta = verify(db,base)
        if args.mode == 'inspect':
            if args.nm and prior.get('show_curves') and args.show == 'summary':
                args = args.model_copy(update={'show':'curves'})
            if spectral and args.nm and not args.view_step and prior.get('preprocess_group') == base['group']:
                args = args.model_copy(update={'view_step':prior.get('view_step')})
            result = spectral_trials.describe(base,args) if spectral else describe(base,args)
            with reading(tools) as db:
                verify(db,base)
            if base is not cache.latest(tools, source=source):
                raise calc.Invalid(stale)
            return result
        if args.plan not in base['plans']:
            raise calc.Invalid(QUESTIONS['plan'], 'plan')
        plans = dict(base.get('requested', base['plans']))
        edits = {args.plan:args.changes}
        if correcting and 'unresolved' in base:
            edits, letter, offset = base['unresolved']
            original = edits[letter][offset]
            choice = args.changes[0]
            if (len(args.changes)!=1 or args.plan!=letter or choice.op!=original.op
                    or choice.model_fields_set!={'op','step'}):
                raise calc.Invalid('请仅指定要改的同名步骤位置。','step')
            edits = {k:list(v) for k,v in edits.items()}
            edits[letter][offset] = original.model_copy(update={'step':choice.step})
        elif correcting and spectral and len(prior.get('issue_field','').split('.')) == 3:
            _, number, _ = prior['issue_field'].split('.')
            step = int(number)
            op = plans[args.plan][step-1]['op']
            if any(c.op != op or c.append or c.step not in (None, step) for c in args.changes):
                raise calc.Invalid('请仅修正提示所指步骤，其他修改可在本次成功后继续。', 'step')
            edits[args.plan] = [c.model_copy(update={'step':step}) for c in args.changes]
        if correcting and 'unresolved' not in base and getattr(tools,'preview_shared',False) and len(args.changes)==1:
            _, number, key = prior['issue_field'].split('.')
            index = int(number)-1
            choice = args.changes[0]
            if key in choice.model_fields_set:
                for letter,steps in plans.items():
                    if (letter!=args.plan and index<len(steps) and steps[index]['op']==choice.op
                            and key not in steps[index]['params']):
                        edits[letter] = [type(choice)(op=choice.op,step=index+1,**{key:getattr(choice,key)})]
        spec = base['spec']
        if not correcting or base['reuse']:
            parent = latest
            if not parent or parent['binding'] != base['binding']:
                raise calc.Invalid(stale)
            with reading(tools) as db:
                verify(db,parent)
    same = latest and latest['binding'] == meta['binding']
    entry = dict(source=source, spec=spec, binding=meta['binding'], plans=plans, group=str(uuid4()), check=check,
                 previous=latest and latest['group'], reuse=bool(parent), size=262144,
                 table_number=meta.get('table_number'),
                 expires=parent['expires'] if parent else monotonic()+1800)
    entry['baseline'] = meta['steps']
    if args.mode != 'compare' and base.get('own_access'):
        entry['own_access'] = base['own_access']
    if args.mode == 'correct':
        entry['expires'] = min(entry['expires'], base['expires'])
    if spectral and args.mode != 'compare' and base.get('operation'):
        entry['operation'] = base['operation']
        if base.get('sample') is not None:
            for key in ('sample','members','stats','grouping','limit'):
                entry[key] = base[key]
    resolved = dict(plans)
    for letter, changes in edits.items():
        try:
            resolved[letter] = calc.apply_changes(plans[letter], changes)
        except calc.Invalid as exc:
            if exc.issue['code'] != 'ambiguous_step':
                raise
            exc.issue['field'] = letter+'.step'
            entry['unresolved'] = edits, letter, exc.offset
            tools.pending_preprocess = entry
            return dict(preview_source=source, preprocess_group=entry['group'], ambiguous_op=changes[exc.offset].op,
                        local_answer=letter+' '+exc.issue['reason'], **issue_summary([exc.issue]))
    entry['plans'] = resolved
    if not any(resolved.values()):
        raise calc.Invalid('当前没有可比较的预处理步骤。想试哪种算子？', 'steps')
    if spectral:
        return spectral_trials.compute(tools, args, entry, meta, latest, same, check)
    try:
        normalized = calc.validate(runner.operators, resolved, meta['bands'])
    except calc.Invalid as exc:
        tools.pending_preprocess = entry
        return dict(preprocess_group=entry['group'], local_answer=issue_text(exc.issue)+'。其他参数已保留，未写入。',
                    **issue_summary([exc.issue]))
    entry['requested'] = resolved
    entry['plans'] = normalized
    if same:
        try:
            with reading(tools) as db:
                snapshot.verify(db,tools,workspace,latest,check)
        except calc.Invalid as exc:
            if args.mode!='compare' or str(exc)!=snapshot.STALE:
                raise
            same = False
    if same:
        if normalized == latest['plans'] and resolved == latest['requested']:
            return reuse(tools, entry, latest, describe(latest,args))
        parent = latest
        entry['expires'] = parent['expires']
    if parent:
        entry.update({k:parent[k] for k in ('origin','axis','axis_unit','members','strata','branch','clipped')})
        spectra = parent['outputs']['输入']
    else:
        with reading(tools) as db:
            dataset, profile, entry['origin'] = snapshot.source(db, tools, meta, check)
        entry['axis'], entry['axis_unit'] = snapshot.spectral_axis(profile)
    calc.interval(entry,args.nm)
    origin = entry['origin']
    row = dict(source_use.image(meta['cube'],origin['binary']), source=origin['source'], version=origin['version'])
    entry['record'] = source_use.digest(row)
    def guard(db):
        snapshot.verify(db,tools,workspace,entry,check)
    exposure = source_use.Exposure(tools.service.database,meta['selection']['project'],snapshot.PURPOSE,
        [meta['selection']['key'],normalized,calc.ALGORITHM,calc.SEED,'clip'],[row],guard)
    exposure.start()
    if not parent:
        snap = snapshot.capture(tools,meta)
        positions, entry['strata'], entry['members'] = calc.sample(
            snap.label_map,snap.label_index,spec['region'],meta['bands'],check)
        del snap
        spectra, entry['branch'], entry['clipped'] = calc.read_sample(dataset,positions,runner.operators,check)
    try:
        entry.update(calc.transform(runner,spectra,normalized,entry['axis'],check))
    except calc.Invalid as exc:
        if exc.issue['code'] == 'zero_scale':
            tools.pending_preprocess = entry
            return dict(preprocess_group=entry['group'], local_answer=issue_text(exc.issue)+'。整组未发布，其他参数已保留。',
                        **issue_summary([exc.issue]))
        raise
    if parent and args.plan and set(parent['plans'])==set(normalized) and all(
            normalized[k]==parent['plans'][k] for k in normalized if k!=args.plan):
        change = differences(parent['plans'][args.plan],normalized[args.plan])
        if change:
            entry['change'] = f'{args.plan} {change}，其余不变'
    if any(len(steps)>1 for steps in normalized.values()):
        entry['notes'].append('包含完整后续步骤')
    entry['size'] += sum(v.nbytes for v in entry['outputs'].values()) + entry['axis'].nbytes
    label = SCOPE[spec['scope']] + (f"第{spec['image']}张" if spec['image'] else '')
    label += '已标区域' if spec['region']=='labeled' else '无标签有效区域'
    label += {'input':'','draft':' · 当前草稿全链','saved':' · 已保存配方全链','selected':' · 已选配方全链'}[spec['baseline']]
    entry.update(label=label,new_input=bool(latest and not same))
    answer = describe(entry,args)
    exposure.finish()
    entry['operation'] = exposure.operation
    with reading(tools) as db:
        snapshot.verify(db,tools,workspace,entry,check)
    if latest is not cache.latest(tools) or monotonic() >= entry['expires']:
        raise calc.Invalid(snapshot.STALE)
    tools.pending_preprocess = entry
    return answer


def reuse(tools, entry, latest, answer):
    # Re-issue a real read receipt even after correction. Never extend the group lifetime.
    fresh = {**latest, 'group':entry['group'], 'previous':latest['group'], 'check':entry['check']}
    for key in ('selection', 'blocked'):
        fresh.pop(key, None)
    tools.pending_preprocess = fresh
    return dict(answer, preprocess_group=fresh['group'])


def execute(tools, args):
    if args.mode == 'clarify':
        source = getattr(args, 'source', 'image')
        answer = dict(local_answer=QUESTIONS[args.question], issue_code='preview_choice', preview_source=source)
        if args.question in ('plan', 'step', 'position'):
            current = tools.service.preprocess_trials.latest(tools, source=source)
            if current and current['group'] == getattr(tools, 'preview_focus', {}).get(source):
                answer['preprocess_group'] = current['group']
        return answer
    cache = tools.service.preprocess_trials
    if args.mode in ('compare', 'revise', 'correct'):
        # A failed attempt must never silently fall back to a previously successful letter.
        if old := cache.latest(tools, source=getattr(args, 'source', 'image')):
            old['blocked'] = True
    try:
        if not cache.compute.acquire(blocking=False):
            raise calc.Invalid('已有预处理试算正在进行，请稍后再试。')
        try:
            resources = tools.annotations.resources
            budget = resources.validation_budget(192*1024**2) if resources and args.mode not in ('inspect', 'prepare') else nullcontext()
            with tools.service.registry.recycle.coordinator.job(), budget:
                from .preprocess_adoption import prepare
                if args.mode == 'prepare':
                    return prepare(tools, args)
                result = compute(tools,args,checker(tools))
                if args.mode == 'inspect' and getattr(tools, 'adoption_focus', None):
                    return prepare(tools, args, inspection=result)
                return result
        finally:
            cache.compute.release()
    except FAILURES as exc:
        if isinstance(exc, calc.Invalid):
            issue = exc.issue
        else:
            reason = '图片来源、标注快照、清单或权限无法核实，请重新核对。'
            if getattr(args,'source',None):
                reason = '训练草稿、步骤、表格来源或冻结成员无法核实，请检查波长、取谱条件和当前划分。'
                if isinstance(exc, DataError) and exc.code == 'CSV_PREVIEW_SCOPE':
                    reason = exc.payload.detail
            if isinstance(exc, Problem):
                reason = str(exc)
            if isinstance(exc, DataError):
                if exc.payload.detail in (source_use.CHANGED,source_use.RESERVED,source_use.UNRECORDED):
                    reason = exc.payload.detail
                elif 'REFLECTANCE' in exc.code or exc.code == 'INVALID_OPERATOR_PARAMS':
                    reason = '反射率判据或参考谱无法核实，请核对 HDR、原始单位与校正条件。'
                elif exc.code == 'SAM_REPLAY':
                    reason = '请核对当前图片焦点、清单和编号。'
            if isinstance(exc, MemoryError) or getattr(exc,'code','') == 'CACHE_MEMORY_BUDGET':
                reason = '本地试算内存不足，请释放资源后重试。'
            issue = calc.Invalid(reason).issue
        return dict(local_answer=issue['reason']+' 本轮未发布新曲线，未写入。', **issue_summary([issue]))
