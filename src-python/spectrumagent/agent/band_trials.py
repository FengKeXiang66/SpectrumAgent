"""Session-scoped L0/L1 reads and fixed-lifetime, receipt-bound comparison groups."""
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.annotation import band_selection as bands, band_strokes, band_trials as trials
from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import Constraint, Parameter, issue_summary
from spectrumagent.experiments import source_use
from . import band_snapshot
from .tools.band_trials import BandEligibility, BandOptions, BandValidation

TTL = 1800
MAX_BYTES = 32 * 1024**2
EXPIRED = '对比组已过期、被淘汰或画布发生变化，请重新试算。'
BOUNDARY = 'L0 仅比较形态。判断准确率还需独立开发标注。'
DEFAULTS = dict(min_area=1, fill=False, polarity='bright', threshold=None)


def _pending_inference(machine):
    """An editable inference draft owns replies that fill in its ENVI parameters."""
    tools = getattr(machine, 'tools', None)
    dialogue = getattr(tools, 'experiment_dialogue', None)
    session = getattr(tools, 'session_id', None)
    if dialogue is None or not session:
        return False
    try:
        row = dialogue.inference.read(session)
    except Exception:
        return False
    return bool(row and row['active'] and not row['run_id'])


def _band_context(tools):
    canvas = (getattr(tools, 'annotation_workspace', None) or {}).get('band_canvas') or {}
    if canvas.get('strokes'):
        return True
    try:
        return bool(getattr(tools, 'service', None) and latest(tools))
    except Exception:
        return False


def restricted(text, machine=None):
    """Remove write permissions, without selecting a tool or deriving a plan."""
    if not text:
        return False
    from .band_eligibility import relevant
    if relevant(text, machine):
        return True
    if re.search(r'试算|比较|对比', text) and re.search(r'阈值|Otsu|方案\s*[ABC](?![a-z0-9])|\d\s*(?:nm|[μµu]m|纳米|微米)', text, re.I):
        return True
    if re.search(r'训练|取谱|寻优|预处理|推理|划分|映射窗口|最近通道容差|通道容差|质量筛选|最低均值|最低标准差|零值比例|饱和上限|SG\b|特征|选带|复用波段|波段复用|PCA\b', text, re.I):
        return False
    if machine and _pending_inference(machine) and not _band_context(machine.tools):
        # Mapping window, tolerance, quality and foreground thresholds in an
        # inference draft are not band-canvas trial parameters.
        return False
    explicit_band_trial = bool(re.search(
        r'试算|阈值|Otsu|笔画|画布|波段标注|标注波段|小颗粒|填孔|极性|最小面积|前景|背景|分割|方案\s*[ABC](?![a-z0-9])|#\s*\d{1,5}(?![a-z0-9])',
        text, re.I,
    ))
    if not explicit_band_trial:
        if re.search(r'(?:波段|波长).{0,8}\d+(?:\.\d+)?\s*(?:-|–|—|~|～|至|到)+\s*\d+', text, re.I):
            return False
        dialogue = getattr(getattr(machine, 'tools', None), 'experiment_dialogue', None)
        if dialogue and getattr(machine, 'session_id', None):
            draft = dialogue._read(machine.session_id)
            if draft and draft.get('active'):
                return False
    if machine and getattr(machine.tools, 'service', None):
        canvas = (machine.tools.annotation_workspace or {}).get('band_canvas') or {}
        if canvas.get('strokes') and not re.search('SAM|自动标注', text, re.I) and (
                '笔画' in text or '背景' in text or '保留目标' in text):
            return True
    # Feature rankings alone are not a request to try annotation bands.
    if not re.search(r'试算|笔画|前景|背景|波段标注|标注波段', text):
        text = re.sub(r'(差异|关键)波段', r'\1', text)
    if re.search(r'波段|阈值|Otsu|\d\s*(?:nm|[μµu]m|纳米|微米)|#\s*\d{1,5}(?![a-z0-9])|方案\s*[ABC](?![a-z0-9])', text, re.I):
        return True
    if re.search(r'试算|小颗粒', text) and not re.search(r'SAM|自动标注', text, re.I):
        return True
    if machine and getattr(machine.tools, 'service', None) and not re.search('SAM|自动标注', text, re.I) and re.search(
            r'(?<![a-zA-Z])[ABC](?![a-zA-Z0-9])|最准|最优|第[一二三123](?:组|个|项|种)|填孔|极性|再[高低]|[高低]一档|最小面积|点选|就这样|^(?:可以|好的?)[。！! ]*$', text, re.I):
        return bool(latest(machine.tools)) and continuing(machine.tools)
    return False


def continuing(tools):
    """Only intervening read-only questions may bridge an implicit reference."""
    if hasattr(tools, 'band_continuing'):
        return tools.band_continuing
    with connect_database(tools.service.database) as db:
        rows = db.execute("""
            SELECT request_id, kind, coalesce(json_extract(payload_json,'$.tool'),json_extract(payload_json,'$.topic')),
                   json_extract(payload_json,'$.result_summary.band_group')
            FROM agent_session_event WHERE session_id=? AND request_id<>?
            AND kind IN ('step','user','decision','clarify') ORDER BY seq DESC LIMIT 128""",
            (tools.session_id, tools.request_id or ''))
        reads = set()
        tools.band_continuing = False
        for request, kind, name, group in rows:
            if kind == 'clarify' and name == 'band_trial':
                reads.add(request)
            elif kind == 'step':
                if name in ('annotations.band_preview', 'band_trial_select') and group:
                    tools.band_continuing = name == 'band_trial_select' or group == latest(tools)
                    break
                if name not in ('task.control', 'tasks.observe', 'annotations.observe', 'experiments.session_summary', 'experiments.inference_get',
                                'annotations.band_options', 'annotations.band_preview', 'annotations.band_eligibility',
                                'annotations.band_validation', 'band_validation_start'):
                    break
                reads.add(request)
            elif request not in reads:
                break
    return tools.band_continuing


def latest(tools):
    return tools.service.band_trials.context(tools)[0]


