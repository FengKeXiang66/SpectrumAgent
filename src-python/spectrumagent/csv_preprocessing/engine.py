"""Axis/semantic checks and table adaptation of existing numerical implementations."""
from copy import deepcopy
import numpy as np
from spectrumagent.contracts import schema_v2 as v2,schema_v3 as v3
from spectrumagent.contracts.csv_v3 import encode_csv,missing_statistics
from spectrumagent.csv_store import Bundle
from spectrumagent.csv_store.store import MAX_VALUES,fail,json_bytes,sha
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.preprocess.operators.crop import crop
from spectrumagent.preprocess.operators.resample import resample
from .models import MODELS,REQUEST_MODELS,key

def identity(op,params=None):
    canonical=dict(snv='snv',l2='vector_normalize',absorbance='absorbance',continuum='continuum_removal',crop='wavelength_crop',resample='wavelength_resample')
    name=('savgol_smooth' if (params or {}).get('derivative')==0 else 'savgol_derivative') if op=='savgol' else canonical[op]
    return dict(canonical_id='spectral.'+name,adapter='csv.preprocess.'+op,implementation_version='1')

def physical(axis):
    if axis.axis_kind!='wavelength' or axis.wavelength_unit not in ('nm','um','µm','μm'):
        fail('此步骤需要当前实际物理波长（nm/um），不能以未知轴或组件轴代替','CSV_PREPROCESS_AXIS')
    return np.asarray(axis.wavelengths,dtype=np.float64)*(1 if axis.wavelength_unit=='nm' else 1000)

def sealed_axis(axis,values,unit,operation):
    body=axis.model_dump();body.update(feature_count=len(values),wavelengths=list(map(float,values)),wavelength_unit=unit,axis_sha256=None)
    if axis.fingerprint_policy=='implementation_bound':body['implementation']=operation
    try:model=v2.Axis.model_validate(body)
    except ValueError as error:fail('输出物理波长轴无效：'+str(error)[:350],'CSV_PREPROCESS_AXIS')
    body['axis_sha256']=v2.axis_fingerprint(model)
    return v2.Axis.model_validate(body)

def compile_plan(document,parameters):
    axis=document.axis;values=document.values;plan=[];n=document.matrix.shape[0]
    for i,op in enumerate(parameters['order']):
        model=MODELS[op]
        raw={name:parameters[key(i,op,name)] for name in model.model_fields if name not in ('op','source') and key(i,op,name) in parameters}
        if 'op' in model.model_fields:raw['op']=op
        source=physical(axis) if op in ('crop','resample','savgol') else None
        if op in ('crop','resample'):raw['source']=source.tolist()
        try:step=model.model_validate(raw)
        except ValueError as error:fail(f'第{i+1}步 {op} 参数与实际输入不符：{str(error)[:450]}','CSV_PREPROCESS_PARAMETERS')
        args=step.model_dump(mode='json');next_axis=axis
        if op=='crop':
            _,meta=crop(np.empty((0,axis.feature_count),dtype=np.uint8),args)
            selected=np.searchsorted(source,meta['axis'])
            next_axis=sealed_axis(axis,np.asarray(axis.wavelengths)[selected],axis.wavelength_unit,identity(op,args))
        elif op=='resample':next_axis=sealed_axis(axis,args['target'],'nm',identity(op,args))
        elif op=='savgol':
            gaps=np.diff(source)
            if (len(gaps)==0 or step.window>axis.feature_count or not np.allclose(gaps,gaps[0],rtol=1e-8,atol=1e-10) or
                    not np.isclose(step.delta_nm,gaps[0],rtol=1e-8,atol=1e-10)):
                fail('SG 窗口不能超过当前列数；当前波长须等间距且 delta_nm 与实际 nm 间隔一致','CSV_PREPROCESS_SG')
        elif op=='snv' and axis.feature_count<=step.ddof:fail('SNV 特征数必须大于 ddof','CSV_PREPROCESS_PARAMETERS')
        elif op=='continuum' and axis.feature_count<2:fail('连续统至少需要两列','CSV_PREPROCESS_PARAMETERS')
        if op=='absorbance' and (values.quantity!='reflectance' or values.stage not in ('reflectance','preprocessed') or
                values.scale not in (None,1) or values.offset not in (None,0)):
            fail('吸光度需要明确的当前反射率数值；未知、已归一化或有未应用缩放的数据不能当作反射率','CSV_PREPROCESS_REFLECTANCE')
        if n*next_axis.feature_count>MAX_VALUES or next_axis.feature_count>4096:
            fail('输出超过 CSV 的250000特征值或4096特征上限','CSV_RESOURCE_LIMIT')
        next_values=values.model_dump()
        if op=='absorbance':next_values.update(stage='absorbance',quantity='absorbance',unit=None,scale=None,offset=None,declaration_source='processing')
        elif op not in ('crop','resample'):
            next_values.update(stage='preprocessed',declaration_source='processing')
            if op!='savgol' or step.derivative:
                next_values.update(quantity='transformed',unit=None,scale=None,offset=None)
        next_values=v2.ValueSemantics.model_validate(next_values)
        plan.append((op,step,args,next_axis,next_values));axis,values=next_axis,next_values
    return plan

