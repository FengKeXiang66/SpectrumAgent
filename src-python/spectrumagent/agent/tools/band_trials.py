"""Model arguments never carry image identifiers, point coordinates or cache keys."""
from typing import Annotated, Literal
from pydantic import Field, model_validator

from spectrumagent.experiments.band_selection import DEFAULT_TOLERANCE_NM
from . import ToolInput
from ..tool_context import band_request, owner_session
from spectrumagent.data import DataError


class Channel(ToolInput):
    by: Literal['current', 'ordinal', 'original', 'index', 'valid', 'nm', 'um', 'μm', 'µm'] = 'current'
    value: int | float | None = None
    tolerance_nm: float = Field(default=DEFAULT_TOLERANCE_NM, ge=0)

    @model_validator(mode='after')
    def coordinates(self):
        physical = self.by in ('nm', 'um', 'μm', 'µm')
        if not physical and 'tolerance_nm' in self.model_fields_set:
            raise ValueError('仅波长匹配可设容差')
        if self.by == 'current':
            if 'value' in self.model_fields_set:
                raise ValueError('当前波段不接受数值')
        elif physical:
            if self.value is None or self.value <= 0:
                raise ValueError('波长必须为正')
        elif type(self.value) is not int or self.value < (0 if self.by == 'index' else 1):
            raise ValueError('索引从 0 起，序号和有效位置从 1 起')
        return self


Preference = Literal['balanced', 'target', 'background', 'gentle_background']


class StrokeRequest(ToolInput):
    basis: Literal['strokes']
    channel: Channel | None = None
    preference: Preference = 'balanced'
    limit: int = Field(default=3, ge=1, le=3, description='候选波段上限，固定通道只返回一项')

    @model_validator(mode='after')
    def selector(self):
        if 'channel' in self.model_fields_set and self.channel is None:
            raise ValueError('请省略通道或给出有效选择器')
        return self


class StrokeComparison(StrokeRequest):
    compare: Literal['bands', 'thresholds'] = 'bands'
    alternatives: list[Literal['otsu', 'lower', 'higher'] | float] = Field(
        default_factory=lambda: ['otsu', 'lower'], min_length=1, max_length=2,
        description='仅 thresholds，A 为笔画建议，依次指定其对照，数字须为用户明确指定的阈值。默认全图 Otsu、低一档')

    @model_validator(mode='after')
    def comparison(self):
        if self.compare == 'bands' and 'alternatives' in self.model_fields_set:
            raise ValueError('仅固定波段比较阈值时可指定对照')
        if self.compare == 'thresholds' and 'limit' in self.model_fields_set:
            raise ValueError('固定通道比较时请用 alternatives 指定对照')
        if len(set(self.alternatives)) != len(self.alternatives):
            raise ValueError('请去除重复对照')
        return self


class BandValidation(ToolInput):
    mode: Literal['prepare', 'report'] = Field(default='prepare', description='准备开发验证或回看最近报告')
    schemes: list[Literal['A', 'B', 'C']] = Field(default_factory=list, max_length=3,
        description='本轮原文明确的成功方案，按顺序给出，清单消歧时省略')
    scope: Literal['session', 'workspace', 'intake'] | None = None
    images: list[Annotated[int, Field(ge=1, le=2**53-1)]] = Field(default_factory=list, max_length=6,
        description='仅本轮逐个指定的图片号。报告追问省略时查看全部')
    grouping: Literal['object', 'batch'] | None = Field(default=None, description='实物或采集批次隔离。省略为逐图，续问留出可沿用刚展示的分组')
    protocol: Literal['fixed', 'leave_one_group_out'] = Field(default='fixed', description='默认固定，明确要求逐组留出才传 leave_one_group_out，至少三组和两个候选')
    objective: Literal['recall', 'iou', 'miss_rate'] | None = Field(default=None, description='仅逐组重选，用户明确指定召回或IoU最大、小区域完全漏选率最小。未指定留给准备卡选择')
    group: Literal['G1', 'G2', 'G3', 'G4', 'G5', 'G6'] | None = Field(default=None, description='仅回看最近分组报告的局部组号，如去掉G2传G2')

    @model_validator(mode='after')
    def shape(self):
        if len(set(self.images)) != len(self.images) or len(set(self.schemes)) != len(self.schemes):
            raise ValueError('请去除重复的方案或编号')
        if self.mode == 'report' and (self.scope or self.grouping or self.objective or 'protocol' in self.model_fields_set):
            raise ValueError('回看沿用原分组与规则，切换条件请重新准备')
        if self.mode != 'report' and self.group:
            raise ValueError('局部组号只用于报告追问')
        if self.objective and self.protocol != 'leave_one_group_out':
            raise ValueError('仅逐组留出时指定主指标')
        return self


class BandEligibility(ToolInput):
    scheme: Literal['A', 'B', 'C'] | None = Field(default=None, description='原文明确的方案字母，续问可省略')
    scope: Literal['session', 'workspace', 'intake'] | None = Field(
        default=None, description='会话图片、工作台训练清单或本次导入。未指明则由服务端消歧')
    images: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=6,
                              description='用户本轮逐个指定的图片编号，从1起。省略时只列范围')
    page: int = Field(default=1, ge=1, description='仅清单，按每页6张列出编号')

    @model_validator(mode='after')
    def shape(self):
        if len(set(self.images)) != len(self.images):
            raise ValueError('请给出不重复的正整数图片编号')
        if self.images and 'page' in self.model_fields_set:
            raise ValueError('清单页码与选图请分开查询')
        return self


