"""Read-only, token-free projections of the same state used by the sidebar."""
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.experiments.session_state import snapshot
from .llm import _json


def workflow_state(dialogue, owner):
    with connect_database(dialogue.database) as db:
        project_id = projects.current(db)
    return snapshot(dialogue.database, owner, project_id=project_id)


def draft_status(draft):
    if not draft:
        return 'absent'
    if draft['run_status'] != 'idle':
        return draft['run_status']
    if not draft['active']:
        return 'closed'
    return 'awaiting_confirmation' if draft['ready'] else 'editing'


def session_summary(dialogue, owner):
    state = workflow_state(dialogue, owner)
    pending, running = [], []
    summary = {}
    for key, label in (('training_draft', '训练'), ('inference', '推理')):
        draft = state[key]
        status = draft_status(draft)
        summary[key + '_state'] = status
        if not draft:
            continue
        summary[key + '_revision'] = draft['revision']
        if status in ('queued', 'running'):
            running.append(label)
        elif status in ('editing', 'awaiting_confirmation'):
            action = '待确认' if draft['ready'] else '待补充或审阅'
            pending.append(f"{label} · 修订 {draft['revision']} · {action}")
    study = state['study']
    if study:
        if study['preview_pending']:
            pending.append('寻优 · 待确认')
        elif study['status'] in ('queued', 'running'):
            running.append('寻优')
    if state['sampling'] == 'review':
        pending.append('采样 · 待确认')
    elif state['sampling'] == 'running':
        running.append('采样')
    csv = state['csv_import']
    if csv and csv['pending']:
        pending.append('CSV 导入 · 待确认' if csv['ready'] else 'CSV 导入 · 待补充')
    intake = state['data_intake']
    if intake and intake['stage'] not in ('cancelled', 'imported'):
        pending.append('数据接入 · 待补充或核对')
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        for status, count in db.execute("""SELECT status,count(*) FROM agent_round WHERE session_id=?
                AND status IN ('human_check','plan_check') GROUP BY status""", (owner,)):
            label = '操作审批' if status == 'human_check' else '计划审批'
            pending.extend([label] * count)
        # A later draft revision can displace a finished Study in the navigation.
        latest = db.execute("""SELECT study_id,status FROM study_task WHERE session_id=?
            ORDER BY started_at DESC LIMIT 1""", (owner,)).fetchone()
        if latest and projects.owned(db, 'study', latest[0]):
            summary.update(latest_study_id=latest[0], latest_study_status=latest[1])
        # Navigation can focus a training archive while the submitted inference
        # still exists. Do not describe that submission as a cancelled draft.
        if summary['inference_state'] == 'closed':
            submitted = db.execute("""SELECT t.status,t.model_id FROM inference_draft d
                JOIN experiment_inference_task t ON t.run_id=d.run_id AND t.session_id=d.session_id
                WHERE d.session_id=?""", (owner,)).fetchone()
            if submitted and projects.owned(db, 'experiment', submitted[1]):
                summary['inference_state'] = submitted[0]
                if submitted[0] in ('queued', 'running'):
                    running.append('推理')
    return {**summary, 'pending_count': len(pending), 'pending_json': _json(pending),
            'running_json': _json(running)}
