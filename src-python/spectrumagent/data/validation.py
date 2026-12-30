"""Bounded validation diagnostics; never serialize inputs or exception context."""
import json
import math
import re

from .errors import DataError
from .error_catalog import (
    CODE_DIAGNOSTICS, BAND_REUSE_ERRORS, GRID_ERROR, REGRESSION_PLAN_ERRORS, SAMPLE_EVALUATION_ERRORS,
    REASON_DIAGNOSTICS, STUDY_FAMILIES, format_diagnostic, resolve_diagnostic,
)

CORRECTABLE = frozenset(code for code, spec in CODE_DIAGNOSTICS.items() if spec.retryable)
PARAMETER_ERRORS = frozenset({'TOOL_ARGS_INVALID', 'INVALID_OPERATOR_PARAMS'})
INPUT_ERRORS = PARAMETER_ERRORS | {'RECIPE_DRAFT_REVISION_CONFLICT','RECIPE_CONFIRMATION_STALE','RECIPE_DELETED','SOURCE_CHANGED','QUERY_SNAPSHOT_EXPIRED','QUERY_PAGE_REFERENCE_REQUIRED','QUERY_SCOPE_MISMATCH','PREPROCESS_REFERENCES_REQUIRED','PREPROCESS_RETRY_SCOPE_MISMATCH','RUN_NOT_FOUND'}
INPUT_ERRORS |= REGRESSION_PLAN_ERRORS.keys()
INPUT_ERRORS |= SAMPLE_EVALUATION_ERRORS.keys()
_RULES = {
    'sg_window': ('odd window, derivative <= polyorder < window', 'SG 窗口须为奇数，导数阶数不能超过多项式阶数，且多项式阶数须小于窗口。'),
    'less_than': ('less than maximum', '数值必须小于声明的上限'),
    'constraint': ('declared constraint', '请按字段声明修正参数'),
    'value_error': ('declared constraint', '请按字段声明修正参数'),
    'int_type': ('integer', '需要整数；不要传字符串或小数'),
    'float_type': ('number', '需要数值'),
    'bool_type': ('boolean', '需要布尔值'),
    'string_type': ('string', '需要字符串'),
    'string_pattern_mismatch': ('declared string format', '字符串格式不符合字段声明；请使用真实引用，不要传占位文本'),
    'list_type': ('array', '需要列表'),
    'too_short': ('minimum length', '列表项数不足，请按字段声明补齐'),
    'too_long': ('maximum length', '列表项数过多，请按字段声明减少'),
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
            rule = 'sg_window'
            expected, message = _RULES[rule]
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


FIELD_RULES = set(_RULES) | {rule for rule, _, _ in _MESSAGES.values()}


def field_diagnostic(rule, expected):
    """Rebuild from declared constraints, including replay of untrusted old records."""
    if not isinstance(rule, str) or rule not in FIELD_RULES:
        return None
    matches = [(key, text) for kind, key, text in _MESSAGES.values() if rule == kind]
    for key, text in matches:
        if key == expected or len(matches) == 1 and rule not in _RULES:
            return key, text
    if rule in _BOUNDS and isinstance(expected, str) and re.fullmatch(
            re.escape(_BOUNDS[rule][1]) + r' -?[0-9]{1,10}(?:\.[0-9]{1,8})?', expected):
        return expected, f'数值必须满足 {expected}'
    return _RULES.get(rule, _RULES['constraint'])


def configuration_issue(code, context):
    if not format_diagnostic(code, context):
        return {}
    result = resolve_diagnostic(code, context)
    result.pop('error')
    return result


CSV_SCOPE_LIMIT = REASON_DIAGNOSTICS['csv_scope_limit'].reason


def safe_error(error):
    """Only curated diagnostics cross the tool boundary, as bounded scalars."""
    ctx = error.payload.context
    result = resolve_diagnostic(error.code, ctx)
    if ctx.get('workspace_sample_error') is True:
        result['workspace_sample_error'] = True
    revision = ctx.get('latest_revision')
    if type(revision) is int and 0 <= revision < 10**12:
        result['latest_revision'] = revision
    if error.code == 'RECIPE_DRAFT_REVISION_CONFLICT':
        for i,change in enumerate(error.payload.context.get('differences',[])[:8],1):
            if isinstance(change,dict) and change.get('change') in {'added','removed','changed'}:
                result[f'difference_{i}'] = location(change.get('field','pipeline')) + ':' + change['change']
        for i in range(1,9):
            value = error.payload.context.get(f'difference_{i}')
            if isinstance(value,str) and len(value)<=160 and re.fullmatch(r'(?:steps|params|op|version|pipeline|field|\d+)(?:\.(?:steps|params|op|version|field|\d+))*:(?:added|removed|changed)',value):
                result[f'difference_{i}'] = value
        return result
    if error.code not in PARAMETER_ERRORS:
        return result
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
        result['reason'] = result['detail'] = f"{result['field_1_location']}：{result['field_1_message']}"
    return result


def parameter_answer(error):
    summary = safe_error(error)
    reasons = [f"{summary[k]}：{summary[k.replace('_location', '_message')]}"
               for k in summary if re.fullmatch(r'field_\d+_location', k)]
    if 'latest_revision' in summary:
        reasons.append('最新 revision ' + str(summary['latest_revision']))
        reasons.extend(v for k,v in summary.items() if k.startswith('difference_'))
    if not summary.get('field_1_message'):
        reasons.insert(0, summary['reason'].rstrip('。'))
    return '；'.join(reasons)


def local_error(error, result, redact):
    """Local reply only. The journal and model never receive the original detail."""
    summary = safe_error(error)
    detail = getattr(error, 'local_detail', error.payload.detail).strip()
    text = redact(detail).strip() if detail and detail != error.code else ''
    if summary.get('field_1_message'):
        text = parameter_answer(error)
    text = text or summary['reason']
    sub = REASON_DIAGNOSTICS.get(summary.get('reason_code'))
    if sub and sub.next_step and not text.endswith(sub.next_step):
        text = text.rstrip('。') + '。' + sub.next_step
    if (result.get('operation') == 'write' and result.get('committed') is False
            and not any(marker in text for marker in ('未保存', '未修改', '未改动', '原方案已保留', '草稿未变'))):
        text = text.rstrip('。') + '。原方案未改动。'
    return text


def public_error(error):
    """HTTP diagnostics retain known references/rules, never arbitrary context."""
    if isinstance(error,dict):
        error=DataError(error['error'],error.get('detail',error['error']),**error.get('context',{}))
    summary=safe_error(error)
    context={key:summary[key] for key in ('reason_code','field') if key in summary}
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
