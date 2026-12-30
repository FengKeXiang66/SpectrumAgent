"""Each training change consumes a distinct scoped authorization. No intent routing or model-issued grants."""
import json
from time import time
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments import image_preview
from spectrumagent.experiments.language import PATHS
from . import route_trace, step_plan
from .experiment_arguments import IMAGE_PREVIEW
from .observations import digest
from .tool_policy import Access, V2_POLICIES
from .workflow_display import _UUID as UUID

RESUME = 'experiments.draft_resume'
ADOPT = 'experiments.study_adopt'
UPDATE = 'experiments.draft_update'
SPLIT = 'experiments.workspace_split'
DRAFT_STEPS = frozenset({UPDATE, SPLIT, 'experiments.workspace_training_prepare'})
STUDY = 'experiments.study_prepare'
INFERENCE_CANCEL = 'experiments.inference_cancel'
REVIEW = 'experiment.edit_review'
PAIRED = 'experiments.paired_training_prepare'
CONTINUABLE = frozenset({ADOPT, PAIRED, 'experiments.csv_training_prepare',
                         'experiments.workspace_training_prepare'})
REVERSIBLE = CONTINUABLE | {UPDATE, SPLIT, 'experiments.csv_split', 'experiments.archive_split', 'experiments.reuse_bands'}
TRAINING_WRITES = REVERSIBLE | {RESUME}
LABELS = {
    RESUME: '恢复训练方案', ADOPT: '采用寻优候选', UPDATE: '修改训练草稿',
    SPLIT: '保存工作台划分', IMAGE_PREVIEW: '放弃工作台预览', STUDY: '更新寻优预览',
    'experiments.draft_cancel': '关闭训练草稿', 'experiments.study_cancel': '取消寻优预览',
    INFERENCE_CANCEL: '关闭推理草稿',
    'experiments.reuse_bands': '写入波段选择', 'experiments.csv_split': '保存表格划分',
    'experiments.workspace_training_prepare': '建立工作台训练草稿',
    'experiments.csv_training_prepare': '建立表格训练草稿',
    'experiments.archive_split': '切分并建立训练草稿',
    'experiments.paired_training_prepare': '建立配对训练草稿',
}
HIGH_IMPACT_CANCELS = frozenset({'experiments.draft_cancel', 'experiments.study_cancel', INFERENCE_CANCEL})
STALE = '原对象、版本或确认依据已变化，请重新核对具体修改。'
DENIED = '本轮没有可核验的实验编辑授权，请单独说明要修改的对象和内容。'
NO_PROPOSAL = '本轮没有收到有效的修改操作，无需回复确认。请让助手沿用上文参数提交修改。'
# Only for filtering legacy assistant history and advice. Never an input protocol.
LEGACY_INVITATIONS = tuple(verb + label for label in LABELS.values() for verb in ('确认', '同意'))


def protected(name, args):
    policy = V2_POLICIES.get(name)
    return policy is not None and policy.execution(args) is Access.EDIT


def is_high_impact(name, args, context=None):
    """Destructive model-initiated draft close, discard, or active-draft reset requires confirmation."""
    if name in HIGH_IMPACT_CANCELS:
        return True
    if name == IMAGE_PREVIEW and args.get('mode') == 'discard':
        return True
    if name == UPDATE and args.get('reset'):
        record = (getattr(context, 'initial_training', None) or {}).get('record') or {}
        return bool(record.get('document'))
    return False


class EditDenied(DataError):
    def __init__(self, detail):
        super().__init__('OPERATION_NOT_AUTHORIZED', detail)


def require(condition, detail=STALE):
    if not condition:
        raise EditDenied(detail)


def reserved_commands(answer):
    visible = ''.join(c for c in (answer or '') if c.isalnum())
    return any(command in visible for command in LEGACY_INVITATIONS) or (
        '训练草稿' in visible and ('回复确认' in visible or '回复同意' in visible))


def history_for_model(messages):
    """Keep prior parameters, without teaching the model to imitate local controls."""
    for message in messages:
        text = message.get('content')
        if isinstance(text, str) and message['role'] == 'assistant':
            for label in LABELS.values():
                suffix = f'如同意，请回复“确认{label}”。'
                if text.endswith(suffix):
                    message = dict(message, content=text[:-len(suffix)])
                    break
            else:
                if reserved_commands(text):
                    # Legacy text-only requests had no local proposal. The
                    # original user turns remain available for a new proposal.
                    message = dict(message, content='此前的文字提示不能授权修改，请按用户要求和当前草稿核对。')
        yield message


