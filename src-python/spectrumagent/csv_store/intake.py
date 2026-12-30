"""Real native CSV intake provider and N07a adapter, not a model execution tool."""
import csv
from functools import wraps
from io import StringIO
import json
import os
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.clarification import Field, InputRef, Patch, Provider
from spectrumagent.clarification.schema import Change, Scope
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.contracts.versions import parse_data_document
from spectrumagent.preprocess import submissions
from spectrumagent.tasks import Adapter, Authorization, InputEvidence, Request, Resolution
from spectrumagent.tasks import ledger
from spectrumagent.tasks.service import digest
from spectrumagent.storage import guard
from .convert import canonical_bundle, external_bundle, fragments
from .models import Mapping, Prepare
from .store import CsvStore, bounded, fail, json_bytes, json_value, sha

OP=OperationIdentity(canonical_id='dataset.csv.publish',adapter='csv.primary_store',implementation_version='1')
PROVIDER='csv.primary_intake'


def input_errors(function):
    @wraps(function)
    def checked(*args,**kwargs):
        try:return function(*args,**kwargs)
        except (ValueError,UnicodeError,OverflowError,csv.Error) as error:
            fail('原 CSV、元数据或显式映射不合法：'+str(error)[:600],'CSV_INPUT_INVALID',original_type=type(error).__name__)
    return checked


