from typing import Annotated, Literal, Union
from pydantic import Field, FiniteFloat, model_validator
from . import ToolInput, Reference
from .experiments import AdviceOnly, QualityDraft, InspectInput, Neighborhood, MappingWindow, NearestTolerance
from ..tool_context import owner_session
from spectrumagent.experiments.inference import ENVIInferenceRegion, NoForeground
from spectrumagent.experiments.schema import DraftAdvice


class BrightnessDraft(ToolInput):
    mode: Literal['brightness_edges']
    wavelengths_nm: Annotated[list[FiniteFloat], Field(min_length=1)] | None = None
    threshold: float | None = None
    left_min: Annotated[int, Field(ge=0)] | None = None
    right_min: Annotated[int, Field(ge=0)] | None = None
    edge_search_columns: Annotated[int, Field(ge=0)] | None = None
    edge_bad_fraction: Annotated[FiniteFloat, Field(gt=0, le=1)] | None = None
    edge_low: float | None = None
    edge_high: float | None = None


class NPZDraft(ToolInput):
    kind: Literal['npz']
    source_refs: list[Reference] | None = None
    spectra_key: str | None = None
    wavelengths_key: str | None = None
    wavelength_unit: Literal['nm', 'um'] | None = None
    input_stage: Literal['spectra','neighborhood_mean'] | None = None
    neighborhood: Neighborhood | None = None
    evaluation_unit: Literal['spectrum','center_pixel'] | None = None


class CsvDraft(ToolInput):
    kind: Literal['csv']
    table_ids: list[Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]] | None = None
    path_refs: list[Reference] | None = None
    spectral_columns: list[str] | None = None
    wavelengths_nm: list[FiniteFloat] | None = None
    encoding: Literal['utf-8-sig','gb18030'] | None = None
    input_stage: Literal['spectra','neighborhood_mean'] | None = None
    neighborhood: Neighborhood | None = None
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
    mapping_window_nm: MappingWindow | None = None
    nearest_tolerance_nm: NearestTolerance | None = None
    quality: QualityDraft | None = None
    foreground: Annotated[Union[NoForeground,BrightnessDraft],Field(discriminator='mode')] | None = None
    exclusions: ExclusionDraft | None = None
    exclusions_ref: Reference | None = None
    region: ENVIInferenceRegion | None = None


class InferenceGet(ToolInput):
    query: Literal['draft', 'current', 'latest'] = 'draft'
    export_card: bool = False

    @model_validator(mode='after')
    def require_run(self):
        if self.export_card and self.query == 'draft':
            raise ValueError('请指定本次或最近提交的推理任务')
        return self


class ReservedImages(ToolInput):
    kind: Literal['reserved_images']


class InferenceUpdate(ToolInput):
    clone_closed: Literal[True] | None = Field(None, description='仅复制当前已结束的推理方案为新草稿，与原修订单独传入，不执行推理')
    probe_id: Reference | None = Field(None, description='原样采用本次已展示前景建议时与 expected_revision 一起单独传入')
    advice: DraftAdvice | None = None
    expected_revision: Annotated[int,Field(ge=0)]
    reset: bool = False
    model_id: Reference | None = None
    input: Annotated[Union[NPZDraft,ENVIDraft,CsvDraft,ReservedImages],Field(discriminator='kind')] | None = None

    @model_validator(mode='after')
    def reserved_model(self):
        if 'clone_closed' in self.model_fields_set and (not self.clone_closed or self.model_fields_set != {'clone_closed','expected_revision'}):
            raise ValueError('复制已结束的方案时只指定原修订。')
        if 'probe_id' in self.model_fields_set and (not self.probe_id or self.model_fields_set - {'probe_id','expected_revision'}):
            raise ValueError('采纳探查建议须单独指定探查编号和修订。')
        if isinstance(self.input, ReservedImages) and not (self.model_id and self.reset):
            raise ValueError('使用仅推理图片须明确模型编号并新建推理方案。')
        return self


class InlineInferenceAdjustment(ToolInput):
    expected_revision: Annotated[int,Field(ge=0)]
    quality: QualityDraft | None = None
    foreground: Annotated[Union[NoForeground,BrightnessDraft],Field(discriminator='mode')] | None = None


class ForegroundPatch(ToolInput):
    mode: Literal['none', 'brightness_edges'] | None = None
    wavelengths_nm: list[FiniteFloat] | None = Field(None, min_length=1, max_length=32)
    threshold: FiniteFloat | None = None
    left_min: int | None = None
    right_min: int | None = None
    edge_search_columns: int | None = None
    edge_bad_fraction: FiniteFloat | None = None
    edge_low: FiniteFloat | None = None
    edge_high: FiniteFloat | None = None

    @model_validator(mode='after')
    def supplied(self):
        if any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('保留的参数请省略')
        if self.mode == 'none' and self.model_fields_set != {'mode'}:
            raise ValueError('关闭时不带亮度参数')
        return self


