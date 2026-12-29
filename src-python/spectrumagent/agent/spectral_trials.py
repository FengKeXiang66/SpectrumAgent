"""Local receipts and bounded calculation for training and project-table previews."""
from time import monotonic
from json import dumps

from spectrumagent.parameter_feedback import issue_summary, issue_text
from spectrumagent.preprocess import spectral_preview as calc
from spectrumagent.preprocess.preview import Invalid, MAX_CELLS, SEED
from . import spectral_snapshot as snapshot
from .sam_snapshot import reading


def describe(entry, args):
    parts, _, axes, scores = calc.report(entry, args.nm, args.view_step)
    stats, plans = entry['stats'], entry['effective']
    count = stats['sampled']
    scope = entry['label']
    if args.plan and args.plan not in plans:
        raise Invalid('当前试算没有这个方案。', 'plan')
    if args.view_step:
        scope += f'第 {args.view_step} 步，视图不含后续'
    elif entry['spec'].get('prefix'):
        scope += f"仅原链前 {entry['spec']['prefix']} 步及指定修改"
    else:
        scope += '全链'
    if args.nm and axes:
        scope += f'，查看 {args.nm[0]:g}–{args.nm[1]:g} nm'
    fitted = [f'{k} 第{i}步 {calc.NAMES[s["op"]]}' for k,v in plans.items()
              for i,s in enumerate(v,1) if s['op'] in calc.FIT]
    fit = (f'仅同批 {count} 条训练谱逐方案拟合和展示，可能与全量不同' if fitted else '逐谱处理，无跨谱拟合')
    if entry['source'] == 'table':
        fit += '。整表已作开发使用，不能再作全新盲测'
    else:
        fit += '，未用测试侧拟合'
    if args.show == 'curves' and not axes:
        fit += '。成分没有物理波长，请指定 PCA 前的步骤看曲线'
    if args.show == 'fit':
        text = scope+'。'+fit+'。'+('、'.join(fitted)+'。' if fitted else '')
    else:
        brief = []
        for k, steps in plans.items():
            if args.plan and k != args.plan and args.mode == 'inspect':
                continue
            items = [f"SG {s['params']['window']}" if s['op']=='savgol' else calc.NAMES[s['op']] for s in steps]
            brief.append(k+' '+('→'.join(items) or '输入'))
        text = (f"{scope}，可用 {stats['total']} 条，抽取并共同有效 {count} 条。"+'，'.join(brief)+'。'
                +'，'.join(parts)+'（逐谱中位数）。'+fit+'。')
        if args.show == 'closest':
            text += ('相对输入改动最小的是 '+'、'.join(k for k,v in scores.items() if v==min(scores.values()))+'。'
                     if scores else '没有共同的同量纲基准，不能排名。')
        if entry.get('change') and args.mode in ('revise','correct'):
            text += entry['change']+'。'
        if entry['notes']:
            text += '。'.join(entry['notes'])+'。'
        if entry.get('new_input') and args.mode == 'compare':
            text += '已换输入，不与上轮配对。'
        if not args.view_step and any(len(s)>1 for s in plans.values()) and not scores:
            text += '可单看平滑等中间步骤。'
        text += '仅描述变化，不代表精度。'
    if args.show in ('parameters','details') or args.plan and args.mode == 'inspect' and args.show == 'summary':
        for k, steps in plans.items():
            if not args.plan or k == args.plan:
                text += '\n'+k+' '+calc.describe(steps)
    if args.show in ('parameters','details'):
        text += ('\nSG 窗口越宽越可能削弱窄峰，polyorder 为局部多项式阶，derivative=0 为平滑，delta_nm 按本步实际间距。'
                 'SNV 逐谱标准差分母为列数减 ddof，零方差停止。L2 按向量长度归一。')
        if entry['source']=='training':
            text += '中心化、标准化按训练列统计，MSC 参考为前序训练均谱，PCA 是训练成分空间。'
        else:
            text += '裁剪保留闭区间内实测列，重采样按给定网格插值。吸光度为反射率的负常用对数，连续统按列序号求包络后相除。'
    if args.show == 'details':
        text += (f"\n种子 {entry['seed']}，分类先轮取类别再轮取组，回归不按目标分层，无放回后按原序。"
                 f"组覆盖 {stats['covered']}/{stats['groups']}（不计未知），{entry['grouping']}。")
        if stats['classes']:
            text += f"类别覆盖 {stats['represented']}/{stats['classes']}。"
        if stats.get('regions'):
            text += f"抽取涉及 {stats['regions']} 个区域。"
        if entry.get('baseline'):
            text += '原链 '+calc.describe(entry['baseline'])+'。'
        if fitted:
            text += '独立使用各自前序输出拟合 '+'、'.join(fitted)+'。'
        text += ('RMS 为逐谱平方差均值开根号，起伏为相邻二阶差绝对值之和除以列数减二。'
                 '变化先逐谱减本视图输入，再取中位数。')
        text += '各光谱视图列数 '+'、'.join(str(len(a)) for a in axes)+'。' if axes else ''
    return dict(local_answer=text+' 未写入或启动训练。', preprocess_group=entry['group'], preview_source=entry['source'],
                sampled=count, paired=count, show_curves=bool(axes) and args.show=='curves',
                **({'view_step':args.view_step} if args.view_step else {}),
                **({'nm_low':args.nm[0], 'nm_high':args.nm[1]} if args.nm else {}))


