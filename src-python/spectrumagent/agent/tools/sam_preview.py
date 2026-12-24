"""Strict, non-authorizing selectors for SAM cache trials."""
from typing import Annotated, Literal
from pydantic import Field, model_validator

from spectrumagent.data import DataError
from . import ToolInput
from ..tool_context import band_request, owner_session

TOOL = 'annotations.sam_preview'
Letter = Literal['A', 'B', 'C', 'D']


class Settings(ToolInput):
    radius: int = Field(default=1, ge=0, le=10, description='原图内缩像素，0 不内缩。省略继承各图，1 是新建默认')
    minimum: int = Field(default=16, ge=4, le=10000, description='最小保留面积，原图像素。省略继承各图，16 是新建默认')
    density: int = Field(default=8, description='仅解释生成条件，不可试算。新建 8/16/24/48/64，32 仅历史')


class SamPreview(ToolInput):
    mode: Literal['options', 'compare', 'inspect']
    scope: Literal['current', 'intake', 'session'] = Field(default='current', description='当前图、导入或会话清单。续改及回看省略')
    images: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, min_length=1, max_length=3,
        description='仅明确的清单编号，从 1 起，不可重复')
    plans: list[Settings] = Field(default_factory=list, min_length=1, max_length=4,
        description='只传明确字段，首项为 A。要求原配置对照时首项可传 {}')
    based_on: Letter | None = None
    changes: Settings | None = None
    repeat: bool = Field(default=False, description='仅明确要求把上一轮相同变更用于另列图片')
    letters: list[Letter] = Field(default_factory=list, min_length=1, max_length=4, description='回看字母，省略看全部')
    density: int = Field(default=8, description='询问改变密度时保留指定值，仅解释需重新搜索')

    @model_validator(mode='after')
    def combination(self):
        fields = self.model_fields_set - {'mode', 'density'}
        if len(set(self.images)) != len(self.images) or len(set(self.letters)) != len(self.letters):
            raise ValueError('请去掉重复编号')
        if self.mode == 'inspect':
            valid = fields <= {'letters'}
        elif self.mode == 'compare' and fields & {'based_on', 'changes'}:
            valid = (fields == {'based_on', 'changes'} and self.based_on and self.changes
                     and self.changes.model_fields_set)
        else:
            extra = fields - {'scope', 'images'}
            valid = (self.mode == 'options' and not extra or self.mode == 'compare' and (
                extra == {'repeat'} and self.repeat and self.images or
                extra == {'plans'} and any(p.model_fields_set for p in self.plans)
                and all(p.model_fields_set for p in self.plans[1:])))
            valid = valid and ('scope' not in fields or (self.scope == 'current') == (not self.images))
        if not valid:
            raise ValueError('请单独查询、列方案、续改一项或回看')
        return self


TOOLS = {TOOL: (SamPreview, '只读查询当前 SAM 原始轮廓或按内缩、最小面积整图重放，比较差异、续改和回看。无搜索或写入。')}


def run(args):
    from ..sam_trials import execute
    tools = band_request.get()
    if not tools or tools.session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话核对 SAM 图片。')
    return execute(tools, args)
