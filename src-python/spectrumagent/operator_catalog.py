"""Read-only operator discovery. Descriptions confer no execution authority.

Identity is adapter/version specific. Existing image identities are the PR 1
identities, including the standardize method discriminator. Never serialize this
catalog into historical reports, fitted states, or transform fingerprints.
"""
from dataclasses import dataclass
from importlib import import_module

from .agent.open_access import OPEN_ACCESS


@dataclass(frozen=True)
class Kernel:
    op: str
    canonical: str
    model: str
    implementation: str


# This is also the builtin registry's registration source, not a shadow list.
IMAGE_KERNELS = (
    Kernel('reflectance', 'reflectance', 'ReflectanceParams', 'reflectance.reflectance'),
    Kernel('sg_smooth', 'savgol_smooth', 'SmoothParams', 'savgol.smooth'),
    Kernel('sg_derivative', 'savgol_derivative', 'DerivativeParams', 'savgol.derivative'),
    Kernel('snv', 'snv', 'SnvParams', 'scatter.snv'),
    Kernel('msc', 'msc', 'MscParams', 'scatter.msc'),
    Kernel('emsc', 'emsc', 'EmscParams', 'scatter.emsc'),
    Kernel('standardize', '', 'StandardParams', 'standardize.standardize'),
    Kernel('crop', 'wavelength_crop', 'CropParams', 'crop.crop'),
    Kernel('resample', 'wavelength_resample', 'ResampleParams', 'resample.resample'),
    Kernel('pca', 'pca', 'PcaParams', 'pca.pca'),
    Kernel('mnf', 'mnf', 'MnfParams', 'mnf.mnf'),
    Kernel('ica', 'ica', 'IcaParams', 'ica.ica'),
    Kernel('continuum', 'continuum_removal', 'ContinuumParams', 'continuum.continuum'),
)
STANDARD_IDENTITIES = {'standard': 'standard_scale', 'minmax': 'minmax_scale',
                       'area': 'area_normalize', 'vector': 'vector_normalize'}
# Preserve legacy discovery order. These are publication policies, not kernels.
IMAGE_UI = ('snv', 'sg_smooth', 'sg_derivative', 'standardize', 'crop',
            'resample', 'pca', 'mnf', 'ica', 'continuum')
LEGACY_AI = ('snv', 'sg_smooth', 'sg_derivative', 'standardize')
CLASSIFICATION_EDITOR = ('savgol', 'snv', 'l2', 'center', 'standard_scale', 'pca')
TABLE_STANDALONE = ('snv', 'l2', 'savgol', 'absorbance', 'continuum')
STRICT_TRAINING = frozenset(IMAGE_UI)
EXPERIMENT_KERNELS = (
    Kernel('savgol', '', 'SG', 'SpectralPipeline._step'),
    Kernel('l2', 'vector_normalize', 'L2', 'SpectralPipeline._step'),
    Kernel('center', 'mean_center', 'Center', 'SpectralPipeline._step'),
    Kernel('standard_scale', 'standard_scale', 'Standard', 'SpectralPipeline._step'),
    Kernel('snv', 'snv', 'SNV', 'SpectralPipeline._step'),
    Kernel('pca', 'pca', 'PCA', 'SpectralPipeline._step'),
    Kernel('absorbance', 'absorbance', 'Absorbance', 'SpectralPipeline._step'),
    Kernel('msc', 'msc', 'MSC', 'SpectralPipeline._step'),
    Kernel('continuum', 'continuum_removal', 'Continuum', 'SpectralPipeline._step'),
    Kernel('band_select', '', 'BandSelect', 'select_bands'),
    Kernel('band_aggregate', 'band_aggregate', 'BandAggregate', 'SpectralPipeline._step'),
)
IMAGE_ADAPTERS = ('preprocess.image_run', 'preprocess.matrix',
                  'modeling.regression', 'modeling.classification')
EXPERIMENT_ADAPTERS = ('experiments.pipeline', 'spectral_tables.preprocess', 'spectral_tables.modeling')
ADAPTERS = IMAGE_ADAPTERS + EXPERIMENT_ADAPTERS + ('extraction.image','csv.preprocess')
CAPABILITIES = ('execute', 'plan', 'save_full_result', 'replay', 'modeling')


