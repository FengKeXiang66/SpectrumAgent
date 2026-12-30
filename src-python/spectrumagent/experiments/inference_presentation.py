"""Local presentation of inference settings. These fields never drive execution."""
from .schema import EVALUATION_UNITS


def number(value):
    return f'{value:.6g}'


def band_aggregate_text(step, count=None):
    mode = step.get('mode')
    if mode == 'count' and (target := step.get('target_bands')) is not None:
        basis = f'按目标波段数 {target}'
    elif mode == 'width_nm' and (width := step.get('width_nm')) is not None:
        basis = f'按宽度 {number(width)} nm'
    elif mode == 'intervals' and (intervals := step.get('intervals')):
        basis = f'自定义 {len(intervals)} 个区间'
    else:
        basis = {'count': '待补目标波段数', 'width_nm': '待补波段宽度（nm）', 'intervals': '待补自定义波段区间'}.get(mode, '待补波段聚合基准')
    reducer = '中位数' if step.get('reducer') == 'median' else '均值'
    output = f' → {count} 个波段' if count is not None else ''
    return f'波段聚合（{basis}，{reducer}{output}）'


def explicit_text(step):
    waves = step.get('wavelengths_nm') or []
    tol = step.get('tolerance_nm')
    values = '、'.join(map(str, waves)) + ' nm' if waves else '待补波长列表'
    return f'固定波段（{len(waves)} 个波段，容差 {number(1 if tol is None else tol)} nm）：{values}'


def pipeline(steps):
    names = {'l2':'L2 归一化','center':'中心化','standard_scale':'标准化','snv':'SNV',
             'absorbance':'吸光度变换','msc':'MSC 散射校正','continuum':'连续统去除'}
    derivatives = {0:'SG 平滑',1:'SG 一阶导',2:'SG 二阶导'}
    parts = []
    for step in steps:
        op = step['op']
        if op == 'savgol':
            parts.append(f"{derivatives[step['derivative']]} (W{step['window']}, {step['polyorder']}阶, Δ{number(step['delta_nm'])} nm)")
        elif op == 'band_select' and step.get('method') == 'explicit':
            parts.append(explicit_text(step))
        elif op == 'band_select':
            settings = [f'{key}={step[key]}' for key in ('top_k','threshold','n_components') if step.get(key) is not None]
            parts.append('特征波段选择 (' + ', '.join([step['method'].upper(), *settings]) + ')')
        elif op == 'band_aggregate':
            parts.append(band_aggregate_text(step))
        elif op == 'pca':
            parts.append(f"PCA ({step['n_components']} 分量)")
        else:
            parts.append(names.get(op,op))
    return ' → '.join(parts) or '无额外预处理'


def show_resampling(view, reviewed):
    from .inference_report import resampling_label
    value = resampling_label(reviewed.get('input_resampling', [None]))
    view['plan'] += f'\n输入重采样：{value}'
    if card := view.get('presentation'):
        card['groups'].append({'title':'输入波长对齐','fields':[{'label':'输入重采样','value':value}]})


def show_region_review(view, reviewed):
    images = reviewed.get('images') or {}
    regions = [images.get(path, {}).get('region') or {} for path in reviewed['files']]
    if not any(regions):
        return
    count = len(regions)
    overlaps = [r.get('training_overlap_pixels') for r in regions]
    unknown = overlaps.count(None)
    total = sum(n for n in overlaps if n is not None)
    note = f'已核验 {count - unknown}/{count} 幅'
    if total:
        note += f'，已核验部分与模型训练标注区存在 {total} 个像元重叠，请确认边界'
    elif not unknown:
        note += '，与模型训练标注区无像元重叠'
    elif unknown < count:
        note += '，已核验部分重叠 0 像元'
    if unknown:
        note += f'，{unknown} 幅未核验，无法确认整批是否与训练区隔离'
    fields = [{'label': '训练区重叠核验', 'value': note}]
    windows = [
        f"行 {r['row_start']}–{r['row_end']}，列 {r['col_start']}–{r['col_end']}"
        f"（输出 {r['shape'][0]} × {r['shape'][1]} / 原图 {r['full_shape'][0]} × {r['full_shape'][1]}）"
        if r else '窗口未核验' for r in regions]
    if len(set(windows)) == 1 and len(set(overlaps)) == 1:
        fields.append({'label': '实际推理窗口', 'value': windows[0]})
    else:
        for i, window in enumerate(windows[:12]):
            value = '未核验' if overlaps[i] is None else f'重叠 {overlaps[i]} 像元'
            fields.append({'label': f'第 {i + 1} 幅', 'value': f'{window} · {value}'})
        if count > 12:
            fields.append({'label': '窗口明细', 'value': f'仅列前 12 幅，核验统计覆盖全部 {count} 幅。'})
    view['plan'] += ''.join(f"\n{f['label']}：{f['value']}" for f in fields)
    if card := view.get('presentation'):
        card['groups'].append({'title': '子区域核验', 'fields': fields})


