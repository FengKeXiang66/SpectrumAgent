"""Bounded plans for the existing preparation lane. No model-callable control."""
from collections import Counter
from copy import deepcopy
import re
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import automatic_preflight as preflight
from spectrumagent.annotation import folders, class_binding, references, schemes
from spectrumagent.annotation.automatic import AutoStart, SearchDensity, StoredAutoStart
from spectrumagent.annotation.engines.sam import SamView
from spectrumagent.annotation.preparation import ACTIVE, PrepareStart
from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import Issue, Recommendation, describe_field
from . import reference_dialogue, sam_transfer
from .annotation_dialogue import LOCK, Review, completed, membership, scope_ref, session_state
from .annotation_selection import invalid, read_rows, resolve_selection, same_selection, selected_range
from .authorization import annotation_text, explicit_scope, current_image, QUESTION, DENY
from .annotation_status import _directories, _names
from .mapping_dialogue import mentioned
from .mapping_tools import clean
from .tools import ToolInput


class PlanIntent(ToolInput):
    operation: Literal['start','adjust','verify','resegment','defaults','capabilities','clarify']='adjust'
    scope: Literal['keep','intake','project','chosen','current','page','matches','task','trial','failed']='keep'
    sam_trial_letter: Literal['A','B','C','D'] | None = None
    categories: list[str] | None = Field(default=None,max_length=100)
    images: list[str] | None = Field(default=None,max_length=1000)
    directory: str | None = Field(default=None,max_length=512)
    exclude: str | None = Field(default=None,max_length=512)
    source: Literal['auto','expected','directory','manual'] | None = None
    polarity: Literal['bright','dark','auto'] | None = None
    method: Literal['sam','interior','samples','brush','preset','previous','screen'] | None = None
    image_class: str | None = Field(default=None, min_length=1, max_length=100)
    use_reference: bool | None = None
    single: bool | None = None
    radius: int | None = Field(default=None,ge=0,le=10)
    density: SearchDensity | None = None
    minimum: int | None = Field(default=None,ge=4,le=10000)
    question: str = Field(default='',max_length=150)


class TaskIntent(ToolInput):
    action: Literal['progress','results','errors','empty','retry_failed','retry_empty','resume','retry_members']
    images: list[str] = Field(default_factory=list,max_length=1000)
    page: int = Field(default=1,ge=1,le=10000)


DECLARE = '确认参考实物编号真实，待处理图片中没有参考实物的重复采集'
STOP = re.compile(r'(?:停止当前自动标注|停止自动标注|取消正在运行的自动标注|停止当前自动标注任务)(?: #([a-f0-9]{32}))?[。！!]?')
# Exact button payloads and offline conveniences. They never select a model toolkit.
SHORT = {
    '开始自动标注':dict(operation='start'),'自动标注剩余图片':dict(operation='start'),
    '全部图片都处理一下':dict(operation='start'),'处理刚才选择的数据':dict(operation='start',scope='chosen'),
    '只处理这个文件夹':dict(scope='keep'),'只处理这几张图片':dict(scope='chosen'),
    '自动标注当前页':dict(scope='page'),'自动标注全部匹配结果':dict(scope='matches'),
    '自动标注当前图片':dict(scope='current'),'自动标注整个项目':dict(scope='project'),
    '自动标注当前导入批次':dict(operation='start',scope='intake'),'有哪些自动标注方案':dict(operation='capabilities'),
    '使用 SAM 自动分割':dict(method='sam',use_reference=False), '使用已确认的图片类别':dict(source='expected'),
    '使用刚才的参考轮次':dict(use_reference=True),'使用刚才的参考轮次开始标注':dict(use_reference=True),
    '不使用参考样本':dict(use_reference=False),'每张图只有一个主体':dict(single=True),
    '每张图片只有一个主要物体':dict(single=True),'一张图可能有多个物体':dict(single=False),
    '使用内部取样提纯':dict(method='interior',use_reference=False),'使用人工参考样本提纯':dict(method='samples',use_reference=True),
    '恢复默认设置':dict(operation='defaults'),'调整自动标注方案':dict(operation='adjust'),
    '保留原来的轮廓':dict(operation='verify'),'重新核验本次自动标注结果':dict(operation='verify',scope='task'),
    '重新分割已选图片':dict(operation='resegment',method='sam',single=False,use_reference=False),
}
TASK = {'查看当前任务':'progress','查看任务进度':'progress','现在处理到哪里了':'progress','还有多少张':'progress',
        '自动标注完成了吗':'progress','哪些图片失败了':'errors','为什么失败':'errors','查看失败原因':'errors',
        '有多少张没有检测到目标':'empty','查看本次自动标注结果':'results','重试失败项':'retry_failed','只重试失败图片':'retry_failed',
        '重新处理未检出图片':'retry_empty','重新处理没有检测到目标的图片':'retry_empty','继续未尝试图片':'resume'}
DEFAULTS = dict(operation='start',source='auto',method='sam',use_reference=False,
                single=False,radius=1,density=8,minimum=16)
PLAN_PROMPT = """单波段自动筛选阈值用 method=screen，目标明暗 polarity 默认 auto。剪边或去边用 radius。只改明确字段。范围默认 keep，全部匹配 matches，当前页 page，已选 chosen，当前批次 intake。部分图片列举 images 原名或 D 编号，目录用 directory，临时排除用 exclude，类别完整列在 categories。每图一个类别，可有多个物体。categories 仅筛范围，明确整批同类才填 image_class。仅明确要求必须有预期类别才用 source=expected。复用轮廓用 verify，重新分割用 resegment，单物体 single=true，边缘内缩 radius 0..10。"""
TASK_PROMPT = """任务重试区分失败、未检出和未尝试，指定成员用 retry_members。重试仅预览。用户可直接要求停止当前自动标注，收到终态回执后才能称已停止。"""


TASK_CONTROL = re.compile(r'(重试失败项|重新处理未检出图片|继续未尝试图片|重新核验本次自动标注结果) #([a-f0-9]{32})')


def offline_choice(turn):
    from . import automatic_chat
    if turn.text.strip(' 。！!') in automatic_chat.RESULTS | automatic_chat.PROGRESS:
        return 'automatic.task',dict(action='results' if turn.text.strip(' 。！!') in automatic_chat.RESULTS else 'progress')
    parsed = automatic_chat.parse(turn.text,turn.state)
    if parsed is not None:
        if parsed.get('radius',0)>10:
            raise invalid('剪边可设为 0 至 10 像素，例如“剪边 2 像素”。')
        if not 4<=parsed.get('minimum',16)<=10000:
            raise invalid('最小区域可设为 4 至 10000 像素。')
        return 'automatic.plan',parsed
    text = turn.text.strip(' 。？！!?')
    if control := TASK_CONTROL.fullmatch(text):
        text = control[1]
    if match := re.fullmatch(r'(?:自动标注[，, ]*)?(?:整图|全部图片|整批)(?:类别为|标为|设为|指定为)\s*([^、，,。]+)',text):
        return 'automatic.plan',dict(source='manual',image_class=match[1].strip())
    if text in TASK and TASK[text] not in ('progress','results','errors','empty'):
        return 'automatic.task',dict(action=TASK[text])
    if text in SHORT:
        return 'automatic.plan',SHORT[text]
    if (turn.state.auto_draft or turn.state.chosen_round) and re.fullmatch(
            r'(?:只|仅)处理\s*[a-zA-Z0-9_.＋+-]+(?:\s*(?:和|及|、|,|，)\s*[a-zA-Z0-9_.＋+-]+)*',text) and not re.search(
            '图片|目录|文件夹|当前|剩余|匹配|张|选择|本页|[Dd][0-9]+',text):
        return 'automatic.plan',dict(categories=[s.strip() for s in re.split(r'和|及|、|,|，',text[3:])])
    if text=='边缘处理得干净一点':
        return 'automatic.plan',dict(radius=min(10,(turn.state.auto_draft or {}).get('config',DEFAULTS)['radius']+1))
    if text in ('重新核验这些图片','使用新的参考轮次重新核对','不重新分割，只重新检查光谱'):
        return 'automatic.plan',dict(operation='verify')
    if text in ('下一页','上一页') and turn.state.view.get('tool')=='automatic.task':
        if (progress(turn.service,turn.sid) or {}).get('job_ref')!=turn.state.view.get('job_ref'):
            raise invalid('任务已变化，请重新查询。')
        args = turn.state.view['args']
        return 'automatic.task',dict(args,page=max(1,args['page']+(1 if text=='下一页' else -1)))
    return None


def progress(service,sid,*,request_id=None):
    service.require_active(sid)
    epoch = service.annotation_epoch
    row = service.preparation.read(None,owner=sid,request_id=request_id)
    return present_progress(service, sid, epoch, row)


