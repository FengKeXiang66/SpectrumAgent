"""Immutable publication over the existing spectral_table registry.

CSV + metadata are authoritative. The publication journal is resource evidence,
not another task/status ledger; all execution remains in business_operation.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from functools import cached_property
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
import csv
import json
import base64
import math
from pathlib import Path
from uuid import UUID, uuid4
import zipfile

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.actions.evidence import output_root
from spectrumagent.contracts.versions import parse_data_document
from spectrumagent.contracts.schema_v2 import canonical_json, decimal_text, fingerprint
from spectrumagent.contracts.schema_v3 import DataModelV3, verify_batch_declaration, verify_support, verify_protocol_reference
from spectrumagent.contracts.csv_v3 import CsvTable, decode_csv, number_text, target_text
from spectrumagent.data import DataError
from spectrumagent.exports.common import safe_path, export_file, digest as file_digest
from spectrumagent.preprocess import submissions
from spectrumagent.storage import guard
from spectrumagent.tasks import Result, Output

CACHE_VERSION = 'SA-CSV-NPZ-CACHE-1'


def fail(detail, code='CSV_DATASET_INVALID', **context):
    raise DataError(code,detail,**context)


def sha(raw):
    return sha256(raw).hexdigest()


def json_bytes(value):
    return (json.dumps(value,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))+'\n').encode('utf-8')


def json_value(raw):
    def pairs(items):
        value={}
        for k,v in items:
            if k in value:fail('JSON 存在重复键')
            value[k]=v
        return value
    return json.loads(raw.decode('utf-8'),object_pairs_hook=pairs,parse_constant=lambda _:fail('JSON 非有限值非法'))


def bounded(path, maximum=None):
    """Read a registered file. Optional bounds are only for explicitly bounded formats."""
    path=Path(path)
    if not path.is_file():fail('文件不可用','CSV_SOURCE_CHANGED')
    if maximum is not None and path.stat().st_size>maximum:
        fail('文件超过指定格式大小','CSV_RESOURCE_LIMIT')
    with path.open('rb') as stream:
        raw=stream.read() if maximum is None else stream.read(maximum+1)
    if maximum is not None and len(raw)>maximum:fail('文件超过指定格式大小','CSV_RESOURCE_LIMIT')
    return raw


@dataclass(frozen=True)
class Bundle:
    csv: bytes
    metadata: bytes
    evidence: bytes
    original: bytes | None = None

    def files(self):
        return {'data.csv':self.csv,'metadata.json':self.metadata,'evidence.json':self.evidence,
                **({'original.csv':self.original} if self.original is not None else {})}


@dataclass(frozen=True)
class Dataset:
    record: dict
    metadata: DataModelV3
    table: CsvTable
    X: np.ndarray
    cache_status: str
    _evidence: bytes | dict

    @cached_property
    def evidence(self):
        # Pixel coordinates may dwarf the table. Viewers and ordinary copies
        # only need the verified bytes, unless a source name is missing.
        return json_value(self._evidence) if isinstance(self._evidence,bytes) else self._evidence


_verified_support = ContextVar('verified_sampling_support', default=None)


@contextmanager
def sampling_publication():
    """Reuse only the pure coordinate check for identical bytes in one worker."""
    token = _verified_support.set({})
    try:
        yield
    finally:
        _verified_support.reset(token)


_training_table = ContextVar('training_table_decode', default=None)


@contextmanager
def training_table_reads():
    """Share one immutable numeric decode during one draft operation, never across turns."""
    cache = {}
    token = _training_table.set(cache)
    try:
        with sampling_publication():
            yield
    finally:
        cache.clear()
        _training_table.reset(token)


class CsvStore:
    def __init__(self, paths, *, fault=None):
        self.paths,self.database=paths,paths.database
        self.fault=fault or (lambda _:None)
        with connect_database(self.database) as db:
            from spectrumagent.experiments.csv_usage import initialize
            initialize(db)
            db.execute('''CREATE TABLE IF NOT EXISTS spectral_table (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
                session_id TEXT NOT NULL REFERENCES agent_session(id), name TEXT NOT NULL,
                document TEXT NOT NULL, created_at TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS csv_publication (
                task_id TEXT PRIMARY KEY REFERENCES business_operation(operation_id),
                project_id TEXT NOT NULL REFERENCES project(id), session_id TEXT NOT NULL REFERENCES agent_session(id),
                artifact_id TEXT UNIQUE NOT NULL, plan_json TEXT NOT NULL)''')
            db.execute('''CREATE TRIGGER IF NOT EXISTS csv_publication_immutable_update BEFORE UPDATE ON csv_publication
                BEGIN SELECT RAISE(ABORT,'immutable CSV publication plan'); END''')
            db.execute('''CREATE TRIGGER IF NOT EXISTS csv_publication_immutable_delete BEFORE DELETE ON csv_publication
                BEGIN SELECT RAISE(ABORT,'immutable CSV publication plan'); END''')

    def root(self):
        with connect_database(self.database) as db:project=projects.require_project(db,projects.current(db))
        return output_root(self.paths,project)

    def legacy_root(self):
        """Original application location only for never-configured legacy records.

        A configured but unavailable project root is always an error, no fallback.
        """
        with connect_database(self.database) as db:
            project=projects.require_project(db,projects.current(db))
            setting=db.execute('SELECT output_root FROM project_path_settings WHERE project_id=?',(project,)).fetchone()
        return self.root() if setting and setting[0] else self.paths.root.resolve()

    def record(self, identifier):
        with connect_database(self.database) as db:
            project=projects.require_project(db,projects.current(db))
            row=db.execute('SELECT document FROM spectral_table WHERE id=? AND project_id=?',(identifier,project)).fetchone()
        if row is None:raise projects.denied()
        return json_value(row[0].encode('utf-8'))

    def _parents(self, document, seen):
        for parent in document.parents:
            if parent.kind=='data_model_v3':
                loaded=self.read(parent.artifact_id,cache=False,_seen=seen)
                target=safe_path(self.root(),loaded.record['metadata_relative'])
                identity=loaded.metadata.identity
                if (sha(bounded(target)),identity.snapshot_id,identity.data_fingerprint)!=(parent.content_sha256,parent.snapshot_id,parent.data_fingerprint):
                    fail('v3 父文档、快照或数据指纹变化','CSV_PARENT_CHANGED')
            elif parent.kind=='legacy_dataset':
                record,arrays=self.legacy(parent.artifact_id)
                if record['sha256']!=parent.content_sha256:fail('历史父载体实际摘要不符','CSV_PARENT_CHANGED')
            else:
                raw=bounded(export_file(self.paths,self.database,parent.artifact_id,'meta.json'))
                actual=parse_data_document(raw)
                if (actual.schema_version!=2 or sha(raw)!=parent.content_sha256 or
                    actual.identity.project_id!=parent.project_id or actual.identity.artifact_id!=parent.artifact_id or actual.identity.snapshot_id!=parent.snapshot_id or
                    actual.identity.data_fingerprint!=parent.data_fingerprint):fail('v2 父文档引用不符','CSV_PARENT_CHANGED')
                from spectrumagent.exports.common import read_manifest
                for item in read_manifest(self.paths,self.database,parent.artifact_id)['files']:
                    export_file(self.paths,self.database,parent.artifact_id,item['filename'])

    def _decode(self, bundle, project=None):
        document=parse_data_document(bundle.metadata)
        if not isinstance(document,DataModelV3):fail('新数据集必须是 v3')
        with connect_database(self.database) as db:
            actual_project=projects.require_project(db,projects.current(db))
        if document.identity.project_id!=(project or actual_project) or actual_project!=(project or actual_project):
            fail('CSV 数据集不属于当前可信项目','CSV_SCOPE_MISMATCH')
        # Managed snapshots independently read the same published table a second
        # time. Reuse only the pure parse, never project checks, evidence or live files.
        cache = _training_table.get()
        if cache is None:
            return document, decode_csv(bundle.csv, document)
        key = sha(bundle.metadata), sha(bundle.csv)
        table = cache.get(key)
        if table is None:
            cache.clear()
            table = decode_csv(bundle.csv, document)
            cache[key] = table
        # X and y are tuples of scalars. The per-row dictionaries are mutable.
        return document, CsvTable(table.X, table.y, tuple(row.copy() for row in table.row_info))

    def _support_evidence(self, bundle, document):
        verified = _verified_support.get() if document.extraction is not None else None
        if verified is not None:
            key = sha(bundle.metadata),sha(bundle.evidence)
            if key in verified:
                return verified[key]
        evidence=json_value(bundle.evidence)
        if not {'batch','support','protocol','sources','provenance'}<=set(evidence) or set(evidence)-{'batch','support','protocol','sources','provenance','states'}:
            fail('CSV 证据结构不符')
        if document.extraction is not None:
            verify_support(document,evidence['support'])
            if verified is not None:
                # Do not keep millions of pixel coordinates in memory. All live
                # source, parent and project checks still run on each pass.
                verified[key] = {k:v for k,v in evidence.items() if k!='support'}
        elif evidence['support'] is not None:fail('无提取声明不能携带伪造支持证据')
        return evidence

    def validate(self, bundle, *, project=None, seen=()):
        document,table=self._decode(bundle,project)
        evidence=self._support_evidence(bundle,document)
        verify_batch_declaration(document,evidence['batch'])
        if document.protocol_ref:verify_protocol_reference(document.protocol_ref,evidence['protocol'])
        elif evidence['protocol'] is not None:fail('未引用协议不能隐含执行协议')
        states=evidence.get('states',{})
        expected_states={}
        for step in ([document.processing.b01] if document.processing.b01 else [])+document.processing.steps:
            if step.fit_state=='frozen':expected_states[step.fitted_state_ref or ('sha256:'+step.fitted_state_sha256)]=step.fitted_state_sha256
        if set(document.fitting.state_refs)!={r for r in expected_states if not r.startswith('sha256:')}:
            fail('拟合引用未与完整变换状态摘要对应，当前不能确认','CSV_STATE_EVIDENCE_INVALID')
        if type(states) is not dict or set(states)!=set(expected_states):fail('缺少实际冻结状态内容，不能只保留状态文件名','CSV_STATE_EVIDENCE_INVALID')
        for ref,value in states.items():
            if type(value) is not dict or set(value)!={'profile','payload'}:fail('冻结状态证据结构不符','CSV_STATE_EVIDENCE_INVALID')
            if value['profile']=='bytes':actual=sha(base64.b64decode(value['payload'],validate=True))
            elif value['profile']=='sa-cjson-1':actual=fingerprint(value['payload'])
            else:fail('冻结状态摘要协议未知','CSV_STATE_EVIDENCE_INVALID')
            if actual!=expected_states[ref]:fail('实际冻结状态内容与元数据不符','CSV_STATE_EVIDENCE_INVALID')
        expected={}
        for source in document.sources:
            expected.update({(source.source_id,'part:'+part):digest for part,digest in source.source_parts.items()})
            expected[source.source_id,'annotation']=source.annotation_sha256
        observed={};verified_files={}
        for item in evidence['sources']:
            if set(item)!={'source_id','part','profile','path','payload'}:fail('来源证据结构不符')
            key=item['source_id'],item['part']
            if key in observed:fail('来源证据重复')
            if item['profile']=='sa-cjson-1' and item['path'] is None:
                digest=fingerprint(item['payload'])
            elif item['profile']=='bytes' and item['payload'] is None:
                p=Path(item['path'])
                if not p.is_absolute() or not p.is_file():fail('原始来源文件不可用','CSV_SOURCE_CHANGED')
                if p not in verified_files:
                    verified_files[p]=file_digest(p)
                digest=verified_files[p]
            else:fail('来源证据摘要协议不符')
            observed[key]=digest
        if observed!=expected:fail('实际来源/标注内容与声明不符','CSV_SOURCE_CHANGED')
        provenance=evidence['provenance']
        if bundle.original is not None and provenance.get('source_sha256')!=sha(bundle.original):
            fail('外部原 CSV 副本摘要不符','CSV_SOURCE_CHANGED')
        self._parents(document,seen)
        return document,table

    def _bundle(self, folder, plan):
        if not folder.is_dir() or {p.name for p in folder.iterdir()}!=set(plan['files']):
            fail('产物目录布局与原发布凭据不符','CSV_AUTHORITY_CHANGED')
        files={}
        for name,entry in plan['files'].items():
            raw=bounded(safe_path(folder,name))
            if len(raw)!=entry['bytes'] or sha(raw)!=entry['sha256']:fail('发布文件实际字节与凭据不符','CSV_AUTHORITY_CHANGED')
            files[name]=raw
        return Bundle(files['data.csv'],files['metadata.json'],files['evidence.json'],files.get('original.csv'))

    def publish(self, context, bundle, name, *, check_scope=None):
        """Trusted stage entry. Same original task/intent => one immutable resource plan."""
        identifier=str(UUID(context['task_id']))
        caller=context['intent']['caller'];root=self.root()
        document,_=self.validate(bundle,project=caller['project_id'])
        if document.identity.artifact_id!=identifier:fail('产物身份须绑定原任务发布身份')
        files={k:{'bytes':len(v),'sha256':sha(v)} for k,v in bundle.files().items()}
        record=dict(id=identifier,name=name,storage_kind='csv_v3',data_relative=f'spectra/{identifier}/data.csv',
            metadata_relative=f'spectra/{identifier}/metadata.json',evidence_relative=f'spectra/{identifier}/evidence.json',
            sha256=files['data.csv']['sha256'],metadata_sha256=files['metadata.json']['sha256'],evidence_sha256=files['evidence.json']['sha256'],
            data_fingerprint=document.identity.data_fingerprint,snapshot_id=document.identity.snapshot_id,
            n_samples=document.matrix.shape[0],n_bands=document.matrix.shape[1],has_target=document.targets.kind!='none',
            sample_grouped=document.rows.grouping_basis=='sample',stage=document.values.stage,
            wavelengths_nm=(document.axis.wavelengths or []) if document.axis.wavelength_unit=='nm' else [],
            history=[s.model_dump(mode='json') for s in document.processing.steps],
            task_id=identifier,intent_sha256=context['intent_sha256'],created_at=submissions.now())
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            if check_scope:
                check_scope(db)
            prior=db.execute('SELECT plan_json FROM csv_publication WHERE task_id=?',(identifier,)).fetchone()
            op=db.execute('''SELECT o.status,i.intent_sha256,i.document_json,i.project_id,i.session_id
                FROM business_operation o JOIN business_operation_intent i USING(operation_id) WHERE operation_id=?''',(identifier,)).fetchone()
            if (op is None or op[1]!=context['intent_sha256'] or json_value(op[2].encode())['intent']!=context['intent'] or
                    tuple(op[3:])!=(caller['project_id'],caller['session_id'])):
                fail('必须绑定数据库中 N07a 原任务及真实意图')
            if prior:
                plan=json_value(prior[0].encode())
                if plan['files']!=files or plan['intent_sha256']!=context['intent_sha256']:fail('原发布身份绑定不同内容','CSV_PUBLICATION_CONFLICT')
            else:
                if op[0]!='running':
                    fail('必须绑定数据库中 N07a 已认领原任务及真实意图')
                plan=dict(protocol='SA-CSV-PUBLICATION-1',task_id=identifier,intent_sha256=context['intent_sha256'],files=files,record=record,
                          project_id=caller['project_id'],session_id=caller['session_id'])
                db.execute('INSERT INTO csv_publication VALUES(?,?,?,?,?)',(identifier,caller['project_id'],caller['session_id'],identifier,submissions.encode(plan)))
        self.fault('after_publication_plan')
        final=safe_path(root,f'spectra/{identifier}')
        staging=safe_path(root,f'spectra/.staging/{identifier}')
        # A DB-held publication lock fences other processes, and never replaces
        # an existing immutable final directory. Resume fills only missing parts.
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            if check_scope:
                check_scope(db)
            if final.exists():
                self._bundle(final,plan)
            else:
                guard.mkdir(staging,parents=True,exist_ok=True)
                for filename,raw in bundle.files().items():
                    path=safe_path(staging,filename)
                    existing=bounded(path) if path.exists() else b''
                    if existing!=raw[:len(existing)] or len(existing)>len(raw):
                        fail('原暂存文件内容冲突，保留现场','CSV_PUBLICATION_CONFLICT')
                    if len(existing)<len(raw):
                        with guard.resolve_write(path,kind='CSV_STAGING').open('ab' if path.exists() else 'xb') as stream:
                            middle=len(existing)+(len(raw)-len(existing))//2
                            stream.write(raw[len(existing):middle]);stream.flush()
                            import os
                            os.fsync(stream.fileno())
                            self.fault('during_'+filename)
                            stream.write(raw[middle:]);stream.flush();os.fsync(stream.fileno())
                    self.fault('after_'+filename)
                self.validate(self._bundle(staging,plan))
                guard.mkdir(final.parent,parents=True,exist_ok=True)
                self.fault('before_directory_publish')
                guard.replace(staging,final)
        self.fault('after_directory_publish')
        self.register(context, check_scope=check_scope)
        self.fault('after_registry_commit')
        return self.result(context)

    def plan(self, identifier):
        with connect_database(self.database) as db:
            project=projects.require_project(db,projects.current(db))
            row=db.execute('SELECT plan_json FROM csv_publication WHERE task_id=? AND project_id=?',(identifier,project)).fetchone()
        return json_value(row[0].encode()) if row else None

    def register(self, context, *, check_scope=None):
        plan=self.plan(context['task_id'])
        if plan is None or plan['intent_sha256']!=context['intent_sha256']:fail('缺少原数据库发布凭据','CSV_PUBLICATION_UNCERTAIN')
        folder=safe_path(self.root(),f"spectra/{plan['task_id']}")
        document, _ = self.validate(self._bundle(folder,plan))
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            prior=db.execute('SELECT document,project_id,session_id FROM spectral_table WHERE id=?',(plan['task_id'],)).fetchone()
            if prior:
                if json_value(prior[0].encode())!=plan['record'] or tuple(prior[1:])!=(plan['project_id'],plan['session_id']):
                    fail('原登记与发布凭据冲突','CSV_PUBLICATION_CONFLICT')
            else:
                if check_scope:
                    check_scope(db)
                db.execute('INSERT INTO spectral_table VALUES(?,?,?,?,?,?)',(plan['task_id'],plan['project_id'],plan['session_id'],
                    plan['record']['name'],submissions.encode(plan['record']),plan['record']['created_at']))
                from .sources import registered
                registered(db, plan, document)

    def result(self, context):
        plan=self.plan(context['task_id'])
        if plan is None:fail('原发布凭据不存在')
        loaded=self.read(context['task_id'],cache=False)
        if loaded.record!=plan['record'] or plan['intent_sha256']!=context['intent_sha256']:fail('任务与产物登记不符')
        return Result(outputs=[Output(reference_id=context['task_id']+':'+name,kind='csv_dataset_file',content_sha256=e['sha256'],size_bytes=e['bytes'],
            parents=[p.artifact_id for p in loaded.metadata.parents]) for name,e in sorted(plan['files'].items())],
            summary=dict(dataset_id=context['task_id'],data_fingerprint=loaded.metadata.identity.data_fingerprint))

    def read(self, identifier, *, cache=True, _seen=()):
        return self._read(identifier,cache=cache,_seen=_seen,snapshot=False)

    def read_snapshot(self, identifier):
        """Viewer and format copies use the published table, never as execution authority."""
        return self._read(identifier,cache=False,_seen=(),snapshot=True)

    def _read(self, identifier, *, cache, _seen, snapshot):
        if identifier in _seen:fail('父引用循环','CSV_PARENT_CHANGED')
        record=self.record(identifier)
        if record.get('storage_kind')!='csv_v3':fail('历史 NPZ 只能只读检查或明确另存 CSV','CSV_LEGACY_READONLY')
        plan=self.plan(record['task_id'])
        if plan is None or plan['record']!=record:fail('登记与原发布凭据不符','CSV_AUTHORITY_CHANGED')
        folder=safe_path(self.root(),f'spectra/{identifier}')
        bundle=self._bundle(folder,plan)
        # _bundle verified the exact CSV, metadata and evidence hashes against the
        # project publication. Browsing this snapshot needs no access to live rasters.
        if snapshot:
            doc,table=self._decode(bundle)
        else:
            doc,table=self.validate(bundle,seen=(*_seen,identifier))
        if doc.identity.artifact_id!=identifier or doc.identity.snapshot_id!=record['snapshot_id'] or doc.identity.data_fingerprint!=record['data_fingerprint']:
            fail('元数据、身份与登记关联不符','CSV_AUTHORITY_CHANGED')
        array=np.asarray(table.X,dtype=doc.matrix.storage_dtype)
        status='disabled'
        if cache:array,status=self._cache(record,array)
        array.setflags(write=False)
        return Dataset(record,doc,table,array,status,bundle.evidence)

    def _cache(self, record, expected):
        folder=safe_path(self.root(),f"cache/csv-v3/{record['id']}")
        binding=dict(format=CACHE_VERSION,csv_sha256=record['sha256'],metadata_sha256=record['metadata_sha256'],data_fingerprint=record['data_fingerprint'],
                     shape=list(expected.shape),dtype=expected.dtype.name)
        try:
            manifest=json_value(bounded(folder/'manifest.json'));raw=bounded(folder/'arrays.npz')
            if manifest['binding']!=binding or manifest['npz_sha256']!=sha(raw):raise ValueError('cache binding')
            arrays=safe_npz(raw,{'X'})
            actual=arrays['X']
            if actual.shape!=expected.shape or actual.dtype!=expected.dtype or actual.tobytes()!=expected.tobytes():raise ValueError('cache values/layout')
            return actual,'hit'
        except (OSError,ValueError,KeyError,DataError,zipfile.BadZipFile,EOFError,TypeError,NotImplementedError):
            stream=BytesIO();np.savez_compressed(stream,X=expected);raw=stream.getvalue()
            guard.mkdir(folder,parents=True,exist_ok=True)
            # Cache replacement is intentional and never writes authority files.
            for filename,data in [('arrays.npz',raw),('manifest.json',json_bytes(dict(binding=binding,npz_sha256=sha(raw))))]:
                temporary=folder/('.'+uuid4().hex+'.tmp')
                guard.resolve_write(temporary,kind='CSV_CACHE').write_bytes(data)
                guard.replace(temporary,folder/filename)
            return expected,'rebuilt'

    def legacy(self, identifier):
        record=self.record(identifier)
        if record.get('storage_kind')=='csv_v3':fail('此数据集不是历史 NPZ')
        # Only registered relative locations; never guess a newer carrier.
        path=safe_path(self.legacy_root(),record['data_relative'])
        raw=bounded(path)
        if sha(raw)!=record['sha256']:fail('历史 NPZ 原字节变化','CSV_PARENT_CHANGED')
        try:arrays=safe_npz(raw,{'X','y','sample_ids','wavelengths_nm'})
        except (ValueError,OSError,EOFError,TypeError,zipfile.BadZipFile) as error:
            fail('历史 NPZ 布局或完整性核验失败：'+type(error).__name__,'CSV_LEGACY_INVALID')
        X=arrays['X']
        if X.ndim!=2 or X.dtype.kind not in 'iuf' or list(X.shape)!=[record['n_samples'],record['n_bands']]:
            fail('历史 NPZ 布局不符')
        if arrays['y'].shape not in ((0,),(len(X),)) or arrays['sample_ids'].shape!=(len(X),) or arrays['wavelengths_nm'].shape!=(X.shape[1],):
            fail('历史 NPZ 行列布局不符')
        return record,arrays

    def export_npz(self,identifier):
        stream=BytesIO()
        self.write_npz(self.read_snapshot(identifier),stream)
        return stream.getvalue()

    def write_npz(self,data,stream):
        doc=data.metadata
        arrays={'X':data.X.astype(np.float64,copy=False)}
        if doc.axis.axis_kind=='wavelength':
            arrays['wavelengths_nm']=np.asarray(doc.axis.wavelengths,dtype=np.float64)*(1 if doc.axis.wavelength_unit=='nm' else 1000)
        if doc.targets.kind=='classification':
            arrays['y']=np.asarray([doc.targets.classes.get(v,v) if v is not None else '' for v in data.table.y],dtype=str)
        elif doc.targets.kind=='regression':
            arrays['y']=np.asarray(data.table.y,dtype=np.float64)
        groups=next((v for v in (doc.rows.group_ids,doc.rows.sample_ids,doc.rows.batch_ids) if any(v)),[])
        for key,values in [('groups',groups),('source_name',self._source_names(data)),('region_id',doc.rows.region_ids)]:
            if any(values):arrays[key]=np.asarray([v or '' for v in values],dtype=str)
        if doc.extraction and doc.extraction.method=='region_cluster':
            for field in ('cluster_id','cluster_size'):
                arrays[field]=np.asarray([getattr(v,field) for v in doc.support],dtype=np.int64)
        np.savez_compressed(stream,**arrays)

    def export_readable_csv(self, identifier):
        if self.record(identifier).get('storage_kind') != 'csv_v3':
            fail('通用 CSV 导出仅支持 SA-CSV-3 光谱表。','CSV_DOWNLOAD_INVALID')
        dataset = self.read_snapshot(identifier)
        stream = StringIO(newline='')
        self.write_readable_csv(dataset,stream)
        return stream.getvalue().encode('utf-8-sig')

    def _source_names(self,dataset):
        sources = dataset.metadata.rows.source_ids
        names = {}
        if any(sources):
            from spectrumagent.api.registry import display_names
            with connect_database(self.database) as db:
                registered = db.execute('SELECT id,payload,raw FROM dataset_registry WHERE project_id=? ORDER BY rowid',
                                        (projects.current(db),))
                names = display_names((key, json.loads(payload).get('name'), raw) for key,payload,raw in registered)
            if any(source and source not in names for source in sources):
                for item in dataset.evidence['sources']:
                    if item['part']=='part:source/header' and item.get('path'):
                        names.setdefault(item['source_id'],Path(item['path']).stem)
        return [names.get(source,source) for source in sources]

    def write_readable_csv(self,dataset,stream):
        doc = dataset.metadata
        identifiers = [(name, values) for name, values in (
            ('source', self._source_names(dataset)),
            ('sample_id', doc.rows.sample_ids), ('batch_id', doc.rows.batch_ids),
            ('region_id', doc.rows.region_ids)) if any(values)]
        if doc.extraction and doc.extraction.method=='region_cluster':
            identifiers.extend((key,[getattr(v,key) for v in doc.support]) for key in ('cluster_id','cluster_size'))
        target = {'classification':'label', 'regression':'target'}.get(doc.targets.kind)
        features = ([decimal_text(wave) for wave in doc.axis.wavelengths] if doc.axis.axis_kind == 'wavelength'
                    else doc.axis.names or doc.csv.feature_columns)
        prefix = [name for name, _ in identifiers] + ([target] if target else [])
        if set(prefix) & set(features):
            features = doc.csv.feature_columns
        writer = csv.writer(stream, lineterminator='\r\n')
        writer.writerow([*prefix, *features])
        for i, row in enumerate(dataset.table.X):
            fields = [values[i] for _, values in identifiers]
            if target:
                fields.append(target_text(dataset.table.y[i], doc.targets))
            writer.writerow(fields + ['' if type(value) is float and math.isnan(value)
                                      else number_text(value, doc.matrix.storage_dtype) for value in row])

    def download(self, identifier, filename):
        record=self.record(identifier)
        if record.get('storage_kind')=='csv_v3':
            if filename=='data.npz':return self.export_npz(identifier)
            self.read(identifier,cache=False)
            plan=self.plan(record['task_id'])
            if filename not in plan['files']:fail('下载文件未登记','CSV_DOWNLOAD_INVALID')
            raw=bounded(safe_path(self.root(),f'spectra/{identifier}/{filename}'))
            entry=plan['files'][filename]
            if len(raw)!=entry['bytes'] or sha(raw)!=entry['sha256']:fail('下载期间权威文件变化','CSV_AUTHORITY_CHANGED')
            return raw
        if filename!='data.npz':fail('历史载体仅允许原 NPZ 下载','CSV_DOWNLOAD_INVALID')
        self.legacy(identifier)
        raw=bounded(safe_path(self.legacy_root(),record['data_relative']))
        if sha(raw)!=record['sha256']:fail('下载期间历史载体变化','CSV_PARENT_CHANGED')
        return raw


def safe_npz(raw, expected, *, layouts=None):
    """Check real payload lengths and optional trusted layouts before allocation.

    Forged huge NPY headers and object arrays remain invalid regardless of size.
    Valid compressed arrays have no artificial compressed/uncompressed byte cap.
    """
    def source():return BytesIO(raw) if isinstance(raw,bytes) else raw
    with zipfile.ZipFile(source()) as archive:
        if {i.filename for i in archive.infolist()}!={name+'.npy' for name in expected} or len(archive.infolist())!=len(expected):
            raise ValueError('NPZ layout mismatch')
        for item in archive.infolist():
            with archive.open(item) as stream:
                version=np.lib.format.read_magic(stream)
                if version==(1,0):shape,_,dtype=np.lib.format.read_array_header_1_0(stream)
                elif version==(2,0):shape,_,dtype=np.lib.format.read_array_header_2_0(stream)
                else:raise ValueError('unsupported NPY header version')
                count=1
                for n in shape:count*=n
                if dtype.hasobject or any(n<0 for n in shape) or count*dtype.itemsize!=item.file_size-stream.tell():
                    raise ValueError('NPZ payload length/object dtype')
                name=item.filename[:-4]
                if layouts is not None and (shape,np.dtype(dtype))!=(tuple(layouts[name][0]),np.dtype(layouts[name][1])):
                    raise ValueError('NPZ trusted layout mismatch')
                # Validate the actual decompressed payload/CRC as well as ZIP's
                # declared size. A forged central directory cannot authorize a
                # huge allocation from a short/truncated NPY stream.
                actual=0
                for block in iter(lambda:stream.read(1024*1024),b''):actual+=len(block)
                if actual!=count*dtype.itemsize:raise ValueError('NPZ actual payload length mismatch')
    with np.load(source(),allow_pickle=False) as arrays:
        return {name:arrays[name] for name in expected}