def validate_input(content, call, arguments, tools=None):
    """Never turn a mismatched explicit number into a proposed default."""
    def reject():
        raise DataError('OPERATION_NOT_AUTHORIZED', '未能按原文核对波段、阈值或保持项，请明确编号与参数后重试。')

    from . import band_eligibility
    from . import band_validation
    if call.name == band_validation.TOOL:
        return band_validation.validate(content, call, arguments, tools)
    if band_validation.relevant(content, tools):
        raise DataError('OPERATION_NOT_AUTHORIZED', '定量比较和回看请单独使用开发验证工具。')
    if call.name == band_eligibility.TOOL:
        return band_eligibility.validate(content, call, arguments)
    if band_eligibility.relevant(content, tools=tools):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请单独查询开发验证资格，原对比卡未变。')
    if len(call.arguments_json.encode()) > 4096 or re.search(
            r'第\s*[一二三四五六七八九十\d]+\s*张|[DR]\d+(?![a-z0-9])|多张|所有图片|整批', content, re.I):
        reject()
    letters = set(re.findall(r'(?<![a-zA-Z0-9])[ABC](?![a-zA-Z0-9])', content.upper()))
    if call.name == 'annotations.band_preview':
        if re.search(r'(?:上+一?个?|旧|原来|之前(?:的)?|前一|第\s*[一二三四五六七八九十\d]+)\s*组', content):
            raise DataError('OPERATION_NOT_AUTHORIZED', '请在原对比卡点“基于此方案调整”，再说明要改的参数。')
        for ordinal in re.findall(r'第\s*([一二三123])\s*(?:个(?!\s*(?:原始|有效)?波段)|项|种|方案)', content):
            letters.add('ABC'['一二三123'.index(ordinal) % 3])
    recommendation = arguments.get('recommend')
    compare_goal = arguments.get('compare_goal')
    patch = arguments.get('changes')
    alternatives = []
    goal = (recommendation or {}).get('preference') or (patch or {}).get('stroke_preference') or compare_goal
    if goal == 'target' and not any(word in content for word in ('目标', '前景', '保留', '颗粒')):
        reject()
    if goal in ('background', 'gentle_background') and '背景' not in content:
        reject()
    if recommendation:
        if 'L0' in content.upper() or '不用笔画' in content or '不按笔画' in content:
            reject()
        alternatives = recommendation.get('alternatives', ['otsu', 'lower']) if recommendation.get('compare') == 'thresholds' else []
        if ('当前波段' in content and not recommendation.get('channel') and not arguments.get('based_on')
                and not alternatives):
            reject()
        if 'higher' in alternatives and not any(v in content for v in ('高', '上')):
            reject()
        if alternatives and ('低' in content and 'lower' not in alternatives or '高' in content and 'higher' not in alternatives):
            reject()
        if not alternatives:
            for limit, words in enumerate((('一', '1'), ('两', '二', '2'), ('三', '3')), 1):
                if any(word+'个波段' in content and '第'+word+'个波段' not in content
                       for word in words) and recommendation.get('limit', 3) != limit:
                    reject()
        if 'polarity' in arguments and not any(v in content for v in ('亮', '暗', '极性')):
            reject()
        if 'fill' in arguments and '填孔' not in content:
            reject()
    elif not (patch or compare_goal or arguments.get('inspect') or arguments.get('prefer')) and (
            ('笔画' in content or '目标' in content and '背景' in content and '波段' in content)
            and 'L0' not in content.upper() and '不用笔画' not in content and '不按笔画' not in content):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请按当前目标与背景笔画重新请求推荐，或明确选择 L0。')
    parent = arguments.get('based_on')
    preference = arguments.get('prefer')
    if preference and (not re.search('用|选|喜欢|偏好|好|不错|满意|就|更合适', content)
                       or re.search('查看|看看|别用|不用|不选|不喜欢|哪|[?？]', content)):
        reject()
    if tools and call.name == 'annotations.band_preview':
        group, selected, _ = tools.service.band_trials.context(tools)
        if not letters and parent and parent == selected:
            parent = arguments['based_on'] = 'selected'
        if (group and selected and not parent and not preference and not arguments.get('inspect') and not compare_goal
                and continuing(tools) and re.search('改成|调成|改为|调整|调低|调高|恢复|清空|关闭|开启|再[高低大小]', content)
                and not re.search('重新|新一组|从头|画布|对比|比较|三档|上下', content)):
            raise DataError('OPERATION_NOT_AUTHORIZED', '续改需要继承已选方案，请只指定要改的参数。')
    if parent or preference:
        ref = parent or preference
        if (ref == 'selected' and letters) or (ref != 'selected' and letters != {ref}):
            reject()
    if patch:
        if 'channel' in patch and not re.search(r'波段|#|nm|[μµu]m|纳米|微米', content, re.I):
            reject()
        if 'threshold' in patch and not re.search('阈值|分界|Otsu|threshold', content, re.I):
            reject()
        for key, signal in [('fill', '填孔'), ('polarity', '极性|亮|暗'), ('min_area', '面积'),
                            ('keep_picks', '点选|选点|点位')]:
            if key in patch and not re.search(signal, content):
                reject()
            if key in patch and patch[key] is None and '默认' not in content:
                reject()
        if patch.get('threshold', 1) is None and not re.search('自动|Otsu|默认', content, re.I):
            reject()
        if 'keep_picks' in patch:
            clear = re.search('清空|清除|去掉|取消|不[再用保沿]', content)
            if bool(clear) == patch['keep_picks']:
                reject()
        if 'threshold_step' in patch or 'area_step' in patch:
            if 'threshold_step' in patch and 'area_step' in patch:
                reject()
            area = 'area_step' in patch
            step = patch.get('area_step') or patch.get('threshold_step')
            if area and '面积' not in content or not area and '面积' in content and '阈值' not in content:
                reject()
            down, up = bool(re.search('低|降低|减小|调小|小一|下调|下[一1]档', content)), bool(
                re.search('高|增大|调大|大一|上调|上[一1]档', content))
            if down == up or down != (step == 'lower'):
                reject()
        arguments = patch
    elif recommendation:
        if letters and not parent:
            reject()
    elif call.name == 'annotations.band_preview' and letters and not preference and set(arguments.get('inspect') or []) != letters:
        reject()
    elif 'inspect' in arguments or preference:
        if re.search(r'阈值.{0,5}(?:低|高|调|改)|改成|调整|改为|恢复|再[高低]|[上下]调|清空|关闭|开启|大一点|小一点', content):
            reject()
    elif call.name == 'annotations.band_preview' and re.search(r'再[高低]|[高低]一档|其他不[变动]|其余不[变动]|基于此|恢复刚才|再[大小]一|稍微[提调降]|就这样|^好的?[！!。 ]*$', content):
        reject()
    plans = arguments.get('plans') or [recommendation or arguments]
    selectors = [p.get('channel') or {} for p in plans]
    number = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
    numbers = {float(v) for v in re.findall(number, content)}
    choices = [(c.get('by', 'current'), c.get('value')) for c in selectors]
    if any(v is not None and v not in numbers for _, v in choices):
        reject()
    expected = []
    for m in re.finditer(r'#\s*(\d+)', content):
        expected.append((m.start(), 'index', int(m[1])))
    for m in re.finditer(r'(原始|有效)?第\s*(\d+)\s*个?\s*(原始|有效)?波段', content):
        mode = {'原始': 'original', '有效': 'valid'}.get(m[1] or m[3], 'ordinal')
        expected.append((m.start(), mode, int(m[2])))
    values = number + r'(?:\s*[、,，和]\s*' + number + r')*'
    for m in re.finditer(r'(' + values + r')\s*(nm|[μµu]m|纳米|微米)', content, re.I):
        if re.search(r'容差\s*(?:为|设为|=|±)?\s*$', content[:m.start()]):
            continue
        unit = 'nm' if m[2].lower() in ('nm', '纳米') else 'um'
        for v in re.finditer(number, m[1]):
            expected.append((m.start()+v.start(), unit, float(v[0])))
    # A single explicit channel may be repeated for different thresholds.
    channels = [('um' if k in ('µm', 'μm') else k, v) for k, v in choices]
    if expected:
        ordered = [(k, v) for _, k, v in sorted(expected)]
        if channels != ordered and not (len(ordered) == 1 and channels == ordered * len(plans)):
            reject()
    elif recommendation and any(k != 'current' for k, _ in choices):
        reject()
    elif '当前波段' in content and any(k != 'current' for k, _ in choices):
        reject()
    tolerance = re.search(r'容差\s*(?:为|设为|=|±)?\s*(' + number + r')\s*([μµu]m|微米)?', content, re.I)
    for channel in selectors:
        if tolerance and channel.get('by') in ('nm', 'um', 'μm', 'µm'):
            if channel.get('tolerance_nm') != float(tolerance[1]) * (1000 if tolerance[2] else 1):
                reject()
        elif 'tolerance_nm' in channel:
            reject()
    remainder = re.sub(r'第\s*[123]\s*(?:个(?!\s*(?:原始|有效)?波段)|项|种|方案)', '', content)
    if ('inspect' in arguments or compare_goal or preference) and (expected or re.search(number, remainder)):
        reject()
    if recommendation and call.name == 'annotations.band_options' and re.search('自动阈值|Otsu', content, re.I):
        reject()
    if call.name != 'annotations.band_preview' or 'inspect' in arguments or compare_goal or preference:
        return
    if patch:
        numbers = {float(v) for v in re.findall(number, remainder)}
    manual = [p['threshold'] for p in plans if p.get('threshold') is not None]
    if recommendation:
        manual = [v for v in alternatives if not isinstance(v, str)]
        if manual and not re.search('阈值|分界|threshold', content, re.I):
            reject()
    if manual and not re.search('阈值|分界|threshold', content, re.I) and expected:
        reject()
    if any(v not in numbers for v in manual):
        reject()
    if any(arguments.get(k) is not None and arguments[k] not in numbers for k in ('min_area', 'small_limit')):
        reject()
    if re.search('上下各一档|上下两档|三个不同阈值|三档', content) and not (
            arguments.get('adjacent') or len(plans) == 3 or recommendation and len(alternatives) == 2):
        reject()
    if '亮目标' in content and arguments.get('polarity') != 'bright':
        reject()
    if '暗目标' in content and arguments.get('polarity') != 'dark':
        reject()
    if re.search('不填孔|关闭填孔|填孔关闭', content) and arguments.get('fill') is not False:
        reject()
    if re.search('开启填孔|填孔开启|启用填孔', content) and arguments.get('fill') is not True:
        reject()
    if arguments.get('keep_picks') and not re.search('点选|选点|点位', content):
        reject()
    specified = []
    for field, name in [('min_area', '最小面积'), ('threshold', '阈值')]:
        for group in re.findall(name + r'\s*(?:设为|为|用|=|调到|改为|调成|调整为|改到|改成|取|是)?\s*(' + values + r')', content):
            for v in re.findall(number, group):
                if field == 'min_area' and arguments.get(field) != float(v):
                    reject()
                if field == 'threshold':
                    specified.append(float(v))
    if specified and manual != specified and not (len(specified) == 1 and manual == specified * len(plans)):
        reject()
    if re.search(r'自动阈值|Otsu', content, re.I) and not (
            patch and 'threshold' not in patch and re.search('保持|不变|沿用|保留', content)):
        automatic = sum('threshold' in p and p['threshold'] is None for p in plans)
        if recommendation:
            if 'otsu' not in alternatives:
                reject()
        elif not automatic or (not specified and automatic != len(plans)):
            reject()
    if recommendation and parent:
        return
    if patch:
        if any(re.search(name + r'.{0,2}(保持|不变)|保持.{0,2}' + name, content)
               and (field in patch or field == 'threshold' and ('threshold_step' in patch or 'stroke_preference' in patch)
                    or field == 'min_area' and 'area_step' in patch)
               for field, name in [('min_area', '最小面积'), ('threshold', '阈值'), ('fill', '填孔'), ('polarity', '极性')]):
            reject()
        return
    for field, name in [('min_area', '最小面积'), ('threshold', '阈值'), ('fill', '填孔'), ('polarity', '极性')]:
        if re.search(name + r'.{0,2}(保持|不变)|保持.{0,2}' + name, content):
            if field not in arguments.get('preserve', []):
                reject()
    if re.search(r'保留点选|沿用点选|保持点选', content) and not arguments.get('keep_picks'):
        reject()