def present_progress(service, sid, epoch, row):
    if row:
        from .automatic_chat import review_images
        if (row.get('ready') or row.get('empty')) and row['status'] not in ACTIVE:
            ready, missing, saved = review_images(service,sid,row)
            row = dict(row, images=ready, missing_images=missing, saved_images=saved, review_saved=len(saved))
        state = service.annotation_dialogue.get(sid) or session_state(service,sid)
        control = state.control
        if control and control[0]==row['job_ref']:
            service.require_active(sid,epoch)
            return dict(row,control_ref=control[1])
        with LOCK:
            service.require_active(sid,epoch)
            if not state.control or state.control[0]!=row['job_ref']:
                state.control = (row['job_ref'],uuid4().hex)
            return dict(row, control_ref=state.control[1])
    return row


def owned_job(turn):
    current = turn.service.preparation.read(None, owner=turn.sid)
    if turn.prepared and current != turn.expected_task:
        raise invalid('任务已变化，请重新核对。')
    if not current:
        raise invalid('本会话没有已提交的自动标注任务。')
    with connect_database(turn.service.database) as db:
        project = projects.current(db)
        job = turn.service.preparation._load(project,current['job_ref'])
        if not set(job['request']['cube_ids'])<=reference_dialogue.allowed(db,turn.sid):
            raise projects.denied()
    return job


def image_ids(turn,rows,requested):
    values = {r['cube_id'] for r in rows}
    found = []
    codes = set(re.findall(r'(?<![a-z0-9])d[0-9]+(?![a-z0-9])',turn.text.casefold()))
    if codes!={s.casefold() for s in requested if re.fullmatch(r'D[0-9]+',s,re.I)}:
        raise invalid('请完整指定本次图片编号，不能遗漏或推测。')
    for item in requested:
        if not item or folders.norm(item) not in mentioned(turn.text,[item]):
            raise invalid('请明确列出图片名称或当前数据列表编号。')
        if re.fullmatch('D[0-9]+',item,re.I):
            hits = [r['id'] for r in turn.memory.get('dataset_catalog',[]) if r['index']==int(item[1:])]
            if not re.search(r'(?<![a-z0-9])'+re.escape(item)+r'(?![a-z0-9])',turn.text,re.I):
                hits = []
        else:
            hits = [r['cube_id'] for r in rows if folders.norm(r.get('display_name',''))==folders.norm(item)]
        if len(hits)!=1 or hits[0] not in values or hits[0] in found:
            raise invalid('图片不存在、重名、重复或超出范围，请先查询再明确选择。')
        found.append(hits[0])
    return set(found)


def directory_ids(rows,value):
    if re.fullmatch('D[0-9a-f]{24}',value):
        ids = {value} & {r['directory_ref'] for r in rows}
    else:
        ids,question = _directories(rows,SimpleNamespace(directory=value,page=1,all_same_name=False),'自动标注')
        if question:
            raise invalid('目录重名，请指定相对目录或目录引用。'+'、'.join(
                question[f'directory_{i}_ref'] for i in range(1,question['page_count']+1)))
    if not ids:
        raise invalid('指定目录不在本次范围中，请重新查询。')
    return ids


def resolve_root(turn,db,args,draft):
    service,sid = turn.service,turn.sid
    store = turn.selections
    scope = args.scope
    memory = turn.memory
    chosen = memory.get('annotation_chosen')
    browse = memory.get('annotation_selection')
    text = annotation_text(turn.text)
    requested_scope = explicit_scope(text)
    if requested_scope and scope not in ('keep',requested_scope):
        raise invalid('指定的图片与方案范围不一致，请明确选择当前图片、当前页或已选范围。')
    scope = requested_scope or scope
    if re.search('这几张|这些图|这些数据|刚才那些',text) and scope not in ('page','matches') and not args.images:
        if not chosen or browse and browse['selection_ref']!=chosen['selection_ref'] and not browse.get('choice'):
            raise invalid('请明确选择当前页、全部匹配结果或刚才已选范围。')
    if scope=='keep' and draft:
        if not chosen or memory.get('annotation_scope_expired'):
            raise invalid('原操作范围已失效，请明确重新选择。')
        if chosen and chosen['selection_ref']!=draft['selection']:
            raise invalid('所选图片已变化，请明确指定新范围并重新预览。')
        turn.basis = (draft['root'], draft['selection'])
        return resolve_selection(db,store,sid,draft['root'],check=turn.check)
    if scope=='keep':
        if chosen:
            scope='chosen'
        elif memory.get('annotation_scope_expired') or browse:
            raise invalid('原操作范围失效或仅浏览过查询结果，请重新选择图片。')
        elif turn.intake.get('imported_ids') and turn.intake.get('stage')=='imported' and re.search(
                '导入批次|本批|整批|剩余图片|刚导入|^开始自动标注[。！!]?$', text):
            scope='intake'
        else:
            raise invalid('请明确选择图片、当前导入批次或整个项目。')
    if scope=='chosen':
        if not chosen or memory.get('annotation_scope_expired'):
            raise invalid('请先明确选择当前页、全部匹配结果或指定图片。')
        turn.basis = (chosen['selection_ref'],)
        return selected_range(db,service,sid,memory,scope,turn.check,store=store)
    parent = None
    if scope in ('page','matches'):
        if requested_scope != scope:
            raise invalid('请先查询并指定当前页或全部匹配。')
        parent,rows = selected_range(db,service,sid,memory,scope,turn.check,store=store)
        turn.basis = (parent.ref,)
        origin = parent.origin
    else:
        requested = None
        kind = 'session' if turn.machine.tools.work else 'project'
        if scope == 'failed':
            job = owned_job(turn)
            if job['status'] in ACTIVE or args.operation != 'start' or not args.method:
                raise invalid('请在原任务结束后单独预览失败图片的新参数。')
            requested = [r['cube_id'] for r in job['items'] if r['status'] == 'failed']
            if not requested:
                raise invalid('原任务没有失败图片，不扩大范围。')
        elif scope=='task':
            if not re.search('本次.*(?:自动标注|任务)|任务.*(?:结果|图片)',text):
                raise invalid('请明确指定本次任务结果。')
            job = owned_job(turn)
            if job['status'] in ACTIVE:
                raise invalid('请在任务结束后重新核验。')
            requested = [r['cube_id'] for r in job['items'] if r['status']=='ready']
        elif scope=='current':
            current = current_image(turn.machine.tools.annotation_workspace,memory)
            if not current or requested_scope != 'current':
                raise invalid('请先在工作台指定当前图片。')
            requested = [current]
        elif scope=='project':
            if not re.search('当前项目|整个项目|全项目|项目中|项目内|本项目',text) or turn.machine.tools.work:
                raise invalid('请明确说明是否处理当前项目内的图片。')
        elif scope=='intake':
            if not args.images and not args.directory and not re.search('导入批次|本批|这批图片|整批|剩余图片|刚导入|单波段|^开始自动标注[。！!]?$',text):
                raise invalid('请明确选择当前批次或操作范围。')
            kind='intake'
        if requested==[]:
            raise invalid('没有可供重新核验的结果。')
        origin,rows = read_rows(db,sid,kind=kind,requested=requested,check=turn.check)
    if not rows:
        raise invalid('范围为空，请重新查询。')
    root = store.freeze(origin,rows,filters=(),parent=parent,choice='members',page=1,page_size=5)
    return root,rows


def select_rows(turn,db,rows,args):
    text = turn.text
    chosen = rows
    if re.search(r'(?<![a-z0-9])D[0-9]+(?![a-z0-9])',text,re.I) and not args.images:
        raise invalid('请逐一明确要处理的图片编号。')
    if args.directory or args.exclude:
        for field in ('directory','exclude'):
            value = getattr(args,field)
            if not value:
                continue
            if value not in text or folders.norm(value) not in mentioned(text,[value]):
                raise invalid('请明确写出目录相对名称或目录引用。')
            ids = directory_ids(rows,value)
            chosen = [r for r in chosen if (r['directory_ref'] in ids)==(field=='directory')]
    elif re.search('文件夹|目录',text) and not re.search('按目录|目录类别|目录赋类|目录来源',text):
        current = next((r for r in rows if r['cube_id']==turn.memory.get('selected_cube_id')),None)
        if not current or not re.search('这个文件夹|这个目录|当前目录',text):
            raise invalid('请先指定唯一目录名或目录引用。')
        chosen = [r for r in chosen if r['directory_ref']==current['directory_ref']]
    if args.categories:
        valid = [(r['folder'] or {}).get('name','') for r in chosen]
        names = {folders.norm(n) for n in args.categories}
        if not all(names) or names!=mentioned(text,valid):
            raise invalid('请明确列出当前预期类别的完整名称。')
        chosen = [r for r in chosen if folders.norm((r['folder'] or {}).get('name','')) in names]
    if args.images:
        names = _names(db,chosen)
        ids = image_ids(turn,[dict(r,display_name=names[r['cube_id']]) for r in chosen],args.images)
        chosen = [r for r in chosen if r['cube_id'] in ids]
    if not chosen or len(chosen)>1000:
        raise invalid(f'本次范围 {len(chosen)} 张，请选择 1 至 1000 张，不会截断或改用其他范围。')
    return chosen


