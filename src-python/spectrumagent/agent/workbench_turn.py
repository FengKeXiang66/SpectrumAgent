"""Request-local workbench decisions. Persistent grants stay in the scoped registry."""
from dataclasses import dataclass
import json
import re

from spectrumagent.data import DataError
from . import context as memory
from .authorization import annotation_mode, scope_query
from .tool_policy import ENABLE_KIT


@dataclass(frozen=True)
class Answer:
    text: str
    clarify: bool = False
    needs_targets: bool = False


def initial_action(tools, state, content, workspace) -> Answer | str | None:
    selection = state.get('annotation_selection')
    if (selection and not selection.get('choice') and re.search(r'这些|这批|刚才那些',content)
            and re.search(r'采用|采纳|接受|改类|排除|保存|标注|撤销',content)
            and not re.search(r'查看|查询|多少|哪些|是否|[?？]',content)):
        if not selection['total_count']:
            return Answer('刚才的范围没有匹配图片，未执行操作。')
        if selection['ambiguous'] and not re.search(r'当前页|本页|这一页|全部匹配|全部结果|所有结果|全选',content):
            if selection.get('asked'):
                return Answer('仍未明确范围，已保留查询结果，未执行操作。')
            selection['asked'] = True
            return Answer(f"请选择当前页 {selection['page_count']} 张、全部匹配的 {selection['total_count']} 张或指定图片。选择范围不会执行修改。",
                          clarify=True)
    mode = annotation_mode(content)
    if mode and hasattr(tools,'start_annotation_mode'):
        # Resolve against the pending scope before any unrelated catalogue lookup.
        try:
            tools.capture_intent(content, workspace, state)
        except DataError as missing:
            if missing.code != 'TASK_TARGET_REQUIRED':
                raise
            return Answer(missing.payload.detail + '。请在下方选择范围，再点击生成方式。', needs_targets=True)
        return mode
    return None


def scope_feedback(call, result, error):
    """Unresolved filters grant no image, selection or write authority."""
    if not scope_query(call['name'], call['arguments']):
        return None
    if not (error or result.get('empty') or result.get('clarification')):
        return None
    if error and not result.get('retryable'):
        return Answer(result.get('detail') or '当前范围不可用，请核对来源。', clarify=True)
    return dict(outcome='invalid_arguments' if error else 'needs_input',
                next_action='clarify_scope', field='scope', committed=False,
                expected='保持原范围及筛选，仅可核对分页。没有匹配或同名时请用户选定，不能代选。')


def same_scope(original, calls):
    if len(calls) != 1 or calls[0].name != 'annotations.status_batch':
        return False
    try:
        args = json.loads(calls[0].arguments_json)
    except ValueError:
        return False
    def filters(data):
        return {k: v for k, v in data.items() if k not in ('page', 'page_size') and v is not None}
    return (isinstance(args, dict) and not args.get('select') and not args.get('all_same_name')
            and filters(args) == filters(original))


def batch_feedback(selected, reads):
    from .model_views import canonical
    return json.dumps(dict(error='INVALID_BATCH', field='tool_calls', retryable=True, committed=False,
                           expected='独立提议一项，标注规划仅预览。不要重复已完成项。',
                           completed=sorted({canonical(key[0]) for key in reads.answers}),
                           not_executed=sorted(map(canonical, selected))), ensure_ascii=False)


def context_kits(state):
    active = set()
    if any(state.get(key) for key in ('selected_cube_id', 'annotation_pending_target', 'candidate_ref', 'annotation_selection')) or state.get('stage') == 'annotation':
        active.add('annotation')
    return active


def editor_followup(tools, state, steps, recent_ids):
    """Only the last operation of the preceding turn can carry editor focus forward."""
    step = next((s for s in reversed(steps) if s['round_id'] in recent_ids and s['tool'] != ENABLE_KIT), None)
    if not step or step['status'] != 'ok':
        return None
    name = step['tool']
    if state.get('recipe_editing'):
        if name in {'workspace.recipe_edit', 'preprocess.draft_get', 'preprocess.draft_update'}:
            return 'preprocess_recipe'
        if name == 'preprocess.form_update':
            form = json.loads(step['result_summary'])
            if form.get('kind') == 'recipe' and form.get('action') in {'open', 'update'}:
                return 'preprocess_recipe'
    if name in {'modeling.regress', 'modeling.regression_plan_get', 'modeling.regression_plan_update',
                'modeling.regression_plan_review', 'modeling.regression_form'}:
        if getattr(tools, 'has_active_regression_plan', lambda **kw: False)(editable_only=True):
            return 'regression'
    return None


