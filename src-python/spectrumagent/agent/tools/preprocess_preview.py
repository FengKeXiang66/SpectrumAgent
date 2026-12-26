"""Business choices only. No source identifiers, seeds, fitted values or grants."""
from typing import Literal

from pydantic import Field, model_validator
from spectrumagent.data import DataError
from . import ToolInput
from ..tool_context import band_request, owner_session

TOOL = 'preprocess.preview'
ADOPT = 'preprocess.adoption'


class Adopt(ToolInput):
    source: Literal['training', 'image', 'table']
    group: str = Field(min_length=36, max_length=36, description='preprocess_candidates 中对应来源的 group')
    plan: Literal['A', 'B', 'C']
    revision: int = Field(ge=0, description='试算目标修订，0 表示新草稿')
    scope: Literal['all', 'fields']
    step: int | None = Field(None, ge=1, le=12, description='局部采纳的原步骤，从 1 起')
    fields: list[Literal['window','polyorder','derivative','order','mode','delta_nm','ddof','epsilon',
                         'n_components','method','zero_std','clip']] | None = Field(None, min_length=1)
    output_name: str | None = Field(None, min_length=1, max_length=100)

    @model_validator(mode='after')
    def validate_scope(self):
        if self.scope == 'fields':
            if not self.revision or not self.step or not self.fields or len(set(self.fields)) != len(self.fields):
                raise ValueError('局部采纳请明确已有步骤和参数名')
        elif self.step is not None or self.fields is not None:
            raise ValueError('整体采纳不能夹带局部字段')
        name = self.output_name
        if name is not None and (self.source != 'table' or not name.strip() or any(c in name for c in '/\\:\r\n')):
            raise ValueError('仅独立表可指定有效输出名')
        return self


class Change(ToolInput):
    op: Literal['sg_smooth', 'sg_derivative', 'snv', 'standardize']
    step: int | None = Field(None, ge=1, description='已有步骤位置，从 1 起。同名多步必须指定')
    append: bool = Field(False, description='明确追加同名步骤才传 true')
    window: int | None = None
    polyorder: int | None = None
    order: int | None = None
    mode: Literal['interp', 'mirror', 'constant', 'nearest', 'wrap'] | None = None
    method: Literal['standard', 'minmax', 'area', 'vector'] | None = None
    zero_std: Literal['zeros', 'nan', 'error'] | None = None

    @model_validator(mode='after')
    def supplied(self):
        if self.step and self.append or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('已有步骤与追加互斥，保持项请省略')
        return self


class Proposal(ToolInput):
    changes: list[Change] = Field(max_length=12, description='按顺序叠加。空列表表示完整原配方')


class ImageTrial(ToolInput):
    mode: Literal['compare', 'revise', 'correct', 'inspect', 'prepare', 'clarify']
    scope: Literal['current', 'session', 'intake'] = 'current'
    image: int | None = Field(None, ge=1, description='所指清单编号，禁止用局部序号代替')
    region: Literal['labeled', 'unlabeled'] = 'labeled'
    baseline: Literal['input', 'draft', 'saved', 'selected'] = 'input'
    recipe: str | None = Field(None, min_length=1, max_length=100, description='已保存配方的准确名称或代码')
    plans: list[Proposal] = Field(default_factory=list, min_length=1, max_length=3)
    plan: Literal['A', 'B', 'C'] | None = None
    changes: list[Change] = Field(default_factory=list, min_length=1, max_length=12)
    show: Literal['summary', 'curves', 'details', 'parameters', 'closest'] = 'summary'
    nm: list[float] | None = Field(None, min_length=2, max_length=2)
    question: Literal['target', 'image', 'plan', 'baseline', 'region', 'step'] = 'target'

    @model_validator(mode='after')
    def intent(self):
        keys = self.model_fields_set - {'mode', 'show', 'nm'}
        if self.mode == 'compare':
            valid = (keys <= {'scope','image','region','baseline','recipe','plans'} and self.plans
                     and (self.scope == 'current') == (self.image is None)
                     and (self.baseline == 'saved') == bool(self.recipe))
        elif self.mode in ('revise', 'correct'):
            valid = keys == {'plan','changes'} and self.plan and self.changes
        elif self.mode in ('inspect', 'prepare'):
            valid = keys <= {'plan'}
        else:
            valid = keys <= {'question'}
        if not valid:
            raise ValueError('请分别提交新比较、指定方案的修改或回看请求')
        return self


