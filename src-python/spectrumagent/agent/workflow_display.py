"""Read-only guidance for desktop and conversation. Never a submission payload."""
import re

from .workflow_rules import decide, list_actions
from .plan_rules import permission

_DOMAINS = dict(training='训练', classification='分类训练', inference='推理', study='寻优', sampling='采样',
                csv='CSV', intake='数据接入', configuration='配置', operation='业务任务', regression='回归方案',
                annotation='标注', human_check='操作审批', plan='计划', preprocess='预处理')
_KINDS = dict(draft='方案', task='任务', approval='卡', archive='归档', step='步骤', entry='入口')
_ACTIONS = dict(inspect='查看', review='审阅', edit='编辑', confirm='确认', submit='提交', close='关闭',
                reject='拒绝', resume='恢复', result='查询结果', adopt='采用候选', check='核对', prepare='准备',
                cancel='请求取消', next='继续下一步', annotate='进入标注', preview_retry='预览重试范围',
                accept_changes='接受修改')
_FIELDS = dict(images='图片', annotation_version='已保存的标注', recipe_version='配方', table='项目光谱表',
               targets='目标列', measurements='测量值', target_schema='连续量字段', preprocess_runs='有效预处理记录',
               paired_annotations='原图与标注配对', training_input='训练数据', test_input='测试集划分', model='模型',
               prediction_input='推理输入', spectra_key='光谱字段', wavelengths_key='波长字段', input_stage='输入阶段',
               new_revision='修改后的新修订', draft_edit='方案修改', draft_inputs='卡片必填项', provider='业务类型',
               inputs='输入', csv_source='CSV 来源', archive='归档', valid_candidate='有效候选', result_evidence='结果凭据',
               retry_members='可重试成员', domain_inputs='方案和来源', transaction='事务认领', unconsumed='确认使用状态',
               source_current='原始输入', model_current='模型凭据')
_STATUS = dict(queued='排队中，请查看原任务卡。', running='执行中，请查看原任务卡。', registered='已登记，等待执行。',
               cancel_requested='已请求取消，请等待原任务停止。', cancelled='已取消，请核对原任务。',
               interrupted='已中断，请核对原任务及已保存产物。', failed='执行失败，请查看原任务原因。',
               succeeded='任务已成功，可查询原任务结果。', completed='处理结束，请核对各项结果。',
               needs_reconciliation='结果待核对，请查看原任务，勿重复提交。', closed='方案已停用。',
               input='请补充卡片中缺少的信息。', imported='已导入，可查看原始记录。', archived='可查询归档结果。',
               current='只处理当前已释放的步骤。', waiting='本步已结束，等待你确认进入下一步。', last='已到最后一步。',
               stale='原审阅已失效。', check='请核对原记录。', review='请审阅当前修订。', confirmation='请核对原卡。',
               blocked='原卡已阻断。', entry='请核对来源。')
_REASON = dict(
    CARD_BLOCKED='原卡已阻断，请拒绝后重新审阅。', REVIEW_STALE='原审阅已失效，请核对当前输入、方案修订及所选模型，再重新审阅。',
    REVIEW_REQUIRED='请先审阅当前方案。', REVIEW_CONSUMED='该确认已使用，请查看原任务。',
    DRAFT_CLOSED='原方案已停用，请先核对原记录。', PLAN_REPLACED='逐步计划已变化，请核对当前步骤。',
    PLAN_WAITING='逐步计划正在等待下一步，不能提交。', PLAN_OTHER_FLOW='当前步骤未开放这项任务。',
    PLAN_REVIEW_ONLY='当前步骤只允许准备或审阅，不能执行。', PLAN_PROHIBITED='当前步骤明确禁止执行。',
    PLAN_BUSY='请先核对正在执行的任务或待审批卡。', PLAN_FINISHED='已到最后一步。',
    TASK_IN_PROGRESS='关联任务尚未结束，请查看原任务卡。', TASK_NEEDS_RECONCILIATION=_STATUS['needs_reconciliation'],
    TARGET_STALE='原对象或修订已变化，请重新查看对应卡片。', TARGET_REQUIRED='请先指定当前有效的方案或任务。',
    TARGET_AMBIGUOUS='请明确选择要处理的对象。', STUDY_PREVIEW_PENDING='请先处理寻优预览或返回训练方案编辑。',
    EXPLORATORY_CONFIRMATION_REQUIRED='请在原卡单独确认探索性寻优。', NEXT_STEP_CONFIRMATION=_STATUS['waiting'],
    INDEPENDENT_CONFIRMATION_REQUIRED='请核对原卡并单独确认，提交时仍须复核。',
    PROPOSAL_CONFIRMATION_REQUIRED='请核对并单独接受字段修改，接受后仍需审阅。',
    RESUME_TO_DRAFT='可显式恢复原方案，修改后重新审阅并单独确认。', ADOPT_TO_DRAFT='可选择有效候选，采用后重新审阅并单独确认训练。',
    STUDY_CHOICE_INVALID='请选择已评测的有效候选。', VERIFY_RESULT='请在原卡核对结果凭据。',
    ACTION_UNAVAILABLE='当前对象不支持此操作。', CHECK_ORIGINAL_TASK='请核对原任务，勿重复提交。')
