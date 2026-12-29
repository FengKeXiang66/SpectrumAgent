"""Seal actual raw selections with the frozen N01 codec and evidence rules."""
from hashlib import sha256
import numpy as np
from spectrumagent.contracts import schema_v2 as v2,schema_v3 as v3
from spectrumagent.contracts.csv_v3 import encode_csv,missing_statistics
from spectrumagent.csv_store import Bundle
from spectrumagent.csv_store.store import json_bytes,sha
from spectrumagent.exports import metadata
from .kernel import compute,fail


def source_axis(dataset, bands):
    from spectrumagent.experiments.inputs import WAVELENGTH_UNITS
    axis = metadata.axis(bands, dataset.wavelengths or None)
    unit = str(getattr(dataset, 'metadata', {}).get('wavelength units', '')).strip().lower()
    if axis['wavelengths'] and unit in WAVELENGTH_UNITS['um']:
        axis.update(wavelength_unit='um', axis_sha256=None)
        axis['axis_sha256'] = v2.axis_fingerprint(v2.Axis.model_validate(axis))
    return axis


def bundle(rasters,groups,extraction,params,project,artifact,*,block_bytes=None,temporary_root=None):
    expanded=[]
    X,participating=compute(groups,extraction,expanded=expanded,temporary_root=temporary_root,**({'block_bytes':block_bytes} if block_bytes else {}))
    rows=[];support=[];support_rows=[];y=[];classes={}
    for g,pixels in zip(expanded,participating):
        sid=g.raster.source_id
        token=dict(source=sid,parts=g.raster.parts,method=extraction.model_dump(mode='json'),region=g.region_id,
                   pixel=pixels[0] if not g.aggregate else None)
        if g.cluster_id:token['cluster_id']=g.cluster_id
        if extraction.method=='patch_mean':token['origin']=pixels[0]
        rid='obs-'+v2.fingerprint(token)[:40]
        cls=g.raster.snapshot.document['classes'][g.class_index]
        if params['target_kind']=='classification':
            if cls['code'] in classes and classes[cls['code']]!=cls['name']:fail('同一类别代码对应不同名称，不能合并')
            classes[cls['code']]=cls['name'];target=cls['code']
        elif params['target_kind']=='regression':
            target=params['regression_targets'].get(sid+':'+g.region_id)
            target=None if target is None else float(target)
        else:target=None
        y.append(target)
        batch=params['batches'][sid];basis=params['grouping_basis']
        group=(('source:'+sid) if basis=='source' else ('batch:'+batch) if basis=='batch' and batch is not None else None)
        point=pixels[0] if not g.aggregate else [None,None]
        rows.append(dict(row_id=rid,source_id=sid,region_id=g.region_id,sample_id=None,batch_id=batch,group_id=group,row=point[0],col=point[1]))
        support.append(dict(original_pixels=g.original,filtered_pixels=len(pixels) if g.aggregate else g.original,participating_pixels=len(pixels),
            support_sha256=v3.support_fingerprint(sid,g.region_id,pixels)))
        if g.cluster_id:
            support[-1].update(cluster_id=g.cluster_id,cluster_size=len(pixels),zero_norm_removed=g.zero_removed)
        support_rows.append(dict(row_id=rid,source_id=sid,region_id=g.region_id,pixels=pixels))
    n=len(X);b=rasters[0].dataset.shape[2];aggregated=extraction.row_semantics=='region_aggregate'
    original=rasters[0].dataset.dtype;precision=params['precision']
    dtype='float32' if precision=='float32_lossy' else 'float64' if aggregated else np.dtype(original).name
    if precision=='float32_lossy':
        with np.errstate(over='ignore',invalid='ignore'):X=np.asarray(X,dtype=np.float32).tolist()
    matrix=v2.Matrix(array_name='X',shape=[n,b],source_dtype=original,storage_dtype=dtype,value_origin='computed' if aggregated else 'source',precision=precision)
    targets=v3.Targets(kind=params['target_kind'],dtype='utf8' if params['target_kind']=='classification' else 'float64' if params['target_kind']=='regression' else 'none',
        unit=params.get('target_unit') if params['target_kind']=='regression' else None,classes=classes,
        missing_count=sum(v is None for v in y) if params['target_kind']!='none' else 0)
    alignment=v3.RowAlignment(**{key:[r[key[:-1]] for r in rows] for key in ['row_ids','source_ids','region_ids','sample_ids','batch_ids','group_ids']},
        grouping_basis=params['grouping_basis'],grouping_scope_id=params.get('grouping_scope_id'),sample_mapping_status='unknown')
    spatial=v2.SpatialCoordinates(coordinate_base=0,rows=[r['row'] for r in rows],cols=[r['col'] for r in rows],source_shapes={r.source_id:list(r.dataset.shape[:2]) for r in rasters})
    raw=encode_csv(X,y,matrix=matrix,targets=targets,rows=alignment,spatial=spatial)
    missing=any(v is None for v in alignment.batch_ids)
    batch=dict(kind='acquisition',declaration_source='user',declaration_id='extraction:'+artifact,revision=1,
        ordinary_without_complete_batches_confirmed=missing,row_ids=alignment.row_ids,source_ids=alignment.source_ids,batch_ids=alignment.batch_ids)
    sources=[];evidence=[]
    # A selected source with no emitted observations is not invented into v3 sources.
    used=set(alignment.source_ids)
    for source in rasters:
        if source.source_id not in used:continue
        sources.append(dict(source_id=source.source_id,source_parts=source.parts,feature_count=b,annotation_version_id=source.snapshot.version_id,
            annotation_sha256=source.parts['annotation/annotation.json'],raster_rule_version=1))
        for part,path in source.paths.items():evidence.append(dict(source_id=source.source_id,part='part:'+part,profile='bytes',path=path,payload=None))
        evidence.append(dict(source_id=source.source_id,part='annotation',profile='bytes',path=source.paths['annotation/annotation.json'],payload=None))
    value=metadata.values()  # Raw read does not prove a physical numerical stage.
    process=metadata.processing_none()
    body=dict(kind='data_model_v3',schema_version=3,identity=dict(project_id=project,artifact_id=artifact,snapshot_id='extraction:'+artifact,data_fingerprint='0'*64,origin='native_v3'),
        creation='extraction',parents=[],protocol_ref=None,shape_kind='spectral_table',matrix=matrix.model_dump(),targets=targets.model_dump(),rows=alignment.model_dump(),spatial=spatial.model_dump(),
        axis=source_axis(rasters[0].dataset,b),values=value,processing=process,
        fitting=dict(scope='none',split_id=None,fold_id=None,training_fingerprint=None,state_refs=[]),missing=missing_statistics(X,y,targets).model_dump(),
        csv=dict(profile='SA-CSV-3',feature_columns=v3.feature_columns(b),sha256=sha(raw)),
        batch_declaration={k:batch[k] for k in ('kind','declaration_source','declaration_id','revision','ordinary_without_complete_batches_confirmed') }|dict(evidence_sha256=v2.fingerprint(batch)),
        extraction=extraction.model_dump(mode='json'),sources=sources,
        region_map_policy=dict(kind='region_map_policy',order='document_regions',add='last_add_wins',erase='clear',uncertain='clear',key='source_id+region_id',unknown_value=-1,changes_label_map=False,changes_raster_rule_version=False),support=support)
    body['identity']['data_fingerprint']=v3.dataset_fingerprint(body)
    document=v3.DataModelV3.model_validate(body)
    ev=dict(batch=batch,support=support_rows,protocol=None,sources=evidence,provenance=dict(raw_read=True,
        implicit_preprocessing=False,input_versions=[dict(source_id=r.source_id,annotation_version_id=r.snapshot.version_id) for r in rasters],
        # Separate from the V3 row-aligned sources. An erased or unselected view is still a member.
        members=[dict(cube_id=r.source_id, annotation_version_id=r.snapshot.version_id,
                      shape=list(r.dataset.shape), parts=r.parts, batch=params['batches'][r.source_id])
                 for r in rasters],
        sample_identity_inferred=False,global_grid_is_registration=False,erosion_is_purity_certificate=False))
    return Bundle(raw,json_bytes(document.model_dump(mode='json')),json_bytes(ev))