def instructions(request, tools):
    canvas = (tools.annotation_workspace or {}).get('band_canvas') or {}
    settings = canvas.get('selection') or {}
    group, selected, count = tools.service.band_trials.context(tools)
    if 'annotations.band_validation' in request.names:
        from .band_validation import instructions as validation_instructions
        validation_instructions(request, tools)
        if request.names == {'annotations.band_validation'}:
            request.fact('annotation.current_trial', dict(present=bool(group), groups=count))
            return
    if 'annotations.band_eligibility' in request.names:
        from .band_eligibility import instructions as eligibility_instructions
        eligibility_instructions(request, tools)
        if request.names == {'annotations.band_eligibility'}:
            return
    request.add('annotation.bands', '当前标注单图只读。仅列目录或参数用 band_options 的 catalog_only=true，查分布或 Otsu 省略它。试算 band_preview，单独调用。'
        '第N个波段用 ordinal，明确原始用 original，有效位置 valid，#号用 index，波长逐个传 nm 或 um。'
        '按原文顺序只传本轮指定的数字和设置，未指定波段用 current，默认项省略。'
        '仅 L0 普通三档用 adjacent=true，只传一个基准。未指定具体面积时省略 small_limit。'
        '找能区分目标背景的波段、按涂画推荐等一律用 band_preview {"recommend":{"basis":"strokes","compare":"bands","limit":3}}，'
        '无笔画也走此入口获取补画指引，不能改用 L0。仅查建议用 band_options 的 recommend，省略 compare。'
        '不限定通道则省略 recommend.channel，固定通道在其中传选择器。明确要几个波段用 limit(1至3)。比较建议阈值用 compare=thresholds，'
        '省略通道表示当前波段。原 B 通道用顶层 based_on=B 配 recommend，继承原设置。alternatives 按顺序列 otsu/lower/higher 或用户指定阈值，共一到两项。'
        '明确优先保目标、少背景、兼顾小颗粒少背景用 recommend.preference=target/background/gentle_background，否则 balanced。'
        '问已有方案如何取舍只传 compare_goal 同枚举，可加 inspect。L1 同批笔画可能偏乐观，不能宣称最佳、泛化或独立验证。'
        '基于已有 L1 按偏好再求建议阈值用 changes.stroke_preference。不要猜读数或坐标。'
        '普通试算自动阈值必须显式 threshold=null，各波段分别计算。明确要保持的字段列入 preserve。'
        '默认全选，明确沿用点选才 keep_picks。查看已有项用 inspect 如 ["A","C"]，偏好或口头应用用 prefer 如 "B"，只能提示点击卡片。'
        '续改只传 {"based_on":"B","changes":{"min_area":32}}。未指字母时用 selected，继承真实方案，勿重填 plans 或未改项。'
        '相对调整用 changes.threshold_step 或 area_step 的 lower/higher，恢复自动用 threshold:null，清空点选 keep_picks:false。'
        '新组 A 复现原项，B 为续改目标。多个调整对象先澄清。没有明确新参数或相对方向不可重算。'
        '缺条件不能编造值，不评准确率，禁止写入、批量自动规划或训练选带。')
    request.fact('annotation.band_canvas', dict(single_image=bool(tools.annotation_workspace and not tools.annotation_workspace.get('canvas_detached')),
        display_index=canvas.get('display_index'), selection_index=settings.get('band'),
        parameters={k: settings[k] for k in DEFAULTS if k in settings},
        stroke_pixels=dict(zip(('target', 'background'), band_strokes.totals(canvas))),
        unfinished=canvas.get('unfinished'), previous_level=tools.service.band_trials.level(tools, group),
        picks=len(settings.get('picks', [])), previous_group=bool(group), selected=selected, groups=count))


