"""Reuse all v1 row/leakage checks; defer model rank checks to the fitted matrix."""
from spectrumagent.csv_store.store import fail
from spectrumagent.tasks.service import digest
from . import split as legacy
from .training_models import config,compile_steps

PARTITION=('task','split_mode','grouping','seed','test_fraction','train_batches','test_batches','independent_rows_confirmed')

def partition(values):return {k:values[k] for k in PARTITION if k in values}

def preflight(data,values,n_train):
    width=data.X.shape[1];state_bytes=0
    for step in compile_steps(values):
        if step.op=='pca':
            if step.n_components>min(n_train-1,width):
                fail('PCA 分量数超过实际训练行数减一或当前特征数；不自动裁减','CSV_MODEL_PCA_CAPACITY')
            if step.n_components*width*8>16*1024*1024:
                fail('单步 PCA 分量状态超过16MiB预算','CSV_MODEL_RESOURCE_LIMIT')
            if n_train*width*24+min(n_train,width)**2*8>256*1024*1024:
                fail('PCA 稠密计算预算超过256MiB估计上限；不降级算法','CSV_MODEL_RESOURCE_LIMIT')
            state_bytes+=(step.n_components*width+width+3*step.n_components)*8
            width=step.n_components
        else:state_bytes+=width*(24 if step.op=='standard_scale' else 8)
    if state_bytes>20*1024*1024:fail('训练处理链原始冻结数组合计超过20MiB预算','CSV_MODEL_RESOURCE_LIMIT')
    if values['model']=='pls' and values['n_components']>min(n_train-1,width):
        fail('PLS 潜变量超过变换后的训练特征容量；实际秩将在拟合后进一步核验','CSV_MODEL_COMPONENTS')

def validate(data,values,plan):
    if (plan.get('profile')!='csv-fixed-split/2' or plan.get('configuration')!=config(values) or
        plan.get('config_sha256')!=digest(config(values)) or plan.get('partition_sha256')!=digest(partition(values))):
        fail('训练处理链、模型或划分配置已变化，原划分绑定失效','CSV_MODEL_SPLIT_STALE')
    translated={**plan,'profile':'csv-fixed-split/1','configuration':legacy.config(values),'config_sha256':digest(legacy.config(values))}
    train,test=legacy.validate(data,values,translated,check_model_capacity=not bool(values['training_order']))
    if plan.get('split_id')!=digest({k:plan[k] for k in ('input','train_row_ids','test_row_ids','partition_sha256')}):
        fail('冻结 split_id 与实际行清单不符','CSV_MODEL_SPLIT_STALE')
    preflight(data,values,len(train))
    return train,test

def freeze(data,values,previous=None):
    if previous and previous.get('profile')=='csv-fixed-split/2' and previous.get('partition_sha256')==digest(partition(values)):
        # Configuration changes never seek a more favourable random partition.
        plan=dict(previous)
    else:plan=legacy.freeze(data,values,check_model_capacity=False)
    plan.update(profile='csv-fixed-split/2',configuration=config(values),config_sha256=digest(config(values)),partition_sha256=digest(partition(values)))
    plan['split_id']=digest({k:plan[k] for k in ('input','train_row_ids','test_row_ids','partition_sha256')})
    validate(data,values,plan)
    return plan
