"""Bounded validation diagnostics; never serialize inputs or exception context."""
import json
import math
import re

from .errors import DataError


# A rejected split needs review of data use or membership, not a model-selected replacement.
CORRECTABLE = frozenset({'TOOL_ARGS_INVALID', 'EXPERIMENT_CONFIG_INVALID',
                         'EXPERIMENT_SAMPLING_INVALID', 'EXPERIMENT_STEP_NOT_FOUND',
                         'SPLIT_MEMBERS_FIXED', 'SPLIT_EXTRACTION_CONFLICT'})
PARAMETER_ERRORS = frozenset({'TOOL_ARGS_INVALID', 'INVALID_OPERATOR_PARAMS'})
BAND_REUSE_ERRORS = {
    'BAND_REUSE_AXIS_REQUIRED': '该体检没有物理波长轴，不能把特征编号当作波长。',
    'BAND_REUSE_FROZEN_REQUIRED': '该实验没有保存冻结入选波段，请选择有入选记录的实验。',
    'BAND_REUSE_DRAFT_REQUIRED': '当前会话还没有活跃训练方案，请先建立训练方案再复用差异波段。',
}
REGRESSION_PLAN_ERRORS = {
    'REGRESSION_PLAN_CONFLICT': '回归方案已变化或正在执行，请刷新后核对当前修订',
    'REGRESSION_PLAN_INCOMPLETE': '回归方案参数尚未补齐，请填写表单或明确选择参数模板',
    'REGRESSION_INPUT_NOT_CURRENT': '样品的标注或配方已变化，请完成当前预处理后重新审阅',
    'REGRESSION_TARGETS_MISSING': '所选样品尚未全部填写连续量，请补齐测量值；未自动排除样品',
    'REGRESSION_OPERATOR_UNSUPPORTED': '配方含当前严格回归不支持的算子或版本，请调整配方',
    'REGRESSION_INPUT_CHANGED': '数据、标注、配方或测量值已变化，请重新审阅回归方案',
    'REGRESSION_REVIEW_REQUIRED': '请先审阅当前回归方案，再确认训练；不会自动重试',
}
INPUT_ERRORS = PARAMETER_ERRORS | {'RECIPE_DRAFT_REVISION_CONFLICT','RECIPE_CONFIRMATION_STALE','RECIPE_DELETED','SOURCE_CHANGED','QUERY_SNAPSHOT_EXPIRED','QUERY_PAGE_REFERENCE_REQUIRED','QUERY_SCOPE_MISMATCH','PREPROCESS_REFERENCES_REQUIRED','PREPROCESS_RETRY_SCOPE_MISMATCH','RUN_NOT_FOUND'}
INPUT_ERRORS |= REGRESSION_PLAN_ERRORS.keys()
SAMPLE_EVALUATION_ERRORS = {
    'EXPERIMENT_EVALUATION_INVALID': '请核对实物定义、ENVI输入及完整分组表；训练未启动',
    'SAMPLE_EVALUATION_INVALID': '实物定义或完整分组表不合法，请核对表单',
    'SAMPLE_EVALUATION_UNAVAILABLE': '缺少可对应的原图来源、真值或预测；不能从NPZ批次分组猜测实物身份',
    'SAMPLE_EVALUATION_CONFLICT': '实物定义已变化，请刷新后核对当前修订',
    'SAMPLE_EVALUATION_STALE': '保存的预测或来源记录变化，请重新核对',
}
INPUT_ERRORS |= SAMPLE_EVALUATION_ERRORS.keys()
_RULES = {
    'int_type': ('integer', '需要整数；不要传字符串或小数'),
    'float_type': ('number', '需要数值'),
    'bool_type': ('boolean', '需要布尔值'),
    'string_type': ('string', '需要字符串'),
    'string_pattern_mismatch': ('declared string format', '字符串格式不符合字段声明；请使用真实引用，不要传占位文本'),
    'list_type': ('array', '需要列表'),
    'dict_type': ('object', '需要对象'),
    'missing': ('required', '请补充必填字段'),
    'extra_forbidden': ('declared fields', '请移除未声明字段'),
    'greater_than': ('greater than minimum', '数值必须大于声明的下限'),
    'greater_than_equal': ('at least minimum', '数值不得小于声明的下限'),
    'less_than_equal': ('at most maximum', '数值不得大于声明的上限'),
    'literal_error': ('declared enum', '请选择声明的枚举值'),
    'union_tag_invalid': ('declared discriminator', '请使用字段声明的类型或算子'),
    'union_tag_not_found': ('required discriminator', '请补充声明的类型或算子标识'),
    'json_invalid': ('JSON', '请提供合法 JSON'),
}
GRID_ERROR = '波长网格须递增，步长须大于 0，起止波长之差须为步长的 1 至 9999 倍整数。'
_MESSAGES = {
    GRID_ERROR: ('aligned_grid', 'aligned grid', GRID_ERROR),
    '明细列表、查询范围、上次范围引用须三选一': (
        'one_scope', 'cube_ids | scope | selection_ref', '只传一种原始范围引用，不能改选其他范围'),
    '请核对目录或筛选值': ('directory', 'directory | directory_ref', '只传目录名或原目录引用之一'),
    '仅波长匹配可设容差': ('constraint', 'wavelength', '仅按波长查询可指定 nm 容差'),
    '当前波段不接受数值': ('constraint', 'current', '当前波段请省略 value'),
    '波长必须为正': ('constraint', 'positive', '波长须为正数，请核对 nm 或 μm'),
    '索引从 0 起，序号和有效位置从 1 起': ('constraint', 'integer', '原始索引从 0 起，序号和有效位置从 1 起'),
    '生成上下档时仅传基准': ('constraint', 'one baseline', '上下档由服务端生成，仅传一个基准方案'),
    '查看已有结果只传 inspect': ('constraint', 'inspect', '查看已有方案不能同时改变参数'),
    '仅 threshold 支持 null': ('constraint', 'null', '仅阈值允许显式 null，保持其他项请省略字段'),
    '筛选条件只适用于参考区域': ('constraint', 'references', '仅参考区域查询可传 show、category 和 grouping'),
    '进度和结果摘要没有页码': ('constraint', 'paged topic', '进度和结果摘要请省略 page'),
    '类别只接受名称': ('constraint', 'category name', '请指定类别名称，省略路径和内部引用'),
    'window 必须为奇数': ('odd_window', 'odd integer', 'window 必须为奇数；请选择正奇数窗口'),
    'polyorder 必须严格小于 window': ('polynomial_window', 'polyorder < window', '请使 polyorder 严格小于 window'),
    'interp 窗口不得超过输入 bands': ('input_bands', 'window <= input bands', 'interp 窗口不得超过该步骤输入的有效波段数；请缩小 window'),
    '边缘亮度上下界或探测波长不合法': ('foreground_bounds', 'ordered bounds and unique bands', '边缘亮度下限须小于上限，探测波长不得重复'),
    '这些字段属于 input 对象，请放入 input 内，不要放在工具顶层': (
        'nested_input', 'input object', '这些字段属于 input 对象，请放入 input 内，不要放在工具顶层'),
    '空间分界线字段属于 spatial 对象，请放入 experiments.workspace_split 的 spatial 内': (
        'nested_spatial', 'spatial object', '空间分界线字段属于 spatial 对象，请放入 experiments.workspace_split 的 spatial 内'),
    '空间分界线预览请改用 experiments.workspace_split(spatial=...)，不要使用 workspace_split_preview': (
        'wrong_spatial_tool', 'experiments.workspace_split', '空间分界线预览请改用 experiments.workspace_split(spatial=...)，不要使用 workspace_split_preview'),
}
_BOUNDS = {'greater_than': ('gt', '>'), 'greater_than_equal': ('ge', '>='),
           'less_than': ('lt', '<'), 'less_than_equal': ('le', '<=')}
