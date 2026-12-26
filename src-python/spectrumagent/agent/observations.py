"""Turn-scoped business reads. A generic READ effect is not a purity guarantee."""
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from backend.database import connect_database
from spectrumagent.data import DataError
from . import route_trace
from .tool_policy import TRIAL_READS, Effect, PLANNING

SUMMARY = 'experiments.session_summary'
INFERENCE = 'experiments.inference_get'
ANNOTATION = 'annotations.observe'
TASKS = 'tasks.observe'
WORKSPACE = 'workspace.current'
DRAFT = 'experiments.draft_get'
READS = frozenset((SUMMARY, INFERENCE, ANNOTATION, TASKS, WORKSPACE, DRAFT))
PAGED = {'errors', 'empty', 'references', 'rounds'}
AUTOMATIC = {'progress', 'results', 'errors', 'empty'}
DOMAINS = {'training': '训练', 'study': '寻优', 'inference': '推理', 'annotation': '自动标注'}
UNAVAILABLE = '当前会话无法核实这项查询。请检查服务、原会话和授权范围。'
CHANGED = '查询对象、来源或权限已变化，请明确指定要重新查询的任务或目录。'
TTL = 1800
PAGE_CHOICE = '请明确要翻查询结果还是操作卡片。卡片请用原按钮，查询可回复“查询下一页”或“查询上一页”。'
PRIVATE_HANDLE = re.compile(r'[RB][0-9a-f]{10}|[a-f0-9-]{28,}|#[a-z0-9-]{8,}', re.I)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def recent(machine):
    """Only the previous receipt, optionally through one local page clarification."""
    with connect_database(machine.store.database) as db:
        db.execute('PRAGMA query_only=ON')
        rows = db.execute("""WITH last AS (
                SELECT seq,assistant_content,status FROM agent_round WHERE session_id=?
                ORDER BY seq DESC LIMIT 1)
            SELECT s.tool,s.arguments_json,s.result_summary,s.result_digest,s.created_at,r.assistant_content
            FROM last JOIN agent_round r ON r.seq=last.seq-CASE WHEN last.assistant_content=? THEN 1 ELSE 0 END
            JOIN agent_round part ON part.session_id=r.session_id AND COALESCE(part.turn_id,part.id)=COALESCE(r.turn_id,r.id)
            JOIN agent_step s ON s.round_id=part.id AND s.session_id=r.session_id
            WHERE r.session_id=? AND r.status='done' AND last.status='done'
            AND r.assistant_content IS NOT NULL AND s.status='ok'
            AND json_extract(s.result_summary,'$.query_binding') IS NOT NULL
            ORDER BY s.seq DESC""",(machine.session_id,PAGE_CHOICE,machine.session_id)).fetchall()
        shown = [r for r in rows if json.loads(r[2]).get('local_answer','') in r[5]]
        menus = [r for r in shown if json.loads(r[2]).get('choices')]
        candidates = menus or shown
        if len({json.loads(r[2])['query_binding'] for r in candidates}) > 1:
            return {'expired': True, 'ambiguous': True}
        row = candidates[0] if candidates else None
        if row and row[0] in READS | {'task.control'} and 'task_window' in (row[2] or ''):
            try:
                saved = json.loads(row[2])
                if not isinstance(saved, dict) or not isinstance(json.loads(saved['task_window']), list):
                    return {'expired': True}
            except (ValueError, TypeError, KeyError):
                return {'expired': True}
            if row[0]=='task.control' and saved.get('local_answer')!=row[5]:
                return {'expired': True}
            if not saved.get('local_answer') or saved['local_answer'] not in row[5]:
                return {'expired': True}
            if getattr(machine.tools,'request_id',None) and not db.execute("""
                    SELECT 1 FROM agent_session_request r JOIN agent_session_event e USING(session_id,request_id)
                    WHERE r.session_id=? AND r.request_id=? AND r.boot_id=? AND r.status='completed'
                    AND r.events_complete=1 AND e.kind='done' AND e.origin='live'
                    AND json_extract(e.payload_json,'$.content')=?
                    AND r.request_id=(SELECT request_id FROM agent_session_request WHERE session_id=?
                        AND request_id<>? ORDER BY rowid DESC LIMIT 1)""",
                    (machine.session_id,saved.get('query_request'),machine.tools.service.boot_id,
                     row[5],machine.session_id,machine.tools.request_id)).fetchone():
                return {'expired': True}
    if not row or row[0] not in READS | {'task.control'}:
        return {}
    try:
        if sha256(row[2].encode()).hexdigest() != row[3]:
            return {'expired': True}
        result = json.loads(row[2])
        if not result.get('query_binding'):
            return {'expired': True} if row[0] == ANNOTATION else {}
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row[4])).total_seconds()
        if not 0 <= age < TTL:
            return {'expired': True}
        arguments = json.loads(row[1])
        if row[0] == ANNOTATION and (not allowed(ANNOTATION, arguments)
                or arguments['topic'] != result.get('topic') or digest(arguments) != result.get('filter_binding')):
            return {'expired': True}
        # Local names and rendered answers never become follow-up input.
        keys = ('query_binding', 'query_domain', 'query', 'choices', 'topic', 'source_binding',
                'page_binding', 'page', 'pages', 'task_window', 'detail', 'pending_control', 'control_proof', 'control_offer')
        return dict({k: result[k] for k in keys if k in result}, arguments=arguments)
    except (ValueError, TypeError, AttributeError):
        return {'expired': True}


