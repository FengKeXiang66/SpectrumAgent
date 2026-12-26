"""Narrow permissions before capture. Interpretation stays in the main tool loop."""
import re
from decimal import Decimal, InvalidOperation

from spectrumagent.data import DataError
from spectrumagent.experiments import inference_dialogue as legacy
from .band_eligibility import previous
from .foreground_trials import TOOL
from .context import ordinal
from .preprocess_adoption import adjacent
STATUS = re.compile(r'生效了|写入了吗|写进去了吗|写好了吗|采用了吗|断[线流]|读回|当前设置|现在的设置|刚才写[了的]|采用结果|写入结果|现在什么设置')
SHORT = {'好','好的','确认','可以','同意','行','就这样','是','是的','继续','确定','可以了'}
from .sam_snapshot import reading

ITEM = r'(?:这套|这组|这个|刚才的?|该|当前的?)?(?:前景)?(?:参数|设置|配置|方案|改动|它|[ABC](?:方案|的参数)?|第[一二三123]个(?:方案)?)?'
CONSENT = legacy.confirmation_command(
    r'(?P<risk>(?:已|我已|我)?(?:了解|理解|知道|接受|知晓)(?:会|有|存在)?(?:零保留|全部筛除|无可用中心)(?:的?风险)?[，,]?)?'
    r'(?:确认|确定|明确同意|同意|批准)(?:只|仅|就)?(?:把|将)?'
    rf'(?:(?:采用|应用|使用|用){ITEM}(?:[，,]?并)?|{ITEM})'
    r'(?:写入|写进|写到|应用到|带入|更新到|更新|修改|放进)?(?:(?:当前|这份|原)?(?:推理)?草稿)?'
    r'(?:[，,]?(?:但)?先?(?:不要|不|别)(?:启动|执行|开始|跑|运行)?(?:正式)?(?:推理|执行|启动|跑))*')
CHANGE = re.compile(r'改[为成到]|换成\s*[-.\d]|调[到成为]|再调|改一下|重新比|大一点|小一点|高一点|低一点|换图')
CANCEL_PICK = legacy.confirmation_command(
    r'(?:取消|撤销|放弃|撤掉)(?:本次|这次|当前)?(?:前景)?(?:采用|写入|变更)(?:预览)?(?:[，,]?(?:保留(?:比较|试算|对比)结果|(?:比较|试算|对比)结果留着))?')
LIMIT = re.compile('(?:只|仅)(?:改|调|修改|更新|换|采用|用)(?:亮度)?阈值')
SELECT_PLAN = re.compile(r'就用|采用|套用|换成|换(?=\s*[ABC])|改选|选用|带入|(?<![筛候])选[择定]?|写[进入到]|应用|统一用|^用\s*(?:[ABC]|第)',re.I)


def consent(text,zero=False):
    compact = re.sub(r'\s+','',text)
    match = CONSENT.fullmatch(compact)
    return bool(match and (not zero or match['risk']) and
                re.search(r'写[进入到]|更新|采用|应用|带入|放进|修改.*草稿|用[ABC]',compact,re.I))


def image_numbers(text):
    return [ordinal(s) or 0 for s in re.findall(r'第\s*(\d{1,8}|[一二三四五六七八九十]{1,3})\s*张',text)]


def references(text,entry):
    result = set(re.findall(r'(?<![A-Za-z])[ABC](?![A-Za-z])',text.upper()))
    order = entry.get('order',[]) if entry else []
    for raw in re.findall(r'第\s*(\d{1,8}|[一二三四五六七八九十]{1,3})\s*(?:个|种|项|组)',text):
        pos = ordinal(raw)
        result.add(order[pos-1] if pos and pos<=len(order) else '?')
    return result