_PRIVATE = re.compile(r'(?i)[a-z]:[\\/]|[\\/]{2}|(?:^|\s)/\S|sk-[\w-]{8,}|bearer\s|api[_-]?key\s*[:=]')


def location(parts, allowed_fields=()):
    if isinstance(parts, str):
        parts = parts.split('.')
    if not isinstance(parts, (list, tuple)):
        return 'field'
    def segment(part):
        value = ''.join(c for c in str(part) if c.isprintable())
        return 'field' if _PRIVATE.search(value) else value[:64] or 'field'
    return '.'.join(map(segment, parts)) or 'arguments'


def _declared(schema, path):
    """Walk the inline adapter schema, including Pydantic's union tag in loc."""
    if not isinstance(schema, dict):
        return set()
    if not path:
        names = set(schema.get('properties', {}))
        for key in ('anyOf', 'oneOf', 'allOf'):
            for branch in schema.get(key, []):
                names.update(_declared(branch, ()))
        return names
    head, *tail = path
    names = set()
    for key in ('anyOf', 'oneOf', 'allOf'):
        for branch in schema.get(key, []):
            tag = any(v.get('const') == head for v in branch.get('properties', {}).values())
            names.update(_declared(branch, tail if tag else path))
    child = schema.get('items') if isinstance(head, int) else schema.get('properties', {}).get(head)
    return names | _declared(child, tail)


