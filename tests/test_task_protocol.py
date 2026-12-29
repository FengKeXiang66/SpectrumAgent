"""Existing SQLite, real subprocesses, counted non-idempotent business and recovery."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from pydantic import ValidationError

from test_experiment_conversation import application, workspace
from task_protocol_support import OP, effects, effect_db, grant, make_service
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.clarification import InputRef, Patch
from spectrumagent.clarification.schema import Change
from spectrumagent.data import DataError
from spectrumagent.preprocess import submissions
from spectrumagent.storage.workspaces import atomic_json
from spectrumagent.tasks import Caller, Request, TaskProtocol
from spectrumagent.tasks import ledger


@contextmanager
def denied(code):
    with pytest.raises(DataError) as caught:
        yield
    assert caught.value.code==code,caught.value.as_dict()


@pytest.fixture
def env(application,tmp_path):
    app = application
    paths = app.state.preprocess_runner.paths
    with connect_database(paths.database) as db:
        project = projects.current(db)
    set_project_paths(paths,project,'',str(tmp_path/'selected'))
    session = app.state.agent_sessions.create(project_id=project)['id']
    caller = Caller(project_id=project,session_id=session,principal='test-user',channel='test-ui')
    service = make_service(paths)
    root = paths.product_root
    atomic_json(root/'source.json',dict(value=7))
    document = service.drafts.create(project,session,provider_id='test-only.multiply',field_version=1,operation=OP,
        inputs=[InputRef(reference_id='source',kind='test-json',content_sha256=sha256((root/'source.json').read_bytes()).hexdigest())])
    document = service.drafts.update(document.scope,document.revision,
        changes=Patch(scope=document.scope,expected_revision=document.revision,changes=[Change(field='factor',action='set',value=3)]),
        evidence='test user explicitly chose 3')
    request = Request(draft_id=document.scope.draft_id,revision=document.revision,execution_ref='test-user-event-1')
    preview = grant(service,caller,request)
    return app,service,caller,document,request,preview


def count(env):
    return len(effects(env[1].paths.product_root))


def submit(env):
    return env[1].admit(env[2],env[4])


def launch(env,mode,payload,target, *, gate='-',ready='-',crash='-'):
    _,service,caller,*_ = env
    command = [sys.executable,str(Path(__file__).parent/'fixtures/task_protocol_process.py'),
        str(service.paths.root),caller.project_id,caller.session_id,mode,str(payload),str(target),str(gate),str(ready),crash]
    return subprocess.Popen(command,env={**os.environ,'PYTHONUTF8':'1'},stdout=subprocess.PIPE,stderr=subprocess.STDOUT)


def wait(process,code=0):
    output = process.communicate(timeout=60)[0].decode('utf-8',errors='replace')
    assert process.returncode==code,output


def test_fixed_intent_sources_and_no_tasks_from_preview(env):
    app,s,c,d,q,p = env
    intent = p['intent']
    assert intent['caller']==c.model_dump() and intent['draft']==dict(draft_id=q.draft_id,revision=q.revision,provider_id='test-only.multiply',field_version=1)
    assert intent['operation']==OP.model_dump() and intent['parameters']=={'factor':3}
    assert intent['parameter_sources']['factor']==d.parameters['factor'].model_dump()
    assert intent['inputs']==[i.model_dump() for i in d.inputs]
    assert intent['input_evidence'][0]['content_sha256']==d.inputs[0].content_sha256
    assert d.data_verification=='not_performed' and intent['data_verification']=='stage_adapter_verified'
    assert count(env)==0
    with connect_database(s.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0
    production=list(app.state.task_protocol.registry._adapters.values())
    assert [a.operation.canonical_id for a in production]==['dataset.csv.publish',
        *['spectral.extract.'+m for m in ('specified_pixels','region_center','stride','region_mean',
                                          'region_median','eroded_mean','patch_mean','patch_mean','region_cluster')]]
    assert [a.operation.implementation_version for a in production
            if a.operation.canonical_id=='spectral.extract.patch_mean']==['1','2']
    assert app.state.task_protocol.authorizer is not None  # Real native stages only; no test adapter.
    assert not any('task_protocol' in str(t) for t in app.state.agent_tools.snapshot())


def test_snapshot_uses_validated_numeric_types_without_rewriting_answers(env):
    from spectrumagent.clarification import Field, Provider

    _, service, caller, original, _, _ = env
    service.drafts.registry.register(Provider('test-only.float', 1, (Field('factor', float, 'factor'),)))
    service.drafts.update(original.scope, original.revision, cancel=True)
    document = service.drafts.create(caller.project_id, caller.session_id,
        provider_id='test-only.float', field_version=1, operation=OP, inputs=original.inputs)
    document = service.drafts.update(document.scope, document.revision,
        changes=Patch(scope=document.scope, expected_revision=document.revision,
            changes=[Change(field='factor', action='set', value=1)]), evidence='user answered with JSON integer 1')
    preview = service.preview(caller, document.scope.draft_id, document.revision)
    assert type(preview['intent']['parameters']['factor']) is float
    assert preview['intent']['parameters']['factor'] == 1.0
    assert type(preview['intent']['parameter_sources']['factor']['value']) is int
    assert type(service.drafts.load(document.scope).parameters['factor'].value) is int
    assert service.preview(caller, document.scope.draft_id, document.revision) == preview
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0] == 0


def test_same_request_receipt_replay_query_and_exact_effect(env):
    _,s,c,*_ = env
    first = submit(env)
    assert first['status']=='registered' and first['execution_evidence']=='not_started'
    assert submit(env)==first and s.by_reference(c,env[4].execution_ref)==first and count(env)==0
    final = s.dispatch(c,first['task_id'])
    assert final['status']=='succeeded' and final['result']['result']['summary']=={'value':21}
    assert s.dispatch(c,first['task_id'])==final and submit(env)==final and count(env)==1
    assert s.query(c,first['task_id'])==final and count(env)==1
    folder = s.paths.product_root/final['evidence_directory']
    assert json.loads((folder/'receipt.json').read_text('utf-8'))==final
    stored = json.loads((folder/'intent.json').read_text('utf-8'))
    assert stored['intent']==env[5]['intent'] and stored['authorization']['execution_ref']==env[4].execution_ref
    history = [json.loads(l) for l in (folder/'events.jsonl').read_text('utf-8').splitlines()]
    assert [h['stage'] for h in history]==['admitted','claimed','execution_started','result_verified','completed']
    context = json.loads((s.paths.product_root/'conversations'/c.session_id/'context.json').read_text('utf-8'))['state']
    assert context['business_task_refs']==[dict(task_id=first['task_id'],status='succeeded',evidence_directory=final['evidence_directory'])]
    assert 'business_operation_intent' not in context and context['business_operation']==[]


def test_revision_conflict_and_fixed_inputs_not_latest(env):
    _,s,c,d,q,_ = env
    first = submit(env)
    newer = s.drafts.update(d.scope,d.revision,changes=Patch(scope=d.scope,expected_revision=d.revision,
        changes=[Change(field='factor',action='set',value=4)]),evidence='new user answer')
    with denied('TASK_IDEMPOTENCY_CONFLICT'):
        s.admit(c,q.model_copy(update={'revision':newer.revision}))
    with denied('TASK_DRAFT_STALE'):
        s.dispatch(c,first['task_id'])
    assert count(env)==0 and s.query(c,first['task_id'])['status']=='registered'


@pytest.mark.parametrize('when',['admit','dispatch'])
def test_actual_input_change_is_rejected(env,when):
    _,s,c,*_ = env
    first = submit(env) if when=='dispatch' else None
    atomic_json(s.paths.product_root/'source.json',dict(value=8))
    with denied('TASK_INPUT_CHANGED'):
        s.dispatch(c,first['task_id']) if first else submit(env)
    assert count(env)==0


@pytest.mark.parametrize('field,value',[('scope',{}),('intent_sha256','a'*64),('verified',True),('handler','os.system'),('protocol_ref',{})])
def test_untrusted_transport_cannot_assert_authority(env,field,value):
    with pytest.raises(ValidationError):
        Request.model_validate(env[4].model_dump()|{field:value})


def test_no_adapter_no_authorization_ready_not_execution(env):
    _,s,c,d,q,_ = env
    with denied('TASK_ADAPTER_UNAVAILABLE'):
        make_service(s.paths,adapters=False).admit(c,q)
    with denied('TASK_AUTHORIZATION_UNAVAILABLE'):
        make_service(s.paths,authorizer=False).admit(c,q)
    with denied('TEST_AUTHORIZATION_DENIED'):
        s.admit(c,q.model_copy(update={'execution_ref':'random-retry-key'}))
    assert count(env)==0
    with connect_database(s.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==0


def test_revoked_authorization_before_dispatch(env):
    _,s,c,*_ = env
    first=submit(env)
    with connect_database(s.database) as db:
        db.execute('UPDATE test_execution_authorization SET revoked=1')
    assert submit(env)==first  # Receipt replay is not a second execution authorization.
    with denied('TEST_AUTHORIZATION_DENIED'):
        s.dispatch(c,first['task_id'])
    assert count(env)==0


def test_not_ready_and_suggestions_cannot_be_admitted(env):
    _,s,c,d,q,_=env
    d=s.drafts.update(d.scope,d.revision,changes=Patch(scope=d.scope,expected_revision=d.revision,
        changes=[Change(field='factor',action='clear')]),evidence='user cleared factor')
    with denied('DRAFT_NOT_READY'):
        s.admit(c,Request(draft_id=q.draft_id,revision=d.revision,execution_ref='new-reference'))
    d=s.drafts.update(d.scope,d.revision,changes=Patch(scope=d.scope,expected_revision=d.revision,
        changes=[Change(field='factor',action='suggest',value=4)]),evidence='model suggested four')
    with denied('DRAFT_NOT_READY'):
        s.preview(c,q.draft_id,d.revision)
    assert count(env)==0


@pytest.mark.parametrize('when',['before_admit_commit','after_claim'])
def test_input_change_at_commit_or_between_claim_and_start(env,when):
    _,s,c,*_=env
    first=submit(env) if when=='after_claim' else None
    def fault(stage):
        if stage==when:atomic_json(s.paths.product_root/'source.json',dict(value=99))
    s.fault=fault
    with denied('TASK_INPUT_CHANGED'):
        s.dispatch(c,first['task_id']) if first else submit(env)
    assert count(env)==0
    if first:
        assert s.query(c,first['task_id'])['status']=='registered'
        with connect_database(s.database) as db:
            events=ledger.events(db,first['task_id'])
        assert events[-1]['stage']=='pre_execution_rejected'
        assert not any(e['stage']=='execution_started' for e in events)
    else:
        with denied('TASK_NOT_FOUND'):s.by_reference(c,env[4].execution_ref)


def test_post_commit_actual_receipt_file_write_failure(env,monkeypatch):
    _,s,c,*_=env
    from spectrumagent.tasks import service as module
    original=module.atomic_json
    def failing(path,value):
        if path.name=='receipt.json':raise OSError('actual receipt projection write failure')
        return original(path,value)
    monkeypatch.setattr(module,'atomic_json',failing)
    with denied('TASK_PROJECTION_UNAVAILABLE'):submit(env)
    receipt=s.by_reference(c,env[4].execution_ref)
    assert receipt['status']=='registered' and count(env)==0
    assert (s.paths.product_root/receipt['evidence_directory']/'intent.json').is_file()
    monkeypatch.setattr(module,'atomic_json',original)
    s.project(c,receipt['task_id'])
    assert submit(env)==receipt


def test_project_sync_failure_is_not_admission_rollback(env,monkeypatch):
    _,s,c,*_=env
    from spectrumagent.storage import workspaces,guard
    original=workspaces.atomic_json
    def failing(path,value):
        if path.name=='project.json':raise OSError('post-commit project sync failed')
        return original(path,value)
    monkeypatch.setattr(workspaces,'atomic_json',failing)
    first=submit(env)
    assert first['status']=='registered' and count(env)==0
    assert c.project_id in guard.for_database(s.database).project_save_errors
    assert s.by_reference(c,env[4].execution_ref)==first
    monkeypatch.setattr(workspaces,'atomic_json',original)
    workspaces.persist(s.database)
    assert submit(env)==first


def test_unavailable_output_does_not_fallback_but_receipt_remains_queryable(env,monkeypatch):
    _,s,c,*_=env
    first=submit(env)
    from spectrumagent.actions import evidence
    original=evidence.output_root
    def unavailable(*_):raise DataError('ACTION_OUTPUT_UNAVAILABLE','test disconnected project output')
    monkeypatch.setattr(evidence,'output_root',unavailable)
    with denied('ACTION_OUTPUT_UNAVAILABLE'):s.dispatch(c,first['task_id'])
    with denied('TASK_PROJECTION_UNAVAILABLE'):s.project(c,first['task_id'])
    assert s.query(c,first['task_id'])==first and count(env)==0
    monkeypatch.setattr(evidence,'output_root',original)


def test_changed_adapter_and_bad_result_do_not_report_success(env):
    _,s,c,*_=env
    from dataclasses import replace
    from spectrumagent.tasks import Registry
    first=submit(env)
    adapter=s.registry.resolve(OP.model_dump())
    registry=Registry();registry.register(replace(adapter,verification_version='2'));s.registry=registry
    with denied('TASK_ADAPTER_CHANGED'):s.dispatch(c,first['task_id'])
    assert count(env)==0
    registry=Registry();registry.register(replace(adapter,verify_result=lambda *_:False));s.registry=registry
    with denied('TASK_RESULT_UNVERIFIED'):s.dispatch(c,first['task_id'])
    assert count(env)==1 and s.query(c,first['task_id'])['status']=='needs_reconciliation'
    assert s.reconcile(c,first['task_id'])['status']=='needs_reconciliation'


def test_abandon_retires_an_unrecoverable_task_without_recomputing(env):
    app,s,c,*_=env
    from dataclasses import replace
    from spectrumagent.tasks import Registry
    first=submit(env)
    adapter=s.registry.resolve(OP.model_dump())
    registry=Registry();registry.register(replace(adapter,verify_result=lambda *_:False));s.registry=registry
    with denied('TASK_RESULT_UNVERIFIED'):s.dispatch(c,first['task_id'])
    assert s.query(c,first['task_id'])['status']=='needs_reconciliation'
    assert s.reconcile(c,first['task_id'])['status']=='needs_reconciliation'
    with connect_database(s.database) as db:
        assert projects.has_active_work(db,c.project_id)
        assert not projects.has_active_work(db,c.project_id,include_unfinished=False)
    retired=s.abandon(c,first['task_id'],'执行已停止，证据无法验证')
    assert retired['status']=='failed' and retired['result']['failure']['code']=='TASK_ABANDONED'
    assert s.abandon(c,first['task_id'])['status']=='failed'  # Repeating is a no-op.
    assert app.state.agent_sessions.archive(c.session_id)=={'session_id':c.session_id,'archived':True}


def test_abandon_rejects_tasks_that_are_not_waiting_for_reconciliation(env):
    _,s,c,*_=env
    first=submit(env)
    with denied('TASK_NOT_ABANDONABLE'):
        s.abandon(c,first['task_id'])
    assert s.query(c,first['task_id'])['status']=='registered'


def test_inactive_historical_parameters_not_in_execution(env):
    _,s,c,d,*_ = env
    d = s.drafts.update(d.scope,d.revision,changes=Patch(scope=d.scope,expected_revision=d.revision,
        changes=[Change(field='optional',action='set',value='historical')]),evidence='explicit old value')
    assert d.status=='ready' and 'optional' in d.parameters
    assert s.preview(c,d.scope.draft_id,d.revision)['intent']['parameters']=={'factor':3}


def test_scope_isolation_and_query_does_not_create(env,tmp_path):
    app,s,c,d,q,_=env
    with denied('TASK_NOT_FOUND'):
        s.by_reference(c,q.execution_ref)
    first=submit(env)
    other=app.state.agent_sessions.create(project_id=c.project_id)['id']
    with denied('TASK_NOT_FOUND'):
        s.query(c.model_copy(update={'session_id':other}),first['task_id'])
    with denied('TASK_SCOPE_MISMATCH'):
        s.query(c.model_copy(update={'principal':'another-user'}),first['task_id'])
    project=projects.Projects(s.database).create('other',output_root=str(tmp_path/'other'))['id']
    with projects.bind(project):
        with denied('TASK_SCOPE_MISMATCH'):
            s.query(c,first['task_id'])
        with denied('OPERATION_NOT_FOUND'):
            submissions.get(s.database,first['task_id'],c.session_id)
    assert count(env)==0


def test_bad_authorizer_cannot_assert_scope_or_digest(env):
    _,s,c,d,q,_=env
    from spectrumagent.tasks import Authorization
    s.authorizer=lambda db,caller,ref,sha:Authorization(execution_ref=ref,intent_sha256='0'*64,
        caller=caller,source='test_user_action',evidence='false verified claim')
    with denied('TASK_AUTHORIZATION_INVALID'):submit(env)
    with denied('TASK_SCOPE_MISMATCH'):s.admit(c.model_dump(),q)
    assert count(env)==0


def test_registry_is_explicit_closed_and_resolution_structural():
    from spectrumagent.tasks import Registry,Resolution
    registry=Registry()
    with denied('TASK_ADAPTER_INVALID'):registry.register('module:handler')
    with denied('TASK_ADAPTER_UNAVAILABLE'):registry.resolve(OP.model_dump())
    with pytest.raises(ValidationError):Resolution(state='succeeded',evidence='a file exists')
    with pytest.raises(ValidationError):Resolution(state='failed',evidence='exception without original failure')


def test_two_actual_processes_admission_then_claim(env,tmp_path):
    _,s,c,d,q,_=env
    payload=tmp_path/'request.json';payload.write_text(q.model_dump_json(),encoding='utf-8')
    def pair(mode,payload,label):
        gate=tmp_path/(label+'-gate'); ready=[tmp_path/(label+f'-ready-{i}') for i in range(2)]
        targets=[tmp_path/(label+f'-result-{i}.json') for i in range(2)]
        children=[launch(env,mode,payload,targets[i],gate=gate,ready=ready[i]) for i in range(2)]
        try:
            deadline=time.monotonic()+40
            while not all(p.is_file() for p in ready):
                assert time.monotonic()<deadline and all(p.poll() is None for p in children)
                time.sleep(.02)
            assert len({p.read_text() for p in ready})==2
            gate.write_text('go')
            for p in children: wait(p)
        finally:
            for p in children:
                if p.poll() is None:p.kill();p.wait()
        results=[json.loads(p.read_text('utf-8')) for p in targets]
        assert len({r['pid'] for r in results})==2 and all(r['pid']!=os.getpid() for r in results)
        assert all(str(Path(__file__).resolve().parents[1]).replace('\\','/') in r['source'].replace('\\','/') for r in results)
        return results
    admissions=pair('admit',payload,'admit')
    assert admissions[0]['value']==admissions[1]['value']
    task=admissions[0]['value']['task_id']
    claims=pair('dispatch',task,'claim')
    assert s.query(c,task)['status']=='succeeded' and count(env)==1
    with connect_database(s.database) as db:
        assert db.execute('SELECT COUNT(*) FROM business_operation_intent').fetchone()[0]==1
        assert sum(e['stage']=='claimed' for e in ledger.events(db,task))==1


@pytest.mark.parametrize('point,expected,effect_count',[
    ('before_admit_commit','absent',0),('after_admit','registered',0),('after_claim','registered',0),
    ('after_start','needs_reconciliation',0),('business_after_effect','needs_reconciliation',1),
    ('business_after_output','needs_reconciliation',1),('business_after_journal','succeeded',1),
    ('after_execute','succeeded',1),('after_result_record','succeeded',1),('after_terminal','succeeded',1),
])
def test_process_exit_windows_and_original_identity(env,tmp_path,point,expected,effect_count):
    _,s,c,d,q,_=env
    if point in ('before_admit_commit','after_admit'):
        payload=tmp_path/'request.json';payload.write_text(q.model_dump_json(),encoding='utf-8')
        worker=launch(env,'admit',payload,tmp_path/'lost.json',crash=point)
    else:
        first=submit(env)
        worker=launch(env,'dispatch',first['task_id'],tmp_path/'lost.json',crash=point)
    wait(worker,73)
    if expected=='absent':
        with denied('TASK_NOT_FOUND'):s.by_reference(c,q.execution_ref)
        assert count(env)==0
        return
    first=s.by_reference(c,q.execution_ref)
    task=first['task_id']
    if point=='after_claim':
        assert first['status']=='running' and first['execution_evidence']=='not_started'
    target=tmp_path/'recovery.json'
    recovery=launch(env,'recover',task,target);wait(recovery)
    record=json.loads(target.read_text('utf-8'))
    assert record['pid']!=worker.pid
    final=record['value']['receipt']
    assert final['task_id']==task and final['status']==expected and count(env)==effect_count
    if expected=='needs_reconciliation':
        assert s.dispatch(c,task)['status']=='needs_reconciliation'
        assert s.recover()[0]['status']=='needs_reconciliation' and count(env)==effect_count
    if expected=='registered':
        # Recovery itself did not execute. Explicit continuation uses original identity.
        assert s.dispatch(c,task)['task_id']==task and count(env)==1
    if expected=='succeeded':
        assert s.dispatch(c,task)==final and count(env)==effect_count


@pytest.mark.parametrize('point',['before_admit','before_admit_commit','before_projection'])
def test_fault_injected_receipt_loss_and_projection_repair(env,point):
    _,s,c,d,q,_=env
    def fault(stage):
        if stage==point:raise OSError('injected output outage')
    s.fault=fault
    if point=='before_projection':
        with denied('TASK_PROJECTION_UNAVAILABLE'):
            submit(env)
        first=s.by_reference(c,q.execution_ref)
        assert first['status']=='registered'
        assert not (s.paths.product_root/first['evidence_directory']/'receipt.json').exists()
        s.fault=lambda _:None
        s.project(c,first['task_id'])
        assert submit(env)==first and count(env)==0
    else:
        with pytest.raises(OSError):submit(env)
        with denied('TASK_NOT_FOUND'):s.by_reference(c,q.execution_ref)
        assert count(env)==0


def test_missing_result_journal_file_exists_is_not_success(env):
    _,s,c,*_=env
    first=submit(env)
    def fail(stage):
        if stage=='business_after_output':raise RuntimeError('lost business journal')
    s.registry=make_service(s.paths,fault=fail).registry
    with pytest.raises(RuntimeError):s.dispatch(c,first['task_id'])
    assert (s.paths.product_root/(first['task_id']+'.json')).is_file()
    assert s.reconcile(c,first['task_id'])['status']=='needs_reconciliation'
    assert count(env)==1


def test_failed_original_business_journal_preserves_error_and_no_retry(env):
    _,s,c,*_=env
    first=submit(env)
    def fail(stage):
        if stage=='business_after_effect':raise OSError('original failure')
    s.registry=make_service(s.paths,fault=fail).registry
    with pytest.raises(OSError):s.dispatch(c,first['task_id'])
    failure=dict(code='TEST_BUSINESS_FAILED',detail='original failure',task_id=first['task_id'])
    with effect_db(s.paths.product_root) as db:
        db.execute('UPDATE effect SET failure_json=? WHERE task_id=?',(json.dumps(failure),first['task_id']))
    final=s.reconcile(c,first['task_id'])
    assert final['status']=='failed' and final['result']['failure']==failure
    assert s.dispatch(c,first['task_id'])==final and count(env)==1


def test_corrupt_verified_result_requires_reconciliation(env):
    _,s,c,*_=env
    first=submit(env)
    def fail(stage):
        if stage=='after_result_record':raise RuntimeError('interrupted before terminal')
    s.fault=fail
    with pytest.raises(RuntimeError):s.dispatch(c,first['task_id'])
    atomic_json(s.paths.product_root/(first['task_id']+'.json'),{'forged':'existing file'})
    assert s.reconcile(c,first['task_id'])['status']=='needs_reconciliation'
    assert s.dispatch(c,first['task_id'])['status']=='needs_reconciliation' and count(env)==1


@pytest.mark.parametrize('state',['registered','running','needs_reconciliation','succeeded'])
@pytest.mark.parametrize('archive_first',[False,True])
def test_unfinished_receipts_block_move_but_allow_archive_and_delete(env,tmp_path,state,archive_first):
    app,s,c,*_=env
    first=submit(env)
    if state=='succeeded':s.dispatch(c,first['task_id'])
    elif state!='registered':
        # Explicitly set up a dead owner's interrupted state; no unresolved rows are cleared.
        with connect_database(s.database) as db:
            db.execute('UPDATE business_operation SET status=?,executor_id=? WHERE operation_id=?',(state,'99999999:dead',first['task_id']))
    if state!='succeeded':
        with connect_database(s.database) as db:assert projects.has_active_work(db,c.project_id)
        with denied('PROJECT_BUSY'):set_project_paths(s.paths,c.project_id,'',str(tmp_path/'moved'))
    else:
        set_project_paths(s.paths,c.project_id,'',str(tmp_path/'moved'))
        s.project(c,first['task_id'])
        assert json.loads((s.paths.product_root/first['evidence_directory']/'receipt.json').read_text('utf-8'))['status']=='succeeded'
    original=s.query(c,first['task_id'])
    if archive_first:
        assert app.state.agent_sessions.archive(c.session_id)['archived']
        assert s.query(c,first['task_id'])==original
        with denied('TASK_SCOPE_MISMATCH'):s.dispatch(c,first['task_id'])
    manager=projects.Projects(s.database)
    preview=manager.deletion_preview(c.project_id)
    assert manager.delete(c.project_id,preview['name'],preview['confirmation_token'])['deleted']
    with connect_database(s.database) as db:
        assert not db.execute('SELECT 1 FROM business_operation WHERE operation_id=?',(first['task_id'],)).fetchone()
        assert not db.execute('SELECT 1 FROM business_operation_intent WHERE operation_id=?',(first['task_id'],)).fetchone()
        assert not db.execute('SELECT 1 FROM business_operation_event WHERE operation_id=?',(first['task_id'],)).fetchone()


def test_live_native_executor_still_blocks_archive_and_delete(env):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event
    from spectrumagent.tasks import Registry

    app,s,c,*_=env
    first=submit(env)
    started,release=Event(),Event()
    adapter=s.registry.resolve(OP.model_dump())
    def execute(context):
        started.set()
        assert release.wait(15)
        return adapter.execute(context)
    registry=Registry();registry.register(replace(adapter,execute=execute));s.registry=registry
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(s.dispatch,c,first['task_id'])
        try:
            assert started.wait(10)
            with denied('SESSION_BUSY'):app.state.agent_sessions.archive(c.session_id)
            manager=projects.Projects(s.database)
            preview=manager.deletion_preview(c.project_id)
            with denied('PROJECT_BUSY'):manager.delete(c.project_id,preview['name'],preview['confirmation_token'])
            # Other chats can still be hidden while this one is executing.
            other=app.state.agent_sessions.create(project_id=c.project_id)['id']
            assert app.state.agent_sessions.archive(other)['archived']
            assert s.query(c,first['task_id'])['status']=='running' and count(env)==0
        finally:
            release.set()
        assert future.result(timeout=10)['status']=='succeeded'
    assert count(env)==1


def test_append_only_immutable_intent_and_existing_migration(env):
    _,s,c,*_=env
    first=submit(env)
    for sql in ['DELETE FROM business_operation_event','UPDATE business_operation_event SET stage=stage',
                'DELETE FROM business_operation_intent','UPDATE business_operation_intent SET intent_sha256=intent_sha256']:
        with pytest.raises(sqlite3.IntegrityError):
            with connect_database(s.database) as db:db.execute(sql)
    submissions.recover_interrupted(s.database)
    assert s.query(c,first['task_id'])['status']=='registered' and count(env)==0