def scheme_for(config):
    method = config['method']
    if method=='screen':
        return schemes.screened('manual' if config['source']=='manual' else 'folder_spectral',
            polarity=config.get('polarity','auto'),minimum=config['minimum'],single=config['single'])
    if method=='brush':
        raise invalid('目标笔画需要在标注工作台绘制，请完成绘制后使用工作台的提纯方案。')
    if method=='preset':
        return schemes.preset('folder_spectral')
    if method=='previous':
        return schemes.freeze(config['previous'],'folder_spectral')
    plan = schemes.template('folder_spectral')
    if method in ('interior','samples'):
        plan.update(id='sam_purify',name='SAM + 光谱提纯')
        plan['steps'][2] = dict(id='sam_purify',version='1',params=dict(source=method))
        plan = schemes.freeze(plan,'folder_spectral')
    return plan


PARAMETERS = {
    'minimum': ('min_pixels', '最小面积', '像素'),
    'radius': ('edge_trim_radius', '内缩半径', '像素'),
    'density': ('points_per_side', '搜索密度', '点/边'),
}


PARAMETER_NAMES = {'minimum': '最小面积|最小区域|最小像素', 'radius': '内缩|半径|剪边|去边|裁边',
                   'density': '搜索密度|每边点数'}


def parameter_issues(request, raw):
    """The executable AutoStart schema, not a second table of numeric bounds."""
    issues = []
    text = annotation_text(request.text)
    numbers = re.findall(r'(?<![\da-zA-Z.])[-+]?\d+(?:\.\d+)?(?![\d.])', text)
    changed = set(raw) & PARAMETERS.keys()
    stated = {k for k, pattern in PARAMETER_NAMES.items() if re.search(pattern, text)}
    draft = request.state.auto_draft if request.before and request.before.kind == 'automatic' else None
    if not stated and draft and draft.get('last_parameter') and not re.search('第|编号|文件|目录|类别|批次', text):
        stated.add(draft['last_parameter'])
    if not stated and len(changed) == 1 and not re.search('第|编号|文件', text):
        stated = changed
    for field, (source, label, unit) in PARAMETERS.items():
        spec = describe_field(AutoStart, source, field, label, unit)
        bounds = spec.constraints
        value = raw.get(field)
        literal = numbers[0] if len(numbers) == 1 and field in stated else None
        if len(numbers) > 1 and field in stated:
            match = re.search(r'(?:' + PARAMETER_NAMES[field] + r')[^\d,，。；+-]{0,10}([-+]?\d+(?:\.\d+)?)', text)
            if match:
                literal = match[1]
        if literal is not None:
            if len(literal) > 16:
                issues.append(Issue(field, 'annotation_range', label + '超出整数范围').details(spec))
                continue
            explicit = float(literal) if '.' in literal else int(literal)
            if value != explicit or type(value) != type(explicit):
                if type(explicit) is int and (explicit in bounds.choices if bounds.choices else
                                              bounds.minimum <= explicit <= bounds.maximum):
                    spec.specified = explicit
                    issues.append(Issue(field, 'explicit_value', label + '须保留用户指定的数值').details(spec))
                    continue
                value = explicit  # Explain the actual user value even if the model substituted a suggestion.
        if value is None:
            continue
        if type(value) is int and (value in bounds.choices if bounds.choices else
                                   bounds.minimum <= value <= bounds.maximum):
            continue
        options = None
        if type(value) is int:
            spec.specified = value
            legal = bounds.choices or (bounds.minimum, bounds.maximum)
            nearest = min(abs(x-value) for x in legal)
            options = Recommendation(tuple(x for x in legal if abs(x-value) == nearest),
                                     '距离指定值最近的合法取值', limitation='未比较标注效果')
        issues.append(Issue(field, 'annotation_range', label + '需为范围内的整数', options).details(spec))
    if not issues and len(stated) == 1 and len(numbers) == 1 and draft and not re.search(
            r'范围|类别|整批|目录|图片|主体|物体|参考|核验|分割|取样|SAM|单波段|目标', text, re.I):
        if (set(raw) - stated - {'operation', 'scope', 'question'} or raw.get('scope', 'keep') != 'keep'
                or raw.get('operation', 'adjust') != 'adjust'):
            raise invalid('单项调整须保留原范围、处理方法和其他参数，请只修改所指字段。')
    return issues


def configuration(turn,args,draft):
    config = deepcopy(draft['config'] if draft and args.operation!='defaults' else DEFAULTS)
    changed = args.model_fields_set & PARAMETERS.keys()
    turn.last_parameter = next(iter(changed)) if len(changed) == 1 else None
    if args.operation == 'defaults' and (changed or any(re.search(p, turn.text) for p in PARAMETER_NAMES.values())):
        raise invalid('单个参数恢复默认请用调整操作，仅清空该字段。')
    if args.operation in ('start','verify','resegment'):
        config['operation'] = args.operation
    fields = args.model_fields_set
    if (args.operation == 'defaults' or any(getattr(args, k) is None for k in fields)) and not (
            turn.ui_action or re.search('默认|清空|重置|恢复', turn.text)):
        raise invalid('未改动的参数请省略。恢复默认或清空设置需要明确指定。')
    if any(k in fields and not getattr(args, k) for k in ('categories', 'images', 'directory', 'exclude')):
        raise invalid('清空范围筛选需要明确重新选择图片，不会扩大原范围。')
    for key in ('source','method','single','radius','density','minimum','use_reference'):
        if key in fields:
            value = getattr(args, key)
            config[key] = DEFAULTS[key] if value is None else value
            if key in ('density','radius','minimum','single'):
                config[key+'_set'] = value is not None
    if 'method' in fields:
        config.pop('previous', None)
        config['explicit_method'] = args.method is not None
    if 'source' in fields or 'image_class' in fields:
        config.pop('folder_batch', None)
        if args.source != 'manual' or 'image_class' in fields:
            config.pop('image_class', None)
            config.pop('image_label_id', None)
        if 'image_class' in fields and not args.image_class and 'source' not in fields:
            config['source'] = DEFAULTS['source']
    if 'polarity' in fields:
        if config['method']!='screen':
            raise invalid('目标明暗只用于单波段方案，请先选择“自动筛选单波段阈值”。')
        config['polarity'] = args.polarity or 'auto'
    if config['method']=='screen' and 'density' in fields:
        raise invalid('单波段方案不使用 SAM 搜索密度。')
    if args.method=='previous':
        previous = owned_job(turn).get('scheme')
        if not previous or not schemes.uses_index(previous):
            raise invalid('本会话没有可复用的光谱指数方案，请先在工作台选择并校准方案。')
        previous['class_source']='folder_spectral'
        previous['steps'][3]['id']='folder_spectral'
        config['previous'] = previous
    if args.method=='preset' and not re.search('鸡蛋|透射|亮环|暗区',turn.text):
        raise invalid('此预设仅适用于透射亮环内暗区，请说明实际成像条件。')
    if args.method == 'samples' and 'use_reference' not in fields:
        config['use_reference'] = True
    if args.use_reference and 'method' not in fields and config['method'] == 'sam':
        config['method'] = 'samples'
    if config['method'] == 'samples' and not config['use_reference']:
        raise invalid('人工样本提纯依赖参考轮次。关闭参考时请同时指定普通 SAM 或内部取样。')
    if config['method'] in ('previous','preset') and changed:
        raise invalid('指数方案不使用 SAM 面积、密度或内缩设置，请先选择 SAM 分割。')
    if args.image_class:
        if args.image_class not in turn.text or args.source not in ('manual',None):
            raise invalid('请明确指定整批图片使用的一个类别。')
        config.update(source='manual', image_class=args.image_class)
    if config['source']=='manual' and not config.get('image_class'):
        raise invalid('请先指定图片类别，例如“整批标为 PP”。')
    if config['operation']=='verify' and config['method'] in ('previous','preset','screen'):
        raise invalid('只重新核验需要原始 SAM 轮廓，无法更换为指数分割。')
    if config['operation']=='resegment':
        if (args.operation == 'resegment' and not re.search('重新分割|重新生成轮廓',turn.text)
                or re.search('不.*分割|保留.*轮廓',turn.text)):
            raise invalid('需要明确说明重新分割，并单独确认。')
        if config['use_reference'] or config['method']!='sam' or config['single']:
            raise invalid('重新分割只能单独生成普通轮廓，请明确回复“重新分割已选图片”。')
    if config['use_reference'] and config['method']!='samples':
        raise invalid('仅人工参考样本提纯使用参考轮次。')
    return config