def _controlled(raw, ctx):
    # Only literal messages from application validators, never f-strings,
    # exception representations, arbitrary supplied text or path fragments.
    exc = ctx.get('error')
    tb = exc.__traceback__ if isinstance(exc, ValueError) else None
    if not tb or not re.search('[\u4e00-\u9fff]', raw) or _PRIVATE.search(raw):
        return False
    while tb.tb_next:
        tb = tb.tb_next
    frame = tb.tb_frame
    return (frame.f_globals.get('__name__', '').startswith('spectrumagent.')
            and raw in frame.f_code.co_consts)


def field_errors(error, allowed_fields=(), *, schema=None):
    result = []
    try:
        items = error.errors(include_url=False)
    except TypeError:
        items = error.errors()
    for item in items[:8]:
        rule = item['type']
        ctx = item.get('ctx') or {}
        path = item['loc']
        expected, message = _RULES.get(rule, ('declared constraint', '请按字段声明修正参数'))
        raw = item['msg'].removeprefix('Value error, ')
        extra = {}
        if raw == 'SG要求奇数窗口，derivative <= polyorder < window' and isinstance(item.get('input'), dict):
            params = item['input']
            window = params.get('window', 5)
            field = 'window' if type(window) is int and window % 2 == 0 else 'polyorder'
            path = (*path, field)
            rule, expected = 'sg_window', 'odd window, derivative <= polyorder < window'
            message = 'SG 窗口须为奇数，导数阶数不能超过多项式阶数，且多项式阶数须小于窗口。'
            if type(params.get(field)) is int:
                extra['actual'] = params[field]
        elif raw in _MESSAGES:
            rule, expected, message = _MESSAGES[raw]
            if rule == 'aligned_grid' and path == ('axis', 'grid'):
                path = ('axis',)
        elif rule == 'extra_forbidden':
            names = _declared(schema, path[:-1]) or (allowed_fields if len(path) == 1 else ())
            if names:
                expected = json.dumps(sorted(names), ensure_ascii=False)
            message = '存在未声明字段 ' + location(path[-1:]) + '，请移除。'
        elif rule in ('literal_error', 'union_tag_invalid'):
            choices = re.findall(r"'([\w.-]{1,64})'", ctx.get('expected') or ctx.get('expected_tags', ''))
            if choices:
                expected = json.dumps(choices, ensure_ascii=False)
        elif rule in _BOUNDS:
            key, symbol = _BOUNDS[rule]
            bound, actual = ctx.get(key), item.get('input')
            if type(bound) in (float, int):
                expected = f'{symbol} {bound}'
                message = f'数值必须满足 {expected}'
                if type(actual) is int or type(actual) is float and math.isfinite(actual):
                    extra['actual'] = actual
                    message += f'，本次为 {actual}'
        elif rule == 'value_error' and _controlled(raw, ctx):
            message = raw[:200]
        elif rule not in _RULES:
            rule = 'constraint'
        result.append(dict(field=location(path), rule=rule, expected=expected, message=message, **extra))
    return result


def validation_error(code, error, allowed_fields=(), *, schema=None):
    failure = DataError(code, '参数不合法，请按字段说明修正',
                        fields=field_errors(error, allowed_fields, schema=schema))
    # A serialized context (e.g. from an old run) cannot self-declare its messages trusted.
    failure.validated_fields = True
    return failure


# Only these structured constraints may be rebuilt across the journal and model boundary.
STUDY_FAMILIES = {
    'components_min': ('plsda', 'plsr'), 'components_max': ('plsda', 'plsr'),
    'svm_kernels': ('svm', 'svr'), 'svm_c': ('svm', 'svr'),
    'svr_epsilon': ('svr',), 'svr_max_iter': ('svr',),
    'rf_n_estimators': ('rf', 'rfr'), 'rf_max_depths': ('rf', 'rfr'),
    'cnn_epochs': ('cnn1d',), 'cnn_learning_rates': ('cnn1d',),
}


