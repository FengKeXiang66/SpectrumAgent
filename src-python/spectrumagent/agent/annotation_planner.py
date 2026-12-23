"""Offer annotation previews inside the main model turn; retain local offline controls."""
import json
import re
from typing import Literal

from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from . import annotation_dialogue as dialogue, automatic_dialogue as automatic
from .annotation_selection import invalid
from .llm import ABSOLUTE_FRAGMENT, OpenAICompatibleClient, read_settings
from .mapping_tools import clean, encode
from .tools import ToolInput


class GuideIntent(ToolInput):
    mode: Literal['next','manual','clarify','explain']
    question: str = Field(default='',max_length=150)
    explanation: str = Field(default='',max_length=220)


POLICY = """仅标注请求可用附加预览工具，每次单独调用一个。只查询或制卡，真实确认由用户完成。项目标签、映射、参考授权和选中轮次不代表核验通过，不猜材质。参考样本用于轮廓提纯，不代填独立性声明。"""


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
    approved = db.execute("""SELECT 1 FROM annotation_reference_usage u WHERE u.project_id=?
        AND u.purpose='reference' AND u.allowed=1 AND (?='global' OR EXISTS (
        SELECT 1 FROM agent_session_member a WHERE a.session_id=? AND a.cube_id=u.cube_id)) LIMIT 1""",
        (project,scope,sid)).fetchone()
    return dict(stage=intake.stage if intake else scope,imported=imported,saved=saved,
                remaining=max(0,imported-saved),label_count=labels[0][1] if labels else 0,
                labels=[clean(r[0])[:40] for r in labels],mapping_record=mapped,
                reference_authorized=bool(approved))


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
    facts['config'] = {k:config[k] for k in automatic.DEFAULTS if k in config}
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
    explanation = args.explanation.strip()
    # Model prose is display-only. Keep counts, execution state and all control
    # instructions in locally generated receipts.
    prose = question if args.mode=='clarify' else explanation
    allowed = bool(prose and not re.search(
        r'[\r\n#<>\[\]]|://|\b[0-9a-f]{16,}\b|\d+\s*(?:张|个|%|％)|'
        r'已(?:经|为你|成功|经为你)?(?:完成|提交|保存|启动|创建|开始|确认|应用|生成|处理)|'
        r'确认(?:开始|创建|映射|保存|重试)|正在(?:运行|标注|执行)',prose,re.I))
    if args.mode=='clarify' and allowed and question.endswith(('？','?')):
        note = question
    elif args.mode=='explain' and allowed:
        note = explanation
    elif args.mode=='manual':
        note = '可以进入工作台逐张点选区域、核对类别并保存。'
    elif facts.get('pending'):
        note = '当前有待核对的方案。可以继续调整，核对后再用卡片确认。'
    elif (facts.get('task') or {}).get('status') in ('queued','running','canceling'):
        note = '自动标注任务尚未结束，可在任务卡中查看进度。'
    elif facts.get('expired') or facts.get('browsed') is not None and not facts.get('selected'):
        note = '请明确选择当前页、全部匹配结果或当前导入批次，再预览自动标注。'
    elif facts.get('remaining') or facts.get('selected'):
        scope = (f"已选 {facts['selected']} 张。" if facts.get('selected') else
                 f"本批 {facts['imported']} 张，尚未保存标注 {facts['remaining']} 张。")
        note = scope+'可以先在对话里预览自动标注，确认方案后再启动。也可以进入工作台人工点选。'
        if not facts['mapping_record'] and not facts['round_selected']:
            note += '仅凭标签名无法确定材质，可先生成轮廓再核对类别。'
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
        self.service, self.sid = machine.tools.service, machine.session_id
        self.epoch = machine.tools.annotation_epoch
        self.memory = machine.store.context(self.sid)
        self.intake = machine.tools.data_intake.read(self.sid) or {}
        self.identity = (self.intake['id'], self.intake.get('stage') == 'cancelled') if self.intake else None
        self.original = self.service.annotation_dialogue.get(self.sid)
        self.state = (self.original if self.original and self.original.intake_identity == self.identity
                      else dialogue.Dialogue(intake_identity=self.identity))
        self.facts = {}

    def check(self):
        self.service.require_active(self.sid, self.epoch)
        if self.service.annotation_dialogue.get(self.sid) is not self.original:
            raise invalid()
        if control := getattr(self.machine, 'control', None):
            control.check()

    def writable(self):
        with dialogue.LOCK:
            self.check()
            turn = dialogue.Turn(self.machine, self.text)
            if turn.state.intake_identity != self.identity:
                raise invalid()
            turn.facts = self.facts
            return turn


