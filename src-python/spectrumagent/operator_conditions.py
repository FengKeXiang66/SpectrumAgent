"""Advisory suitability of a single step, using explicit input facts only.

Unknown facts stay pending. This module never reads sources, fits estimators,
authorizes a resource, or substitutes for a route's actual validation.
"""
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError


class InputFacts(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    shape_kind: Literal['cube', 'spectral_table', 'feature_table', 'spectra_matrix'] | None = None
    stage: Literal['raw_dn', 'reflectance', 'preprocessed', 'unknown'] | None = None
    axis_kind: Literal['wavelength', 'component', 'feature', 'unknown'] | None = None
    axis_values: list[FiniteFloat] | None = Field(default=None, max_length=100000)
    table_axis_values: list[FiniteFloat] | None = Field(default=None, max_length=100000)
    table_feature_count: int | None = Field(default=None, ge=1)
    feature_count: int | None = Field(default=None, ge=1)
    sample_count: int | None = Field(default=None, ge=0)
    finite_sample_count: int | None = Field(default=None, ge=0)
    centered_rank: int | None = Field(default=None, ge=0)
    has_nan: bool | None = None
    has_inf: bool | None = None
    class_count: int | None = Field(default=None, ge=0)
    fit_scope: Literal['training_fold', 'training_partition', 'exploratory', 'supplied_matrix', 'none'] | None = None
    b01_applied: bool | None = None
    allow_reprocess: bool | None = None
    frozen_state: Literal['valid', 'absent', 'invalid'] | None = None


class CatalogQuery(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    adapter: str = Field(min_length=1, max_length=80)
    op: str = Field(min_length=1, max_length=80)
    version: int = Field(default=1, ge=1)
    params: dict = Field(default_factory=dict)
    context: InputFacts | None = None


def assess(adapter, op, model, params, context, semantics):
    failures, pending, parameter_failures, parameter_pending, conditions = [], [], [], [], []
    fit_failures, fit_pending = [], []
    facts = context if isinstance(context, InputFacts) else InputFacts.model_validate(context or {})
    model_params = {'op': op, **params} if 'op' in model.model_fields else params
    try:
        parsed = model.model_validate(model_params).model_dump()
    except ValidationError as error:
        parsed = params
        for issue in error.errors(include_input=False, include_url=False):
            field = '.'.join(map(str, issue['loc'])) or 'params'
            if issue['type'] == 'missing':
                parameter_pending.append('params.' + field)
            else:
                parameter_failures.append('params.' + field + ': ' + issue['msg'])
    def check(field, rule, predicate, *, fitting=False):
        conditions.append(dict(field=field, rule=rule))
        value = getattr(facts, field)
        if value is None:
            pending.append(field + ': ' + rule)
            if fitting: fit_pending.append(pending[-1])
        elif not predicate(value):
            failures.append(field + ': ' + rule)
            if fitting: fit_failures.append(failures[-1])
        return value
    def need(field, rule, *, fitting=False):
        return check(field, rule, lambda _: True, fitting=fitting)

    image = adapter in ('preprocess.image_run', 'preprocess.matrix', 'modeling.regression', 'modeling.classification')
    table = adapter.startswith('spectral_tables.')
    modeling = adapter in ('modeling.regression', 'modeling.classification', 'experiments.pipeline', 'spectral_tables.modeling')
    forms = ('cube', 'spectra_matrix') if adapter == 'preprocess.image_run' else ('spectral_table', 'feature_table', 'spectra_matrix')
    check('shape_kind', '输入形态为 ' + '/'.join(forms), lambda v: v in forms)
    check('sample_count', '当前步骤输入至少一条谱；拟合范围内计数', lambda v: v >= 1)
    bands = need('feature_count', '当前步骤输入列数（轴变化后重新评估）')
    if adapter == 'preprocess.image_run':
        check('b01_applied', '非 B01 步骤必须已完成一次 B01；B01 自身输入不得重复转换',
              lambda v: v == (op != 'reflectance'))
    if op == 'reflectance':
        pending.append('runtime: HDR 唯一分支判据、参考谱、分母及 guard 须读取真实输入核验')
    if modeling or not image:
        check('has_nan', '输入不得含 NaN，不自动填补', lambda v: not v)
        check('has_inf', '输入不得含正负无穷，不自动填补', lambda v: not v)
    else:
        conditions += [dict(field='has_nan', rule=semantics['missing_policy']),
                       dict(field='has_inf', rule=semantics['infinity_policy'])]
    conditions.append(dict(field='axis_kind', rule='未单独限制时可为 wavelength/component/feature/unknown；数值轴不自动赋予物理波长含义'))
    if modeling:
        check('fit_scope', '学习参数仅在 training_fold/training_partition 上拟合；exploratory 状态不能充当训练 calibration',
              lambda v: v in ('training_fold', 'training_partition'), fitting=True)
    if table:
        stage = need('stage', '使用表的显式数值阶段；不推断反射率')
        if stage == 'preprocessed':
            check('allow_reprocess', '已预处理表须显式确认再次处理', lambda v: v)
        if op == 'absorbance':
            check('stage', '吸光度变换仅接受声明 reflectance 的表', lambda v: v == 'reflectance')
    elif not image and op == 'absorbance':
        conditions.append(dict(field='stage', rule='实验未实施反射率阶段校验；调用者须确认 -log10 的物理意义'))
    else:
        conditions.append(dict(field='stage', rule='内核不按数值阶段拒绝；影像 run 由 B01 前置，建模从既有数据读取路径获得输入'))

    if parameter_failures:
        return dict(plan=(parameter_failures, parameter_pending),
                    input=(parameter_failures + failures, parameter_pending + pending),
                    replay=(parameter_failures + failures, parameter_pending + pending), conditions=conditions)
    # Shape-dependent checks use validated params. Missing params remain pending;
    # never infer a default where the real parameter model requires a value.
    if op.startswith('sg_') or op == 'savgol':
        if 'window' in parsed and bands is not None and (adapter == 'experiments.pipeline' or parsed.get('mode', 'interp') == 'interp') and parsed['window'] > bands:
            failures.append('window: 窗口不得超过当前输入列数')
        if adapter == 'experiments.pipeline':
            check('axis_kind', 'SG 方案需要物理波长轴，须在 PCA 和波段选择前', lambda v: v == 'wavelength')
            axis = need('axis_values', '等间隔 nm 轴须与 delta_nm 一致')
            if axis is not None and 'delta_nm' in parsed and (len(axis) < 2 or not np.allclose(np.diff(axis), parsed['delta_nm'], rtol=1e-8, atol=1e-10)):
                failures.append('axis_values: SG delta_nm 不匹配等间隔波长轴')
        elif table:
            # Match _steps exactly: it validates ORIGINAL table metadata,
            # whereas scipy sees the current step's matrix. Do not quietly
            # inherit ExperimentConfig's stronger order/axis restrictions.
            axis = need('table_axis_values', '表格入口核对原表波长；此字段不等于轴变化后的当前轴')
            original_bands = need('table_feature_count', '表格入口核对原表列数（所有边界模式）')
            if original_bands is not None and parsed.get('window', 0) > original_bands:
                failures.append('window: 超过表格入口的原表列数')
            if axis is not None and 'delta_nm' in parsed:
                diffs = np.diff(axis)
                if (not len(diffs) or not np.allclose(diffs, diffs[0], rtol=1e-8, atol=1e-10)
                        or not np.isclose(parsed['delta_nm'], diffs[0])):
                    failures.append('table_axis_values: 原表须等间隔且 delta_nm 匹配（沿用表格入口 isclose 容差）')
    if op in ('crop', 'resample'):
        if 'source' in parsed and bands is not None and len(parsed['source']) != bands:
            failures.append('source: 轴长度必须等于当前列数')
        if op == 'crop' and all(k in parsed for k in ('source', 'range')):
            lo, hi = parsed['range']
            if not any(lo <= v <= hi for v in parsed['source']):
                failures.append('range: 闭区间没有命中列')
        if adapter == 'modeling.regression':
            check('axis_kind', '严格回归 crop/resample 必须绑定当前物理波长，不能把组件编号当波长', lambda v: v == 'wavelength')
            axis = need('axis_values', 'source 必须与当前物理波长逐值相等')
            if axis is not None and 'source' in parsed and axis != parsed['source']:
                failures.append('source: 不等于当前物理波长轴')
        if op == 'resample' and modeling and all(k in parsed for k in ('source', 'target')):
            if parsed['target'][0] < parsed['source'][0] or parsed['target'][-1] > parsed['source'][-1]:
                failures.append('target: 外推产生 NaN，当前建模要求有限结果')
    if op in ('pca', 'mnf', 'ica'):
        samples = need('finite_sample_count', '有效拟合谱数；影像 PCA/MNF 排除非有限行', fitting=True)
        k = parsed.get('n_components')
        if samples is not None and samples < 2:
            failures.append('finite_sample_count: 降维至少两条有限谱')
            fit_failures.append(failures[-1])
        if k is not None:
            if bands is not None and k > bands:
                failures.append('n_components: 超过当前输入列数')
            maximum = None
            if adapter == 'modeling.regression' and samples is not None:
                maximum = min(bands, samples - 1) if bands is not None else samples - 1
            elif (not image or op == 'ica') and samples is not None:
                maximum = min(bands, samples) if bands is not None else samples
            if maximum is not None and k > maximum:
                failures.append('n_components: 超过当前 adapter 的特征/样本容量')
                fit_failures.append(failures[-1])
        if op == 'mnf':
            if bands is not None and bands < 2:
                failures.append('feature_count: MNF 至少两个波段')
            pending.append('runtime: MNF 噪声协方差须半正定（由实际执行检查）')
            fit_pending.append(pending[-1])
        if op == 'ica':
            pending.append('runtime: FastICA 数值可拟合性由执行器检查；收敛告警沿用既有行为')
            fit_pending.append(pending[-1])
    if op in ('msc', 'emsc'):
        if image:
            ref = parsed.get('reference')
            if ref is not None and bands is not None and len(ref) != bands:
                failures.append('reference: 参考谱长度必须等于当前列数')
            if ref is not None:
                t = np.linspace(0., 1., len(ref))
                order = parsed.get('polynomial_order', 2) if op == 'emsc' else 0
                # A dimension count suffices before allocating polynomial columns.
                if len(ref) < order + 2:
                    failures.append('reference: 散射校正设计矩阵秩不足')
                elif len(ref) * (order + 2) > 65536:
                    pending.append('runtime: 大参考设计矩阵的满秩条件由执行器检查，目录查询不分配该矩阵')
                elif np.linalg.matrix_rank(np.column_stack([ref, np.ones(len(ref)), *[t ** k for k in range(1, order+1)]])) < order + 2:
                    failures.append('reference: 散射校正设计矩阵秩不足')
        else:
            pending.append('runtime: 训练均值参考方差及每条谱斜率须超过 epsilon')
            # Reference variance is checked during fitting; frozen replay still
            # checks each new spectrum's slope in the real implementation.
    if op == 'band_aggregate':
        check('axis_kind', '波段聚合需要物理波长轴，须在 PCA 和波段选择前执行', lambda v: v == 'wavelength')
        axis = need('axis_values', '须提供当前物理波长以核对分箱')
        if axis is not None and not parameter_pending:
            from spectrumagent.experiments.schema import aggregate_bins

            try:
                aggregate_bins(axis, model.model_validate(model_params))
            except ValueError as error:
                failures.append('axis_values: ' + str(error))
    if op == 'band_select':
        if adapter == 'experiments.pipeline':
            check('axis_kind', '实验方案波段选择需要物理波长；PCA 后未开放', lambda v: v == 'wavelength')
        else:
            conditions.append(dict(field='axis_kind', rule='表格建模当前按输入列选择；未实施 ExperimentConfig 的 PCA 前物理波长顺序校验，不能把组件列称作物理波段'))
        k = parsed.get('top_k')
        if k is not None and bands is not None and k > bands:
            failures.append('top_k: 超过当前输入波段数')
        if parsed.get('method') == 'vip':
            check('class_count', 'VIP 需要当前训练子集标签且至少两类', lambda v: v >= 2, fitting=True)
            check('centered_rank', 'VIP 训练特征中心化秩至少为1', lambda v: v >= 1, fitting=True)
            check('sample_count', 'VIP 至少两条训练谱', lambda v: v >= 2, fitting=True)
            pending.append('runtime: VIP threshold/top_k 筛选后须至少两列')
            fit_pending.append(pending[-1])
        elif parsed.get('method') == 'spa':
            rank = need('centered_rank', 'SPA 需要足够多的中心化独立列', fitting=True)
            if k is not None and rank is not None and k > rank:
                failures.append('top_k: 超过中心化矩阵独立列数，SPA 无法选足')
                fit_failures.append(failures[-1])
    if op in ('snv', 'standardize', 'continuum', 'absorbance', 'l2'):
        pending.append('runtime: 零分母、epsilon 和输出有限性依算子参数由执行器核验')
    if facts.axis_values is not None and bands is not None and len(facts.axis_values) != bands:
        failures.append('axis_values: 当前轴长度不等于当前列数')
    replay_failures = [v for v in failures if v not in fit_failures]
    replay_pending = [v for v in pending if v not in fit_pending]
    if semantics['fit_required']:
        rule='重放须有与 adapter/version/params/列数匹配的完整冻结状态；不在当前输入上重拟合'
        conditions.append(dict(field='frozen_state',rule=rule))
        if facts.frozen_state is None:
            replay_pending.append('frozen_state: ' + rule)
        elif facts.frozen_state != 'valid':
            replay_failures.append('frozen_state: ' + rule)
    return dict(plan=(parameter_failures, parameter_pending),
                input=(parameter_failures + failures, parameter_pending + pending),
                replay=(parameter_failures + replay_failures, parameter_pending + replay_pending), conditions=conditions)