def reviewed_edit(machine, action):
    """A published offer belongs only to the next journaled UI request."""
    tools = machine.tools
    with connect_database(machine.store.database) as db:
        row = db.execute("""SELECT s.arguments_json,r.assistant_content,e.payload_json,q.request_id,u.payload_json
            FROM agent_session_event u JOIN agent_session_request q USING(session_id,request_id)
            JOIN agent_session_event e USING(session_id,request_id)
            JOIN agent_step s ON s.session_id=u.session_id AND s.tool=? AND s.status='ok'
            JOIN agent_round r ON r.id=s.round_id AND r.status='done'
            WHERE u.session_id=? AND u.seq=(SELECT MAX(seq) FROM agent_session_event
                WHERE session_id=? AND kind IN ('user','decision') AND request_id<>?)
            AND u.kind='user' AND u.origin='live' AND e.kind='clarify' AND e.origin='live'
            AND q.status='completed' AND q.events_complete=1 AND q.boot_id=?
            AND json_extract(s.arguments_json,'$.request')=q.request_id
            AND EXISTS (SELECT 1 FROM agent_session_event p WHERE p.session_id=u.session_id
              AND p.request_id=q.request_id AND p.origin='live' AND p.kind='step'
              AND json_extract(p.payload_json,'$.tool')=s.tool
              AND json_extract(p.payload_json,'$.result_summary.offer_id')=?)
            ORDER BY s.seq DESC LIMIT 1""",
            (REVIEW, machine.session_id, machine.session_id, tools.request_id, tools.service.boot_id,
             action['offer_id'])).fetchone()
        if row and (goal := getattr(getattr(machine, 'control', None), 'goal', None)):
            previous = db.execute('SELECT goal_version FROM agent_goal_binding WHERE session_id=? AND request_id=?',
                                  (machine.session_id, row[3])).fetchone()
            require((previous or (0,))[0] == goal.version)
    require(row)
    data = json.loads(row[0])
    require(data.get('offer_id') == action['offer_id'] and data.get('revision') == action['revision'])
    name, args = data['name'], data['arguments']
    require(name in HIGH_IMPACT_CANCELS or name == UPDATE and args.get('reset')
            or name == IMAGE_PREVIEW and args.get('mode') == 'discard')
    require(data['expires'] > time() and data['request'] == row[3]
            and row[1] == json.loads(row[2]).get('question') and data['shown'] == digest(row[1]))
    return data, json.loads(row[4])['content']


def snapshot(db, dialogue, owner):
    record, claimed, study, review = dialogue._training_state(owner, db)
    focus = db.execute('SELECT flow,model_id,run_id FROM experiment_result_focus WHERE session_id=?',
                       (owner,)).fetchone()
    selected = db.execute('SELECT experiment_id FROM experiment_selection WHERE session_id=?', (owner,)).fetchone()
    card = image_preview.latest(db, owner)
    if (not record or card.get('split_revision') != record['revision']
            or card.get('expires_at', 0) <= time()):
        card = {}
    return dict(project=projects.current(db), session=owner, record=record or {}, claimed=claimed,
                study=study, review=review, focus=tuple(focus or ()), selected=tuple(selected or ()),
                preview=card.get('split_preview_id'),
                reference=card.get('plan_ref'), expires=card.get('expires_at', 0),
                preview_mode=card.get('preview_mode'), test=card.get('requested_test'),
                changes=card.get('change_count'))


def pin(context):
    with connect_database(context.dialogue.database) as db:
        db.execute('BEGIN')
        return snapshot(db, context.dialogue, context.owner)


def inference_snapshot(db, dialogue, owner):
    """Bind only inference draft state so training and inference drafts remain independent."""
    row = dialogue.inference.read(owner) or {}
    return dict(project=projects.current(db), session=owner, record=row,
                running=dialogue.inference.service.has_active(owner))


