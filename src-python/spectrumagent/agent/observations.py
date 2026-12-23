"""Turn-scoped business reads. A generic READ effect is not a purity guarantee."""
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from backend.database import connect_database
from spectrumagent.data import DataError
from . import route_trace
from .tool_policy import Effect

SUMMARY = 'experiments.session_summary'
INFERENCE = 'experiments.inference_get'
ANNOTATION = 'annotations.observe'
READS = frozenset((SUMMARY, INFERENCE, ANNOTATION))
PAGED = {'errors', 'empty', 'references', 'rounds'}
AUTOMATIC = {'progress', 'results', 'errors', 'empty'}
DOMAINS = {'training': '训练', 'study': '寻优', 'inference': '推理', 'annotation': '自动标注'}
LIMIT = '本轮只核对一项查询，整组未执行。请将其他操作分开提出。'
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
        row = db.execute("""WITH last AS (
                SELECT seq,assistant_content,status FROM agent_round WHERE session_id=?
                ORDER BY seq DESC LIMIT 1)
            SELECT s.tool,s.arguments_json,s.result_summary,s.result_digest,s.created_at
            FROM last JOIN agent_round r ON r.seq=last.seq-CASE WHEN last.assistant_content=? THEN 1 ELSE 0 END
            JOIN agent_step s ON s.round_id=r.id AND s.session_id=r.session_id
            WHERE r.session_id=? AND r.status='done' AND last.status='done'
            AND r.assistant_content IS NOT NULL AND s.status='ok' ORDER BY s.seq DESC LIMIT 1""",
            (machine.session_id, PAGE_CHOICE, machine.session_id)).fetchone()
    if not row or row[0] not in READS:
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
                'page_binding', 'page', 'pages')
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

    @property
    def required_tool(self):
        if self.topic in ('session', 'task'):
            return SUMMARY
        if self.topic in ('current', 'latest'):
            return INFERENCE
        return ANNOTATION

    def validate(self, name, arguments, content=''):
        if name != self.required_tool:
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
        return self.required_tool, {} if self.required_tool == SUMMARY else {'query': self.topic}


def _tasks(facts, names):
    from .workflow_rules import work_items
    w = facts.workflow
    _, running = work_items(facts)
    live = {(t.domain, t.reference) for t in running}
    current = []
    for t in w.tasks:
        if t.domain not in DOMAINS or (INFERENCE if t.domain == 'inference' else SUMMARY) not in names:
            continue
        if ((t.domain, t.reference) in live or t in (w.training_task, w.inference_task)
                or t.domain == 'study' and w.training and t.revision == w.training.revision):
            current.append((t.domain, t.reference, t.status, t.cancel_requested))
    if SUMMARY in names:
        current.extend(('training', t.reference, t.status, t.cancel_requested)
                       for t in facts.operations if t.domain == 'classification')
        live.update(('training', t.reference) for t in running if t.domain == 'classification')
    if ANNOTATION in names and facts.annotation:
        a = facts.annotation
        current.append(('annotation', a['job_ref'], a['status'], a['status'] == 'canceling'))
    active = [t for t in current if t[:2] in live]
    return current, active or current


def resolve(machine, inquiry, facts, names):
    """Bind before the first model request. No raw task references leave the server."""
    if inquiry.blocked or inquiry.topic == 'session':
        return inquiry
    tools = machine.tools
    w = facts.workflow
    current, choices = _tasks(facts, names)
    domain, topic = inquiry.domain, inquiry.topic
    prior = inquiry.previous
    if prior.get('expired'):
        return replace(inquiry, blocked=CHANGED)
    if topic == 'errors' and inquiry.generic and not prior and (
            len(choices) != 1 or choices[0][0] != 'annotation'):
        topic = 'task'
    if topic == 'task' and not domain and len(choices) == 1:
        domain = choices[0][0]
    if topic == 'task' and domain:
        if domain == 'annotation':
            topic = 'progress'
        elif domain == 'inference':
            topic = 'current' if prior.get('query') == 'current' else 'latest'
    if topic in AUTOMATIC:
        domain = 'annotation'
    if topic in ('current', 'latest'):
        domain = 'inference'
    scope = [w.project_id, w.session_id, tools.service.boot_id, tools.annotation_epoch, tools.binding]
    if tools.work or topic == 'rounds':
        with connect_database(machine.store.database) as db:
            if tools.work:
                scope.append(db.execute("""SELECT ordinal,cube_id,content_hash FROM agent_session_member
                    WHERE session_id=? ORDER BY ordinal""", (w.session_id,)).fetchall())
            if topic == 'rounds':
                from .annotation_observation import selection_context
                scope.append(selection_context(db, w.session_id))

    def binding(rows):
        return digest([scope, sorted(t[:2] for t in rows)])

    selected = choices if topic == 'task' else []
    if domain:
        selected = [t for t in current if t[0] == domain]
    if domain and len(selected) > 1 and (inquiry.generic or topic == 'task'):
        return replace(inquiry, blocked='当前有多个同类任务，请先在原任务卡核对目标。')
    if prior and prior.get('query_binding') != binding(current if prior.get('choices') else selected):
        return replace(inquiry, blocked=CHANGED)
    if prior.get('choices') and domain not in prior['choices'].split(','):
        return replace(inquiry, blocked=CHANGED)
    if not domain and topic == 'task' and tools.work:
        return replace(inquiry, blocked='当前绑定版本内没有可核实的自动标注任务。')
    if domain == 'inference' and inquiry.generic and INFERENCE in names:
        pointer = tools.experiment_dialogue.inference.run_target(w.session_id, topic)
        if pointer[2] != (selected[0][1] if selected else None):
            return replace(inquiry, blocked=CHANGED)
    if inquiry.generic and not prior and inquiry.origin == 'task' and domain and choices != selected:
        return replace(inquiry, blocked=CHANGED)
    return replace(inquiry, domain=domain, topic=topic, options=tuple(selected),
                   target=binding(current if not domain and topic == 'task' else selected))


