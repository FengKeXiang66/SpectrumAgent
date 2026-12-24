"""Bounded model memory projected from the authoritative conversation journal.

Display cards are observations, never executable instructions or authorization.
Only scalar tool summaries cross this boundary; geometry and capability tokens
remain local. Recent request groups are retained whole, including interruptions.
"""
import json
import re

from backend.database import connect_database
from .llm import _egress_blocked, _json
from .local_admin import private_history
from .tool_policy import TRIAL_READS, PLANNING


ANNOTATION_LOCAL = PLANNING | {'annotation.review', 'references.catalog'}


def model_arguments(call):
    args = call['arguments']
    if call['name'] == 'annotations.observe':
        return {k:v for k,v in args.items() if k != 'category'}
    if call['name'] == 'experiments.draft_get' and args.get('query'):
        return {'query': {k:v for k,v in args['query'].items() if k != 'plan_ref'}}
    if call['name'] in ('preprocess.preview', 'experiments.inference_foreground_preview'):
        return {k:v for k,v in args.items() if k in ('mode','source','plan','show','prefix','view_step')}
    if call['name'] not in ANNOTATION_LOCAL:
        return args
    return {k: v for k, v in args.items() if k in {
        'action', 'mode', 'operation', 'scope', 'source', 'method', 'use_reference', 'single',
        'minimum', 'radius', 'density', 'sam_trial_letter', 'page', 'status', 'grouping', 'purpose', 'edge_mode'}}


HISTORY_CHAR_BUDGET = 48000


def reference_message(text):
    # Only the deterministic resolver needs the exact sample and control handles.
    text = re.sub(r'#[a-z0-9-]{8,}', '指定本地记录', text, flags=re.I)
    text = re.sub(r'(?<![a-z0-9])B[a-f0-9]{10}(?![a-z0-9])', '指定参考轮次', text, flags=re.I)
    return re.sub(r'(?<![a-z0-9])R[a-f0-9]{10}(?:[、,，\s]+R[a-f0-9]{10})*(?![a-z0-9])',
                  '所选参考区域', text, flags=re.I)


_SAMPLE_STATUS = {'need_annotation': '待保存标注', 'need_preprocess': '已标注，可配置训练',
                  'ready': '已标注，有当前有效配方结果'}


