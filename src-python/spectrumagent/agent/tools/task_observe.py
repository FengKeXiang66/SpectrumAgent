"""A semantic read, never an execution target. Selection stays in the local journal."""
from typing import Literal

from pydantic import Field, model_validator

from . import ToolInput
from ..tool_context import observation_request, owner_session
from spectrumagent.data import DataError


class TaskObserve(ToolInput):
    domain: Literal['any', 'training', 'study', 'inference', 'annotation', 'operator',
                    'preprocess', 'operation', 'adoption'] = 'any'
    detail: Literal['progress', 'errors', 'empty', 'results', 'stop', 'retry', 'propose_stop', 'reconcile'] = 'progress'
    basis: Literal['active', 'current', 'latest', 'history', 'request', 'prior',
                   'earlier', 'original', 'retry'] = Field(default='active', description=(
        '在运行 active，本次草稿 current，最近一次 latest，任务列表 history，断线或上条提交 request，'
        '接着上次查询 prior，更早一次 earlier，原批次 original，上次重试 retry'))
    ordinal: int | None = Field(default=None, ge=1, le=5, description='上次展示的任务列表中本页第几项')
    page: int = Field(default=1, ge=1, le=100000, description='页码从 1 开始，翻页用 prior')
    revision: int | None = Field(default=None, ge=1, le=99999999, description='用户明确指定的修订号')
    letter: Literal['A', 'B', 'C'] | None = Field(default=None, description='仅用于核对采用记录')
    source: Literal['classification', 'training', 'batch', 'prediction', 'foreground', 'adoption'] | None = Field(
        default=None, description='仅明确区分分类建模、实验训练、批量准备、独立预测、前景采用或预处理采用时传')

    @model_validator(mode='after')
    def selectors(self):
        if self.ordinal is not None and (self.basis not in ('active', 'prior') or self.page != 1
                                         or self.revision is not None or self.letter):
            raise ValueError('序号只能引用上次展示的一页任务')
        if self.revision is not None and self.basis != 'active':
            raise ValueError('指定修订号时省略时间条件')
        if self.letter and self.domain != 'adoption':
            raise ValueError('方案字母只适用于采用记录')
        domains = dict(classification='training', training='training', batch='annotation',
                       prediction='operation', foreground='adoption', adoption='adoption')
        if self.source and self.domain != domains[self.source]:
            raise ValueError('来源与任务类型不一致')
        return self


def observe(args):
    from ..task_query import read
    request = observation_request.get()
    if not request or not request[1] or request[0].session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话重新查询任务。')
    return read(*request)