def validate_pick(text,tools,letter):
    from time import monotonic
    entry = tools.service.foreground_trials.latest(tools)
    current_row = tools.experiment_dialogue.inference.read(tools.session_id) if getattr(tools, 'experiment_dialogue', None) else None
    if (not entry or entry.get('pending') or entry.get('blocked') or entry.get('superseded')
            or entry.get('expires', 0) <= monotonic()
            or getattr(tools, 'foreground_group', None) not in (None, entry.get('group'))
            or current_row is not None and entry.get('row') != current_row
            or letter not in entry.get('order', [])):
        raise DataError('OPERATION_NOT_AUTHORIZED','当前前景比较组已失效或所选候选不在本组展示顺序中，请重新核对，未写入。')


def pending_review(tools):
    cache = getattr(getattr(tools,'service',None),'foreground_trials',None)
    if not cache or not getattr(tools,'experiment_dialogue',None):
        return False
    entry = cache.latest(tools)
    return bool(entry and entry.get('selection') and entry['row']==tools.experiment_dialogue.inference.read(tools.session_id))


def bound_control(machine, original):
    """Online only a published, adjacent confirmation can grant a write."""
    from time import monotonic
    tools = machine.tools
    tools.foreground_control = tools.foreground_choice = None
    if not getattr(tools, 'request_id', None) or tools.work or not pending_review(tools):
        return False
    choice = tools.service.foreground_trials.latest(tools)['selection']
    with reading(tools) as db:
        if choice['request'] != adjacent(db, tools) or monotonic() >= choice['expires']:
            return False
    tools.foreground_choice = choice
    if CANCEL_PICK.fullmatch(original.strip()):
        tools.foreground_control = 'cancel'
    elif consent(original) and not references(original, tools.service.foreground_trials.latest(tools)) - {choice['plan']}:
        tools.foreground_control = 'confirm' if consent(original, choice['zero']) else 'repeat'
    return bool(tools.foreground_control)