def view(tools, entry, check, nm, step):
    with reading(tools) as db:
        snapshot.verify(db, tools, entry, check)
    _, lines, axes, _ = calc.report(entry, nm, step, curves=True)
    with reading(tools) as db:
        snapshot.verify(db, tools, entry, check)
    snapshot.require(tools.service.preprocess_trials.latest(tools, source=entry['source']) is entry)
    n = entry['stats']['sampled']
    label = entry['label'] + (f' 第 {step} 步输入输出，不含后续' if step else ' 光谱输入输出')
    return dict(scope=label, paired=n, sampled=n, axis_unit=entry['axis_unit'], axis=axes[0].tolist(),
                lines=lines, expires_in=max(0, int(entry['expires']-monotonic())))


def compute(tools, args, entry, meta, latest, same, check):
    # Account for explicit resampling grids and their normalized copies even on errors.
    plan_bytes = len(dumps(entry['plans']))
    if plan_bytes > 256*1024:
        raise Invalid('目标轴参数过长，请给出等距网格或缩短方案。', 'plans')
    entry['size'] += plan_bytes*8
    entry.update(adapter=meta['adapter'], table_number=meta.get('table_number'), revision=meta.get('revision'), baseline=meta['steps'],
                 label=meta['label'], axis=meta['axis'], axis_unit=meta['axis_unit'], unit=meta['unit'],
                 excluded_ranges_nm=meta.get('excluded_ranges_nm', ()),
                 seed=SEED, new_input=bool(latest and not same))
    if same:
        with reading(tools) as db:
            snapshot.verify(db, tools, latest, check)
        entry.update(expires=latest['expires'], reuse=True, operation=latest['operation'])
    try:
        compiled, effective, cells = calc.compile_steps(meta, entry['plans'])
        if same and latest['effective'] == effective and latest['plans'] == entry['plans']:
            answer = describe(latest, args)
            with reading(tools) as db:
                snapshot.verify(db, tools, latest, check)
            snapshot.require(latest is tools.service.preprocess_trials.latest(tools, source=entry['source']))
            from .preprocess_trials import reuse
            return reuse(tools, entry, latest, answer)
        widest = max([len(entry['axis']), *(width for chain in compiled.values() for *_,width in chain)])
        limit = (latest['limit'] if same else entry.get('limit') or
                 min(2048, MAX_CELLS//widest, 7*MAX_CELLS//cells))
        if limit*cells > 7*MAX_CELLS or any(width*limit > MAX_CELLS for chain in compiled.values()
                                           for _,_,_,_,width in chain):
            raise Invalid(snapshot.LIMIT, 'plans')
        entry.update(limit=limit, effective=effective)
        if same:
            if latest.get('own_access'):
                entry['own_access'] = latest['own_access']
            for key in ('stats', 'members', 'grouping'):
                entry[key] = latest[key]
            spectra = latest['outputs']['输入']
            if args.plan:
                before = latest['effective'][args.plan]
                after = effective[args.plan]
                delta = [f'{args.plan} 第{i}步 {key} {a["params"][key]} → {value}'
                         for i,(a,b) in enumerate(zip(before,after), 1)
                         for key,value in b['params'].items() if key in a['params']
                         and not isinstance(value,list) and a['params'][key] != value]
                entry['change'] = '、'.join(delta)
        elif 'sample' in entry:
            spectra = entry['sample']
        else:
            commit = snapshot.exposure(tools, entry, meta, check)
            commit(False)
            spectra = snapshot.load(tools, meta, entry, check)
            commit(True)
        entry['sample'] = spectra
        calc.transform(spectra, entry, compiled, check)
        entry.pop('sample')
    except Invalid as error:
        if error.issue['field'].split('.')[0] not in entry['plans']:
            raise
        if 'sample' in entry:
            entry['size'] += entry['sample'].nbytes
        tools.pending_preprocess = entry
        return dict(preprocess_group=entry['group'], preview_source=entry['source'],
                    local_answer=issue_text(error.issue)+'。其他参数已保留，未写入。', **issue_summary([error.issue]))
    entry['size'] += cells*len(spectra)*8 + sum(width*8 for chain in compiled.values() for *_,width in chain)
    answer = describe(entry, args)
    with reading(tools) as db:
        snapshot.verify(db, tools, entry, check)
    snapshot.require(latest is tools.service.preprocess_trials.latest(tools, source=entry['source'])
                     and monotonic() < entry['expires'])
    tools.pending_preprocess = entry
    return answer
