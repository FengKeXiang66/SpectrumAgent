"""Typed conversational patches; spectra and local paths stay in the service."""
from typing import Annotated, Literal, Union

from pydantic import Field, FiniteFloat, ValidationError, field_validator, model_validator

from . import ToolInput, NoArguments, Reference
from ..tool_context import owner_session, owner_turn, request_control, experiment_inputs
from spectrumagent.data import DataError
from spectrumagent.experiments.data_profile import MAX_CAP, SourceKind
from spectrumagent.experiments.schema import Absorbance, Comparison, CNNChannels, CNNKernels, Center, Continuum, DraftAdvice, L2, MSC, Metric, RegionMethod, SampleDefinition, SNV, Standard, StudySpec, WavelengthInterval


ExperimentId = Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]


class DataProfileQuery(ToolInput):
    source_kind: SourceKind | None = None
    table_id: ExperimentId | None = None

    @model_validator(mode='after')
    def table_source_matches(self):
        if self.table_id and self.source_kind not in (None, 'project_csv'):
            raise ValueError('仅项目 CSV 可指定表编号')
        return self


class ProfileSamplingQuery(DataProfileQuery):
    cap_per_class: int | None = Field(default=None, strict=True, ge=1, le=MAX_CAP,
        description='仅本次体检的每类无放回抽样上限，默认20000，不足取全部。仅调整上限时省略来源，沿用本会话上次体检的表、当前训练侧或已保存标注。')


class AdviceOnly(ToolInput):
    advice: DraftAdvice | None = None


class DraftResume(AdviceOnly):
    archive_id: ExperimentId | None = Field(
        default=None,
        description='仅当用户明确指定要恢复的归档实验编号时传入；默认省略，按当前会话训练方案或同源归档解析。',
    )
    revision: Annotated[int, Field(ge=1)] | None = Field(
        default=None,
        description='仅当用户或恢复按钮明确指定要恢复的训练修订号时传入。',
    )


SINGLE = dict(expected_revision=1, preprocessing=['snv'], model=dict(kind='lda'))
GRID_HELP = '并列组合用 comparison，sg1 为 SG 一阶导（默认 5/2），lda 为收缩 LDA。'
SINGLE_HELP = ('缩减为 SNV 和收缩 LDA 用 {"expected_revision":1,"preprocessing":["snv"],"model":{"kind":"lda"}}，'
               '替换修订号，省略 comparison 和 SG 的 window、polyorder。')


class CsvTrainingPrepare(AdviceOnly):
    continue_planning: bool = Field(default=False, strict=True,
        description='兼容旧调用，保存后均可继续改参。')
    comparison: Comparison | None = Field(default=None, description=GRID_HELP + ' 非等距轴含SG时全范围等点数线性重采样。',
        examples=[dict(preprocessing=['sg1', 'snv'], models=['lda', 'svm'])])
    table_id: ExperimentId
    test_table_id: ExperimentId | None = None
    test_fraction: Annotated[FiniteFloat, Field(gt=0, lt=1, strict=True)] | None = Field(
        default=None, description='测试占比小数，与测试表互斥。分类普通表按行分层随机；仅明确映射的样品、来源或批次按组留出，每类须覆盖多组。')
    seed: Annotated[int, Field(strict=True, ge=0, le=2**32-1)] | None = None

    @model_validator(mode='after')
    def check_partition(self):
        if self.test_table_id is not None and self.test_fraction is not None:
            raise ValueError('只能指定独立测试表或测试比例之一。')
        if self.seed is not None and self.test_fraction is None:
            raise ValueError('随机种子仅用于按比例划分，请指定测试比例。')
        return self


class RunRequest(ToolInput):
    flow: Literal['training', 'inference']
    expected_revision: Annotated[int, Field(ge=1, strict=True)]



class StudyResultQuery(ToolInput):
    study_id: ExperimentId | None = None
    limit: Annotated[int, Field(ge=1, le=20)] = 10
    show_card: bool = False


class ContinueEdit(AdviceOnly):
    continue_planning: bool = Field(default=False, strict=True,
        description='同一请求还明确要求修改参数时，按返回的修订继续配置，不启动任务。')


class StudyAdoptDraft(ContinueEdit):
    study_id: ExperimentId | None = None
    candidate_id: Annotated[int, Field(ge=1, strict=True)] | None = None
    rank: Annotated[int, Field(ge=1, strict=True)] | None = None
    rank_by: Literal['archive', 'precision', 'recall'] | None = None
    n_components: Annotated[int, Field(ge=1, strict=True)] | None = None


class ReuseBands(ToolInput):
    source: Literal['key_bands', 'frozen_bands', 'diff_bands']
    source_id: ExperimentId
    top_n: Annotated[int, Field(ge=2, le=256)] | None = None
    tolerance_nm: Annotated[FiniteFloat, Field(ge=0)] = 1.0

    @model_validator(mode='after')
    def ranking_count(self):
        if (self.source == 'frozen_bands') != (self.top_n is None):
            raise ValueError('关键或差异波段须指定前 N 个，冻结入选波段须整组使用。')
        return self


class ArchiveDraft(ToolInput):
    kind: Literal['npz']
    source_refs: list[Reference] | None = None
    spectra_key: str | None = None
    labels_key: str | None = None
    wavelengths_key: str | None = None
    wavelength_unit: Literal['nm', 'um'] | None = None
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


class ImageExtraction(ToolInput):
    neighborhood: int | None = None
    sampling_stride: Annotated[int, Field(ge=1)] | None = None
    non_overlapping: bool | None = None
    max_per_class: Annotated[int, Field(ge=1)] | None = None
    sampling_seed: Annotated[int, Field(ge=0, le=2**32-1)] | None = None
    wavelength_unit: Literal['nm', 'um'] | None = None
    mapping_window_nm: FiniteFloat | None = None
    nearest_tolerance_nm: FiniteFloat | None = None
    quality: QualityDraft | None = None
    region_method: RegionMethod | None = None
    erosion_radius: Annotated[int, Field(ge=1)] | None = None
    evaluation_unit: Literal['center_pixel','region'] | None = None


