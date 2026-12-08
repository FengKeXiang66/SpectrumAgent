"""Persistent, countable fault-injected business and authorization; TEST ONLY.

This is never imported or registered by spectrumagent production code.
"""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from backend.database import connect_database
from spectrumagent.clarification import DraftService, Field, Provider, Registry as Fields
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.data import DataError
from spectrumagent.storage import guard
from spectrumagent.storage.workspaces import atomic_json
from spectrumagent.tasks import Adapter, Authorization, InputEvidence, Output, Registry, Resolution, Result, TaskProtocol

OP = OperationIdentity(canonical_id='test-only.multiply',adapter='tests.persisted_counter',implementation_version='1')


def field_registry():
    registry = Fields()
    registry.register(Provider('test-only.multiply',1,(
        Field('factor',int,'factor',invalidate_on=frozenset({'inputs'})),
        Field('optional',str,'optional',required=False,dependencies=('factor',),active=lambda v:v['factor']<0),
    )))
    return registry


def effect_db(root):
    path = guard.resolve_write(Path(root)/'test-effects.sqlite',kind='TEST_TASK_EFFECT')
    db = sqlite3.connect(path,timeout=30)
    db.execute('''CREATE TABLE IF NOT EXISTS effect(seq INTEGER PRIMARY KEY,task_id TEXT NOT NULL,
        intent_sha256 TEXT NOT NULL,result_json TEXT,failure_json TEXT)''')
    db.commit()
    return db


def effects(root):
    with effect_db(root) as db:
        return db.execute('SELECT task_id,intent_sha256,result_json,failure_json FROM effect ORDER BY seq').fetchall()


def make_service(paths, *, fault=None, authorizer=True, adapters=True):
    fault = fault or (lambda _:None)
    drafts = DraftService(paths.database,field_registry())
    with connect_database(paths.database) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS test_execution_authorization (
            reference TEXT PRIMARY KEY,caller_json TEXT NOT NULL,intent_sha256 TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0)''')
    def policy(db,caller,reference,intent_sha256):
        row = db.execute('SELECT caller_json,intent_sha256,revoked FROM test_execution_authorization WHERE reference=?',(reference,)).fetchone()
        if not row or json.loads(row[0]) != caller.model_dump() or row[1] != intent_sha256 or row[2]:
            raise DataError('TEST_AUTHORIZATION_DENIED','No matching original user execution event')
        return Authorization(execution_ref=reference,intent_sha256=intent_sha256,caller=caller,
                             source='test_user_action',evidence='test_execution_authorization:'+reference)
    def verify_inputs(intent):
        raw = (Path(intent['output_root'])/'source.json').read_bytes()
        parsed = json.loads(raw)
        if type(parsed.get('value')) is not int:
            raise DataError('TEST_INPUT_INVALID','test source needs an actual integer')
        return [InputEvidence(reference_id='source',kind='test-json',content_sha256=sha256(raw).hexdigest(),
            size_bytes=len(raw),verifier='tests.json-integer:1',evidence='actual bytes and integer schema checked')]
    def execute(context):
        root = Path(context['intent']['output_root'])
        # Deliberately NOT idempotent: every invocation has a durable counted effect.
        with effect_db(root) as db:
            db.execute('INSERT INTO effect(task_id,intent_sha256) VALUES(?,?)',(context['task_id'],context['intent_sha256']))
        fault('business_after_effect')
        raw = (root/'source.json').read_bytes()
        if sha256(raw).hexdigest() != context['intent']['inputs'][0]['content_sha256']:
            raise DataError('TEST_INPUT_CHANGED','source changed at actual read')
        value = json.loads(raw)['value']*context['intent']['parameters']['factor']
        file = root/(context['task_id']+'.json')
        atomic_json(file,dict(task_id=context['task_id'],intent_sha256=context['intent_sha256'],value=value))
        fault('business_after_output')
        data = file.read_bytes()
        result = Result(outputs=[Output(reference_id=context['task_id'],kind='test-result',content_sha256=sha256(data).hexdigest(),
            size_bytes=len(data),parents=['source'])],summary=dict(value=value))
        with effect_db(root) as db:
            db.execute('UPDATE effect SET result_json=? WHERE task_id=?',(result.model_dump_json(),context['task_id']))
        fault('business_after_journal')
        return result
    def verify_result(context,result):
        root = Path(context['intent']['output_root'])
        records = [r for r in effects(root) if r[0]==context['task_id']]
        if len(records)!=1 or records[0][1] != context['intent_sha256'] or records[0][2] is None:
            return False
        if Result.model_validate_json(records[0][2]) != result:
            return False
        output = result.outputs[0]
        if len(result.outputs)!=1 or output.reference_id != context['task_id'] or output.parents != ['source']:
            return False
        raw = (root/(context['task_id']+'.json')).read_bytes()
        return (sha256(raw).hexdigest()==output.content_sha256 and len(raw)==output.size_bytes and
            json.loads(raw)==dict(task_id=context['task_id'],intent_sha256=context['intent_sha256'],value=result.summary['value']))
    def reconcile(context):
        rows = [r for r in effects(context['intent']['output_root']) if r[0]==context['task_id']]
        if len(rows)==1 and rows[0][1]==context['intent_sha256']:
            if rows[0][2]:
                return Resolution(state='succeeded',evidence='original persistent business journal plus complete manifest',result=Result.model_validate_json(rows[0][2]))
            if rows[0][3]:
                return Resolution(state='failed',evidence='original persistent failure record',failure=json.loads(rows[0][3]))
        return Resolution(state='unknown',evidence='No original terminal business journal; file existence is insufficient')
    registry = Registry()
    if adapters:
        registry.register(Adapter(OP,'tests.persisted_counter.execute','1',verify_inputs,execute,verify_result,reconcile))
    return TaskProtocol(paths,drafts,registry,authorizer=policy if authorizer else None,fault=fault)


def grant(service,caller,request):
    preview = service.preview(caller,request.draft_id,request.revision)
    with connect_database(service.database) as db:
        db.execute('INSERT INTO test_execution_authorization(reference,caller_json,intent_sha256) VALUES(?,?,?)',
                   (request.execution_ref,caller.model_dump_json(),preview['intent_sha256']))
    return preview