def refresh_request(state):
    pending = state.get('pending_clarify')
    if not pending or pending['reason']!='stale' or pending['asked']:
        return None
    tool = {'dataset':'datasets.list','recipe':'preprocess.recipes',
            'candidate':'annotations.context','region':'annotations.context'}.get(pending['kind'])
    args = {} if pending['kind'] in {'dataset','recipe'} else {'cube_id':state.get('selected_cube_id')}
    if tool and (not args or args['cube_id']):
        return tool,args
    return None


def clarify_reference(state, mapping):
    pending = state.get('pending_clarify')
    if not pending:
        return None
    if pending['asked']:
        state.pop('pending_clarify', None)
        return Answer('仍未确定，保持当前选择')
    state['pending_clarify'] = {**pending,'asked':True}
    label = {'dataset':'数据','candidate':'候选','recipe':'配方','region':'区域'}.get(pending['kind'],'编号对象')
    text = (f'当前只有一个{label}，是指它吗？' if pending['reason']=='only_one' else
            f'当前没有可确定的{label}，请明确指认或先列出对应列表。')
    return Answer((mapping+'\n' if mapping else '')+text, clarify=True)


def dataset_request(state, content, last_tool, kind, item, *, local):
    reference = memory.user_reference(content,state,last_tool) if kind=='dataset' and (local or item) else None
    selected = state.get('selected_cube_id')
    if reference or selected:
        return 'datasets.resolve', memory.resolve_arguments(state,'datasets.resolve',{'query':reference or selected})
    return None


def dataset_question(resolved):
    if resolved.get('status') in {'ambiguous','not_found'}:
        choices = [f"{resolved[key]}（{resolved.get(key.replace('_name', '_ref'), '')}）"
                   for key in resolved if re.fullmatch(r'match_\d+_name', key)]
        return ('找到多个匹配数据，请从以下名称中选择：'+'、'.join(choices)) if choices else '没有找到对应数据，请指定列表中的名称或短引用。'
    return None


def _workspace(state):
    if not state.get("selected_cube_id"):
        return None
    result = {"cube_id": state["selected_cube_id"]}
    for key in ("display_name", "revision"):
        if state.get(key) is not None:
            result[key] = state[key]
    stage = state.get("stage")
    if stage in {"annotation", "preprocess"}:
        result["stage"] = stage
    return result


@dataclass
class Observations:
    last_status: str | None = None
    batch_status: str | None = None
    canvas: dict | None = None
    touched: bool = False

    def batch(self, tool, result, effect, succeeded):
        if tool == 'annotations.prepare_batch':
            self.batch_status = result.get('status')
        elif succeeded and effect.writes:
            self.batch_status = None

    def observe(self, state, call, result, effect, succeeded, round_id):
        name = call['name']
        self.batch(name, result, effect, succeeded)
        self.last_status = result.get('status')
        if succeeded and name in memory.CANVAS_ANNOTATION_TOOLS:
            self.touched = True
            if result.get('cube_id') and self.last_status not in {'accepted','need_seed','failed'}:
                self.canvas = {'cube_id':result['cube_id'], 'stage':'annotation',
                               **{k:result[k] for k in ('revision','display_name') if result.get(k) is not None}}
        state = memory.observe(state, name, call['arguments'], result, round_id)
        if name=='annotations.draft_confirm' and succeeded:
            state.pop('save_requested',None)
        return state

    def visible(self, state, content):
        if self.canvas:
            return self.canvas
        if state.get('intent') in {'modeling', 'modeling_query'} and not self.touched:
            return None
        if not self.touched and not (content and (memory.reference_request(state, content)
                or re.search(r'当前(?:这)?(?:张|幅|图|样品|数据)', content))):
            return None  # A greeting/follow-up answer must not move the canvas to an old task target.
        return _workspace(state)

    def reply_status(self, tools, state, count, outcome):
        target = tools.annotation_choice_target(state) if hasattr(tools,'annotation_choice_target') else None
        needs_input = target is not None or self.last_status in {'need_seed','need_version','need_annotation'}
        if not count and not needs_input:
            # Text alone reports a reply. Earlier artifacts cannot prove a new operation.
            return {'reply_status': 'replied'}
        return {'task_result':'needs_input' if target is not None else outcome,
                'reply_status':'needs_input' if needs_input else 'replied',
                **({'annotation_target_cube_ids':target} if target is not None else {})}


def modeling_notice(name, result):
    if name not in {'modeling.classify','modeling.regress','workspace.classify'}:
        return None
    status = result.get('status')
    if status in {'succeeded','need_version'}:
        return None
    if status=='accepted' and result.get('job_id'):
        return '分类训练已在后台受理，任务 ' + result['job_id'] + '。可在页面顶部训练任务中查看进度，或继续对话查询；完整指标尚未生成。'
    if status=='failed':
        return '建模失败，请核对真实运行记录。'
    return '建模状态尚未确认，请先查询真实 run；不会自动重训。'