def _describe(name, args, state):
    record = state['record']
    revision = record.get('revision', 0)
    if name == INFERENCE_CANCEL:
        target = f'推理草稿第 {revision} 版' if revision else '当前推理草稿'
        return f'{target}拟关闭未提交推理草稿（保留历史归档，不停止后台推理）'
    study = state['study']
    target = f'训练草稿第 {revision} 版' if revision else '本会话训练方案'
    if name == 'experiments.draft_cancel':
        detail = '关闭未提交训练草稿（保留历史归档，不停止后台训练）'
        if study:
            detail += '。待确认的寻优预览也会随之关闭'
        return f'{target}拟{detail}'
    if name == IMAGE_PREVIEW:
        scope = f"测试图片 {state['test']}" if state['test'] else '保持划分'
        if state['changes']:
            scope += f"，共 {state['changes']} 项变更"
        return f'仅放弃{target}的工作台预览（{scope}），保留正式草稿和原确认'
    if name == 'experiments.study_cancel':
        require(study, '当前没有待取消的寻优预览。')
        return f'仅取消{target}的待确认寻优预览'
    require(name == UPDATE and args.get('reset'))
    detail = '重置原方案'
    patch = {k: v for k, v in args.items() if k not in ('advice', 'expected_revision', 'unapplied_requests', 'reset')}
    if patch:
        detail += '，' + describe_fields(patch)
    if state['review']:
        detail += '。原训练确认需重新核对'
    if study:
        detail += '。原寻优确认将失效'
    if state['preview']:
        detail += '。修订变化会使工作台预览失效'
    return f'{target}拟{detail}，不启动训练或寻优'


def describe_fields(patch):
    labels = {'model': '模型', 'n_estimators': '树数', 'sg_windows': 'SG 窗口', 'window': '窗口',
              'model_kinds': '模型范围', 'svm_kernels': 'SVM 核',
              'axis': '波长轴', 'start_nm': '起点 nm', 'stop_nm': '终点 nm', 'step_nm': '间隔 nm',
              'polyorder': '多项式阶数', 'derivative': '导数阶数', 'preprocessing_edits': '按序修改预处理',
              'kind': '类型', 'action': '操作', 'op': '算子', 'step': '参数', 'to_index': '目标步骤',
              'preprocessing': '替换预处理', 'replace_preprocessing': '完整替换预处理',
              'test_numbers': '测试图片', 'inference_numbers': '仅推理图片', 'isolation_goal': '隔离目标',
              'train': '训练侧', 'test': '测试侧', 'sampling': '取谱',
              'region_method': '区域取谱', 'index': '步骤', 'folds': '折数', 'test_usage': '测试用途',
              'undo': '撤销上一步'}
    values = {('op', 'savgol'): 'SG 滤波（savgol）', ('op', 'snv'): '标准正态变量变换（SNV）',
              ('kind', 'grid'): '等间隔网格', ('action', 'append'): '追加', ('action', 'move'): '调整顺序',
              ('action', 'insert'): '插入', ('action', 'update'): '修改', ('action', 'remove'): '移除'}
    def render(value, key=None):
        if isinstance(value, dict):
            return '（' + describe_fields(value) + '）'
        if isinstance(value, list):
            return '、'.join(map(render, value)) or '清空'
        if value is None:
            return '空值'
        if isinstance(value, str):
            return values.get((key, value), json.dumps(value, ensure_ascii=False))
        return str(value)
    return '，'.join(labels.get(k, k) + '=' + render(v, k) for k, v in patch.items())