def plan_or_delegate(machine,content,delegate):
    """The general agent gets the original user turn, never model-generated text or arguments."""
    from .authorization import annotation_mode, annotation_text, operations, canvas_requested as direct_canvas
    from .data_intake import IMPORT_REQUEST, PATHS
    text = content.strip()
    direct = annotation_text(text)
    if (operations(text) and (direct_canvas(text) or re.search(r'接受候选|拒绝候选|保存标注|撤销标注|删除区域|擦除|标为不确定',direct))
            and not re.search(r'自动标注|自动分割|批量|提纯|映射|参考轮次|整批|剩余图片',direct)):
        machine.tools.annotation_delegate = 'canvas'
        try:
            yield from delegate()
        finally:
            machine.tools.annotation_delegate = None
        return
    if (not text or PATHS.search(text) or IMPORT_REQUEST.search(text) or annotation_mode(text)
            or machine.tools.service.active_session!=machine.session_id):
        yield from delegate()
        return
    turn = PreviewContext(machine, text)
    state = turn.state
    before = state.peek()
    # Do not require an annotation keyword to understand a follow-up after import.
    if not (turn.intake.get('stage')=='imported' or before or state.card or state.view or state.receipt
            or state.auto_draft or state.chosen_round or state.mapping_paused
            or turn.memory.get('annotation_selection') or turn.memory.get('annotation_chosen')
            or turn.memory.get('automatic_task') or re.search('标注|标签|映射|参考|轮廓|材质|核验|分割',text)):
        yield from delegate()
        return
    if enabled(machine.llm):
        # Preview tools share the first main-model request. Never let a preview
        # grant canvas writes or authorize another operation in the same call.
        machine.tools.annotation_delegate = 'canvas' if canvas_requested(text) else 'other'
        try:
            yield from delegate(annotation_preview=(turn, before))
        finally:
            machine.tools.annotation_delegate = None
        return
    turn = turn.writable()
    with dialogue.LOCK:
        turn.check()
        turn.facts = hints(turn)
    turn.fallback = '当前使用本地操作。'
    choice = offline(turn)
    turn.check()
    if choice[0]=='annotation.guide' and choice[1].get('mode')=='manual' and not canvas_requested(text):
        choice = 'annotation.guide',dict(mode='next')
    yield from dialogue.generate(machine,text,turn=turn,planned=(before,choice))


def preview_tools(turn):
    from .reference_dialogue import region_codes
    schemas = dialogue.registry_for(turn).snapshot()
    # configure() requires explicit R handles in this turn. An image number in a
    # training list is never a reference region, even with a catalog open.
    has_regions = bool(region_codes(turn.text))
    # Keep the full internal actions for bound cards only.
    for schema in schemas:
        fn = schema['function']
        if fn['name'] == 'automatic.task':
            action = fn['parameters']['properties']['action']
            action['enum'] = [name for name in action['enum'] if name.startswith('retry_') or name == 'resume']
    return [tool for tool in schemas
            if tool['function']['name'] != 'references.catalog'
            and (tool['function']['name'] != 'references.plan' or has_regions)
            and (tool['function']['name'] != 'annotation.guide' or
                 re.search('标注|标签|映射|轮廓|分割', turn.text))]