@dataclass
class Entry:
    owner: str
    expires: float
    size: int
    snapshot: dict
    parameters: dict
    result: dict
    grants: dict
    request: str
    current: bool = True
    selected: str | None = None
    pinned: bool = False

    def published(self, db, group, boot):
        return db.execute("""SELECT 1 FROM agent_session_request r JOIN agent_session_event e
            USING(session_id,request_id) WHERE r.session_id=? AND r.request_id=? AND r.boot_id=?
            AND r.status='completed' AND r.events_complete=1 AND e.kind='step' AND e.origin='live'
            AND json_extract(e.payload_json,'$.tool')='annotations.band_preview'
            AND json_extract(e.payload_json,'$.status')='ok'
            AND json_extract(e.payload_json,'$.result_summary.band_group')=?""",
            (self.owner, self.request, boot, group)).fetchone() is not None


class Cache:
    def __init__(self):
        self.lock = Lock()
        self.compute_lock = Lock()
        self.entries = OrderedDict()
        self.preparations = OrderedDict()
        self.validation_images = OrderedDict()

    def prune(self):
        now = monotonic()
        for key, prep in list(self.preparations.items()):
            if prep['expires'] <= now:
                self.preparations.pop(key)
        for key, item in list(self.validation_images.items()):
            if item[0] <= now:
                self.validation_images.pop(key)
        while self.entries and next(iter(self.entries.values())).expires <= monotonic():
            self.entries.popitem(last=False)

    def owned(self, tools):
        self.prune()
        return {g: e for g, e in self.entries.items() if e.owner == tools.session_id
                and e.snapshot['epoch'] == tools.annotation_epoch}

    def visible(self, tools):
        workspace = tools.annotation_workspace or {}
        keys = {mode: band_snapshot.digest(band_snapshot.binding_workspace(workspace, mode))
                for mode in (False, True)}
        return {g: e for g, e in self.owned(tools).items()
                if e.snapshot['workspace'] == keys[e.snapshot.get('strokes', False)]}

    def level(self, tools, group):
        with self.lock:
            entry = self.owned(tools).get(group)
            return entry.result.get('evidence', 'L0') if entry else None

    def context(self, tools):
        with self.lock:
            owned = self.visible(tools)
            current = next((g for g, e in owned.items() if e.current), None)
            selected = next((e.selected for e in owned.values() if e.selected), None)
            return current, selected, len(owned)

    def get(self, tools, group):
        with self.lock:
            entry = self.owned(tools).get(group)
            if not entry:
                raise trials.Problem(EXPIRED)
            return entry

    def parent(self, tools, letter):
        explicit = re.search('最新|本组|这组|当前组', tools.annotation_original or '')
        if not explicit and not continuing(tools):
            raise trials.Problem('请先在对应卡片选择“基于此方案调整”，再说明要改的参数。', 'based_on')
        with self.lock:
            owned = self.visible(tools)
            current = next(((g, e) for g, e in owned.items() if e.current), None)
            selected = next(((g, e) for g, e in owned.items() if e.selected), None)
            if not current:
                raise trials.Problem(EXPIRED)
            if letter == 'selected':
                if not selected or explicit and selected[0] != current[0]:
                    raise trials.Problem('请在目标卡片上选择“基于此方案调整”。', 'based_on')
                group, entry = selected
                letter = entry.selected
            elif explicit or len(owned) == 1:
                group, entry = current
            elif selected and selected[1].pinned and selected[1].selected == letter:
                group, entry = selected
            else:
                raise trials.Problem('有多组同名方案，请指明最新组或在对应卡片选择续改基准。', 'based_on')
            if letter not in entry.parameters['schemes']:
                raise trials.Problem('所选方案缺失或计算失败，请选择已成功的方案。', 'based_on')
            return group, entry, letter

    def stage(self, tools, snapshot, result, parameters, parent=None):
        size = len(json.dumps(result)) + len(json.dumps(parameters))
        if size > 7 * 1024**2:
            raise trials.Problem('图像超出本地显示预算，请缩减方案。', 'plans', 'budget')
        group = str(uuid4())
        grants = {k: str(uuid4()) for k, v in parameters['schemes'].items()
                  if v['available'] and not v['unmatched_picks'] and not result['blocked']}
        saved = {k: snapshot[k] for k in ('binding', 'source', 'binary')}
        saved['operation'] = parameters['operation']
        saved['epoch'] = tools.annotation_epoch
        saved['strokes'] = snapshot['strokes']
        if saved['strokes']:
            saved['stroke_digest'] = band_snapshot.digest(snapshot['canvas']['strokes'])
        saved['workspace'] = band_snapshot.digest(band_snapshot.binding_workspace(
            tools.annotation_workspace or {}, saved['strokes']))
        entry = Entry(tools.session_id, monotonic()+TTL, size, saved, parameters, result, grants, tools.request_id,
                      selected='B' if result.get('parent') else next(iter(parameters['schemes'])) if len(result['rows']) == 1 else None)
        tools.pending_band = group, entry, parent
        return group

    def publish(self, tools, group):
        # Only a completed, journalled request can retire the last usable group.
        if tools.service.active_session != tools.session_id or tools.service.annotation_epoch != tools.annotation_epoch:
            return
        if getattr(tools, 'pending_band', None):
            with connect_database(tools.service.database) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN')
                try:
                    band_snapshot.read(tools, tools.annotation_workspace, checker(tools),
                                       tools.pending_band[1].snapshot, transaction=db)
                except (trials.Problem, DataError, OSError, ValueError, KeyError, TypeError):
                    return
                if not tools.pending_band[1].published(db, group, tools.service.boot_id):
                    return
        with self.lock:
            owned = self.owned(tools)
            if getattr(tools, 'pending_band', None):
                key, entry, parent = tools.pending_band
                if key != group or entry.expires <= monotonic() or parent and parent not in owned:
                    return
                for old in owned.values():
                    old.current = False
                    old.grants.clear()
                    old.selected = None
                while len(self.entries) >= 12 or sum(e.size for e in self.entries.values()) + entry.size > MAX_BYTES:
                    self.entries.popitem(last=False)
                self.entries[group] = entry
            elif getattr(tools, 'band_preference', None) and group in owned:
                key, letter, pinned = tools.band_preference
                if key == group and letter in owned[group].parameters['schemes']:
                    for old in owned.values():
                        old.selected = None
                        old.pinned = False
                    owned[group].selected = letter
                    owned[group].pinned = pinned

    def check_strokes(self, entry, workspace):
        if entry.snapshot.get('strokes'):
            strokes = (workspace.get('band_canvas') or {}).get('strokes')
            if entry.snapshot['stroke_digest'] != band_snapshot.digest(strokes):
                with self.lock:
                    entry.grants.clear()
                raise trials.Problem('笔画发生变化，请按当前笔画重新试算。', 'strokes')

    def view(self, tools, workspace, group, *, desktop=False):
        entry = self.get(tools, group)
        self.check_strokes(entry, workspace)
        tools.resolve('annotations.band_preview')
        with tools.service.registry.recycle.coordinator.job():
            band_snapshot.read(tools, workspace, checker(tools), entry.snapshot)
        resources = tools.annotations.resources
        focused = desktop and resources and resources.focused(tools.session_id, workspace.get('cube_id'))
        with self.lock:
            if self.owned(tools).get(group) is not entry:
                raise trials.Problem(EXPIRED)
            view = dict(entry.result, expires_in=max(0, int(entry.expires-monotonic())),
                        current=entry.current, selected=entry.selected)
            if desktop and entry.current:
                if focused:
                    view['apply_refs'] = dict(entry.grants)
                elif not view['blocked']:
                    view['blocked'] = '画布已脱离，请重新打开当前图片并重新试算。'
            return view


