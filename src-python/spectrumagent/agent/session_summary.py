"""Pure display projections. Only explicit, non-secret fields reach the model."""
import re

from backend.database import connect_database
from spectrumagent.experiments.session_state import LIVE, project_workflow, read_workflow_in
from .llm import _json
from .session_facts import read_session_in
from .workflow_rules import WorkItem, work_items


def workflow_facts(dialogue, owner, *, include_document=False):
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN')
        return read_workflow_in(db, owner, include_document=include_document)


def workflow_state(dialogue, owner, *, facts=None):
    return project_workflow(facts or workflow_facts(dialogue, owner)).model_dump()


def draft_status(draft):
    if not draft:
        return 'absent'
    status, active, ready = ((draft['run_status'], draft['active'], draft['ready'])
                             if isinstance(draft, dict) else (draft.run_status, draft.active, draft.ready))
    if status != 'idle':
        return status
    if not active:
        return 'closed'
    return 'awaiting_confirmation' if ready else 'editing'



_LABELS = dict(training='训练', classification='分类训练', inference='推理', study='寻优', sampling='采样', csv='CSV 导入',
               intake='数据接入', configuration='配置草稿', operation='业务任务', regression='回归方案',
               annotation='自动标注', human_check='操作审批', plan='计划审批')
_ACTIONS = dict(input='待补充', review='待审阅', confirmation='待确认', check='待人工核对', blocked='已阻断')
_STATUSES = {'absent','closed','editing','awaiting_confirmation','queued','running',
             'succeeded','cancelled','interrupted','failed'}


def _label(item, awaiting_edit=False):
    label = _LABELS[item.domain]
    if item.revision is not None and item.status in _ACTIONS and type(item.revision) is int:
        label += f' · 修订 {item.revision}'
    if item.status in _ACTIONS:
        label += ' · ' + ('已训练，等待修改' if awaiting_edit and item.domain == 'training' and item.status == 'input'
                          else _ACTIONS[item.status])
    elif item.cancel_requested:
        label += ' · 已请求取消'
    return label


def summary_from_facts(facts):
    state = project_workflow(facts.workflow)
    pending, running = work_items(facts)
    summary = {}
    # Only the explicit session-summary tool requests the pending list. Include
    # restrictions for these same cards without exposing their private bindings.
    from .workflow_display import project_actions
    restrictions = [row['label'].split(' · ')[0] + ' · ' + row['note']
                    for row in project_actions(facts)['objects'] if row['kind'] in ('draft', 'approval')
                    and any(a['action'] == 'confirm' and a['phase'] == 'blocked' for a in row['actions'])]
    if restrictions:
        summary['blocked_json'] = _json(restrictions)
    for key in ('training_draft', 'inference'):
        draft = getattr(state, key)
        status = draft_status(draft)
        summary[key + '_state'] = status if status in _STATUSES else 'unknown'
        if draft:
            summary[key + '_revision'] = draft.revision
    awaiting_edit = 'draft_edit' in facts.workflow.training_missing
    if awaiting_edit and state.training_draft.active:
        summary['training_note'] = '原实验已完成，恢复后尚未修改。无需补参数，原修订不可重复提交。'
    latest = facts.workflow.latest_study
    if latest and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', latest.study_id):
        summary.update(latest_study_id=latest.study_id,
                       latest_study_status=latest.status if latest.status in _STATUSES else 'unknown')
    if facts.plan:
        summary.update(plan_step=facts.plan['step'] + 1, plan_waiting=facts.plan['waiting'])
    training = facts.workflow.training_task
    if training and training.status in _STATUSES:
        summary['training_task_status'] = training.status
    if facts.annotation and facts.annotation['status'] in (*LIVE, 'canceling', 'canceled', 'failed',
                                                          'interrupted', 'completed'):
        summary['annotation_task_status'] = facts.annotation['status']
    return {**summary, 'pending_count': len(pending), 'pending_json': _json([_label(i, awaiting_edit) for i in pending]),
            'running_json': _json([_label(i) for i in running])}


def session_summary(dialogue, owner, *, registry=None):
    from .state import AgentStore
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN')
        facts = read_session_in(db, AgentStore(dialogue.database), owner,
            drafts=getattr(registry, 'clarification_drafts', None),
            plans=getattr(registry, 'regression_plans', None))
    return summary_from_facts(facts)