def preview_messages(request, turn, state, session):
    names, add = request.previews, request.add
    add('annotation.preview', POLICY)
    with dialogue.LOCK:
        turn.check()
        pending = turn.state.peek()
        kind = pending.kind if pending else None
        mapping_paused = turn.state.mapping_paused
        view = (turn.state.view or {}).get('tool')
        # The registry also offers previews after an unrelated import. Schema
        # descriptions suffice for discovery until there is an annotation object.
        relevant = (kind or view or turn.state.auto_draft or turn.state.chosen_round
                    or mapping_paused or session.annotation or state.get('annotation_chosen')
                    or state.get('annotation_selection') or state.get('automatic_task')
                    or names & {'annotation.guide', 'references.plan'})
        if relevant:
            turn.facts = hints(turn, session=session, memory=state)
    facts = turn.facts
    if not relevant and request.offer.groups:
        return
    if 'annotation.guide' in names:
        add('annotation.guide', 'annotation.guide 用 next 引导下一步，clarify 只问一个必要问题，explain 简述差异，整批手动点选用 manual。')
    if 'automatic.plan' in names:
        add('automatic.plan', '开始或继续待标注批次用 automatic.plan 预览，operation=start，scope=keep，默认 source=auto，无映射也可预览轮廓。')
        if kind == 'automatic' or facts.get('config'):
            add('automatic.adjust', automatic.PLAN_PROMPT)
    if 'automatic.task' in names:
        add('automatic.task', 'automatic.task 仅预览重试或继续未尝试图片，不用于查询、执行或停止。')
        if facts.get('task') or view == 'automatic.task' or state.get('automatic_task'):
            add('automatic.retry', automatic.TASK_PROMPT)
    if 'mapping.plan' in names and (kind == 'mapping' or view == 'mapping.plan' or mapping_paused):
        add('mapping', dialogue.MAPPING_PROMPT)
    if 'labels.plan' in names and ('annotation.guide' in names or kind == 'labels' or view == 'labels.plan'):
        add('labels', 'labels.plan 仅按明确名称预览新增标签或复用同名标签。导入、分割或默认参数不授权创建，不按目录或 ROI 猜标签。')
    if 'references.plan' in names:
        add('references.permission', 'references.plan 仅用本条用户提供的 R 区域，仅按明确授权预览用途、实物或批次。test 是参考用途，不能据此划分训练图片。')
    if 'references.round' in names and (view == 'references.catalog' or facts.get('round_selected')
                                        or kind in {'freeze', 'reuse', 'permission'}):
        add('references.round', 'references.round 仅针对已选目标预览冻结、复用或更换轮次。轮次和参考用途须分别核验。')
    if not facts:
        return
    keys = {'pending', 'card', 'view', 'last_confirmed', 'expired'}
    if 'automatic.task' in names:
        keys.add('task')
    if 'automatic.plan' in names:
        keys.update(('config', 'mapping_record', 'reference_authorized', 'round_selected'))
    if 'mapping.plan' in names:
        keys.add('mapping')
    if not request.has_fact('experiment_inputs', 'workspace'):
        keys.update(('stage', 'imported', 'saved', 'remaining'))
    if 'annotation.guide' in names or kind in {'mapping', 'labels'} or view in {'mapping.plan', 'labels.plan'}:
        keys.update(('label_count', 'labels'))
    summary = {k: v for k, v in facts.items() if k in keys and v is not None and v != {}}
    if 'labels' in summary and summary['label_count'] > len(summary['labels']):
        summary.update(labels_truncated=True, labels_shown=len(summary['labels']), more='查看项目标签列表，摘要仅列前段。')
    request.fact('annotation.facts', {'annotation_summary': summary})


def execute_preview(turn, before, calls, commit_context):
    turn.check()
    if len(calls) != 1 or len(calls[0].arguments_json.encode()) > 4096:
        raise invalid()
    call = calls[0]
    args = json.loads(call.arguments_json)
    if not isinstance(args, dict) or ABSOLUTE_FRAGMENT.search(encode(args)):
        raise invalid()
    if call.name == 'references.catalog' or (call.name == 'automatic.task' and
            args.get('action') in ('progress', 'results', 'errors', 'empty')):
        raise invalid()
    dialogue.registry_for(turn).validate(call.name, args)
    if call.name == 'annotation.guide' and args.get('mode') == 'manual' and not canvas_requested(turn.text):
        args = dict(mode='next')
    commit_context()
    turn = turn.writable()
    yield from dialogue.generate(turn.machine, turn.text, turn=turn, planned=(before, (call.name, args)))