def ai_operators():
    return IMAGE_UI if OPEN_ACCESS else LEGACY_AI


def image_bindings():
    schema = import_module('spectrumagent.preprocess.schema')
    for kernel in IMAGE_KERNELS:
        module, name = kernel.implementation.split('.')
        impl = getattr(import_module('spectrumagent.preprocess.operators.' + module), name)
        yield kernel.op, 1, getattr(schema, kernel.model), impl


def _kernel(adapter, op):
    if op == 'band_aggregate' and adapter != 'experiments.pipeline':
        return None
    kernels = IMAGE_KERNELS if adapter in IMAGE_ADAPTERS else EXPERIMENT_KERNELS if adapter in EXPERIMENT_ADAPTERS else ()
    return next((row for row in kernels if row.op == op), None)


def identity(op, version, params=None, *, adapter='preprocess.image_run'):
    """Exact identities; absent selector/version is never replaced with latest."""
    if adapter=='csv.preprocess':
        from spectrumagent.csv_preprocessing.engine import identity as csv_identity
        from spectrumagent.csv_preprocessing.models import MODELS
        if op not in MODELS or type(version) is not int or version!=1 or op=='savgol' and (type((params or {}).get('derivative')) is not int or params['derivative'] not in (0,1,2)):raise KeyError((op,version))
        return csv_identity(op,params)
    if adapter=='extraction.image':
        from spectrumagent.extraction.kernel import identity as extraction_identity, versions
        if type(version) is not int or version not in versions(op):raise KeyError((adapter,op,version))
        return extraction_identity(op,str(version)).model_dump()
    kernel = _kernel(adapter, op)
    if kernel is None or type(version) is not int or version != 1:
        raise KeyError((adapter, op, version))
    params = params or {}
    canonical = kernel.canonical
    if adapter in IMAGE_ADAPTERS and op == 'standardize':
        canonical = STANDARD_IDENTITIES[params.get('method')]
    elif adapter in EXPERIMENT_ADAPTERS and op == 'savgol':
        derivative = params.get('derivative')
        if type(derivative) is not int or derivative not in (0, 1, 2):
            raise KeyError('derivative')
        canonical = 'savgol_smooth' if derivative == 0 else 'savgol_derivative'
    elif adapter in EXPERIMENT_ADAPTERS and op == 'band_select':
        canonical = {'vip': 'vip_select', 'spa': 'spa_select', 'explicit': 'explicit_select'}[params.get('method')]
    return dict(canonical_id='spectral.' + canonical, adapter=adapter + '.' + op,
                implementation_version=str(version))


def _variants(adapter, op):
    if adapter in IMAGE_ADAPTERS and op == 'standardize':
        return [dict(method=method) for method in STANDARD_IDENTITIES]
    if adapter in EXPERIMENT_ADAPTERS and op == 'savgol':
        return [dict(derivative=d) for d in (0, 1, 2)]
    if adapter in EXPERIMENT_ADAPTERS and op == 'band_select':
        return [dict(method=m) for m in (('vip', 'spa', 'explicit') if adapter == 'experiments.pipeline' else ('vip', 'spa'))]
    return [{}]


def parameter_model(adapter, op):
    if adapter=='csv.preprocess':
        from spectrumagent.csv_preprocessing.models import REQUEST_MODELS
        return REQUEST_MODELS[op]
    if adapter=='extraction.image':
        from spectrumagent.contracts import schema_v3 as model
        return {'specified_pixels':model.SpecifiedParams,'region_center':model.CenterParams,'stride':model.StrideParams,
            'region_mean':model.MeanParams,'region_median':model.MedianParams,'patch_mean':model.PatchParams,'region_cluster':model.ClusterParams,'eroded_mean':model.ErodedParams}[op]
    kernel = _kernel(adapter, op)
    if kernel is None:
        raise KeyError((adapter, op))
    module = 'preprocess.schema' if adapter in IMAGE_ADAPTERS else 'experiments.schema'
    return getattr(import_module('spectrumagent.' + module), kernel.model)