@dataclass(frozen=True)
class Inquiry:
    origin: str
    topic: str
    domain: str = ''
    params: dict = field(default_factory=dict)
    previous: dict = field(default_factory=dict)
    target: str = ''
    options: tuple = ()
    blocked: str = ''
    generic: bool = False
    basis: str = 'active'
    ordinal: int | None = None
    revision: int | None = None
    letter: str = ''
    source_hint: str = ''
    page: int = 1
    detail: str = 'progress'
    records: tuple = ()
    note: str = ''
    tool: str = ''
    selector: str = ''

    @property
    def required_tool(self):
        if self.tool:
            return self.tool
        if self.topic in ('session', 'task'):
            return SUMMARY
        if self.topic in ('current', 'latest'):
            return INFERENCE
        return ANNOTATION

    def validate(self, name, arguments, content=''):
        if self.topic in ('workspace', 'draft', 'inference_draft'):
            if name != self.required_tool or self.params != arguments:
                deny('target')
            return
        if name != self.required_tool:
            deny('target')
        if name == TASKS and (arguments.get('domain','any') not in ('any',self.domain)
                or arguments.get('detail','progress') not in ('progress', self.detail)):
            deny('target')
        if name == INFERENCE and arguments.get('query') != self.topic:
            deny('target')
        if name == ANNOTATION:
            from .tools.annotation_observe import AnnotationObserve
            actual = AnnotationObserve.model_validate(arguments)
            if self.topic != actual.topic:
                deny('target')
            if any(getattr(actual, key) != value for key, value in self.params.items()):
                deny('target')
            if (self.origin != 'model' and (actual.show != self.params.get('show', 'all')
                                            or actual.grouping != self.params.get('grouping', 'object'))
                    or actual.category and 'category' not in self.params and actual.category not in content
                    or actual.page != self.params.get('page', 1)):
                deny('target')

    def local_call(self):
        if self.required_tool == ANNOTATION:
            return ANNOTATION, dict(topic=self.topic, **self.params)
        return self.required_tool, {} if self.required_tool in (SUMMARY,TASKS) else {'query': self.topic}


def resolve(machine, inquiry, facts, names):
    if inquiry.blocked or inquiry.topic in ('session', 'workspace', 'draft', 'inference_draft'):
        return inquiry
    if inquiry.topic not in ('references','rounds'):
        from .task_query import resolve as resolve_task
        return resolve_task(machine, inquiry, facts, names)
    tools, w = machine.tools, facts.workflow
    scope = [w.project_id, w.session_id, tools.service.boot_id, tools.annotation_epoch, tools.binding]
    with connect_database(machine.store.database) as db:
        db.execute('PRAGMA query_only=ON')
        if tools.work:
            scope.append(db.execute("""SELECT ordinal,cube_id,content_hash FROM agent_session_member
                WHERE session_id=? ORDER BY ordinal""", (w.session_id,)).fetchall())
        if inquiry.topic=='rounds':
            from .annotation_observation import selection_context
            scope.append(selection_context(db, w.session_id))
    target = digest([scope, []])
    if inquiry.previous and inquiry.previous.get('query_binding') != target:
        return replace(inquiry, blocked=CHANGED)
    return replace(inquiry, target=target)

def verify(machine, inquiry):
    from .session_facts import machine_facts
    if inquiry.topic in ('session', 'workspace', 'draft', 'inference_draft'):
        from .task_index import reading
        with reading(machine.tools):
            machine.tools.resolve(inquiry.required_tool)
        return inquiry
    if inquiry.required_tool == ANNOTATION:
        machine.tools.service.require_active(machine.session_id, machine.tools.annotation_epoch)
    names = {t['function']['name'] for t in machine.tools.snapshot()}
    fresh = resolve(machine, inquiry, machine_facts(machine, query=bool(inquiry.tool)), names)
    if (fresh.blocked or fresh.target != inquiry.target or fresh.topic != inquiry.topic
            or fresh.domain != inquiry.domain or inquiry.required_tool not in names
            or machine.tools.service.scope(machine.session_id) != machine.tools.binding):
        raise DataError('SESSION_REFERENCE_INVALID', CHANGED)
    return fresh


def is_read(name, arguments):
    return name in READS


def allowed(name, args):
    if name == INFERENCE:
        from .tools.inference import InferenceGet
        try:
            InferenceGet.model_validate(args)
            return True
        except ValueError:
            return False
    if name in (WORKSPACE, DRAFT):
        from .tools.current import CurrentPage
        from .tools.experiments import DraftGet
        try:
            (CurrentPage if name == WORKSPACE else DraftGet).model_validate(args)
            return True
        except ValueError:
            return False
    if name == TASKS:
        from .tools.task_observe import TaskObserve
        try:
            TaskObserve.model_validate(args)
            return True
        except ValueError:
            return False
    if name == ANNOTATION:
        from .tools.annotation_observe import AnnotationObserve
        try:
            AnnotationObserve.model_validate(args)
        except ValueError:
            return False
        return True
    return name == SUMMARY and args == {}