def _workbench_summary(tool, result):
    """Project both live and legacy receipts without rewriting the local approval evidence."""
    if tool in ('tasks.observe','annotations.observe') or 'task_window' in result:
        return {k:v for k,v in result.items() if k in {
            'topic','detail','query_domain','page','pages','conclusion','choices','status','total',
            'ready','failed','empty','completed','running','error'} and type(v) in (str,int,bool)}
    if tool in ('experiments.draft_get','experiments.inference_get'):
        # Local plan text can include sample names, sources and review references.
        return {k:v for k,v in result.items() if k in {
            'revision','run_status','state','active','ready','fields_complete','can_run','task_type',
            'target','status','error','outcome','topic','current_model','field','issue_code',
            'minimum','maximum','increment','value_type','required','clearable','current','default','choices'}}
    if tool == 'workspace.current':
        return {k:v for k,v in result.items() if k in {'sample_count','annotated_count','truncated',
            'next_offset','offset','current_recipe_result_count','requires_recipe_before_training','error'}}
    if tool in ANNOTATION_LOCAL:
        return {k: v for k, v in result.items() if k in {
            'stage', 'kind', 'total', 'affected', 'target_count', 'purification', 'skipped', 'ready',
            'failed', 'empty', 'error', 'issue_field', 'issue_code', 'outcome', 'recovered'}}
    if tool in ('band_trial_apply', 'band_trial_select'):
        return {k: v for k, v in result.items() if k in ('letter', 'revision', 'added', 'before', 'stage', 'evidence')}
    if tool in ('annotations.band_validation', 'band_validation_start'):
        return {k: v for k, v in result.items() if k in {
            'stage', 'schemes', 'scope', 'total', 'included', 'issue_field', 'issue_code', 'comparison',
            'grouping', 'protocol', 'objective', 'group_count'}}
    if tool == 'annotations.band_eligibility':
        return {k: v for k, v in result.items() if k in {
            'scheme', 'scope', 'total', 'page', 'pages', 'eligible', 'missing', 'excluded', 'issue_code', 'issue_field'}}
    if tool in TRIAL_READS:
        return {k: v for k, v in result.items() if k not in {'foreground_group', 'preprocess_group', 'sam_group', 'band_group', 'local_answer', 'channels'}}
    if tool == 'annotations.observe' or result.get('query_binding') or 'local_answer' in result:
        from .execution import public_summary
        result = public_summary(result)
    if tool == 'experiments.session_summary':
        return {key: value for key, value in result.items() if key != 'latest_study_id'}
    if tool == 'experiments.workspace_split_preview':
        return {k: v for k, v in result.items()
                if k not in {'split_preview_id', 'split_binding', 'continuation_binding', 'split_details_json', 'expires_at'}
                and not (k == 'issue' and v == result.get('problem_1'))}
    if tool == 'preprocess.recipes':
        summary = {}
        for key, value in result.items():
            if key.endswith('_is_default'):
                if value:
                    summary.setdefault(key.removesuffix('_is_default') + '_source', '系统内置')
            elif key not in {'ai_operators', 'sg_parameter_rules', 'sg_data_conditions', 'baseline'} and not (
                    key.startswith('recipe_') and key.endswith(('_code', '_version_id', '_version_no', '_version'))):
                summary[key] = value
        return summary
    if tool == 'workspace.current':
        result = {k: v for k, v in result.items() if not k.startswith('recipe_')
                  and not (k.endswith('_run_id') and not v)}
        prefix, suffix = 'sample_', '_status'
    elif tool == 'datasets.list':
        prefix, suffix = 'dataset_', '_workflow_status'
    else:
        return result
    return {k: _SAMPLE_STATUS.get(v, v) if k.startswith(prefix) and k.endswith(suffix) else v
            for k, v in result.items()}


def model_tool_content(tool, raw):
    if tool in ('tasks.observe','annotations.observe','experiments.draft_get','experiments.inference_get') or 'task_window' in raw:
        return _json(_workbench_summary(tool, json.loads(raw)))
    if tool in TRIAL_READS:
        return _json(_workbench_summary(tool, json.loads(raw)))
    if 'partial_confirmation_token' in raw or 'query_binding' in raw or 'local_answer' in raw:
        from .execution import public_summary
        raw = _json(public_summary(json.loads(raw)))
    if tool == 'experiments.workspace_split' and 'spatial_id' in raw:
        return _json({k:v for k,v in json.loads(raw).items() if k not in ('spatial_id', 'spatial_json')})
    if tool == 'experiments.study_prepare':
        return _json({key:value for key,value in json.loads(raw).items()
                      if key in ('training_revision','task_type','study_overview','study_fold_note','error')})
    if tool not in ANNOTATION_LOCAL and tool not in {'workspace.current', 'datasets.list', 'preprocess.recipes', 'experiments.workspace_split_preview',
                    'experiments.session_summary'}:
        return raw
    return _json(_workbench_summary(tool, json.loads(raw)))


def _scalar_summary(value):
    if value.get('selection_ref'):
        # Old pages must not accumulate into a second member catalogue.
        value = {k:v for k,v in value.items() if k in {
            'selection_ref','scope','description','choice','ambiguous','total_count',
            'page','page_count','page_size','has_more','empty','expires_at'}}
    return {key: item for key, item in value.items()
            if (item is None or type(item) in (str, int, float, bool))
            and key not in {'apply_ref', 'apply_refs', 'preprocess_group', 'sam_group', 'band_group', 'review_ref', 'receipt_ref', 'control_ref', 'preview_token', 'draft_images', 'draft_summary', 'path', 'filename',
                            'partial_confirmation_token', 'review_token', 'draft_review_token', 'operation_ref',
                            'draft_token', 'expected_sha256', 'geometry', 'spectra', 'study_preview_id','probe_id','foreground_group',
                            'retained_study_preview_id', 'inference_card_json', 'restart_token'}
            and not _egress_blocked({key: item})}


