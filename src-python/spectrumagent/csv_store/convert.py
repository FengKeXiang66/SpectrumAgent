"""Explicit external mapping/legacy conversion; no extraction or scientific transform."""
import csv
from hashlib import sha256
from io import StringIO
import math
import re
import struct

from spectrumagent.contracts.csv_v3 import encode_csv, missing_statistics, target_text
from spectrumagent.contracts import schema_v2 as v2
from spectrumagent.contracts import schema_v3 as v3
from .models import Mapping
from .store import Bundle, fail, json_bytes, json_value, sha


def csv_records(stream, delimiter):
    return csv.reader(stream, delimiter=delimiter, strict=True)


def external_rows(raw, encoding, *, delimiter=',', header_row=0):
    with StringIO(raw.decode(encoding), newline='') as stream:
        for _ in range(header_row):
            if not stream.readline():
                break
        all_rows = list(csv_records(stream, delimiter))
    if len(all_rows)<2 or not all_rows[0] or len(set(all_rows[0]))!=len(all_rows[0]) or any(not c for c in all_rows[0]):
        fail('CSV 表头须非空且不重复；必须至少一行数据')
    header,rows=all_rows[0],all_rows[1:]
    if any(len(row)!=len(header) for row in rows):fail('CSV 行列不整齐')
    return header,rows


def number(token, dtype, missing):
    if dtype.startswith(('uint','int')):
        if not re.fullmatch(r'[+-]?\d+',token):fail('整数列需要十进制整数，不能经浮点中转')
        return int(token)
    if re.fullmatch(r'[+-]?\d+',token):
        integer=int(token)
        if integer.bit_length()>1023 or integer!=int(float(token)):
            fail('大整数不能经浮点中转；请选择 int64/uint64 保留精度')
    value={'NaN':math.nan,'Inf':math.inf,'-Inf':-math.inf}.get(token)
    if value is None and token in missing:value=math.nan
    if value is None:
        value=float(token)
        if not math.isfinite(value):fail('非有限值须显式 NaN/Inf/-Inf，不能由数值溢出产生')
    if dtype=='float32':
        value=struct.unpack('f',struct.pack('f',value))[0]
    return value


def fragments(raw, mapping, source_id):
    mapping=Mapping.model_validate(mapping)
    header,rows=external_rows(raw,mapping.encoding,delimiter=mapping.delimiter,header_row=mapping.header_row)
    columns=[*mapping.feature_columns,*[v for v in (mapping.target_column,mapping.sample_column,mapping.batch_column,mapping.source_column) if v is not None]]
    if any(c not in header for c in columns):fail('映射列不在固定原文件中')
    index={key:header.index(key) for key in header}
    def column(name):return [r[index[name]] or None for r in rows] if name else [None]*len(rows)
    X=[[number(r[index[name]],mapping.storage_dtype,mapping.missing_tokens) for name in mapping.feature_columns] for r in rows]
    targets=column(mapping.target_column)
    if mapping.target_dtype in ('integer','float64'):
        targets=[None if t is None else number(t,'int64' if mapping.target_dtype=='integer' else 'float64',[]) for t in targets]
    classes={str(v):str(v) for v in targets if v is not None} if mapping.target_kind=='classification' else {}
    target=v3.Targets(kind=mapping.target_kind,dtype=mapping.target_dtype,unit=mapping.target_unit,classes=classes,
        missing_count=sum(v is None for v in targets) if mapping.target_kind!='none' else 0)
    samples,batches,sources=column(mapping.sample_column),column(mapping.batch_column),column(mapping.source_column)
    if mapping.source_column and any(s is None for s in sources):fail('显式来源身份列不允许缺值')
    sources=sources if mapping.source_column else [source_id]*len(rows)
    basis=mapping.grouping_basis
    grouping={'sample':samples,'batch':batches,'source':sources,'unknown':[None]*len(rows)}[basis]
    alignment=v3.RowAlignment(row_ids=[source_id+f':row:{i}' for i in range(len(rows))],source_ids=sources,region_ids=[None]*len(rows),
        sample_ids=samples,batch_ids=batches,group_ids=[basis+':'+g if g is not None and basis!='unknown' else None for g in grouping],
        grouping_basis=basis,grouping_scope_id=mapping.grouping_scope_id,
        sample_mapping_status='user_confirmed' if any(s is not None for s in samples) else 'unknown')
    spatial=v2.SpatialCoordinates(coordinate_base=0,rows=[None]*len(rows),cols=[None]*len(rows),source_shapes={})
    matrix=v2.Matrix(array_name='X',shape=[len(rows),len(mapping.feature_columns)],source_dtype='float64' if mapping.precision=='float32_lossy' else mapping.storage_dtype,
        storage_dtype=mapping.storage_dtype,value_origin='source',precision=mapping.precision)
    return X,targets,target,alignment,spatial,matrix