class ImageDraft(ImageExtraction):
    kind: Literal['roi_images']
    members: list[ImageReference] | None = None


SG_OPERATIONS = {'smooth': 0, 'first_derivative': 1, 'second_derivative': 2}


class SGDraft(ToolInput):
    """新增默认平滑，局部更新省略导数时沿用原阶数。"""
    op: Literal['savgol']
    window: int | None = None
    polyorder: int | None = Field(default=None, description='局部拟合多项式的阶数。二阶平滑取 2。')
    derivative: Annotated[int, Field(ge=0, le=2)] | None = Field(default=None, description='求导次数独立于多项式阶数。平滑取 0，一阶或二阶导数取 1 或 2。')
    delta_nm: FiniteFloat | None = None
    mode: Literal['interp', 'mirror', 'constant', 'nearest', 'wrap'] | None = None

    @field_validator('derivative', mode='before')
    @classmethod
    def operation_order(cls, value):
        # Accept semantic values from earlier model calls.
        return SG_OPERATIONS.get(value, value) if isinstance(value, str) else value


class ModelDraft(ToolInput):
    solver: Literal['lsqr'] | None = None
    shrinkage: Literal['auto'] | None = None
    epsilon: Annotated[FiniteFloat, Field(ge=0)] | None = None
    kind: Literal["plsda", "lda", "svm", "rf", "cnn1d","plsr","svr","rfr"] | None = None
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

    epochs: Annotated[int, Field(ge=1, le=500)] | None = None
    conv_channels: CNNChannels | None = None
    kernel_sizes: CNNKernels | None = None
    dropout: Annotated[FiniteFloat, Field(ge=0., le=.7)] | None = None
    batch_size: Annotated[int, Field(ge=4, le=1024)] | None = None
    learning_rate: Annotated[FiniteFloat, Field(gt=0., le=1.)] | None = None
    weight_decay: Annotated[FiniteFloat, Field(ge=0., le=.1)] | None = None
    device: Literal["auto", "cpu", "cuda"] | None = None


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
    """只保留范围内已有通道，不改变采样位置。续改等距网格起止点请使用 grid。"""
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
        from spectrumagent.experiments.language import PATHS
        if any(PATHS.search(value) or '\\\\' in value for value in (self.requested, self.reason)):
            raise ValueError('未生效项的摘要与原因须省略本机路径')
        return self


class ImageGrid(ToolInput):
    """等距网格。续改范围时沿用 current_grid 的步长和方法，以新起点对齐采样。"""
    kind: Literal['grid']
    start_nm: FiniteFloat
    stop_nm: FiniteFloat
    step_nm: Annotated[FiniteFloat, Field(gt=0)]


class GridAxis(ImageGrid):
    method: Literal['linear', 'spline'] | None = Field(default=None, description='仅项目 CSV，首次默认 linear。')


class BandSelectDraft(ToolInput):
    op: Literal['band_select']
    method: Literal['vip', 'spa', 'explicit'] | None = None
    wavelengths_nm: list[FiniteFloat] | None = None
    tolerance_nm: Annotated[FiniteFloat, Field(ge=0)] | None = None
    top_k: Annotated[int, Field(ge=2)] | None = None
    threshold: Annotated[FiniteFloat, Field(gt=0)] | None = None
    n_components: Annotated[int, Field(ge=1)] | None = None


class BandAggregateDraft(ToolInput):
    op: Literal['band_aggregate']
    mode: Literal['count', 'width_nm', 'intervals'] | None = None
    reducer: Literal['mean', 'median'] | None = None
    target_bands: Annotated[int, Field(ge=2)] | None = None
    width_nm: Annotated[FiniteFloat, Field(gt=0)] | None = None
    start_nm: FiniteFloat | None = None
    stop_nm: FiniteFloat | None = None
    intervals: list[WavelengthInterval] | None = None


PreprocessingStep = Annotated[Union[SGDraft, L2, Center, Standard, SNV, PCADraft, Absorbance, MSC, Continuum, BandSelectDraft, BandAggregateDraft], Field(discriminator='op')]


class PreprocessingEdit(ToolInput):
    action: Literal['update', 'insert', 'remove', 'append', 'move']
    index: Annotated[int, Field(ge=1, description='从 1 开始的步骤序号；append 时不传')] | None = None
    to_index: Annotated[int, Field(ge=1, description='仅 move 使用，目标步骤序号（从 1 开始）')] | None = None
    step: PreprocessingStep | None = Field(default=None, description='修改同一算子时合并参数；换成另一算子时替换该步')

    @model_validator(mode='after')
    def step_required(self):
        if self.action == 'append':
            if self.index is not None or self.to_index is not None:
                raise ValueError('末尾追加无需提供步骤序号')
        elif self.action == 'move':
            if self.index is None or self.to_index is None or self.step is not None:
                raise ValueError('调整顺序须提供原序号 index 和目标序号 to_index，且无需传 step')
            return self
        elif self.index is None or self.to_index is not None:
            raise ValueError('修改、插入或删除须提供步骤序号，无需目标序号')
        if (self.step is None) != (self.action == 'remove'):
            raise ValueError('修改、插入或追加须提供步骤，删除只需要序号')
        return self


