"""The complete numerical contract; dataset roles are never inferred from names."""
from fractions import Fraction
from math import ceil
from typing import Annotated, Literal, Union

import numpy as np
from spectrumagent.data.error_catalog import DiagnosticValueError
from typing_extensions import TypedDict
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, FiniteFloat, field_validator, model_validator


EVALUATION_UNITS = {'spectrum': '光谱记录', 'center_pixel': '中心像元', 'region': '标注区域'}


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


def validate_draft_advice(value):
    from .conversation import PATHS

    if PATHS.search(value) or '\\' in value:
        raise ValueError('方案答复须省略本机路径')
    return value


DraftAdvice = Annotated[str, Field(min_length=1, max_length=600,
    description='同轮修改方案并提出任何问题时，在此简明回答。保存后直接出卡，不会再调用模型。禁止含本机路径或代填未确认的参数。'),
    AfterValidator(validate_draft_advice)]


class StudySpec(InputModel):
    reuse_study_id: Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$',
        description='复用本会话已结束任务的寻优配置，以当前训练数据重新预览，不续跑旧任务。')] | None = None
    sampling: Literal['inherit', 'pixel', 'block_3x3', 'block_5x5', 'region_mean', 'region_median', 'eroded_mean'] | None = Field(
        default=None, description='本次寻优单独取谱，inherit 恢复继承。采纳候选后同步训练与测试。')
    task_type: Literal['classification','regression'] | None = None
    advice: DraftAdvice | None = None
    archive_id: Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')] | None = None
    edit: bool = False
    folds: Annotated[int, Field(ge=2, le=10)] | None = None
    seed: Annotated[int, Field(ge=0, le=2**32-1)] | None = None
    components_min: Annotated[int, Field(ge=1, le=64)] | None = None
    components_max: Annotated[int, Field(ge=1, le=64)] | None = None
    sg_windows: Annotated[list[Annotated[int, Field(ge=3)]], Field(min_length=1)] | None = None
    profiles: Annotated[list[Literal['raw', 'sg1', 'sg2', 'absorbance', 'continuum']], Field(
        min_length=1, description="默认仅 ['raw', 'sg1', 'sg2']（SG 须满足波长条件）。修改时沿用当前候选，仅在用户明确要求时加入 absorbance 或 continuum。")] | None = None
    normalizations: Annotated[list[Literal['none', 'l2', 'snv', 'msc', 'standard_scale']], Field(min_length=1)] | None = None
    center: bool | None = None
    include_current_preprocessing: bool | None = None
    model_kinds: Annotated[list[Literal['plsda', 'lda', 'svm', 'rf', 'cnn1d','plsr','svr','rfr']], Field(min_length=1)] | None = None
    svm_kernels: Annotated[list[Literal['linear', 'rbf']], Field(min_length=1)] | None = None
    svr_epsilon: Annotated[FiniteFloat, Field(ge=0)] | None = None
    svr_max_iter: Annotated[int, Field(gt=0)] | None = None
    svm_c: Annotated[list[Annotated[FiniteFloat, Field(gt=0)]], Field(min_length=1)] | None = None
    rf_n_estimators: Annotated[list[Annotated[int, Field(ge=1, le=1000)]], Field(min_length=1)] | None = None
    rf_max_depths: Annotated[list[Annotated[int, Field(ge=1)] | None], Field(min_length=1)] | None = None
    cnn_epochs: Annotated[list[Annotated[int, Field(ge=1, le=500)]], Field(min_length=1)] | None = None
    cnn_learning_rates: Annotated[list[Annotated[FiniteFloat, Field(gt=0, le=1)]], Field(min_length=1)] | None = None
    grouping: Literal['auto', 'sample', 'batch', 'image'] | None = None
    evaluation_target: Literal['pixel', 'sample'] | None = None
    sample_mode: Literal['IMAGE', 'MAPPED', 'MIXED'] | None = None
    sample_minimum_valid: Annotated[int, Field(ge=1, le=1000000)] | None = None

    @model_validator(mode='before')
    @classmethod
    def reject_training_extraction_fields(cls, data):
        if isinstance(data, dict) and data.keys() & {'sampling_stride', 'max_per_class', 'sampling_seed'}:
            raise DiagnosticValueError('study_sampling_inherited',
                '采样步长、每类上限和抽样种子需要在训练方案中修改，寻优会继承这些设置。'
                '寻优本身支持通过 sampling 单独调整取谱方式（pixel、block_3x3、block_5x5、region_mean、region_median、eroded_mean 或 inherit）。')
        return data


def already_absorbance(values):
    return values is not None and 'absorbance' in (values.get('quantity'), values.get('stage'))


