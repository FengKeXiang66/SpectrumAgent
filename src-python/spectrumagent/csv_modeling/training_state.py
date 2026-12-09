"""Explicit, bounded frozen-state encoding for SpectralPipeline; never fits on read."""
import base64
from pathlib import Path
from hashlib import sha256
import numpy as np
import sklearn
from sklearn.decomposition import PCA
from sklearn.preprocessing import StandardScaler
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.csv_store.store import fail,json_bytes
from spectrumagent.tasks.service import digest
from spectrumagent.operator_catalog import identity

PROFILE='csv-training-preprocessing/1'
MAX_STATE=32*1024*1024
SCALER_KEYS=('mean_','var_','scale_','n_samples_seen_','n_features_in_')
PCA_KEYS=('mean_','components_','explained_variance_','explained_variance_ratio_','singular_values_','noise_variance_','n_components_','n_features_in_','n_samples_')

class TrainingPipeline(SpectralPipeline):
    @staticmethod
    def _step(X,step,fitted=None):
        if fitted is None and step.op=='pca':
            maximum=min(len(X)-1,X.shape[1],int(np.linalg.matrix_rank(X-X.mean(axis=0))))
            if step.n_components>maximum:
                fail(f'PCA 分量超过该步骤实际训练输入容量，最多 {maximum}；不裁减或重新划分','CSV_MODEL_PCA_CAPACITY')
        return SpectralPipeline._step(X,step,fitted)

def array(value):
    if value is None:return None
    a=np.asarray(value)
    if a.dtype.kind not in 'fiub' or not np.isfinite(a).all():fail('拟合状态含非法或非有限值','CSV_MODEL_STATE')
    a=np.array(a,dtype=a.dtype.newbyteorder('<'),copy=True,order='C')
    return dict(dtype=a.dtype.str,shape=list(a.shape),encoding='base64-le',data=base64.b64encode(a.tobytes()).decode('ascii'))

def decode(value):
    if value is None:return None
    try:
        if set(value)!={'dtype','shape','encoding','data'} or value['encoding']!='base64-le':raise ValueError('array layout')
        dtype=np.dtype(value['dtype']);shape=value['shape'];raw=base64.b64decode(value['data'],validate=True)
        if dtype.kind not in 'fiub' or dtype.byteorder=='>' or len(shape)>2 or any(type(n) is not int or n<0 for n in shape) or len(raw)>MAX_STATE:raise ValueError('array bounds')
        a=np.frombuffer(raw,dtype=dtype).reshape(shape).copy()
        if not np.isfinite(a).all():raise ValueError('nonfinite state')
        return a
    except (ValueError,TypeError,KeyError) as error:fail('冻结数组编码不完整或损坏：'+str(error),'CSV_MODEL_STATE')

def snapshot(pipeline,data,plan,context):
    if pipeline.fitted is None or len(pipeline.fitted)!=len(pipeline.steps):fail('训练处理链缺少实际冻结状态','CSV_MODEL_STATE')
    original=data.metadata.axis.model_dump(mode='json');axis=dict(original);records=[]
    implementation=dict(adapter='experiments.pipeline.SpectralPipeline',implementation_version='1',
        source_sha256=sha256(Path(__file__).parents[1].joinpath('experiments/pipeline.py').read_bytes()).hexdigest(),
        state_encoder_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),numpy=np.__version__,sklearn=sklearn.__version__)
    for index,(step,fitted) in enumerate(zip(pipeline.steps,pipeline.fitted)):
        params=step.model_dump(mode='json')
        if step.op=='msc':state=dict(reference=array(fitted));estimator_parameters=None
        else:
            names=SCALER_KEYS if step.op in ('center','standard_scale') else PCA_KEYS
            state={name:array(getattr(fitted,name)) for name in names};estimator_parameters=fitted.get_params()
        payload=dict(index=index,operation=identity(step.op,1,adapter='experiments.pipeline'),implementation=implementation,parameters=params,
            estimator_parameters=estimator_parameters,state=state,input_axis=axis)
        payload['state_sha256']=digest(payload)
        if step.op=='pca':
            axis=dict(axis_kind='component',feature_count=step.n_components,wavelengths=None,wavelength_unit=None,
                labels=['PC'+str(i+1) for i in range(step.n_components)],transform_sha256=digest([r['state_sha256'] for r in records]+[payload['state_sha256']]))
        payload['output_axis']=axis;records.append(payload)
    value=dict(profile=PROFILE,implementation=implementation,steps=records,input_axis=original,output_axis=axis,
        input_n_features=data.X.shape[1],output_n_features=axis['feature_count'],fit_scope='train',
        train_row_ids=list(plan['train_row_ids']),train_row_ids_sha256=digest(plan['train_row_ids']),
        split_id=plan['split_id'],split_sha256=digest(plan),input=plan['input'],task_id=context['task_id'])
    value['state_sha256']=digest(value)
    value['transform_fingerprint']=digest(dict(profile=PROFILE,input=value['input'],split_id=value['split_id'],
        training_rows=value['train_row_ids_sha256'],state_sha256=value['state_sha256'],output_axis=axis))
    if len(json_bytes(value))>MAX_STATE:fail('冻结处理状态超过32MiB上限','CSV_MODEL_RESOURCE_LIMIT')
    return value

