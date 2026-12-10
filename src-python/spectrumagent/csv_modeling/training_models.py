"""Version 2 accepts only four training-fitted steps, not the general Step union."""
from typing import Annotated,Literal
from pydantic import Field as Bound,create_model
from spectrumagent.experiments.schema import Center,Standard,PCA,MSC
from spectrumagent.clarification import Field
from .models import Parameters,Prepare,FILES,methods as legacy_methods

MODELS={'center':Center,'standard_scale':Standard,'pca':PCA,'msc':MSC}
Method=Literal['center','standard_scale','pca','msc']
MAX_STEPS=12
Order=Annotated[list[Method],Bound(max_length=MAX_STEPS)]
FILES_V2=(*FILES,'preprocessing.json')

def key(i,op,name):return f't{i}_{op}_{name}'

def parameter_definitions():
    for i in range(MAX_STEPS):
        for op,model in MODELS.items():
            for name,f in model.model_fields.items():
                if name!='op':yield i,op,name,f,Annotated[f.annotation,*f.metadata] if f.metadata else f.annotation

ParametersV2=create_model('TrainingModelParameters',__base__=Parameters,
    training_order=(Order,Bound(default_factory=list)),
    **{key(i,op,name):(annotation|None,None) for i,op,name,f,annotation in parameter_definitions()})

class PrepareV2(Prepare):
    configuration_version:Literal[2]
    parameters:ParametersV2=Bound(default_factory=ParametersV2)

def fields():
    from .service import fields as base
    common=base()[:-1]
    result=[*common,Field('training_order',Order,'请明确训练集内拟合的有序步骤；仅支持 center/standard_scale/pca/msc，空列表表示直接建模。',priority=0)]
    for i,op,name,f,annotation in parameter_definitions():
        result.append(Field(key(i,op,name),annotation,
            f'训练链第{i+1}步 {op}：'+('请明确 PCA 分量数，区别于模型 PLS 潜变量数。' if op=='pca' else f'请明确 {name}。'),
            dependencies=('training_order',),active=lambda v,i=i,op=op:len(v['training_order'])>i and v['training_order'][i]==op,
            required=f.is_required(),priority=4+i))
    result.append(Field('frozen_split',dict,'由可信服务冻结实际训练/测试行，不要求用户填写。',
        dependencies=('task','model','split_mode','grouping','seed','training_order'),priority=1000))
    return tuple(result)

def compile_steps(values):
    # Validate against the existing strict parameter models and keep exact order.
    return [MODELS[op].model_validate(dict(op=op,**{name:values[key(i,op,name)] for name in MODELS[op].model_fields
        if name!='op' and key(i,op,name) in values})) for i,op in enumerate(values['training_order'])]

def config(values):
    from .split import config as base
    return {**base(values),'training_order':values['training_order'],**{key(i,op,name):values[key(i,op,name)]
        for i,op in enumerate(values['training_order']) for name in MODELS[op].model_fields
        if name!='op' and key(i,op,name) in values}}

def methods():
    from spectrumagent.operator_catalog import identity
    result=legacy_methods()
    return {**result,'protocol':'csv-model/2','implementation_version':'2','configuration_version':2,
        'read_protocols':['csv-model/1','csv-model/2','csv-model/3'],
        'search':{'configuration_version':3,'protocol':'csv-model/3','fit_scope':'train_fold','models':['pls','svm','rf'],
            'preprocessing_presets':[{'label':'保留输入','steps':[]},{'label':'SNV','steps':[{'op':'snv','params':{}}]},
                {'label':'L2 归一化','steps':[{'op':'l2','params':{}}]}]},
        'training_operators':{op:dict(label=label,**identity(op,1,adapter='experiments.pipeline'),
            fit_scope='train',parameters=model.model_json_schema())
            for (op,model),label in zip(MODELS.items(),['训练集均值中心化','训练集标准化','PCA','MSC'])},
        'limitations':['training-only fitted chain; no train_fold/CV','no fitted upstream history',
            'no missing targets/features','closed set only','no transformed-table export','no new-data prediction']}