class DraftUpdate(ToolInput):
    model_config = dict(json_schema_extra={'description': SINGLE_HELP, 'examples': [SINGLE]})
    comparison: Comparison | None = Field(default=None, description=GRID_HELP + '与单配置或局部编辑互斥。')
    task_type: Literal['classification','regression'] | None = None
    target_name: str | None = None
    target_unit: str | None = None
    expected_revision: Annotated[int, Field(ge=0)]
    reset: bool = False
    undo: bool = Field(
        default=False,
        description='仅当用户明确要求撤销上一步训练方案修改时设为 true，恢复上一版已保存方案；不可与其他修改字段或 reset 同传。',
    )
    name: str | None = None
    train: Annotated[Union[ArchiveDraft, ImageDraft], Field(discriminator='kind')] | None = None
    test: Annotated[Union[ArchiveDraft, ImageDraft], Field(discriminator='kind')] | None = None
    classes: list[ClassName] | None = None
    preprocessing: list[PreprocessingStep] | None = Field(default=None,
        description='完整处理链，SNV 可简写为 "snv"。清空传 []。SG 用 polyorder（局部拟合多项式阶数）和 derivative（求导次数）。')
    replace_preprocessing: bool = Field(default=False, description='替换已有非候选链时传 true。')
    preprocessing_edits: list[PreprocessingEdit] | None = Field(default=None, min_length=1,
        description='按序增删改或移动，单步也传列表。与完整处理链互斥。')
    model: ModelDraft | None = None
    axis: Annotated[Union[ArchiveAxis, GridAxis, CropAxis], Field(discriminator='kind')] | None = None
    unapplied_requests: list[UnappliedRequest] | None = None
    advice: DraftAdvice | None = None
    additional_metrics: list[Metric] | None = None
    test_usage: Literal['independent_test', 'development_regression', 'none'] | None = Field(
        default=None,
        description='仅当用户明确要求设为“严格独立测试(independent_test)”、“开发验证(development_regression)”或“不设测试集(none)”时填写；普通整图划分或常规改参须省略，工作台草稿会按独立性审计自动确定用途。',
    )
    sample_evaluation: SampleDefinition | None = None
    test_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(max_length=1000)] | None = Field(
        default=None,
        description='仅工作台草稿使用：直接按整图编号指定测试图片（除仅推理外其余训练），可与预处理、模型、波段、取谱同次原子更新。',
    )
    inference_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(max_length=1000)] | None = Field(
        default=None, description='工作台整图仅推理编号全集，与训练和测试隔离。省略保留，[] 显式清空。可同时指定 test_numbers。')
    isolation_goal: Literal['object', 'batch'] | None = Field(
        default=None,
        description='仅工作台草稿配合 test_numbers 使用：指定按实物或按批次隔离目标。',
    )

    @field_validator('preprocessing', mode='before',
                     json_schema_input_type=list[PreprocessingStep | Literal['snv']] | None)
    @classmethod
    def expand_steps(cls, value):
        if isinstance(value, list):
            return [dict(op='snv', ddof=1) if step == 'snv' else step for step in value]
        return value

    @model_validator(mode='before')
    @classmethod
    def legacy_step(cls, value):
        if isinstance(value, dict) and 'preprocessing_edit' in value:
            value = value.copy()
            step = value.pop('preprocessing_edit')
            if step is not None:
                if 'preprocessing_edits' in value:
                    raise ValueError('预处理修改请合并为一个 preprocessing_edits 列表')
                value['preprocessing_edits'] = [step]
        return value

    @model_validator(mode='after')
    def one_preprocessing_operation(self):
        if self.comparison and (self.preprocessing is not None or self.preprocessing_edits or self.model):
            raise ValueError('并列候选使用 comparison，单个配置使用 preprocessing 与 model，请勿同时指定。')
        if self.model and self.model.kind == 'lda':
            if self.model.solver is None:
                self.model.solver = 'lsqr'
            if self.model.shrinkage is None:
                self.model.shrinkage = 'auto'
        if self.undo and (self.model_fields_set - {'expected_revision', 'undo', 'advice'}):
            raise ValueError('撤销上一步修改须单独提交，不能同时修改其他参数或重置方案')
        if self.inference_numbers is not None and (self.reset or len(set(self.inference_numbers)) != len(self.inference_numbers)
                or set(self.inference_numbers).intersection(self.test_numbers or [])):
            raise ValueError('仅推理编号不能重复、与测试重叠或与重置方案同时提交')
        if self.test_numbers == [] and self.inference_numbers is None:
            raise ValueError('请指定测试图片编号，或同时明确仅推理清单')
        if self.test_numbers and self.test_usage == 'none':
            raise ValueError('同时指定测试图片编号时不能将测试用途设为 none')
        if self.isolation_goal is not None and not self.test_numbers:
            raise ValueError('仅指定 test_numbers 时可设置隔离目标')
        if 'preprocessing' in self.model_fields_set and self.preprocessing is None:
            raise ValueError('preprocessing 须为完整列表，清空时传 []')
        if self.replace_preprocessing and self.preprocessing is None:
            raise ValueError('replace_preprocessing=true 须同时提供完整的 preprocessing 列表（清空时传空列表 []）')
        if sum((self.preprocessing_edits is not None, self.preprocessing is not None, self.reset)) > 1:
            raise ValueError('编辑步骤、替换预处理清单和重置只能选一种')
        # Materialize defaults before review and execution. A partial update
        # must never turn an existing derivative into smoothing.
        edits = self.preprocessing_edits or []
        added = [edit.step for edit in edits if edit.action in ('append', 'insert')]
        for step in [*(self.preprocessing or []), *added]:
            if isinstance(step, SNV) and 'ddof' not in step.model_fields_set:
                step.ddof = 1
            if isinstance(step, SGDraft) and 'derivative' not in step.model_fields_set:
                step.derivative = 0
        return self


CsvRef = Annotated[str, Field(pattern=r'^S[1-9][0-9]{0,8}$')]
ColumnRef = Annotated[str, Field(pattern=r'^C[1-9][0-9]{0,8}$')]


class CsvProbe(ToolInput):
    source_ref: CsvRef
    encoding: Literal['utf-8-sig','gb18030'] | None = None
    delimiter: Literal[',','\t',';'] | None = None
    header_row: Annotated[int, Field(ge=0)] | None = None


class CsvImportDraft(CsvProbe):
    target_kind: Literal['classification','regression'] | None = None
    target_unit: str | None = None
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