def configuration_issue(code, context):
    if code == 'EXPERIMENT_AXIS_INVALID':
        if context.get('field') == 'axis':
            return dict(field='axis', detail=GRID_ERROR)
        if context.get('field') == 'excluded_ranges_nm':
            return dict(field='excluded_ranges_nm', detail='屏蔽区间须有效、命中递增波长轴，并至少保留 2 个波段。')
    if code == 'INFERENCE_STAGE_MISMATCH':
        m, k = context.get('fixed_window'), context.get('requested_window')
        if all(type(n) is int and 0 < n <= 10**15 for n in (m, k)) and m != k:
            return dict(fixed_window=m, requested_window=k,
                        detail=f'该模型按 {m}×{m} 像元邻域训练，推理空间邻域须与训练一致（固定为 {m}×{m}），'
                               f'不可改为 {k}×{k}；仅按区域取谱训练的模型支持在 ENVI 推理时调整空间平滑窗口。')
    if code == 'STUDY_PREPARE_INVALID':
        key, kind = context.get('study_parameter'), context.get('required_model')
        if isinstance(key, str) and kind in STUDY_FAMILIES.get(key, ()):
            return dict(study_parameter=key, required_model=kind,
                        detail=f'参数 {key} 未对应当前候选模型，请在 model_kinds 中加入 {kind}。')
        if key == 'sg_windows':
            return dict(study_parameter=key, detail='SG 窗口必须为至少 3 的奇数，且不超过最短连续波段区间。')
    return {}


CSV_SCOPE_LIMIT = '表格行数或来源记录过大。请按完整来源分批采样，再核对测试分组。'


