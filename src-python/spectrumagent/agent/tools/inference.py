from typing import Annotated, Literal, Union
from pydantic import Field, FiniteFloat, model_validator
from . import ToolInput, Reference
from .experiments import AdviceOnly, QualityDraft, InspectInput
from ..tool_context import owner_session
from spectrumagent.experiments.inference import ENVIInferenceRegion, NoForeground
from spectrumagent.experiments.schema import DraftAdvice


class BrightnessDraft(ToolInput):
    mode: Literal['brightness_edges']
    wavelengths_nm: list[float] | None = None
    threshold: float | None = None
    left_min: int | None = None
    right_min: int | None = None
    edge_search_columns: int | None = None
    edge_bad_fraction: float | None = None
    edge_low: float | None = None
    edge_high: float | None = None


class NPZDraft(ToolInput):
    kind: Literal['npz']
    source_refs: list[Reference] | None = None
    spectra_key: str | None = None
    wavelengths_key: str | None = None
    wavelength_unit: Literal['nm', 'um'] | None = None
    input_stage: Literal['spectra','neighborhood_mean'] | None = None
    neighborhood: int | None = None
    evaluation_unit: Literal['spectrum','center_pixel'] | None = None


class CsvDraft(ToolInput):
    kind: Literal['csv']
    table_ids: list[Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]] | None = None
    path_refs: list[Reference] | None = None
    spectral_columns: list[str] | None = None
    wavelengths_nm: list[FiniteFloat] | None = None
    encoding: Literal['utf-8-sig','gb18030'] | None = None
    input_stage: Literal['spectra','neighborhood_mean'] | None = None
    neighborhood: int | None = None
    evaluation_unit: Literal['spectrum','center_pixel'] | None = None

    @model_validator(mode='after')
    def one_source_kind(self):
        if self.table_ids and self.path_refs:
            raise ValueError('项目 CSV 表和外部 CSV 引用须二选一')
        return self


class ExclusionDraft(ToolInput):
    name_fragments: list[str] | None = None
    prefixes: list[str] | None = None


class ENVIDraft(ToolInput):
    kind: Literal['envi']
    source_refs: list[Reference] | None = None
    wavelength_unit: Literal['nm','um'] | None = None
    mapping_window_nm: float | None = None
    nearest_tolerance_nm: float | None = None
    quality: QualityDraft | None = None
    foreground: Annotated[Union[NoForeground,BrightnessDraft],Field(discriminator='mode')] | None = None
    exclusions: ExclusionDraft | None = None
    exclusions_ref: Reference | None = None
    region: ENVIInferenceRegion | None = None


class InferenceGet(ToolInput):
    query: Literal['draft', 'current', 'latest'] = 'draft'


class InferenceUpdate(ToolInput):
    advice: DraftAdvice | None = None
    expected_revision: Annotated[int,Field(ge=0)]
    reset: bool = False
    model_id: Reference | None = None
    input: Annotated[Union[NPZDraft,ENVIDraft,CsvDraft],Field(discriminator='kind')] | None = None


class InlineInferenceAdjustment(ToolInput):
    expected_revision: Annotated[int,Field(ge=0)]
    quality: QualityDraft | None = None
    foreground: Annotated[Union[NoForeground,BrightnessDraft],Field(discriminator='mode')] | None = None


def register_inference(registry, dialogue):
    def cancel(args):
        cancelled = dialogue.cancel_draft(owner_session.get())
        return {'cancelled_draft': cancelled, 'inference_advice': args.advice}

    registry.register('experiments.inference_cancel', AdviceOnly,
                      '只退出尚未提交的推理草稿。后台推理只能由用户在任务卡取消。', cancel)
    registry.register('experiments.inference_get', InferenceGet,
                      '空参读取推理草稿。查进度、是否结束或结果摘要时，query=current 核对本次，'
                      'latest 核对上次提交。只读，不打开报告、不切换焦点或执行预测。',
                      lambda args: (dialogue.tool_view(owner_session.get()) if args.query == 'draft'
                                    else dialogue.observe_run(owner_session.get(), args.query)))
    registry.register('experiments.inference_inspect',InspectInput,'检查 I 引用的 NPZ/MAT/ENVI/CSV 格式、字段或维度，也可查询项目 CSV 表 ID。不返回谱值、标签或路径',
                      lambda args:dialogue.inspect(owner_session.get(),args.source_ref))
    registry.register('experiments.inference_update',InferenceUpdate,
                      '只保存用户给出的推理输入定义，不启动计算；复用归档模型的已拟合预处理。未提及的可选字段省略，null不删除既有值（saturation除外）；评价单位和邻域自动继承。新推理用reset=true；SG等模型参数不能修改。',
                      lambda args:dialogue.update(owner_session.get(),args))
