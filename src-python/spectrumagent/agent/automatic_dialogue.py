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
from spectrumagent.annotation import folders, material_check, references, schemes
from spectrumagent.annotation.automatic import AutoStart
from spectrumagent.annotation.engines.sam import SamView
from spectrumagent.annotation.preparation import ACTIVE, PrepareStart
from spectrumagent.data import DataError
from . import reference_dialogue
from .annotation_dialogue import LOCK, Review, completed, scope_ref, session_state
from .annotation_selection import invalid, read_rows, resolve_selection, same_selection
from .annotation_status import _directories, _names
from .mapping_dialogue import mentioned
from .mapping_tools import clean
from .tools import ToolInput


class PlanIntent(ToolInput):
    operation: Literal['start','adjust','verify','resegment','defaults','capabilities','clarify']='adjust'
    scope: Literal['keep','intake','project','chosen','current','page','matches','task']='keep'
    categories: list[str] | None = Field(default=None,max_length=100)
    images: list[str] | None = Field(default=None,max_length=1000)
    directory: str | None = Field(default=None,max_length=512)
    exclude: str | None = Field(default=None,max_length=512)
    source: Literal['auto','expected','directory','manual'] | None = None
    method: Literal['sam','interior','samples','brush','preset','previous'] | None = None
    material: Literal['off','check','auto'] | None = None
    use_reference: bool | None = None
    single: bool | None = None
    radius: int | None = Field(default=None,ge=0,le=10)
    density: Literal[8,16] | None = None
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
    '使用 SAM 自动分割':dict(method='sam'),'只生成轮廓，暂时不赋类':dict(source='manual',material='off',use_reference=False,method='sam'),
    '仅生成待核查轮廓':dict(source='manual',material='off',use_reference=False,method='sam'),
    '开启材质核对':dict(material='check'),'关闭材质核对':dict(material='off'),
    '使用刚才的参考轮次':dict(use_reference=True),'使用刚才的参考轮次开始标注':dict(use_reference=True),
    '不使用参考样本':dict(use_reference=False),'每张图只有一个主体':dict(single=True),
    '每张图片只有一个主要物体':dict(single=True),'一张图可能有多个物体':dict(single=False),
    '使用内部取样提纯':dict(method='interior'),'使用人工参考样本提纯':dict(method='samples',use_reference=True),
    '恢复默认设置':dict(operation='defaults'),'调整自动标注方案':dict(operation='adjust'),
    '保留原来的轮廓':dict(operation='verify'),'重新核验本次自动标注结果':dict(operation='verify',scope='task'),
    '重新分割已选图片':dict(operation='resegment',source='manual',method='sam',single=False,material='off',use_reference=False),
}
TASK = {'查看当前任务':'progress','查看任务进度':'progress','现在处理到哪里了':'progress','还有多少张':'progress',
        '自动标注完成了吗':'progress','哪些图片失败了':'errors','为什么失败':'errors','查看失败原因':'errors',
        '有多少张没有检测到目标':'empty','查看本次自动标注结果':'results','重试失败项':'retry_failed',
        '重新处理未检出图片':'retry_empty','重新处理没有检测到目标的图片':'retry_empty','继续未尝试图片':'resume'}
DEFAULTS = dict(operation='start',source='auto',method='sam',material='auto',use_reference=False,
                single=False,radius=1,density=8,minimum=16)
PROMPT = """自动标注用 automatic.plan 预览，automatic.task 查询结果或重试预览。任务和计划均不能直接执行。
只改用户明确提到的字段。scope 默认为 keep；所有匹配用 matches，当前页 page，已选 chosen，当前批次 intake。
部分图片必须列举 images 的原文名称或 D 编号，指定目录使用 directory，临时排除使用 exclude；类别完整列在 categories。
只复用原轮廓或重新光谱核对用 verify，明确重新分割用 resegment，提纯方式 method 是 interior 或 samples。
开启材质核对用 material=check，用户独立性声明永远不能代填。每图一个物体 single=true，边缘内缩 radius 0..10。
任务重试必须区分失败、未检出、未尝试，指定成员用 retry_members。停止只能提示用户明确说停止当前自动标注。
仅输入中明确提出的目标或变更可用于预览。有歧义用 clarify。"""