def admit(machine,original):
    """Only narrow authority or consume a bound control. Planning stays in workflow.generate."""
    from .foreground_adoption import APPLIED
    from .clarification_flow import bound_reply
    from time import monotonic
    tools = machine.tools
    if (not original or not getattr(tools,'request_id',None) or not getattr(tools,'experiment_dialogue',None)
            or tools.work or bound_reply(original) or original.startswith(legacy.INLINE_PREFIX)):
        return False
    text = original.removeprefix('切换到普通对话：').strip().strip('。！! ')
    if OTHER.search(text) and not DOMAIN.search(text):
        return False
    cache = tools.service.foreground_trials
    entry = cache.latest(tools)
    prior = previous(tools,TOOL)
    refs = references(text,entry)
    choice = entry and entry.get('selection')
    tools.foreground_choice = None
    tools.foreground_control = None

    def control(kind,note=None):
        tools.foreground_control = kind
        tools.foreground_note = note
        return True

    status = (STATUS.search(text) or re.search('写进去了|写入了|采用记录|是否生效|是否写入',text)) and not CAPABILITY.search(text)
    if choice or status or consent(text) or SELECT_PLAN.search(text) and refs:
        with reading(tools) as db:
            last = adjacent(db,tools)
            if choice and choice['request']==last and monotonic()<choice['expires']:
                tools.foreground_choice = choice
            if status or (consent(text) or SELECT_PLAN.search(text) and refs) and not tools.foreground_choice:
                committed = db.execute('SELECT 1 FROM foreground_adoption WHERE session_id=? AND request_id=?',
                                       (tools.session_id,last)).fetchone()
                recent = db.execute("""SELECT json_extract(payload_json,'$.tool') FROM agent_session_event
                    WHERE session_id=? AND kind='step' ORDER BY seq DESC LIMIT 1""",(tools.session_id,)).fetchone()
                if (committed and (status or consent(text))
                        or status and (entry or prior or recent and recent[0] in (TOOL,APPLIED))
                        or consent(text) and recent and recent[0]==APPLIED):
                    return control('status')
                if not entry and recent and recent[0] in (TOOL,APPLIED):
                    return control('note','没有有效的前景比较组，请重新比较后再选择。')
    focus = tools.foreground_choice
    if legacy.CONFIRM.fullmatch(text) and pending_review(tools):
        return control('repeat' if focus else 'note','前景变更未确认，未执行旧方案。请重新审阅推理方案。')
    if text in ('探查前景','前景探查','关闭前景筛选','取消推理草稿') or legacy.CANCEL.fullmatch(text):
        return False
    if text=='采用前景建议':
        if previous(tools,'experiments.foreground_probe').get('probe_id'):
            return False
        return control('note','请先重新探查并核对建议。要采用整图试算，请按展示的候选选择。')
    if CANCEL_PICK.fullmatch(text) and (choice or prior or DOMAIN.search(text)):
        tools.foreground_choice = choice
        return control('cancel')
    if focus and consent(text) and not refs-{choice['plan']}:
        if refs and ambiguous(text,tools):
            return control('note','请明确是确认推理前景，还是其他同名方案。')
        return control('confirm' if consent(text,choice['zero']) else 'repeat')
    if not (focus or prior or entry):
        return False
    if re.fullmatch(r'(?:请)?(?:查看|展示|显示|重新审阅|审阅)(?:当前|更新后的?)?推理方案',text):
        return False
    if refs and ambiguous(text,tools):
        return control('note','你指的是推理前景、预处理、SAM 还是标注波段方案？')
    if refs and '?' in refs:
        return control('note','该序号不在本组已展示的候选中，请按实际字母选择。')
    if choice and not focus and consent(text):
        return control('note','原采用预览已失效，请重新选择前景方案并核对。')
    if not focus and '确认' in text and '写' in text and not refs:
        return control('note','请先重新选择要写入的前景候选。如需改值，请先试算。')
    if re.search('每张.*(?:不同|不一样|各自)|逐图.*(?:设置|采用|不同)|只.{0,6}第.{1,5}张',text) and not re.search('看看|试算|比较|建议统一|[?？吗]',text):
        return control('note','推理草稿整批共用一套前景设置。可以继续单图比较，或先另行明确调整输入。')
    if SELECT_PLAN.search(text) and image_numbers(text) and not re.search('建议|试算|比较|换到|换成|看看|[?？吗]',text):
        return control('note','图号和候选不同。要比较这张图，还是将某个候选用于整批？')
    if LIMIT.search(text) and entry and not NUMBER.search(text):
        if not refs and focus:
            refs = {choice['plan']}
        if len(refs)!=1 or next(iter(refs)) not in entry['order']:
            return control('note','要只比较哪个前景候选的阈值？')
        key = next(iter(refs))
        if 'threshold' not in entry['plans'][key] or 'threshold' not in entry['plans']['current']:
            return control('note','当前或候选未启用完整亮度配置，不能只改阈值。')
        tools.threshold_only = key
        return True
    if focus and not (CHANGE.search(text) or SELECT_PLAN.search(text) and refs
                      or re.search('多筛|多过滤|差多少|比.*[ABC]|少了多少|新增|移除',text,re.I)
                      or re.search('^(?:请)?(?:确认训练|确认寻优|确认自动标注|保存配方|停止任务|取消任务)',text)
                      or re.search('试算一下|重新试|再试|结束试算|取消试算|比较一下|换到',text) or LAYER.search(text)):
        if (text in SHORT or re.search('推理|写|确认|同意|采用|保留|阈值|参数|范围|来源|张|哪些|其他|设置|列|风险|试过|别启动|别执行|先不|取消|明细|详情',text)
                and not re.search('查看.*推理方案|审阅.*推理方案|推理进度|推理结果|停止.*任务|取消.*试算|结束.*试算',text)):
            return control('repeat')
    if consent(text) and not refs:
        return control('note','没有可直接确认的前景采用预览。请先选择方案并核对整批差异。')
    return bool(SELECT_PLAN.search(text) and (refs or focus or '建议' in text or '这套' in text or '试算' in text)
                or focus and CHANGE.search(text))