class SpectralChange(ToolInput):
    op: Literal['savgol', 'snv', 'l2', 'center', 'standard_scale', 'msc', 'pca',
                'crop', 'resample', 'absorbance', 'continuum']
    step: int | None = Field(None, ge=1, le=12)
    append: bool = False
    window: int | None = None
    polyorder: int | None = None
    derivative: int | None = None
    delta_nm: float | None = None
    mode: Literal['interp', 'mirror', 'constant', 'nearest', 'wrap'] | None = None
    ddof: int | None = None
    epsilon: float | None = None
    n_components: int | None = None
    range: list[float] | None = Field(None, min_length=2, max_length=2)
    target: list[float] | None = Field(None, min_length=2, max_length=4096)
    grid_nm: list[float] | None = Field(None, min_length=3, max_length=3,
                                        description='等距重采样简写 [起点,终点,间隔]，与 target 互斥')
    method: Literal['linear', 'spline', 'convex_hull', 'endpoints'] | None = None
    clip: bool | None = None

    @model_validator(mode='after')
    def supplied(self):
        if self.step and self.append or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('请指定已有步骤或追加，保持项省略')
        if self.grid_nm and (self.target or self.op != 'resample'):
            raise ValueError('等距网格只用于重采样，与显式目标轴互斥')
        return self


class SpectralPlan(ToolInput):
    changes: list[SpectralChange] = Field(max_length=12)


class SpectralTrial(ToolInput):
    source: Literal['training', 'table', 'native']
    mode: Literal['compare', 'revise', 'correct', 'inspect', 'prepare', 'clarify']
    table: str | int | None = Field(None, description='项目表原名或项目 CSV 清单一基编号')
    candidate: bool = Field(False, description='仅用户明确指定当前训练候选')
    prefix: int | None = Field(None, ge=1, le=12, description='仅明确只计算训练原链前几步')
    plans: list[SpectralPlan] = Field(default_factory=list, min_length=1, max_length=3)
    plan: Literal['A', 'B', 'C'] | None = None
    changes: list[SpectralChange] = Field(default_factory=list, min_length=1, max_length=12)
    show: Literal['summary', 'curves', 'details', 'parameters', 'closest', 'fit'] = 'summary'
    output_name: str | None = Field(None, min_length=1, max_length=100, description='独立表新建配置的明确输出名')
    view_step: int | None = Field(None, ge=1, le=12, description='只查看第几步的实际输入输出')
    nm: list[float] | None = Field(None, min_length=2, max_length=2)
    question: Literal['target', 'table', 'plan', 'step', 'position'] = 'target'

    @model_validator(mode='after')
    def intent(self):
        keys = self.model_fields_set - {'source', 'mode', 'show', 'view_step', 'nm'}
        if self.mode == 'compare':
            allowed = {'training': {'prefix', 'candidate'}, 'table': {'table'}, 'native': set()}
            valid = keys <= allowed[self.source] | {'plans'} and self.plans
        elif self.mode == 'prepare':
            valid = keys <= ({'plan', 'output_name'} if self.source == 'table' else {'plan'})
        elif self.mode in ('revise', 'correct'):
            valid = keys == {'plan', 'changes'} and self.plan and self.changes
        elif self.mode == 'inspect':
            valid = keys <= {'plan'}
        else:
            valid = keys <= {'question'}
        if not valid or self.source == 'native' and self.mode not in ('clarify', 'compare', 'inspect'):
            raise ValueError('请分开指定来源、比较、续改或回看，禁止跨来源继承')
        return self


TOOLS = {
    ADOPT: (Adopt, '引用试算结果改参数时使用。按候选字母或序号保存，保留来源。局部采用如仅用窗口时 scope=fields、fields=["window"]、step=对应步骤号，整套用 scope=all。'
            '新建独立表配置需用户指定输出名。询问、转述、否定、含糊短答不采纳。不会启动任务。'),
    TOOL: (ImageTrial | SpectralTrial, '只读配对试算。单图沿用原参数，实验训练草稿用 source=training，独立开发 CSV 用 table，原生建模冻结计划用 native 核对限制。prepare 只核对选项和草稿差异，不写入、不执行。')}


def run(args):
    from ..preprocess_trials import execute
    tools = band_request.get()
    if not tools or tools.session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话核对来源。')
    if isinstance(args, Adopt):
        from ..preprocess_adoption import adopt
        return adopt(tools, args)
    return execute(tools, args)