def checker(tools):
    deadline = monotonic()+90

    def check():
        if control := getattr(tools, 'control', None):
            control.check()
        if monotonic() > deadline:
            raise trials.Problem('达到 90 秒试算预算，请减少方案后重试。', 'plans', 'budget')
        tools.service.require_active(tools.session_id, tools.annotation_epoch)
    return check


def channel_text(ch):
    wavelength = ch['wavelength']
    return (f"原始第 {ch['original']} 个（#{ch['index']}，有效第 {ch['valid_position']} 个）" +
            (f" {wavelength} {ch['unit'] or '单位未知'}" if wavelength is not None else ' 波长未知'))


def options(args, snapshot, indices, current, check):
    ds, info, canvas = (snapshot[k] for k in ('ds', 'info', 'canvas'))
    start = (args.page-1)*16
    if start >= len(indices):
        raise trials.Problem(f'共 {(len(indices)+15)//16} 页，请重新指定。', 'page')
    values = indices[start:start+16]
    listing = '、'.join(f'#{i}' + (f'({ds.wavelengths[i]})' if ds.wavelengths else '') for i in values)
    area = bands.Parameters.model_json_schema()['properties']['min_area']
    limit = Constraint(minimum=area['minimum'], maximum=area['maximum'])
    param = Parameter('min_area', '最小面积', 'integer', False, limit, unit='像素', default=1)
    result = dict(total=len(indices), raw_count=ds.shape[2], page=args.page, channels=listing,
                  unit=info['unit'], reading=info['reading'], mode=info['mode'], scale=info['scale'],
                  current_index=current, area_constraint=param.describe())
    lines = [f"当前图可用 {len(indices)}/{ds.shape[2]} 个波段，# 从 0 起。有效第 {start+1}–{start+len(values)} 个"
             f"（波长 {info['unit'] or '单位未知'}）\n{listing}" + ('。可指定下一页页码。' if start+16<len(indices) else '')]
    if current is None and not args.channel:
        lines.append(f"读数按{info['reading']}。指定波段后可查分布与 Otsu 分界。")
    if params := canvas.get('selection'):
        result.update({f'current_{k}': params[k] for k in DEFAULTS})
        lines.append(f"选区 #{current} · {params['threshold'] if params['threshold'] is not None else 'Otsu'} · "
                     f"{'亮' if params['polarity']=='bright' else '暗'} · 最小 {params['min_area']} 像素 · "
                     f"{'填孔' if params['fill'] else '不填孔'} · {len(params['picks'])} 次点选")
    elif current is None:
        lines.append('当前无唯一单波段，请指定 #索引查看读数。')
    else:
        lines.append(f'当前显示 #{current}，选区参数未知。')
    if current is not None and current not in indices and not args.channel:
        lines.append('显示波段不可用，请改用上列有效 #索引。')
    elif not args.catalog_only and (current is not None or args.channel):
        selector = args.channel.model_dump(exclude_unset=True) if args.channel else {}
        ch = trials.resolve(ds, info, indices, selector, current)
        dist = trials.distribution(bands.read_plane(ds, ch['index'], check=check, before_read=snapshot['before_read']))
        result.update(ch, **dist)
        line = f"{channel_text(ch)} · {info['reading']} · 有效 {dist['valid']} 像素"
        if 'delta_nm' in ch:
            line += f" · 偏差 {ch['delta_nm']:+g} nm"
        if dist['valid']:
            line += f"\n范围 {dist['low']} 至 {dist['high']} · P5 / 中位 / P95 为 {dist['p05']} / {dist['median']} / {dist['p95']}"
        lines.append(line + (f"\n按有效读数直方图计算 Otsu {dist['otsu']}。" if 'otsu' in dist else '。常数或无有效像素，请换波段。'))
    lines.append(f'手动阈值为有限原始读数，亮取 >，暗取 ≤。最小面积 {limit.describe()} 像素。独立性未验证。')
    return dict(result, local_answer='\n'.join(lines))


def stroke_plans(request, snapshot, indices, current, study, polarity=None, parent_channel=None):
    channel = parent_channel
    if request.channel or getattr(request, 'compare', None) == 'thresholds' and not channel:
        selector = request.channel.model_dump(exclude_unset=True) if request.channel else {}
        channel = trials.resolve(snapshot['ds'], snapshot['info'], indices, selector, current)
    choices = study.candidates(channel['index'] if channel else None, polarity, request.limit)
    if not channel and len(choices) < request.limit:
        study.notes.append(f'仅有 {len(choices)} 个方向匹配的可靠候选，不补入低质量通道。')
    for letter, item in zip('ABC', choices):
        ch = channel or trials.resolve(snapshot['ds'], snapshot['info'], indices,
                                       dict(by='index', value=item['band']), current)
        yield letter, ch, item['polarity']


def stroke_options(args, snapshot, indices, current, check, study):
    request = args.recommend
    summary = dict(evidence='L1', drawn_target=study.raw[0], drawn_background=study.raw[1])
    lines = [study.notes[0]]
    for letter, ch, polarity in stroke_plans(request, snapshot, indices, current, study):
        plane = bands.read_plane(snapshot['ds'], ch['index'], check=check)
        _, _, detail = study.sample(ch['index'], plane, polarity, request.preference)
        del plane
        target, background = study.valid_counts[ch['index']]
        lines.append(f"{channel_text(ch)} · {'亮 >' if polarity=='bright' else '暗 ≤'} {detail['suggested']} "
                     f"· 有效目标 {target} / 背景 {background} · 差异比 {detail['contrast']} · 同向邻带 {detail['neighbors']}")
        summary.update({letter+'_'+k: v for k, v in dict(index=ch['index'], polarity=polarity,
                        target=target, background=background, **detail).items()})
    lines.extend([snapshot['info']['reading'] + '。' + weight_text(request.preference), *study.notes[1:],
                  '仅查笔画读数建议，未分割或替换原组。独立性未验证。' + band_strokes.BOUNDARY])
    return dict(summary, local_answer='\n'.join(lines))


def weight_text(preference):
    a, b = band_strokes.WEIGHTS[preference]
    return f'笔画建议按目标漏选率与背景误选率 {a}∶{b} 加权，侧重一类可能增加另一类错误。'