def offline_choice(turn):
    text = turn.text.strip(' 。？！!?')
    if text in TASK:
        return 'automatic.task',dict(action=TASK[text])
    if text in SHORT:
        return 'automatic.plan',SHORT[text]
    if (turn.state.auto_draft or turn.state.chosen_round) and re.fullmatch(
            r'(?:只|仅)处理\s*[a-zA-Z0-9_.＋+-]+(?:\s*(?:和|及|、|,|，)\s*[a-zA-Z0-9_.＋+-]+)*',text) and not re.search(
            '图片|目录|文件夹|当前|剩余|匹配|张|选择|本页|[Dd][0-9]+',text):
        return 'automatic.plan',dict(categories=[s.strip() for s in re.split(r'和|及|、|,|，',text[3:])])
    if text=='边缘处理得干净一点':
        return 'automatic.plan',dict(radius=min(10,(turn.state.auto_draft or {}).get('config',DEFAULTS)['radius']+1))
    if text in ('重新核验这些图片','使用新的参考轮次重新核对','使用原来的轮廓重新判断材质','不重新分割，只重新检查光谱'):
        return 'automatic.plan',dict(operation='verify',material='check',use_reference=True)
    if re.fullmatch('我?补充了.{1,36}样本，?重新检查一下',text):
        return 'automatic.plan',dict(operation='verify',material='check',use_reference=True)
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
    if row:
        state = service.annotation_dialogue.get(sid) or session_state(service,sid)
        control = state.control
        if control and control[0]==row['job_ref']:
            service.require_active(sid,epoch)
            return dict(row,control_ref=control[1])
        with LOCK:
            service.require_active(sid,epoch)
            if not state.control or state.control[0]!=row['job_ref']:
                state.control = (row['job_ref'],uuid4().hex)
            row['control_ref'] = state.control[1]
    return row


def owned_job(turn):
    current = progress(turn.service,turn.sid)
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
    store = service.selections
    scope = args.scope
    memory = turn.memory
    chosen = memory.get('annotation_chosen')
    browse = memory.get('annotation_selection')
    text = turn.text
    if re.search('这几张|这些图|这些数据|刚才那些',text) and scope not in ('page','matches') and not args.images:
        if not chosen or browse and browse['selection_ref']!=chosen['selection_ref'] and not browse.get('choice'):
            raise invalid('请明确选择当前页、全部匹配结果或刚才已选范围。')
    if scope=='keep' and draft:
        if not chosen or memory.get('annotation_scope_expired'):
            raise invalid('原操作范围已失效，请明确重新选择。')
        if chosen and chosen['selection_ref']!=draft['selection']:
            scope='chosen'
        else:
            return resolve_selection(db,store,sid,draft['root'],check=turn.check)
    if scope=='keep':
        if chosen:
            scope='chosen'
        elif memory.get('annotation_scope_expired') or browse:
            raise invalid('原操作范围失效或仅浏览过查询结果，请重新选择图片。')
        elif turn.intake.get('imported_ids') and turn.intake.get('stage')=='imported':
            scope='intake'
        else:
            raise invalid('请明确选择图片、当前导入批次或整个项目。')
    if scope=='chosen':
        if not chosen or memory.get('annotation_scope_expired'):
            raise invalid('请先明确选择当前页、全部匹配结果或指定图片。')
        return resolve_selection(db,store,sid,chosen['selection_ref'],check=turn.check)
    parent = None
    if scope in ('page','matches'):
        if not browse or not re.search('本页|当前页|这页' if scope=='page' else '全部匹配|所有匹配|全部结果|所有结果',text):
            raise invalid('请先查询并指定当前页或全部匹配。')
        parent,rows = resolve_selection(db,store,sid,browse['selection_ref'],require_choice=False,check=turn.check)
        origin = parent.origin
        if scope=='page':
            ids = {c for c,_ in parent.page_members}
            rows = [r for r in rows if r['cube_id'] in ids]
    else:
        requested = None
        kind = 'session' if turn.machine.tools.work else 'project'
        if scope=='task':
            if not re.search('本次.*(?:自动标注|任务)|任务.*(?:结果|图片)',text):
                raise invalid('请明确指定本次任务结果。')
            job = owned_job(turn)
            if job['status'] in ACTIVE:
                raise invalid('请在任务结束后重新核验。')
            requested = [r['cube_id'] for r in job['items'] if r['status']=='ready']
        elif scope=='current':
            if not memory.get('selected_cube_id') or not re.search('当前图|当前这张|这张图|本图',text):
                raise invalid('请先在工作台指定当前图片。')
            requested = [memory['selected_cube_id']]
        elif scope=='project':
            if not re.search('当前项目|整个项目|全项目|项目中|项目内|本项目',text) or turn.machine.tools.work:
                raise invalid('请明确说明是否处理当前项目内的图片。')
        elif scope=='intake':
            if (chosen or browse or memory.get('annotation_scope_expired')) and not re.search('导入批次|本批|整批',text):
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