def remember_range(turn,root,rows,members,config,description):
    store = turn.selections
    targets = [r for r in rows if r['cube_id'] in members]
    if not targets:
        return None
    actual = root if len(targets)==len(root.members) else store.freeze(root.origin,targets,filters=(),
        parent=root,choice='members',page=1,page_size=5)
    summary = dict(selection_ref=actual.ref,scope=actual.origin.description,description=description,
                   total_count=len(targets),choice='members',page=1,page_size=5,page_count=min(5,len(targets)),ambiguous=False)
    turn.range = root, actual
    turn.chosen = summary
    turn.state.auto_draft = dict(config=config, root=root.ref, selection=actual.ref,
                                 description=description, views=turn.views, last_parameter=turn.last_parameter)
    return actual


def check_reference(turn,config,selection):
    if not config['use_reference']:
        return None
    # The immutable round and the exact execution selection, never the browse page.
    result = reference_dialogue.selected_round(turn.service,turn.sid,selection,check=turn.check,
                                                candidate=turn.range[1] if turn.range else None)
    q = result['qualification']
    if q['purification'] and config['method']=='sam' and not config.get('explicit_method'):
        config['method']='samples'
    return result


def build(turn,db,config,rows,request_id,*,reference=None):
    prep = turn.service.preparation
    project = projects.current(db)
    mode = 'expected'
    folder_batch = None
    if config['source']=='directory':
        batches = list(db.execute("""SELECT id FROM folder_batch WHERE project_id=? AND mode=? AND undone IS NULL
            AND json_extract(receipt,'$.spectral_scope')=?""",
            (project,folders.SPECTRAL,folders.digest([r['cube_id'] for r in rows]))))
        if len(batches)!=1:
            raise invalid('请先在工作台确认与当前有序范围一致的目录光谱关联，或使用预期类别。')
        folder_batch = config['folder_batch'] = batches[0][0]
        mode = folders.SPECTRAL
    resegment = config['operation']=='resegment'
    if config['source']=='manual':
        matches = [r[0] for r in db.execute(
            'SELECT id,code,name FROM label WHERE project_id=? AND deleted_at IS NULL AND is_background=0',(project,))
            if config['image_class'] in (r[1],r[2])]
        if len(matches)!=1 or config.get('image_label_id',matches[0])!=matches[0]:
            raise invalid('请指定当前项目中唯一的前景类别名称或编码。')
        config['image_label_id'] = matches[0]
        mode = None
        if config['method'] not in ('sam','screen') or (config['method']=='sam' and config['single']):
            raise invalid('整批指定类别时，请选择普通 SAM 或单波段方案。')
    if resegment:
        mode,folder_batch = None,None
    plan = schemes.template('manual') if mode is None and config['method']!='screen' else scheme_for(config)
    bindings = dict(db.execute('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=?',
                               (turn.sid,))) if turn.machine.tools.work else None
    report = preflight.collect(prep,db,rows,config,plan,turn.check,views=turn.views,bindings=bindings)
    members = report['members']
    ids = list(members)
    if not ids:
        return report,None
    if folder_batch and len(rows)!=len(ids):
        raise invalid('目录批次含受保护或不可用图片，请先在工作台核对实际范围。')
    return prepare_request(db,config,request_id,report,mode,folder_batch,plan,reference)


def prepare_request(db,config,request_id,report,mode,folder_batch,plan,reference):
    members = report['members']
    ids = list(members)
    resegment = config['operation']=='resegment'
    first = next(iter(members.values()))
    if config['operation']=='verify' and not config.get('single_set'):
        prior = {m['prior_single'] for m in members.values()}
        if len(prior)>1:
            raise invalid('原任务包含不同主体设置，请分别选择图片，或明确本次使用单主体还是多主体。')
        config['single'] = first['prior_single']
    token = reference['reference_id'] if reference else None
    schema = StoredAutoStart if first['cache'] else AutoStart
    request = PrepareStart(request_id=request_id,method='sam',cube_ids=ids,mode=mode,folder_batch=folder_batch,
        single_object=config['single'] and mode is not None,scheme=None if resegment else plan,
        sam=schema(revision=0,view=SamView.model_validate(first['view']),edge_trim_radius=first['radius'],
                      image_label_id=config.get('image_label_id'),
                      points_per_side=first['density'],
                      min_pixels=first['minimum'],reference_id=token,resegment=resegment))
    if mode and (reference or not config['use_reference']):
        library = references.load(db,token) if token else None
        class_binding.scope(db,ids,mode,folder_batch,library,schemes.purification(plan))
    return report,request


