"""Typed conversational patches; spectra and local paths stay in the service."""
from typing import Annotated, Literal, Union

from pydantic import Field, FiniteFloat, ValidationError, model_validator

from . import ToolInput, NoArguments, Reference
from ..tool_context import owner_session, owner_turn
from spectrumagent.data import DataError
from spectrumagent.experiments.schema import Absorbance, Center, Continuum, L2, MSC, Metric, SampleDefinition, SNV, Standard, StudySpec


class ArchiveDraft(ToolInput):
    kind: Literal['npz']
    source_refs: list[Reference] | None = None
    spectra_key: str | None = None
    labels_key: str | None = None
    wavelengths_key: str | None = None
    groups_key: str | None = None
    input_stage: Literal['spectra', 'neighborhood_mean'] | None = None
    neighborhood: int | None = None
    evaluation_unit: Literal['spectrum', 'center_pixel'] | None = None


class ImageReference(ToolInput):
    header_ref: Reference
    roi_ref: Reference
    sample_id: Reference
    batch: Reference | None = None
    data_ref: Reference | None = None
    centers_ref: Reference | None = None


class QualityDraft(ToolInput):
    min_mean: FiniteFloat | None = None
    min_std: FiniteFloat | None = None
    max_zero_fraction: FiniteFloat | None = None
    saturation: FiniteFloat | None = None


class ImageDraft(ToolInput):
    kind: Literal['roi_images']
    members: list[ImageReference] | None = None
    neighborhood: int | None = None
    sampling_stride: Annotated[int, Field(ge=1)] | None = None
    max_per_class: Annotated[int, Field(ge=1)] | None = None
    sampling_seed: Annotated[int, Field(ge=0, le=2**32-1)] | None = None
    wavelength_unit: Literal['nm', 'um'] | None = None
    mapping_window_nm: FiniteFloat | None = None
    nearest_tolerance_nm: FiniteFloat | None = None
    quality: QualityDraft | None = None
    evaluation_unit: Literal['center_pixel'] | None = None


class SGDraft(ToolInput):
    op: Literal['savgol']
    window: int | None = None
    polyorder: int | None = None
    derivative: int | None = None
    delta_nm: FiniteFloat | None = None
    mode: Literal['interp', 'mirror', 'constant', 'nearest', 'wrap'] | None = None


class ModelDraft(ToolInput):
    kind: Literal["plsda", "svm", "rf"] | None = None
    n_components: int | None = None
    scale: bool | None = None
    max_iter: int | None = Field(default=None, description='PLS-DA 的正整数迭代上限，或 SVM 的迭代上限（100–1000000，默认 20000）。')
    tol: FiniteFloat | None = None

    kernel: Literal["linear", "rbf"] | None = None
    C: Annotated[FiniteFloat, Field(gt=0)] | None = None
    gamma: Literal["scale", "auto"] | Annotated[FiniteFloat, Field(gt=0)] | None = None
    class_weight: Literal["balanced"] | None = None
    n_estimators: Annotated[int, Field(ge=1, le=1000)] | None = None
    max_depth: Annotated[int, Field(ge=1)] | None = None
    min_samples_leaf: Annotated[int, Field(ge=1)] | None = None
    random_state: Annotated[int, Field(ge=0, le=2**32 - 1)] | None = None


class PCADraft(ToolInput):
    op: Literal['pca']
    n_components: int | None = None


class ClassName(ToolInput):
    label: int
    name: Reference


class ArchiveAxis(ToolInput):
    kind: Literal['archive']
    role: Literal['train', 'test']


class CropAxis(ToolInput):
    kind: Literal['crop']
    start_nm: FiniteFloat
    stop_nm: FiniteFloat

    @model_validator(mode='after')
    def increasing(self):
        if self.start_nm >= self.stop_nm:
            raise ValueError('裁剪终点须大于起点')
        return self


class UnappliedRequest(ToolInput):
    topic: Literal['wavelength_crop', 'wavelength_grid', 'savgol', 'preprocessing', 'sampling', 'split', 'metrics', 'other']
    requested: Annotated[str, Field(min_length=1, max_length=300, description='用户请求摘要，省略本地路径')]
    reason: Annotated[str, Field(min_length=1, max_length=300)]

    @model_validator(mode='after')
    def path_free_feedback(self):
        from spectrumagent.experiments.conversation import PATHS
        if any(PATHS.search(value) or '\\\\' in value for value in (self.requested, self.reason)):
            raise ValueError('未生效项的摘要与原因须省略本机路径')
        return self


class GridAxis(ToolInput):
    kind: Literal['grid']
    start_nm: FiniteFloat
    stop_nm: FiniteFloat
    step_nm: Annotated[FiniteFloat, Field(gt=0)]
    method: Literal['linear', 'spline'] | None = None


class BandSelectDraft(ToolInput):
    op: Literal['band_select']
    method: Literal['vip', 'spa'] | None = None
    top_k: Annotated[int, Field(ge=2)] | None = None
    threshold: Annotated[FiniteFloat, Field(gt=0)] | None = None
    n_components: Annotated[int, Field(ge=1)] | None = None