def configuration(turn,args,draft):
    config = deepcopy(draft['config'] if draft and args.operation!='defaults' else DEFAULTS)
    if args.operation in ('start','verify','resegment'):
        config['operation'] = args.operation
    for key in ('source','method','single','material','radius','density','minimum','use_reference'):
        value = getattr(args,key)
        if value is not None:
            config[key] = value
    for key in ('density','radius','minimum','single'):
        if getattr(args,key) is not None:
            config[key+'_set'] = True
    if args.method=='previous':
        previous = owned_job(turn).get('scheme')
        if not previous or not schemes.uses_index(previous):
            raise invalid('本会话没有可复用的光谱指数方案，请先在工作台选择并校准方案。')
        previous['class_source']='folder_spectral'
        previous['steps'][3]['id']='folder_spectral'
        config['previous'] = previous
    if args.method=='preset' and not re.search('鸡蛋|透射|亮环|暗区',turn.text):
        raise invalid('此预设仅适用于透射亮环内暗区，请说明实际成像条件。')
    if args.method=='samples':
        config['use_reference']=True
    if args.use_reference is False and config['method']=='samples' and args.method is None:
        config['method']='sam'
    if args.source=='manual' and args.material is None:
        config.update(material='off',use_reference=False)
    if args.material=='check' and config['source']=='manual':
        config['source']='auto'
    if config['operation']=='verify' and config['method'] in ('previous','preset'):
        raise invalid('只重新核验需要原始 SAM 轮廓，无法更换为指数分割。')
    if config['operation']=='resegment':
        if not re.search('重新分割|重新生成轮廓',turn.text) or re.search('不.*分割|保留.*轮廓',turn.text):
            raise invalid('需要明确说明重新分割，并单独确认。')
        if config['use_reference'] or config['method']!='sam' or config['material']=='check' or config['single']:
            raise invalid('重新分割只能单独生成普通轮廓，请明确回复“重新分割已选图片”。')
    if args.material=='check' and args.use_reference is None:
        config['use_reference']=bool(turn.state.chosen_round)
    if config['material']=='off' and config['method']!='samples' and args.use_reference is not True:
        config['use_reference']=False
    if config['use_reference'] and config['material']=='off' and config['method']!='samples':
        raise invalid('已关闭材质核对。请先开启核对，或选择人工前景参考提纯。')
    return config


