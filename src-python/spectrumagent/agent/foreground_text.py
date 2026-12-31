"""Bounded foreground replies and scalar receipts, without source handles."""
import numpy as np

from spectrumagent.experiments import foreground_screen as screen, foreground_sources as src
from spectrumagent.experiments.inference_presentation import format_region
from spectrumagent.data.readers import open_envi

LAYERS = {'input','mask','difference','reasons'}
CAPABILITY = ('ENVI 分类可关闭前景，或按缩放后原始通道中位亮度严格大于有限阈值筛选（0 合法）。'
              '探测波长用互异 nm，左右最少列和每侧搜索列为非负整数，异常比例在 (0,1]，下界须小于上界。'
              '固定质量、邻域和边界。可抽样建议，或对最多 3 张开发图比较当前与 3 个候选。'
              '选定候选后核对整批，明确确认只改前景，正式推理另行确认。')
LABEL = {'current':'当前','A':'A','B':'B','C':'C'}
QUESTIONS = dict(domain='你指的是推理前景、标注波段还是预处理方案？',
                 image='按排除后的推理原图清单，要看第几张？',
                 plan='要用当前设置还是本次比较中的哪个候选？',
                 parameter='请明确要改的前景字段和具体数值。亮度使用缩放值，不能用置信度、百分位、显示灰度或原始 DN 代替。',
                 accuracy='筛选只说明哪些中心可送入分类器。没有真值，不能判断误删目标数或准确率。')


def fail(text):
    return dict(local_answer=text+' 未改推理草稿，未启动推理。',issue_code='foreground_unavailable')


def clarify(key):
    return fail(QUESTIONS[key])


def fmt(values):
    if values['mode']=='none':
        return '关闭'
    return '，'.join(f'{label} {values[k]}{unit}' for k,(label,unit) in screen.FIELDS.items() if k in values)


def quality(frozen):
    q = frozen['config'].input.quality
    k = frozen['config'].input.neighborhood or frozen['meta']['neighborhood']
    sat = f'，原始参与通道均 < {q.saturation}' if q.saturation is not None else ''
    return (f'全目标映射谱须有限，均值 > {q.min_mean}、标准差 > {q.min_std}，'
            f'参与映射的原始通道零占比 ≤ {q.max_zero_fraction}{sat}。'
            f'{k}×{k} 整窗须有效且不越界，启用前景时整窗亮度均须高于阈值。')


def extent(frozen):
    region = frozen['config'].input.region
    return format_region(region.model_dump(mode='json') if region else None)


def parameters(dialogue,owner,frozen,row,numbers,check):
    spec = frozen['config'].input
    values = spec.foreground.model_dump()
    facts = dict(baseline=frozen['origin'], foreground_mode=values['mode'])
    lines = [CAPABILITY, f"推理区域为{extent(frozen)}。当前（{frozen['origin']}）{fmt(values)}，最近通道容差 ±{spec.nearest_tolerance_nm} nm。",
             quality(frozen), '映射和质量基于'+frozen['defaults']+'合并草稿指定项。']
    if frozen['incomplete']:
        lines.append('尚未配齐的草稿值 · '+fmt(frozen['incomplete']))
    for key in screen.FIELDS:
        field = screen.describe(key)
        if key in values:
            field.current,field.origin = values[key],'configured'
        facts[key] = str(field.scalars().get('current','未设'))
    if numbers:
        paths,_,signature,pairs = src.manifest(dialogue,owner,frozen,row,check)
        src.require(max(numbers)<=len(paths),f'排除后仅 {len(paths)} 张。')
        for i in numbers:
            path = paths[i-1]
            ds = src.inference_window(path, open_envi(path, pairs[path], raw=True), frozen, check)
            lines.append(f'排除后第{i}张推理区域宽 {ds.shape[1]} 列，左右合计至多 {ds.shape[1]-1} 列。')
        src.require(src.manifest(dialogue,owner,frozen,row,check)[2] == signature)
    return dict(facts,local_answer='\n'.join(lines))


def sampled(sample,details):
    suggestion = sample['suggestion']
    q = sample['brightness_quantiles']
    brief = (f"抽 {sample['rows']} 行，探测 {sample['probe_nm']} nm，"
             f"亮度 P02 / P50 / P99.5 为 {q['p02']:.5g} / {q['p50']:.5g} / {q['p995']:.5g}。")
    if suggestion['mode']=='none':
        return brief + sample['note']
    return (brief + (fmt(suggestion) if details else f"建议阈值 {suggestion['threshold']:.6g}") +
            f"，抽样保留 {sample['sample_retained']:.1%}")