def safe_error(error):
    """Only curated diagnostics cross the tool boundary, as bounded scalars."""
    result = {'error': error.code}
    terminal = {
        'REQUEST_INTERRUPTED': ('cancelled', 'stop', '请求已中止，请核对已完成项。'),
        'AGENT_BUDGET_EXCEEDED': ('budget_exceeded', 'stop', '调用预算已用尽。'),
        'WRITE_RESULT_UNKNOWN': ('unknown', 'reconcile', '请按原请求号核对执行记录，禁止重复提交。'),
        'TASK_TARGET_REQUIRED': ('needs_input', 'clarify_scope', '请选定唯一目标范围。'),
        'AUTO_COMPLEX': ('needs_input', 'preview_failed', '连通域过多或轮廓过于破碎，仅可预览失败图片的新参数。'),
    }
    if error.code in terminal:
        outcome, action, detail = terminal[error.code]
        return dict(result, retryable=False, outcome=outcome, next_action=action, detail=detail)
    recovery = {
        'WORKSPACE_PLAN_REFERENCE_REQUIRED': ('check_plan', '请先核对当前候选的短引用，未改用正式草稿。'),
        'WORKSPACE_PLAN_EXPIRED': ('preview_again', '候选已过期或与当前会话、来源或版本不符，请重新预览。'),
        'EXPERIMENT_STEP_NOT_FOUND': ('check_step', '请按方案中从 1 开始的步骤序号核对算子。'),
        'EXPERIMENT_INPUT_CHANGED': ('check_sources', '来源或标注已变化或缺少版本信息，请重新核对工作台来源。'),
        'EXPERIMENT_DRAFT_CONFLICT': ('read_revision', '修订或绑定已变化，请先核对最新草稿。'),
        'SESSION_SCOPE_MISMATCH': ('check_scope', '当前会话没有此操作权限，请核对项目和会话。'),
        'EXPERIMENT_BUSY': ('wait', '训练或寻优正在运行，请等待任务结束。'),
        'EXPERIMENT_DRAFT_REQUIRED': ('check_draft', '请先核对当前会话的活动训练草稿。'),
        'CSV_PREVIEW_SCOPE': ('check_sources', CSV_SCOPE_LIMIT if error.payload.detail == CSV_SCOPE_LIMIT
                              else '无法核实表格来源或测试集隔离情况，请检查原表和分组。'),
        'CSV_SPLIT_OVERLAP': ('check_split', '训练与测试数据有重叠，请按完整来源重新分组。'),
        'CSV_SNAPSHOT_CHANGED': ('check_sources', '原表已变化，请从当前表重新建方案。'),
        'MANAGED_HOLDOUT': ('check_split', '这份数据已有留出记录，请使用原划分或其他未使用的数据。'),
        'INVALID_SPLIT': ('check_split', '划分无效或无法覆盖所需类别，请核对测试比例、组号及各类可用分组。'),
    }
    if error.code in recovery:
        action, detail = recovery[error.code]
        result.update(outcome='blocked', next_action=action, retryable=False, detail=detail)
    if issue := configuration_issue(error.code, error.payload.context):
        return {**result, **issue}
    if error.code == 'INVALID_SPLIT':
        # Project only audited categories, never local class names, paths or raw diagnostics.
        reasons = {
            'sealed': ('test_numbers', '图片或关联组已登记或已消费独立测试，不能用于训练、寻优或开发验证。'),
            'shared_objects': ('test_numbers', '训练和测试包含相同的已声明实物，请按完整关联组重新划分。'),
            'not_independent': ('test_usage', '数据独立性未验证，请核对留出组的来源、分组和使用记录。'),
            'downgrade': ('test_usage', '原方案为独立测试，请明确改为开发验证或另选未参与开发的测试图片。'),
            'invalid_fraction': ('test_fraction', '测试比例须在 0 和 1 之间，且不能同时指定独立测试表。'),
        }
        reason = error.payload.context.get('split_reason')
        if reason is None and error.payload.detail.startswith('测试比例应在'):
            reason = 'invalid_fraction'
        if isinstance(reason, str) and reason in reasons:
            field, detail = reasons[reason]
            return dict(result, split_reason=reason, field=field, expected=detail, detail=detail)
        # Older image conflicts supply only a local message. Retain the ordinal alone.
        ordinal = re.match(r'图片 ([1-9][0-9]{0,5}) 冲突(?:[，。]|$)', error.payload.detail)
        if ordinal:
            return dict(result, detail=f'图片 {ordinal[1]} 冲突，请核对本地输入源。')
        return result
    if error.code in CORRECTABLE:
        result.update(outcome='invalid_arguments', next_action='fix_arguments_and_retry', retryable=True)
    if error.code in {'OPERATION_NOT_AUTHORIZED', 'SESSION_REFERENCE_INVALID', 'SESSION_RESULT_SCOPE_MISMATCH',
                      'INFERENCE_DRAFT_READ_ONLY', 'EXPERIMENT_TOOL_PROTOCOL', 'INFERENCE_DRAFT_CONFLICT'}:
        detail = {
            'OPERATION_NOT_AUTHORIZED': '当前请求没有此操作权限，请用户确认。',
            'SESSION_REFERENCE_INVALID': '引用已失效或不在当前会话，请重新选择。',
            'SESSION_RESULT_SCOPE_MISMATCH': '结果不属于当前会话，不可使用。',
            'INFERENCE_DRAFT_READ_ONLY': '推理方案只读，请先由用户确认重新开始。',
            'INFERENCE_DRAFT_CONFLICT': '推理修订已变化，请重新核对版本。',
            'EXPERIMENT_TOOL_PROTOCOL': '当前工具组合不可用，请核对可用操作。',
        }[error.code]
        result.update(outcome='blocked', retryable=False, next_action='check_scope', detail=detail)
    if error.code == 'TOOL_ARGS_INVALID' and (error.payload.detail in (
            '模型不得提供服务端操作身份或授权上下文', '当前调用超出已绑定的来源或操作范围，请核对本轮可用引用。')
            or error.payload.detail.startswith(('输入引用不属于当前来源', 'model_id 需要本项目', 'input.table_ids 需要本项目',
                                              '本轮只允许', '本轮仅可', '工具参数只接受本机引用'))):
        return dict(error=error.code, retryable=False, outcome='blocked', next_action='check_scope',
                    detail='当前调用超出已绑定的来源或操作范围，请核对本轮可用引用。')
    if error.payload.context.get('workspace_sample_error') is True:
        return {**result, 'detail': '请核对原图、已保存标注和取谱条件。', 'workspace_sample_error': True}
    if error.code in {'INFERENCE_INPUT_INVALID', 'EXPERIMENT_SOURCE_INVALID'}:
        prefix = 'I' if error.code == 'INFERENCE_INPUT_INVALID' else 'S'
        refs = error.payload.context.get('available_refs', '')
        if not isinstance(refs, str):
            refs = ''
        refs = '、'.join(ref for ref in refs.split('、')[:12] if re.fullmatch(prefix + r'[1-9][0-9]{0,8}', ref))
        result.update(outcome='blocked', retryable=False, next_action='check_sources',
                      detail=f'输入源引用不存在或不可读，请核对已绑定的 {prefix} 编号。')
        if refs:
            result['available_refs'] = refs
        return result
    if error.code == 'CNN1D_RUNTIME_UNAVAILABLE':
        from spectrumagent.experiments.cnn1d import RUNTIME_UNAVAILABLE
        return {**result, 'detail': RUNTIME_UNAVAILABLE}
    if error.code == 'EXPERIMENT_CONFIG_INVALID':
        # Translate known domain constraints without echoing arbitrary exception text.
        for token, field, expected in (
            ('禁止外推', 'axis', '重采样范围须在原始波长范围内，禁止外推。'),
            ('窗口不得大于输入波段数', 'window', 'SG 窗口不得大于输入波段数。'),
            ('等间隔波长轴', 'delta_nm', 'SG 步长须匹配等间隔波长轴。'),
            ('当前波长轴非等距', 'axis', '当前波长轴非等距，请补充网格间隔（nm）并核对窗口和多项式阶数。'),
            ('窗口须为正奇数', 'window', 'SG 窗口须为正奇数，导数阶数 ≤ 多项式阶数 < 窗口。'),
        ):
            if token in error.payload.detail:
                return dict(result, field=field, expected=expected, detail=expected)
        values = error.payload.context
        if values.get('sg_field') in ('window', 'polyorder', 'derivative', 'delta_nm'):
            field = values['sg_field']
            expected = 'SG 窗口须为 3 至 513 的正奇数，导数阶数 0 至 2，导数阶数 ≤ 多项式阶数 ≤ 32 且小于窗口，波长间距为正。'
            actual = '，'.join(f'{k}={values[k]}' for k in ('window', 'polyorder', 'derivative')
                              if type(values.get(k)) is int and abs(values[k]) < 10**9)
            return dict(result, field=field, expected=expected, detail=expected + actual)
    constraints = {
        'STUDY_PREPARE_INVALID': ('study', '请核对候选范围、折数和草稿修订。'),
        'EXPERIMENT_CONFIG_INVALID': ('configuration', '请核对当前任务类型、参数与输入维度。'),
        'EXPERIMENT_SAMPLING_INVALID': ('sampling', '请按训练侧可用数量设置正整数抽样上限。'),
        'SPLIT_MEMBERS_FIXED': ('train', '保留冻结的训练和测试成员，仅修改允许的划分设置。'),
        'SPLIT_EXTRACTION_CONFLICT': ('extraction', '取谱与当前划分冲突，请核对训练和测试取谱方式。'),
    }
    if error.code in constraints:
        field, expected = constraints[error.code]
        return dict(result, field=field, expected=expected, detail=expected)
    if error.code in BAND_REUSE_ERRORS:
        return {**result, 'detail': BAND_REUSE_ERRORS[error.code]}
    if error.code == 'BAND_REUSE_INSUFFICIENT':
        count = error.payload.context.get('available')
        prefix = f'该排名只有 {count} 个波段，' if type(count) is int and 0 <= count < 256 else ''
        return {**result, 'detail': prefix + '波段数量不足，请核对来源或减少选取数量。'}
    state_messages = {
        'SPATIAL_DRAFT_REQUIRED': '请先从已保存标注建立可编辑的工作台训练方案。',
        'SPATIAL_POSITION_INVALID': '请核对图片编号和分界线位置，位置须在 0% 与 100% 之间。',
        'REGION_SNAPSHOT_REQUIRED': '旧方案未保存区域编号，请用当前已保存标注重新建立训练方案，再按区域划分。无需重新标注。',
        'REGION_COUNT_INSUFFICIENT': '图内划分要求每张图至少有两个有效标注区域，请核对后再划分。',
        'INSUFFICIENT_CLASSES': '分类训练至少需要两个不同的前景类别，请补充标注或检查目标列。',
        'EXPERIMENT_BUSY': '后台任务正在运行，请等待任务结束或使用任务卡取消。',
        'EXPERIMENT_DRAFT_REQUIRED': '当前没有训练方案。请先新建方案或打开已归档的实验。',
        'STUDY_RUNNING': '后台寻优正在运行，请在寻优任务卡点击“取消寻优”。',
        'INFERENCE_RUNNING': '后台推理正在运行，请在推理任务卡点击“取消推理”。',
        'STUDY_NOT_FOUND': '当前会话没有可用的寻优结果。',
        'STUDY_NOT_READY': '寻优尚无完整结果。',
        'STUDY_CHOICE_INVALID': '请选择有效的已评测候选。',
    }
    state_messages.update({
        'DATA_PROFILE_INPUT_REQUIRED': '请先导入项目 CSV、保存 ENVI 区域标注，或准备当前训练草稿。',
        'DATA_PROFILE_INPUT_INVALID': '无法生成体检，请核对光谱输入、波长轴、数值范围及项目输出目录。',
        'DATA_PROFILE_AXIS_MISMATCH': '已标注原图的波长轴不一致，请先建立已对齐波长的训练方案。',
        'DATA_PROFILE_OUTPUT_UNAVAILABLE': '请先在项目设置中指定可用的输出目录，再运行数据体检。',
    })
    if error.code in state_messages:
        return {**result, 'detail': state_messages[error.code]}
    if error.code in SAMPLE_EVALUATION_ERRORS:
        return {**result, 'detail': SAMPLE_EVALUATION_ERRORS[error.code]}
    if error.code in REGRESSION_PLAN_ERRORS:
        return {**result, 'detail': REGRESSION_PLAN_ERRORS[error.code]}
    if error.code in {'EXPERIMENT_DRAFT_CONFLICT', 'INFERENCE_DRAFT_CONFLICT'}:
        revision = error.payload.context.get('latest_revision')
        if type(revision) is int and revision >= 0:
            result['latest_revision'] = revision
        return result
    if error.code == 'RECIPE_DRAFT_REVISION_CONFLICT':
        result['detail'] = '草稿已更新，请读取最新修订并合并；后续操作未执行'
        revision = error.payload.context.get('latest_revision')
        if type(revision) is int and revision > 0:
            result['latest_revision'] = revision
        for i,change in enumerate(error.payload.context.get('differences',[])[:8],1):
            if isinstance(change,dict) and change.get('change') in {'added','removed','changed'}:
                result[f'difference_{i}'] = location(change.get('field','pipeline')) + ':' + change['change']
        for i in range(1,9):
            value = error.payload.context.get(f'difference_{i}')
            if isinstance(value,str) and len(value)<=160 and re.fullmatch(r'(?:steps|params|op|version|pipeline|field|\d+)(?:\.(?:steps|params|op|version|field|\d+))*:(?:added|removed|changed)',value):
                result[f'difference_{i}'] = value
        return result
    if error.code in INPUT_ERRORS - PARAMETER_ERRORS:
        result['detail'] = {'RECIPE_CONFIRMATION_STALE':'定义或范围改变，旧执行确认已失效，请重新绑定当前有效内容',
                            'PREPROCESS_REFERENCES_REQUIRED':'候选查询仅发现版本，请明确确认引用，或明确授权使用本轮查询结果',
                            'RECIPE_DELETED':'配方已删除；历史可读，新提交须先明确恢复',
                            'QUERY_SNAPSHOT_EXPIRED':'查询快照失效或不属于当前会话，请从第一页重新查询',
                            'QUERY_PAGE_REFERENCE_REQUIRED':'续页缺少快照引用；请沿用上一页的snapshot_ref和next_offset；首次查询须给完整范围和配方',
                            'QUERY_SCOPE_MISMATCH':'分页范围或配方发生变化；续页只需原snapshot_ref和next_offset，不能将范围缩成剩余样品',
                            'PREPROCESS_RETRY_SCOPE_MISMATCH':'仅能重试当前会话原批次中明确失败的成员；请先用preprocess.runs核对真实回执，成功项保留',
                            'RUN_NOT_FOUND':'该预处理运行不存在；请从preprocess.runs读取真实批次回执，不猜测或使用占位运行引用',
                            'SOURCE_CHANGED':'输入内容已改变，请重新核对确认范围'}[error.code]
        return result
    if error.code == 'TOOL_KIT_NOT_ENABLED':
        kit = error.payload.context.get('kit')
        if kit in ('experiment','results','inference','annotation','admin','preprocess_recipe','regression'):
            return {**result, 'detail': f'工具套件尚未开启，请先调用 tools.enable_kit，kit={kit}'}
        return {**result, 'detail': '请先启用所需工具套件'}
    if error.code not in PARAMETER_ERRORS:
        return result
    result['detail'] = ('参数不合法，请按字段说明修正后重试。' if error.code == 'TOOL_ARGS_INVALID'
                        else '参数不合法，请按字段说明修正；后续操作未执行')
    if error.code == 'TOOL_ARGS_INVALID' and error.payload.detail.startswith('当前草稿已有 '):
        result['detail'] = '局部修改用 preprocessing_edits，明确替换完整处理链或清空时传 replace_preprocessing=true。'
    identifier = error.payload.context.get('run_id')
    if isinstance(identifier,str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',identifier):
        result['run_id'] = identifier
    completed = error.payload.context.get('completed_count')
    if type(completed) is int and 0 <= completed <= 32:
        result['completed_count'] = completed
    fields = error.payload.context.get('fields', [])
    for i, field in enumerate(fields[:8] if isinstance(fields, list) else [], 1):
        if not isinstance(field, dict):
            continue
        message = field.get('message', '')
        curated = next((v for k, v in _MESSAGES.items() if message == k or message == v[2]), None)
        known = next(((key,value[0],value[1]) for key,value in _RULES.items() if value[1] == message),None)
        rule, expected, message = curated or known or ('constraint', 'declared constraint', '请按字段声明修正参数')
        if getattr(error, 'validated_fields', False):
            rule, expected, message = field['rule'], field['expected'], field['message']
            if 'actual' in field:
                result[f'field_{i}_actual'] = field['actual']
        result.update({f'field_{i}_location': location(field.get('field', 'arguments')),
                       f'field_{i}_rule': rule, f'field_{i}_expected': expected, f'field_{i}_message': message})
    if 'field_1_message' in result:
        result['detail'] = f"{result['field_1_location']}：{result['field_1_message']}"
    return result


def parameter_answer(error):
    summary = safe_error(error)
    reasons = [f"{summary[k]}：{summary[k.replace('_location', '_message')]}"
               for k in summary if re.fullmatch(r'field_\d+_location', k)]
    if 'latest_revision' in summary:
        reasons.append('最新 revision ' + str(summary['latest_revision']))
        reasons.extend(v for k,v in summary.items() if k.startswith('difference_'))
    if error.code == 'TOOL_ARGS_INVALID' and not reasons:
        if error.payload.detail in {
            '局部预处理修改请使用 preprocessing_edit 或 preprocessing_edits，保留其他步骤。',
            '工具参数只接受本机引用，请使用本轮已绑定的 S 或 I 编号。',
            '模型不得提供服务端操作身份或授权上下文',
        }:
            return error.payload.detail.rstrip('。')
        return '工具参数不符合声明，请核对必填字段、类型和取值范围，仅使用已绑定的本机引用'
    return summary.get('detail', '请核对工具所需的输入和当前方案状态') + ('。' + '；'.join(reasons) if reasons else '')


def public_error(error):
    """HTTP diagnostics retain known references/rules, never arbitrary context."""
    if isinstance(error,dict):
        error=DataError(error['error'],error.get('detail',error['error']),**error.get('context',{}))
    summary=safe_error(error)
    context={}
    for key in ('run_id','operation_id','cube_id','recipe_id','recipe_version_id','version_id'):
        value=error.payload.context.get(key)
        if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',value):context[key]=value
    for key in ('limit','actual','size','latest_revision','completed_count'):
        value=error.payload.context.get(key)
        if type(value) is int and value>=0:context[key]=value
    if error.code in PARAMETER_ERRORS:
        context['fields']=[{'field':summary[f'field_{i}_location'],'rule':summary[f'field_{i}_rule'],
                            'expected':summary[f'field_{i}_expected'],'message':summary[f'field_{i}_message']}
                           for i in range(1,9) if f'field_{i}_location' in summary]
    elif error.code=='INVALID_REQUEST':
        fields=error.payload.context.get('fields')
        if isinstance(fields,list):
            context['fields']=[location(field) if isinstance(field,str) else {
                'field':location(field.get('field','field')),'message':field.get('message') if field.get('message') in {v[1] for v in _RULES.values()} else '请按字段声明修正参数'}
                for field in fields[:8] if isinstance(field,(str,dict))]
        reason=error.payload.context.get('reason')
        if reason in {'batch_too_large','batch_response_too_large'}:context['reason']=reason
    if error.code=='RECIPE_DRAFT_REVISION_CONFLICT':
        context['differences']=[{'field':v.rsplit(':',1)[0],'change':v.rsplit(':',1)[1]} for k,v in summary.items() if k.startswith('difference_')]
    detail=summary.get('detail','业务操作失败，请按错误代码核对输入与原操作状态')
    if context.get('reason') in {'batch_too_large','batch_response_too_large'}:
        detail={'batch_too_large':'批量输入超过上限','batch_response_too_large':'批量响应超过上限'}[context['reason']]
    return {'error':error.code,'detail':detail,'context':context}


def public_result(value):
    """Sanitize nested run errors in HTTP receipts without changing stored facts."""
    if isinstance(value,list):
        return [public_result(item) for item in value]
    if isinstance(value,dict):
        if isinstance(value.get('error'),str) and 'context' in value:
            return public_error(value)
        return {key:public_result(item) for key,item in value.items()}
    return value