def preview(args, snapshot, indices, current, check, study=None, parent=None):
    canvas = snapshot['canvas']
    params = canvas.get('selection') or {}
    explicit = args.model_dump(exclude_unset=True)
    for key in args.preserve:
        if key not in params:
            raise trials.Problem(f'无法核实要保持的 {key}，请指定原值或打开单波段选区。', key)
        if key in explicit and explicit[key] != params[key]:
            raise trials.Problem('指定值与保持要求冲突，请核对。', key)
    defaults = [k for k in DEFAULTS if k not in explicit and k not in params and k != 'threshold']
    settings = {k: explicit.get(k, params.get(k, DEFAULTS[k])) for k in ('polarity', 'min_area', 'fill')}
    if args.adjacent and 'threshold' in args.preserve:
        raise trials.Problem('上下档需要改变阈值，请核对保持要求。', 'preserve')
    if args.keep_picks and not params.get('picks'):
        raise trials.Problem('没有可核实的点选，请先在选区点选或明确比较所有连通域。', 'keep_picks')
    settings['picks'] = params['picks'] if args.keep_picks else []
    plans, seen = [], {}
    configs, preferences, alternatives, small = {'A': settings}, {}, None, args.small_limit
    if study:
        request = args.recommend
        if 'threshold' in args.preserve:
            raise trials.Problem('按笔画求阈值不能同时保持原阈值，请选择一项。', 'threshold')
        fixed = settings['polarity'] if 'polarity' in explicit or 'polarity' in args.preserve else None
        parent_channel = None
        pref = request.preference
        if parent:
            _, entry, letter = parent
            parent_channel = next(r['channel'] for r in entry.result['rows'] if r['letter'] == letter)
            base = entry.parameters['schemes'][letter]
            settings = {k: base['params'][k] for k in settings}
            fixed, small = settings['polarity'], entry.result['small_limit']
            if 'preference' not in request.model_fields_set:
                pref = base.get('local', {}).get('preference', pref)
        if request.compare == 'thresholds':
            alternatives = request.alternatives
        for letter, ch, polarity in stroke_plans(request, snapshot, indices, current, study, fixed, parent_channel):
            configs[letter] = dict(settings, polarity=polarity)
            plans.append((letter, ch, None, '笔画建议'))
            preferences[letter] = pref
        settings = configs['A']
        defaults = [k for k in defaults if k != 'polarity']
        study.notes.append(weight_text(pref))
        if len(plans) > 1:
            study.notes.append('各通道分别确定极性和阈值，形态差异不能只归因于波段。')
    for letter, plan in zip('ABC', [] if study else args.plans):
        selector = plan.channel.model_dump(exclude_unset=True)
        ch = trials.resolve(snapshot['ds'], snapshot['info'], indices, selector, current)
        specified = 'threshold' in plan.model_fields_set
        threshold = plan.threshold if specified else params.get('threshold')
        if 'threshold' in args.preserve and threshold != params['threshold']:
            raise trials.Problem('阈值与保持要求冲突。', 'threshold')
        source = ('Otsu' if threshold is None else '手动') + ('' if specified else '·画布' if params else '·默认')
        if ch['index'] in seen and (seen[ch['index']][0] != selector or
                                    threshold in seen[ch['index']][1]):
            raise trials.Problem(f"多个方案重复映射到 #{ch['index']}，请去重或用同一编号明确指定不同阈值。")
        seen.setdefault(ch['index'], (selector, set()))[1].add(threshold)
        plans.append((letter, ch, threshold, source))
    occupied, warning = band_snapshot.occupancy(snapshot, check)
    if parent and parent[1].parameters['occupancy'] != sha256(occupied).hexdigest():
        raise trials.Problem(band_snapshot.STALE)
    result, bindings = trials.compute(snapshot['ds'], plans, configs, occupied, not warning,
                                      small, args.adjacent, check, study=study, preferences=preferences,
                                      alternatives=alternatives, before_read=snapshot['before_read'])
    if parent:
        result['inherited_channel'] = parent[2]
    notes = ['独立性未验证。' + warning]
    if study:
        notes.extend(study.notes)
    if defaults:
        labels = dict(polarity='亮目标', min_area='最小 1 像素', fill='不填孔')
        notes.append('缺少画布设置，默认采用' + '、'.join(labels[k] for k in defaults) + '。')
    if args.adjacent:
        notes.append('上下档为基准两侧相邻、能改变原始选中范围的有效读数分界。')
    if params.get('picks') and not settings['picks']:
        notes.append('按全部达标连通域比较，未沿用画布点选。')
    if len(seen) > 1:
        notes.append('各波段单独分割，自动阈值分别计算。相同坐标未必对应同一物体。')
        if len({p[2] for p in plans}) > 1:
            notes.append('波段和阈值设置同时变化，差异不能单独归因。')
    if not result['common']:
        notes.append('共同有效区为空，无法比较。')
    if not bindings:
        raise trials.Problem('；'.join(r['letter']+' '+r['error'] for r in result['rows'])+'。请核对读数或换波段。')
    if 'A' not in bindings:
        notes.append('基准 A 失败，无法生成差异。')
    result.update(notes=notes, reading=snapshot['info']['reading'], known=not warning,
                  selection={**settings, 'picks': len(settings['picks'])})
    return result, dict(schemes=bindings, occupancy=sha256(occupied).hexdigest(), arguments=explicit)


