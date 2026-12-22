"""Desktop-only projection. No source refs, paths, draft values or review tokens."""
import re
from .impact import Analysis

_NAMES = dict(preprocess='预处理运行', training='训练运行', model='注册模型',
              evaluation='分类评价', classification_model='分类模型', inference='回归推理',
              classification_prediction='分类预测', experiment='实验训练', experiment_model='归档模型',
              study='训练集内寻优', experiment_inference='归档推理', experiment_result='推理结果',
              regression_review='待确认回归方案', preprocess_review='待确认预处理方案', numerical_review='待确认数值卡',
              csv_table='数据表', csv_model='表格模型', csv_prediction='表格预测',
              model_artifact='训练产物', preprocess_artifact='预处理产物',
              evaluation_artifact='分类产物', inference_artifact='推理产物')
_FIELDS = dict(raster_index_sha256='标签栅格或类别索引变化', document_sha256='标注文档变化',
               algorithm='配方规范化算法变化', pipeline_sha256='有效处理管线变化',
               definition_sha256='测量字段定义变化', value_sha256='实际目标值变化',
               draft='存在未确认的标注编辑', candidate='若更改，可能涉及',
               save='计算内容一致，保存身份需单独核对', unknown='无法确认原输入')
_SCOPE = dict(preprocess=('预处理','核对标注和配方，从预处理开始'),
              training=('训练样本','核对训练集并重新审阅训练方案'),
              member=('训练成员用途未确认','核对训练划分'),
              calibration=('注册标定','核对标定来源和注册记录'),
              evaluation=('留出评价','核对留出集和评价结果，不能据此判定权重变化'),
              experiment_training=('冻结的训练取样','如需使用当前标注，请从工作台取样开始'),
              optimization=('训练集内寻优','核对寻优取样和候选方案'),
              selection=('寻优候选来源','采纳只记录方案来源，训练按实际输入单独判断'),
              edited_selection=('采纳后已编辑','对照编辑后的方案，原候选不代表实际训练参数'),
              mask=('前景统计掩膜','核对统计区域，整幅预测和模型权重未据此判定变化'),
              approval=('人工确认','核对原方案和输入，重新审阅'),
              historical_model=('历史模型来源','保留原模型和预测记录，按原模型凭据核验'),
              reference=('预处理引用','核对引用，保留原预测记录'))
_STATES = dict(recompute='使用当前输入需重新计算', review='需重新审阅', frozen='历史引用保留',
               possible='可能涉及', unchanged='计算内容相同', unknown='证据不足', reusable='已记录的输入仍一致')
_STATUS = {'succeeded','running','pending','queued','cancelled','failed','interrupted','needs_reconciliation'}


def _short(value):
    if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',value):
        return ' · '+value[:8]
    return ''


def _pending(book, key):
    if key.kind == 'numerical_review':
        return bool(book.db.execute("""SELECT 1 FROM agent_step s JOIN agent_round r ON r.id=s.round_id
            WHERE s.id=? AND s.session_id=? AND s.status='human_check_pending' AND r.status='human_check'""",
            (key.object_id,book.owner)).fetchone())
    if key.kind == 'regression_review':
        row = book.db.execute("""SELECT revision,digest FROM agent_regression_plan
            WHERE session_id=? AND status='reviewed'""", (book.owner,)).fetchone()
        return bool(row and key.object_id == book.owner and key.version == f'{row[0]}:{row[1]}')
    if key.kind == 'preprocess_review':
        return bool(book.db.execute("""SELECT 1 FROM recipe_execution_confirmation c
            JOIN recipe_draft d ON d.draft_id=c.draft_id AND d.revision=c.revision
            WHERE c.confirmation_id=? AND c.owner_session_id=? AND c.status='valid'""",
            (key.object_id,book.owner)).fetchone())
    return True


def _reason(r):
    role, step = _SCOPE.get(r.scope, ('原始输入','核对原始输入和当前工作区'))
    if r.scope in ('selection','edited_selection','historical_model','reference'):
        pass
    elif r.field == 'draft':
        step = '先核对并确认标注草稿'
    elif r.field == 'document_sha256' and r.state == 'review':
        step = '重新审阅标注文档，核对预处理引用'
    elif r.field in ('value_sha256','definition_sha256') and r.scope == 'training':
        step = '核对测量字段和目标值，从训练方案开始'
    member = f'第 {r.member+1} 个成员 · ' if r.member is not None else ''
    sample = '样本'+_short(r.sample)+' · ' if _short(r.sample) else ''
    return dict(reason=sample+member+role+' · '+_FIELDS[r.field], next_step=step, direct=r.depth == 1)


def display(book, analysis):
    items = []
    for finding in analysis.findings:
        key = finding.reference
        if key.kind not in _NAMES or not _pending(book,key):
            continue
        private = key.kind in ('regression_review','preprocess_review','numerical_review','study','experiment_inference',
                               'experiment_result','csv_prediction')
        reasons = []
        edited = any(r.scope=='edited_selection' for r in finding.reasons)
        for reason in finding.reasons:
            if edited and reason.scope=='selection':
                continue
            explanation = _reason(reason)
            if explanation not in reasons:
                reasons.append(explanation)
        items.append(dict(name=_NAMES[key.kind]+('' if private else _short(key.object_id)),
                          state=finding.state, label=_STATES[finding.state],
                          status=finding.status if finding.status in _STATUS else None,
                          coverage=finding.coverage, availability=finding.availability,
                          causes=reasons[:10], more_reasons=len(reasons)>10))
    notes = []
    if 'candidate' in analysis.gaps:
        notes.append('候选内容尚不能完整核对，以下为若更改可能涉及的记录。')
    if analysis.coverage != 'complete':
        notes.append('仅列出已知且可见的来源。未查到记录不能证明没有影响。')
    if analysis.truncated:
        notes.append('本次查询已达到范围上限，结果不完整。')
    if 'conflict' in analysis.gaps:
        notes.append('部分内容与保存凭据不一致或无法读取，请核对原记录。')
    if len(items)>60:
        notes.append('仅展示前 60 条记录。')
    return dict(items=items[:60], count=len(items), coverage=analysis.coverage,
                truncated=analysis.truncated or len(items)>60, notes=notes,
                guidance='仅比较已记录的输入。原文件可用性和执行许可需另行核验，历史状态与模型保留。')


def unavailable():
    return display(None, Analysis([], 'unknown', False, {'evidence'}))