def _message(kind, payload):
    if kind in {'user', 'done', 'clarify'}:
        content = payload.get('question' if kind == 'clarify' else 'content')
        if isinstance(content, str) and content:
            if kind=='user':
                content = reference_message(re.sub(r' #[0-9a-f]{32}$','',content))
            return {'role': 'user' if kind == 'user' else 'assistant', 'content': content}
    elif kind == 'step':
        if private_history(payload.get('tool'), payload.get('result_summary') or {}):
            return None
        return {'role': 'system', 'content': _json({'recorded_tool_result': {
            'tool': payload.get('tool'), 'status': payload.get('status'),
            'summary': _scalar_summary(_workbench_summary(payload.get('tool'), payload.get('result_summary') or {}))}})}
    elif kind == 'decision' and 'recover_request_id' in payload:
        return None
    elif kind in {'error', 'decision', 'human_check', 'plan'}:
        summary = _scalar_summary(payload)
        if kind == 'error':
            summary['execution_policy'] = '已完成结果保留；未知结果先核对，不得自动重复写操作。'
        return {'role': 'system', 'content': _json({'conversation_event': kind, 'summary': summary})}
    return None


def journal_messages(database, session_id, current_request=None, *, budget=HISTORY_CHAR_BUDGET, machine=None):
    groups, group, key, size, found, truncated = [], [], None, 0, False, False
    included_rounds = set()
    local_adoptions = set()
    local_queries = set()
    with connect_database(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_session_event'").fetchone():
            return None
        cursor = db.execute('SELECT e.request_id,e.kind,e.payload_json,r.status FROM agent_session_event e '
                            'LEFT JOIN agent_session_request r ON r.session_id=e.session_id AND r.request_id=e.request_id '
                            "WHERE e.session_id=? AND e.source_key NOT LIKE 'local:%' "
                            'AND (? IS NULL OR e.request_id IS NULL OR e.request_id<>?) '
                            'ORDER BY e.seq DESC', (session_id, current_request, current_request))
        for request, kind, raw, status in cursor:
            found = True
            # Legacy projections lack request IDs. Keep their adjacent events in
            # one bounded sequence rather than duplicating the execution ledger.
            identity = request or 'legacy'
            if key is not None and identity != key:
                groups.append(list(reversed(group)))
                group = []
            if identity != key and status in {'failed', 'interrupted'}:
                note = {'role': 'system', 'content': _json({'prior_request_status': status,
                    'execution_policy': '该请求未完整结束；已完成操作保留，未知结果须先查询，不得自动重复写操作。'})}
                group.append(note)
                size += len(_json(note))
            key = identity
            payload = json.loads(raw)
            if request and (kind == 'done' and payload.get('topic') in ('task_query','task_control')
                            or kind=='step' and payload.get('tool')=='task.control'):
                local_queries.add(request)
            if request in local_queries:
                continue
            if kind=='step' and request and payload.get('tool')=='foreground.adoption':
                local_adoptions.add(request)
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
                    projected = machine._round_messages({'id': row[0]})
                    for message in projected:
                        if message['role'] == 'tool':
                            message['content'] = _json(_scalar_summary(json.loads(message['content'])))
            message = _message(kind, payload) if projected is None else None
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
            groups.append(list(reversed(group)))
    if not found:
        return None
    messages = [message for request in reversed(groups) for message in request]
    if truncated:
        messages.insert(0, {'role': 'system', 'content': '较早对话超出上下文预算；当前任务引用与实时状态另行提供。缺少的信息应查询或澄清，不得猜测。'})
    return messages