_PHASE = dict(available='可查看原记录。', reviewable='可进入审阅，尚未执行。', needs_input='请补充所缺条件。',
              domain_check='需由业务服务核对。', choose='请明确选择对象。', blocked='当前无法继续，请核对原卡。',
              awaiting_confirmation='请在原卡单独确认。', eligible_for_claim='仍须通过业务事务复核。')
_SOURCES = dict(workspace='工作台', archive='归档', csv='项目表', external='外部配对', training='训练集',
                spectra='光谱', provider='业务配置', files='图片', file='文件')
_UUID = re.compile(r'[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}')


def subject_label(domain, kind):
    return _DOMAINS[domain] + _KINDS[kind]


def _public_target(t):
    # A Study preview ID doubles as its review credential. Only the existing
    # dedicated card carries it. No session IDs, paths or arbitrary references.
    domain, kind = t.domain, t.kind
    ref = None
    if kind == 'entry' and t.reference in _SOURCES:
        ref = t.reference
    elif kind in ('task', 'approval', 'archive') or domain in ('configuration', 'intake'):
        if t.reference != t.session and _UUID.fullmatch(str(t.reference)):
            ref = t.reference
    elif domain == 'csv' and re.fullmatch(r'[SI][1-9][0-9]{0,8}', str(t.reference)):
        ref = t.reference
    rev = t.revision if type(t.revision) is int else None
    label = subject_label(domain, kind)
    if ref:
        label += ' · ' + (_SOURCES[ref] if kind == 'entry' else ref[:8])
    if rev is not None:
        label += f' · 修订 {rev}'
    return dict(domain=domain, kind=kind, reference=ref, revision=rev, label=label)


def plan_notice(owner, flow):
    """Phrase a freshly prepared card against the request's original instruction."""
    from .step_plan import current_request
    request = current_request(owner)
    if request:
        gate = permission(request.record, flow)
        if not gate.allowed:
            return _REASON.get('PLAN_' + gate.state.upper(), _PHASE['blocked'])


def describe(d):
    if 'draft_edit' in d.missing:
        return '原实验已完成，恢复后尚未修改。可查看原结果，或修改方案生成新修订后再确认训练。'
    if d.missing:
        return '请补充' + '、'.join(_FIELDS.get(key, '卡片必填项') for key in d.missing) + '。'
    if d.action == 'inspect':
        return _STATUS.get(d.status, '请核对原记录。')
    if d.reason in _REASON:
        return _REASON[d.reason]
    if d.phase == 'domain_check' and d.unchecked:
        return '业务服务还需核对' + '、'.join(_FIELDS.get(key, '输入') for key in d.unchecked) + '。'
    return _PHASE[d.phase]


def _public_action(d, allowed):
    return dict(action=d.action, phase=d.phase, reason=d.reason, note=describe(d),
                missing=[key for key in d.missing if key in _FIELDS],
                unchecked=[key for key in d.unchecked if key in _FIELDS],
                requires_confirmation=d.requires_confirmation,
                recovery=[a for a in d.recovery if a in allowed])


def choices_for(decision):
    return [_public_target(t) for t in decision.choices if t.domain in _DOMAINS and t.kind in _KINDS]


def choice_note(decision):
    return describe(decision) + ''.join(
        f"\n{i}. {item['label']}" for i, item in enumerate(choices_for(decision), 1))


