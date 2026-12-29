"""Annotation dialogue. The model can inspect and propose, never commit."""
from collections import Counter
from dataclasses import dataclass, field, replace
import json
import re
import sqlite3
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import folders, mapping_store
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.data import DataError
from . import context, mapping_tools, intake_support
from .annotation_selection import invalid, resolve_selection
from .llm import ABSOLUTE_FRAGMENT
from .tools import ToolInput

LOCK = mapping_store.preview_lock
TTL = 1800
CONFIRM = {'确认设置标签':'mapping','确认映射':'mapping','确认修改人工设置并应用映射':'mapping',
           '确认创建标签':'labels','确认参考用途':'permission','确认生成参考轮次':'freeze',
           '确认使用参考轮次':'reuse'}
DECISION = re.compile(r'('+'|'.join(CONFIRM)+r'|取消当前方案|取消参考方案|取消映射方案)(?: #([0-9a-f]{32}))?[。！!]?')


@dataclass
class Review:
    kind: str
    data: dict
    card: dict
    ref: str = field(default_factory=lambda:uuid4().hex)
    expires: float = field(default_factory=lambda:monotonic()+TTL)
    members: tuple = ()


@dataclass
class Dialogue:
    intake_identity: tuple | None = None
    pending: Review | None = None
    card: dict | None = None
    receipt: tuple | None = None
    # Bounded non-authoritative edit history. Restoring always re-previews.
    previous: list = field(default_factory=list)
    view: dict = field(default_factory=dict)
    samples: dict = field(default_factory=dict)
    chosen_round: dict | None = None
    auto_draft: dict | None = None
    sam_choice: dict | None = None
    control: tuple | None = None
    mapping_paused: bool = False
    editing: str | None = None

    def publish(self, review):
        self.sam_choice = None
        if self.pending and self.pending.kind=='mapping' and review.kind!='mapping':
            self.mapping_paused = True
        self.editing = None
        self.pending, self.receipt = review, None
        self.card = dict(review.card, kind=review.kind, review_ref=review.ref)

    def peek(self):
        return self.pending if self.pending and self.pending.expires > monotonic() else None

    def current(self):
        if self.pending and self.pending.expires <= monotonic():
            if self.pending.kind=='mapping':
                self.mapping_paused = True
            self.pending = self.card = None
        return self.pending

    def close_catalog(self):
        pending = self.current()
        self.card = dict(pending.card,kind=pending.kind,review_ref=pending.ref) if pending else None
        self.view.clear()


def membership(machine, db=None):
    if not machine.tools.work:
        return ()
    if db is None:
        with connect_database(machine.tools.service.database) as connection:
            return membership(machine, connection)
    return tuple(db.execute("""SELECT ordinal,cube_id,content_hash FROM agent_session_member
                               WHERE session_id=? ORDER BY ordinal""", (machine.session_id,)))


def anchor(state):
    """Compare the actual handles, including changes that leave pending unchanged."""
    pending = state.peek()
    card = state.card or {}
    return (pending.ref if pending else None, card.get('review_ref'), card.get('view_ref'),
            state.editing, state.mapping_paused, id(state.chosen_round), id(state.auto_draft), id(state.sam_choice),
            id(state.view) if state.view else None, id(state.receipt),
            bool(pending and pending.data.get('declared')))


def session_state(service,sid,*,control_only=False):
    with LOCK:
        service.require_active(sid)
        with connect_database(service.database) as db:
            identity = db.execute("""SELECT json_extract(document_json,'$.id'),
                json_extract(document_json,'$.stage')='cancelled'
                FROM dataset_intake WHERE session_id=?""",(sid,)).fetchone()
        if control_only:
            state = service.annotation_dialogue.get(sid)
            if state is not None and state.intake_identity!=identity:
                raise invalid('导入批次已变化，请核实原任务。')
            return service.annotation_dialogue.setdefault(sid,Dialogue(intake_identity=identity))
        return _state_for_intake(service, sid, identity)


def _state_for_intake(service, sid, identity):
    state = service.annotation_dialogue.get(sid)
    if state is None or state.intake_identity!=identity:
        mapping_store.discard_previews(service.database,sid)
        state = service.annotation_dialogue[sid] = Dialogue(intake_identity=identity)
    return state


