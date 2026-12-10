"""Freeze the untouched holdout and group-closed CV folds before authorization."""
import numpy as np
from sklearn.model_selection import GroupKFold,StratifiedKFold,KFold
from spectrumagent.tasks.service import digest
from spectrumagent.csv_store.store import fail
from . import training_split,split
from .search_models import base,config

def folds(data,values,train):
    y=np.array([str(data.table.y[i]) for i in train])
    try:
        if values['grouping']=='independent':
            cv=StratifiedKFold(values['search_folds'],shuffle=True,random_state=values['seed']) if values['task']=='classification' else KFold(values['search_folds'],shuffle=True,random_state=values['seed'])
            pairs=cv.split(np.zeros((len(train),1)),y)
        else:
            cv=GroupKFold(values['search_folds'])
            pairs=cv.split(np.zeros((len(train),1)),y,split.groups(data,values)[train])
        result=[]
        ids=data.metadata.rows.row_ids
        for a,b in pairs:
            if len(a)<3 or not len(b):fail('每折至少需要3条训练观测和1条验证观测','CSV_SEARCH_CAPACITY')
            if values['task']=='classification' and set(y[a])!=set(y):
                fail('每个训练折必须包含所有训练类别，请调整折数或分组','CSV_SEARCH_CLOSED_SET')
            result.append(dict(train_row_ids=[ids[int(train[i])] for i in a],validation_row_ids=[ids[int(train[i])] for i in b]))
        return result
    except ValueError as error:fail('训练集容量无法完成指定交叉验证：'+str(error),'CSV_SEARCH_CAPACITY')

def validate(data,values,plan):
    if plan.get('profile')!='csv-search-split/1' or plan.get('configuration')!=config(values) or plan.get('config_sha256')!=digest(config(values)):
        fail('寻优范围或预处理配置已变化，请重新核验','CSV_MODEL_SPLIT_STALE')
    translated={**plan,'profile':'csv-fixed-split/1','configuration':split.config(base(values)),'config_sha256':digest(split.config(base(values)))}
    train,test=split.validate(data,base(values),translated,check_model_capacity=False)
    if plan.get('split_id')!=digest({k:plan[k] for k in ('input','train_row_ids','test_row_ids','partition_sha256')}):
        fail('留出行清单身份不符','CSV_MODEL_SPLIT_STALE')
    if plan.get('folds')!=folds(data,values,train):fail('训练折清单已变化或包含留出集','CSV_SEARCH_FOLDS')
    return train,test

def freeze(data,values,previous=None):
    if previous and previous.get('partition_sha256')==digest(training_split.partition(values)):
        plan=dict(previous)
    else:plan=split.freeze(data,base(values),check_model_capacity=False)
    plan['partition_sha256']=digest(training_split.partition(values))
    plan['split_id']=digest({k:plan[k] for k in ('input','train_row_ids','test_row_ids','partition_sha256')})
    translated={**plan,'profile':'csv-fixed-split/1','configuration':split.config(base(values)),'config_sha256':digest(split.config(base(values)))}
    train,_=split.validate(data,base(values),translated,check_model_capacity=False)
    plan.update(profile='csv-search-split/1',configuration=config(values),config_sha256=digest(config(values)),folds=folds(data,values,train))
    validate(data,values,plan)
    return plan