class BandOptions(ToolInput):
    catalog_only: bool = Field(default=False, description='仅列目录或查参数时为 true，不读分布')
    recommend: StrokeRequest | None = None
    channel: Channel | None = None
    page: int = Field(default=1, ge=1, le=512, description='有效波段每页 16 个')

    @model_validator(mode='after')
    def shape(self):
        if self.catalog_only and self.channel:
            raise ValueError('仅目录不能同时要求通道分布')
        if 'recommend' in self.model_fields_set and (not self.recommend or self.model_fields_set != {'recommend'}):
            raise ValueError('仅查笔画建议时只传 recommend')
        return self


class Trial(ToolInput):
    channel: Channel = Field(default_factory=Channel)
    threshold: float | None = Field(default=None, description='null 为 Otsu，省略沿用画布阈值或默认 Otsu')


class BandChanges(ToolInput):
    stroke_preference: Preference | None = Field(default=None, description='按 L1 笔画重算固定阈值，不能同时指定阈值或调档')
    channel: Channel | None = None
    threshold: float | None = Field(default=None, description='null 恢复 Otsu，数字为固定阈值')
    threshold_step: Literal['lower', 'higher'] | None = None
    polarity: Literal['bright', 'dark'] | None = None
    min_area: int | None = Field(default=None, ge=1, le=2**31-1)
    area_step: Literal['lower', 'higher'] | None = None
    fill: bool | None = None
    keep_picks: bool | None = Field(default=None, description='false 清空点选，true 使用当前真实点选')

    @model_validator(mode='after')
    def patch(self):
        keys = self.model_fields_set
        if not keys or any(getattr(self, k) is None for k in keys & {
                'channel', 'threshold_step', 'area_step', 'keep_picks', 'stroke_preference'}):
            raise ValueError('请明确指定调整项')
        if len({'threshold', 'threshold_step', 'stroke_preference'} & keys) > 1 or {'min_area', 'area_step'} <= keys:
            raise ValueError('同一参数只指定一个值或一个调整方向')
        return self


class BandPreview(ToolInput):
    recommend: StrokeComparison | None = None
    based_on: Literal['A', 'B', 'C', 'selected'] | None = None
    changes: BandChanges | None = Field(default=None, description='只传本次更改，面积、极性、填孔传 null 恢复默认')
    prefer: Literal['A', 'B', 'C'] | None = Field(default=None, description='只表达偏好，不应用')
    plans: list[Trial] = Field(default_factory=lambda: [Trial()], min_length=1, max_length=3)
    adjacent: bool = Field(default=False, description='只给一个基准，服务端按有效读数生成上下档')
    polarity: Literal['bright', 'dark'] | None = None
    min_area: int | None = Field(default=None, ge=1, le=2**31-1)
    fill: bool | None = None
    keep_picks: bool | None = Field(default=None, strict=True, description='省略沿用画布已有点选，true 要求有点选，false 比较全部达标连通域')
    preserve: list[Literal['polarity', 'min_area', 'fill', 'threshold']] = Field(default_factory=list, max_length=4)
    small_limit: int = Field(default=64, ge=1, le=2**31-1)
    inspect: list[Literal['A', 'B', 'C']] | None = Field(default=None, min_length=1, max_length=3,
        description='只查看本会话最近一组的现有方案或与 A 的差异，不能与试算参数同传')

    compare_goal: Preference | None = Field(default=None, description='比较已有组的目标保留和背景误选，省略字母看全组，可配 inspect')

    @model_validator(mode='after')
    def shape(self):
        keys = self.model_fields_set
        if 'recommend' in keys:
            if not self.recommend or keys & {'plans', 'adjacent', 'inspect', 'prefer', 'changes', 'compare_goal'}:
                raise ValueError('推荐与普通试算、查看、续改互斥')
            if 'based_on' in keys and (not self.based_on or keys != {'based_on', 'recommend'}
                    or self.recommend.compare != 'thresholds' or self.recommend.channel):
                raise ValueError('继承通道和设置仅传 based_on 和 recommend.compare=thresholds')
        elif keys & {'based_on', 'changes'} and (keys != {'based_on', 'changes'} or not self.based_on or not self.changes):
            raise ValueError('续改只传 based_on 和 changes')
        if 'prefer' in keys and (keys != {'prefer'} or not self.prefer):
            raise ValueError('偏好只传 prefer')
        if self.adjacent and len(self.plans) != 1:
            raise ValueError('生成上下档时仅传基准')
        if 'compare_goal' in keys and (not self.compare_goal or keys - {'inspect', 'compare_goal'}):
            raise ValueError('比较已有方案请只传 compare_goal 和可选 inspect')
        if 'inspect' in keys and (not self.inspect or keys - {'inspect', 'compare_goal'}):
            raise ValueError('查看已有结果只传 inspect')
        if any(getattr(self, k) is None for k in self.model_fields_set & {'polarity', 'min_area', 'fill'}):
            raise ValueError('仅 threshold 支持 null')
        return self


TOOLS = {
    'annotations.band_validation': (BandValidation, '准备冻结候选的逐图、实物或批次比较与逐组留出，回看分组、稳定性和逐图误差。不能启动、声明或应用。'),
    'annotations.band_eligibility': (BandEligibility, '只读核验波段方案的已保存开发标注资格、清单、补充声明和逐图追问。无分割评分。'),
    'annotations.band_options': (BandOptions, '当前标注单图的可用波段、读数分布、参数约束或仅查笔画建议，不替换试算。'),
    'annotations.band_preview': (BandPreview, '当前标注单图 L0 形态试算或 L1 目标与背景笔画推荐波段和阈值、比较、续改。只读。'),
}


def run(args):
    from ..band_trials import execute
    request = band_request.get()
    if not request or request.session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话画布重新试算。')
    return execute(request, args)