def _policy(adapter, op):
    """Availability of existing routes. Conditional suitability is separate."""
    availability = dict.fromkeys(CAPABILITIES, True)
    reasons = {}
    def close(capability, reason):
        availability[capability] = False
        reasons[capability] = reason
    if adapter == 'preprocess.image_run':
        close('modeling', 'image_run 为探索性像素处理；当前训练须使用 modeling.* adapter，不能把探索性拟合状态当作训练折 calibration')
        if op == 'reflectance':
            close('plan', 'B01 由 run 自动前置；配方禁止重复 reflectance')
            close('modeling', '建模入口使用已读为反射率的数据，不再次应用 B01')
        if op in ('msc', 'emsc'):
            close('replay', 'ReportReplay 尚未开放 MSC/EMSC 冻结重放（EXPORT_OPERATOR_NOT_REPLAYABLE）')
            close('save_full_result', reasons['replay'])
            close('modeling', '严格回归未开放显式参考谱；分类适用性须查询 modeling.classification adapter')
    elif adapter == 'preprocess.matrix':
        close('save_full_result', '纯矩阵内核只返回内存结果，没有完整结果发布入口')
        close('replay', 'registry.run 会重新拟合；冻结重放须使用 ReportReplay 或建模 calibration adapter')
        close('modeling', '纯矩阵内核没有训练划分；建模须选择对应的训练 adapter')
    elif adapter in ('modeling.regression', 'modeling.classification'):
        close('save_full_result', '保存模型、calibration 和评价结果；没有完整变换矩阵导出入口')
        if op == 'reflectance' or adapter == 'modeling.regression' and op not in STRICT_TRAINING:
            for cap in ('execute', 'plan', 'replay', 'modeling'):
                close(cap, '当前训练路径未开放此算子；严格回归只接受训练白名单，B01 不属于训练配方')
    elif adapter == 'experiments.pipeline':
        close('save_full_result', '归档保存输入矩阵、预测、曲线和拟合模型；未保存完整变换矩阵')
    elif adapter == 'spectral_tables.preprocess':
        close('modeling', '独立预处理在全表上执行；建模须使用 spectral_tables.modeling 按训练集拟合')
        close('replay', '保存新表及参数历史，没有持久化的冻结 pipeline 重放入口')
        if op not in TABLE_STANDALONE:
            for cap in ('execute', 'plan', 'save_full_result'):
                close(cap, '独立表格预处理未开放跨样本拟合；请放入现有表格建模方案')
    elif adapter == 'spectral_tables.modeling':
        close('save_full_result', '保存训练模型及预测；没有完整变换矩阵导出入口')
    if adapter.startswith('spectral_tables.'):
        for capability in CAPABILITIES:
            close(capability, 'CSV_PRIMARY_ADAPTER_PENDING：CSV 权威链路仅开放保存和读取，计算适配等待 N04b/N05；历史 NPZ 只读')
    return availability, reasons