PreprocessingStep = Annotated[Union[SGDraft, L2, Center, Standard, SNV, PCADraft, Absorbance, MSC, Continuum, BandSelectDraft], Field(discriminator='op')]


class PreprocessingEdit(ToolInput):
    action: Literal['update', 'insert', 'remove', 'append']
    index: Annotated[int, Field(ge=1, description='从 1 开始的步骤序号；append 时可省略')] | None = None
    step: PreprocessingStep | None = Field(default=None, description='修改同一算子时合并参数；换成另一算子时替换该步')

    @model_validator(mode='after')
    def step_required(self):
        if self.action == 'append':
            if self.index is not None:
                raise ValueError('末尾追加无需提供步骤序号')
        elif self.index is None:
            raise ValueError('修改、插入或删除须提供步骤序号')
        if (self.step is None) != (self.action == 'remove'):
            raise ValueError('修改、插入或追加须提供步骤，删除只需要序号')
        return self


class DraftUpdate(ToolInput):
    expected_revision: Annotated[int, Field(ge=0)]
    reset: bool = False
    name: str | None = None
    train: Annotated[Union[ArchiveDraft, ImageDraft], Field(discriminator='kind')] | None = None
    test: Annotated[Union[ArchiveDraft, ImageDraft], Field(discriminator='kind')] | None = None
    classes: list[ClassName] | None = None
    preprocessing: list[PreprocessingStep] | None = None
    preprocessing_edit: PreprocessingEdit | None = None
    preprocessing_edits: Annotated[list[PreprocessingEdit], Field(min_length=1)] | None = None
    model: ModelDraft | None = None
    axis: Annotated[Union[ArchiveAxis, GridAxis, CropAxis], Field(discriminator='kind')] | None = None
    unapplied_requests: list[UnappliedRequest] | None = None
    advice: Annotated[str, Field(min_length=1, max_length=600, description='用户边改参边提问或请教缺项建议时的简明回复，禁止含本机路径，不可代替用户写入未确认参数')] | None = None
    additional_metrics: list[Metric] | None = None
    test_usage: Literal['independent_test', 'development_regression'] | None = None
    sample_evaluation: SampleDefinition | None = None

    @model_validator(mode='after')
    def one_preprocessing_operation(self):
        modes = (self.preprocessing_edit is not None, self.preprocessing_edits is not None,
                 'preprocessing' in self.model_fields_set, self.reset)
        if sum(modes) > 1:
            raise ValueError('单项编辑、批量编辑、替换预处理清单和重置只能选一种')
        if self.advice:
            from spectrumagent.experiments.conversation import PATHS
            if PATHS.search(self.advice) or '\\\\' in self.advice:
                raise ValueError('参数建议须省略本机路径')
        return self


CsvRef = Annotated[str, Field(pattern=r'^S[1-9][0-9]{0,8}$')]
ColumnRef = Annotated[str, Field(pattern=r'^C[1-9][0-9]{0,8}$')]


class CsvProbe(ToolInput):
    source_ref: CsvRef
    encoding: Literal['utf-8-sig','gb18030'] | None = None
    delimiter: Literal[',','\t',';'] | None = None
    header_row: Annotated[int, Field(ge=0)] | None = None


class CsvImportDraft(CsvProbe):
    name: Annotated[str, Field(min_length=1,max_length=100)] | None = None
    feature_col_start: ColumnRef | None = None
    feature_col_end: ColumnRef | None = None
    feature_col_refs_json: str | None = None
    target_col_ref: ColumnRef | None = None
    unlabeled_confirmed: bool | None = None
    sample_col_ref: ColumnRef | None = None
    batch_col_ref: ColumnRef | None = None
    source_col_ref: ColumnRef | None = None
    wavelength_unit: Literal['nm','um','µm','μm'] | None = None
    values_stage: Literal['raw_dn','reflectance','absorbance','preprocessed','unknown'] | None = None
    values_quantity: Literal['dn','reflectance','absorbance','intensity','transformed','unknown'] | None = None
    values_unit: Annotated[str, Field(min_length=1,max_length=160,pattern=r'^[^\x00-\x1f\x7f]+$')] | None = None
    ordinary_without_complete_batches: bool | None = None
    next_intent: Literal['training','inference'] | None = None

    @model_validator(mode='after')
    def disjoint_options(self):
        if self.feature_col_refs_json is not None and (self.feature_col_start or self.feature_col_end):
            raise ValueError('请选择区间或列清单之一')
        if self.unlabeled_confirmed and self.target_col_ref:
            raise ValueError('有目标列与无标签声明不能同时指定')
        return self


class InspectInput(ToolInput):
    source_ref: Reference


class HistoryPage(ToolInput):
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=20)] = 10


class SelectExperiment(ToolInput):
    experiment_id: Reference


class CompareExperiments(ToolInput):
    first_id: Reference
    second_id: Reference


class WorkspaceSplit(ToolInput):
    test_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(min_length=1)]


