"""Search configuration is a new version; existing manual drafts keep v1/v2."""
from typing import Annotated,Literal
from pydantic import Field as Bound,FiniteFloat,TypeAdapter,ValidationError,with_config,ConfigDict
from typing_extensions import TypedDict,NotRequired
from spectrumagent.clarification import Field
from spectrumagent.csv_preprocessing.models import PartialStep,Method
from .models import Model,Prepare
from .training_models import ParametersV2,fields as training_fields,config as training_config

TypedChains=Annotated[list[list[PartialStep]],Bound(min_length=1)]
@with_config(ConfigDict(extra='forbid',strict=True))
class CandidateStep(TypedDict):
    op:Method
    params:NotRequired[dict[str,str|bool|int|float|list[int|float]]]
Chains=Annotated[list[list[CandidateStep]],Bound(min_length=1)]
Models=Annotated[list[Model],Bound(min_length=1)]
Components=Annotated[list[Annotated[int,Bound(ge=1,le=256)]],Bound(min_length=1)]
Costs=Annotated[list[Annotated[FiniteFloat,Bound(gt=0,le=1000000)]],Bound(min_length=1)]
Trees=Annotated[list[Annotated[int,Bound(ge=1,le=1000)]],Bound(min_length=1)]
Folds=Annotated[int,Bound(ge=2)]

class SearchParameters(ParametersV2):
    search_model_mode:Literal['manual','automatic']|None=None
    search_folds:Folds|None=None
    search_preprocessing:TypedChains|None=None
    search_models:Models|None=None
    search_components:Components|None=None
    search_C:Costs|None=None
    search_trees:Trees|None=None

class PrepareSearch(Prepare):
    configuration_version:Literal[3]
    parameters:SearchParameters=Bound(default_factory=SearchParameters)

def fields():
    def valid_chains(value,_):
        try:TypeAdapter(TypedChains).validate_python(value,strict=True)
        except ValidationError as error:return '候选预处理链参数无效：'+str(error)
        return None
    excluded={'model','n_components','C','n_estimators','frozen_split'}
    result=[f for f in training_fields() if f.name not in excluded]
    result.extend([
        Field('search_folds',Folds,'请明确训练集内交叉验证折数。',priority=1),
        Field('search_model_mode',Literal['manual','automatic'],'模型参数为手动固定或自动搜索。',required=False,priority=1),
        Field('search_preprocessing',Chains,'请明确候选预处理链，空链 [] 表示保留输入；只支持已接入的无拟合算子。',validate=valid_chains,priority=1),
        Field('search_models',Models,'请选择寻优模型 pls / svm / rf，可多选。',priority=1),
        Field('search_components',Components,'请明确 PLS 潜变量候选值。',dependencies=('search_models',),active=lambda v:'pls' in v['search_models'],priority=2),
        Field('search_C',Costs,'请明确 SVM/SVR C 的候选值。',dependencies=('search_models',),active=lambda v:'svm' in v['search_models'],priority=2),
        Field('search_trees',Trees,'请明确随机森林树数候选值。',dependencies=('search_models',),active=lambda v:'rf' in v['search_models'],priority=2),
        Field('frozen_split',dict,'服务冻结留出集与训练内验证折，不要求用户填写。',
            dependencies=('task','split_mode','grouping','seed','training_order','search_folds','search_models','search_preprocessing'),priority=1000),
    ])
    return tuple(result)

def base(values):
    # This placeholder validates data/partition only; it is never fitted.
    return {**values,'model':'pls','n_components':1}

def config(values):
    return {k:v for k,v in training_config(base(values)).items() if k not in ('model','n_components','C','n_estimators')}|{
        k:v for k,v in values.items() if k.startswith('search_')}

def chosen(values,candidate):
    result={k:v for k,v in values.items() if not k.startswith('search_') and k!='frozen_split'}
    result.update(candidate['model_parameters'])
    return result