def _semantics(adapter, op, variant):
    image = adapter in IMAGE_ADAPTERS
    fitted = (op in ('pca', 'mnf', 'ica') or op == 'standardize' and variant.get('method') in ('standard', 'minmax')) if image else op in ('center', 'standard_scale', 'pca', 'msc', 'band_select')
    scope = ('selected_labeled_pixels_or_unlabeled_fallback_excluding_uncertain' if adapter == 'preprocess.image_run'
             else 'supplied_matrix' if adapter == 'preprocess.matrix'
             else 'training_fold_or_training_partition') if fitted else 'per_spectrum_or_fixed_parameters'
    detail = {
        'reflectance': '唯一 HDR 判据：white+dark/reference、scale_factor/scale、float 且全有限 [0,1]/passthrough；多命中拒绝；guard clip/keep/error；run 禁止重复 B01',
        'snv': '逐行均值/标准差；ddof=0；zero_std=zeros/nan/error' if image else '逐行均值/标准差；ddof 默认 1，可为 0/1；std<=1e-12 拒绝',
        'sg_smooth': 'scipy savgol_filter；deriv=0，delta=1，沿 band_index；interp 的非有限边缘传播 NaN',
        'sg_derivative': 'scipy savgol_filter；order=1/2，delta=1，自变量 band_index，数学导数为输入量/band_index^order；旧 report.meta.unit=band_index 不改写；不要求 order<=polyorder',
        'savgol': 'scipy savgol_filter；derivative=0/1/2，delta_nm 显式正数；数学导数为输入量/nm^derivative；方案要求等步长物理波长匹配且在 PCA/波段选择前',
        'standardize': 'standard=逐列 mean/std(ddof=0)；minmax=逐列 min/max；area=逐行 trapezoid(dx=1)；vector=逐行 L2；zero_std=zeros/nan/error',
        'l2': '逐行 L2；范数<=epsilon 时分母为1，不等同影像 vector 的零分母策略',
        'center': 'sklearn StandardScaler(with_std=False)，仅在训练集拟合逐列均值',
        'standard_scale': 'sklearn StandardScaler(with_std=True)，训练集逐列 mean/std(ddof=0)，常数列 scale=1',
        'crop': '显式递增 source，闭区间筛列，不学习、不排序 VIP、不做 SPA；内核可接受数值组件轴，受控编辑及严格回归须绑定当前物理波长',
        'resample': '显式递增 source/target；linear 或 CubicSpline；不外推（越界 NaN）；FWHM 是 median(diff(axis)) 代理值',
        'pca': '两遍 centered covariance(ddof=1)+numpy.linalg.eigh，最大绝对载荷符号固定' if image else 'sklearn PCA(svd_solver=full)，训练集中心化和 SVD，不等同影像 eigh 实现',
        'mnf': '邻波段差分协方差，三对角噪声重建，eigh+pinv sqrt；噪声非半正定拒绝',
        'ica': 'sklearn FastICA 库默认参数；random_state 默认0；冻结 mean/loadings；非 PCA 方差口径',
        'msc': '显式有限 reference 的逐谱最小二乘；不估计全体均值参考谱；满列秩要求；NaN 行输出 NaN' if image else '训练集均值参考谱冻结；epsilon 检查参考方差与斜率；不使用影像显式 reference 参数',
        'emsc': '显式 reference + 1 + t^1..order，t=linspace(0,1,bands)，polynomial_order 默认2；设计矩阵须满列秩',
        'continuum': 'band_index 上 upper hull/端点直线；convex_hull/linear；零包络或非有限行变 NaN' if image else 'band_index 上 upper hull/端点直线；convex_hull/endpoints；abs(baseline)<=epsilon 或非有限结果拒绝',
        'absorbance': '-log10；clip 默认true、epsilon默认1e-6；表格须声明 reflectance，实验输入语义由调用者负责',
        'band_aggregate': '按目标数等分连续波段、按固定宽度分箱或按显式区间选取；逐谱取均值或中位数，冻结索引和原波长均值作为中心',
        'band_select': 'VIP：分类训练标签至少两类，回归直接拟合有限连续目标，PLS VIP 稳定降序筛 threshold/top_k 后至少2列；SPA：中心化矩阵薄 QR、多起点逐次投影，要求足够独立列；冻结升序索引，保持物理波长',
    }[op]
    if adapter == 'preprocess.image_run' and op == 'standardize' and variant.get('method') == 'standard':
        detail += '；run 分块使用 sum/squares 计算 sqrt(max(E[x²]-E[x]²,0)) 并对精确常数列置零；不替换为纯矩阵 std 算法'
    if adapter.startswith('spectral_tables.') and op == 'savgol':
        detail = 'scipy savgol_filter，显式 delta_nm；表格入口仅核对原表波长等间隔和 isclose(delta_nm,首间隔)，未实施实验方案的逐步轴/顺序校验；PCA 后不会自动恢复物理波长意义'
    if op in ('sg_derivative', 'savgol'):
        detail += '。等距轴上，一阶导消除常量偏移，线性漂移变为常量。二阶导可消除理想线性基线（阶数充分，边缘受延拓方式影响）。'
    if op == 'snv':
        detail += '。逐条光谱校正偏移和尺度差异，不能保证去除波长相关漂移。'
    if adapter == 'experiments.pipeline' and op == 'band_select':
        detail += '；explicit：固定选择 2–256 个物理波长，按最近通道匹配，默认容差 1 nm，禁止重复映射'
    if adapter == 'spectral_tables.modeling' and op == 'band_select':
        detail += '；表格建模未限制 PCA 前顺序，当前选择的是输入矩阵列，组件列不具物理波长含义'
    if op == 'standardize' and variant.get('method') is None:
        fitted, scope = None, 'conditional_on_method'
    if op == 'band_aggregate':
        fitted, scope = True, 'input_wavelength_axis'
    return dict(fit_required=fitted, fit_scope=scope, mathematics=detail,
                output_axis='component' if op in ('pca', 'mnf', 'ica') else ('selected_physical_bands' if adapter == 'experiments.pipeline' else 'selected_input_columns') if op == 'band_select' else 'aggregated_physical_bands' if op == 'band_aggregate' else 'explicit_source_or_target' if op in ('crop', 'resample') else 'preserve',
                missing_policy=('finite_rows_fit_nonfinite_rows_to_nan' if op in ('pca', 'mnf', 'ica') else 'operator_specific_propagation_no_imputation') if image else 'finite_input_and_output_required',
                infinity_policy='no_imputation; follow kernel and guard; nonfinite fitted state cannot be exported' if image else 'reject',
                b01='automatic_once_from_raw_DN' if adapter == 'preprocess.image_run' else 'not_automatically_applied')


