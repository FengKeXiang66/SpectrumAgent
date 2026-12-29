"""Actual saved image inputs; no latest selection, fitting or numerical task here."""
import json
import os
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.contracts import fingerprint
from spectrumagent.contracts.schema_v2 import TransformStep
from spectrumagent.data import DataError
from spectrumagent.exports import snapshots
from spectrumagent.operator_catalog import IMAGE_KERNELS, describe, identity, parameter_model
from spectrumagent.preprocess.run import BoundedInput, file_sha256


def reject(detail, code='ACTION_REQUIREMENT_UNMET'):
    error=DataError(code,detail)
    error.status_code=409
    raise error


def compile_steps(steps, *, normalize=False):
    """Resolve only catalog identities, never import paths supplied by a client."""
    compiled=[]
    canonical=[]
    for step in steps:
        operation=step.operation.model_dump()
        found=None
        for kernel in IMAGE_KERNELS:
            try:
                expected=identity(kernel.op,1,step.params,adapter='preprocess.image_run')
            except KeyError:
                continue
            if expected==operation:
                found=kernel.op
                break
        if found is None or found=='reflectance':
            reject('此动作仅适配影像配方的已登记身份；B01 自动前置，其他 adapter 尚无动作业务适配')
        try:
            params=parameter_model('preprocess.image_run',found).model_validate(step.params).model_dump(mode='json')
        except ValidationError:
            reject('算子参数不符合已登记的封闭模型','ACTION_INVALID')
        if not normalize and fingerprint(params)!=fingerprint(step.params):
            reject('动作须提供服务端卡片上的完整参数，不能在提交时补默认值','ACTION_STALE')
        description=describe('preprocess.image_run',found,params)
        fit='unfitted' if description['semantics']['fit_required'] else 'not_required'
        if step.fit_state!=fit or step.fitted_state_ref is not None or step.fitted_state_sha256 is not None:
            reject('当前动作只接受未拟合草稿或无需拟合的步骤；未接入外部冻结状态授权')
        cap=description['capabilities']['plan']
        if not cap['available'] or cap['applicable'] is not True:
            reject('方案参数不满足目录条件：'+str(cap['reasons']+cap['pending']))
        compiled.append(dict(op=found,version=1,params=params))
        canonical.append(TransformStep.model_validate(step.model_dump() | {'params':params}))
    if len(compiled)>30:
        reject('单个影像动作方案最多 30 步')
    return dict(steps=compiled),canonical


def input_binding(runner, sessions, reference):
    """Hash the actual source and all four parts of the explicit saved annotation."""
    cube,version=reference['cube_id'],reference['annotation_version_id']
    with connect_database(runner.database) as db:
        projects.require(db,'cube',cube)
        projects.require(db,'annotation',version)
        row=db.execute('SELECT payload FROM dataset_registry WHERE id=?',(cube,)).fetchone()
        registered=json.loads(row[0])
        saved=db.execute('''SELECT c.annotation_version_id,c.document_sha256,c.draft_revision,d.revision
            FROM annotation_confirmation_state c LEFT JOIN annotation_draft d ON d.cube_id=c.cube_id
            WHERE c.cube_id=?''',(cube,)).fetchone()
        if saved is None or saved[0]!=version or saved[2]!=saved[3]:
            reject('输入必须是明确确认且未再编辑的已保存标注；不自动保存或选择最新版本')
    dataset,_=runner.registry.readable(cube,raw=True)
    paths=sorted({Path(dataset.header_path),Path(dataset.data_path)})
    source_hashes={str(p.resolve()):file_sha256(p) for p in paths}
    annotation=snapshots.capture(sessions,cube,version)
    if annotation.label_map.shape!=dataset.shape[:2] or annotation.label_map.dtype!=np.int32:
        reject('已保存标注与真实立方体形状/编码不匹配')
    if np.any(annotation.label_map<-2) or any(str(index) not in annotation.label_index for index in np.unique(annotation.label_map[annotation.label_map>=0])):
        reject('已保存标注的三态编码或标签映射不完整')
    if not np.any(annotation.label_map>=0) and not np.any(annotation.label_map==-1):
        reject('没有可处理像素')
    core=dict(cube_id=cube,annotation_version_id=version,registration=registered,source_hashes=source_hashes,
              binary_sha256=source_hashes[str(Path(dataset.data_path).resolve())],
              annotation_parts=annotation.parts,snapshot_ref=annotation.snapshot_ref,
              confirmation=list(saved[:3]),shape=list(dataset.shape),wavelengths=dataset.wavelengths)
    from spectrumagent.preprocess.recipes import annotation_identity, input_fingerprint
    source_root=Path(os.path.commonpath([str(p.parent) for p in paths]))
    relative_hashes={p.relative_to(source_root).as_posix():source_hashes[str(p.resolve())] for p in paths}
    core['run_source_hashes']=relative_hashes
    count=int((annotation.label_map>=0).sum()) if np.any(annotation.label_map>=0) else int((annotation.label_map==-1).sum())
    core['run_input_fingerprint']=input_fingerprint(cube,relative_hashes,
        version+':'+annotation_identity(annotation.label_map,annotation.label_index),count)
    digest=fingerprint(core)
    return core | dict(data_fingerprint=digest,snapshot_id='snap-'+digest)