class TableSampling(InputModel):
    """Upstream extraction only. The matrix reader never resamples spatially."""
    method: Literal['patch_mean','neighborhood_mean','stride','specified_pixels','region_center','region_mean',
                    'region_median','eroded_mean','region_cluster']
    patch_size: int | None = Field(default=None, ge=3, exclude_if=lambda v: v is None)
    radius: int | None = Field(default=None, ge=1, exclude_if=lambda v: v is None)
    step: int | None = Field(default=None, ge=1, exclude_if=lambda v: v is None)
    n_clusters: int | None = Field(default=None, ge=2, exclude_if=lambda v: v is None)
    representative: Literal['mean','median'] | None = Field(default=None, exclude_if=lambda v: v is None)


class SpectrumValues(InputModel):
    sampling: TableSampling | None = Field(default=None, exclude_if=lambda v: v is None)
    quantity: str
    stage: str
    unit: str | None
    scale: FiniteFloat | None
    offset: FiniteFloat | None
    wavelength_unit: str
    processing: list[str]
    transform_fingerprint: str | None


class ArchiveInput(InputModel):
    kind: Literal["npz"]
    paths: Annotated[list[str], Field(min_length=1)]
    spectra_key: str
    labels_key: str = "y"
    wavelengths_key: str = "wavelengths_nm"
    wavelength_unit: Literal['nm', 'um'] = 'nm'
    archive_split_manifest_sha256: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')] | None = None
    groups_key: str | None = None
    spectrum: SpectrumValues | None = Field(default=None, exclude_if=lambda v: v is None)
    csv_group_kind: Literal['confirmed_sample', 'source', 'batch', 'row'] | None = None
    input_stage: Literal["spectra", "neighborhood_mean"]
    neighborhood: Annotated[int, Field(ge=1)]
    evaluation_unit: Literal["spectrum", "center_pixel"]

    @model_validator(mode="after")
    def stage_matches(self):
        if self.neighborhood % 2 != 1:
            raise ValueError("neighborhood 必须为正奇数")
        if self.input_stage == "spectra" and self.neighborhood != 1:
            raise ValueError("光谱矩阵无法重新计算空间邻域，请提供已平均光谱或原图")
        return self


class SpatialLine(InputModel):
    axis: Literal['vertical', 'horizontal']
    basis: Literal['annotations', 'image']
    position: Annotated[FiniteFloat, Field(gt=0, lt=1)]
    test_side: Literal['before', 'after']
    overrides: dict[str, Annotated[FiniteFloat, Field(gt=0, lt=1)]]


class RegionSplit(InputModel):
    spatial: SpatialLine | None = None
    role: Literal['train', 'test']
    fraction: Annotated[FiniteFloat, Field(gt=0, lt=1)]
    seed: Annotated[int, Field(ge=0, le=2**32-1)] | None = None
    test_ids: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1)]
    total: Annotated[int, Field(ge=2)]


class ImageMember(InputModel):
    region_split: RegionSplit | None = None
    header_path: str
    roi_path: str
    data_path: str | None = None
    centers_path: str | None = None
    sample_id: str
    batch: str | None = None


class Quality(InputModel):
    min_mean: FiniteFloat
    min_std: Annotated[FiniteFloat, Field(ge=0)]
    max_zero_fraction: Annotated[FiniteFloat, Field(ge=0, le=1)]
    saturation: FiniteFloat | None


RegionMethod = Literal["region_mean", "region_median", "eroded_mean"]


def region_description(method, radius=1):
    names = {'region_mean':'区域均值', 'region_median':'区域中位数',
             'eroded_mean':f'腐蚀后均值（半径 {radius} 像元）'}
    return names[method] + ' · 每标注区域 1 条光谱'


class ImageInput(InputModel):
    kind: Literal["roi_images"]
    members: Annotated[list[ImageMember], Field(min_length=1)]
    neighborhood: Annotated[int, Field(ge=1)]
    sampling_stride: Annotated[int, Field(ge=1)] = 1
    non_overlapping: bool = False
    max_per_class: Annotated[int, Field(ge=1)] | None = None
    sampling_seed: Annotated[int, Field(ge=0, le=2**32-1)] = 42
    wavelength_unit: Literal["nm", "um"]
    mapping_window_nm: Annotated[FiniteFloat, Field(gt=0)]
    nearest_tolerance_nm: Annotated[FiniteFloat, Field(ge=0)]
    quality: Quality
    region_method: RegionMethod | None = None
    erosion_radius: Annotated[int, Field(ge=1)] = 1
    evaluation_unit: Literal["center_pixel", "region"] = "center_pixel"

    @field_validator("neighborhood")
    @classmethod
    def odd(cls, value):
        if value % 2 != 1:
            raise ValueError("neighborhood 必须为正奇数")
        return value

    @model_validator(mode="after")
    def sampling_matches(self):
        if self.neighborhood == 1:
            self.non_overlapping = False
        explicit_centers = any(member.centers_path for member in self.members)
        if self.region_method:
            if self.neighborhood != 1 or self.sampling_stride != 1 or explicit_centers or self.max_per_class is not None:
                raise ValueError("区域取谱不能同时指定邻域、稀疏步长、中心坐标或每类像元上限")
            self.evaluation_unit = 'region'
        elif self.evaluation_unit == 'region':
            raise ValueError("按标注区域评价须明确区域取谱方式")
        if self.erosion_radius != 1 and self.region_method != 'eroded_mean':
            raise ValueError("仅腐蚀后均值支持腐蚀半径")
        if self.non_overlapping and (explicit_centers or self.sampling_stride != 1):
            raise ValueError("无重叠邻域不能与显式中心列表或大于 1 的采样步长共用")
        if self.sampling_stride != 1 and explicit_centers:
            raise ValueError("显式中心列表不能同时使用采样步长")
        return self


