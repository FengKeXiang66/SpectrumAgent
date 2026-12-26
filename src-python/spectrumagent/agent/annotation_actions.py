"""Typed desktop commands. Only a live session request can enter this adapter."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .annotation_selection import invalid
from .tools import ToolInput

Ref = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
Region = Annotated[str, Field(pattern=r'^R[a-f0-9]{10}$')]
Identity = Annotated[str, Field(min_length=1, max_length=80, pattern=r'^[^\x00-\x1f\x7f“”"]+$')]


class AnnotationCatalog(ToolInput):
    kind: Literal['annotation_catalog']
    operation: Literal['catalog', 'rounds']


class AnnotationCardAction(ToolInput):
    kind: Literal['annotation_card']
    card_ref: Ref
    operation: Literal['labels', 'permission', 'freeze', 'reuse', 'cancel', 'cancel_auto',
                       'start', 'verify', 'resegment', 'retry', 'single', 'multiple', 'interior',
                       'samples', 'expected', 'defaults', 'previous', 'next', 'use_all', 'replace', 'close',
                       'scope', 'intake', 'chosen', 'project', 'screen', 'sam', 'bright', 'dark', 'auto', 'trim']
    declare: bool = False
    radius: Annotated[int, Field(strict=True, ge=0, le=10)] | None = None

    @model_validator(mode='after')
    def declaration_scope(self):
        if (self.operation == 'trim') != (self.radius is not None):
            raise ValueError('仅剪边操作需指定半径。')
        if self.declare and self.operation not in ('start', 'verify', 'resegment', 'retry'):
            raise ValueError('仅执行自动标注时可声明实物独立性。')
        return self


class AnnotationRegions(ToolInput):
    kind: Literal['annotation_regions']
    card_ref: Ref
    samples: Annotated[list[Region], Field(min_length=1, max_length=256)]
    purpose: Literal['reference', 'exclude', 'test', 'revoke'] | None = None
    object_id: Identity | None = None
    batch: Identity | None = None


class AnnotationRound(ToolInput):
    kind: Literal['annotation_round']
    card_ref: Ref
    operation: Literal['use', 'renew']
    code: Annotated[str, Field(pattern=r'^B[a-f0-9]{10}$')]


class AnnotationTask(ToolInput):
    kind: Literal['annotation_task']
    control_ref: Ref
    operation: Literal['progress', 'stop', 'errors', 'results', 'retry_failed', 'resume', 'retry_empty', 'verify_task']


KINDS = {'annotation_catalog', 'annotation_card', 'annotation_regions', 'annotation_round', 'annotation_task'}
LABELS = {
    'labels': '确认创建标签', 'permission': '确认参考用途', 'freeze': '确认生成参考轮次',
    'reuse': '确认使用参考轮次', 'cancel': '取消当前方案', 'cancel_auto': '取消当前自动标注方案',
    'start': '确认开始自动标注', 'verify': '确认重新核验', 'resegment': '确认重新分割', 'retry': '确认重试',
    'scope': '修改标注范围', 'intake': '自动标注当前导入批次', 'chosen': '自动标注已选图片',
    'project': '自动标注整个项目', 'screen': '自动筛选单波段阈值', 'sam': '使用 SAM 自动分割',
    'bright': '亮目标', 'dark': '暗目标', 'auto': '自动判断明暗', 'trim': '剪边',
    'single': '每张图只有一个主体', 'multiple': '一张图可能有多个物体', 'interior': '使用内部取样提纯',
    'samples': '使用人工参考样本提纯', 'expected': '使用已确认的图片类别', 'defaults': '恢复默认设置',
    'previous': '上一页', 'next': '下一页', 'use_all': '使用已授权参考样本', 'replace': '更换参考样本',
    'close': '关闭参考目录', 'catalog': '查看参考样本', 'rounds': '查看参考轮次',
    'use': '使用参考轮次', 'renew': '重新预览参考轮次', 'progress': '查看当前任务',
    'stop': '停止当前自动标注', 'errors': '查看失败原因', 'results': '查看本次自动标注结果',
    'retry_failed': '重试失败项', 'resume': '继续未尝试图片', 'retry_empty': '重新处理未检出图片',
    'verify_task': '重新核验本次自动标注结果',
}
ADJUST = {
    'scope': dict(operation='start'),
    **{scope: dict(operation='start', scope=scope) for scope in ('intake', 'chosen', 'project')},
    **{method: dict(method=method, use_reference=False) for method in ('sam', 'screen')},
    **{value: dict(polarity=value) for value in ('bright', 'dark', 'auto')},
    'single': dict(single=True), 'multiple': dict(single=False), 'interior': dict(method='interior', use_reference=False),
    'samples': dict(method='samples', use_reference=True), 'expected': dict(source='expected'),
    'defaults': dict(operation='defaults'),
}


def changes(action):
    return {k: action[k] for k in ('object_id', 'batch', 'purpose') if action.get(k)}


def label(action):
    if action['kind'] == 'annotation_regions':
        return '预览登记参考区域' if changes(action) else '预览所选区域的参考轮次'
    text = LABELS[action['operation']]
    if action['operation'] == 'trim':
        return f"剪边 {action['radius']} 像素"
    if action.get('declare'):
        from .automatic_dialogue import DECLARE
        text = DECLARE + '，' + text
    return text


def resolve(turn, action):
    """Return the same decision or validated preview input as the existing service."""
    from .annotation_dialogue import LOCK
    from .automatic_dialogue import progress

    kind, op = action['kind'], action.get('operation')
    with LOCK:
        turn.check()
        before = turn.state.current()
        card = turn.state.card or {}

    def plan(tool, **args):
        return None, (before, (tool, args))

    if kind in {'intake_preview_auto', 'intake_preview_chosen', 'intake_preview_folders'}:
        if (turn.intake.get('id') != action['intake_id'] or turn.intake.get('stage') != 'imported'
                or not turn.intake.get('imported_ids')):
            raise invalid('导入批次已更改或没有可用图片，请核对最新导入卡。')
        if kind == 'intake_preview_folders':
            return plan('mapping.plan', operation='basis', basis='directory')
        return plan('automatic.plan', operation='start', scope='chosen' if kind == 'intake_preview_chosen' else 'intake')
    if kind == 'annotation_catalog':
        return plan('references.catalog', show='rounds' if op == 'rounds' else 'all')
    if kind == 'annotation_task':
        ref = action['control_ref']
        if op == 'stop':
            return ('automatic', 'stop', ref, False), None
        if (progress(turn.service, turn.sid) or {}).get('control_ref') != ref:
            raise invalid('自动标注任务已经变化，请重新查看任务。')
        if op == 'verify_task':
            return plan('automatic.plan', operation='verify', scope='task')
        return plan('automatic.task', action=op)

    ref = action['card_ref']
    # The original decision handlers validate the reference, expiry, action and
    # receipt, including an idempotent replay after the card has disappeared.
    if op in ('labels', 'permission', 'freeze', 'reuse', 'cancel'):
        return (op, ref), None
    if op in ('start', 'verify', 'resegment', 'retry', 'cancel_auto'):
        return ('automatic', 'cancel' if op == 'cancel_auto' else op, ref, action.get('declare', False)), None
    if ref != (card.get('view_ref') or card.get('review_ref')):
        raise invalid('卡片已经变化，请重新查看当前方案或目录。')
    if kind == 'annotation_card' and card['kind'] == 'automatic' and before and before.ref == ref:
        if op == 'trim':
            return plan('automatic.plan', radius=action['radius'])
        if op in ADJUST:
            return plan('automatic.plan', **ADJUST[op])
    if kind == 'annotation_regions' and card['kind'] == 'catalog':
        if not set(action['samples']) <= set(card['samples']):
            raise invalid('请选择当前页内的参考区域。')
        fields = changes(action)
        return plan('references.plan', **fields) if fields else plan('references.round')
    if kind == 'annotation_round' and card['kind'] == 'rounds':
        if action['code'] in card.get('rounds' if op == 'use' else 'renew', []):
            return plan('references.round', operation='reuse' if op == 'use' else 'new')
    if op in ('previous', 'next') and turn.state.view:
        view = turn.state.view
        return plan(view['tool'], **dict(view['args'], page=max(1, card['page'] + (1 if op == 'next' else -1))))
    if op == 'use_all' and card['kind'] == 'catalog':
        return plan('references.round')
    if op == 'replace' and card['kind'] in ('rounds', 'freeze', 'reuse', 'permission', 'mapping'):
        return plan('references.catalog', show='all')
    if op == 'close' and card['kind'] in ('catalog', 'rounds'):
        return None, None
    raise invalid('当前卡片不支持该操作。')