def _primary(group, state):
    if state in ('failed', 'cancelled', 'interrupted', 'needs_reconciliation'):
        return group['inspect']
    if state == 'input':
        return group.get('review', group['inspect'])
    if state == 'closed' and 'resume' in group:
        return group['resume']
    for key in ('confirm', 'accept_changes', 'review', 'next', 'inspect', 'prepare'):
        if key in group:
            return group[key]


def project_actions(facts):
    groups = {}
    for d in list_actions(facts):
        t = d.target
        if t.domain in _DOMAINS and t.kind in _KINDS and d.action in _ACTIONS:
            groups.setdefault(t, {})[d.action] = d
    rows = []
    for t, group in groups.items():
        state = group['inspect'].status if 'inspect' in group else 'entry'
        active = {a for a, d in group.items() if d.phase in ('available', 'reviewable', 'domain_check')}
        primary = _primary(group, state)
        if primary.reason == 'REVIEW_STALE':
            state = 'stale'
        note = describe(primary)
        if state in ('failed', 'cancelled', 'interrupted'):
            if 'review' in active:
                note += '重新审阅后仍需独立确认。'
            elif 'preview_retry' in active:
                note += '可先预览可重试的范围。'
        if state == 'waiting' and primary.phase == 'blocked':
            note = '正在等待下一步。' + note
        if state == 'succeeded' and 'adopt' in group and group['adopt'].phase == 'domain_check':
            note += describe(group['adopt'])
        if state == 'closed' and primary.action == 'resume':
            note = _STATUS[state] + note
        rows.append({**_public_target(t), 'status': state if state in _STATUS else None,
                     'note': note, 'primary': primary.action, 'actions': [_public_action(d, active) for d in group.values()]})
    choice = decide(facts, 'confirm')
    return dict(objects=rows, choices=choices_for(choice),
                selection=_public_action(choice, set()) if choice.phase == 'choose' else None)


_INTENTS = dict(study=r'寻优|Study|交叉验证', inference=r'推理|预测', regression=r'回归方案|样品级回归',
                training=r'实验|训练|建模|划分|分类|回归', sampling=r'采样|提取光谱', csv=r'CSV|光谱表',
                annotation=r'标注|轮廓', preprocess=r'预处理|配方', intake=r'导入|接入', configuration=r'配置草稿',
                plan=r'逐步计划|下一步')


def guidance(facts, content, *, local=False, projected=()):
    """Only fixed labels and explanations may enter model context."""
    domains = {k for k, pattern in _INTENTS.items() if re.search(pattern, content, re.I)}
    covered = set()
    if projected:
        if set(projected) & {'draft', 'workspace', 'study', 'inputs'}:
            covered.add('training')
        covered.update(set(projected) & {'study', 'sampling', 'inference', 'regression'})
        if 'inputs' in projected:
            covered.add('csv')
        domains.update(covered)
    if not local and not domains:
        return []
    if 'regression' in domains and 'training' not in covered:
        domains.discard('training')
    rows = project_actions(facts)['objects']
    relevant = [r for r in rows if local or r['domain'] in domains]
    if not local:
        # A numerical review may share its approval card with the regression
        # form. Keep its business identity without exposing the card ID.
        for card in facts.approvals:
            if (card.regression_review and 'regression' in domains or 'inference' in card.flows and 'inference' in domains):
                relevant.extend(r for r in rows if r['kind'] == 'approval' and r['reference']
                                and r['reference'] == (card.check_id or card.round_id) and r not in relevant)
    current = [r for r in relevant if r['kind'] not in ('entry', 'archive')]
    if not current:
        current = [r for r in relevant if r['kind'] == 'archive']
    if not current and not local:
        current = [r for r in relevant if r['kind'] == 'entry']
    lines = []
    for r in current:
        label = r['label'] if local or r['kind']=='entry' else subject_label(r['domain'], r['kind'])
        if not local and r['domain'] not in covered and r['revision'] is not None and r['kind']=='draft':
            label += f" · 修订 {r['revision']}"
        lines.append(label + ' · ' + r['note'])
    if local:
        return lines
    lines = list(dict.fromkeys(lines))
    return lines if len(lines) <= 5 else lines[:5] + [f'仅列前 5 项，共 {len(lines)} 项。其余见会话工作流。']