def facts_for(runner, sessions, binding):
    """Bounded B01 precondition read and input statistics; never fit user steps."""
    from spectrumagent.data.readers.binary import json_object
    from spectrumagent.data.readers.header import classic, read_text
    dataset,_=runner.registry.readable(binding['cube_id'],raw=True)
    annotation=snapshots.capture(sessions,binding['cube_id'],binding['annotation_version_id'])
    text=read_text(dataset.header_path)
    hdr=json_object(text) if text.lstrip().startswith('{') else classic(text,magic=text.lstrip().startswith('ENVI'))
    first=dataset.read_region(0,min(32,dataset.shape[0]),0,dataset.shape[1])
    branch=runner.operators.run(first.reshape(-1,dataset.shape[2]),{'steps':[dict(op='reflectance',version=1,
        params=dict(hdr=hdr,guard='clip'))]}).steps[0]['meta']['branch']
    source=BoundedInput(runner.registry,binding['cube_id'],dataset.shape,annotation.label_map,32,hdr,branch,'clip',runner.operators)
    count=finite=zero_std=0
    nan=inf=False
    for values,_,_ in source.lines():
        count+=len(values)
        finite+=int(np.isfinite(values).all(axis=1).sum())
        zero_std+=int((values.std(axis=1,ddof=0)==0).sum())
        nan|=bool(np.isnan(values).any())
        inf|=bool(np.isinf(values).any())
    del source,first,dataset
    snapshots.check(sessions,annotation)
    current=input_binding(runner,sessions,binding)
    if current!=binding:
        reject('读取输入条件时内容发生变化','ACTION_STALE')
    return dict(shape_kind='cube',stage='reflectance',axis_kind='wavelength' if binding['wavelengths'] else 'unknown',
                axis_values=[float(v) for v in binding['wavelengths']] if binding['wavelengths'] else None,
                feature_count=binding['shape'][2],sample_count=count,finite_sample_count=finite,
                has_nan=nan,has_inf=inf,fit_scope='exploratory',b01_applied=True),dict(zero_std_count=zero_std,b01_branch=branch)


def check_pipeline(pipeline, facts, numeric, *, executing):
    """Reject unresolved checks, rather than interpreting null as permission."""
    state=dict(facts)
    checks=[]
    for index,step in enumerate(pipeline['steps']):
        row=describe('preprocess.image_run',step['op'],step['params'],context=state)
        if (step['op'] in ('sg_smooth','sg_derivative') and step['params'].get('mode','interp')=='interp'
                and step['params']['window']>state['feature_count']):
            reject('SG 插值窗口超过当前步骤输入波段数')
        cap=row['capabilities']['execute' if executing else 'plan']
        pending=list(cap['pending'])
        resolved=[]
        # The catalog deliberately leaves zero denominators to its caller.
        # Resolve SNV from the real B01 input's population std, without fitting
        # or running a user transform. Intermediate statistics aren't invented.
        if executing and step['op']=='snv' and index==0 and not state['has_nan'] and not state['has_inf']:
            if step['params']['zero_std']=='error' and numeric['zero_std_count']:
                reject('真实输入包含零方差谱，SNV zero_std=error 不适用')
            resolved=[p for p in pending if p.startswith('runtime: 零分母')]
            pending=[p for p in pending if p not in resolved]
        if cap['applicable'] is not True and not resolved and not pending and not cap['reasons']:
            pending.append('目录尚未确认当前输入适用，缺少服务端核验依据')
        if not cap['available'] or cap['reasons'] or pending:
            reject('当前动作条件未满足：'+str(cap['reasons']+pending))
        checks.append(dict(op=step['op'],catalog_applicable=cap['applicable'],resolved_by_server=resolved,
                           server_check='passed',facts=dict(state)))
        op,params=step['op'],step['params']
        if op=='crop':
            axis=[v for v in params['source'] if params['range'][0]<=v<=params['range'][1]]
            state.update(feature_count=len(axis),axis_values=axis)
        elif op=='resample':
            state.update(feature_count=len(params['target']),axis_values=params['target'])
            if params['target'][0]<params['source'][0] or params['target'][-1]>params['source'][-1]:
                state.update(has_nan=True,finite_sample_count=0)
        elif op in ('pca','mnf','ica'):
            state.update(feature_count=params['n_components'],axis_kind='component',axis_values=None)
        elif op=='snv' and index==0 and numeric['zero_std_count'] and params['zero_std']=='nan':
            state.update(has_nan=True,finite_sample_count=state['finite_sample_count']-numeric['zero_std_count'])
        if op not in ('crop','resample') or state['has_nan'] or state['has_inf']:
            # No fitted/intermediate matrix was computed at admission. Do not
            # present raw finite-row counts as measured post-transform facts.
            state['finite_sample_count']=None
    return checks