def preview(turn,args):
    from . import automatic_chat
    guide = automatic_chat.guiding(turn,args)
    if turn.before and turn.before.data.get('retry') and guide:
        raise invalid('请先取消重试方案。')
    if guide=='scope':
        with connect_database(turn.service.database) as db:
            return automatic_chat.prompt(turn,guide,projects.current(db))
    if sam_transfer.requested(turn.text, turn.machine.tools):
        return sam_transfer.preview(turn, args)
    if args.scope=='trial' or 'sam_trial_letter' in args.model_fields_set:
        raise invalid('请明确要带入的 SAM 方案和范围。')
    if args.operation=='capabilities':
        available = turn.service.automatic.sam.status()['available']
        return dict(stage='catalog',kind='automatic',message=('SAM 本地可用。' if available else 'SAM 运行库或权重不可用。')+
            sam_transfer.CAPABILITIES)
    if args.operation=='clarify':
        raise invalid('请说明本次范围或需要调整的设置。')
    text = annotation_text(turn.text)
    if args.scope != 'failed' and re.search('重试|未尝试|重新处理未检出', text):
        raise invalid('请从原任务预览重试范围，不能将重试改为新批次。')
    instruction = re.sub(r'(?:不要|不用|暂不|先不|别|不)保存(?:标注)?','',text)
    if args.operation == 'adjust' and turn.before and args.model_fields_set & PARAMETERS.keys():
        instruction = instruction.rstrip('？?')
    if not instruction.strip(' ，,。') or re.search(QUESTION+r'|不要|不用|禁止|暂不|先不|别再|取消|仅查看|只查看|不想|不做|不执行',instruction):
        raise invalid('未更改自动标注方案，请明确本次要预览的动作和范围。')
    named = explicit_scope(text)
    if (args.method=='screen' and not turn.state.auto_draft and not named and args.scope=='keep'
            and not turn.memory.get('annotation_chosen') and not turn.memory.get('annotation_selection')
            and turn.intake.get('stage')=='imported'):
        args = args.model_copy(update={'scope':'intake'})
    if named and args.scope=='keep':
        args = args.model_copy(update={'scope':named})
    if args.operation=='resegment' and not re.search('重新分割|重新生成轮廓',text):
        raise invalid('重新分割需要本轮明确提出，并在预览后确认。')
    if re.search('只处理|仅处理|只标注|只对|指定图片|前.{1,5}张|第.{1,5}张',text) and (
            not args.images and not args.categories and not args.directory
            and not re.search('这个文件夹|这个目录|这几张|这些图|刚才选择|已选|当前页|本页|当前图|全部匹配|剩余',text)):
        raise invalid('请指定完整类别、目录引用或先选择具体图片。')
    if re.search('只处理|仅处理|只标注',text) and re.search('前.{1,5}张|第.{1,5}张',text) and not args.images:
        raise invalid('请指定图片编号或先冻结选择，不会按不明确的顺序处理。')
    if re.search('排除',text) and (not args.exclude or re.search('不.*排除|取消排除',text)):
        raise invalid('请明确要暂时排除的唯一目录。')
    if re.search('不重新分割|只重新(?:检查|核对|核验)|只核验|原来.*轮廓|重新核验|重新核对|重新检查.*光谱|补充.*重新检查',text):
        args = args.model_copy(update={'operation':'verify'})
    if turn.before and turn.before.data.get('retry') and args.operation != 'start':
        raise invalid('重试沿用原任务配置。请先取消重试方案，再为所选图片单独预览。')
    draft = turn.state.auto_draft if turn.before else None
    if turn.before and turn.before.data.get('guide')=='scope' and not guide and args.scope=='keep' and not args.method:
        raise invalid('请先选择范围，例如“本批全部”。')
    if (turn.before and turn.before.data.get('guide')=='method' and not guide and not args.method
            and args.operation=='adjust' and not args.image_class):
        raise invalid('请先选方案，例如“自动筛选单波段阈值，剪边 2 像素”。')
    if draft and turn.before.data.get('sam') and args.operation not in ('start','defaults'):
        raise invalid('此方案已绑定试算参数。要改内缩或面积请先继续试算，再指定要用的方案。')
    if not draft and not args.method and args.operation == 'adjust' and args.model_fields_set & PARAMETERS.keys():
        if not re.search('标注|分割|SAM|单波段', text, re.I):
            raise invalid('没有有效的自动标注方案。请先选择范围并重新预览。')
    config = configuration(turn,args,draft)
    request_id = str(uuid4())
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        root,rows = resolve_root(turn,db,args,draft)
        rows = select_rows(turn,db,rows,args)
        if len(rows)!=len(root.members):
            root = turn.selections.freeze(root.origin,rows,filters=(),parent=root,choice='members',page=1,page_size=5)
        desc = root.origin.description
        if args.scope == 'failed':
            desc = '原任务失败图片（新参数预览）'
        if draft and args.scope=='keep' and (turn.memory.get('annotation_chosen') or {}).get('selection_ref')==draft['selection']:
            desc = draft['description']
        elif args.scope in ('chosen','keep') and turn.memory.get('annotation_chosen'):
            desc += ' · 已选范围'
        if args.categories:
            desc += ' · '+ '、'.join(clean(n) for n in args.categories[:6])
        if args.directory or args.exclude:
            desc += ' · '+('排除 ' if args.exclude else '')+clean(args.directory or args.exclude)
        if args.images or args.scope in ('page','matches','current','task'):
            desc += ' · '+{'page':'当前页','matches':'全部匹配','current':'当前图片','task':'本次已生成候选'}.get(args.scope,'指定图片')
        # Infer the refinement only from an actually selected local round.
        desc = desc[:180]
        turn.views = dict((draft or {}).get('views',{}))
        if guide=='method':
            remember_range(turn,root,rows,{r['cube_id'] for r in rows},config,desc)
            return automatic_chat.prompt(turn,guide,project,len(rows),desc)
        if config['method']=='brush':
            report = dict(members={},missing=0,skips={'请在标注工作台绘制目标笔画后执行提纯':len(rows)},
                          attention=[r['cube_id'] for r in rows if r['available'] and r['status']!='processing'][:8])
        else:
            report,request = build(turn,db,config,rows,request_id)
        names = _names(db,[dict(cube_id=c) for c in report['attention']])
        workbench = [dict(id=c,name=names[c]) for c in report['attention']]
    members = report['members']
    reasons = Counter(report['skips']).most_common()
    skips = [f'{clean(k)} {v} 张' for k,v in reasons[:10]]
    if len(reasons)>10:
        skips.append(f'其他原因 {sum(n for _,n in reasons[10:])} 张')
    if not members:
        note = (f"请求 {len(rows)} 张，当前没有可处理图片。"+'。'.join(skips[:6])+
                (f"。{report['missing']} 张请在工作台核对原轮廓，需要重新分割时须单独确认。" if report['missing'] else ''))
        if config['operation']=='start' and config['method'] in ('screen','sam','interior') and not config['use_reference']:
            # A failed change must not leave a previous executable plan on the screen.
            remember_range(turn,root,rows,{r['cube_id'] for r in rows},config,desc)
            # A saved reference can be rejected by the protection check first.
            # Changing the method cannot make any of these targets eligible.
            if reasons and set(report['skips']) <= {'已保存正式标注', '参考或测试样本保护'}:
                result = automatic_chat.prompt(turn,'scope',project)
                note = (f'这 {len(rows)} 张都已保存，不会重复标注。'
                        if '参考或测试样本保护' not in report['skips'] else '，'.join(skips)+'，不会重复标注。')
                result['message'] = note + '可换一个范围或取消。'
                turn.state.card.update(note=result['message'], issues=skips)
                return result
            result = automatic_chat.prompt(turn,'method',project,len(rows),desc)
            if any('缺少唯一图片类别' in reason for reason,_ in reasons):
                note = '图片还没有绑定类别。'
                if (turn.intake.get('stage') == 'imported' and turn.intake.get('mode') == 'unlabeled'
                        and turn.intake.get('imported_ids') and not turn.machine.tools.work):
                    note += '请先点「按文件夹绑定类别」，核对整个导入批次的映射。'
                    turn.state.card['mapping_intake_id'] = turn.intake['id']
                note += '如果整批只有一个类别，可直接指定。例如已建标签「咖啡豆」时，回复“整批标为 咖啡豆”。'
                turn.state.card['note'] = note
            result['message'] = note
            return result
        return dict(stage='blocked',kind='automatic',total=0,skipped=len(rows),message=note)
    if draft and not turn.before.data.get('guide') and args.scope == 'keep' and args.operation == 'adjust' and args.model_fields_set & PARAMETERS.keys():
        original = turn.before.data['report']['members']
        if (list(members) != list(original) or any(
                member[key] != original[cube][key] for cube, member in members.items()
                for key in ('hash', 'stamp', 'proof', 'cache', 'profile'))):
            raise invalid('可处理范围或来源已变化，无法仅修改参数。请核对原方案并重新预览。')
    actual = remember_range(turn,root,rows,members,config,desc)
    blocked = ''
    reference = None
    if config['use_reference']:
        try:
            reference = check_reference(turn,config,actual.ref)
        except DataError as exc:
            turn.check()
            blocked = clean(exc.payload.detail)
    if reference:
        with connect_database(turn.service.database) as db:
            db.execute('BEGIN')
            request.sam.reference_id = reference['reference_id']
            library = references.load(db,request.sam.reference_id)
            try:
                class_binding.scope(db,list(members),request.mode,request.folder_batch,library,
                                     schemes.purification(request.scheme))
            except DataError as exc:
                blocked = clean(exc.payload.detail)
    if reference and not reference['qualification']['purification']:
        blocked = '参考轮次不适用于轮廓提纯'
    independent = bool(request.sam.reference_id)
    label = {'verify':'仅复用原始轮廓重新核验','start':'自动标注','resegment':'重新分割'}[config['operation']]
    note = (f"{desc}，请求 {len(rows)} 张，可执行 {len(members)} 张，跳过 {len(rows)-len(members)} 张。"
            f"复用原始轮廓 {report['reused']} 张，重新计算 {len(members)-report['reused']} 张。"
            "同一图内的所有物体使用同一类别。")
    if report['missing']:
        note += f"其中 {report['missing']} 张需单独确认重新分割，本次保留原结果。"
    if blocked:
        note += ' 暂不能开始。'+blocked+'。请更换参考轮次或选择普通 SAM 分割。'
    details = [request.scheme['name'] if request.scheme else 'SAM 重新分割',
        '每图一个主体' if config['single'] else '允许多个物体',
        {'samples':'人工前景提纯','interior':'内部取样提纯'}.get(config['method'],'使用方案原有边缘处理'),
        f"边缘内缩 {config['radius']} px，最小区域 {config['minimum']} px，搜索密度 {config['density']}（已有轮廓沿用原视图和密度）",
        ('已确认目录关联' if request.folder_batch else '整批图片类别为 '+clean(config['image_class'])
         if config.get('image_class') else '使用每张图片已确认的唯一类别')]
    if schemes.uses_index(request.scheme):
        details[3] = '使用方案自带的指数、阈值与区域筛选参数，不执行 SAM 搜索。'
    elif config['operation']=='verify':
        radii = sorted({m['radius'] for m in members.values()})
        minima = sorted({m['minimum'] for m in members.values()})
        details[3] = (f'沿用逐图视图和搜索密度。边缘内缩 {radii[0]}–{radii[-1]} px，'
                      f'最小区域 {minima[0]}–{minima[-1]} px。只读取原始轮廓。')
    if config['method']=='screen':
        polarity = {'auto':'自动判断明暗','bright':'亮目标','dark':'暗目标'}[config.get('polarity','auto')]
        details[2:4] = [f"逐图筛选 · Otsu 阈值 · {polarity}",
                        f"剪边 {config['radius']} px · 最小区域 {config['minimum']} px"]
    if blocked and turn.state.chosen_round:
        details.append('可从参考轮次列表重新预览原轮次的可用样本。')
    if reference:
        q=reference['qualification']
        details.append(f"{reference_dialogue.round_number(reference['reference_id'])} · {q['examples']} 个区域，"
                       f"已登记 {reference['objects']} 件实物。"+reference_dialogue.qualification(q))
    simple = config['operation']=='start' and not config['use_reference'] and config['method'] in ('screen','sam','interior')
    if simple:
        note = f"{desc} · 处理 {len(members)} 张"
        if len(rows)!=len(members):
            note += f" · 跳过 {len(rows)-len(members)} 张"
        if report['reused']:
            note += f" · 复用 {report['reused']} 张轮廓"
        if config['method']!='screen':
            details[2:4] = [f"剪边 {config['radius']} px · 最小区域 {config['minimum']} px · 搜索密度 {config['density']}"]
        if not config.get('image_class'):
            details[-1] = '沿用每张图片的类别'
    if config['method'] == 'screen' and (args.scope == 'failed' or 'polarity' in args.model_fields_set):
        details.append('极性决定目标明暗，改变极性会改变标注语义。请核对目标，不能仅凭连通域减少判断正确。')
    review = Review('automatic',dict(project=project,epoch=turn.epoch,boot=turn.service.boot_id,
        prior_task=(turn.expected_task or {}).get('job_ref'),
        root=root.ref,selection=actual.ref,config=deepcopy(config),request=request,reference=reference,
        report=report,blocked=blocked,independent=independent,declared=False),
        dict(title=label+'方案',note=note,lines=details,issues=skips,total=len(members),workbench=workbench,
             **(dict(chat_method=config['method'],trim=config['radius'],minimum=config['minimum'],single=config['single']) if simple else {}),
             independent=independent,blocked=bool(blocked),operation=config['operation']))
    if not blocked:
        turn.state.publish(review)
    return dict(stage='blocked' if blocked else 'preview',kind='automatic',total=len(members),skipped=len(rows)-len(members),
                message=(f"将处理 {len(members)} 张，剪边 {config['radius']} 像素。可继续调整，确认后开始。" if simple
                         else note+('' if blocked else ' 请核对方案后确认。')))