def remember_range(turn,root,rows,members,config,description):
    store = turn.service.selections
    targets = [r for r in rows if r['cube_id'] in members]
    if not targets:
        return None
    actual = root if len(targets)==len(root.members) else store.freeze(root.origin,targets,filters=(),
        parent=root,choice='members',page=1,page_size=5)
    summary = dict(selection_ref=actual.ref,scope=actual.origin.description,description=description,
                   total_count=len(targets),choice='members',page=1,page_size=5,page_count=min(5,len(targets)),ambiguous=False)
    with LOCK:
        turn.check()
        if turn.state.current() is not turn.before:
            raise invalid('当前方案已经改变，请重新核对。')
        store.pin(actual)
        memory = turn.machine.store.context(turn.sid)
        memory['annotation_chosen']=summary
        memory.pop('annotation_scope_expired',None)
        store.protect(root,'plan')
        turn.machine.store.save_context(turn.sid,memory)
        turn.memory = memory
        turn.state.auto_draft = dict(config=config,root=root.ref,selection=actual.ref,description=description,views=turn.views)
    return actual


def check_reference(turn,config,selection):
    if not config['use_reference']:
        return None
    # The immutable round and the exact execution selection, never the browse page.
    result = reference_dialogue.selected_round(turn.service,turn.sid,selection,check=turn.check)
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
    plan = schemes.template('manual') if resegment else scheme_for(config)
    bindings = dict(db.execute('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=?',
                               (turn.sid,))) if turn.machine.tools.work else None
    report = preflight.collect(prep,db,rows,config,plan,turn.check,views=turn.views,bindings=bindings)
    members = report['members']
    ids = list(members)
    if not ids:
        return report,None
    if folder_batch and len(rows)!=len(ids):
        raise invalid('目录批次含受保护或不可用图片，请先在工作台核对实际范围。')
    first = next(iter(members.values()))
    if config['operation']=='verify' and not config.get('single_set'):
        prior = {m['prior_single'] for m in members.values()}
        if len(prior)>1:
            raise invalid('原任务包含不同主体设置，请分别选择图片，或明确本次使用单主体还是多主体。')
        config['single'] = first['prior_single']
    token = reference['reference_id'] if reference else None
    policy = config['material']
    if policy=='auto':
        checked = {}
        bases = [m for cube in ids if (m:=material_check.mapping(db,cube,checked))]
        policy = 'check' if (reference or bases and all(m.get('material_basis') for m in bases)) else 'off'
    if reference and policy=='check' and reference['qualification']['material']:
        policy = 'independent'
    if resegment:
        mode,policy,folder_batch = None,None,None
    request = PrepareStart(request_id=request_id,method='sam',cube_ids=ids,mode=mode,folder_batch=folder_batch,
        material_check=policy,single_object=config['single'],scheme=None if resegment else plan,
        sam=AutoStart(revision=0,view=SamView.model_validate(first['view']),edge_trim_radius=first['radius'],
                      points_per_side=first['density'],min_pixels=first['minimum'],reference_id=token,resegment=resegment))
    if mode and (reference or not config['use_reference']):
        library = references.load(db,token) if token else None
        material_check.scope(db,ids,mode,folder_batch,library,schemes.purification(plan),policy)
    return report,request