def _study_choice(result, args, best):
    """Resolve against the full archived ranking, never a truncated model receipt."""
    from .workflow_rules import valid_study_candidate

    rows = [r for r in result['candidates'] if valid_study_candidate(r, result['evaluation_target'])]
    choice = result.get('best') if best else args.get('candidate_id')
    rank, metric = args.get('rank'), args.get('rank_by')
    components = args.get('n_components')
    require(not metric or rank, '按指标选择时请指定名次，未采用。')
    require(choice is not None or rank or components, '请先核对该次寻优的候选编号，最佳和推荐可能不同。')
    if rank:
        if metric and metric != 'archive':
            # Same ordering as study-ranking.ts, including ties. Older reports
            # may not contain the alternate metric, so never substitute F1.
            key = {'precision': 'cv_precision', 'recall': 'cv_recall'}[metric]
            rows = [r for r in rows if r.get(key) is not None and 'cv_f1' in r]
            def order(row):
                complexity = row.get('model_complexity') or [
                    {'plsda': 0, 'svm': 1, 'rf': 2, 'cnn1d': 3}.get(row.get('model_kind'), 0),
                    row.get('n_components') or 0]
                return -row[key], -row['cv_f1'], complexity, len(row.get('preprocessing', [])), row['id']
            rows.sort(key=order)
        require(1 <= rank <= len(rows), '该排序下没有对应名次，请核对有效候选和排序指标。')
        rows = [rows[rank - 1]]
    if components is not None:
        rows = [r for r in rows if r.get('n_components') == components]
    if choice is not None:
        rows = [r for r in rows if r['id'] == choice]
    require(rows, '该次寻优没有同时满足所选条件的有效候选，请核对原排行。')
    if len(rows) > 1:
        options = '、'.join(f"编号 {r['id']}（{r.get('name', '候选')}）" for r in rows[:4])
        raise EditDenied(f'符合条件的候选有 {len(rows)} 个，{options}。请指定候选编号，未修改训练草稿。')
    return rows[0]['id']


def candidate(dialogue, owner, args, *, ui=False):
    """Pin exact ids. A numbered request never resolves against a different Study."""
    identifier, choice = args.get('study_id'), args.get('candidate_id')
    require(identifier, '请先核对该次寻优的任务和候选编号。')
    best = ui and choice is None
    with connect_database(dialogue.database) as db:
        projects.require(db, 'study', identifier)
    manager = dialogue.study
    status = manager.status(owner, identifier)
    result = manager.result(owner, identifier)
    require(status.get('study_id') == identifier and status.get('status') == 'succeeded'
            and result.get('study_id', identifier) == identifier)
    for payload in (status, result):
        require(payload.get('session_id', owner) == owner)
        require((payload.get('study_selection') or {}).get('study_id', identifier) == identifier)
    require(not best or result.get('best') is not None and choice in (None, result['best']),
            '请核对归档最佳方案和指定候选。')
    choice = _study_choice(result, args, best)
    args.update(study_id=identifier, candidate_id=choice)
    return digest([status, result])


def grid_alternative(context, args):
    """Return the actual crop endpoints and one equivalent range edit on the saved grid."""
    axis = args.get('axis') or {}
    if axis.get('kind') != 'crop' or args.get('reset'):
        return
    document = (context.initial_training['record'].get('document') or {})
    operations = (document.get('csv_selection') or {}).get('axis_operations', [])
    grid = next((op for op in reversed(operations) if op['kind'] == 'resample'), None)
    if not grid:
        return
    start, stop = axis['start_nm'], axis['stop_nm']
    waves = document['wavelengths_nm']
    if start < waves[0] or stop > waves[-1]:
        return
    kept = [value for value in waves if start-1e-9 <= value <= stop+1e-9]
    if len(kept) < 2 or abs(kept[0]-start) < 1e-9:
        return
    replacement = dict(axis, kind='grid', step_nm=grid['step_nm'], method=grid['method'])
    feedback = (f'尚未写入。crop 只会保留 {kept[0]:g}–{kept[-1]:g} nm。'
                f'修改当前网格范围应以 {start:g} 为起点，stop_nm={stop:g}，使用 grid，'
                f"step_nm={grid['step_nm']:g}，method={grid['method']}。"
                '仅当用户明确要求只筛选现有通道、不改变采样点时才再次选择 crop。其余参数原样保留。')
    return feedback, replacement


CSV_PREPARE = 'experiments.csv_training_prepare'
CSV_EDITS = frozenset({UPDATE, 'experiments.csv_split'})


def verify_csv_target(db, tools, target, revision):
    """The live source lease owns a single fresh, still unoccupied global destination."""
    tools.service.require_active(tools.session_id, tools.annotation_epoch)
    require(target != tools.session_id and db.execute("""SELECT 1 FROM agent_request_progress p
        JOIN agent_session_scope t ON t.creation_key=p.stamp AND t.scope_kind='global'
        JOIN agent_session s ON s.id=t.session_id
        WHERE p.session_id=? AND p.request_id=? AND p.phase='csv_branch' AND p.stopped=0
          AND s.id=? AND s.project_id=? AND COALESCE(p.revision,0)=?
          AND NOT EXISTS (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)
          AND NOT EXISTS (SELECT 1 FROM agent_session_request WHERE session_id=s.id)""",
        (tools.session_id, tools.request_id, target, projects.current(db), revision)).fetchone(),
        '新会话不可用或已被占用，请核对会话列表。')


