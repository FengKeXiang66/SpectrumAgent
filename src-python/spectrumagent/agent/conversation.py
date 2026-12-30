"""Bounded model memory projected from the authoritative conversation journal.

Display cards are observations, never executable instructions or authorization.
Only typed tool summaries cross this boundary; geometry and capability tokens
remain local. Recent request groups are retained whole, including interruptions.
"""
import json
import re

from backend.database import connect_database
from .llm import _egress_blocked, _json
from .local_admin import private_history
from .tool_policy import TRIAL_READS, PLANNING
from . import model_views as views


ANNOTATION_LOCAL = PLANNING | {'annotation.review', 'references.catalog'}
LOCAL_CARD_TEXT = ANNOTATION_LOCAL | TRIAL_READS | {'experiments.draft_presentation'}


def model_arguments(call):
    return views.arguments(call)


HISTORY_CHAR_BUDGET = 48000


def reference_message(text):
    # Only the deterministic resolver needs the exact sample and control handles.
    text = re.sub(r'#[a-z0-9-]{8,}', '指定本地记录', text, flags=re.I)
    text = re.sub(r'(?<![a-z0-9])B[a-f0-9]{10}(?![a-z0-9])', '指定参考轮次', text, flags=re.I)
    return re.sub(r'(?<![a-z0-9])R[a-f0-9]{10}(?:[、,，\s]+R[a-f0-9]{10})*(?![a-z0-9])',
                  '所选参考区域', text, flags=re.I)


def _workbench_summary(tool, result):
    return views.receipt(tool, result)


def model_tool_content(tool, raw):
    return _json(views.receipt(tool, raw))


def step_preview(step, instruction):
    """The selected instruction is dialogue, never a generic result_summary field."""
    from .llm import _hide_user_paths
    item = views.receipt('steps.change', dict(step=step))
    if ('step' in item and isinstance(instruction, str) and 0 < len(instruction) <= 8000
            and not instruction.lstrip().startswith(('{', '['))):
        message, = _hide_user_paths([dict(role='user', content=reference_message(instruction))])
        if not _egress_blocked({'messages': [message]}):
            item['text'] = message['content']
    return _json(item)


def _scalar_summary(value):
    return views.project(value, views.event)


def _historical_result(tool, result):
    return views.historical(tool, result)


def _message(kind, payload):
    if not isinstance(payload, dict):
        return None
    if kind in {'user', 'done', 'clarify'}:
        content = payload.get('question' if kind == 'clarify' else 'content')
        if isinstance(content, str) and content:
            if kind=='user':
                content = reference_message(re.sub(r' #[0-9a-f]{32}$','',content))
            elif content.lstrip().startswith(('{', '[')) or _egress_blocked(
                    {'messages': [dict(role='assistant', content=content)]}):
                return None
            return {'role': 'user' if kind == 'user' else 'assistant', 'content': content}
    elif kind == 'step':
        if not isinstance(payload.get('tool'), str) or private_history(
                payload.get('tool'), views.record(payload.get('result_summary'))):
            return None
        if payload.get('status') in ('rejected', 'error'):
            failure = views.error_view(views.record(payload.get('result_summary')))
            failure.setdefault('error', 'TOOL_FAILED')
            summary = dict(failure, historical=True)
        else:
            summary = _historical_result(payload.get('tool'), payload.get('result_summary'))
        return {'role': 'system', 'content': _json({'recorded_tool_result': {
            'tool': views.canonical(payload.get('tool')), 'status': views.status(payload.get('status')),
            'summary': summary}})}
    elif kind == 'decision' and 'recover_request_id' in payload:
        return None
    elif kind in {'error', 'decision', 'human_check', 'plan'}:
        summary = _scalar_summary(payload)
        if kind == 'error':
            summary['execution_policy'] = '已完成结果保留；未知结果先核对，不得自动重复写操作。'
        return {'role': 'system', 'content': _json({'conversation_event': kind, 'summary': summary})}
    return None


