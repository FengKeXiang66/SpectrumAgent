"""Read-only evidence for one logical user turn, including resumed rounds."""
import json
import re

from backend.database import connect_database


def unsupported_reply(answer):
    """Output-only guard for unbacked receipts. Never choose or authorize a tool."""
    from .annotation_dialogue import CONFIRM
    from .automatic_dialogue import COMMANDS

    visible = ''.join(c for c in (answer or '') if c.isalnum())
    if any(key in visible for key in (*CONFIRM, *COMMANDS) if key.startswith('确认')):
        return True
    # A promise to act on a bare confirmation is not a server review.
    # Clarifying an ambiguous object or asking for a missing value is fine.
    if '请确认后我' in visible or '是否按此执行' in visible:
        return True
    # Preserve legacy authorization boundaries for labels, plans and formal
    # operations. Never infer draft/review state from the assistant's prose.
    action = visible.removeprefix('我').removeprefix('本轮')
    if not action.startswith('已'):
        return False
    action = action[1:].removeprefix('经').removeprefix('为你').removeprefix('帮你').removeprefix('成功')
    if action.startswith(('创建标签', '删除标签', '创建计划')):
        return True
    return any(action.startswith(verb + domain) for verb in ('提交', '启动', '完成')
               for domain in ('训练', '推理', '寻优'))


def artifacts(database, session_id, turn_id, state, *, last_status, batch_status):
    result = dict(run_status=None, preprocess_batch=None, last_status=last_status,
                  batch_prepare_status=batch_status)
    run_id = state.get('last_run_id')
    if not run_id and not turn_id:
        return result
    with connect_database(database) as db:
        db.execute('BEGIN')
        if run_id:
            run = db.execute('SELECT status FROM preprocess_run WHERE id=?', (run_id,)).fetchone()
            result['run_status'] = run[0] if run else None
        if turn_id:
            batch = db.execute("""SELECT s.result_summary FROM agent_step s
                JOIN agent_round r ON r.id=s.round_id AND r.session_id=s.session_id
                WHERE s.session_id=? AND COALESCE(r.turn_id,r.id)=? AND s.status='ok'
                AND s.tool IN ('preprocess.run_batch','preprocess.draft_execute','workspace.preprocess')
                ORDER BY s.rowid DESC LIMIT 1""",(session_id,turn_id)).fetchone()
            result['preprocess_batch'] = json.loads(batch[0]) if batch else None
    return result


def draft_parameter_stall(store, session_id, turn_id, step, result):
    """Changing a revision or prose is not progress on missing parameters."""
    if step['tool']!='preprocess.draft_update' or result.get('validation_valid') is not False:
        return None
    signature={k:v for k,v in result.items() if re.fullmatch(r'step_\d+_.+',k)}
    for round_ in store.turn_rounds(session_id,turn_id):
        for old in store.steps(session_id,round_['id']):
            if old['id']==step['id'] or old['tool']!=step['tool'] or old['status']!='ok':continue
            previous=json.loads(old['result_summary'])
            if (previous.get('draft_id')==result.get('draft_id') and previous.get('validation_valid') is False
                    and {k:v for k,v in previous.items() if re.fullmatch(r'step_\d+_.+',k)}==signature):
                fields=[str(v) for k,v in result.items() if re.fullmatch(r'validation_\d+_field',k)]
                return ('草稿及已确认参数已保留，但实际步骤参数尚未补齐：'+ '、'.join(fields)+
                        '。重复更新已停止；请给出这些字段的值，或确认上一条明确提出的具体参数后继续。')
    return None