class SpatialPreview(ToolInput):
    axis: Literal['vertical', 'horizontal'] | None = None
    position: Annotated[FiniteFloat, Field(gt=0, lt=1)] | None = None
    shift: Annotated[FiniteFloat, Field(gt=-1, lt=1)] | None = None
    basis: Literal['annotations', 'image'] | None = None
    test_side: Literal['before', 'after'] | None = None
    image_number: Annotated[int, Field(ge=1, description='仅微调单张图片分界线时传正整数图号；对全部图片统一分界时必须省略，切勿传字符串或数组。')] | None = None

    @model_validator(mode='after')
    def validate_move(self):
        if self.shift is not None and self.position is not None:
            raise ValueError('绝对位置和增量二选一')
        if self.image_number and (self.axis or self.test_side or self.basis):
            raise ValueError('单图微调仅支持位置')
        return self


class WorkspaceIdentity(ToolInput):
    number: int = Field(ge=1, description='当前草稿图片编号')
    region_id: str | None = Field(default=None, min_length=1, max_length=160, description='有效标注区域原始 ID，省略表示整图')
    object_id: str | None = Field(default=None, min_length=1, max_length=160, description='用户明确指定的实物编号，同物多图重复使用同一值')
    batch: str | None = Field(default=None, min_length=1, max_length=160, description='用户指定的采集批次')


class ParameterQuery(ToolInput):
    topic: Literal['model', 'preprocessing', 'extraction']
    model: Literal['rf', 'svm', 'plsda', 'cnn1d'] | None = None
    step: int | None = Field(default=None, ge=1, description='当前方案步骤，从1起。')
    op: Literal['savgol', 'pca', 'band_select', 'band_aggregate'] | None = None
    field: str | None = Field(default=None, pattern=r'^[A-Za-z][A-Za-z_0-9]{0,39}$')
    target: Literal['draft', 'candidate'] = 'draft'
    plan_ref: str | None = Field(default=None, pattern=r'^P[0-9a-f]{12}$')
    expected_revision: int | None = Field(default=None, ge=0)

    @model_validator(mode='after')
    def scope_matches(self):
        if (self.target == 'candidate') != (self.plan_ref is not None):
            raise ValueError('仅查询候选时须传有效 plan_ref。')
        if (self.model and self.topic != 'model' or
                (self.topic == 'preprocessing') != bool(self.step or self.op)):
            raise ValueError('按主题传模型或预处理步骤。')
        return self


class DraftGet(ToolInput):
    query: ParameterQuery | None = Field(default=None, description='工作台参数只读查询。省略时沿用草稿摘要。')


class PreviewBands(BandSelectDraft):
    tolerance_nm: FiniteFloat | None = None
    top_k: int | None = None
    threshold: FiniteFloat | None = None
    n_components: int | None = None


class PreviewEdit(PreprocessingEdit):
    step: Annotated[Union[SGDraft, L2, Center, Standard, SNV, PCADraft, Absorbance, MSC, Continuum,
                          PreviewBands, BandAggregateDraft], Field(discriminator='op')] | None = None


class WorkspaceExtraction(ToolInput):
    """Shared image settings only. Members and source metadata stay server-owned."""
    region_method: RegionMethod | None = None
    erosion_radius: int | None = None
    neighborhood: int | None = None
    sampling_stride: int | None = None
    non_overlapping: bool | None = None
    max_per_class: int | None = None
    sampling_seed: int | None = None


class PreviewModel(ModelDraft):
    # Keep numerical requests, even out of range, for validation with the full
    # classifier. A blocked card can then be corrected without losing other edits.
    C: FiniteFloat | None = None
    gamma: Literal['scale', 'auto'] | FiniteFloat | None = None
    n_estimators: int | None = None
    max_depth: int | None = None
    min_samples_leaf: int | None = None
    random_state: int | None = None
    epochs: int | None = None
    conv_channels: list[int] | None = None
    kernel_sizes: list[int] | None = None
    dropout: FiniteFloat | None = None
    batch_size: int | None = None
    learning_rate: FiniteFloat | None = None
    weight_decay: FiniteFloat | None = None


class WorkspaceChanges(ToolInput):
    extraction: WorkspaceExtraction | None = None
    preprocessing_edits: list[PreviewEdit] | None = Field(default=None, min_length=1, max_length=64)
    clear_preprocessing: bool = False
    model: PreviewModel | None = None
    restore: list[Literal['preprocessing', 'model', 'extraction']] = Field(default_factory=list,
        description='仅续改。将指定部分恢复为正式草稿值，再应用本轮增量。')

    @model_validator(mode='after')
    def consistent(self):
        if self.clear_preprocessing and self.preprocessing_edits:
            raise ValueError('清空和逐步修改预处理只能选一种。')
        if not (self.model or self.extraction or self.preprocessing_edits or self.clear_preprocessing or self.restore):
            raise ValueError('请明确要预检的参数或要恢复的部分。')
        return self


