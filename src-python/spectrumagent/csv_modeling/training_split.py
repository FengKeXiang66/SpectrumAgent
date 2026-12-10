"""Reuse all v1 row/leakage checks; defer model rank checks to the fitted matrix."""
from spectrumagent.csv_store.store import fail
from spectrumagent.tasks.service import digest
from . import split as legacy
from .training_models import config,compile_steps

PARTITION=('task','split_mode','grouping','seed','test_fraction','train_batches','test_batches','independent_rows_confirmed')

def partition(values):return {k:values[k] for k in PARTITION if k in values}

def preflight(data,values,n_train):
    width=data.X.shape[1]
    for step in compile_steps(values):
        if step.op=='pca':
            if step.n_components>min(n_train-1,width):
                fail('PCA 分量数超过实际训练行数减一或当前特征数；不自动裁减','CSV_MODEL_PCA_CAPACITY')
            width=step.n_components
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