RETRY = {'retry_failed':('失败',{'failed'}),'retry_empty':('未检出',{'no_candidates'}),
         'resume':('未尝试',{'not_attempted','processing','pending'}),
         'retry_members':('指定图片',{'failed','no_candidates','not_attempted','processing','pending'})}
STATUS = dict(queued='已提交，等待执行',running='正在处理',canceling='已请求停止',canceled='已停止',
              interrupted='已中断',completed='已结束',failed='任务失败')


def summary(p):
    stage = p['status']
    label = STATUS[stage]
    if stage=='completed' and p['failed']:
        stage,label = ('failed','全部失败') if p['failed']==p['total'] else ('partial','部分失败')
    remaining = len(p['images']) if 'images' in p else p['ready']
    return dict(stage=stage,kind='automatic',receipt_ref=p['job_ref'],total=p['total'],
        ready=p['ready'],failed=p['failed'],empty=p['empty'],
        message=(f"{p['scheme']}，{label}。已处理 {p['done']}/{p['attempt']} 张。"
                 + (f"待核对 {remaining} 张。" if remaining else '')
                 + (f"未检出 {p['empty']} 张。" if p['empty'] else '')
                 + (f"失败 {p['failed']} 张。" if p['failed'] else '')))


def retry_snapshot(turn,job,ids):
    prep = turn.service.preparation
    req = job['request']
    token = req['sam'].get('reference_id')
    members = set(ids)
    if job['status'] in ACTIVE or not members or not members<=set(req['cube_ids']):
        raise invalid('请在任务结束后核对重试范围。')
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        prep._check_attempts(db,job)
        library = references.load(db,token) if token else None
        if library:
            if list(library['targets'])!=req['cube_ids'] or not {r['cube_id'] for r in library['examples']}<=reference_dialogue.allowed(db,turn.sid):
                raise invalid('参考目标或来源范围已变化。')
            reference_dialogue.check_sources(turn.service, db, turn.sid,
                                             {r['cube_id'] for r in library['examples']}, turn.check)
            references.check_permissions(db,library,req['cube_ids'])
            references.check_band_versions(db,library)
        if job.get('binding_version'):
            inputs = class_binding.scope(db,req['cube_ids'],req['mode'],req.get('folder_batch'),
                library,schemes.purification(job['scheme']))
            if any(inputs[r['cube_id']]!=r['binding_input'] for r in job['items']):
                raise invalid('原映射、波段或测量条件已变化。')
        bindings = {cube: digest for _, cube, digest in turn.members}
        verified,proof,checked = {},{},{}
        weights = prep.automatic._weights() if not schemes.uses_index(job['scheme']) else None
        for row in job['items']:
            turn.check()
            cube = row['cube_id']
            if token:
                references.verify_inputs(prep.automatic,db,cube,library,token=token,verified_examples=verified)
                digest,stamp = verified[db,token,cube]
            else:
                digest,stamp = prep.batch.engine.source_identity(cube,full=True)
            if turn.machine.tools.work and bindings.get(cube) != digest:
                raise invalid('重试成员与工作会话绑定的版本不符。')
            if digest!=row['source_hash'] or [list(s) for s in stamp]!=row['source_stamp']:
                raise invalid('原批次图片来源已变化，请重新规划。')
            if row['status']=='ready':
                prep._retained(job,row,verified=library)
            proof[cube] = preflight.fingerprint(db,cube,checked)
            if cube in members:
                if token:
                    references.check_start(db,cube,library,token,row.get('attempt_ref'))
                if proof[cube]!=row.get('attempt_state',row['admission']['proof']):
                    raise invalid('上次尝试后的候选或人工进度已经改变，不能沿用旧任务。')
                preflight.check_worker(db,prep.automatic,dict(row,attempt_guard=proof[cube]),
                                       StoredAutoStart.model_validate(req['sam']),job['scheme'],weights=weights)
        return dict(job=references.digest(job),proof=proof)


def task(turn,args):
    p = (turn.service.preparation.read(None, owner=turn.sid) if args.action in RETRY
         else progress(turn.service,turn.sid))
    if not p:
        raise invalid('本会话没有自动标注任务。')
    result = summary(p)
    if args.action=='progress':
        return result
    job = owned_job(turn)
    if job['job_ref']!=p['job_ref']:
        raise invalid('任务已更新，请重新查询。')
    items = job['items']
    if args.action in ('errors','empty'):
        rows = [r for r in items if r['status']==('failed' if args.action=='errors' else 'no_candidates')]
        page = (args.page-1)*6
        if page and page>=len(rows):
            raise invalid('本次查询已无更多图片。')
        turn.state.view = dict(tool='automatic.task',args=dict(action=args.action,page=args.page),job_ref=p['job_ref'])
        lines = [clean(r['display_name'])[:45]+' · '+clean((r.get('error') or {}).get('detail') or '未检出目标')[:85]
                 for r in rows[page:page+6]]
        if job.get('error') and args.action=='errors':
            lines.insert(0,clean(job['error']['detail']))
        result['message'] += f' 第 {args.page} 页。'+'。'.join(lines)+('。可回复“下一页”。' if page+6<len(rows) else '')
        return result
    if args.action=='results':
        from .automatic_chat import RESULTS
        text = turn.text.strip(' 。！!')
        if text in RESULTS:
            if p.get('saved_images') and ('已保存' in text or not p.get('images')):
                result.update(review_images=True, review_saved_images=True,
                              message=f"已保存 {len(p['saved_images'])} 张，可逐张查看、修正标注。")
                return result
            if p.get('images') and '已保存' not in text:
                result.update(review_images=True,
                              message=f"有 {len(p['images'])} 张候选图，请核对轮廓后确认保存。")
                return result
        with connect_database(turn.service.database) as db:
            db.execute('BEGIN')
            _,rows = read_rows(db,turn.sid,kind='session' if turn.machine.tools.work else 'project',
                               requested=job['request']['cube_ids'],check=turn.check)
        result['message'] += (f" 当前总览需核查 {sum(bool(r['needs_review']) for r in rows)} 张，"
            f"有草稿变更 {sum(bool(r['dirty']) for r in rows)} 张，"
            f"已有正式版本 {sum(bool(r['has_saved_version']) for r in rows)} 张。")
        return result
    text = annotation_text(turn.text)
    if not turn.ui_action and (re.search(QUESTION+'|'+DENY,text) or not re.search('重试|重新处理|继续|恢复|再试',text)):
        raise invalid('请明确要重试的成员或失败、未检出、未尝试范围。')
    if not args.images and re.search(r'第.{1,5}张|前.{1,5}张|后.{1,5}张|指定|部分|排除|目录|文件夹',text):
        raise invalid('请使用原任务中的图片编号明确列出重试范围。')
    label,statuses = RETRY[args.action]
    selected = image_ids(turn,items,args.images) if args.images else set()
    scope = explicit_scope(text)
    retry_selection = None
    if scope:
        if scope=='current':
            bounded = {current_image(turn.machine.tools.annotation_workspace,turn.memory)}
        else:
            with connect_database(turn.service.database) as db:
                db.execute('BEGIN')
                item,rows = selected_range(db,turn.service,turn.sid,turn.memory,scope,turn.check)
                retry_selection = (scope,item.ref)
                bounded = {r['cube_id'] for r in rows}
        if not bounded or None in bounded or not selected<=bounded:
            raise invalid('请核对原任务中的图片和所选范围。')
        if not selected:
            selected = {r['cube_id'] for r in items if r['status'] in statuses and r['cube_id'] in bounded}
            if not selected:
                raise invalid('所选范围内没有可重试的图片。')
    if (args.action=='retry_members' or re.search(r'(?<![a-z0-9])D[0-9]+(?![a-z0-9])|指定|这几张|这些图片',turn.text,re.I)) and not selected:
        raise invalid('请说明要重试的具体图片。')
    if ('失败' in text and statuses!={'failed'} or
            re.search('未检出|没有检测到',text) and statuses!={'no_candidates'} or
            re.search('未尝试|未执行',text) and args.action!='resume'):
        raise invalid('请分别选择失败、未检出或未尝试图片。')
    ids = [r['cube_id'] for r in items if r['status'] in statuses and (not selected or r['cube_id'] in selected)]
    if not ids:
        raise invalid(f'原任务在指定范围内没有{label}可重试图片，未扩大范围。')
    if selected and set(ids)!=selected:
        raise invalid('所选图片包含不可重试项，请核对范围。')
    snapshot = retry_snapshot(turn,job,ids)
    independent = bool(job['request']['sam'].get('reference_id'))
    note = (f"原批次 {len(items)} 张，本次只处理{label} {len(ids)} 张，其余 {len(items)-len(ids)} 张保持原记录。"
            f"准备就绪 {p['ready']} 张，失败 {p['failed']} 张，未检出 {p['empty']} 张，未尝试 {p['pending']} 张。")
    token = job['request']['sam'].get('reference_id')
    lines = [job['scheme']['name'],'保留原任务顺序、图片类别和轮廓设置。']
    chosen = set(ids)
    if any(r['admission']['cache'] for r in items if r['cube_id'] in chosen):
        lines.append('已绑定原始轮廓的成员仍严格复用，缓存失效时停止该图片。')
    if token:
        with connect_database(turn.service.database) as db:
            library = references.load(db,token)
        objects = len({reference_dialogue.declared(r) for r in library['examples']}-{''})
        lines.append(f"原参考轮次 {reference_dialogue.round_number(token)} · {len(library['examples'])} 个区域，已登记 {objects} 件实物。"
                     +reference_dialogue.qualification(references.qualification(library)))
    if selected:
        lines.extend(clean(r['display_name'])[:60] for r in items if r['cube_id'] in selected and len(lines)<10)
    review = Review('automatic',dict(project=job['project_id'],epoch=turn.epoch,boot=turn.service.boot_id,
        retry=job['job_ref'],retry_selection=retry_selection,ids=ids,snapshot=snapshot,request_id=str(uuid4()),blocked=False,
        independent=independent,declared=False),dict(operation='retry',title='重试'+label,note=note,
        lines=lines,issues=[],total=len(ids),independent=independent,blocked=False))
    turn.state.auto_draft = None
    turn.state.publish(review)
    return dict(stage='preview',kind='automatic',total=len(ids),message=note+'沿用原参数，尚未提交。确认开始重试吗？')