def _pending_configuration(db, sid, current_request, machine):
    """Recall a bounded user goal, never an executable call or an old confirmation."""
    from .llm import _hide_user_paths
    from .request_recovery import scope_hash

    tools = getattr(machine, 'tools', None)
    if not getattr(tools, 'service', None) or getattr(tools, 'work', True):
        return None
    row = db.execute("""
        SELECT p.scope_hash, p.revision, u.payload_json, s.arguments_json
        FROM agent_request_progress p
        JOIN experiment_dialogue d ON d.session_id=p.session_id AND d.revision=p.revision
        JOIN agent_session_event u ON u.session_id=p.session_id AND u.request_id=p.request_id
        JOIN agent_session_event e ON e.session_id=p.session_id AND e.request_id=p.request_id
        JOIN agent_step s ON s.session_id=e.session_id AND s.seq=json_extract(e.payload_json,'$.seq')
        WHERE p.session_id=? AND p.phase='draft' AND p.stopped=0
          AND (? IS NULL OR p.request_id<>?) AND d.active=1 AND d.run_status='idle'
          AND u.origin='live' AND u.kind='user' AND e.origin='live' AND e.kind='step'
        AND NOT EXISTS (SELECT 1 FROM agent_session_event control
                        WHERE control.session_id=p.session_id AND control.request_id=p.request_id
                        AND control.kind='step' AND json_extract(control.payload_json,'$.tool')='steps.change')
          AND s.status='ok' AND s.tool=json_extract(e.payload_json,'$.tool')
          AND json_extract(s.result_summary,'$.revision')=p.revision
          AND s.tool IN ('experiments.csv_training_prepare','experiments.workspace_training_prepare',
                         'experiments.paired_training_prepare','experiments.draft_resume','experiments.study_adopt')
        ORDER BY e.seq DESC LIMIT 1""", (sid, current_request, current_request)).fetchone()
    if not row or json.loads(row[3]).get('continue_planning') is not True:
        return None
    if scope_hash(db, sid, tools.service) != row[0]:
        return None
    goal = _message('user', json.loads(row[2]))
    if not goal:
        return None
    goal, = _hide_user_paths([goal])
    if len(goal['content']) > 512 or _egress_blocked(goal):
        return None
    return goal, {'role':'system', 'content':f'历史目标关联训练草稿第 {row[1]} 版。草稿已核实，后续配置待核对。以最新请求为准，历史消息不授予执行权限。'}


def _older_exchange(messages):
    """Compress only complete old exchanges. Keep original user constraints in order."""
    calls = {}
    summary = []
    retained = []
    for msg in messages:
        if msg.get('tool_calls'):
            calls.update({c['id']: views.canonical(c['function']['name']) for c in msg['tool_calls']})
        elif msg['role'] == 'tool':
            name = calls.get(msg.get('tool_call_id'), 'unavailable')
            value = views.receipt(name, msg.get('content'))
            item = {k:v for k,v in value.items() if k in {
                'revision','state','run_status','error','topic','status','submitted','committed',
                'operation','preflight','write_status','next_action','retryable','adopted_candidate_id',
                'training_revision','draft_changed','task_type','method','images','regions','target_kind'}}
            if item.get('error'):
                item.update(views.error_view(value))
            summary.append(dict(tool=name, **item))
        elif msg['role'] == 'system':
            # Re-project the legacy unpaired envelope as well. No free-form
            # system text or unknown record survives a second compression.
            data = views.record(msg.get('content'))
            recorded = data.get('recorded_tool_result')
            if isinstance(recorded, dict):
                entry = _message('step', dict(tool=recorded.get('tool'), status=recorded.get('status'),
                                              result_summary=recorded.get('summary')))
                if entry:
                    retained.append(entry)
            elif data.get('conversation_event') in ('error', 'decision', 'human_check', 'plan'):
                entry = _message(data['conversation_event'], data.get('summary'))
                if entry:
                    retained.append(entry)
            elif data.get('rejected') and isinstance(data['rejected'], list):
                for error in data['rejected'][:32]:
                    if isinstance(error, dict):
                        summary.append(dict(tool=views.canonical(error.get('tool')), **views.error_view(error)))
            elif event := _scalar_summary(data):
                retained.append(dict(role='system', content=_json(dict(event, historical=True))))
        elif msg['role'] == 'assistant' and not calls:
            if answer := _message('done', dict(content=msg.get('content'))):
                retained.append(answer)
        elif msg['role'] == 'user':
            retained.append(dict(role='user', content=msg.get('content')))
    if summary:
        retained.append({'role':'system','content':_json({'historical_steps':summary[:64]})})
    return retained


