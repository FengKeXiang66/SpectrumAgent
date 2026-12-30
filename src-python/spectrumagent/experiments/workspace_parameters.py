"""Shared workspace constraints. Inspect metadata only, never fit or sample."""
import json
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from pydantic import TypeAdapter, ValidationError

from spectrumagent.data import DataError
from spectrumagent.data.validation import location
from spectrumagent.operator_catalog import parameter_model
from spectrumagent.parameter_feedback import UNSET, Parameter, Issue, Recommendation, describe_field, issue_summary
from . import schema
from .band_selection import DEFAULT_TOLERANCE_NM, explicit_indices
from .conversation import draft_wavelengths, field_name

ADAPTER = 'experiments.pipeline'
MODELS = {'rf': schema.RandomForestConfig, 'svm': schema.SVMConfig, 'lda': schema.ShrinkageLDAConfig,
          'plsda': schema.PLSDAConfig, 'cnn1d': schema.CNN1DConfig}
SAMPLING = ('region_method', 'erosion_radius', 'neighborhood', 'sampling_stride',
            'non_overlapping', 'max_per_class', 'sampling_seed')
DEFAULTS = {key: schema.ImageInput.model_fields[key].default for key in SAMPLING
            if not schema.ImageInput.model_fields[key].is_required()}
LABELS = dict(n_estimators='树数', max_depth='最大深度', min_samples_leaf='叶节点最少样本',
              random_state='随机种子', class_weight='类别权重', kernel='核函数', C='惩罚系数',
              region_method='区域取谱', erosion_radius='腐蚀半径', sampling_stride='采样步长',
              non_overlapping='无重叠采样', max_per_class='训练每类上限', sampling_seed='采样种子',
              tolerance_nm='波长容差', mode='模式', solver='求解器', shrinkage='收缩系数')
RANK = '仅为输入特征数给出的理论上界，实际可行性还需核对训练样本数和训练秩'


@dataclass
class Report:
    fields: dict[str, Parameter] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    facts: dict[str, dict] = field(default_factory=dict)

    def add(self, path, code, reason, recommendation=None, *, action='correct_and_preview'):
        self.issues.append(Issue(path, code, reason, recommendation, action))

    def group(self, model, prefix, values, current, specified, *, candidate, keys=None):
        group = {}
        for key in keys or model.model_fields:
            if key in ('kind', 'op'):
                continue
            unit = 'nm' if key.endswith('_nm') else '像元' if key in (
                'erosion_radius', 'neighborhood', 'sampling_stride') else ''
            path = prefix + '.' + key
            p = describe_field(model, key, path, LABELS.get(key, field_name([key])), unit)
            if current is not None:
                p.current = current.get(key, p.default)
            if candidate:
                p.candidate = values.get(key, p.default)
            p.specified = specified.get(key, UNSET)
            if key in values:
                p.origin = 'configured'
            elif p.default is not UNSET:
                p.origin = 'default'
            self.fields[path] = group[key] = p
        return group

    def validate(self, model, prefix, values):
        try:
            return model.model_validate(values)
        except ValidationError as error:
            self.schema_errors(error, prefix)

    def schema_errors(self, error, prefix=''):
        # Normalize discriminated union paths without interpreting validator messages.
        for item in error.errors(include_input=False, include_context=False, include_url=False):
            loc = list(item['loc'])
            root = prefix
            if not root and loc:
                root = location([loc.pop(0)])
                if root == 'preprocessing' and loc and isinstance(loc[0], int):
                    root = f'preprocessing[{loc.pop(0)+1}]'
                    if loc and isinstance(loc[0], str):
                        loc.pop(0)
                elif root == 'model' and loc and loc[0] in MODELS:
                    loc.pop(0)
                elif root in ('train', 'test') and loc and loc[0] == 'roi_images':
                    loc.pop(0)
                    if not loc or loc[0] in SAMPLING:
                        root = 'extraction'
            if not root and self.issues:
                continue
            path = root or 'config'
            if loc:
                path += '.' + location(loc[:1])
            if any(i.field == path or not loc and i.field.startswith(path + '.') for i in self.issues):
                continue
            rule = item['type']
            reason = {'missing': '缺少必填值，请明确指定。',
                      'extra_forbidden': '当前模型或算子不支持此参数，请清空或切换类型。',
                      'literal_error': '请从支持的选项中选择。',
                      'value_error': '参数组合不满足执行条件，请核对依赖和互斥项。'}.get(
                          rule, '参数超出合法范围或类型不符。')
            p = self.fields.get(path)
            rec = None
            if p and p.value_type == 'integer' and p.constraints.available:
                c = p.constraints
                value = values_for_issue(p)
                if type(value) is int and c.parity is None:
                    if rule.startswith('greater_than') and c.minimum is not None:
                        rec = Recommendation((c.minimum + int(c.exclusive_min),), '按整数下界取最近值')
                    if rule.startswith('less_than') and c.maximum is not None:
                        rec = Recommendation((c.maximum - int(c.exclusive_max),), '按整数上界取最近值')
            self.add(path, 'schema_' + rule, reason, rec)

    def details(self):
        return [i.details(self.fields.get(i.field)) for i in self.issues]