DOMAIN = re.compile(r'前景|亮度|探测波长|侧边|边缘搜索|屏蔽列|异常列|推理前|推理.*(?:筛|阈值|试算|对比|比较|掩膜|差异|方案\s*[ABC])',re.I)
READ = re.compile(r'试|先看|看[看下]|查|问|哪些|多少|怎么|能调|可以|范围|建议|对比|比[较一]|差异|哪里|筛掉|过滤掉|不改|别改|不要改|先不|预览|掩膜|参数|吗|？|\?')
OTHER = re.compile(r'标注|波段阈值|笔画|SAM|配方|预处理|平滑|训练草稿|阈值分割',re.I)
FOLLOW = re.compile(r'(?<![a-z])[ABC](?![a-z])|第|换|改|调|继续|刚才|再|少|多|图|列|阈值|参数|明细|详细|误删|准确|原因|区域|差异|试算|对比|建议|哪里|为什么|方案|^[-+.\d]',re.I)
PICK = re.compile(r'(?:就用|采用|选择|带入|选|应用|写入|确认用).{0,8}(?:[ABC]|第[一二三123])',re.I)
EXPLICIT = re.compile(r'保存|写入|直接改|更新|修改草稿|调整推理方案|正式|设为|设置|改为|改成|调到|关闭前景')
CAPABILITY = re.compile(r'能调什么|能调哪些|能做什么|可以调什么|可以调哪些|参数范围|参数含义|当前参数|当前.*设置|有哪些参数|怎么调')
LAYER = re.compile(r'差异图|对比图|叠加|掩膜|原图|底图|原因图|保留区|新增区|移除区|区域|图层|哪里|显示|展示|画出|看看图|看图|可视化')
NUMBER = re.compile(r'(?<![\d.])[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?')


def trial_request(text):
    """A preview request cannot be resumed as a pending write even before tool selection."""
    return bool(text and DOMAIN.search(text) and (
        re.search('试算|试试|先看|比较|比一下|对比|差异|别改|不改|预览|不要改|先不|假如|取消采用|确认写入',text)
        or PICK.search(text)
        or READ.search(text) and not EXPLICIT.search(text)))


def relevant(text,tools):
    if not text or not getattr(getattr(tools,'service',None),'foreground_trials',None):
        return False
    text = text.removeprefix('切换到普通对话：').strip()
    bare = text.strip('。！! ')
    if (legacy.CONFIRM.fullmatch(text) or legacy.CANCEL.fullmatch(text) or legacy.QUERY.fullmatch(text)
            or text.startswith(legacy.INLINE_PREFIX)
            or bare in ('探查前景','前景探查','查看推理方案','取消推理草稿','关闭前景筛选')
            or re.search(r'推理(?:进度|结果|状态)|推理.*跑到|历史推理',text) and not DOMAIN.search(text)):
        return False
    if OTHER.search(text) and not re.search(r'推理|亮度|前景试算',text):
        return False
    if re.fullmatch(r'(?:请)?(?:查看|展示|显示|重新审阅|审阅)(?:当前|更新后的?)?推理方案',bare):
        return False
    if bare=='采用前景建议':
        return False
    if trial_request(text):
        return True
    cache = tools.service.foreground_trials
    latest = cache.latest(tools,True) or cache.latest(tools)
    prior = previous(tools,TOOL)
    if PICK.search(text) and (prior or latest or DOMAIN.search(text)):
        return True
    if re.search('正式|保存到|更新推理草稿|直接改|写入推理草稿|修改推理草稿',text):
        return False
    if DOMAIN.search(text):
        return bool(prior or latest and ('试算' in text or '刚才' in text) or
                    '推理' in text and re.search(r'[ABC]',text,re.I))
    return bool((prior or latest and latest.get('blocked')) and
                (FOLLOW.search(text) or bare in ('好','好的','就这样','可以','确认','取消')))