def format_region(value):
    if not value or value.get('mode') == 'full':
        return '整图'
    mode = value.get('mode')
    if mode == 'model_holdout':
        return '继承模型空间分界线，按留出侧矩形窗口推理，范围可能包含背景及跨线标注'
    if mode == 'split':
        axis = '纵向（按列）' if value.get('axis') == 'vertical' else '横向（按行）'
        side = ('左/上侧' if value.get('side') == 'before' else '右/下侧')
        pos = value.get('position')
        return f'{axis}分界 {pos:.1%} · {side}' if isinstance(pos, (int, float)) else f'{axis}分界 · {side}'
    if mode == 'box':
        return f"矩形框 行 {value.get('row_start')}–{value.get('row_end')}，列 {value.get('col_start')}–{value.get('col_end')}"
    return str(mode)


def display_groups(document, model, waiting=False):
    spec = document.get('input', {})
    groups = {}

    def field(group, label, values, key, show=str):
        if key in values:
            value = values[key]
            groups.setdefault(group, {})[label] = (value, show(value))

    field('模型与输入','归档模型',document,'model_id',
          lambda value:f"{model['name']} · {value[:8]}" if model else value[:8])
    field('模型与输入','预测目标',model,'goal')
    field('光谱处理','模型输入光谱',model,'spectrum_label')
    parameters = model.get('parameters') or {}
    if parameters.get('kind') in ('plsr','svr','rfr'):
        field('模型与输入','回归模型',parameters,'kind',str.upper)
    if parameters.get('kind') == 'cnn1d':
        field('模型与输入','模型类型',parameters,'kind',lambda _: f"1D-CNN · {parameters['epochs']} 轮")
    field('模型与输入','输入格式',spec,'kind',lambda value:{'npz':'NPZ / MAT 光谱','envi':'ENVI 原图','csv':'CSV 光谱表'}.get(value,value))
    if spec.get('table_ids'):
        field('模型与输入','输入源',spec,'table_ids',lambda ids:'、'.join(f'项目 CSV {identifier[:8]}' for identifier in ids))
    else:
        field('模型与输入','输入源',spec,'source_refs' if 'source_refs' in spec else 'path_refs','、'.join)
    common = {**model, **spec}
    if spec.get('kind') == 'envi':
        common['neighborhood'] = spec.get('neighborhood') or model.get('neighborhood', 1)
    if spec.get('kind') != 'csv':
        field('模型与输入','空间邻域',common,'neighborhood',lambda value:f'{value} × {value}')
    field('模型与输入','评价单位',common,'evaluation_unit',
          lambda value: (('标注区域（训练）→ 单像元染色（推理）' if common.get('neighborhood') == 1
                          else '标注区域（训练）→ 滑动平均染色（推理）')
                         if spec.get('kind') == 'envi' and value == 'region' and model.get('input_stage') == 'roi_images'
                         else EVALUATION_UNITS.get(value, value)))
    field('模型与输入','光谱字段',spec,'spectra_key')
    field('模型与输入','波长字段',spec,'wavelengths_key')
    field('模型与输入','输入阶段',spec,'input_stage',lambda value:
          '逐条使用已有光谱，不重复做空间平均' if spec.get('kind') == 'csv' else
          {'spectra':'未做空间均值的光谱','neighborhood_mean':'已完成邻域均值的光谱'}.get(value,value))
    field('模型与输入','排除规则引用',spec,'exclusions_ref')
    field('模型与输入','文件排除规则',spec,'exclusions',
          lambda value:f"前缀 {len(value.get('prefixes', []))} 项 · 关键词 {len(value.get('name_fragments', []))} 项 · 编码 {len(value.get('codes', {}))} 项" if value else '未启用')
    if spec.get('kind') == 'envi' and spec.get('region') and spec['region'].get('mode') != 'full':
        field('模型与输入', '推理区域', spec, 'region', format_region)
    field('光谱处理','输入波长单位',spec,'wavelength_unit',lambda value:'µm' if value=='um' else value)
    for key, label in (('mapping_window_nm','映射窗口'),('nearest_tolerance_nm','最近通道容差')):
        field('光谱处理',label,spec,key,lambda value:number(value)+' nm')
    waves = model.get('wavelengths_nm')
    if waves:
        field('光谱处理','模型目标波长',model,'wavelengths_nm',
              lambda value:f'{number(value[0])}–{number(value[-1])} nm · {len(value)} 个波段')
    if model.get('excluded_ranges_nm'):
        from .schema import exclusion_summary
        field('光谱处理','波段屏蔽',model,'excluded_ranges_nm',exclusion_summary)
    field('光谱处理','复用训练预处理',model,'preprocessing',pipeline)

    quality = spec.get('quality', {})
    for key, label in (('min_mean','最低均值'),('min_std','最低标准差'),('max_zero_fraction','零值比例上限'),('saturation','饱和上限')):
        field('质量筛选',label,quality,key,
              lambda value:'关闭' if value is None else number(value))
    if spec.get('kind') == 'envi':
        foreground = spec.get('foreground',{})
        mode = {'pending':'待选择','none':'已关闭','brightness_edges':'亮度与四边屏蔽'}
        field('前景筛选','前景规则',{'mode':'pending'} if waiting else foreground,'mode',lambda value:mode.get(value,value))
        field('前景筛选','亮度探测波段',foreground,'wavelengths_nm',
              lambda value:'、'.join(map(number,value))+' nm')
        for key, label in (('threshold','亮度阈值'),('edge_low','边缘亮度下限'),('edge_high','边缘亮度上限'),
                           ('edge_bad_fraction','边缘异常比例'),('edge_search_columns','每侧探查列数'),
                           ('top_min','顶部屏蔽行数'),('bottom_min','底部屏蔽行数'),
                           ('left_min','至少屏蔽左侧列数'),('right_min','至少屏蔽右侧列数')):
            field('前景筛选',label,foreground,key,number)
    return groups


