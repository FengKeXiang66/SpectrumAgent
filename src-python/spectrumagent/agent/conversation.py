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
LOCAL_CARD_TEXT = ANNOTATION_LOCAL | TRIAL_READS | {'experiments.draft_presentation'}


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
        summary = {k:v for k,v in result.items() if k in {
            'topic','detail','query_domain','page','pages','conclusion','choices','status','total',
            'ready','failed','empty','completed','running','error'} and type(v) in (str,int,bool)}
        if tool == 'annotations.observe':
            if summary.get('detail') not in ('progress', 'errors', 'results', 'empty', 'references', 'rounds', 'stop'):
                summary.pop('detail', None)
            if type(result.get('auto_complex_count')) is int and 0 < result['auto_complex_count'] <= 1000:
                summary.update(auto_complex_count=result['auto_complex_count'], issue_code='AUTO_COMPLEX',
                               reason='连通域过多或轮廓过碎，调整参数仅预览失败图片，启动仍需确认。')
            counts = {k:v for k,v in result.items() if k in {'saved','dirty','review','unverified'}
                      and type(v) is int and v >= 0}
            if counts:
                summary.update(counts, saved_basis='本批已有正式版本的图片数，含以往保存。可用性由采样或建稿工具核实。')
        return summary
    if tool in ('experiments.draft_get','experiments.inference_get'):
        # Local plan text can include sample names, sources and review references.
        summary = {k:v for k,v in result.items() if k in {
            'revision','run_status','state','active','ready','fields_complete','can_run','task_type',
            'operation','committed','draft_changed','turn_draft_changed','object_ref','preflight',
            'partition', 'test_usage', 'evaluation_scope',
            'target','status','error','outcome','topic','current_model','field','issue_code',
            'minimum','maximum','increment','value_type','required','clearable','current','default','choices'}}
        if tool == 'experiments.draft_get' and summary.get('state') == 'absent':
            from .experiment_context import EMPTY_PLAN
            summary['plan_summary'] = EMPTY_PLAN
        if (tool == 'experiments.inference_get' and summary.get('fields_complete')
                and summary.get('can_run') is False and summary.get('ready') is False):
            summary['verification'] = '字段齐全，但尚未通过可执行性核验。请先核对模型与输入，不可请求确认执行。'
        return summary
    if tool == 'workspace.current':
        summary = {k:v for k,v in result.items() if k in {'sample_count','annotated_count','truncated',
            'next_offset','offset','current_recipe_result_count','requires_recipe_before_training','error'}}
        # Project only known status codes, never sample names, IDs, recipe contents
        # or arbitrary historical text that happens to use the same field names.
        for key, value in result.items():
            if (re.fullmatch(r'sample_[1-9][0-9]{0,2}_status', key)
                    and isinstance(value, str) and value in _SAMPLE_STATUS):
                summary[key] = _SAMPLE_STATUS[value]
        if 'training_entry' in result:
            summary['training_entry'] = ('建稿时核验标注和前景类别，回归需关联连续目标'
                                         if summary.get('annotated_count') else '当前没有已确认标注的工作台样品')
        return summary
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
    if tool == 'datasets.list':
        prefix, suffix = 'dataset_', '_workflow_status'
    else:
        return result
    return {k: _SAMPLE_STATUS.get(v, v) if k.startswith(prefix) and k.endswith(suffix) else v
            for k, v in result.items()}


def model_tool_content(tool, raw):
    if tool == 'experiments.data_profile':
        from .profile_view import profile_view
        return _json(profile_view(raw))
    if tool == 'experiments.inference_inspect' and 'csv_columns_json' in raw:
        result = json.loads(raw)
        columns = json.loads(result.get('csv_columns_json') or '[]')
        # Internal numbered project-table features are recoverable from the
        # table id. Keep real external headers for explicit column mapping.
        if len(columns) > 16 and all(name == f'f{i:06d}' for i, name in enumerate(columns, 1)):
            result.pop('csv_columns_json')
            return _json(dict(result, csv_column_count=len(columns), first_column=columns[0], last_column=columns[-1]))
    if tool.startswith('experiments.') and 'draft_changed' in raw:
        result = json.loads(raw)
        if 'draft_changed' in result and 'split_counts' in result:
            # Keep the presentation notes local, including on journal replay.
            return _json({k:v for k,v in result.items() if k not in ('draft_advice', 'draft_notes', 'draft_notice')})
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
            and key not in {'apply_ref', 'apply_refs', 'preprocess_group', 'sam_group', 'band_group', 'review_ref', 'receipt_ref', 'control_ref', 'preview_token', 'draft_images', 'draft_image_roles', 'draft_summary', 'draft_plan', 'path', 'filename',
                            'partial_confirmation_token', 'review_token', 'draft_review_token', 'operation_ref',
                            'draft_token', 'expected_sha256', 'geometry', 'spectra', 'study_preview_id','probe_id','foreground_group',
                            'retained_study_preview_id', 'inference_card_json', 'restart_token'}
            and not _egress_blocked({key: item})}