class WorkspaceSplitPreview(ToolInput):
    changes: WorkspaceChanges | None = Field(default=None, description='组合修改只传本轮变化，步骤按候选从1编号。')
    based_on: str | None = Field(default=None, pattern=r'^P[0-9a-f]{12}$',
        description='续改或放弃使用 pending_image_preview.plan_ref，省略划分时继承该候选。')
    expected_revision: int | None = Field(default=None, ge=0)
    # Keep integer range/empty-set errors in the service so it can return
    # corrections against this session's actual selection.
    test_numbers: list[int] | None = Field(default=None, description='固定整图留出，完整测试编号数组，其余训练，绝不自动挪动。')
    mode: Literal['images', 'audit', 'mapping', 'group', 'keep', 'discard'] | None = Field(default=None,
        description='audit 审计现状和缺号；mapping 录入预览；group 按不可拆分组试算；images 固定编号；keep 保持正式划分；discard 仅放弃候选。')
    goal: Literal['object', 'batch'] | None = Field(default=None, description='object 实物隔离，batch 同时隔离批次。默认沿用草稿。')
    declaration: Literal['single', 'distinct'] | None = Field(default=None,
        description='仅映射。single 每张图仅一个实物但跨图身份未知；distinct 用户明确声明每图对应不同实物。')
    same_numbers: Annotated[list[int], Field(min_length=2, max_length=4096)] | None = Field(default=None,
        description='仅用户明确这些整图是同一件实物时传入。复用唯一已有编号，否则预览新编号。')
    rows: list[WorkspaceIdentity] = Field(default_factory=list, max_length=4096)
    fraction: FiniteFloat = Field(default=.2, gt=0, lt=1, description='group 模式目标测试组比例，优先保留训练类别。')
    seed: int = Field(default=42, ge=0, le=2**32-1)

    @model_validator(mode='after')
    def consistent(self):
        mode = self.mode or ('images' if self.test_numbers is not None else
                             'keep' if self.changes or self.based_on else 'audit')
        if mode == 'discard' and (not self.based_on or self.changes):
            raise ValueError('请单独指定要放弃的预览引用。')
        if mode in ('audit', 'mapping') and (self.changes or self.based_on):
            raise ValueError('审计现状和录入映射与参数预检分开执行。')
        if mode in ('keep', 'discard') and self.goal:
            raise ValueError('请在明确划分时指定隔离目标。')
        if mode == 'keep' and not (self.based_on or self.changes):
            raise ValueError('保持划分时请指定参数或候选。')
        if self.changes and self.changes.restore and not self.based_on:
            raise ValueError('恢复部分原参数须引用当前候选。')
        if (mode == 'images') != (self.test_numbers is not None):
            raise ValueError('指定图片只能用 images 模式，不能同时自动分组。')
        if self.same_numbers and (self.rows or self.declaration):
            raise ValueError('同一实物声明请单独预览。')
        if (self.rows or self.declaration or self.same_numbers) and mode != 'mapping' or mode == 'mapping' and self.goal:
            raise ValueError('映射与划分目标分开预览。')
        if mode != 'group' and (self.fraction != .2 or self.seed != 42):
            raise ValueError('比例和种子只用于自动分组试算。')
        return self


class WorkspaceSplit(ToolInput):
    goal: Literal['object', 'batch'] | None = Field(default=None, description='仅固定图片可指定，默认沿用草稿隔离目标。')
    spatial: SpatialPreview | None = Field(
        default=None,
        description='图内空间分界线预览参数（仅预览，不改草稿）。全批统一分界传 axis、position（或 shift）、test_side，并省略 image_number。',
    )
    test_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(min_length=1)] | None = None
    region_test_fraction: Annotated[float, Field(gt=0, lt=1)] | None = None
    seed: Annotated[int, Field(ge=0, le=2**32-1)] = 42

    @model_validator(mode='after')
    def one_method(self):
        if self.goal and self.test_numbers is None:
            raise ValueError('图内留出只作开发验证，不能指定独立评价目标。')
        if sum(v is not None for v in (self.test_numbers, self.region_test_fraction, self.spatial)) != 1:
            raise ValueError('请选择测试图片编号、图内随机比例或空间分界线预览。')
        return self


class ArchiveSplit(AdviceOnly):
    task_type: Literal['classification','regression'] | None = None
    target_name: str | None = None
    target_unit: str | None = None
    source_ref: Reference
    spectra_key: str
    labels_key: str
    wavelengths_key: str
    wavelength_unit: Literal['nm', 'um']
    groups_key: str | None = None
    test_fraction: Annotated[FiniteFloat, Field(ge=0.05, le=0.5)]
    split_mode: Literal['tail', 'random'] = 'tail'
    seed: Annotated[int, Field(ge=0, le=2**32-1)] = 42
    input_stage: Literal['spectra', 'neighborhood_mean'] = 'spectra'
    neighborhood: Annotated[int, Field(ge=1)] = 1
    evaluation_unit: Literal['spectrum', 'center_pixel'] = 'spectrum'

    @model_validator(mode='after')
    def stage_matches(self):
        if self.neighborhood % 2 != 1 or (self.input_stage == 'spectra' and self.neighborhood != 1):
            raise ValueError('空间邻域须为正奇数，未做空间均值的光谱只支持单谱。')
        return self


class CsvSplit(ToolInput):
    test_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(min_length=1)] | None = None
    test_fraction: Annotated[FiniteFloat, Field(gt=0, lt=1)] | None = Field(
        default=None, description='普通分类表按行分层随机，已确认分组的表按组防泄漏。')
    seed: Annotated[int, Field(ge=0, le=2**32-1)] = 42
    test_table_id: Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')] | None = None
    test_tail_per_class: Annotated[int, Field(ge=1, le=100000)] | None = Field(
        default=None, description='每个类别按原表行顺序取末尾 N 行作测试，其余训练；仅无分组字段的分类项目表可用。')

    @model_validator(mode='after')
    def one_method(self):
        if sum(value is not None for value in
               (self.test_numbers, self.test_fraction, self.test_table_id, self.test_tail_per_class)) != 1:
            raise ValueError('请选择且仅选择测试分组、测试比例、第二张项目 CSV 或每类末尾行数之一。')
        return self


def csv_split(dialogue, args):
    from spectrumagent.experiments.csv_training import split_csv

    return split_csv(dialogue, dialogue.service.paths, owner_session.get(), **args.model_dump())


def archive_split(dialogue, args):
    from spectrumagent.experiments.archive_split import prepare

    control = request_control.get()
    return prepare(dialogue, owner_session.get(), args, check=control.check if control else None)


def _edit():
    context = experiment_inputs.get()
    if not context or not context.edit or not context.edit.used:
        raise DataError('OPERATION_NOT_AUTHORIZED', '请先核实本次实验修改。')
    return context.edit


def workspace_split_preview(dialogue, args):
    from spectrumagent.experiments.image_preview import preview

    control = request_control.get()
    if args.mode == 'discard':
        _edit()
    card = preview(dialogue, owner_session.get(), check=control.check if control else None,
                   **args.model_dump(mode='json', exclude_unset=True))
    # A failed reference/version check must not become the latest successful receipt.
    if card.get('issue_code') and 'split_details_json' not in card and (args.mode == 'discard' or card['issue_code'] != 'INVALID_SPLIT'):
        raise DataError(card['issue_code'], card['issue'])
    return card