def values_for_issue(p):
    return p.candidate if p.candidate is not UNSET else p.current


def _sg(report, step, axis, prefix, fields, excluded=()):
    w, p, d = (step.get(k) for k in ('window', 'polyorder', 'derivative'))
    window, poly, deriv, delta = (fields[k].constraints for k in ('window', 'polyorder', 'derivative', 'delta_nm'))
    window.parity, window.step = 'odd', 2
    window.requires = '大于多项式阶数，不能超过本步输入波段数'
    poly.requires = '不低于导数阶，严格小于窗口'
    deriv.requires = '不超过多项式阶数，平滑用 0'
    delta.requires = '严格递增的等距波长轴，可按本步间距补齐'
    if axis is None:
        for param in fields.values():
            param.constraints.available = False
        report.add(prefix + '.op', 'sg_axis_required', 'SG 需要物理波长轴，请放在 PCA 和选带前并核对前序聚合。')
        return
    gaps = schema.segment_steps(axis, excluded)
    facts = report.facts[prefix]
    facts.update(polyorder=p, derivative=d, window=w)
    if gaps.size:
        facts.update(min_gap_nm=float(gaps.min()), max_gap_nm=float(gaps.max()))
    if not gaps.size or gaps.min() <= 0 or not np.allclose(gaps, gaps[0], rtol=1e-8, atol=1e-10):
        for param in fields.values():
            param.constraints.available = False
        report.add(prefix + '.delta_nm', 'sg_nonuniform', '输入波长不等距或不足两个波段，请先设等距网格或调整前序聚合。')
        return
    spacing = float(gaps[0])
    fields['delta_nm'].derived = spacing
    if step.get('delta_nm') is None:
        fields['delta_nm'].origin = 'derived'
        step['delta_nm'] = spacing
    elif not np.allclose(gaps, step['delta_nm'], rtol=1e-8, atol=1e-10):
        report.add(prefix + '.delta_nm', 'sg_spacing', '指定间距与本步输入不符。',
                   Recommendation((spacing,), '本步波长轴的实际间距（nm）', 'rule'))
    shortest = int(min(np.diff(schema.segment_edges(axis, excluded))))
    upper = shortest - (shortest % 2 == 0)
    scope = f'最短连续区间 {shortest} 个波段' if excluded else f'本步输入 {len(axis)} 个波段'
    lower = max(1, (p if p is not None else max(0, d or 0)) + 1)
    lower += 1 - lower % 2
    window.minimum, window.maximum, window.exclusive_min = lower, upper, False
    poly.minimum = max(0, d or 0)
    poly.maximum = min(upper, w if w is not None else upper) - 1
    if p is not None:
        deriv.maximum = min(deriv.maximum, p)
    poly.available = poly.minimum <= poly.maximum
    deriv.available = deriv.maximum >= 0
    if lower > upper:
        window.available = False
        window.minimum = window.maximum = None
        report.add(prefix + '.polyorder', 'sg_no_window',
                   f'{scope}，最大奇数窗口 {upper}。请降低阶数或调整前序步骤。')
    elif w is None or w % 2 != 1 or not lower <= w <= upper:
        rec = None
        if w is not None and p is not None and p >= 0 and (d is None or 0 <= d <= min(2, p)):
            target = max(lower, min(upper, w))
            choices = (target,) if target % 2 else (target - 1, target + 1)
            rec = Recommendation(choices, '按与指定窗口的距离并列取最近合法奇数。较大窗口覆盖更多相邻波段'
                                 if len(choices) == 2 else '按与指定窗口的距离取最近合法奇数')
        report.add(prefix + '.window', 'sg_window_required' if w is None else 'sg_window',
                   f'{scope}，窗口须为 {lower}–{upper} 的奇数且大于阶数。', rec)
    if p is None or p < 0 or w is not None and p >= w:
        report.add(prefix + '.polyorder', 'sg_polyorder', '多项式阶数须为非负整数且严格小于窗口。')
    if d is None or d < 0 or d > deriv.maximum:
        report.add(prefix + '.derivative', 'sg_derivative', '请指定不高于多项式阶数的合法导数阶。')