COMMANDS = {'确认开始':'start','确认开始自动标注':'start','确认重试':'retry','确认重新核验':'verify',
            '确认重新分割':'resegment','取消当前自动标注方案':'cancel'}
ACTION = re.compile(r'(?:(%s)[。，, ]*)?(%s)?(?: #([a-f0-9]{32}))?[。！!]?'%(DECLARE,'|'.join(COMMANDS)))


# A closed grammar over the entire live utterance. No extraction from a clause,
# no model-supplied approval and no unrecognized modifiers on the range.
_SCOPE = r'(?:刚才|刚刚|当前|这个|这次|上面|此)?(?:核对|选中|选择|选|预览|确认|说好)?的?(?:这批|那批|这些图|这些图片|已选图片|范围|方案)'
_BEGIN = r'(?:开始|启动|执行|提交|正式处理|开始处理|开始执行|开始自动标注|处理)'
_CONSENT = r'(?:我)?(?:确认|同意|确定|请|现在|就)'
_REUSE = r'(?:复用|使用|用)(?:这些图的|这批图的|已有的?|原有的?|原始的?|缓存的?)?轮廓'
_ACTIONS = {
    'verify': rf'(?:开始)?(?:只|仅)?{_REUSE}(?:(?:处理|核验|重新核验)(?:{_SCOPE})?|{_BEGIN})',
    'resegment': r'(?:开始|执行)?(?:重新分割|重新搜索|重搜)',
    'start': r'(?:开始|执行)?(?:首次生成|首次搜索|生成新轮廓)',
    'retry': r'(?:开始|执行)?重试',
}


def natural_decision(text, state, *, online=False):
    if not state:
        return None
    raw = re.sub(r'[ ，,]', '', text.strip().rstrip('。！!'))
    if not online and re.fullmatch(r'(?:请|帮我|先)?(?:停止|停下|取消)(?:当前|正在运行的|这次|这个)?(?:SAM|自动标注|SAM自动标注)(?:任务|处理)?(?:吧)?',raw,re.I):
        return 'automatic','stop',state.control[1] if state.control else 'missing',False
    review = state.peek()
    if review and review.kind!='automatic':
        return None
    prior = state.receipt if state.receipt and state.receipt[1]=='automatic' else None
    if not review and not prior and not state.sam_choice:
        return None
    if re.fullmatch(r'(?:请|帮我|先)?(?:取消|撤销|放弃)(?:当前|这个|本次|刚才的|这次的?)?(?:SAM|自动标注)?(?:方案|预览)(?:别动运行中的任务|不要停止任务|先别启动)?',raw,re.I):
        return 'automatic','cancel',review.ref if review else 'missing',False
    if not review and not prior:
        return None
    if review and review.data.get('independent') and re.fullmatch(
            r'我?(?:确认|声明|保证)参考实物编号(?:真实|属实)(?:并且|且)?待处理(?:图片|图)中?(?:没有|不含|不包含)参考实物的?重复采集',raw):
        return 'automatic','declare',review.ref,True
    operation = review.card['operation'] if review else prior[2].get('operation')
    ref = review.ref if review else prior[0]
    for action, verb in _ACTIONS.items():
        if re.fullmatch(rf'(?:{_CONSENT}(?:现在)?(?:按{_SCOPE})?|(?:就)?按{_SCOPE})(?:正式)?{verb}(?:吧)?',raw):
            return 'automatic',action,ref,False
    if operation and re.fullmatch(rf'(?:(?:{_CONSENT})?按{_SCOPE}|{_CONSENT}(?:现在)?)(?:正式)?{_BEGIN}(?:吧)?',raw):
        return 'automatic',operation,ref,False
    return None


def decision(text,state,*,online=False):
    if not online and state and text.strip(' 。！!') in ('取消','放弃','取消本次方案','放弃自动标注'):
        review = state.current()
        if review and review.kind=='automatic' and (review.card.get('chat_method') or review.card.get('guide')):
            return 'automatic','cancel',review.ref,False
    stop = STOP.fullmatch(text)
    if stop and (not online or stop[1]):
        return ('automatic','stop',stop[1] or (state.control[1] if state and state.control else 'missing'),False)
    match = ACTION.fullmatch(text)
    if online and (not match or not match[3]):
        return None
    if not match or not (match[1] or match[2]):
        return natural_decision(text,state)
    review = state.current() if state else None
    if match[2] in ('确认开始','确认重试') and not match[3] and not (
            review and review.kind=='automatic' or not review and state and state.receipt and state.receipt[1]=='automatic'):
        return None
    ref = match[3] or (review.ref if review else state.receipt[0] if state and state.receipt else 'missing')
    if review and review.data.get('sam') and match[2]=='确认开始' and not match[3]:
        return 'automatic',review.card['operation'],ref,False
    return 'automatic',COMMANDS.get(match[2],'declare'),ref,bool(match[1])


def verify_preview(turn, db, review):
    """Recheck the candidate against the locked project before exposing it."""
    from spectrumagent.annotation.progress import owned_progress_in
    data = review.data
    service, sid = turn.service, turn.sid
    current = owned_progress_in(db, sid)
    if current != turn.expected_task or current and current['status'] in ACTIVE:
        raise invalid('自动标注任务已变化或仍在执行，请核对任务后重新预览。')
    if data.get('guide')=='scope':
        return
    if data.get('retry'):
        job = owned_job(turn)
        if job['job_ref'] != data['retry'] or retry_snapshot(turn, job, data['ids']) != data['snapshot']:
            raise invalid('原任务或来源已变化，请重新核对重试成员。')
        if data.get('retry_selection'):
            scope, ref = data['retry_selection']
            item, rows = selected_range(db, service, sid, turn.memory, scope, turn.check)
            if item.ref != ref or not set(data['ids']) <= {r['cube_id'] for r in rows}:
                raise invalid()
        return
    root, actual = turn.range
    if min(root.expires, actual.expires) <= service.selections.clock():
        raise invalid()
    for ref in getattr(turn, 'basis', ()):
        if service.selections.peek(ref, sid, data['project']) is not turn.selections.peek(ref, sid, data['project']):
            raise invalid()
    _, rows = read_rows(db, sid, parent=root, check=turn.check)
    if data.get('guide')=='method':
        if [row['cube_id'] for row in rows] != [cube for cube,_ in actual.members]:
            raise invalid('范围已变化，请重新选图。')
        return
    if data.get('sam'):
        sam_transfer.validate(turn, db, data['sam'])
        report, request = sam_transfer.build(turn,db,data['sam'],data['request'].request_id)
        if (request != data['request'] or report != data['report']
                or list(report['members']) != [cube for cube,_ in actual.members]):
            raise invalid('实际成员或参数变化，请重新预览。')
        return
    config = deepcopy(data['config'])
    reference = check_reference(turn, config, actual.ref)
    report, request = build(turn, db, config, rows, data['request'].request_id, reference=reference)
    if (reference != data['reference'] or report != data['report'] or request != data['request']
            or config != data['config'] or list(report['members']) != [cube for cube, _ in actual.members]):
        raise invalid('来源、处理范围或方案已变化，请重新预览。')