def workspace_split(dialogue, args):
    from spectrumagent.experiments.workspace_training import split

    if args.spatial:
        from spectrumagent.experiments.spatial_split import preview
        return preview(dialogue, owner_session.get(), args.spatial.model_dump(exclude_none=True))
    return split(dialogue, owner_session.get(), args.test_numbers, region_test_fraction=args.region_test_fraction, seed=args.seed,
                 goal=args.goal, authorize=_edit().verify, checkpoint=_edit().checkpoint_draft)


def study_prepare(dialogue, args):
    owner, turn = owner_session.get(), owner_turn.get()
    if not owner or not turn:
        raise DataError('STUDY_CONFIRMATION_REQUIRED', '缺少当前会话回合，无法生成寻优确认方案。')
    try:
        reply, card = dialogue.study.prepare_structured(owner, turn, args, structured=True, verify=_edit().verify)
    except ValidationError:
        raise DataError('STUDY_PREPARE_INVALID', '请核对训练输入、波长轴、类别定义与实物评价参数。') from None
    except DataError as error:
        raise DataError('STUDY_PREPARE_INVALID', dialogue.redact(owner, error.payload.detail)) from None
    except ValueError as error:
        raise DataError('STUDY_PREPARE_INVALID', dialogue.redact(owner, str(error))) from None
    except (OSError, KeyError, TypeError):
        raise DataError('STUDY_PREPARE_INVALID', '寻优来源无法读取，请核对训练草稿或归档实验。') from None
    if args.advice:
        card['study_advice'] = dialogue.redact(owner, args.advice)
    return {**card, 'study_reply': dialogue.redact(owner, reply)}


def study_candidate_summary(row, target):
    summary = {key: row[key] for key in ('id', 'rank', 'sample_rank', 'name', 'model_label', 'n_components',
               'cv_f1', 'cv_precision', 'cv_recall', 'cv_accuracy', 'cv_rmse', 'cv_r2', 'error')
               if key in row}
    if 'error' not in row and row.get('cv_rmse') is not None:
        summary['metrics'] = f"交叉验证 RMSE {row['cv_rmse']:.4g}"
        if row.get('cv_r2') is not None:
            summary['metrics'] += f"，R² {row['cv_r2']:.4g}"
    elif 'error' not in row and 'cv_f1' in row:
        unit = '实物 pooled OOF' if target == 'sample' else '观测级 CV 折均值'
        summary['metrics'] = f"{unit} Macro-F1 {row['cv_f1']:.2%}"
        if row.get('cv_accuracy') is not None:
            summary['metrics'] += f"，准确率 {row['cv_accuracy']:.2%}"
    return summary