def _bands(report, step, prefix, fields, width, physical, after_pca):
    method = step.get('method')
    report.facts[prefix]['method'] = method
    if physical is not None:
        report.facts[prefix].update(first_nm=float(physical[0]), last_nm=float(physical[-1]))
    for key, modes in [('wavelengths_nm', ('explicit',)), ('tolerance_nm', ('explicit',)),
                       ('top_k', ('spa', 'vip')), ('threshold', ('vip',)), ('n_components', ('vip',))]:
        c = fields[key].constraints
        c.requires = '仅用于 ' + '、'.join(modes)
        c.available = not after_pca and (not method or method in modes)
        if method and method not in modes and step.get(key) is not None:
            report.add(fields[key].field, 'band_method_conflict', '该参数与当前选带方法互斥，请清空。')
    fields['method'].constraints.requires = '选带放在 SG 和聚合之后、PCA 之前'
    fields['wavelengths_nm'].constraints.requires += '，须为正数、互异且映射至不同通道'
    if method == 'explicit' and step.get('tolerance_nm') is None:
        fields['tolerance_nm'].derived = DEFAULT_TOLERANCE_NM
        fields['tolerance_nm'].origin = 'derived'
    fields['tolerance_nm'].constraints.requires += f'，省略时按 {DEFAULT_TOLERANCE_NM:g} nm 匹配最近通道'
    top = fields['top_k']
    top.constraints.maximum = width
    top.constraints.requires += '，SPA 必填，VIP 至少指定 top_k 或 threshold，先筛阈值再截取'
    if width is not None:
        fields['wavelengths_nm'].constraints.max_items = min(width, fields['wavelengths_nm'].constraints.max_items)
    if after_pca:
        report.add(prefix + '.method', 'band_after_pca', 'PCA 后无物理波段，请将选带移到 PCA 前。')
    if method == 'explicit':
        fields['wavelengths_nm'].required = True
        waves = step.get('wavelengths_nm')
        if not waves or min(waves) <= 0 or np.any(np.diff(sorted(waves)) <= 1e-9):
            report.add(prefix + '.wavelengths_nm', 'band_wavelengths', '请提供至少两个互异的正波长（nm）。')
        if physical is None:
            report.add(prefix + '.wavelengths_nm', 'band_axis_unknown', '前序筛选后波长未知，请先做固定选带。')
    if method in ('vip', 'spa'):
        top.required = method == 'spa' or step.get('threshold') is None
        if top.required and step.get('top_k') is None:
            report.add(top.field, 'band_count_required', '缺少保留数量。')
        if width is not None and step.get('top_k') is not None and step['top_k'] > width:
            report.add(top.field, 'band_capacity', f'本步至多有 {width} 个输入波段。',
                       Recommendation((width,), '按输入维数取上界')
                       if width >= 2 and not report.facts[prefix]['upper_bound_only'] else None)