def verify_card(turn,review):
    turn.check()
    data = review.data
    draft = turn.state.auto_draft or {}
    if (turn.state.current() is not review or (turn.state.card or {}).get('review_ref')!=review.ref
            or data.get('guide') or data['epoch']!=turn.epoch or data['boot']!=turn.service.boot_id or data['blocked']
            or not data.get('retry') and any(draft.get(k)!=data[k] for k in ('root','selection','config'))):
        raise invalid('自动标注方案已更换、过期或未满足条件，请重新预览。')


def submit(turn,review):
    prep = turn.service.preparation
    data = review.data
    service,sid = turn.service,turn.sid
    declaration = dict(review=review.ref,request=data['declared']) if data['independent'] else None
    def guard(db):
        verify_card(turn,review)
        if (projects.current(db)!=data['project'] or membership(turn.machine, db) != review.members
                or service._scope_in(db, sid) != turn.machine.tools.binding):
            raise projects.denied()
        if data['independent'] and not data['declared']:
            raise invalid('请先确认实物独立性。')
        from spectrumagent.annotation.progress import owned_progress_in
        latest = owned_progress_in(db, sid) or {}
        if latest.get('job_ref') != data.get('retry', data.get('prior_task')):
            raise invalid('任务已更换，请重新核对。')
    if data.get('retry'):
        job = owned_job(turn)
        if job['job_ref']!=data['retry'] or retry_snapshot(turn,job,data['ids'])!=data['snapshot']:
            raise invalid('任务或重试条件已经变化，请重新预览。')
        def retry_guard(db,job):
            guard(db)
            if data.get('retry_selection'):
                scope,ref = data['retry_selection']
                item,rows = selected_range(db,service,sid,turn.machine.store.context(sid),scope,turn.check)
                if item.ref!=ref or not set(data['ids'])<={r['cube_id'] for r in rows}:
                    raise invalid('已选重试范围已变化，请重新预览。')
            checked = {}
            for item in job['items']:
                if item['cube_id'] in data['ids']:
                    preflight.check_isolation(db,item['cube_id'],item['admission'])
            if references.digest(job)!=data['snapshot']['job'] or any(
                    preflight.fingerprint(db,c,checked)!=stamp for c,stamp in data['snapshot']['proof'].items()):
                raise invalid('重试范围或凭据变化，请重新预览。')
            guard(db)
        return prep.retry(data['ids'][0],data['retry'],member_ids=data['ids'],request_id=data['request_id'],
                          owner=sid,guard=retry_guard,declaration=declaration,source_request=turn.machine.request_id)
    config = deepcopy(data['config'])
    turn.views = dict(turn.state.auto_draft['views'])
    reference = check_reference(turn,config,data['selection'])
    if reference!=data['reference'] or config!=data['config']:
        raise invalid('参考轮次已更换，请重新预览。')
    with connect_database(service.database) as db:
        db.execute('BEGIN')
        guard(db)
        _,rows = resolve_selection(db,service.selections,sid,data['root'],check=turn.check)
        if data.get('sam'):
            sam_transfer.validate(turn,db,data['sam'])
            report,request = sam_transfer.build(turn,db,data['sam'],data['request'].request_id)
        else:
            report,request = build(turn,db,config,rows,data['request'].request_id,reference=reference)
        if request!=data['request'] or report!=data['report']:
            raise invalid('可执行成员、来源、候选或处理参数已变化，请重新预览。')
    def start_guard(db):
        guard(db)
        chosen,ids = scope_ref(db,service,sid,turn.check,required=True)
        if ids!=list(report['members']) or (chosen!=data['selection'] and
                not same_selection(db,service.selections,sid,data['selection'],chosen,turn.check)):
            raise invalid('当前选择与预览不符。')
        if reference and (turn.state.chosen_round or {}).get('token')!=reference['reference_id']:
            raise invalid('参考轮次已更换。')
        service.selections.get(data['root'],sid,data['project'])
        if data.get('sam'):
            sam_transfer.validate(turn,db,data['sam'],full=False)
        guard(db)
    admission = dict(owner=sid,source_request=turn.machine.request_id,members=report['members'],operation=config['operation'],
        protected=len(rows)-len(report['members']),declaration=declaration,description=turn.state.auto_draft['description'][:120])
    return prep.start(next(iter(report['members'])),request,admission=admission,guard=start_guard)


def confirm(turn,action,ref,declare):
    turn.require_user()
    state = turn.state
    if action=='stop':
        p = progress(turn.service,turn.sid)
        if not p or p['control_ref']!=ref:
            raise invalid('当前会话没有对应的运行中任务。')
        if p['status'] not in ('queued','running'):
            return summary(p)
        job = owned_job(turn)
        if job['job_ref']!=p['job_ref']:
            raise invalid('任务已变化。')
        turn.service.preparation.cancel(None,p['job_ref'],owner=turn.sid,guard=turn.check)
        turn.business = summary(turn.service.preparation.read(None,p['job_ref'],owner=turn.sid))
        return turn.business
    with LOCK:
        review = state.current()
        if not turn.ui_action and state.sam_choice and not state.sam_choice['ids']:
            if action!='cancel':
                raise invalid('本次还没有核对好范围，未执行。请先说明要处理哪些图片。')
            state.sam_choice = None
            return dict(stage='cancelled',kind='automatic',message='已取消本次范围核对，后台任务不受影响。')
        if not review or review.ref!=ref or review.kind!='automatic':
            if state.receipt and state.receipt[:2]==(ref,'automatic') and state.receipt[2].get('operation')==action:
                prior = state.receipt[2]
                live = turn.service.preparation.read(None,prior['receipt_ref'],owner=turn.sid)
                return dict(summary(live),operation=action) if live else dict(prior)
            raise invalid('没有对应的自动标注方案，请重新预览。')
        if action=='cancel':
            state.pending = state.card = state.auto_draft = None
            state.sam_choice = None
            return dict(stage='cancelled',kind='automatic',message='已取消本次方案，后台任务不受影响。')
        if review.data.get('guide'):
            raise invalid('请先选好范围和方案，再确认开始。')
        verify_card(turn,review)
        data = review.data
        if not turn.ui_action and (data.get('sam') or data.get('retry') or not ACTION.fullmatch(turn.text)):
            sam_transfer.check_consent(turn,review)
        if action not in ('declare',review.card['operation']):
            raise invalid('请核对当前方案和操作类型。')
        if declare:
            if not data['independent']:
                raise invalid('当前方案没有可独立核对的参考轮次。')
            data['declared'] = str(turn.machine.request_id)
            review.card['declared'] = state.card['declared'] = True
        if action=='declare':
            return dict(stage='preview',kind='automatic',message='已记录本方案的实物独立性声明。仍需明确确认执行。')
        if data['independent'] and not data['declared']:
            raise invalid('请本人明确说明参考实物编号真实，且待处理图不含参考实物的重复采集。')
    request_id = data['request_id'] if data.get('retry') else str(data['request'].request_id)
    try:
        receipt = submit(turn,review)
    except Exception as exc:
        if isinstance(exc,DataError) and exc.code=='IDEMPOTENCY_CONFLICT':
            raise
        receipt = turn.service.preparation.read(None,owner=turn.sid,request_id=request_id,
                                                source_request=turn.machine.request_id)
        if not receipt:
            with LOCK:
                if state.current() is review:
                    state.pending = state.card = None
            raise
    result = turn.business = dict(stage='submitted',kind='automatic',receipt_ref=receipt['job_ref'],
        operation=action,total=review.card['total'],message='已提交自动标注任务。完成后可在画布核对并另行保存。')
    live = turn.service.preparation.read(None,receipt['job_ref'],owner=turn.sid)
    if live:
        result.update(summary(live))
    with LOCK:
        if state.current() is review:
            completed(state,review,result)
            state.auto_draft = None
            state.sam_choice = None
            if not state.control or state.control[0]!=receipt['job_ref']:
                state.control = (receipt['job_ref'],uuid4().hex)
    return result
