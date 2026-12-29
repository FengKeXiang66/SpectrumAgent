"""Narrow v2 read surface. No handles, paths or member selectors."""
import re
from typing import Literal

from pydantic import Field, model_validator

from spectrumagent.data import DataError
from . import ToolInput
from ..tool_context import observation_request, owner_session


class AnnotationObserve(ToolInput):
    topic: Literal['progress', 'results', 'errors', 'empty', 'references', 'rounds'] = Field(
        description='progress 查任务进度，results 查正式保存与核查状态。两者只传 topic。references 查已保存图片和区域，默认只给摘要，明细才传 page。正式保存即确认，实物编号仅用于分组。')
    page: int = Field(default=1, ge=1, le=100000, description='仅 errors、empty、references、rounds，从 1 开始')
    show: Literal['all', 'authorized', 'unauthorized', 'missing', 'test', 'excluded', 'eligible'] = 'all'
    grouping: Literal['object', 'batch'] = 'object'
    follow_up: bool = Field(default=False, description='沿用上一份同主题查询的对象和筛选，仅翻页时必须为 true')
    category: str = Field(default='', max_length=100, pattern=r'^[\w +·（）().-]*$')

    @model_validator(mode='after')
    def topic_fields(self):
        from ..egress import DENY_TEXT
        if (DENY_TEXT.search(self.category) or self.category.strip() != self.category
                or re.search(r'[a-f0-9-]{28,}|[RB][0-9a-f]{10}', self.category, re.I)):
            raise ValueError('类别只接受名称')
        if self.topic != 'references' and self.model_fields_set & {'show', 'category', 'grouping'}:
            raise ValueError('筛选条件只适用于参考区域')
        if self.topic in ('progress', 'results') and 'page' in self.model_fields_set:
            raise ValueError('进度和结果摘要没有页码')
        return self


def observe(args):
    from ..annotation_observation import read
    request = observation_request.get()
    if not request or request[0].session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话中重新查询。')
    machine, inquiry = request
    return read(machine.tools, inquiry, args)