def _pipeline(report, document, original, params, candidate):
    waves = draft_wavelengths(document)
    source = document.get('axis') or {}
    unit = (document.get('train') or {}).get('wavelength_unit')
    mismatch = source.get('kind') == 'saved_native' and (not unit or source.get('declared_unit') not in (None, unit))
    if (source.get('train_only') or mismatch or waves is None or len(waves) < 2
            or not np.isfinite(waves).all() or not (np.diff(waves) > 0).all()):
        report.add('axis', 'axis_required', '请先确认原图波长单位和共同的递增目标波长轴。', action='check_draft')
        axis = physical = width = None
    else:
        axis = physical = np.asarray(waves, dtype=float)
        width = len(axis)
    after_pca = uncertain = False
    previous = original.get('preprocessing', [])
    for index, step in enumerate(document.get('preprocessing', [])):
        op = step['op']
        prefix = f'preprocessing[{index+1}]'
        report.facts[prefix] = dict(op=op, step=index+1, input_features=width, upper_bound_only=uncertain,
                                    physical_axis=physical is not None, adapter=ADAPTER)
        if uncertain:
            report.facts[prefix]['limitation'] = '前序阈值筛选尚未拟合，输入维数仅为上界'
        model = parameter_model(ADAPTER, op)
        positions = params.get('original_steps', [])
        number = positions[index] if index < len(positions) else index + 1
        current = previous[number-1] if number and number <= len(previous) and previous[number-1]['op'] == op else None
        if current is not None:
            report.facts[prefix]['original_step'] = number
        edits = params.get('specified', {}).get('preprocessing', [])
        fields = report.group(model, prefix, step, current, edits[index] if index < len(edits) else {},
                              candidate=candidate)
        if op == 'savgol':
            _sg(report, step, axis, prefix, fields, document.get('excluded_ranges_nm', ()))
        elif op == 'pca':
            c = fields['n_components'].constraints
            c.maximum, c.requires = width, RANK
            if width is not None and step.get('n_components') is not None and step['n_components'] > width:
                report.add(prefix + '.n_components', 'pca_capacity', f'主成分数不能超过本步输入维数上界 {width}。',
                           Recommendation((width,), RANK, 'rule') if not uncertain else None)
        elif op == 'band_select':
            _bands(report, step, prefix, fields, width, physical, after_pca)
        elif op == 'band_aggregate':
            fields['target_bands'].constraints.maximum = width - 1 if width is not None else None
            if axis is None:
                report.add(prefix + '.op', 'aggregate_axis', '聚合需要物理波长轴，请放在 PCA 和选带前。')
        parsed = report.validate(model, prefix, step)
        if op == 'band_aggregate':
            if axis is not None and parsed:
                try:
                    _, centers = schema.aggregate_bins(axis, parsed)
                    axis = physical = np.asarray(centers)
                    width = len(centers)
                    continue
                except ValueError as error:
                    report.add(prefix, 'aggregate_bins', str(error))
            width = axis = physical = None
        elif op == 'pca':
            after_pca = True
            physical = axis = None
            width = parsed.n_components if parsed and width is not None and parsed.n_components <= width else None
        elif op == 'band_select':
            axis = None
            if not parsed or after_pca:
                width = physical = None
            elif parsed.method == 'explicit':
                if physical is not None:
                    try:
                        physical = physical[explicit_indices(width, parsed, physical)]
                    except DataError as error:
                        report.add(prefix + '.wavelengths_nm', error.code, error.payload.detail)
                        physical = None
                width = len(physical) if physical is not None else None
            else:
                physical = None
                uncertain |= parsed.threshold is not None
                if parsed.top_k is not None and width is not None:
                    width = min(parsed.top_k, width)
    return width, uncertain