def adjust(tools, args, snapshot, indices, current, check, parent, study):
    group, entry, letter = parent
    if entry.snapshot['binding'] != snapshot['binding']:
        raise trials.Problem(band_snapshot.STALE)
    base = entry.parameters['schemes'][letter]
    row = next(r for r in entry.result['rows'] if r['letter'] == letter)
    params = base['params']
    before = {k: params[k] for k in ('min_area', 'fill', 'polarity', 'picks')}
    changes = args.changes.model_dump(exclude_unset=True)
    if 'stroke_preference' in changes and not study:
        raise trials.Problem('原方案是 L0，请先按当前笔画重新推荐。', 'strokes')
    if not study and 'threshold_step' in changes and not re.search('阈值|分界|Otsu', tools.annotation_original or '', re.I):
        configs = list(entry.parameters['schemes'].values())
        if len(configs) < 2 or any(
                any(item['params'][k] != params[k] for k in ('band', 'polarity', 'fill', 'picks', 'min_area'))
                for item in configs):
            raise trials.Problem('请明确要调整的是阈值还是最小面积。', 'threshold')
    after = dict(before)
    for key in changes.keys() & {'min_area', 'fill', 'polarity'}:
        after[key] = DEFAULTS[key] if changes[key] is None else changes[key]
    if ('自动阈值' in (tools.annotation_original or '') and 'threshold' not in changes
            and params['threshold'] is not None):
        raise trials.Problem('该基准为固定阈值，请明确是否切换到自动阈值。', 'threshold')
    if 'keep_picks' in changes:
        picks = (snapshot['canvas'].get('selection') or {}).get('picks')
        if changes['keep_picks'] and not picks:
            raise trials.Problem('没有可沿用的点选。', 'keep_picks')
        after['picks'] = picks if changes['keep_picks'] else []
    channel = row['channel']
    target = (trials.resolve(snapshot['ds'], snapshot['info'], indices, changes['channel'], current)
              if 'channel' in changes else channel)
    threshold = changes.get('threshold', params['threshold'])
    source = base['source']
    if 'threshold' in changes:
        source = 'Otsu' if threshold is None else '手动'
    elif 'threshold_step' in changes:
        source = '下档' if changes['threshold_step'] == 'lower' else '上档'
    preferences = {}
    if study:
        preferences['A'] = base['local']['preference']
        preferences['B'] = changes.get('stroke_preference', preferences['A'])
        if 'stroke_preference' in changes:
            source, threshold = '笔画建议', None
        elif target['index'] != channel['index'] and 'threshold_step' in changes:
            raise trials.Problem('请先为新波段确定阈值，再按新通道的读数调档。', 'threshold')
        elif target['index'] != channel['index'] and params['threshold'] is not None and not (
                changes.keys() & {'threshold', 'threshold_step'}):
            raise trials.Problem('换波段时请明确指定阈值、恢复 Otsu 或按笔画重算，不能沿用原通道固定值。', 'threshold')
    plans = [('A', channel, params['threshold'], base['source']), ('B', target, threshold, source)]
    occupied, warning = band_snapshot.occupancy(snapshot, check)
    result, schemes = trials.compute(snapshot['ds'], plans, {'A': before, 'B': after}, occupied,
                                     not warning, entry.result['small_limit'], False, check, changes=args.changes,
                                     study=study, preferences=preferences, before_read=snapshot['before_read'])
    if schemes.get('A') != base or entry.parameters['occupancy'] != sha256(occupied).hexdigest():
        raise trials.Problem('基准方案证据有变化，请重新试算。')
    if 'B' not in schemes:
        raise trials.Problem('调整未完成，原组保留。' + result['rows'][1]['error'])
    a, b = result['rows']
    if schemes['A']['params'] == schemes['B']['params']:
        if 'stroke_preference' in changes:
            c = b['local']['selected']
            raise trials.Problem(weight_text(preferences['B']) + f"重新求得 {b['threshold']}，与原方案相同。"
                                 f"目标保留 {c['hits']}/{c['target']}，背景误选 {c['false_hits']}/{c['background']}，"
                                 '两项变化均为 0，原组保留。' + band_strokes.BOUNDARY, 'threshold')
        raise trials.Problem('参数没有变化，原组保留。')
    names = dict(band='波段索引', threshold='阈值', min_area='最小面积', polarity='极性', fill='填孔', picks='点选次数')

    def value(key, row):
        if key == 'threshold':
            return f"{row['source']} {row['threshold']}"
        if key == 'band':
            return '#' + str(row['channel']['index'])
        v = row['selection'][key]
        if key == 'fill':
            return '开' if v else '关'
        if key == 'polarity':
            return '亮' if v == 'bright' else '暗'
        return str(v)

    delta = [f'{name} {value(k, a)} → {value(k, b)}' for k, name in names.items()
             if value(k, a) != value(k, b)]
    if not warning:
        delta.append(f"可新增像素变化 {b['available']-a['available']:+d}")
    notes = ['独立性未验证。' + warning]
    if study:
        notes.extend(study.notes)
        notes.append(weight_text(preferences['B']))
        if 'stroke_preference' in changes:
            notes.append('B 按当前笔画重新求值。')
        elif not changes.keys() & {'threshold', 'threshold_step'}:
            notes.append('B 继承原阈值模式，固定值保持原读数。')
    if args.changes.threshold_step:
        notes.append('按相邻有效读数分界调整阈值。')
    if args.changes.area_step:
        notes.append('按能改变连通域筛选的最近实际面积调整。')
    if not result['common']:
        notes.append('共同有效区为空，无法比较。')
    result.update(notes=notes, reading=snapshot['info']['reading'], known=not warning,
                  selection=a['selection'], parent=letter, changes=delta)
    return result, dict(schemes=schemes, occupancy=sha256(occupied).hexdigest(), parent=group), group


def tradeoff(rows, goal):
    rows = [r for r in rows if r.get('shared')]
    if len(rows) < 2:
        return '共同有效笔画或成功对照不足，无法判断两项取舍。'
    a, b = band_strokes.WEIGHTS[goal]
    costs = {}
    for row in rows:
        c = row['shared']
        costs[row['letter']] = a*c['missed']*c['background'] + b*c['false_hits']*c['target']
    tied = '、'.join(k for k, value in costs.items() if value == min(costs.values()))
    return f'在共同笔画上按目标漏选率与背景误选率 {a}∶{b} 权衡，{tied} 的加权损失最低' + (
        '（并列）。' if '、' in tied else '。')


def receipt(group, result, inspect=None, goal=None):
    level = result.get('evidence', 'L0')
    summary = dict(band_group=group, common=result['common'], evidence=level)
    lines = []
    if result.get('inherited_channel'):
        lines.append(f"沿用原 {result['inherited_channel']} 的通道和选区设置，A 重新按笔画求阈值。")
    if level == 'L1':
        summary.update({k: result[k] for k in ('drawn_target', 'drawn_background', 'common_target', 'common_background')})
        lines.append(f"已画目标 {result['drawn_target']}、背景 {result['drawn_background']}，"
                     f"共同有效 {result['common_target']}、{result['common_background']} 像素。")
        if goal:
            summary['tradeoff'] = tradeoff([r for r in result['rows'] if not inspect or r['letter'] in inspect], goal)
            lines.append(summary['tradeoff'])
    if result.get('parent'):
        lines.append(f"基准 A 来自原组 {result['parent']}，调整后为 B。"+'，'.join(result['changes']))
    for row in result['rows']:
        letter = row['letter']
        if inspect and letter not in inspect:
            continue
        if row.get('error'):
            lines.append(letter+' '+row['error'])
            continue
        ch = row['channel']
        summary.update({letter+'_'+k: row[k] for k in ('threshold','source','valid','pixels','coverage','kept',
                        'overlap','available','unmatched_picks','small','common_coverage','added','lost') if k in row})
        summary[letter+'_index'] = ch['index']
        summary.update({letter+'_'+k: v for k, v in row['selection'].items()})
        if local := row.get('local'):
            c = local['selected']
            summary.update({letter+'_'+k: v for k, v in c.items()})
            summary.update({letter+'_'+k: local[k] for k in ('score', 'contrast', 'neighbors', 'preference')})
            summary.update({letter+'_'+k: row[k] for k in ('hits_delta', 'false_delta', 'threshold_mode',
                            'threshold_delta', 'changed_fraction', 'small_delta') if k in row})
            lines.append(f"{letter} {channel_text(ch)} · {'亮 >' if row['selection']['polarity']=='bright' else '暗 ≤'} "
                         f"{row['source']} {row['threshold']} · 目标保留 {c['hits']}/{c['target']} ({c['retention']:.1%})，"
                         f"背景误选 {c['false_hits']}/{c['background']} ({c['false_rate']:.1%})，"
                         f"{row['kept']} 域，其中小域 {row['small']}。")
            if 'hits_delta' in row:
                lines.append(f"共同笔画较 A 保留 {row['hits_delta']:+d}，误选 {row['false_delta']:+d}。")
            if 'changed_fraction' in row:
                lines.append(f"仅改变阈值，选区变化 {row['changed_fraction']:.4%}，小域 {row['small_delta']:+d}。")
        elif inspect or letter == 'A' or result.get('parent'):
            lines.append(f"{letter} #{ch['index']} · {row['source']} {row['threshold']} · "
                         f"{row['pixels']}/{row['valid']} 像素 · {row['kept']} 个连通域")
        if 'added' in row:
            lines.append(f"{letter} 较 A 新增 {row['added']}、消失 {row['lost']} 像素")
    if inspect and not set(inspect) <= {r['letter'] for r in result['rows']}:
        raise trials.Problem('该组没有所指方案，请核对对比卡。', 'inspect')
    if not result['common']:
        lines.append('共同有效区为空，不能比较。')
    elif len(result['rows']) > 1:
        lines.append(f"差异仅计共同有效区 {result['common']} 像素。")
    if level == 'L1':
        lines.extend(note for note in result['notes'] if note.startswith(('共同有效笔画不足', '仅有 ', '各通道', '笔画建议按')))
        lines.append('独立性未验证。' + band_strokes.BOUNDARY)
    else:
        lines.append(BOUNDARY)
    return dict(summary, local_answer='\n'.join(lines)+' 仅试算，未修改标注。')