class ManagedRoster(InputModel):
    mode: Literal['IMAGE', 'MAPPED']
    identities: dict[str, str]


class ManagedInput(InputModel):
    """Internal reference only. The local session owns the receipt and source evidence."""
    kind: Literal['managed_v1']
    holdout: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    binding: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
    revision: Annotated[int, Field(ge=1)]
    csv_group_kind: Literal['confirmed_sample', 'source', 'batch', 'row', 'external']
    spectrum: SpectrumValues
    input_stage: Literal['spectra', 'pixel', 'region_center', 'neighborhood_mean', 'region_aggregate']
    neighborhood: Annotated[int, Field(ge=1)]
    evaluation_unit: Literal['spectrum']
    target_unit: str | None
    operations: list[dict] = Field(default_factory=list)
    roster: ManagedRoster | None = Field(default=None, exclude_if=lambda value: value is None)


DatasetInput = Annotated[Union[ArchiveInput, ImageInput, ManagedInput], Field(discriminator="kind")]


class SG(InputModel):
    op: Literal["savgol"]
    window: Annotated[int, Field(gt=0)]
    polyorder: Annotated[int, Field(ge=0)]
    derivative: Annotated[int, Field(ge=0, le=2)]
    delta_nm: Annotated[FiniteFloat, Field(gt=0)]
    mode: Literal["interp", "mirror", "constant", "nearest", "wrap"] = "interp"

    @model_validator(mode="after")
    def valid_window(self):
        if self.window % 2 != 1 or not self.derivative <= self.polyorder < self.window:
            raise ValueError("SG要求奇数窗口，derivative <= polyorder < window")
        return self

    def check_axis(self, axis, excluded=()):
        if axis is None or not np.allclose(segment_steps(axis, excluded), self.delta_nm, rtol=1e-8, atol=1e-10):
            raise DiagnosticValueError('sg_requires_uniform_axis', "SG的delta_nm须匹配等间隔波长轴，且SG须在PCA和波段选择前执行。原生通道不等步长时，请先设置等间隔目标波长网格及映射窗口和最近波长容差。波段聚合后的中心波长也须等间隔")
        if excluded and self.window > min(np.diff(segment_edges(axis, excluded))):
            raise DiagnosticValueError('sg_window_exceeds_bands', "SG窗口不能超过屏蔽后最短连续区间的波段数，请缩小窗口或调整屏蔽区间。")
        if self.window > len(axis):
            raise DiagnosticValueError('sg_window_exceeds_bands', "SG窗口不得大于输入波段数")


class L2(InputModel):
    op: Literal["l2"]
    epsilon: Annotated[FiniteFloat, Field(gt=0)] = 1e-12


class Center(InputModel):
    op: Literal["center"]


class Standard(InputModel):
    op: Literal["standard_scale"]


class SNV(InputModel):
    op: Literal["snv"]
    ddof: Literal[0, 1] = 1


class PCA(InputModel):
    op: Literal["pca"]
    n_components: Annotated[int, Field(gt=0)]


class Absorbance(InputModel):
    op: Literal["absorbance"]
    epsilon: Annotated[FiniteFloat, Field(gt=0)] = 1e-6
    clip: bool = True


class MSC(InputModel):
    op: Literal["msc"]
    epsilon: Annotated[FiniteFloat, Field(gt=0)] = 1e-12


class Continuum(InputModel):
    op: Literal["continuum"]
    method: Literal["convex_hull", "endpoints"] = "convex_hull"
    epsilon: Annotated[FiniteFloat, Field(gt=0)] = 1e-12