def verify_review(tools, owner, context, args):
    """Inspect or request a review only for the draft bound to this live turn."""
    from .experiment_context import ExperimentContext
    from .task_control_service import check_input
    request = step_plan.current_request(tools.session_id)
    require(isinstance(context, ExperimentContext) and context.owner == owner
            and context.dialogue is tools.experiment_dialogue and not context.observation
            and request and request.control and request.control is getattr(tools, 'control', None), DENIED)
    with connect_database(tools.service.database) as db:
        db.execute('BEGIN')
        try:
            check_input(db, tools, tools.annotation_original)
        except ValueError:
            require(False, DENIED)
        require(request.record == step_plan.read_in(db, tools.session_id))
        if args.get('flow') == 'inference':
            require(owner == tools.session_id and context.infer == context.inference.read(owner))
        else:
            context.verify_sources(db)


class Edit:
    """Created after group preflight. Consumed once by the scoped registry, checked again in SQL."""

    def __init__(self, machine, context, call, content, *, review=None, ui=False, preview_only=False):
        self.tools = machine.tools
        self.dialogue, self.owner = context.dialogue, context.owner
        self.name, args = call['name'], call['arguments']
        self.followup = self.name in CONTINUABLE and args.get('continue_planning') is True
        self.context_text = context.raw
        self.content, self.used, self.ui = content, False, ui
        self.expires = review['expires'] if review else time() + 600
        self.inference_scoped = self.name == INFERENCE_CANCEL
        require(not self.tools.work and self.name not in context.blocked)
        if self.inference_scoped:
            with connect_database(self.dialogue.database) as db:
                db.execute('BEGIN')
                state = inference_snapshot(db, self.dialogue, self.owner)
            require(not state['running'], '后台推理正在运行，停止任务请单独说“停止后台推理”或在任务卡操作。')
            row = state['record']
            self.inference_record = row
            require(row and row.get('active') and not row.get('run_id'), '当前没有可关闭的未提交推理草稿。')
        else:
            require(context.initial_training)
            state = dict(context.initial_training)
        self.revision = state['record'].get('revision', 0)
        self.baseline = digest(state)
        self.selection = self.resume = self.csv_grid = None
        self.target = getattr(self.tools, 'training_target', None)
        self.branch = (self.name == CSV_PREPARE and args.get('destination', 'new') == 'new'
                       and bool(state['record']))
        if self.target:
            require(self.owner == self.target and self.name in CSV_EDITS)
        elif getattr(self.tools, 'creating_csv', False):
            require(self.branch, '新方案尚未保存，未改动原方案。')
        request = step_plan.current_request(self.tools.session_id)
        require(request and request.control is getattr(self.tools, 'control', None), DENIED)
        self.plan = request.record
        # A released draft step and its live journal entry are distinct.
        # Pin both, without turning stored instructions into confirmation.
        if (request.released_input and self.plan and not (review or ui)
                and self.name in DRAFT_STEPS):
            require(not self.plan['waiting'] and content == self.plan['document']['steps'][self.plan['step']], DENIED)
            self.content = request.released_input
        if args.get('expected_revision', self.revision) != self.revision:
            raise EditDenied(f'版本已变化，当前最新修订为 {self.revision}。请核对当前方案。')
        if self.name == IMAGE_PREVIEW:
            require(args.get('based_on') and args['based_on'] == state['reference'] and state['expires'] > time())
            self.expires = min(self.expires, state['expires'])
        elif self.name == ADOPT:
            self.selection = candidate(self.dialogue, self.owner, args, ui=ui)
        elif self.name == RESUME:
            original = state['record']
            try:
                target = self.dialogue._resumed_training(
                    self.owner, original or None,
                    archive_id=args.get('archive_id'),
                    expected_revision=args.get('revision'),
                )
            except DataError as exc:
                if exc.code == 'EXPERIMENT_BUSY':
                    raise
                raise EditDenied(exc.payload.detail) from exc
            self.resume = digest(target)
            state['archive'] = target.get('base_experiment_id')
            ids = UUID.findall(PATHS.sub(' ', context.raw).lower())
            require(not ids or set(ids) == {state['archive']}, '当前方案与指定归档不一致，请明确指定要恢复的归档编号。')
        elif self.name == UPDATE:
            from .workflow_rules import training_editable
            document = state['record'].get('document') or {}
            has_focus = bool(state.get('focus') and state['focus'][0] == 'experiment')
            has_selected = bool(state.get('selected') and state['selected'][0])
            has_external = bool(context.paths or context.sources['experiment'])
            require(not document or training_editable(state['record']) or args.get('reset'),
                    '当前训练方案已停用，请先恢复原方案。')
            has_changes = bool(args.get('reset') or args.get('undo') or (document and args.get('unapplied_requests'))
                               or args.keys() - {'expected_revision', 'advice', 'unapplied_requests', 'reset', 'undo'})
            if not document and not has_focus and not has_selected:
                substantive = bool(args.get('reset')
                                   or args.keys() - {'expected_revision', 'advice', 'unapplied_requests',
                                                     'reset', 'undo', 'name'})
                if not substantive:
                    raise EditDenied('当前没有训练草稿。用已标注数据新建训练方案请用 experiments.workspace_training_prepare，'
                                     '项目光谱表请用 experiments.csv_training_prepare。')
                if not has_external and (args.get('train') or args.get('test')):
                    raise EditDenied('当前未附带外部输入文件，无法通过 draft_update 指定 train/test。'
                                     '用工作台已标注图片建稿请调用 experiments.workspace_training_prepare，'
                                     '用项目光谱表建稿请调用 experiments.csv_training_prepare。')
            if not document and not has_changes:
                raise EditDenied('当前没有训练草稿，请先新建训练方案。')
            require(has_changes, '未收到具体变更，草稿保持原样。')
            if (document.get('csv_selection') and not args.get('reset')
                    and args.keys() & {'preprocessing', 'preprocessing_edits'}):
                from spectrumagent.experiments.csv_training import check_native_pipeline, preview_grid_pipeline
                try:
                    if (args.get('axis') or {}).get('kind') == 'grid':
                        target, rule = preview_grid_pipeline(document, args)
                        from spectrumagent.experiments.csv_training import grid_method
                        if target != document['wavelengths_nm'] or rule['method'] != grid_method(document, {}):
                            self.csv_grid = target, rule
                    elif not args.get('axis'):
                        check_native_pipeline(document, args)
                except DataError as exc:
                    raise DataError('EXPERIMENT_CONFIG_INVALID', exc.payload.detail,
                                    reason_code=exc.payload.context.get('reason_code')) from exc
        elif self.name == STUDY and args.get('edit'):
            require(state['study'], '当前没有可续改的寻优方案，请先核对原方案。')
        self.handoff = None
        if self.name == 'experiments.workspace_training_prepare':
            from .training_handoff import inspect
            from .task_index import reading
            self.handoff_scope = {key: tuple(args[field]) for field, key in (
                ('cube_ids', 'selected'), ('class_names', 'class_names'), ('folder_names', 'folder_names'))
                if args.get(field) is not None}
            for field, key in (('all_project_images', 'all_project'), ('saved_images', 'saved_images')):
                if args.get(field):
                    self.handoff_scope[key] = True
            require(len(self.handoff_scope) <= 1, '请只指定一种图片范围。')
            # Offline handoffs already have a checked source (batch/project). Keep its original stamp.
            stamp = getattr(self.tools, 'handoff_stamp', None)
            if stamp:
                self.handoff_scope = {}
            with reading(self.tools) as (db,project):
                checked = inspect(db,self.tools,project,context.raw,**self.handoff_scope)
            require(checked.ready,checked.answer)
            if args.get('expected_count') is not None:
                require(len(checked.ids) == args['expected_count'],
                        f"当前范围有 {len(checked.ids)} 张，与指定的 {args['expected_count']} 张不符，未保存。")
            require(not stamp or (stamp == checked.stamp and args.get('cube_ids') == checked.ids))
            self.handoff_ids = tuple(checked.ids)
            self.handoff = checked.stamp
        self.arguments = digest(args)
        self.binding = digest([self.name, self.arguments, self.baseline, self.selection, self.resume, self.tools.binding,
                               self.tools.annotation_epoch, self.plan, self.handoff])
        with connect_database(machine.store.database) as db:
            db.execute('BEGIN')
            self.verify(db)
        if review:
            require(self.binding == review['binding'] and self.name == review['name'])
        self.authorized = not preview_only
        self.expected_document = None
        if preview_only:
            # Destructive actions still require the bound local proposal.
            require(is_high_impact(self.name, args, context) and not (review or ui), DENIED)
            self.question = _describe(self.name, args, state) + '。确认后生效。'
            self.proposal = dict(name=self.name, arguments=args, request=self.tools.request_id,
                                 offer_id=str(uuid4()), revision=self.revision,
                                 binding=self.binding, expires=self.expires, shown=digest(self.question))
            route_trace.experiment('proposed', self.name, self.revision)
            return
        route_trace.experiment('authorized', self.name, self.revision)

    def create_csv_session(self):
        # Persist the creation key before create() so a disconnect in either gap is recoverable.
        require(self.used and self.branch and not self.target)
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self.verify(db)
            source = self.tools.session_id, self.tools.request_id
            db.execute("""UPDATE agent_request_progress SET phase='csv_branch', stamp=?, revision=NULL
                WHERE session_id=? AND request_id=? AND phase='acting' AND stopped=0""",
                (str(uuid4()), *source))
            row = db.execute("""SELECT stamp FROM agent_request_progress WHERE session_id=? AND request_id=?
                AND phase='csv_branch' AND revision IS NULL AND stopped=0""", source).fetchone()
            require(row)
            project = projects.current(db)
        self.target = self.tools.service.create(request_id=row[0], project_id=project)['id']
        step_plan.current_request(self.owner).draft_target = self.target
        return self.target

    def verify_csv(self, db):
        # _save calls us inside its single revision transaction.
        self.verify(db)
        if self.branch:
            verify_csv_target(db, self.tools, self.target, 0)
        if self.target:
            self.checkpoint_draft(db, 1 if self.branch else self.revision + 1)
            if self.branch:
                db.execute("UPDATE agent_session SET title=? WHERE id=? AND title=''",
                           ('训练方案 · ' + self.target[:8], self.target))

    def verify(self, db):
        if binding := getattr(getattr(self.tools, 'control', None), 'goal', None):
            binding.verify(db)
        from .task_control_service import check_input
        require(self.expires > time() and self.tools.request_id and getattr(self.tools, 'control', None), DENIED)
        if self.ui:
            # A structured selection may propose an edit, never supply text confirmation.
            require(db.execute("""SELECT 1 FROM agent_session_request WHERE session_id=? AND request_id=?
                AND input_kind='ui_action' AND status='running' AND boot_id=?""",
                (self.owner, self.tools.request_id, self.tools.service.boot_id)).fetchone(), DENIED)
        else:
            try:
                check_input(db, self.tools, self.content)
            except ValueError:
                require(False, DENIED)
        require(self.plan == step_plan.read_in(db, self.tools.session_id))
        if self.branch:
            require(not self.tools.service.store._pending_rows(db, self.owner, single=True),
                    '当前对话还有待确认的操作，请先核对待办。')
        if self.owner != self.tools.session_id:
            verify_csv_target(db, self.tools, self.owner, self.revision)
        if self.inference_scoped:
            current = inference_snapshot(db, self.dialogue, self.owner)
            require(not current['running'], '后台推理正在运行，停止任务请单独说“停止后台推理”或在任务卡操作。')
            require(self.baseline == digest(current))
            return
        self.dialogue._check_training_change(db, self.owner)
        require(self.baseline == digest(snapshot(db, self.dialogue, self.owner)))
        if self.handoff:
            from .training_handoff import inspect
            current = inspect(db,self.tools,projects.current(db),self.context_text,**self.handoff_scope)
            require(current.ready and current.stamp==self.handoff)

    def sources_bound(self, db):
        # Only capture() may advance this binding, inside the same checked transaction.
        self.baseline = digest(snapshot(db, self.dialogue, self.owner))

    def verify_update(self, db, document):
        self.verify(db)
        if self.csv_grid is not None:
            target, rule = self.csv_grid
            operations = document['csv_selection'].get('axis_operations', [])
            require(document.get('wavelengths_nm') == target and operations and operations[-1] == rule,
                    '网格未能应用，本轮预处理也未写入。请核对项目表和波长范围。')
        if self.expected_document is not None:
            def parameters(doc):
                return {k: v for k, v in doc.items() if k not in ('workspace_audit', 'resume_pending_revision')}
            require(parameters(self.expected_document) == parameters(document),
                    '还会改变其他设置，请先预检完整差异。')

    def checkpoint_draft(self, db, revision):
        if self.target:
            require(db.execute("""UPDATE agent_request_progress SET revision=?
                WHERE session_id=? AND request_id=? AND phase='csv_branch' AND stopped=0""",
                (revision, self.tools.session_id, self.tools.request_id)).rowcount == 1)
            return
        request = step_plan.current_request(self.owner)
        released = (request and request.released_input and self.name in DRAFT_STEPS
                    and step_plan.kind(self.plan) == 'draft' and revision > self.revision)
        if released and not self.followup:
            # The write and its release survive a disconnect together. An
            # intermediate save cannot complete a multi-call configuration.
            require(step_plan.wait_in(db, self.owner, self.plan), DENIED)
        if self.followup or self.name in DRAFT_STEPS or self.name in (PAIRED, ADOPT):
            require(db.execute("""UPDATE agent_request_progress SET phase='draft',revision=?
                       WHERE session_id=? AND request_id=? AND stopped=0""",
                       (revision, self.owner, self.tools.request_id)).rowcount == 1)

    def verify_resume(self, db, target):
        self.verify(db)
        require(self.resume == digest(target))

    def verify_candidate(self, db, status, result, plan):
        self.verify(db)
        require(digest([status, result]) == self.selection)
        require(plan.get('id') == status.get('study_id'))

    def consume(self, tools, name, args):
        require(self.authorized and not self.used and self.tools is tools and name == self.name
                and self.arguments == digest(args), DENIED)
        self.used = True
        if self.branch:
            self.tools.creating_csv = True
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN')
            self.verify(db)

    def readback(self, result):
        require(self.used)
        if self.inference_scoped:
            row = self.dialogue.inference.read(self.owner) or {}
            require(not result.get('cancelled_draft') or not row.get('active'),
                    '推理草稿状态已变化，请重新核对当前推理方案。')
            route_trace.experiment('readback', self.name, self.revision, row.get('revision', 0))
            return
        record = self.dialogue._read(self.owner) or {}
        after = record.get('revision', 0)
        if self.name in REVERSIBLE or self.name == RESUME:
            require(record.get('active') and result.get('revision') == after,
                    '操作已返回，但当前草稿已变化。请核对最新修订，勿重复提交。')
        if self.name == ADOPT:
            selected = record['document'].get('study_selection')
            if selected:
                require(selected.get('study_id') == result['adopted_study_id']
                        and selected.get('candidate_id') == result['adopted_candidate_id'])
            require(digest([self.dialogue.study.status(self.owner, result['adopted_study_id']),
                            self.dialogue.study.result(self.owner, result['adopted_study_id'])]) == self.selection)
        if self.name == RESUME:
            from .workflow_rules import training_editable
            require(training_editable(record), '恢复后未能核实可编辑状态，请重新查看当前方案。')
        if self.name == STUDY:
            require(result.get('training_revision') == after and self.dialogue.confirmation(self.owner, 'study')
                    == ('study', after, result.get('study_preview_id')))
        if self.name == IMAGE_PREVIEW:
            with connect_database(self.dialogue.database) as db:
                require(result.get('discarded') and not image_preview.latest(db, self.owner)
                        and after == self.revision, '预览状态已有变化，请重新查看当前候选。')
        if (self.plan and after > self.revision and self.name in DRAFT_STEPS
                and (request := step_plan.current_request(self.tools.session_id)) and request.record == self.plan):
            request.draft_revision = after
        route_trace.experiment('readback', self.name, self.revision, after)