def _sampling(report, document, original, changes, candidate):
    train = document.get('train') or {}
    test = document.get('test') or {}
    fields = report.group(schema.ImageInput, 'extraction', train, original.get('train'), changes,
                          keys=SAMPLING, candidate=candidate)
    region = train.get('region_method')
    centers = any(m.get('centers_ref') for side in (train, test) for m in side.get('members', []))
    stride = train.get('sampling_stride', DEFAULTS['sampling_stride'])
    size = train.get('neighborhood')
    non_overlap = train.get('non_overlapping', False)
    report.facts['extraction'] = dict(region_method=region, explicit_centers=centers, neighborhood=size,
                                      sampling_stride=stride, non_overlapping=non_overlap,
                                      sides='两侧共用取谱与采样规则，每类上限和种子仅用于训练侧')
    fields['region_method'].constraints.excludes = '区域取谱每区域一条谱，邻域和步长须为1，与中心清单、无重叠、像元上限及指定种子互斥。null 恢复像元'
    fields['erosion_radius'].constraints.requires = '仅 eroded_mean 可设置'
    fields['neighborhood'].constraints.parity = 'odd'
    fields['sampling_stride'].constraints.excludes = '区域、显式中心或无重叠模式仅允许1'
    fields['non_overlapping'].constraints.requires = '像元邻域大于1，步长为1，无显式中心'
    fields['max_per_class'].constraints.requires = '仅训练侧像元采样，null 清空上限'
    fields['sampling_seed'].constraints.requires = '仅训练侧像元采样'
    if region != 'eroded_mean':
        fields['erosion_radius'].constraints.available = False
        if changes.get('erosion_radius') is not None:
            report.add('extraction.erosion_radius', 'erosion_mode', '请切换到腐蚀均值或清空半径。')
    if region:
        fields['neighborhood'].constraints.maximum = 1
        for key in ('max_per_class', 'sampling_seed'):
            fields[key].constraints.available = False
            if (train if key == 'max_per_class' else changes).get(key) is not None:
                report.add('extraction.' + key, 'region_pixel_conflict', '请清空此像元抽样设置或恢复像元取谱。')
        if size != 1 or centers:
            report.add('extraction.region_method', 'region_centers', '区域取谱须单像元邻域且无显式中心。')
    if region or centers or non_overlap:
        fields['sampling_stride'].constraints.maximum = 1
        if stride != 1:
            report.add('extraction.sampling_stride', 'stride_conflict', '请将步长设为 1 或调整取谱与采样方式。')
    if region or centers or stride != 1 or not size or size <= 1:
        fields['non_overlapping'].constraints.choices = (False,)
        if non_overlap or changes.get('non_overlapping'):
            report.add('extraction.non_overlapping', 'overlap_conflict', '请关闭无重叠采样或调整邻域和步长。')
    if size is not None and size % 2 != 1:
        report.add('extraction.neighborhood', 'neighborhood_odd', '邻域须为正奇数。')
    shared = set(SAMPLING) - {'sampling_seed', 'max_per_class'}
    if test and any(train.get(k, DEFAULTS.get(k)) != test.get(k, DEFAULTS.get(k)) for k in shared):
        report.add('extraction', 'sampling_mismatch', '训练与测试必须共用取谱与采样设置。')
    # Validate the original typed fields without constructing image members.
    for key in SAMPLING:
        if key not in train and key in DEFAULTS:
            continue
        try:
            sampling_adapter(key).validate_python(train.get(key), strict=True)
        except ValidationError as error:
            report.schema_errors(error, 'extraction.' + key)


@lru_cache(maxsize=len(SAMPLING))
def sampling_adapter(key):
    return TypeAdapter(schema.ImageInput.model_fields[key].rebuild_annotation())