def preview(turn,args):
    if args.operation=='capabilities':
        available = turn.service.automatic.sam.status()['available']
        return dict(stage='catalog',kind='automatic',message=('SAM 本地可用。' if available else 'SAM 运行库或权重不可用。')+
            '可选普通轮廓、内部取样、人工前景提纯、已校准指数方案。目标笔画在工作台绘制。支持单主体和多物体。')
    if args.operation=='clarify':
        raise invalid(clean(args.question) or '请说明本次范围或需要调整的设置。')
    text = turn.text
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
    if re.search('(?:开启|打开|启用|进行|需要|要求|执行).{0,4}材质核对',text) and not re.search('不|关闭|禁用',text):
        args = args.model_copy(update={'material':'check'})
    if args.operation=='verify' and re.search('核验|核对|检查|判断材质',text) and not re.search('关闭|不核对|仅生成',text):
        args = args.model_copy(update=dict(material='check',use_reference=True))
    if args.operation=='verify' and not turn.state.chosen_round and re.search('补充|新.*参考',text):
        args = args.model_copy(update=dict(material='check',use_reference=True))
    draft = turn.state.auto_draft
    config = configuration(turn,args,draft)
    if args.method:
        config['explicit_method']=True
    if config['method']=='samples' and not config['use_reference'] and not config.get('explicit_method'):
        config['method']='sam'
    if config['method']=='samples' and not config['use_reference']:
        raise invalid('人工前景提纯必须使用已授权参考，请先更换为内部取样。')
    request_id = str(uuid4())
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        root,rows = resolve_root(turn,db,args,draft)
        rows = select_rows(turn,db,rows,args)
        if len(rows)!=len(root.members):
            root = turn.service.selections.freeze(root.origin,rows,filters=(),parent=root,choice='members',page=1,page_size=5)
        desc = root.origin.description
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
        if config['use_reference'] and turn.state.chosen_round and not config.get('explicit_method'):
            try:
                data = references.load(db,turn.state.chosen_round['token'])
                config['method']='samples' if references.qualification(data)['purification'] else 'sam'
            except DataError:
                # Still compute the actual range for choosing a replacement.
                config['method']='sam'
        desc = desc[:180]
        turn.views = dict((draft or {}).get('views',{}))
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
        review = Review('automatic',dict(project=project,epoch=turn.epoch,boot=turn.service.boot_id,blocked=True),
            dict(operation=config['operation'],title='暂不能自动标注',note=note,issues=skips,workbench=workbench,
                 total=0,blocked=True))
        publish(turn,review)
        return dict(stage='blocked',kind='automatic',total=0,skipped=len(rows),message=note)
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
            if request.material_check!='off' or config['material']=='auto':
                request.material_check='independent' if reference['qualification']['material'] else 'check'
            library = references.load(db,request.sam.reference_id)
            try:
                material_check.scope(db,list(members),request.mode,request.folder_batch,library,
                                     schemes.purification(request.scheme),request.material_check)
            except DataError as exc:
                blocked = clean(exc.payload.detail)
    if not blocked and config['material']=='check' and (not reference or not reference['qualification']['material']):
        blocked = (reference['qualification']['material_reason'] if reference else '尚未选择适用的独立参考轮次')
    if not blocked and reference and not reference['qualification']['material'] and config['method']!='samples':
        blocked = reference['qualification']['material_reason'] or '本轮参考不能独立核验材质'
    independent = request.material_check=='independent'
    label = {'verify':'仅复用原始轮廓重新核验','start':'自动标注','resegment':'重新分割'}[config['operation']]
    material = {'check':'仅保留未核验结果','independent':'待确认实物独立性','off':'关闭，结果未核验',None:'仅生成轮廓'}[request.material_check]
    note = (f"{desc}，请求 {len(rows)} 张，可执行 {len(members)} 张，跳过 {len(rows)-len(members)} 张。"
            f"复用原始轮廓 {report['reused']} 张，重新计算 {len(members)-report['reused']} 张。"
            f"材质核对{material}。")
    if report['missing']:
        note += f"其中 {report['missing']} 张需单独确认重新分割，本次保留原结果。"
    if blocked:
        note += ' 暂不能开始。'+blocked+'。请选择参考轮次或明确选择仅生成待核查轮廓。'
    contours_only = not reference and not request.folder_batch and report['unmapped']==len(members)
    if contours_only:
        note += ' 本次没有单一预期类别，也未绑定参考轮次。仅生成待核查轮廓，类别需人工指定。'
    elif not reference:
        note += ' 没有绑定参考轮次，无法独立核对材质。'
    details = [request.scheme['name'] if request.scheme else 'SAM 重新分割',
        '每图一个主体' if config['single'] else '允许多个物体',
        {'samples':'人工前景提纯','interior':'内部取样提纯'}.get(config['method'],'使用方案原有边缘处理'),
        f"边缘内缩 {config['radius']} px，最小区域 {config['minimum']} px，搜索密度 {config['density']}（已有轮廓沿用原视图和密度）",
        ('已确认目录关联' if request.folder_batch else '仅生成轮廓，暂不赋类' if contours_only or config['source']=='manual' or not request.mode else
         f"使用现有预期类别，{report['unmapped']} 张无单一预期，需人工核对")]
    if schemes.uses_index(request.scheme):
        details[3] = '使用方案自带的指数、阈值与区域筛选参数，不执行 SAM 搜索。'
    elif config['operation']=='verify':
        radii = sorted({m['radius'] for m in members.values()})
        minima = sorted({m['minimum'] for m in members.values()})
        details[3] = (f'沿用逐图视图和搜索密度。边缘内缩 {radii[0]}–{radii[-1]} px，'
                      f'最小区域 {minima[0]}–{minima[-1]} px。只读取原始轮廓。')
    if blocked and turn.state.chosen_round:
        details.append('可从参考轮次列表重新预览原轮次的授权样本。')
    if reference:
        q=reference['qualification']
        details.append(f"{reference_dialogue.round_number(reference['reference_id'])} · {q['examples']} 个区域，"
                       f"{reference['objects']} 件实物。"+reference_dialogue.qualification(q))
    review = Review('automatic',dict(project=project,epoch=turn.epoch,boot=turn.service.boot_id,
        root=root.ref,selection=actual.ref,config=config,request=request,reference=reference,
        report=report,blocked=blocked,independent=independent,declared=False),
        dict(title=label+'方案',note=note,lines=details,issues=skips,total=len(members),workbench=workbench,
             independent=independent,blocked=bool(blocked),operation=config['operation']))
    publish(turn,review)
    return dict(stage='preview',kind='automatic',total=len(members),skipped=len(rows)-len(members),
                review_ref=review.ref,message=note+('' if blocked else ' 请核对方案后确认。'))