def verify(machine, inquiry):
    from .session_facts import machine_facts
    if inquiry.required_tool == ANNOTATION:
        machine.tools.service.require_active(machine.session_id, machine.tools.annotation_epoch)
    names = {t['function']['name'] for t in machine.tools.snapshot()}
    fresh = resolve(machine, inquiry, machine_facts(machine), names)
    if (fresh.blocked or fresh.target != inquiry.target or fresh.topic != inquiry.topic
            or fresh.domain != inquiry.domain or inquiry.required_tool not in names
            or machine.tools.service.scope(machine.session_id) != machine.tools.binding):
        raise DataError('SESSION_REFERENCE_INVALID', CHANGED)
    return fresh


def task_receipt(machine, inquiry, result):
    """Only for a domain-bound task question, never substitute a to-do list."""
    fresh = verify(machine, inquiry)
    if fresh.topic != 'task':
        if result.get('target') not in ('submitted', 'focus', 'history') or len(fresh.options) != 1:
            return result
        return dict(result, query_binding=fresh.target, query_domain=fresh.domain)
    rows = fresh.options
    if not rows:
        return dict(topic='task', conclusion='absent', local_answer='本会话没有可核实的已提交任务。')
    if len(rows) > 1:
        domains = list(dict.fromkeys(t[0] for t in rows))
        return dict(topic='task', conclusion='ambiguous', query_binding=fresh.target,
                    choices=','.join(domains), local_answer='要查看哪项任务的进度？' +
                    '、'.join(DOMAINS[d] for d in domains) + '。请回复任务类型。')
    domain, _, status, cancel = rows[0]
    labels = dict(queued='排队中', running='正在运行', succeeded='已完成', completed='已完成',
                  interrupted='已中断', failed='失败', cancelled='已取消', canceled='已取消')
    state = '已请求取消，等待任务停止' if cancel else labels.get(status, '状态待核对')
    return dict(topic='task', conclusion='cancel_requested' if cancel else status,
                query_binding=fresh.target, query_domain=domain, local_answer=f'{DOMAINS[domain]}任务{state}。')


def is_read(name, arguments):
    if name in (SUMMARY, ANNOTATION):
        return True
    if name != INFERENCE:
        return False
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return True
    # Invalid attempts also narrow the next request, including before schema validation.
    return arguments not in ({}, {'query': 'draft'})


def can_correct(inquiry, rejected):
    """Only a missing field can be repaired without changing an annotation query."""
    if len(rejected) != 1:
        return False
    name, _, error, _ = rejected[0]
    if name != ANNOTATION:
        return True
    fields = error.payload.context.get('fields') or []
    return bool(inquiry and inquiry.required_tool == name and fields
                and all(item.get('rule') == 'missing' for item in fields))


def allowed(name, args):
    if name == ANNOTATION:
        from .tools.annotation_observe import AnnotationObserve
        try:
            AnnotationObserve.model_validate(args)
        except ValueError:
            return False
        return True
    return (name == SUMMARY and args == {} or
            name == INFERENCE and args in ({'query': 'current'}, {'query': 'latest'}))


def check_group(calls, effective, effects):
    if not any(is_read(c['name'], c['arguments']) for c in calls):
        return
    if len(calls) != 1:
        deny('mixed')
    for call, args, effect in zip(calls, effective, effects, strict=True):
        if (not allowed(call['name'], call['arguments']) or args != call['arguments']
                or effect is not Effect.READ):
            deny('mixed')


def deny(reason):
    route_trace.observation('denied', reason=reason)
    raise DataError('OPERATION_NOT_AUTHORIZED', LIMIT)


def check_resume(batches, steps):
    """Pure reads never require approval. A legacy pause cannot give one write access."""
    from .router import inquiry
    from .experiment_arguments import IMAGE_PREVIEW

    def restricted(name, args):
        return (is_read(name, args) or name in (IMAGE_PREVIEW, 'references.catalog')
                or name == 'automatic.task' and args.get('action') in AUTOMATIC
                or name == 'experiments.draft_get' and 'query' in args)

    for batch in batches:
        text = batch['user_message'] or ''
        if (inquiry(text) or text.strip(' 。？！!?') in ('下一页', '上一页') or any(
                restricted(c['name'], c['arguments']) for c in json.loads(batch['calls_json']))):
            deny('restore')
        for step in steps[batch['id']]:
            if step['tool'] in READS | {IMAGE_PREVIEW, 'experiments.draft_get', 'automatic.task', 'references.catalog'} and restricted(
                    step['tool'], json.loads(step['arguments_json'] or '{}')):
                deny('restore')


def instructions(request, facts, inquiry):
    from .workflow_rules import work_items
    w = facts.workflow
    context = {}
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
        if inquiry.options:
            context['task_types'] = list(dict.fromkeys(t[0] for t in inquiry.options))
        if inquiry.topic == 'task':
            request.add('query.tasks', '训练、寻优或待消歧的进度用 experiments.session_summary 核对，由系统列出选项。')
    request.fact('query.facts', {'session_overview': context})
    request.add('query.only', '本轮只读，按问题单独选择一次对应查询，服务端按核验回执回答。不能修改、打开或确认。')