class BandSelect(InputModel):
    op: Literal["band_select"]
    method: Literal["vip", "spa", "explicit"]
    wavelengths_nm: Annotated[list[FiniteFloat], Field(min_length=2, max_length=256)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    tolerance_nm: Annotated[FiniteFloat, Field(ge=0)] | None = Field(default=None, exclude_if=lambda value: value is None)
    top_k: Annotated[int, Field(ge=2)] | None = None
    threshold: Annotated[FiniteFloat, Field(gt=0)] | None = None
    n_components: Annotated[int, Field(ge=1)] | None = None

    @model_validator(mode="after")
    def valid_selection(self):
        if self.method == "explicit":
            if any(value is not None for value in (self.top_k, self.threshold, self.n_components)):
                raise ValueError("固定波段选择不能同时指定 top_k、threshold 或 n_components")
            if not self.wavelengths_nm or min(self.wavelengths_nm) <= 0:
                raise ValueError("固定波段选择需要至少两个正波长（nm）")
            if np.any(np.diff(sorted(self.wavelengths_nm)) <= 1e-9):
                raise ValueError("固定波段选择不能有重复波长")
            return self
        if self.wavelengths_nm is not None or self.tolerance_nm is not None:
            raise ValueError("仅固定波段选择支持指定波长列表和容差")
        if self.method == "spa":
            if self.top_k is None or self.threshold is not None or self.n_components is not None:
                raise ValueError("SPA 需要 top_k，仅 VIP 支持 threshold 和 n_components")
        elif self.top_k is None and self.threshold is None:
            raise ValueError("VIP 至少需要 top_k 或 threshold")
        return self


# JSON arrays represent interval pairs even when the surrounding Python model is strict.
WavelengthInterval = Annotated[tuple[FiniteFloat, FiniteFloat],
                               BeforeValidator(lambda value: tuple(value) if isinstance(value, list) else value)]


class ExcludedRange(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    start_nm: FiniteFloat
    stop_nm: FiniteFloat


def retained_bands(waves, excluded):
    axis = np.asarray(waves)
    keep = np.ones(len(axis), dtype=bool)
    for interval in excluded:
        keep &= (axis < interval['start_nm']) | (axis > interval['stop_nm'])
    return keep


def masked_axis(source, excluded):
    if any(not 0 < r['start_nm'] <= r['stop_nm'] for r in excluded) or not np.all(np.diff(source) > 0):
        raise ValueError("波段屏蔽区间须为正波长，起点不大于终点，原始波长轴须严格递增。")
    keep = retained_bands(source, excluded)
    if keep.all() or keep.sum() < 2:
        raise ValueError("屏蔽区间须命中当前波长轴，并至少保留 2 个波段。")
    return np.asarray(source)[keep]


def segment_edges(waves, excluded):
    """Split even when an exclusion lies between two sampled wavelengths."""
    cuts = {int(i) for i in np.searchsorted(waves, [r['start_nm'] for r in excluded])} if excluded else set()
    return sorted({0, len(waves)} | cuts)


def segment_steps(waves, excluded):
    steps = np.diff(waves)
    if excluded:
        steps = np.delete(steps, [i - 1 for i in segment_edges(waves, excluded)[1:-1]])
    return steps


def exclusion_summary(ranges, kept=None, total=None):
    if not ranges:
        return ''
    text = '屏蔽波段（含端点）' + '、'.join(f"{r['start_nm']:g}–{r['stop_nm']:g} nm" for r in ranges)
    if kept is not None and total is not None:
        text += f' · 排除 {total-kept} 个 · 保留 {kept}/{total} 个波段'
    return text


class BandAggregate(InputModel):
    op: Literal["band_aggregate"]
    mode: Literal["count", "width_nm", "intervals"]
    reducer: Literal["mean", "median"] = "mean"
    target_bands: Annotated[int, Field(ge=2)] | None = None
    width_nm: Annotated[FiniteFloat, Field(gt=0)] | None = None
    start_nm: FiniteFloat | None = None
    stop_nm: FiniteFloat | None = None
    intervals: Annotated[list[WavelengthInterval], Field(min_length=2)] | None = None

    @model_validator(mode="after")
    def valid_mode(self):
        required = {"count": "target_bands", "width_nm": "width_nm", "intervals": "intervals"}[self.mode]
        if getattr(self, required) is None:
            raise ValueError({
                "count": "按目标波段数聚合须提供目标波段数",
                "width_nm": "按固定宽度聚合须提供波段宽度（nm）",
                "intervals": "按自定义区间聚合须提供至少两个波段区间",
            }[self.mode])
        allowed = {required} | ({"start_nm", "stop_nm"} if self.mode == "width_nm" else set())
        fields = ("target_bands", "width_nm", "start_nm", "stop_nm", "intervals")
        if any(getattr(self, field) is not None for field in fields if field not in allowed):
            raise ValueError("波段聚合参数须与所选基准一致")
        if self.start_nm is not None and self.stop_nm is not None and self.start_nm >= self.stop_nm:
            raise ValueError("波段聚合起点须小于终点")
        if self.intervals:
            if any(low >= high for low, high in self.intervals):
                raise ValueError("每个波段区间的起点须小于终点")
            if any(previous[1] >= following[0] for previous, following in zip(self.intervals, self.intervals[1:])):
                raise ValueError("自定义波段区间须按起点递增且严格不相交")
        return self


def aggregate_bins(wavelengths_nm, step: BandAggregate) -> tuple[list[list[int]], list[float]]:
    waves = np.asarray(wavelengths_nm, dtype=np.float64)
    if waves.ndim != 1 or len(waves) < 2 or not np.isfinite(waves).all() or np.any(waves[1:] <= waves[:-1]):
        raise ValueError("波段聚合需要严格递增且有限的物理波长轴")
    if step.mode == "count":
        if not 2 <= step.target_bands < len(waves):
            raise ValueError("目标波段数须至少为 2，且小于输入波段数")
        groups = [part.tolist() for part in np.array_split(np.arange(len(waves)), step.target_bands)]
    elif step.mode == "width_nm":
        lo = float(waves[0]) if step.start_nm is None else step.start_nm
        hi = float(waves[-1]) if step.stop_nm is None else step.stop_nm
        if lo >= hi or lo > waves[-1] or hi < waves[0]:
            raise ValueError("波段聚合起点须小于终点，范围须与输入波长有交集")
        # Use decimal boundaries and visit populated bins only, even with a very small width.
        start, stop, width = (Fraction(str(value)) for value in (lo, hi, step.width_nm))
        last_bin = ceil((stop - start) / width) - 1
        bins = {}
        for index in np.flatnonzero((waves >= lo) & (waves <= hi)).tolist():
            offset = Fraction(str(waves[index])) - start
            bins.setdefault(min(offset // width, last_bin), []).append(index)
        groups = list(bins.values())
        if len(groups) < 2:
            raise ValueError("固定宽度聚合需要至少两个非空波段箱")
    else:
        groups = []
        for low, high in step.intervals:
            group = np.flatnonzero((waves >= low) & (waves <= high)).tolist()
            if not group:
                raise ValueError(f"自定义区间 {low:g}–{high:g} nm 内没有波段")
            groups.append(group)
    return groups, [float(waves[group].mean()) for group in groups]


Step = Annotated[Union[SG, L2, Center, Standard, SNV, PCA, Absorbance, MSC, Continuum, BandSelect, BandAggregate], Field(discriminator="op")]


class PLSDAConfig(InputModel):
    kind: Literal["plsda"] = "plsda"
    n_components: Annotated[int, Field(gt=0)]
    scale: bool
    max_iter: Annotated[int, Field(gt=0)]
    tol: Annotated[FiniteFloat, Field(gt=0)] = 1e-6


Metric = Literal["kappa", "weighted_f1", "balanced_accuracy"]


def grid_hint(waves, excluded=()):
    steps = segment_steps(waves, excluded)
    if len(steps) and not np.allclose(steps, steps[0], rtol=1e-8, atol=1e-10):
        return ('当前波长轴非严格等步长（步长范围 '
                f'{steps.min():.5g}–{steps.max():.5g} nm，HDR 小数舍入也会造成这种情况）。'
                '该轴不支持 SG 导数。要比较 SG1/SG2，请先在训练草稿设置等间隔目标波长网格'
                '（起点、终点、间隔）。项目 CSV 可直接重采样，例如说“按原数据最小到最大波长重采样，步长 2 nm”。'
                'ROI 原图还需核对映射窗口和最近波长容差。')
    return ''


class ShrinkageLDAConfig(InputModel):
    kind: Literal['lda'] = 'lda'
    solver: Literal['lsqr'] = 'lsqr'
    shrinkage: Literal['auto'] = 'auto'


class Comparison(InputModel):
    """Alternatives, not consecutive transforms. First pair is the active configuration."""
    preprocessing: Annotated[list[Literal['raw', 'sg1', 'sg2', 'snv', 'msc']], Field(min_length=1, max_length=5)]
    models: Annotated[list[Literal['lda', 'svm', 'plsda', 'rf']], Field(min_length=1, max_length=4)]
    window: Annotated[int, Field(strict=True, ge=3)] = 5
    polyorder: Annotated[int, Field(strict=True, ge=1)] = 2

    @model_validator(mode='after')
    def check_grid(self):
        if any(len(set(items)) != len(items) for items in (self.preprocessing, self.models)):
            raise ValueError('不能重复指定相同的候选。')
        for op in self.preprocessing:
            if op in ('sg1', 'sg2'):
                SG(op='savgol', window=self.window, polyorder=self.polyorder, derivative=int(op[-1]), delta_nm=1.)
        return self

    def pipelines(self, delta=None):
        for op in self.preprocessing:
            if op in ('sg1', 'sg2'):
                step = dict(op='savgol', window=self.window, polyorder=self.polyorder, derivative=int(op[-1]))
                if delta is not None:
                    step['delta_nm'] = delta
                chain = [step]
            else:
                chain = [] if op == 'raw' else [dict(op=op, **({'ddof': 1} if op == 'snv' else {}))]
            yield op, chain

    def combinations(self, delta=None):
        models = {
            'lda': ShrinkageLDAConfig().model_dump(),
            'svm': SVMConfig(kind='svm', kernel='rbf', C=1.).model_dump(),
            'plsda': PLSDAConfig(n_components=1, scale=False, max_iter=1000).model_dump(),
            'rf': RandomForestConfig(kind='rf', n_estimators=100).model_dump(),
        }
        for _, chain in self.pipelines(delta):
            for name in self.models:
                yield dict(preprocessing=chain, model=models[name])

    def apply(self, document):
        document.update(comparison=self.model_dump(), **next(self.combinations()))



class SVMConfig(InputModel):
    kind: Literal["svm"]
    kernel: Literal["linear", "rbf"]
    C: Annotated[FiniteFloat, Field(gt=0)]
    gamma: Literal["scale", "auto"] | Annotated[FiniteFloat, Field(gt=0)] = "scale"
    class_weight: Literal["balanced"] | None = None
    max_iter: Annotated[int, Field(ge=100, le=1_000_000)] = 20_000


class RandomForestConfig(InputModel):
    kind: Literal["rf"]
    n_estimators: Annotated[int, Field(ge=1, le=1000)]
    max_depth: Annotated[int, Field(ge=1)] | None = None
    min_samples_leaf: Annotated[int, Field(ge=1)] = 1
    class_weight: Literal["balanced"] | None = None
    random_state: Annotated[int, Field(ge=0, le=2**32 - 1)] = 42


CNNChannels = Annotated[list[Annotated[int, Field(ge=4, le=256)]], Field(min_length=1, max_length=4)]
CNNKernels = Annotated[list[Annotated[int, Field(ge=3, le=15)]], Field(min_length=1, max_length=4)]


class CNN1DConfig(InputModel):
    kind: Literal["cnn1d"]
    epochs: Annotated[int, Field(ge=1, le=500)]
    conv_channels: CNNChannels = Field(default_factory=lambda: [16, 32])
    kernel_sizes: CNNKernels = Field(default_factory=lambda: [5, 3])
    dropout: Annotated[FiniteFloat, Field(ge=0., le=.7)] = .2
    batch_size: Annotated[int, Field(ge=4, le=1024)] = 64
    learning_rate: Annotated[FiniteFloat, Field(gt=0., le=1.)] = 1e-3
    weight_decay: Annotated[FiniteFloat, Field(ge=0., le=.1)] = 1e-4
    class_weight: Literal["balanced"] | None = None
    device: Literal["auto", "cpu", "cuda"] = "auto"
    random_state: Annotated[int, Field(ge=0, le=2**32 - 1)] = 42

    @model_validator(mode="after")
    def convolution_layers(self):
        if len(self.conv_channels) != len(self.kernel_sizes):
            raise ValueError("卷积通道列表与卷积核宽列表的长度必须一致")
        if any(kernel % 2 == 0 for kernel in self.kernel_sizes):
            raise ValueError("1D-CNN 卷积核宽必须是奇数")
        return self


class PLSRConfig(PLSDAConfig):
    kind: Literal['plsr'] = 'plsr'


class SVRConfig(InputModel):
    kind: Literal['svr']
    kernel: Literal['linear','rbf']
    C: Annotated[FiniteFloat, Field(gt=0)]
    epsilon: Annotated[FiniteFloat, Field(ge=0)] = 0.1
    gamma: Literal['scale','auto'] | Annotated[FiniteFloat, Field(gt=0)] = 'scale'
    max_iter: Annotated[int, Field(gt=0)] = 20000


class RandomForestRegressorConfig(InputModel):
    kind: Literal["rfr"]
    n_estimators: Annotated[int, Field(ge=1, le=1000)]
    max_depth: Annotated[int, Field(ge=1)] | None = None
    min_samples_leaf: Annotated[int, Field(ge=1)] = 1
    random_state: Annotated[int, Field(ge=0, le=2**32 - 1)] = 42


ClassifierConfig = Annotated[Union[PLSRConfig, SVRConfig, RandomForestRegressorConfig, PLSDAConfig, ShrinkageLDAConfig, SVMConfig, RandomForestConfig, CNN1DConfig], Field(discriminator="kind")]


class SplitManifest(InputModel):
    split_id: str
    sha256: str
    group_by: Literal['sample', 'batch'] = 'sample'
    one_image_one_sample: bool = False


class SamplingCount(InputModel):
    eligible: Annotated[int, Field(ge=0)]
    selected: Annotated[int, Field(ge=0)]


class TrainingSampling(InputModel):
    max_per_class: Annotated[int, Field(ge=1)]
    sampling_seed: Annotated[int, Field(ge=0, le=2**32-1)]
    class_counts: dict[str, SamplingCount]


class SampleMapping(InputModel):
    source_ref: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
    sample_id: Annotated[str, Field(min_length=1, max_length=160)]


class SampleDefinition(InputModel):
    mode: Literal['IMAGE', 'MAPPED', 'MIXED']
    minimum_valid: Annotated[int, Field(ge=1, le=1000000)] = 100
    mapping: Annotated[list[SampleMapping], Field(max_length=4096)] = Field(default_factory=list)

    @model_validator(mode='after')
    def unique_mapping(self):
        if len({row.source_ref for row in self.mapping}) != len(self.mapping):
            raise ValueError('每幅原图只能对应一个实物编号')
        if self.mode != 'MAPPED' and self.mapping:
            raise ValueError('仅MAPPED使用实物分组表')
        if any(not row.sample_id.strip() for row in self.mapping):
            raise ValueError('实物编号不能为空')
        return self


class StudySelection(InputModel):
    study_id: str
    candidate_id: Annotated[int, Field(ge=1)] | None = Field(default=None, exclude_if=lambda value: value is None)
    evaluation_target: Literal['pixel', 'sample']
    grouping: Literal['sample', 'image', 'batch', 'npz_group', 'exploratory', 'region']
    scoring: Literal['fold_mean_rmse','fold_mean_macro_f1', 'pooled_oof_sample_macro_f1', 'pooled_oof_sample_macro_f1_fixed_cohort_v2']
    definition_digest: str | None = None


class ExperimentConfig(InputModel):
    resample_method: Literal['linear', 'spline'] | None = None
    schema_version: Literal[1] = 1
    name: Annotated[str, Field(min_length=1, max_length=200)]
    train: DatasetInput
    test: DatasetInput | None = None
    wavelengths_nm: Annotated[list[FiniteFloat], Field(min_length=2)]
    excluded_ranges_nm: list[ExcludedRange] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)
    # Preserve the original target grid for editing and reproducible archive replay.
    unmasked_wavelengths_nm: list[FiniteFloat] | None = Field(default=None, exclude_if=lambda v: v is None)
    task_type: Literal['classification','regression'] = 'classification'
    target_name: str | None = None
    target_unit: str | None = None
    classes: dict[int, str] = Field(default_factory=dict)
    class_colors: dict[int, Annotated[str, Field(pattern=r'^#[0-9a-fA-F]{6}$')]] = Field(default_factory=dict)
    preprocessing: list[Step]
    model: ClassifierConfig
    additional_metrics: list[Metric] = Field(default_factory=list)
    test_usage: Literal["independent_test", "development_regression", "none"]
    notes: str = ""
    split_manifest: SplitManifest | None = None
    training_sampling: TrainingSampling | None = None
    sample_evaluation: SampleDefinition | None = None
    study_selection: StudySelection | None = None
    workspace_evidence: dict | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def mask_options(self):
        ranges = getattr(self, 'excluded_ranges_nm', None)
        return {'excluded_ranges_nm': ranges} if ranges else {}

    @field_validator("classes", "class_colors", mode="before")
    @classmethod
    def json_class_keys(cls, value):
        # JSON object keys are strings even when class labels are integers.
        if isinstance(value, dict):
            converted = {int(k) if isinstance(k, str) and k.lstrip("-").isdigit() else k: v for k, v in value.items()}
            if len(converted) != len(value):
                raise ValueError("类别编号重复")
            return converted
        return value

    @field_validator("model", mode="before")
    @classmethod
    def legacy_classifier(cls, value):
        return {"kind": "plsda", **value} if isinstance(value, dict) else value

    @model_validator(mode="after")
    def consistent(self):
        from spectrumagent.data import DataError
        regression = self.task_type == 'regression'
        if self.test is None and self.test_usage != 'none':
            raise ValueError('尚未提供测试集；请指定测试集，或显式设 test_usage="none" 仅训练拟合导出模型')
        if self.test is not None and self.test_usage == 'none':
            raise ValueError('已指定测试集时，测试用途须为 independent_test 或 development_regression')
        if self.test is None and self.split_manifest is not None:
            raise ValueError('已绑定双侧划分清单时须同时提供训练与测试数据')
        sides = (self.train, self.test) if self.test is not None else (self.train,)
        if any(d.kind == 'managed_v1' for d in sides):
            if (self.train.kind != 'managed_v1' or self.train.holdout
                    or (self.test is not None and self.test != self.train.model_copy(update={'holdout': True}))
                    or self.workspace_evidence or self.training_sampling
                    or self.target_unit != self.train.target_unit):
                raise ValueError('受管样本的两侧须来自同一划分，不可替换单位、混用来源或重复取谱')
            if 'unknown' in (self.train.spectrum.quantity, self.train.spectrum.stage):
                if self.test_usage == 'independent_test':
                    raise ValueError('物理量或数值阶段未声明，仅可作探索性开发验证。')
                if any(step.op == 'absorbance' for step in self.preprocessing):
                    raise ValueError('吸光度转换需要先核实反射率及缩放，当前物理量或数值阶段未声明。')
            if self.sample_evaluation and self.sample_evaluation.mode != 'MIXED':
                from .evaluation_definition import definition_for
                definition_for(self, training_only=True)
        if regression and any(d.kind=='roi_images' for d in sides):
            raise DataError('EXPERIMENT_CONFIG_INVALID','回归请先采样为轻表并关联连续目标，或提供 CSV、NPZ、MAT',
                            reason_code='regression_requires_table')
        if regression != (self.model.kind in ('plsr','svr','rfr')):
            raise DataError('EXPERIMENT_CONFIG_INVALID','分类与回归模型不可混用', reason_code='task_model_mismatch')
        if regression and (self.classes or self.additional_metrics or self.sample_evaluation or self.training_sampling):
            raise DataError('EXPERIMENT_CONFIG_INVALID','回归不支持分类标签、分类指标或实物投票', reason_code='task_model_mismatch')
        if set(self.class_colors) - set(self.classes):
            raise ValueError('颜色须对应已声明的类别编号')
        if self.test is not None and self.test.kind == 'roi_images' and self.test.max_per_class is not None:
            raise ValueError("类别抽样上限仅用于训练侧")
        if self.excluded_ranges_nm:
            source = self.unmasked_wavelengths_nm if self.unmasked_wavelengths_nm is not None else self.wavelengths_nm
            selected = masked_axis(source, self.excluded_ranges_nm).tolist()
            if self.unmasked_wavelengths_nm is not None and selected != self.wavelengths_nm:
                raise ValueError("屏蔽后的目标波长与归档不一致。")
            self.unmasked_wavelengths_nm = source
            self.wavelengths_nm = selected
        elif self.unmasked_wavelengths_nm is not None:
            raise ValueError("未设置屏蔽区间，不能指定屏蔽前波长轴。")
        if not np.all(np.diff(self.wavelengths_nm) > 0):
            raise ValueError("目标波长须有限且严格递增，单位nm")
        if not regression and (len(self.classes) < 2 or len(set(self.classes.values())) != len(self.classes)
                or any(not name.strip() for name in self.classes.values())):
            raise ValueError("需要至少两个名称互异的类别")
        if self.test is not None:
            if (getattr(self.train, 'region_method', None) != getattr(self.test, 'region_method', None)
                    or getattr(self.train, 'erosion_radius', 1) != getattr(self.test, 'erosion_radius', 1)):
                raise ValueError("训练与测试的区域取谱方式和腐蚀半径必须一致")
            if self.train.neighborhood != self.test.neighborhood:
                raise ValueError("训练与测试的空间邻域定义必须一致")
            if self.train.evaluation_unit != self.test.evaluation_unit:
                raise ValueError("训练与测试的评价单位必须一致")
        axis = np.asarray(self.wavelengths_nm)
        band_limit = len(axis)
        pca_components = None
        for step in self.preprocessing:
            if step.op == 'absorbance' and any(
                    isinstance(side, (ArchiveInput, ManagedInput)) and side.spectrum and already_absorbance(side.spectrum.model_dump())
                    for side in sides):
                raise ValueError('输入表已声明为吸光度，请移除吸光度变换或更换输入表。')
            if step.op == "savgol":
                step.check_axis(axis, self.excluded_ranges_nm)
            if step.op == "band_aggregate":
                if axis is None:
                    raise ValueError("波段聚合需要物理波长轴，须在 PCA 和波段选择前执行")
                _, centers = aggregate_bins(axis, step)
                axis = np.asarray(centers)
                band_limit = len(axis)
            if step.op == "band_select":
                if band_limit is None:
                    raise ValueError("波段选择须在 PCA 前执行，输入必须对应物理波长")
                if step.method == "explicit":
                    band_limit = len(step.wavelengths_nm)
                if step.top_k is not None:
                    if step.top_k > band_limit:
                        raise ValueError("波段选择 top_k 不得超过输入波段数")
                    band_limit = step.top_k
            if step.op == "pca":
                pca_components = step.n_components
                band_limit = None
            if step.op in ("pca", "band_select"):
                axis = None
        features = band_limit if band_limit is not None else pca_components
        if self.model.kind == "cnn1d" and features is not None and features < 4:
            raise ValueError("1D-CNN 至少需要 4 个输入波段或特征")
        return self