def execute(tools, args):
    service, workspace = tools.service, tools.annotation_workspace or {}
    cache = service.band_trials
    check = checker(tools)
    try:
        if isinstance(args, BandValidation):
            from .band_validation import query as validation_query
            with service.registry.recycle.coordinator.job():
                return validation_query(tools, args, check)
        if isinstance(args, BandEligibility):
            from .band_eligibility import query
            with service.registry.recycle.coordinator.job():
                return query(tools, args, check)
        goal = getattr(args, 'compare_goal', None)
        if getattr(args, 'inspect', None) or getattr(args, 'prefer', None) or goal:
            if args.prefer:
                group, _, letter = cache.parent(tools, args.prefer)
                inspect = [letter]
            else:
                group, _, count = cache.context(tools)
                if (count > 1 or not continuing(tools)) and not re.search('最新|本组|这组|当前组', tools.annotation_original or ''):
                    raise trials.Problem('请指明最新组，或直接打开原卡片查看。', 'inspect')
                inspect = args.inspect
            view = cache.view(tools, workspace, group)
            summary = receipt(group, view, inspect, goal)
            if args.prefer:
                tools.band_preference = group, letter, False
                summary.update(preferred=letter, local_answer=summary['local_answer'] +
                               f' 已选 {letter} 作为续改基准。应用请点击卡片按钮。')
            return summary
        if not cache.compute_lock.acquire(blocking=False):
            raise trials.Problem('另一组试算正在进行，请稍后重试。', 'plans', 'busy')
        try:
            with service.registry.recycle.coordinator.job():
                parent = cache.parent(tools, args.based_on) if getattr(args, 'based_on', None) else None
                strokes = bool(args.recommend or parent and parent[1].snapshot.get('strokes'))
                if args.recommend and not parent:
                    band_strokes.require_samples(workspace.get('band_canvas') or {})
                snapshot = band_snapshot.read(tools, workspace, check, strokes=strokes)
                if parent and parent[1].snapshot['binding'] != snapshot['binding']:
                    if args.recommend and not parent[1].snapshot.get('strokes'):
                        band_snapshot.read(tools, workspace, check, parent[1].snapshot)
                    else:
                        raise trials.Problem(band_snapshot.STALE)
                ds, canvas = snapshot['ds'], snapshot['canvas']
                indices = trials.channels(ds, snapshot['info'])
                if not indices:
                    raise trials.Problem('没有启用的有效通道，请核对波段质量设置。')
                current = (canvas.get('selection') or {}).get('band', canvas.get('display_index'))
                resources = tools.annotations.resources
                cube = workspace['cube_id']
                lease = resources.lease(cube, required=False, restore=False) if resources else nullcontext()
                amount = 80 * ds.shape[0] * ds.shape[1] + 32 * 1024**2
                with lease, resources.temporary(amount) if resources else nullcontext():
                    check()
                    query = isinstance(args, BandOptions)
                    if args.recommend and not query:
                        selection = canvas.get('selection') or {}
                        supplied = args.model_dump(exclude_unset=True)
                        if args.keep_picks and not selection.get('picks'):
                            raise trials.Problem('没有可核实的点选，请先点选或明确比较所有连通域。', 'keep_picks')
                        for field in args.preserve:
                            if (field == 'threshold' or field not in selection or
                                    field in supplied and supplied[field] != selection[field]):
                                raise trials.Problem('画布保持项缺失或与笔画推荐要求冲突，请核对。', field)
                    if args.recommend:
                        req = args.recommend
                        if req.channel or getattr(req, 'compare', None) == 'thresholds' and not parent:
                            trials.resolve(ds, snapshot['info'], indices,
                                           req.channel.model_dump(exclude_unset=True) if req.channel else {}, current)
                    purpose = ('recommend' if strokes else 'distribution_otsu') if query else (
                        'adjust' if parent else 'l1' if strokes else 'l0')
                    origin = source_use.image(cube, snapshot['binary'])
                    origin.update(version=snapshot['binding'], source=snapshot['source'])
                    inherited = parent[1].parameters['schemes'][parent[2]] if parent else None

                    def verify(db):
                        band_snapshot.read(tools, workspace, check, snapshot, transaction=db)

                    access = source_use.Exposure(service.database, snapshot['project'], purpose,
                                                 [args.model_dump(exclude_unset=True), inherited], [origin], verify)
                    snapshot['before_read'] = access.start
                    study = band_strokes.Study(snapshot, check) if strokes else None
                    if query:
                        output = (stroke_options(args, snapshot, indices, current, check, study) if study else
                                  options(args, snapshot, indices, current, check))
                    elif args.changes:
                        result, parameters, _ = adjust(tools, args, snapshot, indices, current, check, parent, study)
                    else:
                        result, parameters = preview(args, snapshot, indices, current, check, study, parent)
                if access.started:
                    access.finish()
                else:
                    band_snapshot.read(tools, workspace, check, snapshot)
                if query:
                    return output
                parameters['operation'] = access.operation
                parameters['ancestors'] = (list(parent[1].parameters.get('ancestors', [])) +
                                           [parent[1].parameters['operation']] if parent else [])
                if parent:
                    parameters['lineage'] = source_use.digest([
                        parent[1].parameters.get('lineage'), parent[1].parameters['operation'], parent[2]])
                    from .band_validation import inherit_feedback
                    inherit_feedback(tools, parent, parameters, result, check)
                result.update(image=snapshot['image'], label=snapshot['label'],
                              blocked=snapshot['blocked'] or ('' if result['known'] else result['notes'][0]))
                group = cache.stage(tools, snapshot, result, parameters, parent[0] if parent else None)
                return receipt(group, result)
        finally:
            cache.compute_lock.release()
    except trials.Problem as exc:
        summary = issue_summary([exc.issue.details()])
        answer = str(exc)
        if exc.issue.recommendation and exc.issue.field == 'band':
            answer += ' 邻近可用索引 ' + '、'.join(f'#{i}' for i in exc.issue.recommendation.options) + '。'
        return dict(local_answer=answer, **summary)
    except (DataError, OSError, ValueError, TypeError, KeyError, MemoryError) as error:
        if isinstance(error, DataError) and error.payload.detail in (
                source_use.RESERVED, source_use.UNRECORDED, source_use.CHANGED):
            return dict(local_answer=error.payload.detail, issue_code='band_unavailable', outcome='needs_input')
        problem = '内存预算不足，请减少方案或换用较小图片。' if (
            isinstance(error, MemoryError) or getattr(error, 'code', '') == 'CACHE_MEMORY_BUDGET') else band_snapshot.STALE
        return dict(local_answer=problem, issue_code='band_unavailable', outcome='needs_input')
