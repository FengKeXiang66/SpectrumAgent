"""Offer annotation previews inside the main model turn; retain local offline controls."""
import json
import re
from typing import Literal

from pydantic import Field, model_validator

from backend.database import connect_database
from spectrumagent import projects
from . import annotation_dialogue as dialogue, automatic_dialogue as automatic
from .annotation_selection import invalid
from .llm import ABSOLUTE_FRAGMENT, OpenAICompatibleClient, read_settings
from .mapping_tools import clean, encode
from .tools import ToolInput
from .tool_policy import PLANNING
from .tool_context import annotation_request, owner_session
from . import reference_dialogue


class CanvasCommand(ToolInput):
    """Navigation and review only. The client owns the image and all confirmations."""
    action: Literal['next', 'prev', 'goto', 'move', 'brush', 'polygon', 'erase', 'remove',
                    'radius', 'label', 'original', 'overlay', 'undo', 'cancel', 'check',
                    'single', 'batch', 'close']
    image_number: int | None = Field(default=None, ge=1, le=1000)
    radius: int | None = Field(default=None, ge=1, le=32)
    label: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode='after')
    def arguments_match_action(self):
        parameter = {'goto': 'image_number', 'radius': 'radius', 'label': 'label'}.get(self.action)
        if set(self.model_dump(exclude_none=True)) - {'action'} != ({parameter} if parameter else set()):
            raise ValueError('请只填写对应操作需要的图片序号、橡皮半径或已有标签名。')
        if self.label is not None and not self.label.strip():
            raise ValueError('请提供已有标签名。')
        return self


class GuideIntent(ToolInput):
    mode: Literal['next','manual','clarify','explain','canvas']
    canvas: CanvasCommand | None = None
    question: str = Field(default='',max_length=150)
    explanation: str = Field(default='',max_length=220)

    @model_validator(mode='after')
    def check_canvas(self):
        if (self.mode == 'canvas') != (self.canvas is not None):
            raise ValueError('仅操作当前对话画布时使用 mode=canvas 并提供 canvas.action。')
        return self


class RetryIntent(ToolInput):
    action: Literal['retry_failed', 'retry_empty', 'retry_members', 'resume']
    images: list[str] = Field(default_factory=list, max_length=1000)


# One source for both native tools and the local controller. Only bound controls
# can use the broader TaskIntent and the interactive reference directory.
TOOLS = {
    'annotation.guide': (GuideIntent, '标注引导。manual 打开对话人工标注，canvas 操作已打开的对话画布，不能代为确认或写入。'),
    'automatic.plan': (automatic.PlanIntent, '批量自动标注方案。只预览或调整，不启动。sam_trial_letter 仅指定最新 SAM 试算方案。'),
    'automatic.task': (RetryIntent, '仅预览失败、未检出、指定成员重试或继续未尝试项。查询用 annotations.observe。'),
    'mapping.plan': (dialogue.MappingIntent, '整批按文件夹绑定类别用 operation=basis、basis=directory 生成确认卡。view 仅查看。'),
    'labels.plan': (dialogue.LabelIntent, '查看项目标签，names 预览新增或复用，改名另传 rename_from。'),
    'references.plan': (dialogue.PermissionIntent, '仅按本条用户指定的 R 区域预览用途或分组修改。不能划分训练图片。'),
    'references.round': (dialogue.RoundIntent, '为已选目标预览冻结或复用参考轮次。引用由服务端核验。'),
}


def register_planning(registry, sessions):
    if TOOLS.keys() != PLANNING:
        raise ValueError('annotation tool policy mismatch')
    for name, (model, description) in TOOLS.items():
        registry.register(name, model, description,
                          (lambda args, name=name: dispatch(name, args)) if sessions is not None else None)


POLICY = """仅标注请求可用标注规划工具，每次单独调用一个。只查询或制卡，真实确认由用户完成。标注操作的状态以实际回执为准，未取得执行回执时不得声称已执行。项目标签、映射、参考用途和选中轮次不代表核验通过，不猜材质。参考样本用于轮廓提纯，不代填独立性声明。"""