class ForegroundPreview(ToolInput):
    mode: Literal['parameters', 'suggest', 'compare', 'revise', 'correct', 'inspect', 'prepare', 'clarify', 'cancel']
    images: list[Annotated[int, Field(ge=1)]] | None = Field(None, min_length=1, max_length=3,
        description='排除后清单的一基图号，未指定时省略')
    plans: list[ForegroundPatch] | None = Field(None, min_length=1, max_length=3)
    plan: Literal['current', 'A', 'B', 'C'] | None = None
    suggested_image: int | None = Field(None, ge=1, description='仅明确指定以上组该图的完整建议为候选起点')
    change: ForegroundPatch | None = None
    reference: Literal['current', 'A', 'B', 'C'] = 'current'
    show: Literal['summary', 'details', 'parameters', 'input', 'mask', 'reasons', 'difference'] = 'summary'
    question: Literal['domain', 'image', 'plan', 'parameter', 'accuracy'] = 'domain'

    @model_validator(mode='after')
    def intent(self):
        keys = self.model_fields_set - {'mode'}
        allowed = {
            'parameters': {'images'}, 'suggest': {'images', 'show'}, 'clarify': {'question'}, 'cancel': set(),
            'compare': {'images', 'plans', 'reference', 'show', 'suggested_image'},
            'inspect': {'plan', 'reference', 'show'}, 'prepare': {'plan'},
            'revise': {'plan', 'change', 'images', 'reference', 'show'},
            'correct': {'plan', 'change', 'images', 'reference', 'show'}}
        if (keys - allowed[self.mode] or any(getattr(self,k) is None for k in keys)
                or self.images and len(set(self.images)) != len(self.images)
                or self.mode in ('revise','correct') and not (
                    self.images or self.change and self.change.model_fields_set)
                or self.change and self.plan in (None, 'current')
                or self.mode == 'prepare' and self.plan in (None, 'current')
                or self.suggested_image and not self.plans
                or self.mode == 'suggest' and self.show not in ('summary','parameters','details')):
            raise ValueError('请分开查询、试算、续改和回看，换图可只指定图号')
        return self


def foreground_preview(args):
    from ..tool_context import band_request
    from ..foreground_trials import execute
    from spectrumagent.data import DataError
    tools = band_request.get()
    if not tools or tools.session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话核对推理草稿。')
    return execute(tools, args)


def register_inference(registry, dialogue):
    registry.register('experiments.inference_foreground_preview', ForegroundPreview,
                      '只读查询 ENVI 分类前景、抽样建议、整图比较、换图续改和差异图。prepare 按已展示候选核对整批及草稿差异，不写入或执行。', foreground_preview)
    def cancel(args):
        from spectrumagent.data import DataError
        from .experiments import _edit
        owner = owner_session.get()
        if dialogue.service.has_active(owner):
            raise DataError('INFERENCE_RUNNING', '后台推理正在运行，停止任务请单独说“停止后台推理”或在任务卡操作。')
        _edit()
        cancelled = dialogue.cancel_draft(owner)
        return {'cancelled_draft': cancelled, 'inference_advice': args.advice}

    registry.register('experiments.inference_cancel', AdviceOnly,
                      '只关闭当前尚未提交的推理草稿，不影响历史归档；停止后台推理须由用户单独提出，隐藏卡片仅作界面折叠，均不得调用本工具。', cancel)
    registry.register('experiments.inference_get', InferenceGet,
                      '空参读取推理草稿。查进度、是否结束或结果摘要时，query=current 核对本次，'
                      'latest 核对上次提交。要求导出时加 export_card=true，仅展示已核实结果卡，由用户选择保存位置。只读，不打开报告、不切换焦点或执行预测。',
                      lambda args: (dialogue.tool_view(owner_session.get()) if args.query == 'draft'
                                    else dialogue.observe_run(owner_session.get(), args.query)))
    registry.register('experiments.inference_inspect',InspectInput,'检查 I 引用的 NPZ/MAT/ENVI/CSV 格式、字段或维度，也可查询项目 CSV 表 ID。不返回谱值、标签或路径',
                      lambda args:dialogue.inspect(owner_session.get(),args.source_ref))
    registry.register('experiments.inference_update',InferenceUpdate,
                      '只保存用户给出的推理输入定义，不启动计算；复用归档模型的已拟合预处理。未提及的可选字段省略，null不删除既有值（saturation除外）；评价单位和邻域自动继承。已结束方案另建副本用 clone_closed=true，新数据重置用 reset=true。SG 等模型参数不能修改。',
                      lambda args:dialogue.update(owner_session.get(),args))