class CsvIntake:
    authorization_source='native_csv_user_action'
    def __init__(self, paths, protocol, *, fault=None):
        self.paths,self.protocol,self.database,self.drafts=paths,protocol,paths.database,protocol.drafts
        self.store=CsvStore(paths,fault=fault)
        with connect_database(self.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS csv_intake_source (
                id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES project(id),session_id TEXT NOT NULL REFERENCES agent_session(id),
                input_sha256 TEXT NOT NULL,document_json TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS csv_user_operation (
                reference TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES project(id),session_id TEXT NOT NULL REFERENCES agent_session(id),
                source_id TEXT NOT NULL REFERENCES csv_intake_source(id),draft_id TEXT NOT NULL,request_sha256 TEXT NOT NULL,
                authorized_sha256 TEXT,authorization_json TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS csv_intake_review (
                token TEXT PRIMARY KEY,reference TEXT NOT NULL REFERENCES csv_user_operation(reference),
                revision INTEGER NOT NULL,intent_sha256 TEXT NOT NULL,caller_json TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS csv_intake_request (
                project_id TEXT NOT NULL,session_id TEXT NOT NULL,client_request_id TEXT NOT NULL,
                reference TEXT NOT NULL REFERENCES csv_user_operation(reference),request_sha256 TEXT NOT NULL,
                PRIMARY KEY(project_id,session_id,client_request_id))''')
            db.execute('''CREATE TRIGGER IF NOT EXISTS csv_intake_source_immutable BEFORE UPDATE ON csv_intake_source
                BEGIN SELECT RAISE(ABORT,'immutable source binding'); END''')
        provider=Provider(PROVIDER,1,(
            Field('mode',Literal['external','canonical','legacy'],'请重新核验原输入种类。',priority=0),
            Field('configuration',Mapping | None,'请明确特征、目标类型、样品、批次、轴及数值含义。',dependencies=('mode',),
                  validate=lambda value,v:'外部/历史输入需要明确字段映射。' if value is None and v['mode']!='canonical' else None,priority=1),
            Field('name',str,'请给新数据集命名。',validate=lambda v,_:None if 0<len(v)<=100 else '名称应为1至100字符。',priority=2),
            Field('batches_complete',bool,'映射变化后需重新核验实际采集批次。',dependencies=('configuration',),
                  invalidate_on=frozenset({'inputs','dependencies'}),priority=3),
            Field('ordinary_without_complete_batches',bool,'采集批次不完整。是否明确暂按普通数据保存并保留空批次？',
                  dependencies=('batches_complete',),active=lambda v:not v['batches_complete'],
                  validate=lambda v,_:None if v is True else '未获得普通数据保存确认，不能代选。',
                  invalidate_on=frozenset({'inputs','dependencies'}),priority=4),
        ))
        self.drafts.registry.register(provider)
        protocol.registry.register(Adapter(OP,'csv_store.intake.publish','1',self.verify_inputs,self.execute,
                                           self.verify_result,self.reconcile,read_result=self.store.result))
        previous=protocol.authorizer
        def policy(db,caller,reference,intent_sha256):
            if not reference.startswith('csv-ui:'):
                if previous is not None:return previous(db,caller,reference,intent_sha256)
                fail('此执行引用尚无授权策略','CSV_AUTHORIZATION_INVALID')
            row=db.execute('SELECT project_id,session_id,authorized_sha256,authorization_json FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
            if (not row or tuple(row[:2])!=(caller.project_id,caller.session_id) or row[2]!=intent_sha256 or row[3] is None):
                fail('缺少与当前意图一致的真实用户操作','CSV_AUTHORIZATION_INVALID')
            grant=Authorization.model_validate_json(row[3])
            if grant.caller!=caller:fail('授权调用作用域不符','CSV_AUTHORIZATION_INVALID')
            return grant
        protocol.authorizer=policy

    def _source(self, caller, identifier):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller)
            row=db.execute('SELECT input_sha256,document_json FROM csv_intake_source WHERE id=? AND project_id=? AND session_id=?',
                (identifier,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('原输入不属于此项目会话','CSV_SCOPE_MISMATCH')
        binding=json_value(row[1].encode())
        binding['_input_sha256']=row[0]
        if binding['mode']=='legacy':
            record,arrays=self.store.legacy(binding['legacy_id'])
            if record['sha256']!=binding['source_sha256']:fail('原历史载体变化','CSV_SOURCE_CHANGED')
            return binding,record,arrays
        raw=bounded(binding['path'])
        if sha(raw)!=binding['source_sha256']:fail('固定原 CSV 内容变化','CSV_SOURCE_CHANGED')
        if binding['mode']=='canonical':
            meta=bounded(binding['metadata_path']);evidence=bounded(binding['evidence_path'])
            if sha(meta)!=binding['metadata_sha256'] or sha(evidence)!=binding['evidence_sha256']:fail('原元数据或证据变化','CSV_SOURCE_CHANGED')
            return binding,raw,(meta,evidence)
        return binding,raw,None

    def _operation(self, caller, reference):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller)
            row=db.execute('SELECT source_id,draft_id,request_sha256,authorized_sha256 FROM csv_user_operation WHERE reference=? AND project_id=? AND session_id=?',
                (reference,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('原用户操作不存在','CSV_OPERATION_NOT_FOUND')
        return row

    @staticmethod
    def _release_unsubmitted(db, caller, draft_id):
        return db.execute('''DELETE FROM configuration_draft_active
            WHERE project_id=? AND session_id=? AND draft_id=?
            AND EXISTS (SELECT 1 FROM csv_user_operation u WHERE u.draft_id=configuration_draft_active.draft_id
                        AND u.project_id=configuration_draft_active.project_id
                        AND u.session_id=configuration_draft_active.session_id AND u.authorized_sha256 IS NULL)
            AND NOT EXISTS (SELECT 1 FROM business_operation WHERE owner_session_id=?
                            AND status NOT IN ('succeeded','failed'))
            AND NOT EXISTS (SELECT 1 FROM csv_user_operation u JOIN business_operation_intent i
                            ON i.execution_ref=u.reference WHERE u.draft_id=?)''',
            (caller.project_id,caller.session_id,draft_id,caller.session_id,draft_id)).rowcount

    def _release_for_csv(self, db, caller, active):
        completed=db.execute('''SELECT 1 FROM csv_user_operation u JOIN business_operation_intent i ON i.execution_ref=u.reference
            JOIN business_operation o ON o.operation_id=i.operation_id
            WHERE u.draft_id=? AND u.project_id=? AND u.session_id=? AND o.status IN ('succeeded','failed')''',
            (active.scope.draft_id,caller.project_id,caller.session_id)).fetchone()
        if completed:
            # A new explicit native operation may release the completed
            # configuration pointer; query/ready never does so.
            db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=? AND draft_id=?',
                (caller.project_id,caller.session_id,active.scope.draft_id))
            return True
        if not active.provider_id.startswith('spectral.extraction.'):
            return False
        # The sampling worker can be scheduled before it registers its operation.
        if db.execute("""SELECT 1 FROM sampling_review WHERE session_id=?
                         AND json_extract(state_json,'$.card.status')='running'""", (caller.session_id,)).fetchone():
            return False
        return self._release_unsubmitted(db, caller, active.scope.draft_id)

    def _resume_chat_review(self, db, caller, draft_id):
        # Only a still-current chat card may reclaim its pointer after sampling.
        active = self.drafts.active_slot(db, caller.project_id, caller.session_id)
        if active and active.scope.draft_id == draft_id:
            return
        if not db.execute('''SELECT 1 FROM chat_csv_review c JOIN csv_user_operation u
                ON u.reference=json_extract(c.state_json,'$.native.operation_ref')
                WHERE c.session_id=? AND u.session_id=c.session_id AND u.project_id=? AND u.draft_id=?
                AND u.authorized_sha256 IS NULL AND json_extract(c.state_json,'$.card.stage')='review' ''',
                (caller.session_id, caller.project_id, draft_id)).fetchone():
            return
        if active and not self._release_for_csv(db, caller, active):
            return
        db.execute('INSERT INTO configuration_draft_active VALUES(?,?,?)',
                   (caller.project_id, caller.session_id, draft_id))

    @input_errors
    def prepare(self, caller, body):
        """Called by the authenticated native form. No grant or numerical task."""
        body=Prepare.model_validate(body)
        if body.session_id!=caller.session_id:fail('会话传输绑定不符','CSV_SCOPE_MISMATCH')
        with connect_database(self.database) as db:self.protocol._scope(db,caller)
        source_id,reference,request_sha=self.request_identity(caller,body)
        with connect_database(self.database) as db:
            prior=db.execute('SELECT draft_id,request_sha256 FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
        if prior:
            if prior[1]!=request_sha:fail('同一用户操作引用已有不同输入或映射','CSV_OPERATION_CONFLICT')
            try:receipt=self.protocol.by_reference(caller,reference)
            except Exception as error:
                from spectrumagent.data import DataError
                if not isinstance(error,DataError) or error.code!='TASK_NOT_FOUND':raise
            else:return self.response(caller,reference,receipt)
            document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=prior[0]))
        else:
            binding=body.source.model_dump(mode='json')
            if binding['mode']=='legacy':
                record,_=self.store.legacy(binding['legacy_id'])
                if record['sha256']!=binding['source_sha256']:fail('历史载体摘要变化','CSV_SOURCE_CHANGED')
                if binding['path'] is not None:fail('历史输入只允许已登记身份，不允许任意路径')
                content_sha=record['sha256']
            else:
                if binding['path'] is None or not Path(binding['path']).is_absolute():fail('需要原 CSV 绝对路径')
                raw=bounded(binding['path'])
                if sha(raw)!=binding['source_sha256']:fail('CSV 在预览后变化','CSV_SOURCE_CHANGED')
                content_sha=sha(raw)
                for key in ('path','metadata_path','evidence_path'):
                    if binding[key] is not None:
                        p=Path(binding[key])
                        if not p.is_absolute():fail('输入文件必须是绝对路径')
                        storage=guard.for_database(self.database)
                        if not any(p.resolve().is_relative_to(root) for root in (storage.root,*storage.project_outputs.values())):
                            storage.add_sources([p])
                if binding['mode']=='canonical':
                    meta=bounded(binding['metadata_path']);ev=bounded(binding['evidence_path'])
                    binding.update(metadata_sha256=sha(meta),evidence_sha256=sha(ev))
                    content_sha=digest([sha(raw),sha(meta),sha(ev)])
            # Input and active-draft creation share the outer DB lock/transaction.
            # DraftService exposes creation separately; deterministic source/action
            # IDs plus transaction serialization prevent duplicate preparation.
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM csv_user_operation WHERE reference=?',(reference,)).fetchone():
                    fail('并发准备已完成，请重读同一用户操作','CSV_PREPARE_CONFLICT')
                active=self.drafts.active_slot(db, caller.project_id, caller.session_id, replacing=True)
                if active and self._release_for_csv(db, caller, active):
                    active=None
                if active:fail('当前会话已有草稿，请继续或明确取消原草稿','DRAFT_ACTIVE_EXISTS')
                from spectrumagent.clarification.schema import Draft
                from spectrumagent.clarification.engine import evaluate
                scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=str(uuid4()))
                document=evaluate(Draft(scope=scope,provider_id=PROVIDER,field_version=1,operation=OP,
                    inputs=[InputRef(reference_id=source_id,kind='csv_intake_source',content_sha256=content_sha)]),self.drafts.registry)
                db.execute('INSERT INTO csv_intake_source VALUES(?,?,?,?,?)',(source_id,caller.project_id,caller.session_id,content_sha,submissions.encode(binding)))
                db.execute('INSERT INTO configuration_draft VALUES(?,?,?,?,?)',(scope.draft_id,caller.project_id,caller.session_id,document.revision,self.drafts._raw(document)))
                db.execute('INSERT INTO configuration_draft_active VALUES(?,?,?)',(caller.project_id,caller.session_id,scope.draft_id))
                db.execute('INSERT INTO csv_user_operation(reference,project_id,session_id,source_id,draft_id,request_sha256) VALUES(?,?,?,?,?,?)',
                    (reference,caller.project_id,caller.session_id,source_id,scope.draft_id,request_sha))
                db.execute('INSERT INTO csv_intake_request VALUES(?,?,?,?,?)',(caller.project_id,caller.session_id,body.client_request_id,reference,request_sha))
            document=self._patch(document,dict(mode=body.source.mode,configuration=body.mapping.model_dump(mode='json') if body.mapping else None,name=body.name),
                source='user',evidence='authenticated native CSV mapping form')
        initial=dict(mode=body.source.mode,configuration=body.mapping.model_dump(mode='json') if body.mapping else None,name=body.name)
        missing={k:v for k,v in initial.items() if k not in document.parameters}
        if missing:document=self._patch(document,missing,source='user',evidence='original authenticated native form, incomplete initial save recovered')
        # Refresh factual batch status from the actual fixed bytes, not a model claim.
        config=document.parameters.get('configuration')
        if config and (config.value is not None or body.source.mode=='canonical'):
            binding,raw,extra=self._source(caller,source_id)
            if binding['mode']=='canonical':complete=all(v is not None for v in parse_data_document(extra[0]).rows.batch_ids)
            elif binding['mode']=='legacy':complete=False
            else:complete=all(v is not None for v in fragments(raw,Mapping.model_validate(config.value),source_id)[3].batch_ids)
            if ('batches_complete' not in document.parameters or document.parameters['batches_complete'].value!=complete or
                    document.parameters['batches_complete'].verification=='stale'):
                document=self._patch(document,dict(batches_complete=complete),source='trusted_metadata',evidence='fixed CSV row batch completeness checked')
        if body.ordinary_without_complete_batches is not None and (
                'ordinary_without_complete_batches' not in document.parameters or document.parameters['ordinary_without_complete_batches'].value!=body.ordinary_without_complete_batches):
            document=self._patch(document,dict(ordinary_without_complete_batches=body.ordinary_without_complete_batches),source='user',evidence='explicit native ordinary-data choice')
        return self.review(caller,reference)

    @input_errors
    def request_identity(self, caller, body):
        """Server intent namespace survives a random client key after response loss.

Only an explicit new_import_intent user action may create another root import.
"""
        request=body.model_dump(mode='json',exclude={'ordinary_without_complete_batches','client_request_id','new_import_intent'})
        if body.mapping is not None:request['mapping']=body.mapping.request_fields()
        for key in ('path','metadata_path','evidence_path'):
            if request['source'].get(key):request['source'][key]=os.path.normcase(str(Path(request['source'][key]).resolve()))
        request_sha=digest(request)
        identity=digest([request_sha,str(UUID(body.client_request_id)),'explicit_new_import']) if body.new_import_intent else request_sha
        source_id=str(uuid5(NAMESPACE_URL,caller.project_id+':'+caller.session_id+':'+identity))
        reference='csv-ui:'+source_id
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            self.protocol._scope(db,caller)
            prior=db.execute('SELECT reference,request_sha256 FROM csv_intake_request WHERE project_id=? AND session_id=? AND client_request_id=?',
                (caller.project_id,caller.session_id,body.client_request_id)).fetchone()
            if prior and tuple(prior)!=(reference,request_sha):fail('原客户端请求引用已绑定不同意图','CSV_OPERATION_CONFLICT')
            known=db.execute('SELECT authorized_sha256 FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
            if known and prior is None:
                db.execute('INSERT INTO csv_intake_request VALUES(?,?,?,?,?)',(caller.project_id,caller.session_id,body.client_request_id,reference,request_sha))
            if known and known[0] is not None and body.ordinary_without_complete_batches is False:
                fail('原执行引用已有普通数据保存授权；不同回答不能改写该意图','CSV_OPERATION_CONFLICT')
        return source_id,reference,request_sha

    def _patch(self, document, values, *, source, evidence):
        return self.drafts.update(document.scope,document.revision,changes=Patch(scope=document.scope,expected_revision=document.revision,
            changes=[Change(field=k,action='set',value=v) for k,v in values.items()]),source=source,evidence=evidence)

    @input_errors
    def review(self, caller, reference):
        source_id,draft_id,_,_=self._operation(caller,reference)
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id))
        projection=self.drafts.present(document)
        if projection['status']!='ready':
            token=str(uuid4())
            with connect_database(self.database) as db:
                db.execute('INSERT INTO csv_intake_review VALUES(?,?,?,?,?)',(token,reference,document.revision,'draft:'+digest(document.model_dump(mode='json')),caller.model_dump_json()))
            return dict(operation_ref=reference,draft=projection,review_token=None,draft_token=token)
        snapshot=self.protocol.preview(caller,draft_id,document.revision)
        token=str(uuid4())
        with connect_database(self.database) as db:
            db.execute('INSERT INTO csv_intake_review VALUES(?,?,?,?,?)',(token,reference,document.revision,snapshot['intent_sha256'],caller.model_dump_json()))
        return dict(operation_ref=reference,draft=projection,review_token=token,intent_sha256=snapshot['intent_sha256'])

    def accept_answer(self, caller, reference, token):
        """Native button accepts a displayed N02 proposal, never a model self-approval."""
        source_id,draft_id,_,_=self._operation(caller,reference)
        scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id)
        document=self.drafts.load(scope)
        with connect_database(self.database) as db:
            row=db.execute('SELECT revision,intent_sha256,caller_json FROM csv_intake_review WHERE token=? AND reference=?',(token,reference)).fetchone()
        if (not row or row[0]!=document.revision or row[1]!='draft:'+digest(document.model_dump(mode='json')) or
                json_value(row[2].encode())!=caller.model_dump()):fail('已展示回答绑定失效，请重新读取','CSV_REVIEW_STALE')
        self.drafts.update(scope,document.revision,accept_proposal=True,evidence='native user accepted the displayed N02 field proposal')
        return self.review(caller,reference)

    def cancel_draft(self, caller, reference, token):
        """Explicit native cancellation of configuration, never clears a pending task."""
        try:receipt=self.protocol.by_reference(caller,reference)
        except Exception as error:
            from spectrumagent.data import DataError
            if not isinstance(error,DataError) or error.code!='TASK_NOT_FOUND':raise
        else:
            if receipt['status'] not in ('succeeded','failed'):fail('原保存任务仍未决，不能用取消草稿清除任务','CSV_TASK_PENDING')
        _,draft_id,_,_=self._operation(caller,reference)
        scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id)
        document=self.drafts.load(scope)
        with connect_database(self.database) as db:
            review=db.execute('SELECT revision,caller_json FROM csv_intake_review WHERE token=? AND reference=?',(token,reference)).fetchone()
        if not review or review[0]!=document.revision or json_value(review[1].encode())!=caller.model_dump():fail('取消绑定已过期，请重新读取','CSV_REVIEW_STALE')
        if document.provider_id == PROVIDER and document.status != 'cancelled':
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                self._resume_chat_review(db, caller, draft_id)
        cancelled=self.drafts.update(scope,document.revision,cancel=True)
        return dict(operation_ref=reference,draft=self.drafts.present(cancelled))

    def commit(self, caller, reference, token):
        """Existing explicit user action, not callable from an Agent tool/model."""
        self._operation(caller,reference)
        try:
            original=self.protocol.by_reference(caller,reference)
        except Exception as error:
            from spectrumagent.data import DataError
            if not isinstance(error,DataError) or error.code!='TASK_NOT_FOUND':raise
        else:
            if original['status']=='registered':original=self.protocol.dispatch(caller,original['task_id'])
            return self.response(caller,reference,original)
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            self.protocol._scope(db,caller)
            review=db.execute('SELECT revision,intent_sha256,caller_json FROM csv_intake_review WHERE token=? AND reference=?',(token,reference)).fetchone()
            if not review or json_value(review[2].encode())!=caller.model_dump():fail('缺少当前用户已展示配置绑定','CSV_REVIEW_STALE')
            row=db.execute('SELECT draft_id,authorized_sha256 FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
            if caller.channel == 'native-csv':
                self._resume_chat_review(db, caller, row[0])
            intent=self.protocol._snapshot(db,caller,row[0],review[0])
            if digest(intent)!=review[1]:fail('展示后意图或输入变化，请重新核对','CSV_REVIEW_STALE')
            if row[1] is not None and row[1]!=review[1]:fail('此用户执行引用已授权不同意图','CSV_OPERATION_CONFLICT')
            grant=Authorization(execution_ref=reference,intent_sha256=review[1],caller=caller,source=self.authorization_source,evidence='csv_intake_review:'+token)
            if row[1] is None:
                db.execute('UPDATE csv_user_operation SET authorized_sha256=?,authorization_json=? WHERE reference=?',(review[1],grant.model_dump_json(),reference))
            draft_id=row[0];revision=review[0]
        accepted=self.protocol.admit(caller,Request(draft_id=draft_id,revision=revision,execution_ref=reference))
        return self.response(caller,reference,self.protocol.dispatch(caller,accepted['task_id']))

    def response(self, caller, reference, receipt):
        record=None
        if receipt['status']=='succeeded':
            record=self.store.read(receipt['task_id'],cache=False).record
        return dict(operation_ref=reference,task=receipt,dataset=record)

    def query(self, caller, reference):
        return self.response(caller,reference,self.protocol.by_reference(caller,reference))

    @input_errors
    def _build(self, intent, artifact):
        source=intent['inputs'][0]
        from spectrumagent.tasks import Caller
        caller=Caller.model_validate(intent['caller'])
        binding,raw,extra=self._source(caller,source['reference_id'])
        if binding['_input_sha256']!=source['content_sha256']:fail('固定输入声明与原绑定不符','CSV_SOURCE_CHANGED')
        config=intent['parameters']['configuration'];ordinary=intent['parameters'].get('ordinary_without_complete_batches')
        if binding['mode']=='canonical':
            original=parse_data_document(extra[0]);parent=None
            with connect_database(self.database) as db:
                known=db.execute('SELECT document FROM spectral_table WHERE id=? AND project_id=?',
                    (original.identity.artifact_id,caller.project_id)).fetchone()
            if known:
                record=json_value(known[0].encode())
                if (record.get('storage_kind')!='csv_v3' or sha(extra[0])!=record['metadata_sha256'] or sha(raw)!=record['sha256']):
                    fail('原本地身份对应不同的真实内容','CSV_SOURCE_CHANGED')
                parent=dict(kind='data_model_v3',schema_version=3,project_id=caller.project_id,artifact_id=record['id'],
                    snapshot_id=record['snapshot_id'],data_fingerprint=record['data_fingerprint'],content_sha256=record['metadata_sha256'])
            return canonical_bundle(raw,extra[0],extra[1],project=caller.project_id,artifact=artifact,ordinary=ordinary,local_parent=parent)
        if config is None:fail('外部或历史数据还缺少明确映射')
        if binding['mode']=='legacy':
            record,arrays=raw,extra
            mapping=Mapping.model_validate(config)
            if mapping.sample_column is not None and not record.get('sample_grouped'):
                fail('旧行号 sample_ids 不能升级为已确认物理样品身份')
            # A lossless decimal text view only for mapping y/identity declarations.
            stream=StringIO(newline='');writer=csv.writer(stream,lineterminator='\n')
            header=['sample_id','target',*mapping.feature_columns];writer.writerow(header)
            for i,row in enumerate(arrays['X']):
                from spectrumagent.contracts.csv_v3 import number_text
                writer.writerow([str(arrays['sample_ids'][i]),str(arrays['y'][i]) if len(arrays['y']) else '',
                    *[number_text(v,arrays['X'].dtype.name) for v in row.tolist()]])
            raw=stream.getvalue().encode('utf-8')
            mapping=mapping.model_copy(update={'encoding':'utf-8-sig','delimiter':',','header_row':0})
            parent=dict(kind='legacy_dataset',schema_version=None,project_id=caller.project_id,artifact_id=record['id'],snapshot_id=None,data_fingerprint=None,content_sha256=record['sha256'])
            return external_bundle(raw,mapping,project=caller.project_id,artifact=artifact,source_id=source['reference_id'],ordinary=ordinary,legacy_parent=parent,legacy_arrays=arrays)
        return external_bundle(raw,config,project=caller.project_id,artifact=artifact,source_id=source['reference_id'],ordinary=ordinary)

    def verify_inputs(self, intent):
        source=intent['inputs'][0]
        bundle=self._build(intent,source['reference_id'])
        document,table=self.store.validate(bundle)
        if document.batch_declaration.declaration_source=='verified_metadata':
            # Verify the claimed fact against actual authoritative parent rows,
            # not a flag or the mere existence of an unrelated parent file.
            known={}
            for parent in document.parents:
                if parent.kind!='data_model_v3':continue
                rows=self.store.read(parent.artifact_id,cache=False).metadata.rows
                for row,source_id,batch in zip(rows.row_ids,rows.source_ids,rows.batch_ids):
                    key=row,source_id
                    if key in known and known[key]!=batch:fail('父项批次声明冲突','CSV_DECLARATION_UNTRUSTED')
                    known[key]=batch
            if any((r,s) not in known or known[r,s]!=b for r,s,b in zip(document.rows.row_ids,document.rows.source_ids,document.rows.batch_ids)):
                fail('verified_metadata 必须对应原本地父项中的实际行批次，不能由导入文件自证可信','CSV_DECLARATION_UNTRUSTED')
        complete=all(b is not None for b in document.rows.batch_ids)
        if complete!=intent['parameters']['batches_complete']:fail('草稿批次事实与实际 CSV 不符','CSV_SOURCE_CHANGED')
        return [InputEvidence(reference_id=source['reference_id'],kind=source['kind'],content_sha256=source['content_sha256'],size_bytes=len(bundle.csv),
            verifier='csv-primary:1',evidence='actual fixed CSV, v3, declarations, source and parent contents verified')]

    def execute(self, context):
        return self.store.publish(context,self._build(context['intent'],context['task_id']),context['intent']['parameters']['name'])

    def verify_result(self, context, result):
        return self.store.result(context)==result

    def reconcile(self, context, *, check_scope=None):
        plan=self.store.plan(context['task_id'])
        if plan is None:return Resolution(state='unknown',evidence='no original resource publication plan; do not republish')
        from spectrumagent.exports.common import safe_path
        folder=safe_path(self.store.root(),f"spectra/{context['task_id']}")
        if not folder.is_dir():return Resolution(state='unknown',evidence='original staging incomplete; explicit bounded publication resume required')
        # Finalization uses the original immutable DB plan and complete actual
        # bundle, never the mere presence of a directory.
        self.store.register(context, check_scope=check_scope)
        return Resolution(state='succeeded',evidence='original publication plan, full bytes and registry rechecked',result=self.store.result(context))

    def resume(self, caller, reference):
        """Explicit native recovery, only monotone writes from an original DB plan."""
        receipt=self.protocol.by_reference(caller,reference)
        receipt=self.protocol.reconcile(caller,receipt['task_id'])
        if receipt['status']=='registered':return self.response(caller,reference,self.protocol.dispatch(caller,receipt['task_id']))
        if receipt['status']=='needs_reconciliation':
            with connect_database(self.database) as db:
                record=self.protocol._record(db,caller,receipt['task_id'],writing=True)
                intent,adapter=self.protocol._fixed(record)
                self.protocol._authorize(db,caller,reference,intent)
                d=intent['draft']
                if self.protocol._snapshot(db,caller,d['draft_id'],d['revision'])!=intent:fail('原输入或草稿变化，不能恢复发布','CSV_SOURCE_CHANGED')
            if self.store.plan(receipt['task_id']) is None:
                fail('缺少原发布凭据，保留待核对；不能重新执行','CSV_PUBLICATION_UNCERTAIN')
            context=self.protocol._context(record,intent)
            with connect_database(self.database) as db:ledger.event(db,receipt['task_id'],'publication_resume_authorized',basis='original immutable publication plan; same input, grant and task')
            # Not adapter.execute and not a new claim/task: only missing exact
            # files of this known publisher may be filled, never overwritten.
            self.store.publish(context,self._build(intent,receipt['task_id']),intent['parameters']['name'])
            receipt=self.protocol.reconcile(caller,receipt['task_id'])
        return self.response(caller,reference,receipt)