def live(service, sid, facts, memory, base):
    """Only this server projection enables actions. Events contain observations."""
    with LOCK:
        if service.active_session != sid:
            return {}
        intake = facts.workflow.intake
        identity = (intake.intake_id, intake.stage == 'cancelled') if intake else None
        state = _state_for_intake(service, sid, identity)
        pending = state.current()
        if pending and pending.kind == 'mapping':
            data = pending.data
            current = mapping_store.current_preview(service.database,data['project_id'],sid,data['intake_id'])
            if not current or current.token != data['preview_token']:
                state.mapping_paused = True
                state.pending = state.card = None
        target = service.annotation_targets.get(sid)
        from .automatic_dialogue import present_progress
        card = state.card
        if pending and pending.kind=='automatic' and (card or {}).get('review_ref')==pending.ref:
            card = dict(card,remaining_ms=max(0,int(1000*(pending.expires-monotonic()))))
        from .annotation_planner import present_brief
        task = present_progress(service, sid, service.annotation_epoch, facts.annotation) if getattr(service,'preparation',None) else None
        return dict(annotation_card=card,automatic_task=task,
                    annotation_brief=present_brief(base,state,memory,task),
                    mapping_paused=state.mapping_paused or
                    bool(memory.get('annotation_scope_expired')),
                    annotation_target_request=target['source_request_id'] if target and
                    target['target_id']==(memory.get('annotation_pending_target') or {}).get('target_id') else None)


def scope_ref(db, service, sid, check=lambda:None, *, required=False, project_labels=False, fresh_batch=False):
    row = db.execute('''SELECT context_json FROM agent_session s WHERE id=? AND project_id=?
                        AND NOT EXISTS (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)''',
                     (sid,projects.current(db))).fetchone()
    if not row:
        raise projects.denied()
    memory = json.loads(row[0])
    selection = memory.get('annotation_chosen') or memory.get('annotation_selection')
    if (project_labels or fresh_batch) and not required and not selection:
        # Project labels and an explicit new intake preview do not reuse
        # expired selections. A real selection is still resolved and pinned.
        return None, []
    if memory.get('annotation_scope_expired'):
        raise invalid('原范围已失效，请重新查询选择，或明确回复“选择整个导入批次”。')
    if not selection:
        if required:
            raise invalid('请先查询并明确选择目标图片（当前页、全部匹配或指定成员）。')
        return None, []
    ref = selection['selection_ref']
    item,_ = resolve_selection(db,service.selections,sid,ref,check=check)
    return ref,[cube for cube,_ in item.members]


def full_batch(db,service,sid,intake,check,*,preview=None):
    fresh = bool(preview and preview.fresh_batch and preview.intake == intake)
    ref,ids = scope_ref(db,service,sid,check,fresh_batch=fresh)
    if ref and set(ids) != set(intake['imported_ids']):
        raise invalid(f"已选 {len(ids)} 张。映射只能更新整个导入批次（{len(intake['imported_ids'])} 张）。"
                      '未扩大范围。如需全批，请明确回复“选择整个导入批次”。')
    return ref


def mapping_request(service,store,request,*,check=lambda:None, staged=None):
    sid = request.session_id
    with LOCK:
        state = staged.state if staged else session_state(service,sid)
        old = state.current()
        if request.action=='edit':
            if not old or old.kind!='mapping' or old.data['preview_token']!=request.preview_token or (
                    old.data['intake_id']!=request.intake_id or old.data['project_id']!=request.project_id):
                raise invalid()
            state.editing = request.preview_token
            state.pending = state.card = None
            return dict(editing=True)
        if old and old.kind != 'mapping' and request.action in ('preview','suggest'):
            raise invalid('请先完成或取消当前待确认操作。')
        if state.editing and request.action not in ('discover','apply') and request.preview_token!=state.editing:
            raise invalid('有未预览的界面编辑，请重新预览或选择整个导入批次。')
        def guard(db,intake):
            # Called after the durable receipt lookup. Exact retries can read
            # that receipt but no abandoned preview can reach the commit.
            if request.action=='apply' and (state.editing or not old or old.kind!='mapping' or
                    old.data['preview_token']!=request.preview_token or state.current() is not old
                    or (state.card or {}).get('review_ref')!=old.ref):
                raise invalid('这张映射卡已失效，请核对最新方案。')
            if state.mapping_paused:
                raise invalid('已取消本方案。请重新提出分类要求或选择整个导入批次。')
            return full_batch(db,service,sid,intake,check,preview=staged)
        try:
            result = mapping_store.request_mapping(store,request,guard=guard,check=check,
                renew=bool(staged or state.editing or not old or old.kind!='mapping'),
                staged=staged.mapping if staged else None)
        except DataError as exc:
            if (request.action == 'apply' and old and old.kind=='mapping' and request.preview_token==old.data['preview_token']
                    and exc.code!='MAPPING_REVIEW'):
                state.pending = state.card = None
                state.mapping_paused = True
                mapping_store.discard_previews(service.database,sid)
            raise
        if request.action == 'discover':
            return result
        old = state.current()
        if request.action == 'apply':
            if old and old.kind == 'mapping' and old.data['preview_token'] == request.preview_token:
                completed(state,old,mapping_receipt(result))
                state.previous.clear()
                state.view.clear()
            return result
        token = result['preview_token']
        if old and old.kind=='mapping' and old.data['preview_token']==token:
            if request.plan and (state.card or {}).get('kind')!='mapping':
                state.close_catalog()
            result['review_ref'] = old.ref
            return result
        if old and old.kind=='mapping' and old.data['intake_id']==request.intake_id:
            state.previous = (state.previous+[old.data['plan']])[-8:]
        stats = result['stats']
        data = dict(project_id=request.project_id,session_id=sid,intake_id=request.intake_id,
                    plan=result['plan'],preview_token=token)
        review = Review('mapping',data,dict(total=stats['total'],pending=stats['pending'],
                        manual=bool(stats['corrections'] or stats['review_required'])))
        state.publish(review)
        result['review_ref'] = review.ref
        return result


