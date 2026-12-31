from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, str_strip_whitespace=True)


class Start(Closed):
    table_id: UUID | None = None
    session_id: UUID | None = None
    user_note: str = Field(default='', max_length=1000)
    evaluate_holdout: bool = Field(default=False, strict=True)
    draft_revision: int | None = Field(default=None, ge=1, strict=True)
    max_steps: int = Field(default=30, ge=5, le=40, strict=True)
    cv_folds: int = Field(default=3, ge=2, le=10, strict=True)

    @model_validator(mode='after')
    def one_source(self):
        if bool(self.table_id) == bool(self.session_id):
            raise ValueError('选择一个开发集来源')
        if self.evaluate_holdout and not self.session_id:
            raise ValueError("仅含留出测试集的训练草稿可以开启盲测")
        return self


Text = Annotated[str, Field(min_length=1, max_length=2000)]


class Script(Closed):
    purpose: Text
    code: str = Field(min_length=1, max_length=30000)


class Finish(Closed):
    summary: Text
    highlights: list[Text] = Field(max_length=5)
    verified: bool = Field(strict=True)
    html_path: str = 'work/report.html'

    @model_validator(mode='after')
    def fixed_path(self):
        if self.html_path != 'work/report.html':
            raise ValueError('报告仅允许写入 REPORT_HTML')
        return self