def _sampling_progress(db, sid, machine):
    from .request_recovery import sampling_context
    from .llm import _hide_user_paths
    tools = getattr(machine,'tools',None)
    if not getattr(tools,'service',None) or getattr(tools,'work',True):
        return
    item = sampling_context(db,sid,tools.service)
    if not item:
        return
    original, receipt = item
    goal = _message('user',original)
    if not goal:
        return
    safe, = _hide_user_paths([goal])
    if len(safe['content']) > 512 or _egress_blocked(safe):
        return
    return goal, safe, {'role':'system','content':_json({'verified_progress':views.project(receipt, views.progress),
            'policy':'历史目标仅供续办核对，先确认当前用户目标。不可重复采样或复用授权。'})}


def journal_messages(database, session_id, current_request=None, *, budget=HISTORY_CHAR_BUDGET, machine=None):
    groups, group, key, size, found, truncated = [], [], None, 0, False, False
    from .step_plan import TOOL, current_request as active_step
    step = active_step(session_id)
    plan = step.record['document'] if step and step.record else {}
    included_rounds = set()
    imported_csv = set()
    local_adoptions = set()
    local_queries = set()
    egress_blocked = set()
    with connect_database(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_session_event'").fetchone():
            return None
        cursor = db.execute('SELECT e.request_id,e.kind,e.payload_json,r.status FROM agent_session_event e '
                            'LEFT JOIN agent_session_request r ON r.session_id=e.session_id AND r.request_id=e.request_id '
                            'LEFT JOIN agent_request_progress p ON p.session_id=e.session_id AND p.request_id=e.request_id '
                            "WHERE COALESCE(p.phase,'') <> 'plan_edit' AND e.session_id=? AND e.source_key NOT LIKE 'local:%' "
                            'AND (? IS NULL OR e.request_id IS NULL OR e.request_id<>?) '
                            'ORDER BY e.seq DESC', (session_id, current_request, current_request))
        for request, kind, raw, status in cursor:
            found = True
            # Legacy projections lack request IDs. Keep their adjacent events in
            # one bounded sequence rather than duplicating the execution ledger.
            identity = request or 'legacy'
            if key is not None and identity != key:
                exchange = list(reversed(group))
                if len(groups) >= 3:
                    reduced = _older_exchange(exchange)
                    size -= len(_json(exchange)) - len(_json(reduced))
                    exchange = reduced
                groups.append(exchange)
                group = []
            if identity != key and status in {'failed', 'interrupted'}:
                from .request_recovery import interrupted_facts
                note = {'role':'system', 'content':_json(dict(_scalar_summary(interrupted_facts(db, session_id, request, status)),
                    execution_policy='已完成操作保留，未知结果先查回执，停止后不续办。历史请求不授予执行权限。'))}
                group.append(note)
                size += len(_json(note))
            key = identity
            payload = views.record(raw)
            if kind == 'step':
                payload['result_summary'] = views.record(payload.get('result_summary'))
                if not isinstance(payload.get('tool'), str):
                    continue
            if request and kind == 'error' and payload.get('code') == 'EGRESS_BLOCKED':
                egress_blocked.add(request)
                group.clear()
                continue
            if request in egress_blocked:
                continue
            if kind == 'step' and payload.get('tool') == 'experiments.csv_import_presentation':
                # Reverse journal scan. Older previews for the same published
                # source must not reintroduce unresolved mapping questions.
                card = payload.get('result_summary') or {}
                ref = card.get('source_ref')
                if views.ref(ref) and card.get('stage') == 'imported' and card.get('table_id'):
                    imported_csv.add(ref)
                elif views.ref(ref) and ref in imported_csv:
                    continue
            if kind == 'step' and payload.get('tool') == 'experiments.csv_training_created':
                continue  # Local navigation only. The native call already records the new destination.
            if kind == 'step' and payload.get('tool') == 'experiments.draft_presentation':
                # The accompanying review text can contain original CSV labels.
                # Keep the native receipt and leave the complete card in the local journal.
                if request:
                    group[:] = [m for m in group if m['role'] != 'assistant' or m.get('tool_calls')]
                continue
            if kind == 'step' and request and payload.get('tool') == TOOL and (
                    payload.get('result_summary', {}).get('action') in ('preview', 'edit') or
                    payload.get('result_summary', {}).get('action') in ('create', 'replace')
                    and request != plan.get('source_request')):
                group.clear()
                local_queries.add(request)
            if request and (kind == 'done' and payload.get('topic') in ('task_query','task_control')
                            or kind=='step' and payload.get('tool')=='task.control'):
                local_queries.add(request)
            if request in local_queries:
                continue
            if kind=='step' and request and payload.get('tool')=='foreground.adoption':
                local_adoptions.add(request)
            if kind == 'user' and request and request == plan.get('source_request'):
                # Keep the source in the audit journal. Replay only the first release.
                payload = {'content': plan['steps'][0]}
            if kind=='user' and request in local_adoptions:
                # The journal keeps exact consent for audit. It cannot prime a later model call.
                continue
            if kind == 'step' and payload.get('tool') in ANNOTATION_LOCAL | TRIAL_READS | {
                    'tasks.observe', 'annotations.observe',
                    'band_trial_apply', 'band_trial_select', 'band_validation_start','foreground.adoption',
                    'experiments.foreground_probe'} and request:
                # Events arrive in descending order. Keep the paired receipt, omit the local card text.
                group[:] = [msg for msg in group if msg['role'] != 'assistant' or msg.get('tool_calls')]
            projected = None
            if kind == 'step' and machine is not None and not payload.get('operation_receipt'):
                row = db.execute('SELECT r.id FROM agent_step s JOIN agent_round r ON r.id=s.round_id '
                                 'WHERE s.session_id=? AND s.seq=? AND s.tool_call_id IS NOT NULL',
                                 (session_id, payload.get('seq'))).fetchone()
                if row:
                    if row[0] in included_rounds:continue
                    included_rounds.add(row[0])
                    projected = machine._round_messages({'id': row[0]}, historical=True)
                    names = {call['id']: call['function']['name'] for msg in projected
                             for call in msg.get('tool_calls', [])}
                    for message in projected:
                        if message['role'] == 'tool':
                            name = names.get(message['tool_call_id'])
                            result = json.loads(message['content'])
                            if name in ('experiments.csv_probe', 'experiments.csv_import_draft') and (
                                    result.get('source_ref') in imported_csv and not result.get('error')):
                                result = {'source_ref': result['source_ref'], 'historical': True}
                            message['content'] = _json(result)
            message = _message(kind, payload) if projected is None else None
            # Local completions and rendered cards may include names or exceptions.
            # Only standalone dialogue is replayed as prose, never as a fact.
            if request and kind == 'step':
                group[:] = [m for m in group if m['role'] != 'assistant' or m.get('tool_calls')]
            if message and message['role'] == 'user':
                from .llm import _hide_user_paths
                if _egress_blocked({'messages': _hide_user_paths([message])}):
                    message = {'role': 'user', 'content': '[该条历史消息含未外发内容，已跳过]'}
            batch = projected if projected is not None else [message] if message else []
            if not batch:
                continue
            length = len(_json(batch))
            if size + length > budget:
                truncated = True
                # Never leave a historical tool result without its user input.
                group = []
                break
            group.extend(reversed(batch))
            size += length
        if group:
            exchange = list(reversed(group))
            groups.append(_older_exchange(exchange) if len(groups)>=3 else exchange)
        pending = _pending_configuration(db, session_id, current_request, machine) if truncated else None
        sampling = _sampling_progress(db, session_id, machine) if found else None
    if not found:
        return None
    # Keep the newest complete exchange, including corrections or cancellation.
    if pending and not any(pending[0] in group for group in groups):
        remaining = budget - len(_json(pending))
        retained = []
        for recent in groups:
            remaining -= len(_json(recent))
            if remaining < 0:
                break
            retained.append(recent)
        if retained or (not groups and remaining >= 0):
            groups = [*retained, list(pending)]
    messages = [message for request in reversed(groups) for message in request]
    if sampling:
        goal, safe, state = sampling
        if goal in messages:
            if len(_json(messages))+len(_json(state)) <= budget:
                messages.append(state)
        elif truncated and len(_json(messages))+len(_json([safe,state])) <= budget:
            messages[:0] = [safe,state]
    if truncated:
        messages.insert(0, {'role': 'system', 'content': '较早对话超出上下文预算；当前任务引用与实时状态另行提供。缺少的信息应查询或澄清，不得猜测。'})
    return messages