def change_list(before, after):
    changes = []
    old = {key:pair for group in before.values() for key,pair in group.items()}
    new = {key:pair for group in after.values() for key,pair in group.items()}
    missing = (object(),'未设置')
    for label in dict.fromkeys((*new,*old)):
        left, right = old.get(label,missing), new.get(label,missing)
        if left[0] == right[0]:
            continue
        prior, revised = left[1], right[1]
        if prior == revised:
            if isinstance(left[0], (int,float)) and isinstance(right[0], (int,float)):
                prior, revised = str(left[0]), str(right[0])
            else:
                revised += '（参数明细已改）'
        changes.append({'label':label,'before':prior,'after':revised})
    return changes


def recall_review(score):
    """Only compare classes represented in the matched, labeled observations."""
    rows = score.get('per_class') or []
    if (not rows or any(type(row.get('support')) is not int or row['support'] < 0 for row in rows)
            or sum(row['support'] for row in rows) != score.get('n')):
        return ''
    measured = [row for row in rows if row['support']]
    if not measured or any(type(row.get('recall')) not in (int, float)
                           or not 0 <= row['recall'] <= 1 for row in measured):
        return ''
    weak = min(measured, key=lambda row: row['recall'])
    if weak['recall'] == 1:
        return ''
    correct = round(weak['support'] * weak['recall'])
    return (f"建议先核对{str(weak.get('name') or weak.get('label'))[:48]}，"
            f"实际 {weak['support']} 条，识别出 {correct} 条（召回率 {weak['recall']:.2%}）。")


def prediction_summary(result):
    """Local text from a checked archive. Counts refer to observations, never specimens."""
    import math
    files = result['files']
    n = sum(row['classified'] for row in files)
    excluded = sum(row['excluded'] for row in files)
    unit = '个像元' if result.get('kind') == 'envi' else '条光谱'
    line = f'共预测 {n} {unit}' + (f'，排除 {excluded} {unit}' if excluded else '') + '。'
    if result.get('task_type') == 'regression':
        dist = result.get('distribution') or {}
        if all(type(dist.get(k)) in (int, float) and math.isfinite(dist[k]) for k in ('min', 'max', 'mean')):
            line += f"预测范围 {dist['min']:.5g} 至 {dist['max']:.5g}，均值 {dist['mean']:.5g}{result.get('target_unit') or ''}。"
    else:
        classes = result.get('classes') or {}
        counts = {k: sum(row.get('counts', {}).get(k, 0) for row in files) for k in classes}
        if n and sum(counts.values()) == n and all(type(v) is int and v >= 0 for v in counts.values()):
            ordered = sorted(counts, key=counts.get, reverse=True)
            parts = [f"{str(classes[k])[:48]} {counts[k]}" for k in ordered[:5]]
            if len(ordered)>5:
                parts.append(f"其他类别合计 {sum(counts[k] for k in ordered[5:])}")
            line += '按预测类别统计，' + '、'.join(parts) + '。'
    score = result.get('metrics') or {}
    matched = score.get('n', 0)
    if type(matched) is int and 0 < matched <= n:
        if type(score.get('correct')) is int and 0 <= score['correct'] <= matched:
            line += f"与 {matched} 条已知标签对照，判对 {score['correct']} 条，准确率 {score['correct']/matched:.2%}。"
            if result.get('kind') == 'csv':
                line += recall_review(score)
        elif type(score.get('rmse')) in (int, float):
            line += f"对照 {matched} 条实测值，均方根误差 {score['rmse']:.4g}。"
        line += '仅供复核，不能据此判断新批次表现。'
    else:
        line += '没有匹配的真实值，无法评价精度。'
    return line
