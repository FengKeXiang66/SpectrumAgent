"""Restrict authority and check the model's selectors against this turn only."""
import json
import re

from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import Issue, Recommendation, describe_field, issue_text
from spectrumagent.annotation.automatic import AutoStart
from .authorization import annotation_text
from .band_eligibility import NUMBERS, previous
from .tools.sam_preview import TOOL

LETTER = re.compile(r'(?<![A-Za-z0-9])[ABCD](?![A-Za-z0-9])', re.I)
SUBJECT = re.compile(r'SAM|自动标注|原始轮廓|内缩|去边|搜索密度|每边点数', re.I)
COMPARE = re.compile(r'比较|比一下|比一比|对比|试算|试一下|试试|看.*(?:效果|差|变化)|区别|差异|损失|少了|消失|看看.*(?:内缩|面积)|会怎样|能否直接|先看差别')
SEARCH_CHANGE = re.compile(r'\d+\s*[xX×*]\s*\d+|(?:密度|每边点数)[^，。]{0,14}\d|(?:换|改|调|新)[^，。,]{0,6}(?:视图|伪彩|生成器|密度|权重)|(?:视图|生成器|伪彩|权重)[^，。,]{0,6}(?:调|改|换)')
GENERATION = '改变搜索密度、视图或生成器需要另行重新分割，当前缓存不能验证新搜索。未启动任务。新建密度为 8、16、24、48、64，32 仅兼容历史结果。'
FIELDS = {'radius': r'内缩(?:半径)?|去边|半径', 'minimum': r'最小(?:保留)?(?:区域)?(?:面积|像素)|最小区域|面积下限|面积'}
AMBIGUOUS = '请明确是 SAM 轮廓、波段试算还是训练方案，并说明要改的参数和具体值。'


def relevant(text, tools=None):
    """A read boundary only. Never construct a call or select numeric values here."""
    if not text:
        return False
    from .sam_transfer import requested
    if requested(text, tools):
        return False
    if re.search('自动标注|SAM', text, re.I) and re.search('进度|失败|重试|未检出|排队|还剩', text) and not re.search('试算|缓存|内缩|半径', text):
        return False
    if re.search(r'\d+\s*[xX×*]\s*\d+\s*搜索', text):
        return True
    if SEARCH_CHANGE.search(text) and re.search('SAM|搜索密度|每边点数', text, re.I) and not re.search('正式方案|准备方案|启动任务', text):
        return True
    if re.search(r'当前图|这张图', text) and re.search('能试哪些参数|原来用的多少', text) and not re.search('波段|阈值', text):
        return True
    if re.search('导入|会话清单', text) and NUMBERS.search(text) and COMPARE.search(text) and (
            re.search(FIELDS['minimum'], text) and not re.search('波段|阈值|训练|推理', text)):
        return True
    if SUBJECT.search(text) and (COMPARE.search(text) or '缓存' in text or
            re.search(r'原来|参数.*(?:多少|范围|默认)|哪些参数|能试|可调|查.*参数|当前.*配置|放大|(?:密度|内缩|最小面积|半径).*多少|如果.*改|改.*(?:怎么样|怎样|效果)', text)
            or LETTER.search(text) and not re.search('波段|阈值', text)):
        return True
    if re.search(r'波段|阈值|Otsu|填孔|开发验证|训练|划分|推理|预处理|重试|启动|正式方案|准备方案', text, re.I):
        return False
    if not tools or not getattr(getattr(tools, 'service', None), 'sam_trials', None):
        return False
    if not (LETTER.search(text) or re.search('小区域|保持不变|放大|再比|比一下|比一比|差异|比较|对比|内缩|密度|面积|消失|回看', text)):
        return False
    return bool(previous(tools, TOOL) or tools.service.sam_trials.latest(tools) and
                LETTER.search(text))


def instructions(request, tools):
    from .sam_snapshot import freeze
    if not hasattr(tools, 'sam_lists'):
        tools.sam_lists = freeze(tools)
    latest = tools.service.sam_trials.latest(tools)
    request.add('annotation.sam', 'SAM 原始缓存只读，单独用 annotations.sam_preview。状态进度用 annotations.observe，正式方案 automatic.plan，重试 automatic.task，波段阈值 band_preview。'
        '查缓存和参数 mode=options，改搜索条件只解释，不改密度时省略 density。比较用 compare，按原文顺序 plans 如 [{"radius":0},{"radius":1}]。'
        '要求与原值比较时首项 {}。当前图 current，导入 intake、会话 session 配 images。未指清单只列 images。'
        '只改 B 面积用 {"mode":"compare","based_on":"B","changes":{"minimum":32}}，省略所有保持项。'
        '明确新图沿用前组变更时 compare 配 repeat=true 和 images。小区域、放大、比较已有字母或保持不变用 inspect，letters 按原文传，未指省略。'
        '不能确认领域时澄清，不能借用波段或训练字母。不得推断精度或写入。')
    request.fact('annotation.sam_context', dict(sam_replay=dict(
        current=bool((tools.annotation_workspace or {}).get('cube_id')),
        latest=latest['letters'] if latest else '', scope=latest['scope'] if latest else None,
        lists=tools.sam_lists['counts'], previous=bool(previous(tools, TOOL)),
        band_group=bool(tools.service.band_trials.context(tools)[0]))))


def reject(message):
    raise DataError('OPERATION_NOT_AUTHORIZED', message)


def precheck(content, call, tools):
    """Enforce payload size, non-cached search density constraint, and numeric range bounds."""
    if len(call.arguments_json.encode()) > 4096:
        reject('请缩短请求，最多三张图、四个方案。')
    try:
        raw = json.loads(call.arguments_json)
    except ValueError:
        return
    if not isinstance(raw, dict):
        return
    from .automatic_dialogue import PARAMETERS
    for patch in [raw, raw.get('changes'), *(raw['plans'] if isinstance(raw.get('plans'), list) else [])]:
        if not isinstance(patch, dict):
            continue
        if 'density' in patch:
            reject(GENERATION)
        for key in FIELDS.keys() & patch.keys():
            spec = describe_field(AutoStart, PARAMETERS[key][0], key, *PARAMETERS[key][1:])
            value = patch[key]
            low, high = spec.constraints.minimum, spec.constraints.maximum
            if type(value) is int and low <= value <= high:
                continue
            rec = None
            if type(value) is int:
                spec.specified = value
                rec = Recommendation((max(low, min(high, value)),), '最近合法值', limitation='未比较效果')
            detail = Issue(key, 'sam_range', spec.label+'须为原图整数像素', rec).details(spec)
            reject(issue_text(detail)+'。请明确指定，未替换参数。')


def validate(content, args, tools):
    """Pydantic schema, precheck bounds, and backend sam_trials handle real validation."""
    return None