def describe(adapter, op, params=None, *, version=1, context=None):
    """Metadata-only query; context is advisory facts, never source authority."""
    if adapter=='csv.preprocess':
        from spectrumagent.csv_preprocessing.engine import describe as csv_description
        from spectrumagent.csv_preprocessing.models import MODELS
        if op in MODELS and type(version) is int and version==1:return csv_description(op,params,version,context)
    if adapter=='extraction.image':
        from spectrumagent.extraction.kernel import METHODS, versions
        if op in METHODS and type(version) is int and version in versions(op):return extraction_description(op,version)
    from .operator_conditions import assess
    kernel = _kernel(adapter, op)
    if kernel is None or type(version) is not int or version != 1:
        return dict(op=op, version=version, implemented=False, identity=None,
                    capabilities={cap: dict(available=False, applicable=False,
                        reasons=['该 adapter/op/version 没有已登记的执行实现'], pending=[]) for cap in CAPABILITIES})
    params = dict(params or {})
    model = parameter_model(adapter, op)
    variants = _variants(adapter, op)
    identities = [dict(selector=v, **identity(op, version, v, adapter=adapter)) for v in variants]
    try:
        selected = identity(op, version, params, adapter=adapter)
    except KeyError:
        selected = None
    available, reasons = _policy(adapter, op)
    semantics = _semantics(adapter, op, params)
    assessment = assess(adapter, op, model, params, context, semantics)
    caps = {}
    for cap in CAPABILITIES:
        assessment_key = ('plan' if cap == 'plan' else 'replay' if cap == 'replay' or
                          cap == 'save_full_result' and adapter == 'preprocess.image_run' else 'input')
        failures, pending = assessment[assessment_key]
        if not available[cap]:
            caps[cap] = dict(available=False, applicable=False, reasons=[reasons[cap]], pending=[])
        else:
            caps[cap] = dict(available=True, applicable=False if failures else None if pending else True,
                             reasons=failures, pending=pending)
    image = adapter in IMAGE_ADAPTERS
    execution_entries = {
        'preprocess.image_run': 'spectrumagent.preprocess.run.RunEngine.run',
        'preprocess.matrix': 'spectrumagent.preprocess.registry.OperatorRegistry.run',
        'modeling.regression': 'spectrumagent.preprocess.fitted.fit (modeling.regression)',
        'modeling.classification': 'spectrumagent.modeling.classification.fit_transform',
        'experiments.pipeline': 'spectrumagent.experiments.service.ExperimentModel.fit',
        'spectral_tables.preprocess': 'spectrumagent.spectral_tables.SpectralTables.preprocess',
        'spectral_tables.modeling': 'spectrumagent.spectral_tables.SpectralTables.train',
    }
    replay_entry = ('spectrumagent.preprocess.export.ReportReplay' if adapter == 'preprocess.image_run' else
                    'spectrumagent.preprocess.fitted.transform' if adapter.startswith('modeling.') else
                    'spectrumagent.experiments.pipeline.SpectralPipeline.transform' if adapter in ('experiments.pipeline','spectral_tables.modeling') else None)
    return dict(op=op, version=version, implemented=True, identity=selected, identities=identities,
        adapter=adapter + '.' + op, implementation_version='1',
        version_source='registered_operator_version' if image else 'catalog_adapter_revision_1; historical configs remain schema_version=1 without injected identity',
        entrypoint=('spectrumagent.preprocess.operators.' + kernel.implementation if image else
                    'spectrumagent.experiments.' + ('band_selection.select_bands' if op == 'band_select' else 'pipeline.SpectralPipeline._step')),
        execution_entry=execution_entries[adapter], replay_entry=replay_entry,
        path_requirements=('表格建模入口另要求总样本>=8、训练>=3、测试>=2、目标及样品独立性/分组确认；不由目录授权' if adapter == 'spectral_tables.modeling' else
                           '服务端继续检查资源归属、作用域、已保存输入、划分和实际数值；目录不替代执行校验'),
        parameter_model=model.__module__ + '.' + model.__name__, params_schema=model.model_json_schema(),
        publication=dict(recipe_editor=adapter == 'preprocess.image_run' and op in IMAGE_UI,
                         agent=adapter == 'preprocess.image_run' and op in ai_operators() or adapter == 'experiments.pipeline',
                         classification_editor=adapter == 'experiments.pipeline' and op in CLASSIFICATION_EDITOR),
        input_conditions=assessment['conditions'], semantics=semantics, capabilities=caps)