def brief(service, sid, state, memory, *, session=None):
    """Shared UI/model facts. No source paths, handles, credentials or member lists."""
    from spectrumagent.experiments.session_state import _intake
    with connect_database(service.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        scope = db.execute("""SELECT a.scope_kind FROM agent_session_scope a
            JOIN agent_session s ON s.id=a.session_id WHERE s.id=? AND s.project_id=?
            AND NOT EXISTS (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)""",(sid,project)).fetchone()
        if not scope:
            return None
        if session is not None:
            if project != session.workflow.project_id or sid != session.workflow.session_id:
                raise projects.denied()
            intake, task = session.workflow.intake, session.annotation
        else:
            intake = _intake(db,sid,project) if scope[0]=='global' else None
            task = None
            if getattr(service, 'preparation', None):
                from spectrumagent.annotation.progress import owned_progress_in
                task = owned_progress_in(db, sid)
        base = brief_in(db, sid, project, scope[0], intake)
    return present_brief(base, state, memory, task)


def brief_in(db, sid, project, scope, intake):
    if scope != 'global':
        intake = None
    imported = intake.imported_count if intake and intake.stage=='imported' else 0
    saved = intake.ready_count if imported else 0
    mapped = bool(imported and db.execute("""SELECT 1 FROM folder_mapping m JOIN folder_batch b
        ON b.id=m.batch_id WHERE b.project_id=? AND m.intake_id=? AND b.undone IS NULL LIMIT 1""",
        (project,intake.intake_id)).fetchone())
    labels = db.execute("""SELECT name,count(*) OVER () FROM label WHERE project_id=?
        AND deleted_at IS NULL AND is_background=0 ORDER BY sort_order,id LIMIT 8""",(project,)).fetchall()
    return dict(stage=intake.stage if intake else scope,imported=imported,saved=saved,
                remaining=max(0,imported-saved),label_count=labels[0][1] if labels else 0,
                labels=[clean(r[0])[:40] for r in labels],mapping_record=mapped)


def present_brief(base, state, memory, task):
    pending = state.peek()
    return dict(base, round_selected=bool(state.chosen_round),
                selected=(memory.get('annotation_chosen') or {}).get('total_count'),
                browsed=(memory.get('annotation_selection') or {}).get('total_count'),
                expired=bool(memory.get('annotation_scope_expired')),
                pending=pending.kind if pending else None,card=(state.card or {}).get('kind'),
                last_confirmed=state.receipt[1] if state.receipt else None,
                task={k:task[k] for k in ('status','operation','total','done','failed','empty') if k in task}
                     if task else None)


def hints(turn, *, session=None, memory=None):
    state = turn.state
    facts = brief(turn.service, turn.sid, state, turn.memory if memory is None else memory, session=session)
    if not facts:
        raise projects.denied()
    config = (state.auto_draft or {}).get('config',{})
    facts['config'] = {k:config[k] for k in automatic.DEFAULTS if k in config} if state.peek() else {}
    if state.peek() and state.peek().data.get('sam'):
        facts['config'] = dict(operation=config['operation'],sam_trial_letter=state.peek().data['sam']['source']['letter'])
    if facts['pending'] == 'automatic' and state.auto_draft:
        facts['last_parameter'] = state.auto_draft.get('last_parameter')
    if state.view:
        args = state.view.get('args',{})
        facts['view'] = dict(tool=state.view.get('tool'),page=args.get('page',1),
                             filter=clean(args.get('status') or args.get('show') or args.get('action')))
    if facts['pending']=='mapping':
        plan = state.pending.data['plan']
        facts['mapping'] = dict(keep=[clean(n)[:30] for n in plan['keep'][:8]],
            merge=[{k:clean(v)[:30] for k,v in m.items()} for m in plan['merge'][:5]],
            target=clean(plan['target']),skip=plan['unresolved']=='skip',
            keep_total=len(plan['keep']), merge_total=len(plan['merge']),
            truncated=len(plan['keep']) > 8 or len(plan['merge']) > 5)
    return facts


def guide(turn,args):
    facts = turn.facts
    question = args.question.strip()
    # Model prose is display-only. Keep counts, execution state and all control
    # instructions in locally generated receipts.
    prose = question
    allowed = bool(prose and not re.search(
        r'[\r\n#<>\[\]]|://|\b[0-9a-f]{16,}\b|\d+\s*(?:张|个|%|％)|'
        r'确认(?:开始|创建|映射|保存|重试)',prose,re.I))
    if args.mode=='clarify':
        note = (question if allowed and question.endswith(('？','?')) else
                '请说明要修改哪个设置？' if facts.get('pending') else '请说明要处理哪些图片？')
    elif args.mode=='explain':
        note = ('轮廓分割用于定位物体，预期类别用于核对图片类别。'
                '人工核查并正式保存后即可使用标注。按实物隔离时才需核对实物编号。')
    elif args.mode in ('manual', 'canvas'):
        if turn.before or turn.state.editing:
            raise invalid('请先完成或取消当前标注方案。')
        cubes = getattr(turn.machine, 'sampling_cubes', None)
        if args.canvas:
            if not cubes:
                raise invalid('请先打开对话标注画布。')
            if args.canvas.image_number and args.canvas.image_number > len(cubes):
                raise invalid(f'请选择画布第 1 至 {len(cubes)} 张图。')
            turn.canvas_command = args.canvas.model_dump(exclude_none=True)
            note = '请在画布查看操作结果。'
            if args.canvas.action in ('single', 'batch', 'check', 'label', 'undo'):
                note = '请在画布核对操作。尚未写入标注。'
        else:
            command = dict(action='open')
            if not cubes:
                if turn.machine.tools.work:
                    command['targets'] = [row[1] for row in turn.members]
                elif turn.intake.get('stage') == 'imported':
                    command.update(intake_id=turn.intake['id'], targets=turn.intake['imported_ids'])
                if 'targets' in command and not command['targets']:
                    raise invalid('当前范围没有可标注图片。')
            turn.canvas_command = command
            note = '请在对话画布逐张核对图片和类别，标注后再确认保存。'
    elif facts.get('pending'):
        note = '当前有待核对的方案。可继续调整，核对后明确说明要执行的操作。'
    elif (facts.get('task') or {}).get('status') in ('queued','running','canceling'):
        note = '自动标注任务尚未结束，可以直接问当前进度。'
    elif facts.get('expired') or facts.get('browsed') is not None and not facts.get('selected'):
        note = '请明确选择当前页、全部匹配结果或当前导入批次，再预览自动标注。'
    elif facts.get('remaining') or facts.get('selected'):
        scope = (f"已选 {facts['selected']} 张。" if facts.get('selected') else
                 f"本批 {facts['imported']} 张，尚未保存标注 {facts['remaining']} 张。")
        note = scope+'可以先在对话里预览自动标注，确认方案后再启动。也可以进入工作台人工点选。'
        if not facts['mapping_record'] and not facts['round_selected']:
            note = scope+'仅创建标签名不会给图片分配类别。请先绑定每张图片的类别，再预览自动标注，或直接人工标注。'
    else:
        note = '请先查看并选择待处理图片，或导入一批原图。'
    if turn.fallback:
        note = turn.fallback+note
    return dict(stage='guide',kind=args.mode,message=note)


def offline_reason(llm):
    if isinstance(llm,OpenAICompatibleClient):
        settings = read_settings(llm.database)
        if not settings.egress_enabled:
            return 'egress_disabled'
        if not settings.model or not settings.base_url:
            return 'unconfigured'
    elif not llm:
        return 'no_model'
    return None


def enabled(llm):
    return offline_reason(llm) is None


def offline(turn):
    from .data_intake import LABEL_NAMES
    labels = LABEL_NAMES.fullmatch(turn.text)
    if labels and not re.search(r'按|依据|根据|对应表|[?？]',labels[1]):
        names = [s.strip(' “”—"‘’') for s in re.split(
            r'[、,，;；\r\n]+|(?<=[a-zA-Z0-9])\s*(?:和|以及)\s*(?=[a-zA-Z0-9])',labels[1].strip('。！! ')) if s.strip()]
        if names:
            return 'labels.plan',dict(names=names)
    return turn.local_choice()


def canvas_requested(text):
    # Only constrain handoff to the old canvas. This does not select a plan or
    # authorize an edit. The original request still has to pass the usual checks.
    from .authorization import annotation_text, canvas_requested as direct_canvas
    return direct_canvas(text) or bool(re.search(r'人工|手动|手工|点选|工作台|候选|笔画|绘制|涂抹|擦除|'
                          r'核查|保存|撤销|改类|单图|逐张|当前图|这张|第.{1,5}张|(?<![a-z0-9])D\d+(?![a-z0-9])',
                          annotation_text(text),re.I))


class PreviewContext:
    """Read the existing dialogue without creating, expiring or resetting it."""
    def __init__(self, machine, text):
        self.machine, self.text = machine, text
        # A live trial makes its preview available, without owning the next turn.
        self.sam_available = bool(automatic.sam_transfer.context(machine.tools)
                                  or machine.tools.service.sam_trials.latest(machine.tools))
        self.sam_transfer = not machine.tools.online and automatic.sam_transfer.requested(text,machine.tools)
        self.service, self.sid = machine.tools.service, machine.session_id
        self.epoch = machine.tools.annotation_epoch
        self.memory = machine.store.context(self.sid)
        self.members = dialogue.membership(machine)
        self.intake = machine.tools.data_intake.read(self.sid) or {}
        self.identity = (self.intake['id'], self.intake.get('stage') == 'cancelled') if self.intake else None
        self.original = self.service.annotation_dialogue.get(self.sid)
        self.state = (self.original if self.original and self.original.intake_identity == self.identity
                      else dialogue.Dialogue(intake_identity=self.identity))
        self.facts = {}
        self.before = self.state.peek()
        self.anchor = dialogue.anchor(self.state)
        self.target = None
        self.correction = None
        self.prepared = None
        self.task = None
        self.previous_query = None
        self.relevant = bool(self.before or self.state.card or self.state.view or self.state.auto_draft
            or self.state.chosen_round or self.state.mapping_paused or self.memory.get('annotation_selection')
            or self.memory.get('annotation_chosen') or self.memory.get('automatic_task'))

    def check(self):
        self.service.require_active(self.sid, self.epoch)
        current = self.service.annotation_dialogue.get(self.sid)
        if (current is not self.original and not (self.original is None and current and
                current.intake_identity == self.identity and dialogue.anchor(current) == self.anchor)
                or dialogue.anchor(self.state) != self.anchor or self.state.peek() is not self.before):
            raise invalid('规划期间方案或目录已变化，请核对最新卡片。')
        if control := getattr(self.machine, 'control', None):
            control.check()

    def bind_task(self, facts, names):
        """A prior observation can veto a stale retry, never authorize it."""
        from . import observations
        self.task = facts.annotation
        if not self.task:
            return
        prior = observations.recent(self.machine)
        if (prior.get('expired') or prior.get('query_domain') == 'annotation'
                and (prior.get('task_window') or prior.get('topic') in observations.AUTOMATIC)):
            self.previous_query = observations.resolve(self.machine, observations.Inquiry(
                'automatic.task', 'progress', domain='annotation', previous=prior), facts, names)
            if (len(self.previous_query.options)!=1 or self.previous_query.options[0][1]!=self.task['job_ref']):
                from dataclasses import replace
                self.previous_query = replace(self.previous_query, blocked=observations.CHANGED)

    def candidates(self, session):
        """Intersect the live scoped registry with this original request's prerequisites."""
        from .authorization import annotation_text
        from time import monotonic

        with dialogue.LOCK:
            # Discovery runs on every model round, even for unrelated project work.
            # Drop stale canvas options. An already selected plan must still fail closed.
            if not self.target and (self.service.active_session != self.sid
                                    or self.service.annotation_epoch != self.epoch):
                return set(), set()
            self.check()
            text = annotation_text(self.text)
            state = self.state
            eligible = {'annotation.guide', 'labels.plan', 'automatic.plan'}
            preferred = set()
            if getattr(self.machine, 'sampling_cubes', None):
                preferred.add('annotation.guide')
            if self.relevant:
                preferred.update(('annotations.observe', 'annotation.guide'))
            kind = self.before.kind if self.before else None
            if self.sam_available or kind == 'automatic' or self.memory.get('annotation_chosen'):
                preferred.add('automatic.plan')
            if kind == 'labels':
                preferred.add('labels.plan')
            if (self.intake.get('stage') == 'imported' and self.intake.get('mode') == 'unlabeled'
                    and self.intake.get('imported_ids') and not self.machine.tools.work):
                eligible.add('mapping.plan')
                if kind == 'mapping' or state.mapping_paused or (kind == 'automatic' and self.before.data.get('guide')):
                    preferred.add('mapping.plan')
            if (session.annotation and session.annotation == self.task and
                    not (self.previous_query and self.previous_query.blocked)):
                eligible.add('automatic.task')
                if self.relevant:
                    preferred.add('automatic.task')
            codes = reference_dialogue.region_codes(text)
            rounds = reference_dialogue.round_codes(text)
            valid = bool(codes and len(set(codes)) == len(codes) and all(
                code in state.samples and state.samples[code][2] > monotonic() for code in codes))
            if valid and not rounds:
                eligible.add('references.plan')
                preferred.add('references.plan')
            round_ready = (len(rounds) == 1 and reference_dialogue.round_available(
                self.service, self.sid, rounds[0]))
            if ((self.memory.get('annotation_chosen') or (self.memory.get('annotation_selection') or {}).get('choice'))
                    and not self.memory.get('annotation_scope_expired') and (
                        valid and not rounds
                        or not codes and (round_ready or not rounds))):
                eligible.add('references.round')
                if codes or rounds:
                    preferred.add('references.round')
            if state.editing:
                eligible &= {'annotation.guide'}
            if self.target:
                eligible &= {self.target}
                preferred = {self.target}
            return eligible, preferred

    def validate(self, call):
        from spectrumagent.data import DataError
        raw = call.arguments_json
        try:
            args = json.loads(raw) if len(raw.encode()) <= 4096 else None
        except ValueError:
            args = None
        if not isinstance(args, dict) or ABSOLUTE_FRAGMENT.search(encode(args)):
            raise DataError('TOOL_ARGS_INVALID', '标注规划只接受有限的对象参数，不接受路径。')
        if self.correction is not None:
            prior, missing = self.correction
            if (set(args) != set(prior) | missing or
                    any(encode(args[k]) != encode(v) for k, v in prior.items())):
                raise invalid('纠错仅允许补齐原调用缺少的字段。')
        if call.name == 'automatic.plan':
            from .sam_intent import relevant as sam_read
            if args.get('operation') != 'capabilities' and sam_read(self.text, self.machine.tools):
                raise invalid('缓存比较仅供试算，不调整正式方案。')
            transfer = automatic.sam_transfer.requested(self.text, self.machine.tools)
            self.issues = [] if transfer else automatic.parameter_issues(self, args)
            if self.issues:
                raise DataError('TOOL_ARGS_INVALID', '请核对自动标注参数。')
        return args

    def writable(self, *, online=False):
        with dialogue.LOCK:
            self.check()
            if (self.machine.tools.data_intake.read(self.sid) or {}) != self.intake:
                raise invalid('导入批次已变化，请重新核对。')
            turn = dialogue.Turn(self.machine, self.text)
            if (turn.state.intake_identity != self.identity or turn.intake != self.intake
                    or turn.memory != self.memory or turn.members != self.members or turn.state.peek() is not self.before
                    or dialogue.anchor(turn.state) != self.anchor):
                raise invalid()
            turn.facts = self.facts
            if online:
                turn.expected_task = self.task
            return turn


def route_request(machine,content,delegate):
    """The general agent gets the original user turn, never model-generated text or arguments."""
    from .authorization import annotation_mode, annotation_text, operations, canvas_requested as direct_canvas
    from .data_intake import IMPORT_REQUEST, PATHS
    text = content.strip()
    if machine.tools.online:
        if not text or PATHS.search(text) or machine.tools.service.active_session != machine.session_id:
            yield from delegate()
            return
        with dialogue.LOCK:
            turn = PreviewContext(machine, text)
        # An existing conversation card is context, not a command. Only expose
        # legacy canvas mutations with an actual workspace or a scoped target.
        workspace = machine.tools.annotation_workspace or {}
        if turn.relevant or turn.intake.get('stage') == 'imported':
            machine.tools.annotation_delegate = ('canvas' if workspace.get('cube_id')
                or turn.memory.get('annotation_pending_target') else 'other')
        try:
            yield from delegate(planning=turn)
        finally:
            machine.tools.annotation_delegate = None
        return
    direct = annotation_text(text)
    transfer = automatic.sam_transfer.requested(text,machine.tools)
    batch = transfer or bool(re.search(r'自动标注|自动分割|批量|提纯|映射|参考轮次|整批|剩余图片|重新分割',direct))
    if (operations(text) and (direct_canvas(text) or re.search(r'接受候选|拒绝候选|保存标注|撤销标注|删除区域|擦除|标为不确定',direct))
            and not batch):
        machine.tools.annotation_delegate = 'canvas'
        try:
            yield from delegate()
        finally:
            machine.tools.annotation_delegate = None
        return
    if (not text or PATHS.search(text) or not transfer and (IMPORT_REQUEST.search(text) or annotation_mode(text))
            or machine.tools.service.active_session!=machine.session_id):
        yield from delegate()
        return
    with dialogue.LOCK:
        turn = PreviewContext(machine, text)
        before = turn.before
    # The local fallback has no model to choose a tool.
    if (not batch and not turn.relevant and turn.intake.get('stage') != 'imported'
            and not re.search('标注|标签|映射|参考|轮廓|材质|核验|分割|最小面积|重试|未尝试|未检出', text)):
        yield from delegate()
        return
    context = turn
    turn = turn.writable()
    with dialogue.LOCK:
        turn.check()
        turn.facts = hints(turn)
    turn.fallback = '当前使用本地操作。'
    choice = ('automatic.plan',{}) if transfer else offline(turn)
    if choice[0] == 'automatic.task' and choice[1].get('action') in automatic.RETRY:
        from .session_facts import machine_facts
        context.bind_task(machine_facts(machine), {tool['function']['name'] for tool in machine.tools.snapshot()})
        if context.previous_query and context.previous_query.blocked:
            raise invalid('上次查询已过期或目标变化，请重新查询原任务。')
        turn.expected_task = context.task
    turn.check()
    if choice[0]=='annotation.guide' and choice[1].get('mode')=='manual' and not canvas_requested(text):
        choice = 'annotation.guide',dict(mode='next')
    yield from dialogue.generate(machine,text,turn=turn,planned=(before,choice))


def instructions(request, turn, state, session):
    names, add = request.previews, request.add
    add('annotation.preview', POLICY)
    with dialogue.LOCK:
        turn.check()
        pending = turn.state.peek()
        kind = pending.kind if pending else None
        view = (turn.state.view or {}).get('tool')
        turn.facts = hints(turn, session=session, memory=state)
    facts = turn.facts
    if 'annotation.guide' in names:
        add('annotation.guide', 'annotation.guide 用 next 引导下一步，clarify 只问一个必要问题，explain 简述差异，打开对话人工标注用 manual。原理、用法等咨询直接回答，不调用画布操作。')
        if cubes := getattr(turn.machine, 'sampling_cubes', None):
            add('annotation.chat_canvas', f'对话画布已打开，共 {len(cubes)} 张。明确要求操作才用 annotation.guide(mode=canvas)，'
                'canvas.action 用 next/prev 翻页，goto 配 image_number（从 1 开始），move/brush/polygon/erase/remove 切工具，'
                'radius 配 radius，label 配用户给出的已有 label，original/overlay 看原图或标注，undo 撤销，cancel 放弃选区，'
                'check 核查，single/batch 预览单张/整批保存，close 收起。每次一项，确认与写入由用户在画布完成。')
    if 'automatic.plan' in names:
        add('automatic.plan', '缓存效果对比用 annotations.sam_preview。开始或继续待标注批次用 automatic.plan 预览，operation=start，续改用 adjust，省略参数名时核对 last_parameter，scope=keep，省略未改字段，null 仅在明确清空时恢复该项默认。自动筛选单波段阈值用 method=screen，polarity 可为 auto、bright、dark。剪边为 radius。缺少唯一图片类别时先核对映射。')
        add('automatic.adjust', automatic.PLAN_PROMPT)
        if turn.sam_available:
            add('automatic.sam_transfer', '仅在要求带入 SAM 最新组时用 automatic.plan，operation=verify。'
                '只传原文明示的 sam_trial_letter，序号和续问省略字母由服务端解析。'
                '代表图 scope=trial，已选 chosen，当前图 current，导入批次 intake，其他 keep。'
                '只复用 verify，仅首次生成 start，明确重新分割 resegment。不得补写配置、凭据或授权。'
                '追问成员、明细、选择范围传空对象，查可用参数用 capabilities。')
    if 'automatic.task' in names:
        add('automatic.task', 'automatic.task 仅预览原参数重试或继续未尝试图片，不用于查询、执行或停止。'
            'AUTO_COMPLEX 表示轮廓过碎或连通域超限。要调整参数时用 automatic.plan 的 start、scope=failed '
            '及明确方法，仅预览原任务失败图片。改变 polarity 会改变目标含义，须用户核对并另行确认启动。')
        if facts.get('task') or view == 'automatic.task' or state.get('automatic_task'):
            add('automatic.retry', automatic.TASK_PROMPT)
    if 'mapping.plan' in names:
        add('mapping', dialogue.MAPPING_PROMPT)
    if 'labels.plan' in names and ('annotation.guide' in names or kind == 'labels' or view == 'labels.plan'):
        add('labels', 'labels.plan 仅按明确名称预览。导入、分割或默认参数不授权创建，不按目录或 ROI 猜标签。')
    if 'references.plan' in names:
        add('references.permission', 'references.plan 仅用本条用户提供的 R 区域，仅按明确要求预览用途、实物或批次。test 是参考用途，不能据此划分训练图片。')
    if 'references.round' in names and (view == 'references.catalog' or facts.get('round_selected')
                                        or kind in {'freeze', 'reuse', 'permission'}):
        add('references.round', 'references.round 仅针对已选目标预览冻结、复用或更换轮次。轮次和参考用途须分别核验。')
    if not facts:
        return
    keys = {'pending', 'card', 'view', 'last_confirmed', 'expired'}
    if 'automatic.task' in names:
        keys.add('task')
    if 'automatic.plan' in names:
        keys.update(('config', 'last_parameter', 'mapping_record', 'round_selected', 'selected', 'browsed'))
    if 'mapping.plan' in names:
        keys.add('mapping')
    if not request.has_fact('experiment_inputs', 'workspace'):
        keys.update(('stage', 'imported', 'saved', 'remaining'))
    if ('annotation.guide' in names and not getattr(turn.machine, 'sampling_cubes', None)) or kind in {'mapping', 'labels'} or view in {'mapping.plan', 'labels.plan'}:
        keys.update(('label_count', 'labels'))
    summary = {k: v for k, v in facts.items() if k in keys and v is not None and v != {}}
    if 'labels' in summary and summary['label_count'] > len(summary['labels']):
        summary.update(labels_truncated=True, labels_shown=len(summary['labels']), more='查看项目标签列表，摘要仅列前段。')
    request.fact('annotation.facts', {'annotation_summary': summary})


def dispatch(name, args):
    """Invoked only through the single loop's scoped native call."""
    request = annotation_request.get()
    if not request or request.target != name or request.sid != owner_session.get() or request.prepared:
        raise invalid('请在当前对话中重新提出标注规划。')
    turn = request.writable(online=True)
    turn.require_user()
    if name == 'automatic.task' and request.previous_query:
        from .observations import verify
        verify(request.machine, request.previous_query)
    request.prepared = turn
    from spectrumagent.data import DataError
    try:
        result = turn.prepare(name, args, request.before)
    except DataError as exc:
        request.failure = exc.payload.detail
        raise
    request.canvas_command = getattr(turn, 'canvas_command', None)
    request.answer = result['message']
    return {k: v for k, v in result.items() if k in {
        'stage', 'kind', 'total', 'matched', 'pending', 'affected', 'target_count', 'purification', 'skipped'}}