def build(dataset,parameters,project,artifact):
    document=dataset.metadata;plan=compile_plan(document,parameters);X=dataset.X.copy();reports=[];steps=[]
    for op,step,args,axis,values in plan:
        if op=='crop':X,report=crop(X,args)  # No float conversion, including uint64.
        else:
            if X.dtype.kind in 'iu' and parameters['precision']!='float32_lossy':
                if any(int(float(v))!=int(v) for v in X.flat):
                    fail('整数不能精确转换到 float64；裁剪可保留原值，有损计算须明确声明','CSV_PREPROCESS_PRECISION')
            X=np.asarray(X,dtype=np.float64)
            if op=='resample':X,report=resample(X,args)
            else:
                if not np.isfinite(X).all():fail('此逐谱实现要求有限输入；不填补或删除非有限行','CSV_PREPROCESS_NONFINITE',op=op)
                X,_=SpectralPipeline._step(X,step)
                report=dict(implementation='experiments.pipeline.SpectralPipeline._step',fit_performed=False)
        reports.append(dict(op=op,details={k:v.tolist() if isinstance(v,np.ndarray) else v for k,v in report.items()}))
        steps.append(dict(operation=identity(op,args),params=args,fit_state='not_required',fitted_state_sha256=None,fitted_state_ref=None))
    if parameters['precision']=='float32_lossy':
        with np.errstate(over='ignore',invalid='ignore'):X=X.astype(np.float32)
    matrix=document.matrix.model_dump();matrix.update(shape=list(X.shape),storage_dtype=X.dtype.name)
    computed=any(op!='crop' for op,*_ in plan) or parameters['precision']=='float32_lossy'
    if computed:matrix.update(value_origin='computed',precision='float32_lossy' if X.dtype==np.float32 else 'float64')
    matrix=v2.Matrix.model_validate(matrix);rows=X.tolist();y=dataset.table.y
    raw=encode_csv(rows,y,matrix=matrix,targets=document.targets,rows=document.rows,spatial=document.spatial)
    process=document.processing.model_dump()
    process.update(path='image_run' if process['b01'] else 'table_run',steps=process['steps']+steps,transform_fingerprint=None)
    if document.processing.path=='none':process['input_values']=document.values.model_dump()
    p=v2.Processing.model_validate(process)
    if p.state=='known':process['transform_fingerprint']=v2.transform_fingerprint(p)
    body=document.model_dump(mode='json')
    body.update(identity=dict(project_id=project,artifact_id=artifact,snapshot_id='csv-preprocess:'+artifact,data_fingerprint='0'*64,origin='native_v3'),
        creation='derived',parents=[dict(kind='data_model_v3',schema_version=3,project_id=project,artifact_id=document.identity.artifact_id,
            snapshot_id=document.identity.snapshot_id,data_fingerprint=document.identity.data_fingerprint,content_sha256=dataset.record['metadata_sha256'])],
        matrix=matrix.model_dump(),axis=plan[-1][3].model_dump(),values=plan[-1][4].model_dump(),processing=process,
        missing=missing_statistics(rows,y,document.targets).model_dump(),csv=dict(profile='SA-CSV-3',feature_columns=v3.feature_columns(X.shape[1]),sha256=sha(raw)))
    body['identity']['data_fingerprint']=v3.dataset_fingerprint(body)
    result=v3.DataModelV3.model_validate(body)
    evidence=deepcopy(dataset.evidence)
    evidence['provenance']=dict(parent_provenance=evidence['provenance'],parent_processing=document.processing.model_dump(mode='json'),
        parent_fitting=document.fitting.model_dump(mode='json'),input_csv_sha256=dataset.record['sha256'],input_metadata_sha256=dataset.record['metadata_sha256'],
        order=parameters['order'],step_reports=reports,new_fit_performed=False,precision=parameters['precision'])
    return Bundle(raw,json_bytes(result.model_dump(mode='json')),json_bytes(evidence))

