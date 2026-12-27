"""Pure display projections. Only explicit, non-secret fields reach the model."""
import json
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


def _suggestions(rows):
    """Use only fixed labels and rule explanations. Public card labels may contain IDs."""
    from .workflow_display import subject_label
    for row in rows:
        state, kind = row['status'], row['kind']
        if kind in ('entry', 'archive') or state in ('closed', 'imported', 'succeeded', 'completed'):
            continue
        actions = {a['action']: a for a in row['actions']}
        label = subject_label(row['domain'], kind)
        note = row['note']
        if kind == 'draft' and actions.get('edit', {}).get('phase') in ('available', 'domain_check'):
            label += '（可编辑）'
        blocked = next((a for a in row['actions'] if a['action'] in ('confirm', 'review', 'next')
                        and a['phase'] == 'blocked'), None)
        if blocked:
            note = '受阻，' + blocked['note']
        elif state in _ACTIONS:
            label += ' · ' + _ACTIONS[state]
        yield label + ' · ' + note


def business_line(facts):
    """Only session-scoped status, counts and validated operator names. No card tokens."""
    w = facts.workflow
    train = w.training
    draft = '未创建'
    if train:
        draft = f'revision={train.revision}'
        if not train.active:
            draft += '（已关闭）'
        elif doc := w.training_document:
            grid = doc.get('comparison') or {}
            ops = grid.get('preprocessing') or [step.get('op') for step in doc.get('preprocessing') or []]
            models = grid.get('models') or [(doc.get('model') or {}).get('kind')]
            for name, values in [('预处理', ops), ('模型', models)]:
                kinds = [v for v in values if isinstance(v, str) and re.fullmatch('[a-z0-9_]{1,24}', v)]
                if kinds:
                    draft += f'，{name}=' + '/'.join(kinds[:3]) + ('…' if len(kinds) > 3 else '')
            if grid:
                draft += f'，候选数={len(ops)*len(models)}'
    confirmations = sum(bool(slot and slot.ready) for slot in (train, w.inference)) + int(bool(w.preview))
    _, running = work_items(facts)
    return f'当前训练草稿：{draft}｜待确认训练/寻优/推理：{confirmations}｜运行中任务：{len(running)}'


def summary_from_facts(facts):
    state = project_workflow(facts.workflow)
    pending, running = work_items(facts)
    summary = {}
    # Only the explicit session-summary tool requests the pending list. Include
    # restrictions for these same cards without exposing their private bindings.
    from .workflow_display import project_actions
    rows = project_actions(facts)['objects']
    summary['suggestions_json'] = _json(list(_suggestions(rows)))
    summary['confirmation_count'] = sum(
        action['action'] == 'confirm' and action['phase'] == 'awaiting_confirmation'
        for row in rows for action in row['actions'])
    restrictions = [row['label'].split(' · ')[0] + ' · ' + row['note']
                    for row in rows if row['kind'] in ('draft', 'approval')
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


def next_steps(summary):
    lines = json.loads(summary['suggestions_json'])
    closed = []
    if summary['training_draft_state'] == 'closed':
        closed.append('训练草稿')
    if summary['inference_state'] == 'closed':
        closed.append('推理草稿')
    if not lines:
        note = '、'.join(closed) + '已关闭。' if closed else ''
        return (note + '当前会话没有待办或运行中的任务。可查看项目数据，选择图片、项目 CSV 或光谱文件建立方案，'
                '也可用已归档模型准备推理。')
    header = f"当前有 {summary['confirmation_count']} 项待单独确认。" if summary['confirmation_count'] else '当前没有可直接确认的任务。'
    if len(lines) == 1:
        return header + '\n' + lines[0]
    return header + '\n' + '\n'.join(f'{index}. {line}' for index, line in enumerate(lines, 1)) + '\n你想先核对哪一项？'


def session_summary(dialogue, owner, *, registry=None):
    from .state import AgentStore
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN')
        facts = read_session_in(db, AgentStore(dialogue.database), owner,
            drafts=getattr(registry, 'clarification_drafts', None),
            plans=getattr(registry, 'regression_plans', None))
    return summary_from_facts(facts)