def publish(turn,review):
    with LOCK:
        turn.check()
        if turn.state.current() is not turn.before:
            raise invalid('其他操作已更换预览，请核对最新卡片。')
        turn.state.publish(review)


RETRY = {'retry_failed':('失败',{'failed'}),'retry_empty':('未检出',{'no_candidates'}),
         'resume':('未尝试',{'not_attempted','processing','pending'}),
         'retry_members':('指定图片',{'failed','no_candidates','not_attempted','processing','pending'})}
STATUS = dict(queued='已提交，等待执行',running='正在处理',canceling='已请求停止',canceled='已停止',
              interrupted='已中断',completed='已结束',failed='任务失败')


def summary(p):
    return dict(stage=p['status'],kind='automatic',receipt_ref=p['job_ref'],total=p['total'],
        ready=p['ready'],failed=p['failed'],empty=p['empty'],
        message=f"{p['scheme']}，{STATUS[p['status']]}。本次完成 {p['done']}/{p['attempt']} 张，"
                f"原批次 {p['total']} 张，已生成候选 {p['ready']} 张，未检出 {p['empty']} 张，"
                f"失败 {p['failed']} 张，待处理或未尝试 {p['pending']} 张。候选仍需人工核查。")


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
            references.check_permissions(db,library,req['cube_ids'])
            references.check_band_versions(db,library)
        if job.get('material_version'):
            inputs = material_check.scope(db,req['cube_ids'],req['mode'],req.get('folder_batch'),
                library,schemes.purification(job['scheme']),req['material_check'])
            if any(inputs[r['cube_id']]!=r['material_input'] for r in job['items']):
                raise invalid('原映射、波段或测量条件已变化。')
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
                                       AutoStart.model_validate(req['sam']),job['scheme'],weights=weights)
        return dict(job=references.digest(job),proof=proof)