def external_bundle(raw, mapping, *, project, artifact, source_id, ordinary, legacy_parent=None, legacy_arrays=None):
    mapping=Mapping.model_validate(mapping)
    X,y,targets,rows,spatial,matrix=fragments(raw,mapping,source_id)
    if legacy_arrays is not None:
        # Legacy conversion supplies original typed arrays, never CSV float casts.
        X=legacy_arrays['X'].tolist()
        matrix=v2.Matrix(array_name='X',shape=list(legacy_arrays['X'].shape),source_dtype=legacy_arrays['X'].dtype.name,
                         storage_dtype=legacy_arrays['X'].dtype.name,value_origin='source',precision='preserve')
    missing=any(b is None for b in rows.batch_ids)
    if missing and ordinary is not True:fail('采集批次不完整；需用户明确确认暂按普通数据保存','CSV_BATCH_CONFIRMATION_REQUIRED')
    batch=dict(kind='acquisition',declaration_id='batch:'+artifact,revision=1,declaration_source='user',
        row_ids=rows.row_ids,source_ids=rows.source_ids,batch_ids=rows.batch_ids,ordinary_without_complete_batches_confirmed=missing)
    declaration=v3.BatchDeclaration(kind='acquisition',declaration_id=batch['declaration_id'],revision=1,declaration_source='user',
        evidence_sha256=v2.fingerprint(batch),ordinary_without_complete_batches_confirmed=missing)
    axis=mapping.axis.model_copy(deep=True)
    if axis.axis_kind!='unknown':axis.axis_sha256=v2.axis_fingerprint(axis)
    values=mapping.values
    processing=v2.Processing(path='none',input_values=values,b01=None,steps=[],state='known',transform_fingerprint=None)
    processing.transform_fingerprint=v2.transform_fingerprint(processing)
    csv_bytes=encode_csv(X,y,matrix=matrix,targets=targets,rows=rows,spatial=spatial)
    body=dict(kind='data_model_v3',schema_version=3,identity=dict(project_id=project,artifact_id=artifact,snapshot_id='csv:'+artifact,data_fingerprint='0'*64,origin='native_v3'),
        creation='derived' if legacy_parent else 'external_csv',parents=[legacy_parent] if legacy_parent else [],protocol_ref=None,
        shape_kind='spectral_table' if axis.axis_kind=='wavelength' else 'feature_table',matrix=matrix.model_dump(),targets=targets.model_dump(),
        rows=rows.model_dump(),spatial=spatial.model_dump(),axis=axis.model_dump(),values=values.model_dump(),processing=processing.model_dump(),
        fitting=dict(scope='none',split_id=None,fold_id=None,training_fingerprint=None,state_refs=[]),missing=missing_statistics(X,y,targets).model_dump(),
        csv=dict(profile='SA-CSV-3',feature_columns=v3.feature_columns(matrix.shape[1]),sha256=sha(csv_bytes)),batch_declaration=declaration.model_dump(),
        extraction=None,sources=[],region_map_policy=None,support=[None]*len(X))
    body['identity']['data_fingerprint']=v3.dataset_fingerprint(body)
    doc=v3.DataModelV3.model_validate(body)
    evidence=dict(batch=batch,support=None,protocol=None,sources=[],provenance=dict(mode='legacy_explicit_save_as' if legacy_parent else 'external_mapped',
        source_sha256=sha(raw),mapping=mapping.model_dump(mode='json'),row_id_is_observation=True,sample_identity_inferred=False))
    return Bundle(csv_bytes,json_bytes(doc.model_dump(mode='json')),json_bytes(evidence),None if legacy_parent else raw)


def canonical_bundle(raw, metadata, evidence, *, project, artifact, ordinary, local_parent=None):
    from spectrumagent.contracts.versions import parse_data_document
    original=parse_data_document(metadata)
    if not isinstance(original,v3.DataModelV3):fail('规范导入要求明确 SA-CSV-3 + v3 元数据')
    from spectrumagent.contracts.csv_v3 import decode_csv
    decode_csv(raw,original)
    if any(b is None for b in original.rows.batch_ids) and ordinary is not True:
        fail('原声明不代替本次用户普通数据保存确认','CSV_BATCH_CONFIRMATION_REQUIRED')
    body=original.model_dump(mode='json')
    if local_parent is not None:
        body.update(creation='derived',parents=[local_parent])
    body['identity']=dict(project_id=project,artifact_id=artifact,snapshot_id='csv:'+artifact,data_fingerprint=original.identity.data_fingerprint,origin='native_v3')
    body['identity']['data_fingerprint']=v3.dataset_fingerprint(body)
    # Parent references are never silently rebased. The store requires actual
    # same-project registered parents with their real document/carrier bytes.
    doc=v3.DataModelV3.model_validate(body)
    ev=json_value(evidence)
    ev['provenance']=dict(ev['provenance'],source_sha256=sha(raw),source_metadata_sha256=sha(metadata),
        original_identity=original.identity.model_dump(mode='json'),original_metadata=json_value(metadata))
    return Bundle(raw,json_bytes(doc.model_dump(mode='json')),json_bytes(ev),raw)