def check_group(calls, effective, effects):
    if not any(is_read(c['name'], c['arguments']) for c in calls):
        return
    for call, args, effect in zip(calls, effective, effects, strict=True):
        if (not allowed(call['name'], call['arguments']) or args != call['arguments']
                or effect is not Effect.READ):
            deny('mixed')


def deny(reason):
    route_trace.observation('denied', reason=reason)
    detail = {'target': CHANGED, 'scope': UNAVAILABLE, 'unavailable': UNAVAILABLE,
              'arguments': '请核对查询范围、页码或筛选条件。',
              'restore': '原审批不能用于新的操作，请重新核对目标和授权。'}
    raise DataError('OPERATION_NOT_AUTHORIZED', detail.get(reason, '已保留核对结果，尚未授权其他操作。'))


def check_resume(batches, steps):
    """Pure reads never require approval. A legacy pause cannot give one write access."""
    from .router import inquiry
    from .experiment_arguments import IMAGE_PREVIEW

    from .experiment_authorization import protected

    def restricted(name, args):
        return (protected(name, args) or name == 'experiments.workspace_split' or is_read(name, args) or name in (IMAGE_PREVIEW, 'references.catalog','task.control')
                or name in ('annotations.task','modeling.training_task','modeling.classification_task')
                and args.get('action')=='cancel'
                or name in PLANNING | TRIAL_READS or name == 'annotation.review'
                or name == 'experiments.draft_get' and 'query' in args)

    from .band_trials import restricted as band_only
    from .sam_intent import relevant as sam_read
    from .sam_transfer import requested as sam_plan
    from .preprocess_intent import relevant as image_trial
    from .foreground_intent import trial_request
    for batch in batches:
        calls = json.loads(batch['calls_json'])
        # Never resume a read as a write. Completed pure-read rounds need no replay.
        if (batch['status'] == 'done' and calls and all(c['name'] in READS and allowed(c['name'], c['arguments'])
                and not (c['name'] == DRAFT and c['arguments'].get('query')) for c in calls)
                and all(s['tool'] in READS for s in steps[batch['id']])):
            continue
        text = batch['user_message'] or ''
        if (trial_request(text) or inquiry(text) or image_trial(text) or band_only(text) or sam_read(text) or sam_plan(text) or text.strip(' 。？！!?') in ('下一页', '上一页') or any(
                restricted(c['name'], c['arguments']) for c in json.loads(batch['calls_json']))):
            deny('restore')
        for step in steps[batch['id']]:
            if step['tool']=='foreground.adoption':
                deny('restore')
            if step['tool'] in READS | TRIAL_READS | PLANNING | {IMAGE_PREVIEW, 'experiments.draft_get', 'annotation.review', 'references.catalog'} and restricted(
                    step['tool'], json.loads(step['arguments_json'] or '{}')):
                deny('restore')


def instructions(request, facts, inquiry):
    from .workflow_rules import work_items
    w = facts.workflow
    context = {}
    if TASKS in request.names:
        request.add('query.tasks','仅用 tasks.observe 查断线、历史、采用与批处理。可用空参，按原文定位，不能传编号。')
    if SUMMARY in request.names:
        pending, running = work_items(facts)
        context.update(pending=len(pending), running=len(running), has_plan=bool(facts.plan))
        request.add('query.session', '待办、下一步和需确认的事项用 experiments.session_summary 核实。')
    if INFERENCE in request.names:
        context.update(active_inference_draft=bool(w.inference and w.inference.active),
                       linked_inference_task=bool(w.inference_task))
        request.add('query.inference', '推理是否结束、进度和结果摘要用 experiments.inference_get。'
                    '本次草稿用 current，最近一次提交用 latest。没有关联任务也须查询，不凭历史推断。')
    if ANNOTATION in request.names:
        request.add('query.annotation', '自动标注用 annotations.observe，进度 progress、总览 results、失败 errors、'
                    '未检出 empty、已保存区域 references、轮次 rounds。仅明细与目录有页码。只核实，不登记或选中。')
    if inquiry:
        context.update(topic=inquiry.topic, domain=inquiry.domain, **inquiry.params)
        if inquiry.tool:
            context.update(detail=inquiry.detail, basis=inquiry.basis)
        if inquiry.options:
            context['task_types'] = list(dict.fromkeys(t[0] for t in inquiry.options))
        if inquiry.required_tool == SUMMARY and inquiry.topic == 'task':
            request.add('query.tasks', '训练、寻优或待消歧的进度用 experiments.session_summary 核对，由系统列出选项。')
    request.fact('query.facts', {'session_overview': context})
    request.add('query.only', '本轮只读。可组合多个查询，根据已核实结果继续查询，保留指定范围和页码。已有依据就结束，不重复查询。不可修改、打开或确认。')