class CsvSplit(ToolInput):
    test_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(min_length=1)] | None = None
    test_fraction: Annotated[FiniteFloat, Field(gt=0, lt=1)] | None = None
    seed: Annotated[int, Field(ge=0, le=2**32-1)] = 42
    test_table_id: Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')] | None = None

    @model_validator(mode='after')
    def one_method(self):
        if sum(value is not None for value in (self.test_numbers, self.test_fraction, self.test_table_id)) != 1:
            raise ValueError('请选择且仅选择测试分组、测试比例或第二张项目 CSV。')
        return self


def csv_split(dialogue, args):
    from spectrumagent.experiments.csv_training import split_csv

    return split_csv(dialogue, dialogue.service.paths, owner_session.get(), **args.model_dump())


def workspace_split(dialogue, args):
    from spectrumagent.experiments.workspace_training import split

    return split(dialogue, owner_session.get(), args.test_numbers)


def study_prepare(dialogue, args):
    owner, turn = owner_session.get(), owner_turn.get()
    if not owner or not turn:
        raise DataError('STUDY_CONFIRMATION_REQUIRED', '缺少当前会话回合，无法生成寻优确认方案。')
    try:
        reply, card = dialogue.study.prepare_structured(owner, turn, args, structured=True)
    except ValidationError:
        raise DataError('STUDY_PREPARE_INVALID', '请核对训练输入、波长轴、类别定义与实物评价参数。') from None
    except DataError as error:
        raise DataError('STUDY_PREPARE_INVALID', dialogue.redact(owner, error.payload.detail)) from None
    except ValueError as error:
        raise DataError('STUDY_PREPARE_INVALID', dialogue.redact(owner, str(error))) from None
    except (OSError, KeyError, TypeError):
        raise DataError('STUDY_PREPARE_INVALID', '寻优来源无法读取，请核对训练草稿或归档实验。') from None
    return {**card, 'study_reply': dialogue.redact(owner, reply)}


def register_experiments(registry, dialogue):
    registry.experiment_dialogue = dialogue
    from ..sample_evaluation import register as register_sample_evaluation
    register_sample_evaluation(registry, dialogue)
    from .inference import register_inference
    register_inference(registry,dialogue.inference)
    registry.register('experiments.history_list', HistoryPage,
                      '分页列出跨应用重启保留的显式训练测试实验；仅返回编号、状态与指标摘要，无路径和谱值',
                      lambda args: dialogue.history_list(args.offset, args.limit))
    registry.register('experiments.history_select', SelectExperiment,
                      '根据已列出的真实实验编号，在本会话选中历史实验并展示原始保存结果；不启动训练或推理',
                      lambda args: dialogue.select(owner_session.get(), args.experiment_id))
    registry.register('experiments.history_compare', CompareExperiments,
                      '并列核对两个成功实验的指标和输入、划分、评价单位一致性；口径不同不可直接判断优劣，不自动选参',
                      lambda args: dialogue.compare(args.first_id, args.second_id))
    def get_draft(_):
        owner = owner_session.get()
        from ..llm import _json
        from ..single_loop import draft_metadata
        return {key: _json(value) if isinstance(value, (dict, list)) else value
                for key, value in draft_metadata(dialogue, owner).items()}

    registry.register('experiments.draft_get', NoArguments,
                      '读取本会话的训练测试实验草稿、修订号、方案与待补字段',
                      get_draft)
    registry.register('experiments.workspace_split', WorkspaceSplit,
                      '按当前工作台草稿的图片清单编号设置完整测试集，其余图片留作训练。只改划分，不训练或寻优。',
                      lambda args: workspace_split(dialogue, args))
    registry.register('experiments.csv_split', CsvSplit,
                      '仅对当前项目 CSV 草稿划分测试集。指定分组编号、0 到 1 之间的比例或另一张已知项目表 ID。不会训练。',
                      lambda args: csv_split(dialogue, args))
    registry.register('experiments.study_prepare', StudySpec,
                      '仅生成待确认的训练集寻优预览。发起用 edit=false，调整用 edit=true 且只传变化项，始终由用户另行确认。',
                      lambda args: study_prepare(dialogue, args))
    registry.register('experiments.csv_probe', CsvProbe, '只读核对 S 引用的 CSV，返回结构摘要和待确认列',
                      lambda args: dialogue.csv_import.inspect(owner_session.get(), args))
    registry.register('experiments.csv_import_draft', CsvImportDraft, '增量更新 CSV 导入审阅卡，只填用户明确的声明，不发布',
                      lambda args: dialogue.csv_import.inspect(owner_session.get(), args, draft=True))
    registry.register('experiments.input_inspect', InspectInput,
                      '检查用户提供的输入源引用；只返回文件类型、NPZ字段及维度，不返回谱值、路径或材质猜测',
                      lambda args: dialogue.inspect(owner_session.get(), args.source_ref))
    registry.register('experiments.draft_update', DraftUpdate,
                      '增量保存用户明确给出的实验信息，不启动计算。局部改预处理用 preprocessing_edit 或按序提交 preprocessing_edits；'
                      'preprocessing 和 classes 整组替换，仅用于明确提供整组时。'
                      'SG缺参允许留空以便追问。改变步骤时保留已确认参数，reset仅用于用户要求新实验。',
                      lambda args: dialogue.update(owner_session.get(), args, resume_focused=True))
