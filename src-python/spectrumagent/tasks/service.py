"""Opt-in stage protocol over the existing business_operation transaction/claim.

No worker is scheduled by admission, query, recovery, or application startup.
Adapters and the authorization policy are trusted server code, never import strings.
"""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from typing import Callable
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.actions import evidence
from spectrumagent.clarification.engine import configuration_values
from spectrumagent.clarification.schema import Scope
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.data import DataError
from spectrumagent.preprocess import submissions
from spectrumagent.exports.common import safe_path
from spectrumagent.storage.workspaces import atomic_json
from . import ledger
from .schema import Caller, Request, Authorization, InputEvidence, Result, Resolution


def reject(code, detail, task_id=None):
    raise DataError(code, detail, **({'task_id':task_id} if task_id else {}))


def digest(value):
    return sha256(submissions.encode(value).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Adapter:
    operation: OperationIdentity
    execution_path: str
    verification_version: str
    verify_inputs: Callable
    execute: Callable
    verify_result: Callable
    reconcile: Callable
    # Optional read of an already registered, fully checked original result.
    # Never substitute a publishing recovery hook when this is absent.
    read_result: Callable | None = None


class Registry:
    def __init__(self):
        self._adapters = {}

    def register(self, adapter):
        if (not isinstance(adapter, Adapter) or not isinstance(adapter.operation, OperationIdentity)
                or not adapter.execution_path or not adapter.verification_version
                or not all(callable(getattr(adapter, name)) for name in
                           ('verify_inputs','execute','verify_result','reconcile'))):
            reject('TASK_ADAPTER_INVALID', '必须显式注册完整可信适配器。')
        key = submissions.encode(adapter.operation.model_dump(mode='json'))
        if key in self._adapters:
            reject('TASK_ADAPTER_DUPLICATE', '实现身份重复注册。')
        self._adapters[key] = adapter

    def resolve(self, operation):
        found = self._adapters.get(submissions.encode(operation))
        if found is None:
            reject('TASK_ADAPTER_UNAVAILABLE', '此实现尚无可信阶段适配器；不能执行或声称完成核验。')
        return found


class TaskProtocol:
    def __init__(self, paths, drafts, registry=None, *, authorizer=None, fault=None):
        self.paths, self.database, self.drafts = paths, paths.database, drafts
        self.registry = registry if registry is not None else Registry()
        self.authorizer = authorizer
        self.fault = fault or (lambda _:None)
        self.executor = str(os.getpid())+':'+uuid4().hex
        with connect_database(self.database) as db:
            ledger.migrate(db)

    def _scope(self, db, caller, *, writing=True):
        if type(caller) is not Caller:
            reject('TASK_SCOPE_MISMATCH', '调用身份必须来自可信服务端上下文。')
        projects.require_project(db, caller.project_id)
        if projects.current(db) != caller.project_id or not db.execute(
                'SELECT 1 FROM agent_session WHERE id=? AND project_id=?',
                (caller.session_id, caller.project_id)).fetchone():
            reject('TASK_SCOPE_MISMATCH', '当前项目与会话绑定不符。')
        if writing and db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (caller.session_id,)).fetchone():
            reject('TASK_SCOPE_MISMATCH', '归档会话不允许受理或执行任务。')

    def _record(self, db, caller, identifier, *, writing=False):
        self._scope(db, caller, writing=writing)
        record = ledger.row(db, identifier)
        if record is None or (record['project_id'],record['session_id']) != (caller.project_id,caller.session_id):
            reject('TASK_NOT_FOUND', '当前项目会话没有此任务。')
        # Principal/channel are part of the trusted intent, not transport fields.
        if json.loads(record['document_json'])['intent']['caller'] != caller.model_dump():
            reject('TASK_SCOPE_MISMATCH', '任务的可信调用身份不同。')
        return record

    def _snapshot(self, db, caller, draft_id, revision):
        self._scope(db, caller)
        scope = Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id)
        document = self.drafts._read(db, scope)
        active = db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',
                            (caller.project_id,caller.session_id)).fetchone()
        if active is None or active[0] != draft_id or document.revision != revision:
            reject('TASK_DRAFT_STALE', '草稿身份或修订失效；请读取原草稿重新核验。')
        values = configuration_values(document, self.drafts.registry)
        # Execute the registered, validated types used by stage preflight. Keep
        # the user's original representation separately in parameter_sources.
        _, definitions = self.drafts.registry.get(document.provider_id, document.field_version)
        adapters = {field.name: field.adapter for field in definitions}
        # Serialize validated values, including nested Pydantic field models,
        # while retaining numeric coercions (e.g. an accepted int -> float).
        params = {name: adapters[name].dump_python(value, mode='json') for name, value in values.items()}
        operation = document.operation.model_dump(mode='json')
        adapter = self.registry.resolve(operation)
        root = evidence.output_root(self.paths, caller.project_id)
        evidence.probe(root)
        intent = dict(protocol='business-task/1', caller=caller.model_dump(),
            draft=dict(draft_id=draft_id, revision=revision, provider_id=document.provider_id,
                       field_version=document.field_version), operation=operation,
            execution_path=adapter.execution_path, verification_version=adapter.verification_version,
            parameters=deepcopy(params), parameter_sources={name:document.parameters[name].model_dump(mode='json') for name in values},
            inputs=[i.model_dump(mode='json') for i in document.inputs], output_root=str(root))
        if any(i['validity'] != 'bound' for i in intent['inputs']):
            reject('TASK_INPUT_CHANGED', '固定输入已失效。')
        checked = [InputEvidence.model_validate(v) for v in adapter.verify_inputs(deepcopy(intent))]
        declared = [(i['reference_id'],i['kind'],i['content_sha256']) for i in intent['inputs']]
        actual = [(i.reference_id,i.kind,i.content_sha256) for i in checked]
        if actual != declared or len({i.reference_id for i in checked}) != len(checked):
            reject('TASK_INPUT_CHANGED', '适配器实际内容证据与固定输入不同。')
        intent['input_evidence'] = [i.model_dump(mode='json') for i in checked]
        intent['data_verification'] = 'stage_adapter_verified'
        return intent

    def preview(self, caller, draft_id, revision):
        """Trusted review context; no task, grant, random retry key or confirmation consumption."""
        Request(draft_id=draft_id,revision=revision,execution_ref='preview')
        with connect_database(self.database) as db:
            intent = self._snapshot(db,caller,draft_id,revision)
        return dict(intent=intent,intent_sha256=digest(intent))

    def _authorize(self, db, caller, reference, intent):
        if self.authorizer is None:
            reject('TASK_AUTHORIZATION_UNAVAILABLE', '未接入可信执行授权，ready 不能直接执行。')
        authorization = self.authorizer(db,caller,reference,digest(intent))
        if (type(authorization) is not Authorization or authorization.caller != caller or
                authorization.execution_ref != reference or authorization.intent_sha256 != digest(intent)):
            reject('TASK_AUTHORIZATION_INVALID', '原授权依据与当前作用域或执行意图不符。')
        return authorization.model_dump(mode='json')

    def admit(self, caller, request):
        request = Request.model_validate(request)
        self.fault('before_admit')
        with connect_database(self.database, timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            self._scope(db,caller)
            prior = db.execute('SELECT operation_id FROM business_operation_intent WHERE project_id=? AND session_id=? AND execution_ref=?',
                (caller.project_id,caller.session_id,request.execution_ref)).fetchone()
            if prior:
                record = self._record(db,caller,prior[0])
                old = json.loads(record['document_json'])['intent']['draft']
                if (old['draft_id'],old['revision']) != (request.draft_id,request.revision):
                    reject('TASK_IDEMPOTENCY_CONFLICT', '此执行意图引用已绑定另一配置。',prior[0])
            intent = self._snapshot(db,caller,request.draft_id,request.revision)
            if prior and record['intent_sha256'] != digest(intent):
                reject('TASK_IDEMPOTENCY_CONFLICT', '相同幂等引用对应不同执行意图。',prior[0])
            if prior:
                # A receipt replay neither consumes nor renews authorization.
                # A revoked grant still prevents a not-started original dispatch.
                identifier = prior[0]
            else:
                authorization = self._authorize(db,caller,request.execution_ref,intent)
                envelope = dict(intent=intent,authorization=authorization)
                reference = digest([caller.project_id,caller.session_id,request.execution_ref])
                submission = submissions.Submission(reference,'0',caller.session_id,authorization['source'])
                operation, created = submissions.begin(db,submission,'stage.'+intent['operation']['canonical_id'],envelope)
                identifier = operation['operation_id']
                if not created:
                    reject('TASK_RECORD_INCONSISTENT', '原任务缺少意图绑定；保留记录并核对，不能重新创建。',identifier)
                db.execute('''INSERT INTO business_operation_intent
                    (operation_id,project_id,session_id,execution_ref,intent_sha256,document_json,output_root) VALUES(?,?,?,?,?,?,?)''',
                    (identifier,caller.project_id,caller.session_id,request.execution_ref,digest(intent),submissions.encode(envelope),intent['output_root']))
                ledger.event(db,identifier,'admitted',intent_sha256=digest(intent),authorization_source=authorization['source'])
            self.fault('before_admit_commit')
            if self._snapshot(db,caller,request.draft_id,request.revision) != intent:
                reject('TASK_INPUT_CHANGED', '受理事务提交前输入或配置变化。',identifier)
            if not prior:
                self._authorize(db,caller,request.execution_ref,intent)
        self.fault('after_admit')
        self.project(caller,identifier)
        return self.query(caller,identifier)

    def query(self, caller, identifier):
        """Read the authoritative receipt; never create, dispatch or reconcile."""
        with connect_database(self.database) as db:
            return ledger.receipt(db,self._record(db,caller,identifier))

    def by_reference(self, caller, reference):
        with connect_database(self.database) as db:
            self._scope(db,caller,writing=False)
            found = db.execute('SELECT operation_id FROM business_operation_intent WHERE project_id=? AND session_id=? AND execution_ref=?',
                               (caller.project_id,caller.session_id,reference)).fetchone()
            if not found:
                reject('TASK_NOT_FOUND', '此执行引用尚无任务；查询不会创建任务。')
            return ledger.receipt(db,self._record(db,caller,found[0]))

    def project(self, caller, identifier):
        """Rebuild the derived outbox, including after commit/response loss."""
        try:
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE')
                record = self._record(db,caller,identifier)
                root = evidence.output_root(self.paths,caller.project_id)
                if str(root) != record['output_root'] and record['status'] not in ('succeeded','failed'):
                    reject('TASK_OUTPUT_UNAVAILABLE', '未决任务输出根改变，须核对原任务。',identifier)
                folder = safe_path(root,'actions/'+identifier)
                self.fault('before_projection')
                atomic_json(folder/'intent.json',json.loads(record['document_json']))
                atomic_json(folder/'receipt.json',ledger.receipt(db,record))
                evidence.atomic_text(folder/'events.jsonl',''.join(submissions.encode(e)+'\n' for e in ledger.events(db,identifier)))
        except (OSError,ValueError,DataError) as error:
            if isinstance(error,DataError) and error.code in ('TASK_SCOPE_MISMATCH','TASK_NOT_FOUND'):
                raise
            reject('TASK_PROJECTION_UNAVAILABLE', '原任务已保留；指定项目证据投影失败，请查询原回执并修复原位置：'+type(error).__name__,identifier)

    def _fixed(self, record):
        intent = json.loads(record['document_json'])['intent']
        adapter = self.registry.resolve(intent['operation'])
        if (adapter.execution_path,adapter.verification_version) != (intent['execution_path'],intent['verification_version']):
            reject('TASK_ADAPTER_CHANGED', '受理后实现路径或核验版本发生变化。',record['operation_id'])
        return intent,adapter

    @staticmethod
    def _context(record, intent):
        return dict(task_id=record['operation_id'],intent_sha256=record['intent_sha256'],intent=deepcopy(intent))

    def dispatch(self, caller, identifier):
        """Explicit dispatch only. Atomic claim is committed before the adapter is invoked."""
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            record = self._record(db,caller,identifier,writing=True)
            if record['status'] != 'registered':
                return ledger.receipt(db,record)
            intent,adapter = self._fixed(record)
            d = intent['draft']
            if self._snapshot(db,caller,d['draft_id'],d['revision']) != intent:
                reject('TASK_INPUT_CHANGED', '受理后的输入、配置或实现证据变化。',identifier)
            self._authorize(db,caller,record['execution_ref'],intent)
            evidence.probe(evidence.output_root(self.paths,caller.project_id))
            if not submissions.claim_in_transaction(db,identifier,self.executor):
                reject('TASK_CLAIM_CONFLICT', '任务已由另一执行者认领。',identifier)
            ledger.event(db,identifier,'claimed',executor=self.executor)
        self.fault('after_claim')
        # The no-start window has a durable proof. Recovery fences a dead claimant;
        # once execution_started commits, even a pre-call crash is conservative uncertainty.
        try:
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._record(db,caller,identifier,writing=True)
                if current['status'] != 'running' or current['executor_id'] != self.executor:
                    reject('TASK_CLAIM_CONFLICT', '原认领已失效。',identifier)
                d = intent['draft']
                if self._snapshot(db,caller,d['draft_id'],d['revision']) != intent:
                    reject('TASK_INPUT_CHANGED', '开始前输入或配置变化。',identifier)
                self._authorize(db,caller,record['execution_ref'],intent)
                ledger.event(db,identifier,'execution_started',executor=self.executor)
        except Exception as error:
            # A failed pre-call revalidation can release only our own claim,
            # with durable proof that the start boundary was never committed.
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._record(db,caller,identifier)
                if (current['status']=='running' and current['executor_id']==self.executor and
                        not any(e['stage']=='execution_started' for e in ledger.events(db,identifier))):
                    db.execute("UPDATE business_operation SET status='registered',executor_id=NULL,updated_at=? WHERE operation_id=?",
                               (submissions.now(),identifier))
                    ledger.event(db,identifier,'pre_execution_rejected',error=error.as_dict() if isinstance(error,DataError) else dict(type=type(error).__name__,detail=str(error)))
            raise
        self.fault('after_start')
        context = self._context(record,intent)
        try:
            result = Result.model_validate(adapter.execute(deepcopy(context)))
            self.fault('after_execute')
            # Only the trusted adapter can certify actual files, complete output
            # manifests and business identity. A path existing is never a verdict.
            if adapter.verify_result(deepcopy(context),result) is not True:
                reject('TASK_RESULT_UNVERIFIED', '结果内容与业务证据尚未核实。',identifier)
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._record(db,caller,identifier)
                if current['status'] != 'running' or current['executor_id'] != self.executor:
                    reject('TASK_CLAIM_CONFLICT', '终态写入前原认领已失效。',identifier)
                ledger.event(db,identifier,'result_verified',result=result.model_dump(mode='json'))
            self.fault('after_result_record')
            self._complete(caller,identifier,Resolution(state='succeeded',evidence='trusted adapter verified actual result',result=result))
        except Exception as error:
            self._uncertain(caller,identifier,error)
            raise
        self.fault('after_terminal')
        self.project(caller,identifier)
        return self.query(caller,identifier)

    def _uncertain(self, caller, identifier, error):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            record = self._record(db,caller,identifier)
            if record['status'] not in ('succeeded','failed'):
                db.execute("UPDATE business_operation SET status='needs_reconciliation',updated_at=? WHERE operation_id=?",
                           (submissions.now(),identifier))
                ledger.event(db,identifier,'uncertain',error=error.as_dict() if isinstance(error,DataError) else dict(type=type(error).__name__,detail=str(error)))

    def _complete(self, caller, identifier, resolution, *, guard=None):
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            record = self._record(db,caller,identifier)
            if record['status'] in ('succeeded','failed'):
                return
            if record['status'] not in ('running','needs_reconciliation'):
                reject('TASK_STATE_CONFLICT', '未开始任务不能直接写入终态。',identifier)
            if guard:
                guard(db, record)
            payload = resolution.model_dump(mode='json')
            submissions.finish(db,identifier,resolution.state,payload)
            if (resolution.state == 'succeeded' and resolution.result and resolution.result.outputs
                    and resolution.result.outputs[0].kind in ('csv_dataset_file','csv-supervised-model','saved-model-prediction')):
                from spectrumagent.csv_store.sources import complete
                complete(db, caller, identifier, resolution.result)
            ledger.event(db,identifier,'completed',resolution=payload)

    def reconcile(self, caller, identifier, *, guard=None, inspection=False):
        """Inspect original evidence; never call execute or generate a replacement task."""
        with connect_database(self.database) as db:
            record = self._record(db,caller,identifier)
            history = ledger.events(db,identifier)
            if guard:
                guard(db,record)
        from spectrumagent.execution_owner import may_be_active
        # Some legacy adapter recovery hooks also register artifacts.
        if (record['status'] not in ('running','needs_reconciliation') or not record['executor_id']
                or may_be_active(record['executor_id'])):
            return self.query(caller,identifier)
        executor = record['executor_id']
        admitted = [e for e in history if e['stage']=='admitted']
        claims = [e for e in history if e['stage']=='claimed']
        started = [e for e in history if e['stage']=='execution_started']
        document = json.loads(record['document_json'])
        intent = document['intent']
        if (len(admitted)!=1 or admitted[0]['detail'].get('intent_sha256')!=record['intent_sha256']
                or document['authorization']['source']!=record['authorization_source']
                or admitted[0]['detail'].get('authorization_source')!=record['authorization_source']
                or record['payload_sha256']!=digest(document) or record['action_ref']!='0'
                or record['submission_ref']!=digest([caller.project_id,caller.session_id,record['execution_ref']])
                or digest(intent)!=record['intent_sha256'] or record['owner_session_id']!=caller.session_id
                or record['kind']!='stage.'+intent['operation']['canonical_id']
                or record['receipt_json'] or any(e['stage']=='completed' for e in history)
                or not claims or claims[0]['seq']<=admitted[0]['seq'] or claims[-1]['detail'].get('executor')!=executor
                or len(started)>1 or started and (started[0]['detail'].get('executor')!=executor
                or started[0]['seq']<=claims[-1]['seq'])):
            return self.query(caller,identifier)
        if not started:
            if not inspection or guard or any(e['stage'] not in (
                    'admitted','claimed','claim_released_proven_unstarted','pre_execution_rejected') for e in history):
                return self.query(caller,identifier)
            # Only startup may release a fenced claim that never started.
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._record(db,caller,identifier)
                if (current==record and ledger.events(db,identifier)==history and not may_be_active(executor)
                        and current['status'] == 'running'
                        and not db.execute("""SELECT 1 FROM business_operation_event
                            WHERE operation_id=? AND stage IN ('execution_started','result_verified','completed')""",
                            (identifier,)).fetchone()):
                    db.execute("UPDATE business_operation SET status='registered',executor_id=NULL,updated_at=? WHERE operation_id=?",(submissions.now(),identifier))
                    ledger.event(db,identifier,'claim_released_proven_unstarted',previous_executor=record['executor_id'])
            return self.query(caller,identifier)
        else:
            if record['status']=='running':
                with connect_database(self.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    current=self._record(db,caller,identifier)
                    if guard:
                        guard(db,current)
                    if db.execute("""UPDATE business_operation SET status='needs_reconciliation',updated_at=?
                            WHERE operation_id=? AND status='running' AND executor_id=?""",
                            (submissions.now(),identifier,executor)).rowcount:
                        ledger.event(db,identifier,'uncertain',reason='executor_exited')
            verified = [e for e in history if e['stage']=='result_verified']
            if not verified or len(verified)==1 and verified[0]['seq']>started[0]['seq']:
                try:
                    intent,adapter = self._fixed(record)
                    if not verified and not adapter.read_result:
                        return self.query(caller,identifier)
                    candidate = Result.model_validate(verified[0]['detail']['result'] if verified else
                                                       adapter.read_result(self._context(record,intent)))
                    if (digest(intent)==record['intent_sha256'] and
                            adapter.verify_result(self._context(record,intent),candidate) is True):
                        def recheck(db,current):
                            if (current['executor_id']!=executor or current['intent_sha256']!=record['intent_sha256']
                                    or current['status']!='needs_reconciliation' or may_be_active(executor)):
                                reject('TASK_STATE_CONFLICT','原执行状态已变化。',identifier)
                            if guard:
                                guard(db,current)
                        self._complete(caller,identifier,Resolution(state='succeeded',
                            evidence='verified original result',result=candidate),guard=recheck)
                except (DataError,ValueError,KeyError,OSError,TypeError):
                    pass
            return self.query(caller,identifier)

    def abandon(self, caller, identifier, reason=''):
        """Retire an unrecoverable task after explicit user confirmation.

        Only ``needs_reconciliation`` is eligible: a live executor must never be
        killed through this path, and an unstarted task is cancelled through its
        draft instead. Nothing is executed, recomputed or repaired; the terminal
        receipt records that the user accepted the missing evidence, so the
        session and its project stop being blocked forever.
        """
        with connect_database(self.database) as db:
            record = self._record(db, caller, identifier)
        if record['status'] in ('succeeded', 'failed'):
            return self.query(caller, identifier)
        if record['status'] != 'needs_reconciliation':
            reject('TASK_NOT_ABANDONABLE', '只有等待核对的任务可以确认放弃；请先查询原任务。', identifier)
        self._complete(caller, identifier, Resolution(
            state='failed',
            evidence='用户确认放弃原任务：原执行者已停止且证据无法验证；不重算',
            failure={'code': 'TASK_ABANDONED',
                     'detail': str(reason or '').strip()[:2000] or '用户确认放弃原任务',
                     'executor_id': record['executor_id']}))
        return self.query(caller, identifier)

    def recover(self):
        """Conservative startup inspection, with no dispatch and no dependency on adapters."""
        with connect_database(self.database) as db:
            ids = [r[0] for r in db.execute("SELECT i.operation_id FROM business_operation_intent i JOIN business_operation o USING(operation_id) WHERE o.status NOT IN ('succeeded','failed')")]
        recovered = []
        for identifier in ids:
            with connect_database(self.database) as db:
                record = ledger.row(db,identifier)
            try:
                caller = Caller.model_validate(json.loads(record['document_json'])['intent']['caller'])
                with projects.bind(caller.project_id):
                    recovered.append(self.reconcile(caller,identifier,inspection=True))
            except (DataError,ValueError,TypeError,KeyError,OSError):
                continue
        return recovered