def block_rejected(tools,calls):
    import json
    for call in calls:
        if call.name!=TOOL:
            continue
        try:
            raw = json.loads(call.arguments_json)
        except ValueError:
            raw = None
        if isinstance(raw,dict) and raw.get('mode') in ('compare','revise','correct','suggest'):
            cache = tools.service.foreground_trials
            if current := cache.latest(tools):
                current['blocked'] = True


def instructions(request,tools):
    row = tools.experiment_dialogue.inference.read(tools.session_id)
    if not hasattr(tools,'foreground_row'):
        tools.foreground_row = row
    spec = ((row or {}).get('document') or {}).get('input') or {}
    facts = dict(active=bool(row and row['active'] and not row['run_id']),input_kind=spec.get('kind'),
                 model_selected=bool(row and row['document'].get('model_id')),
                 declared=spec.get('foreground'),revision=(row or {}).get('revision'))
    cache = tools.service.foreground_trials
    last = cache.latest(tools,True) or cache.latest(tools)
    tools.foreground_group = last and last['group']
    if choice := getattr(tools,'foreground_choice',None):
        facts.update(selected=choice['plan'])
    if key := getattr(tools,'threshold_only',None):
        facts.update(threshold_only=key)
    if last and last['row']==row and (last.get('blocked') or last.get('superseded')):
        facts.update(rejected_change=True)
    elif last and last['row']==row:
        prior = previous(tools,TOOL)
        facts.update(images=last['numbers'], plans=last['plans'], order=last['order'], pending_correction=last['pending'],
                     last_plan=prior.get('focused_plan'), previous_reference=prior.get('compared_to'),
                     samples={str(i):item['sample']['suggestion'] for i,item in last['images'].items() if 'sample' in item},
                     included=last['total'], issue=(last.get('issue') or {}).get('reason'),
                     baseline=last['frozen']['origin'], last_request=last['history'][-1])
    request.fact('foreground.facts',dict(foreground=facts))
    request.add('foreground.preview',
        '问推理前景参数、建议、试算或续改，只单独调用 experiments.inference_foreground_preview。'
        'parameters 查能力和生效参数，不读像素；suggest 逐图独立抽样；compare 用同一组 plans 按顺序 A/B/C 加当前，'
        '只看当前省略 plans。明确用上组某图建议可传 suggested_image 和 plans，逐图建议不得混用。只传原话改值，空对象继承当前，关闭用 mode=none。缺项由首张可用图建议补齐。'
        'images 是排除后图号，不是目录或输入引用。未指定图省略。revise 改一个 plan 的 change，换图传 images，保持所有原值。'
        'pending_correction 时用 correct。inspect 回看，序号按实际展示的候选顺序，不计 current。reference 默认 current。'
        '只在要看图时 show=input/mask/reasons/difference，比较 B 与 A 的移除区域传 plan=B reference=A。'
        '就用、改选、写入某候选只 prepare 加 plan，服务端只读核对整批。偏好和询问只 inspect。'
        '按某图建议统一用须先 compare，传 suggested_image 和 plans=[{}]，不直接采用。'
        'threshold_only 时只 revise 加该 plan 和 change.threshold，服务端以当前设置重比。'
        '取消试算用 cancel。取消采用、确认由服务端单独处理。歧义用 clarify 和 question。'
        '不混用标注、置信度、预处理或旧探查。查询进度仍用 inference_get。')


def ambiguous(text, tools):
    if DOMAIN.search(text) or '推理草稿' in text or not re.search(r'(?<![a-z])[ABC](?![a-z])|第[一二三123]个', text, re.I):
        return False
    service = tools.service
    return bool(service.band_trials.context(tools)[0] or service.sam_trials.latest(tools)
                or any(service.preprocess_trials.latest(tools,source=k) for k in ('image','training','table')))


def validate(text,args,tools):
    """Pydantic schema and backend source_use guards enforce real bounds; skip prose regex checks."""
    if args['mode']=='prepare':
        validate_pick(text,tools,args.get('plan'))