def catalog(adapter=None):
    """Include unopened bindings so implementation presence is not publication."""
    result = []
    for path in ADAPTERS if adapter is None else (adapter,):
        if path=='csv.preprocess':
            from spectrumagent.csv_preprocessing.models import MODELS
            for op in MODELS:
                for variant in ([dict(derivative=d) for d in (0,1,2)] if op=='savgol' else [{}]):
                    result.append(dict(**describe(path,op,variant),selector=variant))
            continue
        if path=='extraction.image':
            from spectrumagent.extraction.kernel import METHODS, versions
            result.extend(describe(path,m,version=versions(m)[-1]) for m in METHODS)
            continue
        kernels = IMAGE_KERNELS if path in IMAGE_ADAPTERS else EXPERIMENT_KERNELS if path in EXPERIMENT_ADAPTERS else ()
        for kernel in kernels:
            if _kernel(path, kernel.op) is None:
                continue
            for variant in _variants(path, kernel.op):
                row = describe(path, kernel.op, variant)
                row['selector'] = variant
                result.append(row)
    return result


def extraction_description(method,version=1):
    selected=identity(method,version,adapter='extraction.image');model=parameter_model('extraction.image',method)
    caps={name:dict(available=name in ('execute','plan','save_full_result'),applicable=None if name in ('execute','plan','save_full_result') else False,
        reasons=[] if name in ('execute','plan','save_full_result') else ['EXTRACTION_NOT_A_FITTED_TRANSFORM'],
        pending=['FIXED_SAVED_ANNOTATION_RAW_SOURCE_AND_PARAMETERS'] if name in ('execute','plan','save_full_result') else []) for name in CAPABILITIES}
    return dict(op=method,version=version,implemented=True,identity=selected,identities=[dict(selector={},**selected)],adapter='extraction.image.'+method,
        implementation_version=str(version),version_source=f'N03 registered extraction.image version {version}',selector={},
        entrypoint='spectrumagent.extraction.kernel.compute',execution_entry='spectrumagent.extraction.service.ExtractionService.execute',replay_entry=None,
        parameter_model=model.__module__+'.'+model.__name__,params_schema=model.model_json_schema(),
        publication=dict(recipe_editor=False,agent=False,classification_editor=False),
        path_requirements='固定已保存JSON及原影像；N02字段、真实输入和用户动作经N07a；CsvStore发布；目录不授权。',
        input_conditions=[],semantics=dict(mathematics=('每个区域选取完整块最多的网格起点，同数优先靠近中心。块不重叠，每块取均值。'
            if method=='patch_mean' and version==2 else '最终有效区域原值提取，奇数完整块不重叠。区域聚类仅对分配副本归一化，代表谱保持原量纲。全局网格不保证配准，腐蚀不证明纯度。'),fit_required=False),capabilities=caps)


def editor_operators(kind):
    path, surface = ('experiments.pipeline', 'classification_editor') if kind == 'classification' else ('preprocess.image_run', 'recipe_editor')
    order = CLASSIFICATION_EDITOR if kind == 'classification' else IMAGE_UI
    return [describe(path, op) for op in order if describe(path, op)['publication'][surface]]