def inspect(document, original, params, *, candidate=True):
    """May fill derived SG spacing only on the caller's private document."""
    report = Report()
    specified = params.get('specified', {})
    width, uncertain = _pipeline(report, document, original, params, candidate)
    model = {'kind': 'plsda', **(document.get('model') or {})}
    kind = model['kind']
    report.facts['model'] = dict(model=kind, input_features=width, upper_bound_only=uncertain)
    if kind in MODELS:
        current = original.get('model') or {}
        fields = report.group(MODELS[kind], 'model', model,
                              current if current.get('kind', 'plsda') == kind else None,
                              specified.get('model', {}), candidate=candidate)
        if kind == 'svm':
            fields['gamma'].constraints.requires = '仅 rbf 生效，scale、auto 或正数。linear 忽略 gamma'
            fields['gamma'].constraints.available = model.get('kernel') != 'linear'
            if model.get('kernel') == 'linear' and fields['gamma'].specified not in (UNSET, None):
                report.add('model.gamma', 'svm_inactive_gamma', '线性核不使用 gamma，请清空此设置或选择 rbf。')
            fields['kernel'].constraints.requires = '切换到 SVM 必须指定 kernel 和正数 C'
            report.facts['model']['kernel'] = model.get('kernel')
        if kind == 'plsda':
            c = fields['n_components'].constraints
            c.maximum, c.requires = width, RANK
            if width is not None and (model.get('n_components') or 0) > width:
                report.add('model.n_components', 'pls_capacity', f'潜变量数不能超过处理后特征数上界 {width}。')
        report.validate(MODELS[kind], 'model', model)
    else:
        report.add('model.kind', 'task_model', '工作台分类可选 ' + '、'.join(MODELS) + '。')
    _sampling(report, document, original, params.get('extraction', {}), candidate)
    return report


def describe(document, original, params, query):
    """Select one group, optionally just one field, before projecting to scalar tool results."""
    prefix = query.topic
    index = None
    hypothetical = False
    if prefix == 'preprocessing':
        steps = document.setdefault('preprocessing', [])
        index = query.step
        if not index:
            matches = [i for i, item in enumerate(steps, 1) if item['op'] == query.op]
            if len(matches) > 1:
                return dict(outcome='needs_input', issue_code='ambiguous_step', next_action='choose_step',
                            detail='请指定步骤序号。', steps='、'.join(map(str, matches[:16])), retryable=False)
            if not matches:
                hypothetical = True
                steps.append(dict(op=query.op))
            index = matches[0] if matches else len(steps)
        if index > len(steps) or query.op and steps[index-1]['op'] != query.op:
            raise DataError('EXPERIMENT_STEP_NOT_FOUND', '请核对当前步骤。', reason_code='step_index_out_of_range')
        prefix = f'preprocessing[{index}]'
    elif prefix == 'model' and query.model and (document.get('model') or {}).get('kind', 'plsda') != query.model:
        hypothetical = True
        document['model'] = dict(kind=query.model)
        params = {**params, 'specified': {}}
    report = inspect(document, original, params, candidate=query.target == 'candidate' and not hypothetical)
    fields = {k.split('.')[-1]: p for k, p in report.fields.items() if k.startswith(prefix + '.')}
    if query.field and query.field not in fields:
        return dict(outcome='needs_input', issue_code='unknown_parameter', next_action='choose_field',
                    detail='当前对象不支持该参数。', supported='、'.join(fields), retryable=False)
    facts = report.facts[prefix]
    result = dict(outcome='observed', topic=query.topic, task_type='classification',
                  scope='假设切换或末尾追加' if hypothetical else '当前配置',
                  basis='执行参数模型和本步输入，仅核对合法性，未拟合或比较效果。省略沿用，显式 null 清空或恢复默认。',
                  **facts)
    if query.field:
        result.update(fields[query.field].scalars())
    else:
        result['current_values'] = json.dumps({key: item.current for key, item in fields.items()
                                               if type(item.current) in (int, float, str, bool)}, allow_nan=False)
        for key, item in fields.items():
            result['param_' + key] = item.describe()[:500]
    relevant = [i for i in report.details() if i['field'] == prefix or i['field'].startswith(prefix + '.')]
    if query.field:
        relevant.sort(key=lambda item: item['field'] != prefix + '.' + query.field)
    result.update(issue_summary(relevant))
    if query.topic != 'extraction':
        upstream = [i for i in report.issues if i.field == 'axis' or i.field.startswith('preprocessing[')
                    and not i.field.startswith(prefix + '.') and i.field != prefix
                    and (index is None or int(i.field.split('[')[1].split(']')[0]) < index)]
        if upstream:
            result.update(upstream_issue=upstream[0].reason, upstream_field=upstream[0].field)
    return result