def task(turn,args):
    p = progress(turn.service,turn.sid)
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
        with connect_database(turn.service.database) as db:
            db.execute('BEGIN')
            _,rows = read_rows(db,turn.sid,kind='session' if turn.machine.tools.work else 'project',
                               requested=job['request']['cube_ids'],check=turn.check)
        risks = Counter(r['risk'] for r in rows)
        result['message'] += (f" 当前总览疑似错放 {risks['conflict']} 张，多材质 {risks['mixed']} 张，"
            f"未核验 {risks['unverified']} 张，已核验 {risks['verified']} 张，"
            f"需核查 {sum(bool(r['needs_review']) for r in rows)} 张，"
            f"有草稿变更 {sum(bool(r['dirty']) for r in rows)} 张，"
            f"已有正式版本 {sum(bool(r['has_saved_version']) for r in rows)} 张。")
        return result
    label,statuses = RETRY[args.action]
    selected = image_ids(turn,items,args.images) if args.images else set()
    if (args.action=='retry_members' or re.search(r'(?<![a-z0-9])D[0-9]+(?![a-z0-9])|指定|这几张|这些图片',turn.text,re.I)) and not selected:
        raise invalid('请说明要重试的具体图片。')
    if ('失败' in turn.text and statuses!={'failed'} or
            re.search('未检出|没有检测到',turn.text) and statuses!={'no_candidates'} or
            re.search('未尝试|未执行',turn.text) and args.action!='resume'):
        raise invalid('请分别选择失败、未检出或未尝试图片。')
    ids = [r['cube_id'] for r in items if r['status'] in statuses and (not selected or r['cube_id'] in selected)]
    if not ids or selected and set(ids)!=selected:
        raise invalid('没有符合条件的重试成员，或所选图片包含不可重试项。')
    snapshot = retry_snapshot(turn,job,ids)
    independent = job['request'].get('material_check')=='independent'
    note = (f"原批次 {len(items)} 张，本次只处理{label} {len(ids)} 张，其余 {len(items)-len(ids)} 张保持原记录。"
            f"已生成候选 {p['ready']} 张，失败 {p['failed']} 张，未检出 {p['empty']} 张，未尝试 {p['pending']} 张。")
    token = job['request']['sam'].get('reference_id')
    lines = [job['scheme']['name'],'保留原任务顺序、来源、轮廓设置和材质核对配置。']
    chosen = set(ids)
    if any(r['admission']['cache'] for r in items if r['cube_id'] in chosen):
        lines.append('已绑定原始轮廓的成员仍严格复用，缓存失效时停止该图片。')
    if token:
        with connect_database(turn.service.database) as db:
            library = references.load(db,token)
        objects = len({reference_dialogue.declared(r) for r in library['examples']}-{''})
        lines.append(f"原参考轮次 {reference_dialogue.round_number(token)} · {len(library['examples'])} 个区域，{objects} 件实物。"
                     +reference_dialogue.qualification(references.qualification(library)))
    if selected:
        lines.extend(clean(r['display_name'])[:60] for r in items if r['cube_id'] in selected and len(lines)<10)
    review = Review('automatic',dict(project=job['project_id'],epoch=turn.epoch,boot=turn.service.boot_id,
        retry=job['job_ref'],ids=ids,snapshot=snapshot,request_id=str(uuid4()),blocked=False,
        independent=independent,declared=False),dict(operation='retry',title='重试'+label,note=note,
        lines=lines,issues=[],total=len(ids),independent=independent,blocked=False))
    publish(turn,review)
    return dict(stage='preview',kind='automatic',total=len(ids),review_ref=review.ref,message=note+'请确认重试。')


COMMANDS = {'确认开始':'start','确认开始自动标注':'start','确认重试':'retry','确认重新核验':'verify',
            '确认重新分割':'resegment','取消当前自动标注方案':'cancel'}
ACTION = re.compile(r'(?:(%s)[。，, ]*)?(%s)?(?: #([a-f0-9]{32}))?[。！!]?'%(DECLARE,'|'.join(COMMANDS)))