def mapping_receipt(result):
    return dict(stage='completed',kind='mapping',receipt_ref=result['batch_id'],total=result['total'],
                matched=result['expected'],created=result['created_labels'],
                message=(f"已为 {result['expected']} 张设置预期类别，新增 {result['created_labels']} 个标签。"
                         if result['expected'] else '本次未设置图片类别。'))


def completed(state,review,result):
    state.receipt = (review.ref,review.kind,dict(result))
    state.pending = state.card = None


def labels_snapshot(db,project):
    return folders.digest(folders.catalog(db,project))


def labels_plan(session,args):
    if args.rename_from is not None:
        from .intake_support import rename
        machine = session.machine
        intake = machine.tools.data_intake
        batch = intake.read(session.sid)
        if (not batch or batch != session.intake or batch['stage'] == 'cancelled' or machine.tools.work
                or len(args.names) != 1 or args.rename_from not in session.text or not args.names[0].strip()
                or len(args.names[0]) > 100 or re.search(r'[\x00-\x1f\x7f]', args.names[0])):
            raise invalid('请核对当前批次和要改名的标签。')
        answer = rename(machine, batch, session.text, (args.rename_from, args.names[0].strip()))
        session.check()
        session.rename_preview = batch.get('rename_preview')
        return dict(stage='rename' if session.rename_preview else 'clarify', kind='labels', message=answer)
    # Match LabelStore.ensure_names: the first spelling wins within a batch.
    unique = {}
    for name in args.names:
        unique.setdefault(name.strip().casefold(), name.strip())
    names = list(unique.values())
    if any(not s or len(s)>100 or re.search(r'[\x00-\x1f\x7f]',s) for s in names):
        raise invalid('请提供 1 至 100 字符的有效标签名称。')
    with connect_database(session.service.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        palette = folders.catalog(db,project)
        active = [r for r in palette if not r['deleted']]
        if not names:
            session.state.view = dict(tool='labels.plan',args=args.model_dump())
            start = (args.page-1)*10
            page = active[start:start+10]
            return dict(stage='catalog',kind='labels',total=len(active),
                        message=f'当前项目有 {len(active)} 个有效标签，第 {args.page} 页。'
                                +'、'.join(mapping_tools.clean(r['name']) for r in page))
        if session.machine.tools.work:
            raise invalid('项目标签需要在全局会话中设置。')
        ref,_ = scope_ref(db,session.service,session.sid,session.check,project_labels=True)
        marks = []
        for name in names:
            matches = [r for r in active if r['name'].casefold()==name.casefold()]
            marks.append('冲突' if len(matches)>1 or any(r['is_background'] for r in matches)
                         else '复用' if matches else '新增')
        stats = Counter(marks)
        lines = [f'{name} · {mark}' for name,mark in zip(names,marks)]
        if stats['冲突']:
            return dict(stage='blocked',kind='labels',message='请先核对冲突标签。'+'、'.join(
                name for name,mark in zip(names,marks) if mark=='冲突')[:350])
        card = dict(total=len(names),lines=lines,title='创建项目标签',
                    note=f"新增 {stats['新增']} 个，复用 {stats['复用']} 个。不会修改标注。")
        session.state.publish(Review('labels',dict(names=names,project=project,stamp=folders.digest(palette),
                                    intake=session.intake.get('id'),selection=ref),card))
        return dict(stage='preview',kind='labels',total=len(names),message=card['note']+'核对名称后回复“确认创建标签”。')


def apply_labels(session,data):
    def guard(db):
        if labels_snapshot(db,data['project']) != data['stamp'] or session.intake.get('id')!=data['intake']:
            raise invalid('标签或导入批次已变化，请重新预览。')
        if scope_ref(db,session.service,session.sid,session.check,project_labels=True)[0]!=data['selection']:
            raise invalid()
        session.check()
    rows = LabelStore(session.service.database).ensure_names(data['project'],data['names'],guard=guard)
    if session.intake:
        session.intake.update(labels=rows,label_form_open=False)
        session.intake.pop('label_draft',None)
        session.machine.tools.data_intake.save(session.sid,session.intake)
        session.labels_updated = True
    created = sum(not r['existing'] for r in rows)
    message = f'已新增 {created} 个项目标签，复用 {len(rows)-created} 个。'
    if session.intake.get('stage')=='imported':
        message += '创建标签名不会自动给图片分配类别。未绑定的图片请先点「按文件夹绑定类别」并核对映射，再预览自动标注。'
    return dict(stage='completed',kind='labels',total=len(rows),created=created,message=message)


class LabelIntent(ToolInput):
    rename_from: str | None = Field(default=None, min_length=1, max_length=100,
                                    description='改名预览的原标签，names 只传一个新名称')
    names: list[str] = Field(default_factory=list,max_length=100)
    page: int = Field(default=1,ge=1)


class MappingIntent(ToolInput):
    operation: Literal['basis','view','keep','add','merge','unmerge','all','correct','exclude',
                       'restore','automatic','reset','undo','skip','review','clarify']
    scope: Literal['intake','subset','project','selection']='intake'
    names: list[str] = Field(default_factory=list,max_length=256)
    name: str = Field(default='',max_length=100)
    basis: Literal['material','category','code','directory','file','table','sheet','other']='other'
    status: Literal['','missing','unmatched','multiple','conflict','issues','excluded','multiple_conflict']=''
    page: int = Field(default=1,ge=1,le=100000)
    question: str = Field(default='',max_length=180)


class ReferenceIntent(ToolInput):
    page: int = Field(default=1,ge=1,le=100000)
    category: str = Field(default='',max_length=100)
    show: Literal['all','unauthorized','missing','test','eligible','rounds']='all'
    grouping: Literal['object','batch']='object'


class PermissionIntent(ToolInput):
    purpose: Literal['reference','exclude','test','revoke'] | None = None
    object_id: str | None = Field(default=None,min_length=1,max_length=80)
    batch: str | None = Field(default=None,min_length=1,max_length=80)


class RoundIntent(ToolInput):
    operation: Literal['new','reuse','replace']='new'
    grouping: Literal['object','batch']='object'
    edge_mode: Literal['purify','sam']='purify'
    cross_acquisition: bool=False


MAPPING_PROMPT = """按文件夹或目录创建、绑定标签必须调用 mapping.plan(operation='basis', basis='directory') 预览并等待确认，可从自动标注引导直接切换。view 仅查看或筛选，不产生确认卡。只保留类别用 keep，增加用 add，合并或改名用 merge（names 原名、name 新名），恢复用 unmerge，恢复全部类别用 all。纠正目录用 correct，排除用 exclude，恢复用 restore，清空人工覆盖用 automatic，否定跳过用 review，换依据用 basis。部分图片或目录用 subset，当前选择 selection，全项目 project，本批类目或目录调整用 intake。"""


def reply_state(result):
    stage = result.get('stage')
    needs_input = stage in ('blocked','scope') or result.get('kind') == 'clarify' or 'error' in result
    if needs_input:
        return dict(reply_status='needs_input', task_result='needs_input')
    if stage == 'preview':
        return dict(reply_status='needs_confirmation', task_result='previewed')
    if stage in ('submitted', 'queued', 'running', 'canceling'):
        outcome = 'working'
    elif stage in ('failed', 'interrupted', 'partial', 'canceled', 'cancelled'):
        outcome = stage
    elif stage == 'completed':
        outcome = 'succeeded'
    else:
        outcome = 'observed'
    return dict(reply_status='replied', task_result=outcome)


class Turn:
    def __init__(self,machine,text,*,control_only=False):
        self.machine,self.text = machine,text
        self.ui_action = None
        self.fresh_batch = False
        self.service,self.sid = machine.tools.service,machine.session_id
        self.epoch = machine.tools.annotation_epoch
        self.check()
        self.live = self.state = session_state(self.service,self.sid,control_only=control_only)
        self.anchor = anchor(self.live)
        self.members = membership(machine)
        self.mapping = []
        self.range = None
        self.prepared = False
        self.expected_task = (self.service.preparation.read(None, owner=self.sid)
                              if getattr(self.service, 'preparation', None) else None)
        self.memory = machine.store.context(self.sid)
        self.intake = machine.tools.data_intake.read(self.sid) or {}
        self.steps = []
        self.business = None
        self.rename_preview = None
        self.labels_updated = False
        self.facts = {}
        self.fallback = ''

    def check(self):
        self.service.require_active(self.sid,self.epoch)
        if hasattr(self,'state') and self.service.annotation_dialogue.get(self.sid) is not self.live:
            raise invalid('导入批次已更换，请重新查询。')
        control = getattr(self.machine,'control',None)
        if control:
            control.check()

    def step(self,name,summary):
        self.steps.append((name,summary))

    def require_user(self):
        self.check()
        request = getattr(self.machine,'request_id',None)
        with connect_database(self.service.database) as db:
            event = db.execute("""SELECT e.payload_json,r.input_kind,r.payload_hash FROM agent_session_request r
                JOIN agent_session_event e USING(session_id,request_id)
                WHERE r.session_id=? AND r.request_id=? AND r.status='running'
                AND r.boot_id=? AND e.kind='user' AND e.origin='live' AND e.source_key=?""",
                (self.sid,request,self.service.boot_id,f'{request}:input')).fetchone()
        from .sessions import digest
        if (not event or json.loads(event[0]).get('content','').strip()!=self.text
                or event[1] != ('ui_action' if self.ui_action else 'content')
                or self.ui_action and event[2] != digest({'ui_action':self.ui_action})):
            raise invalid('需要本轮用户直接确认。')

    def decide(self,command,ref):
        from . import reference_dialogue
        self.require_user()
        state = self.state
        pending = state.current()
        kind = (command if command != 'cancel' else None) if self.ui_action else CONFIRM.get(command)
        if not pending:
            if kind and state.receipt and state.receipt[1]==kind and (not ref or ref==state.receipt[0]):
                if kind=='mapping':
                    with connect_database(self.service.database) as db:
                        if not db.execute('SELECT 1 FROM folder_batch WHERE id=? AND project_id=? AND undone IS NULL',
                                          (state.receipt[2]['receipt_ref'],projects.current(db))).fetchone():
                            raise invalid('映射已撤销或不可用，请重新预览。')
                return dict(state.receipt[2])
            raise invalid('没有对应的有效待确认方案，请重新预览。')
        if ref and pending.ref != ref or kind and pending.kind!=kind:
            raise invalid('确认与当前方案不符，请核对最新预览。')
        if (state.card or {}).get('review_ref')!=pending.ref:
            raise invalid('当前在查看参考目录，请先关闭目录并核对待确认卡片。')
        if not kind:
            if command=='取消参考方案' and pending.kind not in ('freeze','permission','reuse'):
                raise invalid()
            if command=='取消映射方案' and pending.kind!='mapping':
                raise invalid()
            if pending.kind=='automatic':
                state.auto_draft = None
                state.sam_choice = None
            if pending.kind=='mapping':
                mapping_store.discard_previews(self.service.database,self.sid)
                state.previous.clear()
                state.view.clear()
                state.mapping_paused = True
            state.pending = state.card = None
            return dict(stage='cancelled',kind=pending.kind,message='已取消待确认方案，已保存的内容保留。')
        if pending.members != membership(self.machine):
            raise invalid('会话成员版本已变化，请重新核对。')
        data = pending.data
        if kind=='mapping':
            from spectrumagent.api.annotations import MappingRequest
            manual = command=='确认修改人工设置并应用映射'
            if pending.card['manual'] and not manual:
                raise invalid('本次涉及人工设置。请核对变更后勾选单独确认，或回复“确认修改人工设置并应用映射”。')
            request = MappingRequest(**data,action='apply',confirm_changes=manual)
            result = mapping_receipt(mapping_request(self.service,LabelStore(self.service.database),
                                                      request,check=self.check))
        else:
            try:
                result = apply_labels(self,data) if kind=='labels' else reference_dialogue.apply(self,pending)
            except (DataError,OSError,KeyError,TypeError,ValueError):
                state.pending = state.card = None
                if kind in ('permission','freeze','reuse'):
                    state.samples.clear()
                    state.chosen_round = None
                raise
        result.setdefault('receipt_ref',pending.ref)
        completed(state,pending,result)
        return result

    def local_choice(self):
        """Exact card actions and offline controls only. Never a model permission."""
        from . import automatic_dialogue as auto
        text = self.text.strip(' 。！!')
        shortcut = auto.offline_choice(self)
        if shortcut:
            return shortcut
        # Local shortcuts for card actions and unambiguous read-only requests.
        if text in ('打开参考目录','打开参考轮次列表','更换参考样本'):
            return 'references.catalog', dict(show='rounds' if '轮次' in text else 'all')
        if text in ('下一页','上一页') and self.state.view:
            view = self.state.view
            return view['tool'],dict(view['args'],page=max(1,view['args'].get('page',1)+(1 if text=='下一页' else -1)))
        if text in ('查看项目标签','查看已有标签','查看标签'):
            return 'labels.plan',{}
        if text=='取消排除':
            return 'mapping.plan',dict(operation='restore')
        if text in ('查看异常','查看未匹配目录','查看材质为空的数据','查看多值及冲突项目','查看当前映射'):
            return 'mapping.plan',dict(operation='view',status={'查看异常':'issues','查看未匹配目录':'unmatched',
                '查看材质为空的数据':'missing','查看多值及冲突项目':'multiple_conflict'}.get(text,''))
        if text in ('恢复全部类别','取消刚才的合并','恢复原始字段名称','恢复自动识别','撤销上一步','取消刚才的修改'):
            return 'mapping.plan',dict(operation={'恢复全部类别':'all','取消刚才的合并':'undo',
                '恢复原始字段名称':'unmerge','恢复自动识别':'automatic'}.get(text,'undo'))
        if re.fullmatch(r'(?:请|帮我)?按(?:照)?材质(?:分类|设置标签|打标签)?',text):
            return 'mapping.plan',dict(operation='basis',basis='material')
        if intake_support.FOLDER_LABELS.fullmatch(text):
            return 'mapping.plan',dict(operation='basis',basis='directory')
        if text in ('按品类分类','切换到编码分类','根据对应表分类'):
            return 'mapping.plan',dict(operation='basis',basis={'按品类分类':'category','切换到编码分类':'code'}.get(text,'table'))
        if re.fullmatch(r'(?:查看|使用|复用)参考轮次\s*B[0-9a-f]{10}',text,re.I) and not text.startswith('查看'):
            return 'references.round',dict(operation='reuse')
        if re.fullmatch(r'(?:使用|用)之前的参考样本|使用已授权参考样本|重新冻结参考轮次|创建新的参考轮次|用参考区域 [Ra-f0-9、]+ 预览参考轮次|重新预览参考轮次 B[0-9a-f]{10}',text):
            return 'references.round',{}
        if text.startswith('登记参考区域 '):
            obj = re.search(r'实物编号为“([^”]+)”',text)
            batch = re.search(r'批次为“([^”]+)”',text)
            purposes = {'授权作为参考':'reference','保留为独立测试':'test','排除参考用途':'exclude','撤销参考授权':'revoke'}
            return 'references.plan',dict(object_id=obj[1] if obj else None,batch=batch[1] if batch else None,
                purpose=purposes.get(text.split('，')[-1]))
        if self.state.current() and self.state.pending.kind=='mapping' and re.search(
                r'(?:不要|不用|别|不再|不)跳过|(?:未知|不明|没有|缺少).*保留',text):
            return 'mapping.plan',dict(operation='review')
        return 'annotation.guide',dict(mode='next')

    def execute(self,decision,explicit_labels,planned=None):
        if decision:
            if decision[0]=='automatic':
                from .automatic_dialogue import confirm
                return 'annotation.review',confirm(self,*decision[1:])
            with LOCK:
                return 'annotation.review',self.decide(*decision)
        if (self.ui_action and self.ui_action.get('operation')=='close' or
                not self.ui_action and self.text.strip(' 。！!')=='关闭参考目录'):
            with LOCK:
                self.check()
                if (self.state.card or {}).get('kind') not in ('catalog','rounds'):
                    raise invalid('当前没有打开的参考目录。')
                self.state.close_catalog()
                return 'annotation.review',dict(stage='closed',kind='catalog',message='已关闭参考目录。')
        if self.text.strip(' 。！!')=='选择整个导入批次':
            with LOCK:
                self.check()
                first = self.machine.tools.invoke('annotations.status_batch',dict(scope='intake'))
                if not first.get('selection_ref') or not first.get('total_count'):
                    raise invalid('当前导入批次没有可选择的成员。')
                self.machine.tools.user_content = self.text
                args = dict(selection_ref=first['selection_ref'],select='all')
                summary = self.machine.tools.invoke('annotations.status_batch',args)
                if not summary.get('selection_ref') or not summary.get('total_count'):
                    raise invalid()
                self.memory = context.observe(self.memory,'annotations.status_batch',args,summary)
                self.machine.store.save_context(self.sid,self.memory)
                mapping_store.discard_previews(self.service.database,self.sid)
                self.state.pending = self.state.card = None
                self.state.mapping_paused = False
                self.state.editing = None
                self.state.view.clear()
                self.state.previous.clear()
                self.state.receipt = None
                self.state.chosen_round = None
                self.state.auto_draft = None
                self.state.sam_choice = None
                return 'annotation.review',dict(stage='selected',kind='mapping',total=summary['total_count'],
                    message=f"已重新选择导入批次的 {summary['total_count']} 张图片。请指定分类依据或查看当前映射。")
        before = self.state.current()
        if planned is not None:
            planned_before,(name,args) = planned
            if before is not planned_before:
                raise invalid('预览在规划期间已变化，请核对新方案。')
        elif explicit_labels is not None:
            name,args = 'labels.plan',dict(names=explicit_labels)
        else:
            name,args = self.local_choice()
        from .annotation_planner import TOOLS
        from . import automatic_dialogue, reference_dialogue
        model = (ReferenceIntent if name == 'references.catalog' else
                 automatic_dialogue.TaskIntent if name == 'automatic.task' else TOOLS[name][0])
        validated = model.model_validate(args, strict=True)
        if name == 'references.catalog':
            with LOCK:
                self.check()
                if anchor(self.live) != self.anchor or self.live.editing:
                    raise invalid()
                if (self.ui_action and self.ui_action.get('operation') == 'replace'
                        or not self.ui_action and self.text.strip(' 。！!') == '更换参考样本'):
                    if before and before.kind in ('permission','freeze','reuse','automatic'):
                        self.state.pending = self.state.card = None
                    self.state.chosen_round = self.state.receipt = None
                return name, reference_dialogue.catalog(self, validated)
        if name == 'automatic.task' and validated.action not in automatic_dialogue.RETRY:
            return name, automatic_dialogue.task(self, validated)
        return name, self.prepare(name, validated, before, explicit_labels)

    def prepare(self, name, validated, before, explicit_labels=None):
        """Compute on a detached dialogue. Only publication can replace the live card."""
        from . import automatic_dialogue as auto, reference_dialogue, mapping_dialogue
        from .annotation_planner import guide
        args = validated.model_dump(exclude_unset=True)
        with LOCK:
            self.check()
            if self.live.peek() is not before or anchor(self.live) != self.anchor:
                raise invalid('方案或选区已变化，请重新核对。')
            self.before = before
            self.state = replace(self.live, pending=before, previous=list(self.live.previous),
                                 view=dict(self.live.view), samples=dict(self.live.samples))
            self.prepared = True
        if name == 'annotation.guide':
            return guide(self, validated)
        if name in ('automatic.plan','automatic.task'):
            control = None if self.ui_action else auto.TASK_CONTROL.fullmatch(self.text.strip(' 。！!'))
            if control and (auto.progress(self.service,self.sid) or {}).get('control_ref')!=control[2]:
                raise invalid('自动标注任务已经变化，请重新查看任务。')
            with LOCK:
                self.check()
                planning = (name=='automatic.plan' and validated.operation not in ('capabilities','clarify')
                            or name=='automatic.task' and validated.action in ('retry_failed','retry_empty','retry_members','resume'))
                if planning and before and before.kind!='automatic':
                    raise invalid('请先完成或取消当前待确认方案，再预览自动标注。')
                if before is not self.state.current() or (self.state.editing and (
                        name!='automatic.task' or args.get('action') not in ('progress','results','errors','empty'))):
                    raise invalid('界面或方案已更改，请重新预览。')
                self.before = before
            self.selections = self.service.selections.staged()
            return (auto.preview if name == 'automatic.plan' else auto.task)(self, validated)
        with LOCK:
            self.check()
            if before is not self.live.peek() or anchor(self.live) != self.anchor:
                raise invalid('预览在规划期间已变化，请核对新方案。')
            if self.state.editing:
                raise invalid('界面有未预览的修改。请重新预览，或重新选择整个导入批次。')
            # The model proposes a preview. Require the actual names in the
            # request and a separate bound review before any label is written.
            if (name=='labels.plan' and args.get('names') and explicit_labels is None
                    and not all(isinstance(n,str) and n in self.text for n in args['names'])):
                raise invalid('请明确提供要创建的标签名称。')
            read_only = (name=='labels.plan' and not validated.names
                         or name=='mapping.plan' and validated.operation in ('view','clarify'))
            switch_guide = (name == 'mapping.plan' and validated.operation == 'basis'
                            and validated.basis == 'directory' and before and before.kind == 'automatic'
                            and before.data.get('guide') in ('scope', 'method'))
            if not read_only and not switch_guide and before and before.kind not in {
                    'labels.plan':('labels',), 'mapping.plan':('mapping',),
                    'references.plan':('permission',), 'references.round':('freeze','reuse')}.get(name,()):
                raise invalid('请先完成或取消当前待确认方案，未更改原预览。')
            if not read_only and name!='mapping.plan' and explicit_labels is None and re.search(
                    '不要|禁止|先别|并非|是否|怎么|如何|[?？]',self.text):
                raise invalid('未修改方案。请明确指定需要预览的操作。')
            handlers = {'labels.plan': labels_plan, 'mapping.plan': mapping_dialogue.plan,
                        'references.plan': reference_dialogue.configure,
                        'references.round': reference_dialogue.round_plan}
            if switch_guide:
                # Only retire the staged guide. A failed preview leaves the live card intact.
                self.state.pending = self.state.card = self.state.auto_draft = None
            return handlers[name](self, validated)


def generate(machine,text,decision=None,explicit_labels=None,*,turn=None,planned=None,expected_intake=None,ui_action=None):
    sid,store = machine.session_id,machine.store
    row = store.new_round(sid,text,[],'running')
    saved = None
    try:
        turn = turn or Turn(machine,text)
        if expected_intake is not None and (expected_intake != turn.intake.get('id')
                                             or turn.intake.get('stage') == 'cancelled'):
            raise invalid('导入卡片已失效，请重新查看项目标签。')
        turn.model_planned = planned is not None and not ui_action
        if ui_action:
            from .annotation_actions import resolve
            turn.ui_action = ui_action
            turn.require_user()
            decision,planned = resolve(turn,ui_action)
        name,result = turn.execute(decision,explicit_labels,planned)
        answer = result['message']
        result = {k:v for k,v in result.items() if k!='message'}
        turn.check()
        if turn.prepared:
            from .annotation_publication import publish
            saved = publish(turn, row, name, {}, result, answer)
        elif name!='annotation.guide':
            with LOCK:
                turn.check()
                state = context.observe(store.context(sid),name,{},result,row['id'])
                store.save_context(sid,state)
        steps = turn.steps+[(name,result)]
    except DataError as error:
        answer = ABSOLUTE_FRAGMENT.sub('本地来源',error.payload.detail)[:500]
        steps = [('annotation.review',dict(error=error.code))]
    except (OSError,KeyError,IndexError,TypeError,ValueError,RuntimeError):
        answer = '无法核实当前方案、来源或所选区域。请重新查询并核对。'
        steps = [('annotation.review',dict(error='INVALID_REVIEW'))]
    except Exception:
        if not turn or not turn.business:
            store.cancel_running(row['id'])
            raise
    except BaseException:
        store.cancel_running(row['id'])
        raise
    if turn and turn.business:
        answer = turn.business['message']
        steps = [('annotation.review',{k:v for k,v in turn.business.items() if k!='message'})]
    try:
        if saved:
            events = [machine._step_event(saved)]
        else:
            events = [machine._step_event(store.add_step(row,tool,{},'error' if 'error' in summary else 'ok',summary,0))
                      for tool,summary in steps]
            store.save_answer(row['id'],answer)
            store.round_status(row['id'],'done')
    except Exception:
        if not turn or not turn.business:
            raise
        store.cancel_running(row['id'])
        events = []
    yield from events
    projection = {}
    if turn and turn.labels_updated:
        # A failed UI refresh cannot invalidate an already confirmed label write.
        try:
            intake = machine.tools.data_intake
            intake.refresh_annotations(turn.intake)
            projection['data_intake'] = intake.card(turn.intake)
        except (DataError, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            pass
    from . import route_trace
    route_trace.planning('local_receipt', steps[-1][1].get('stage', 'error'))
    yield 'done',dict(content=answer,step_count=len(events),request_status='finished',
                      **reply_state(steps[-1][1]), **projection)


def route(machine, content, *, online=False):
    """Called only on the original composer input, before step-plan substitution."""
    if not content or not getattr(machine.tools,'data_intake',None) or not hasattr(machine.tools,'annotation_epoch'):
        return None
    text = content.strip()
    from . import automatic_dialogue as auto
    with LOCK:
        bound = auto.decision(text,machine.tools.service.annotation_dialogue.get(machine.session_id),online=online)
        if bound:
            return generate(machine,text,bound)
        if not online and text.strip(' 。！!') in {'放弃创建标签','取消创建标签','先不分','先不分类','跳过标签','先不建标签','稍后再分','标签以后再说'}:
            current = machine.tools.service.annotation_dialogue.get(machine.session_id)
            pending = current.current() if current else None
            if pending and pending.kind in ('labels','mapping'):
                return generate(machine,text,('取消当前方案',pending.ref))
    decision = DECISION.fullmatch(text)
    if decision and (not online or decision[2]):
        with LOCK:
            command,ref = decision.groups()
            state = machine.tools.service.annotation_dialogue.get(machine.session_id)
            pending = state.current() if state else None
            if not ref and command=='取消当前方案' and not pending:
                return None
            # Bind even a bare reply before the stream is advanced. A later
            # edit cannot acquire a confirmation already admitted for A.
            if not ref:
                ref = pending.ref if pending else state.receipt[0] if state and state.receipt else 'missing'
            return generate(machine,text,(command,ref))
    # Structured controls carry references or have a single, bounded meaning.
    # Free text (including natural variants of these controls) is planned later.
    from . import automatic_chat
    command = text.strip(' 。！!')
    if not online and (command in automatic_chat.RESULTS | automatic_chat.PROGRESS or
                       automatic_chat.parse(text, machine.tools.service.annotation_dialogue.get(machine.session_id)) is not None):
        return generate(machine,text)
    if auto.TASK_CONTROL.fullmatch(text) or text in {'选择整个导入批次','关闭参考目录',
                '打开参考目录','打开参考轮次列表','更换参考样本'}:
        return generate(machine,text)
    state = machine.tools.service.annotation_dialogue.get(machine.session_id)
    if text in {'下一页','上一页'} and state and state.view:
        return generate(machine,text)
    return None