def _historical_result(tool, result):
    """A previous tool call is evidence of a lookup, not of today's saved masks."""
    if tool in ('experiments.data_profile', 'experiments.data_profile_presentation'):
        from .profile_view import profile_view
        return dict(profile_view(result), historical=True)
    if tool == 'experiment.edit_review':
        return {'historical': True, 'proposed': True, 'revision': result.get('revision')}
    if tool.startswith('experiments.') and (result.get('operation') in ('read', 'write', 'preflight')
                                           or 'draft_changed' in result and 'split_counts' in result):
        keys = ('operation', 'object_ref', 'committed', 'previous_revision', 'revision', 'draft_changed',
                'changed_fields', 'write_status', 'error', 'unapplied_notes')
        return dict(_scalar_summary({k: result[k] for k in keys if k in result}), historical=True)
    if tool == 'workspace.current' and 'error' not in result:
        # Saving through the canvas changes annotation state without a chat event.
        return {'historical': True, 'refresh': 'workspace.current'}
    if tool == 'experiments.history_list' and 'count' in result:
        # Page order and identity only. Scores and availability need a fresh archive read.
        keep = ('_experiment_id', '_name', '_task_type', '_source_table_id', '_evaluation_scope')
        return _scalar_summary(dict(historical=True, refresh=tool, **{
            k: v for k, v in result.items() if k in ('offset', 'total', 'count') or k.endswith(keep)}))
    if tool == 'experiments.tables_list' and 'tables_json' in result:
        # Membership changes independently of the conversation. Keep identity
        # and order for follow-up references, never replay full metadata.
        try:
            items = json.loads(result['tables_json'])
        except (TypeError, ValueError):
            return {'historical': True, 'refresh': tool}
        if not isinstance(items,list) or not all(isinstance(t,dict) for t in items):
            return {'historical': True, 'refresh': tool}
        result = {'historical': True, 'refresh':tool, 'count':len(items),
                  'checked_model_id':result.get('checked_model_id'),
                  'tables_json':_json([{k:t[k] for k in ('table_id','name','target_kind','spectrum_rows','distinct_sample_ids','source_count') if k in t}
                                       for t in items[:32]]), 'truncated':len(items)>32}
    if tool == 'experiments.explain_result':
        result = {k:v for k,v in result.items() if k in ('archived_experiment_id','topic','error','experiment_id')}
        result.update(historical=True, refresh=tool)
    if tool == 'datasets.list':
        result = {k:v for k,v in result.items() if not k.endswith('_workflow_status')}
    if tool == 'annotations.observe':
        result = {k:v for k,v in result.items() if k not in {'saved','saved_basis','dirty','review','unverified'}}
        result['historical'] = True
    return _scalar_summary(result)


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
            'summary': _historical_result(payload.get('tool'), _workbench_summary(payload.get('tool'), payload.get('result_summary') or {}))}})}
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
            calls.update({c['id']: c['function']['name'] for c in msg['tool_calls']})
        elif msg['role'] == 'tool':
            try:
                value = json.loads(msg['content'])
            except (TypeError, ValueError):
                return messages
            if not isinstance(value, dict) or msg.get('tool_call_id') not in calls:
                return messages
            item = {k:v for k,v in value.items() if k in {
                'revision','state','run_status','error','topic','status','historical','refresh',
                'archived_experiment_id','adopted_candidate_id','adopted_study_id','training_revision',
                'table_id','test_table_id','checked_model_id','experiment_id','draft_changed','task_type','method','images','regions','target_kind'}}
            summary.append(dict(tool=calls[msg['tool_call_id']], **item))
        elif msg['role'] == 'assistant' and calls:
            continue
        else:
            retained.append(msg)
    if summary:
        retained.append({'role':'system','content':_json({'historical_steps':summary})})
    return retained if len(_json(retained)) < len(_json(messages)) else messages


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
    return goal, safe, {'role':'system','content':_json({'verified_progress':receipt,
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
                note = {'role':'system', 'content':_json(interrupted_facts(db, session_id, request, status))}
                group.append(note)
                size += len(_json(note))
            key = identity
            payload = json.loads(raw)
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
                if ref and card.get('stage') == 'imported' and card.get('table_id'):
                    imported_csv.add(ref)
                elif ref in imported_csv:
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
                    projected = machine._round_messages({'id': row[0]})
                    names = {call['id']: call['function']['name'] for msg in projected
                             for call in msg.get('tool_calls', [])}
                    for message in projected:
                        if message['role'] == 'tool':
                            name = names.get(message['tool_call_id'])
                            result = json.loads(message['content'])
                            if name in ('experiments.csv_probe', 'experiments.csv_import_draft') and (
                                    result.get('source_ref') in imported_csv and not result.get('error')):
                                result = {'source_ref': result['source_ref'], 'historical': True}
                            message['content'] = _json(_historical_result(name, result))
            message = _message(kind, payload) if projected is None else None
            if message and message['role'] == 'user':
                from .llm import _hide_user_paths
                if _egress_blocked(_hide_user_paths([message])[0]):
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