def decision(text,state):
    stop = STOP.fullmatch(text)
    if stop:
        return ('automatic','stop',stop[1] or (state.control[1] if state and state.control else 'missing'),False)
    match = ACTION.fullmatch(text)
    if not match or not (match[1] or match[2]):
        return None
    review = state.current() if state else None
    if match[2] in ('确认开始','确认重试') and not match[3] and not (
            review and review.kind=='automatic' or not review and state and state.receipt and state.receipt[1]=='automatic'):
        return None
    ref = match[3] or (review.ref if review else state.receipt[0] if state and state.receipt else 'missing')
    return 'automatic',COMMANDS.get(match[2],'declare'),ref,bool(match[1])


def verify_card(turn,review):
    turn.check()
    data = review.data
    if (turn.state.current() is not review or (turn.state.card or {}).get('review_ref')!=review.ref
            or data['epoch']!=turn.epoch or data['boot']!=turn.service.boot_id or data['blocked']):
        raise invalid('自动标注方案已更换、过期或未满足条件，请重新预览。')


def submit(turn,review):
    prep = turn.service.preparation
    data = review.data
    service,sid = turn.service,turn.sid
    declaration = dict(review=review.ref,request=data['declared']) if data['independent'] else None
    def guard(db):
        verify_card(turn,review)
        if projects.current(db)!=data['project']:
            raise projects.denied()
        if data['independent'] and not data['declared']:
            raise invalid('请先确认实物独立性。')
    if data.get('retry'):
        job = owned_job(turn)
        if job['job_ref']!=data['retry'] or retry_snapshot(turn,job,data['ids'])!=data['snapshot']:
            raise invalid('任务或重试条件已经变化，请重新预览。')
        def retry_guard(db,job):
            guard(db)
            checked = {}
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
        guard(db)
    admission = dict(owner=sid,source_request=turn.machine.request_id,members=report['members'],operation=config['operation'],
        protected=len(rows)-len(report['members']),declaration=declaration,description=turn.state.auto_draft['description'][:120])
    return prep.start(next(iter(report['members'])),request,admission=admission,guard=start_guard)


def confirm(turn,action,ref,declare):
    turn.require_user()
    state = turn.state
    if action=='stop':
        p = progress(turn.service,turn.sid)
        if not p or p['control_ref']!=ref or p['status'] not in ACTIVE:
            raise invalid('当前会话没有对应的运行中任务。')
        job = owned_job(turn)
        if job['job_ref']!=p['job_ref']:
            raise invalid('任务已变化。')
        turn.service.preparation.cancel(None,p['job_ref'],owner=turn.sid,guard=turn.check)
        turn.business = summary(turn.service.preparation.read(None,p['job_ref'],owner=turn.sid))
        return turn.business
    with LOCK:
        review = state.current()
        if not review or review.ref!=ref or review.kind!='automatic':
            if state.receipt and state.receipt[:2]==(ref,'automatic') and state.receipt[2].get('operation')==action:
                return dict(state.receipt[2])
            raise invalid('没有对应的自动标注方案，请重新预览。')
        if action=='cancel':
            state.pending = state.card = state.auto_draft = None
            return dict(stage='cancelled',kind='automatic',message='已取消本次方案，后台任务不受影响。')
        verify_card(turn,review)
        data = review.data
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
            raise invalid('请先明确声明“'+DECLARE+'”。')
    request_id = data['request_id'] if data.get('retry') else str(data['request'].request_id)
    try:
        receipt = submit(turn,review)
    except Exception:
        receipt = turn.service.preparation.read(None,owner=turn.sid,request_id=request_id)
        if not receipt:
            with LOCK:
                if state.current() is review:
                    state.pending = state.card = None
            raise
    result = turn.business = dict(stage='submitted',kind='automatic',receipt_ref=receipt['job_ref'],
        operation=action,total=review.card['total'],message='已提交自动标注任务，请查看实时进度。候选需另行人工核查。')
    with LOCK:
        if state.current() is review:
            completed(state,review,result)
            state.auto_draft = None
            if not state.control or state.control[0]!=receipt['job_ref']:
                state.control = (receipt['job_ref'],uuid4().hex)
    return result