def describe(op,params=None,version=1,context=None):
    if op not in MODELS or type(version) is not int or version!=1:raise KeyError((op,version))
    params=params or {};schema=REQUEST_MODELS[op].model_json_schema()
    variants=[dict(derivative=d) for d in (0,1,2)] if op=='savgol' else [{}]
    descriptions=dict(snv='SpectralPipeline._step，ddof=0/1；有限输入且非零标准差',l2='SpectralPipeline._step，逐行L2；零范数分母为1',
        savgol='SpectralPipeline._step/scipy；当前等间距物理波长，delta_nm 实际匹配',absorbance='SpectralPipeline._step；明确反射率前提，epsilon/clip',
        continuum='SpectralPipeline._step；band_index 上 upper hull/endpoints；零包络或非有限值拒绝',
        crop='现有 crop.crop；当前物理波长转nm，range为nm闭区间；保留dtype和非有限值',
        resample='现有 resample.resample；target为nm；linear/spline不外推，越界NaN；spline非有限行输出NaN')
    failures=[];pending=['REGISTERED_CSV_CONTENT_ORDER_PARAMETERS_AND_USER_ACTION']
    requested={**params,**({'op':op} if 'op' in REQUEST_MODELS[op].model_fields else {})}
    try:REQUEST_MODELS[op].model_validate(requested)
    except ValueError as error:
        for e in error.errors():
            if e['type']=='missing':pending.append('PARAMETER:'+str(e['loc'][0]))
            else:failures.append(e['msg'])
    from spectrumagent.operator_conditions import InputFacts
    facts=context if isinstance(context,InputFacts) else InputFacts.model_validate(context or {})
    if op in ('crop','resample','savgol'):
        if facts.axis_kind is not None and facts.axis_kind!='wavelength':failures.append('需要当前物理波长，组件/未知轴不适用')
        else:pending.append('CURRENT_PHYSICAL_AXIS_NM')
    if op not in ('crop','resample') and (facts.has_nan or facts.has_inf):failures.append('现有逐谱实现要求有限输入')
    if op=='absorbance':
        if facts.stage in ('raw_dn','unknown'):failures.append('吸光度需要明确反射率，不能把未知阶段或DN当作反射率')
        pending.append('ACTUAL_CURRENT_REFLECTANCE_QUANTITY_AND_SCALE')
    if op=='savgol' and not failures and facts.axis_values is not None:
        gaps=np.diff(facts.axis_values)
        if len(gaps)==0 or np.any(gaps<=0) or not np.allclose(gaps,gaps[0],rtol=1e-8,atol=1e-10) or (
                'delta_nm' in params and not np.isclose(params['delta_nm'],gaps[0],rtol=1e-8,atol=1e-10)):
            failures.append('当前nm轴须等间距且与delta_nm匹配')
    selector_valid=op!='savgol' or type(params.get('derivative')) is int and params['derivative'] in (0,1,2)
    return dict(op=op,version=1,implemented=True,identity=identity(op,params) if selector_valid else None,
        identities=[dict(selector=v,**identity(op,v)) for v in variants],adapter='csv.preprocess.'+op,implementation_version='1',
        execution_entry='spectrumagent.csv_preprocessing.service.CsvPreprocessing.execute',parameter_model=REQUEST_MODELS[op].__module__+'.'+REQUEST_MODELS[op].__name__,params_schema=schema,
        entrypoint='spectrumagent.preprocess.operators.'+op+'.'+op if op in ('crop','resample') else 'spectrumagent.experiments.pipeline.SpectralPipeline._step',
        replay_entry=None,version_source='N04b1 csv.preprocess adapter revision 1; existing kernels unchanged',
        input_conditions=[dict(field='dataset',rule='actual current CSV/v3 identity'),dict(field='parameters',rule='ordered step and current axis/quantity checks'),
            dict(field='nonfinite',rule='finite input for row kernels; resample/crop propagate per implementation')],
        publication=dict(recipe_editor=False,agent=False,classification_editor=False),
        semantics=dict(fit_required=False,fit_scope='per_spectrum_or_fixed_parameters',mathematics=descriptions[op],
            output_axis='explicit_source_or_target' if op in ('crop','resample') else 'preserve',
            missing_policy='operator_specific_propagation_no_imputation' if op in ('crop','resample') else 'finite_input_and_output_required',
            b01='not_automatically_applied'),
        capabilities={c:dict(available=c in ('execute','plan','save_full_result'),applicable=False if failures or c not in ('execute','plan','save_full_result') else None,
            pending=pending if c in ('execute','plan','save_full_result') else [],
            reasons=failures if c in ('execute','plan','save_full_result') else ['CSV_NONFITTED_STAGE_ONLY']) for c in ('execute','plan','save_full_result','replay','modeling')})