def restore(value):
    """Reconstruct only allowlisted fitted objects from registered JSON; no fit path."""
    if value.get('profile')!=PROFILE or value.get('fit_scope')!='train':fail('冻结处理状态协议或范围不符','CSV_MODEL_STATE')
    body={k:v for k,v in value.items() if k not in ('state_sha256','transform_fingerprint')}
    if value.get('state_sha256')!=digest(body) or value.get('train_row_ids_sha256')!=digest(value['train_row_ids']):fail('冻结状态摘要不符','CSV_MODEL_STATE')
    expected=digest(dict(profile=PROFILE,input=value['input'],split_id=value['split_id'],training_rows=value['train_row_ids_sha256'],
        state_sha256=value['state_sha256'],output_axis=value['output_axis']))
    if expected!=value.get('transform_fingerprint'):fail('变换指纹不符','CSV_MODEL_STATE')
    from .training_models import MODELS
    if not isinstance(value['steps'],list) or len(value['steps'])>12:fail('冻结处理链超限','CSV_MODEL_STATE')
    steps=[];objects=[];axis=value['input_axis']
    if axis['feature_count']!=value['input_n_features']:fail('原输入轴不符','CSV_MODEL_STATE')
    for i,record in enumerate(value['steps']):
        payload={k:v for k,v in record.items() if k not in ('state_sha256','output_axis')}
        if record['index']!=i or record['input_axis']!=axis or digest(payload)!=record['state_sha256']:fail('处理步骤顺序、轴或状态不符','CSV_MODEL_STATE')
        op=record['parameters']['op']
        if op not in MODELS:fail('冻结状态包含未开放步骤','CSV_MODEL_STATE')
        step=MODELS[op].model_validate(record['parameters']);state=record['state']
        if record['operation']!=identity(op,1,adapter='experiments.pipeline'):fail('冻结算子身份不符','CSV_MODEL_STATE')
        width=axis['feature_count']
        if op=='msc':
            if set(state)!={'reference'}:fail('MSC 冻结参考缺失','CSV_MODEL_STATE')
            fitted=decode(state['reference'])
            if fitted is None or fitted.shape!=(width,) or np.dot(fitted-fitted.mean(),fitted-fitted.mean())<=step.epsilon:fail('MSC 参考谱退化或列数不符','CSV_MODEL_STATE')
        else:
            if set(state)!=set(PCA_KEYS if op=='pca' else SCALER_KEYS):fail('冻结统计量不完整','CSV_MODEL_STATE')
            fitted=PCA(**record['estimator_parameters']) if op=='pca' else StandardScaler(**record['estimator_parameters'])
            for name,encoded in state.items():
                decoded=decode(encoded);setattr(fitted,name,decoded.item() if decoded is not None and decoded.size==1 and name in {'n_samples_seen_','n_features_in_','n_components_','n_samples_','noise_variance_'} else decoded)
            if fitted.n_features_in_!=width or fitted.mean_.shape!=(width,):fail('训练统计量维度不符','CSV_MODEL_STATE')
            if op=='pca':
                if fitted.components_.shape!=(step.n_components,width) or fitted.n_components_!=step.n_components:fail('PCA 实际分量状态不符','CSV_MODEL_STATE')
            elif fitted.with_std!=(op=='standard_scale') or not fitted.with_mean:fail('中心化/标准化实际配置不符','CSV_MODEL_STATE')
            elif op=='standard_scale' and (fitted.scale_ is None or fitted.scale_.shape!=(width,) or np.any(fitted.scale_<=0)):fail('标准化实际比例不符','CSV_MODEL_STATE')
        output=record['output_axis']
        if op=='pca':
            expected_axis=dict(axis_kind='component',feature_count=step.n_components,wavelengths=None,wavelength_unit=None,
                labels=['PC'+str(j+1) for j in range(step.n_components)],transform_sha256=digest([r['state_sha256'] for r in value['steps'][:i+1]]))
            if output!=expected_axis:fail('PCA 输出组件轴或状态身份不符','CSV_MODEL_STATE')
        elif output!=axis:fail('逐列处理不能改写特征轴','CSV_MODEL_STATE')
        steps.append(step);objects.append(fitted);axis=record['output_axis']
    if axis!=value['output_axis'] or axis['feature_count']!=value['output_n_features']:fail('模型输入轴不符','CSV_MODEL_STATE')
    pipeline=TrainingPipeline(steps);pipeline.fitted=objects
    return pipeline