def register_experiments(registry, dialogue):
    from ..llm import _json
    from ..session_summary import session_summary

    def tables_list(_):
        import json
        from backend.database import connect_database
        from spectrumagent import projects
        from spectrumagent.api.registry import safe_name
        from spectrumagent.csv_store.store import safe_path, sha
        from spectrumagent.contracts.schema_v3 import DataModelV3
        from spectrumagent.experiments.csv_training import _group_kind

        with connect_database(dialogue.database) as db:
            projects.require(db, 'session', owner_session.get())
            project = projects.require_project(db, projects.current(db))
            rows = db.execute('SELECT id,document,created_at FROM spectral_table WHERE project_id=? ORDER BY created_at,id',
                              (project,)).fetchall()
        tables = []
        root = None
        for identifier, document, created in rows:
            record = json.loads(document)
            waves = record.get('wavelengths_nm')
            storage = record.get('storage_kind', 'legacy_readonly')
            target = record.get('target_kind')
            # sample_grouped only describes the sample column. Sources and
            # acquisition batches are independent partition keys.
            group_kind = None
            if storage == 'csv_v3' and record.get('metadata_sha256'):
                try:
                    root = root or dialogue.data_profiles.csv_store.root()
                    raw = safe_path(root, f'spectra/{identifier}/metadata.json').read_bytes()
                    if sha(raw) == record['metadata_sha256']:
                        metadata = DataModelV3.model_validate_json(raw)
                        target = metadata.targets.kind
                        group_kind = _group_kind(metadata.rows)
                except (DataError, OSError, ValueError, KeyError, TypeError):
                    pass
            item = {key: record.get(key) for key in ('n_samples', 'n_bands', 'stage', 'has_target', 'sample_grouped')}
            tables.append(dict(item, table_id=identifier, name=safe_name(record.get('name')), created_at=created,
                               storage_kind=storage, target_kind=target, group_kind=group_kind,
                               wavelength_range_nm=[min(waves), max(waves)] if waves else None))
        return {'tables_json': _json(tables), 'group_kind_note': 'group_kind 是源表分组标签类型，不表示已有测试表。'}

    def csv_training_prepare(args):
        from spectrumagent.experiments.csv_training import prepare_from_csv
        edit = _edit()
        revision = prepare_from_csv(dialogue, dialogue.service.paths, owner_session.get(), args.table_id,
                                    comparison=args.comparison,
                                    test_table_id=args.test_table_id, test_fraction=args.test_fraction,
                                    seed=args.seed if args.seed is not None else 42, verify=edit.verify,
                                    request_id=edit.tools.request_id)
        return {'draft_changed': True, 'draft_advice': args.advice, 'revision': revision}

    def draft_resume(args):
        owner = owner_session.get()
        edit = _edit()
        record = dialogue._read(owner)
        focus = dialogue.focus(owner)
        if not (args.archive_id or (record and record['document']) or (focus and focus[0] == 'experiment') or dialogue.selected(owner)):
            raise DataError('EXPERIMENT_DRAFT_REQUIRED', '当前会话没有可恢复的训练方案。请新建训练方案，或指定要作为起点的历史训练归档。')
        from ..draft_actions import resume_for_edit
        return {**resume_for_edit(dialogue, owner, archive_id=args.archive_id,
                                 expected_revision=args.revision, verify=edit.verify_resume), 'draft_advice': args.advice}

    def study_cancel(args):
        owner = owner_session.get()
        manager = dialogue.study
        with manager.lock:
            if manager.has_active(owner):
                raise DataError('STUDY_RUNNING', '后台寻优正在运行，可单独说“停止后台寻优”。')
            cancelled = manager.cancel_preview(owner, verify=_edit().verify)
        return {'cancelled_preview': cancelled, 'draft_advice': args.advice}

    def study_result(args):
        owner = owner_session.get()
        manager = dialogue.study
        state = manager.status(owner, args.study_id) if args.study_id else manager.latest(owner)
        if not state:
            return {'status': 'unavailable', 'answer': '当前会话尚无寻优任务。'}
        summary = {key: state[key] for key in ('study_id', 'status')}
        summary['show_card'] = args.show_card
        record = dialogue._read(owner)
        if (record and not record['active'] and record['run_status'] == 'idle'
                and state.get('revision') == record['revision'] and state['status'] not in ('queued', 'running')):
            from spectrumagent.experiments.conversation import RESUME_TRAINING
            summary['training_next_step'] = RESUME_TRAINING
        if state['status'] == 'succeeded':
            from ..experiment_context import redact_values
            from ..study_lineage import study_lineage
            result = manager.result(owner, state['study_id'])
            summary.update(study_lineage(dialogue, owner, state['study_id'], result))
            summary.update({key: result.get(key) for key in ('evaluation_target', 'scoring', 'best', 'recommended')})
            if result.get('goal'):
                summary['goal'] = dialogue.redact(owner, result['goal'])
            if result.get('component_upper_reached'):
                from spectrumagent.experiments.study import UPPER_BOUND_HINT
                summary['component_hint'] = UPPER_BOUND_HINT
            rows = [study_candidate_summary(row, result.get('evaluation_target')) for row in result['candidates'][:args.limit]]
            summary['candidates_json'] = _json(redact_values(rows, lambda value: dialogue.redact(owner, value)))
        return summary

    def study_adopt(args):
        owner = owner_session.get()
        manager = dialogue.study
        if not args.study_id or args.candidate_id is None:
            raise DataError('STUDY_CHOICE_INVALID', '请指定已核对的寻优任务和候选。')
        result = manager.adopt(owner, args.study_id, args.candidate_id, edit=_edit())
        if args.advice:
            result['draft_advice'] = dialogue.redact(owner, args.advice)
        return result

    def reuse_bands(args):
        from ..draft_actions import reuse_ranked_bands
        control = request_control.get()
        return reuse_ranked_bands(dialogue, owner_session.get(), args, check=control.check if control else None)

    def data_profile(args):
        control = request_control.get()
        return dialogue.data_profiles.run(owner_session.get(), args.source_kind, args.table_id,
                                          cap_per_class=args.cap_per_class, check=control.check if control else lambda: None)

    registry.experiment_dialogue = dialogue
    registry.register('experiments.session_summary', NoArguments,
                      '只读查询本会话待办、审批、运行和阻断。已关闭草稿不计待办。查询不会推进计划。',
                      lambda _: session_summary(dialogue, owner_session.get(), registry=registry))
    registry.register('experiments.data_profile', ProfileSamplingQuery,
                      '仅在用户明确要求时体检项目 CSV、已保存像元标注或当前训练草稿的训练侧。'
                      '用户指定项目 CSV 时传 table_id。仅调上限时沿用上次体检来源，否则未指定来源时优先当前训练草稿。返回分布、质量、距离和差异波段摘要，不训练。', data_profile)
    registry.register('experiments.tables_list', NoArguments,
                      '只读列出本项目光谱表及采样表的编号、目标和波长范围，不包含路径或光谱数据。', tables_list)
    registry.register('experiments.csv_training_prepare', CsvTrainingPrepare,
                      '从项目光谱表建立分类或回归草稿，可同时按比例划分或另指定测试表，不启动训练。', csv_training_prepare)
    registry.register('experiments.draft_cancel', AdviceOnly,
                      '只关闭或退出当前尚未提交的训练方案草稿，不删除历史归档，也不重置为空白草稿。停止后台训练须由用户单独提出，不能调用本工具。',
                      lambda args: {'cancelled_draft': dialogue.cancel(owner_session.get(), verify=_edit().verify)})
    registry.register('experiments.draft_resume', DraftResume,
                      '恢复当前原训练方案并重新审阅，可能使待确认寻优失效。不用于查看或采用候选。已完成的归档恢复后须先编辑；用户明确指定归档编号或修订号时对应传入 archive_id 或 revision。', draft_resume)
    registry.register('experiments.study_cancel', AdviceOnly,
                      '只取消本会话待确认的寻优预览。停止后台寻优须单独提出，不能调用本工具。', study_cancel)
    registry.register('experiments.study_result', StudyResultQuery,
                      '只读查询寻优、候选排名和本会话采纳记录，区分采纳、训练与成功推理。省略 study_id 查本会话最新任务。仅明确要求打开排行榜时传 show_card=true。', study_result)
    registry.register('experiments.reuse_bands', ReuseBands,
                      '用已保存波段更新训练草稿，不训练。key_bands、frozen_bands 用 experiment_id 派生方案；'
                      'diff_bands 用本会话 profile_id 的原始差异排名更新活跃方案。除冻结整组外须指定 top_n，容差默认 1 nm。', reuse_bands)
    registry.register('experiments.study_adopt', StudyAdoptDraft,
                      '明确采用后提交 study_id。编号用 candidate_id，名次用 rank（从1开始，默认归档顺序），'
                      '潜变量用 n_components。仅按用户指定的条件定位，替换训练草稿，不训练。', study_adopt)
    from ..sample_evaluation import register as register_sample_evaluation
    register_sample_evaluation(registry, dialogue)
    from .inference import register_inference
    register_inference(registry,dialogue.inference)
    registry.register('experiments.history_list', HistoryPage,
                      '分页列出跨应用重启保留的显式训练测试实验；仅返回编号、状态与指标摘要，无路径和谱值',
                      lambda args: dialogue.history_list(args.offset, args.limit))
    registry.register('experiments.history_select', SelectExperiment,
                      '查看模型成绩总览或打开历史报告，按真实实验编号切换焦点、展示整卡与简短总结并结束本轮。解释推理模型训练过程请用 experiments.explain_result(topic="inference")。',
                      lambda args: dialogue.select(owner_session.get(), args.experiment_id))
    registry.register('experiments.history_compare', CompareExperiments,
                      '并列核对两个成功实验的指标和输入、划分、评价单位一致性；口径不同不可直接判断优劣，不自动选参',
                      lambda args: dialogue.compare(args.first_id, args.second_id))
    def get_draft(args):
        owner = owner_session.get()
        if args.query:
            from spectrumagent.experiments.image_preview import query_parameters
            control = request_control.get()
            return query_parameters(dialogue, owner, args.query, check=control.check if control else None)
        from ..experiment_context import draft_metadata
        return {key: _json(value) if isinstance(value, (dict, list)) else value
                for key, value in draft_metadata(dialogue, owner).items()}

    def review(args):
        # Only the presenter can mint a local review ticket. Model input has no
        # confirmation flag, ticket field or access to numerical submission.
        owner = owner_session.get()
        flow = getattr(args, 'flow', 'training')
        row = dialogue.inference.read(owner) if flow == 'inference' else dialogue._read(owner)
        if not row or not row['active'] or not row['document']:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '请先建立可核对的方案。')
        revision = row['revision']
        if getattr(args, 'expected_revision', revision) != revision:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', f'方案已更新，当前修订为 {revision}。', latest_revision=revision)
        result = dict(revision=revision, flow=flow, submitted=False)
        if flow == 'training':
            view = dialogue.view(owner, include_changes=False)
            if view['revision'] != revision:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新。', latest_revision=view['revision'])
            result.update(can_review=view['can_review'], missing_count=view['missing_count'])
            if not view['can_review']:
                result['detail'] = dialogue.redact(owner, view['question'])[:500]
        return result

    registry.register('experiments.inspect', NoArguments, '预检当前训练方案、候选配置和数据划分，显示核对卡，不运行。', review)
    registry.register('experiments.request_run', RunRequest,
                      '申请正式训练或推理，执行前需用户在对应卡片确认。工具仅打开核对卡。', review)
    registry.register('experiments.draft_get', DraftGet,
                      '空参数读草稿。query 单独只读查工作台正式或候选参数、合法范围、依赖和修正依据，不生成预览。',
                      get_draft)
    registry.register('experiments.workspace_split_preview', WorkspaceSplitPreview,
                      '仅在用户主动要求先预览/先看看效果（不改草稿）、补录实物/批次映射（mapping）、按组自动试算（group）、或查看数据独立性与冲突详情（audit）时调用，不改正式草稿。不含空间分界线预览（空间分界线请改用 experiments.workspace_split 的 spatial 参数）。普通参数或组合修改请直接调用 experiments.draft_update。放弃已有预览候选用 mode=discard 和 based_on。',
                      lambda args: workspace_split_preview(dialogue, args))
    registry.register('experiments.workspace_split', WorkspaceSplit,
                      '单独保存整图划分用 test_numbers，其余训练。先看效果用 workspace_split_preview，不用此工具应用旧预览。空间分界线用 spatial 仅预览。图内完整区域随机留出用 region_test_fraction（同图探索性）。不训练或寻优。',
                      lambda args: workspace_split(dialogue, args))
    registry.register('experiments.csv_split', CsvSplit,
                      '仅对当前项目 CSV 草稿划分测试集。只支持指定原分组编号、0 到 1 之间的比例、另一张已知项目表 ID，'
                      '或每类末尾 N 行（test_tail_per_class，仅无分组字段的分类表）；表无分组编号时可用比例、第二张表或每类末尾行数。'
                      '其他规则不支持，须说明可用方式。不会训练。',
                      lambda args: csv_split(dialogue, args))
    registry.register('experiments.archive_split', ArchiveSplit,
                      '从用户指定的单个 NPZ 或 MAT 切分训练测试快照并生成审阅草稿。单位和测试比例必须明确，不启动训练。',
                      lambda args: archive_split(dialogue, args))
    registry.register('experiments.study_prepare', StudySpec,
                      '申请正式寻优，执行前需用户确认。仅准备训练侧预览，调整已有预览用 edit=true。',
                      lambda args: study_prepare(dialogue, args))
    from spectrumagent.extraction.sampling import SamplingDraft
    registry.register('experiments.sampling_draft', SamplingDraft, '工作台或外部配对回归用 target_kind=regression，实测值仅在本地卡片填写。参数不全可传 {} 开卡。默认全部已保存标注，可选 cube_ids，外部用 image_refs 和 annotation_refs。仅审阅。',
                      lambda args: dialogue.sampling.draft(owner_session.get(), args,
                          request_id=getattr(request_control.get(), 'request_id', None)))
    registry.register('experiments.csv_probe', CsvProbe, '只读核对 S 引用的 CSV，返回结构摘要和待确认列',
                      lambda args: dialogue.csv_import.inspect(owner_session.get(), args))
    registry.register('experiments.csv_import_draft', CsvImportDraft, '增量更新 CSV 导入审阅卡，只填用户明确的声明，不发布',
                      lambda args: dialogue.csv_import.inspect(owner_session.get(), args, draft=True))
    registry.register('experiments.input_inspect', InspectInput,
                      '检查用户提供的输入源引用；只返回文件类型、NPZ 或 MAT 字段及维度，不返回谱值、路径或材质猜测',
                      lambda args: dialogue.inspect(owner_session.get(), args.source_ref))
    def update_draft(args):
        owner = owner_session.get()
        # Enabling the kit and inspecting its options must not create a draft.
        if not dialogue._read(owner) and args.expected_revision == 0:
            dialogue.capture(owner, '', pairing=True, edit=_edit())
        edit = _edit()
        return dialogue.update(owner, args, resume_focused=True, verify=edit.verify_update,
                               checkpoint=edit.checkpoint_draft)

    registry.register('experiments.draft_update', DraftUpdate,
                      '按当前 expected_revision 一次保存训练方案，省略未改字段，不启动训练。',
                      update_draft)