def line(key, row, ref, reference, detail):
    title = LABEL[key]
    if 'error' in row:
        return title+' '+row['error']
    kept,total = row['kept'],row['total']
    text = f'{title} {kept}/{total}（{kept/total:.2%}）'
    if not kept:
        text += '，无可用中心'
    if key!=reference:
        if ref and 'kept' in ref:
            both,added,lost,neither = screen.delta(row,ref)
            text += f'，较{LABEL[reference]}新增 {added}、移除 {lost}'
            if detail:
                text += f'，共同保留 {both}、共同排除 {neither}'
        else:
            text += '，参考不可比'
    counts = row['counts']
    if detail:
        text += f"，排除 {row['removed']}，左右屏蔽 {row['left']}/{row['right']} 列，"
        text += '、'.join(f'{label} {n}' for label,n in zip(screen.CAUSES,counts))
        if row['channels']:
            text += f"，原始通道 {row['channels']}（{row['nm']} nm）"
    elif max(counts):
        text += '，主要排除为'+screen.CAUSES[int(np.argmax(counts))]
    if len(set(row['channels']))!=len(row['channels']):
        text += '，多波长命中同一通道，按重复权重取中位数'
    return text


def receipt(entry,args):
    plans = entry['plans']
    ref = args.reference
    src.require(not args.plan or args.plan in plans,'本次没有这个候选，请核对字母。')
    src.require(ref=='current' or ref in plans,'参考方案不在该组。')
    detail = args.show in ('details','parameters')
    selected = [args.plan] if args.plan and args.mode=='inspect' else list(plans)
    layer = args.show if args.show in LAYERS else ''
    if layer:
        src.require(plans,'仅有抽样建议，请先对推理区域做完整试算。')
        target = args.plan or next((k for k in reversed(plans) if k!=ref),ref)
        src.require(layer!='difference' or target!=ref,'需要两个不同方案才能查看差异。')
    lines,available,paired = [],[],[]
    if detail:
        lines.extend(f'{LABEL[k]} · {fmt(plans[k])}' for k in selected)
        if plans:
            lines.append(quality(entry['frozen']))
    elif plans:
        lines.append('、'.join(f'{LABEL[k]} '+('关' if plans[k]['mode']=='none' else
                     f"阈值 {plans[k]['threshold']:.7g}") for k in selected)+'。')
    fills = {}
    for key,item in entry['fill'].items():
        if key in selected and item['fields']:
            fills.setdefault((item['number'],tuple(item['fields'])),[]).append(key)
    for (number,keys),letters in fills.items():
        fields = '、'.join(screen.FIELDS[f][0] for f in keys)
        lines.append(f"{'、'.join(letters)} 用第{number}张抽样建议补齐{fields}，跨图固定。")
    for i,image in entry['images'].items():
        title = f'第{i}张'
        if 'error' in image:
            lines.append(title+' '+image['error'])
            continue
        if 'sample' in image and (detail or not plans):
            lines.append(title+' '+sampled(image['sample'],detail))
        if not plans:
            continue
        results = image['results']
        if all('kept' in r for r in results.values()):
            paired.append(results)
        if layer and 'kept' in results[target] and (layer!='difference' or 'kept' in results[ref]):
            available.append(i)
        if detail:
            title += f"（宽 {image['width']}，缩放除数 {image['scale']}）"
        lines.append(title+' · '+'；'.join(line(k,results[k],results.get(ref),ref,detail) for k in selected))
    if plans and len(entry['numbers'])>1:
        denominator = sum(r['current']['total'] for r in paired)
        totals = '、'.join(f'{LABEL[k]} {sum(r[k]["kept"] for r in paired)}/{denominator}'
                          for k in selected) if denominator else '无共同可比图'
        lines.append(f'全部方案共同成功 {len(paired)} 张，按推理区域像元合计 {totals}。')
    extra = {}
    if available:
        extra.update(layer=layer, image_numbers=','.join(map(str,available)), plan=target, reference=ref)
    if not plans:
        lines.append('逐图独立建议，未计完整质量和邻域，不能作为实际保留率或整批统一参数。')
    if detail and plans:
        lines.append('互斥归因按侧边、有限低亮度、图像边界、质量或邻域优先。外部来源使用史无法完全核实。')
    selection = '默认首图，' if entry['default'] else ''
    coverage = f"推理区域为{extent(entry['frozen'])}。排除 {entry['excluded']} 张后共 {entry['total']} 张，{selection}"
    if plans:
        coverage += '按推理区域统计有效中心，'+entry['frozen']['origin']+'。'
    lines.insert(0,coverage.rstrip('，'))
    if entry['frozen'].get('holdout_notice'):
        lines.insert(0, src.HOLDOUT_NOTICE)
        extra['holdout_notice'] = src.HOLDOUT_NOTICE
    lines.append('仅试算，未改草稿，未预测。')
    if not detail and len(entry['numbers'])==1:
        lines = ['。'.join(s.rstrip('。') for s in lines)+'。']
    return dict(foreground_group=entry['group'], focused_plan=args.plan or (target if layer else ''),
                compared_to=ref, schemes=''.join(k for k in plans if k!='current'),
                total=len(entry['numbers']), paired=len(paired), local_answer='\n'.join(lines), **extra)
