"""Real image services, durable action admission and interruption evidence."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from test_export_v2 import image
from test_experiments import workspace
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.actions.service import OperatorActions
from spectrumagent.actions import ledger
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.data import DataError
from spectrumagent.operator_catalog import identity, parameter_model
from spectrumagent.preprocess.export import ReportReplay


@pytest.fixture
def actions(image,tmp_path):
    app,cube,version,values,doc=image
    runner=app.state.preprocess_runner
    with connect_database(runner.database) as db:
        project=projects.current(db)
    set_project_paths(runner.paths,project,'',str(tmp_path/'chosen'))
    sid=app.state.agent_sessions.create(project_id=project)['id']
    draft=runner.drafts.create(sid)
    service=app.state.operator_actions
    service.clock=lambda:100000
    return service,sid,draft,cube,version,app,values,doc


def step(op='snv',params=None):
    params=params or {}
    return dict(operation=identity(op,1,params),params=params,
        fit_state='unfitted' if op in ('pca','mnf','ica') or op=='standardize' and params.get('method') in ('standard','minmax') else 'not_required',
        fitted_state_sha256=None,fitted_state_ref=None)


def proposal(env,kind='operator_execute_once',steps=None):
    service,sid,draft,cube,version,*_=env
    common=dict(kind=kind,plan_id=draft['draft_id'],plan_revision=draft['revision'],
                inputs=[dict(cube_id=cube,annotation_version_id=version)])
    variant=dict(variant_id='processed',baseline=False,recipe_version_id=None,steps=steps or [step()])
    if kind=='operator_add_to_plan':
        return common|dict(steps=variant['steps'],insert_at=0)
    if kind=='operator_compare_plans':
        return common|dict(variants=[dict(variant_id='baseline',baseline=True,recipe_version_id=None,steps=[]),variant],split_id=None,seed=13)
    return common|dict(variant=variant)


def denied(code,call):
    with pytest.raises(DataError) as raised:
        call()
    assert raised.value.code==code,raised.value.as_dict()


def accepted(env,kind='operator_execute_once',steps=None):
    service,sid,*_=env
    card=service.issue(sid,proposal(env,kind,steps))
    receipt=service.submit(sid,card['action'])
    return card,receipt


def test_add_updates_existing_draft_and_revision_atomically_without_task(actions):
    service,sid,draft,*_=actions
    card,receipt=accepted(actions,'operator_add_to_plan')
    assert receipt['status']=='succeeded' and receipt['task_id'] is None and receipt['members']==[]
    actual=service.runner.drafts.get(sid,draft['draft_id'])
    assert actual['revision']==2 and actual['pipeline']['steps']==[dict(op='snv',version=1,params={'zero_std':'zeros'})]
    assert service.submit(sid,card['action'])==receipt
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM operator_action').fetchone()[0]==1


@pytest.mark.parametrize('kind',['operator_execute_once','operator_compare_plans'])
def test_real_runs_fixed_branches_and_query_match_bound_inputs(actions,kind):
    service,sid,draft,cube,version,app,values,_=actions
    card,receipt=accepted(actions,kind)
    assert receipt['status']=='accepted' and receipt['task_id']
    service.dispatch(receipt['receipt_id'])
    final=service.query(sid,receipt['receipt_id'])
    assert final['status']=='succeeded'
    assert len(final['members'])==(2 if kind=='operator_compare_plans' else 1)
    for member in final['members']:
        assert member['status']=='succeeded' and member['operation_id'] and member['run_id']
        run=service.runner.get(member['run_id'])
        report_artifact=next(a for a in run['artifacts'] if a['kind']=='report')
        report=json.loads((service.paths.artifact_root/report_artifact['relative_path']).read_text('utf-8'))
        assert report['b01']['meta']['branch']=='passthrough'
        transformed=ReportReplay(report).apply(values.reshape(-1,6))
        expected=values.reshape(-1,6)
        if member['variant_id']!='baseline':
            expected=(expected-expected.mean(axis=1,keepdims=True))/expected.std(axis=1,keepdims=True)
        np.testing.assert_allclose(transformed,expected,rtol=1e-14,atol=1e-14)
        assert len(report['steps'])==(0 if member['variant_id']=='baseline' else 1)
    again=service.submit(sid,card['action'])
    assert again==final
    service.dispatch(receipt['receipt_id'])
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==len(final['members'])
        task=db.execute('SELECT submission_ref,status FROM business_operation WHERE operation_id=?',(final['task_id'],)).fetchone()
        assert tuple(task)==(final['receipt_id'],'succeeded')
    root=service.paths.product_root
    folder=root/final['evidence_directory']
    assert json.loads((folder/'receipt.json').read_text('utf-8'))==final
    intent=json.loads((folder/'intent.json').read_text('utf-8'))
    assert intent['action']==card['action'] and intent['card']==card['card']
    events=[json.loads(line) for line in (folder/'events.jsonl').read_text('utf-8').splitlines()]
    assert [e['seq'] for e in events]==sorted({e['seq'] for e in events})
    assert events[0]['stage']=='accepted' and events[-1]['stage']=='completed'
    context=json.loads((root/'conversations'/sid/'context.json').read_text('utf-8'))
    assert context['state']['operator_action_refs'][0]['receipt_id']==final['receipt_id']
    assert not set(ledger.TABLES)&context['state'].keys()


def test_http_issue_persist_restore_submit_and_independent_task_query(actions):
    service,sid,*rest=actions
    app=actions[5]
    with TestClient(app) as client:
        prefix=f'/api/v1/agent/sessions/{sid}/operator-actions'
        assert client.post(prefix+'/cards',json=proposal(actions)).status_code==401
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        issued=client.post(prefix+'/cards',json=proposal(actions))
        assert issued.status_code==200,issued.text
        card=issued.json()
        assert client.get(prefix+'/cards/'+card['card']['card_id']).json()==card
        # Control the worker in this test; real dispatch is exercised above.
        service.start=lambda _:None
        response=client.post(prefix,json=card['action'])
        assert response.status_code==200,response.text
        receipt=response.json()
        service.dispatch(receipt['receipt_id'])
        assert client.get(prefix+'/tasks/'+receipt['task_id']).json()['status']=='succeeded'
        assert client.get(prefix+'/'+receipt['receipt_id']).json()['task_id']==receipt['task_id']


@pytest.mark.parametrize('change',['params','branch','inputs','plan','identity','key','card'])
def test_forged_or_changed_action_is_not_a_grant(actions,change):
    service,sid,*_=actions
    card=service.issue(sid,proposal(actions))
    changed=copy.deepcopy(card['action'])
    if change=='params':changed['variant']['steps'][0]['params']['zero_std']='error'
    if change=='branch':changed['variant']['variant_id']='another'
    if change=='inputs':changed['inputs'][0]['data_fingerprint']='a'*64
    if change=='plan':changed['plan_revision']+=1
    if change=='identity':changed['variant']['steps'][0]['operation']['implementation_version']='2'
    if change=='key':changed['idempotency_key']='other-key'
    if change=='card':changed['card_id']=str(uuid4())
    denied('ACTION_CARD_MISMATCH' if change in ('key','card') else 'ACTION_STALE',lambda:service.submit(sid,changed))
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM operator_action').fetchone()[0]==0


def test_same_key_different_intent_and_expiration_apply_even_to_replay(actions):
    service,sid,*_=actions
    card,receipt=accepted(actions)
    changed=copy.deepcopy(card['action'])
    changed['variant']['steps'][0]['params']['zero_std']='error'
    denied('ACTION_IDEMPOTENCY_CONFLICT',lambda:service.submit(sid,changed))
    service.clock=lambda:card['card']['expires_at_ms']
    denied('ACTION_EXPIRED',lambda:service.submit(sid,card['action']))
    denied('ACTION_EXPIRED',lambda:service.submit(sid,changed))
    # Query neither extends the card nor dispatches the task.
    assert service.query(sid,receipt['receipt_id'])['status']=='accepted'
    denied('ACTION_EXPIRED',lambda:service.submit(sid,card['action']))


@pytest.mark.parametrize('change',['annotation','source','draft','recipe'])
def test_actual_mutable_content_and_plan_changes_invalidate_card(actions,change):
    service,sid,draft,cube,version,app,_,_=actions
    body=proposal(actions)
    if change=='recipe':
        recipe=service.runner.recipes.create('bound','bound',None,{'steps':[dict(op='snv',version=1,params={})]})
        body['variant']['recipe_version_id']=recipe['versions'][0]['id']
    card=service.issue(sid,body)
    if change=='annotation':
        from spectrumagent.exports.snapshots import capture
        snap=capture(service.sessions,cube,version)
        path=service.paths.snapshots/snap.snapshot_ref/'annotation.json'
        doc=json.loads(path.read_text('utf-8'));doc['regions'][0]['region_id']='changed-content'
        path.write_text(json.dumps(doc),encoding='utf-8')
    elif change=='source':
        dataset,_=service.runner.registry.get(cube)
        with open(dataset.data_path,'r+b') as stream:
            stream.write(np.float64(.51).tobytes())
    elif change=='draft':
        service.runner.drafts.update(sid,draft['draft_id'],draft['revision'],{'steps':[dict(op='snv',version=1,params={})]})
    else:
        service.runner.recipes.update_current(recipe['id'],{'steps':[dict(op='snv',version=1,params={'zero_std':'error'})]})
    denied('ACTION_STALE',lambda:service.submit(sid,card['action']))


@pytest.mark.parametrize('operation',['mnf','ica','continuum','standardize'])
def test_runtime_pending_never_treated_as_permission(actions,operation):
    service,sid,*_=actions
    params={'n_components':2} if operation in ('mnf','ica') else {'method':'vector'} if operation=='standardize' else {'method':'convex_hull'}
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,proposal(actions,steps=[step(operation,params)])))


def test_training_comparison_and_other_adapters_are_explicitly_closed(actions):
    service,sid,*_=actions
    body=proposal(actions,'operator_compare_plans');body['split_id']='some-split'
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,body))
    body=proposal(actions)
    body['variant']['steps'][0]['operation']=identity('snv',1,{},adapter='spectral_tables.preprocess')
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,body))


class Crash(BaseException):
    pass


@pytest.mark.parametrize('point',['before_accept','before_commit','after_accept','before_dispatch',
    'after_dispatch','before_business','after_business','after_member_record','before_publish'])
def test_fault_windows_preserve_original_admission_and_never_repeat_work(actions,point):
    service,sid,draft,*_=actions
    card=service.issue(sid,proposal(actions))
    def fault(stage):
        if stage==point:
            raise Crash(stage)
    service.fault=fault
    if point in ('before_accept','before_commit','after_accept'):
        with pytest.raises(Crash):
            service.submit(sid,card['action'])
    else:
        receipt=service.submit(sid,card['action'])
        with pytest.raises(Crash):
            service.dispatch(receipt['receipt_id'])
    fresh=OperatorActions(service.runner,service.sessions,clock=service.clock)
    with connect_database(service.database) as db:
        count=db.execute('SELECT COUNT(*) FROM operator_action').fetchone()[0]
        before=db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]
    if point in ('before_accept','before_commit'):
        assert count==0 and before==0
        receipt=fresh.submit(sid,card['action'])
    else:
        assert count==1
        receipt=fresh.by_card(sid,card['card']['card_id'])
    if point in ('after_dispatch','before_business'):
        assert receipt['status'] in ('running','needs_reconciliation') and before==0
        fresh.reconcile(receipt['receipt_id'],interrupted=True)
        assert fresh.query(sid,receipt['receipt_id'])['status']=='needs_reconciliation'
        fresh.dispatch(receipt['receipt_id'])
    elif point in ('after_business','after_member_record','before_publish'):
        assert receipt['status']=='succeeded' and before==1
        fresh.dispatch(receipt['receipt_id'])
    else:
        assert receipt['status']=='accepted'
        assert fresh.recover()==[receipt['receipt_id']]
        fresh.dispatch(receipt['receipt_id'])
        assert fresh.query(sid,receipt['receipt_id'])['status']=='succeeded'
    with connect_database(service.database) as db:
        final=db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]
    assert final==(0 if point in ('after_dispatch','before_business') else 1)


def test_add_atomic_rollback_and_post_commit_recovery(actions):
    service,sid,draft,*_=actions
    card=service.issue(sid,proposal(actions,'operator_add_to_plan'))
    def fail(stage):
        if stage=='before_commit':raise Crash()
    service.fault=fail
    with pytest.raises(Crash):service.submit(sid,card['action'])
    assert service.runner.drafts.get(sid,draft['draft_id'])['revision']==1
    def fail_after(stage):
        if stage=='after_accept':raise Crash()
    service.fault=fail_after
    with pytest.raises(Crash):service.submit(sid,card['action'])
    fresh=OperatorActions(service.runner,service.sessions,clock=service.clock)
    receipt=fresh.by_card(sid,card['card']['card_id'])
    assert receipt['status']=='succeeded' and receipt['plan_revision']==2
    assert fresh.submit(sid,card['action'])==receipt
    assert service.runner.drafts.get(sid,draft['draft_id'])['revision']==2


def test_business_failure_retains_failed_and_successful_members_without_repeat(actions,monkeypatch):
    service,sid,*_=actions
    body=proposal(actions,'operator_compare_plans')
    body['variants'][1]['steps']=[step('pca',{'n_components':2})]
    card=service.issue(sid,body)
    receipt=service.submit(sid,card['action'])
    def broken_fit(*args,**kwargs):
        raise DataError('PCA_NUMERICAL_FAILURE','故障注入：实际拟合阶段失败')
    monkeypatch.setattr('spectrumagent.preprocess.run.fit_pca',broken_fit)
    service.dispatch(receipt['receipt_id'])
    final=service.query(sid,receipt['receipt_id'])
    assert final['status']=='failed'
    assert [m['status'] for m in final['members']]==['succeeded','failed']
    assert all(m['run_id'] and m['operation_id'] for m in final['members'])
    assert final['members'][1]['error']
    service.dispatch(receipt['receipt_id'])
    assert service.submit(sid,card['action'])==final
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==2
    folder=service.paths.product_root/final['evidence_directory']
    events=(folder/'events.jsonl').read_text('utf-8')
    assert 'member_failed' in events and 'member_succeeded' in events


def test_interrupted_compare_does_not_repeat_successful_member_or_invent_pending_run(actions):
    service,sid,*_=actions
    card,receipt=accepted(actions,'operator_compare_plans')
    def fail(stage):
        if stage=='after_member_record':raise Crash()
    service.fault=fail
    with pytest.raises(Crash):service.dispatch(receipt['receipt_id'])
    fresh=OperatorActions(service.runner,service.sessions,clock=service.clock)
    result=fresh.query(sid,receipt['receipt_id'])
    assert result['status']=='needs_reconciliation'
    assert [m['status'] for m in result['members']]==['succeeded','pending']
    assert result['members'][1]['run_id'] is None
    fresh.recover();fresh.dispatch(receipt['receipt_id'])
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==1


def test_file_publication_failure_is_db_first_and_does_not_dispatch(actions,monkeypatch):
    service,sid,*_=actions
    from spectrumagent.actions import evidence
    original=evidence.atomic_json
    def failure(path,value):
        if path.name=='receipt.json':raise OSError('unavailable output')
        return original(path,value)
    monkeypatch.setattr(evidence,'atomic_json',failure)
    card=service.issue(sid,proposal(actions))
    denied('ACTION_OUTPUT_UNAVAILABLE',lambda:service.submit(sid,card['action']))
    with connect_database(service.database) as db:
        row=db.execute('SELECT action_id,status FROM operator_action').fetchone()
        assert row[1]=='accepted'
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==0
    denied('ACTION_OUTPUT_UNAVAILABLE',lambda:service.dispatch(row[0]))
    monkeypatch.setattr(evidence,'atomic_json',original)
    assert service.by_card(sid,card['card']['card_id'])['receipt_id']==row[0]
    service.dispatch(row[0])
    assert service.query(sid,row[0])['status']=='succeeded'


def test_cross_project_and_session_cards_receipts_and_tasks_are_isolated(actions,tmp_path):
    service,sid,draft,cube,version,app,*_=actions
    card,receipt=accepted(actions)
    other=app.state.agent_sessions.create()['id']
    denied('ACTION_CARD_MISMATCH',lambda:service.submit(other,card['action']))
    denied('ACTION_SCOPE_MISMATCH',lambda:service.query(other,receipt['receipt_id']))
    project=projects.Projects(service.database).create('另一个动作项目',output_root=str(tmp_path/'other'))['id']
    with projects.bind(project):
        denied('ACTION_SCOPE_MISMATCH',lambda:service.submit(sid,card['action']))
        denied('ACTION_SCOPE_MISMATCH',lambda:service.query(sid,receipt['receipt_id']))
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        prefix=f'/api/v1/agent/sessions/{other}/operator-actions'
        assert client.get(prefix+'/tasks/'+receipt['task_id']).json()['error']=='ACTION_SCOPE_MISMATCH'
        assert client.get(prefix+'/cards/'+card['card']['card_id']).json()['error']=='ACTION_CARD_MISMATCH'


def test_acceptance_rechecks_source_and_time_at_actual_commit_boundary(actions):
    service,sid,*_=actions
    card=service.issue(sid,proposal(actions))
    def expire(stage):
        if stage=='before_accept':service.clock=lambda:card['card']['expires_at_ms']
    service.fault=expire
    denied('ACTION_EXPIRED',lambda:service.submit(sid,card['action']))
    service.clock=lambda:100000
    def change(stage):
        if stage=='before_accept':
            dataset,_=service.runner.registry.get(actions[3])
            with open(dataset.data_path,'r+b') as stream:stream.write(np.float64(.33).tobytes())
    service.fault=change
    denied('ACTION_STALE',lambda:service.submit(sid,card['action']))
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM operator_action').fetchone()[0]==0


def launch(env,mode,payload,target, *, gate='-',ready='-',crash='-'):
    service,sid,*_=env
    with connect_database(service.database) as db:project=projects.current(db)
    script=Path(__file__).parent/'fixtures/operator_action_process.py'
    command=[sys.executable,str(script),str(service.paths.root),project,sid,mode,str(payload),str(target),str(gate),str(ready),crash]
    child_env={**os.environ,'PYTHONUTF8':'1','PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src-python')+';'+str(Path(__file__).resolve().parents[1])}
    return subprocess.Popen(command,env=child_env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)


def wait_process(process,expected=0):
    output=process.communicate(timeout=45)[0].decode('utf-8',errors='replace')
    assert process.returncode==expected,output


def test_actual_two_process_duplicate_admission_and_dispatch_claim(actions,tmp_path):
    service,sid,*_=actions
    card=service.issue(sid,proposal(actions))
    payload=tmp_path/'action.json';payload.write_text(json.dumps(card['action']),encoding='utf-8')
    gate=tmp_path/'gate'
    targets=[tmp_path/f'result-{i}.json' for i in range(2)]
    ready=[tmp_path/f'ready-{i}' for i in range(2)]
    workers=[launch(actions,'submit',payload,targets[i],gate=gate,ready=ready[i]) for i in range(2)]
    try:
        deadline=time.monotonic()+30
        while not all(r.is_file() for r in ready):
            assert time.monotonic()<deadline
            assert all(w.poll() is None for w in workers)
            time.sleep(.02)
        assert len({r.read_text() for r in ready})==2
        gate.write_text('start',encoding='utf-8')
        for worker in workers:wait_process(worker)
    finally:
        for worker in workers:
            if worker.poll() is None:worker.kill();worker.wait()
    records=[json.loads(t.read_text('utf-8')) for t in targets]
    assert records[0]['pid']!=records[1]['pid'] and all(r['pid']!=os.getpid() for r in records)
    assert records[0]['value']==records[1]['value']
    identifier=records[0]['value']['receipt_id']
    dispatched=[launch(actions,'dispatch',identifier,tmp_path/f'dispatch-{i}.json') for i in range(2)]
    for worker in dispatched:wait_process(worker)
    final=service.query(sid,identifier)
    assert final['status']=='succeeded'
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM operator_action').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==1
        stages=[r[0] for r in db.execute('SELECT stage FROM operator_action_event WHERE action_id=?',(identifier,))]
        assert stages.count('dispatched')==1


@pytest.mark.parametrize('point',['after_accept','after_dispatch','before_business','after_business','before_publish'])
def test_actual_process_exit_and_new_process_reconciliation(actions,tmp_path,point):
    service,sid,*_=actions
    card=service.issue(sid,proposal(actions))
    if point=='after_accept':
        payload=tmp_path/'action.json';payload.write_text(json.dumps(card['action']),encoding='utf-8')
        worker=launch(actions,'submit',payload,tmp_path/'lost.json',crash=point)
    else:
        receipt=service.submit(sid,card['action'])
        worker=launch(actions,'dispatch',receipt['receipt_id'],tmp_path/'lost.json',crash=point)
    wait_process(worker,73)
    receipt=service.by_card(sid,card['card']['card_id'])
    target=tmp_path/'recovered.json'
    recovery=launch(actions,'recover',receipt['receipt_id'],target)
    wait_process(recovery)
    recovered=json.loads(target.read_text('utf-8'))
    assert recovered['pid']!=worker.pid
    value=recovered['value']
    if point=='after_accept':
        assert value['queued']==[receipt['receipt_id']] and value['receipt']['status']=='accepted'
    elif point in ('after_dispatch','before_business'):
        assert value['queued']==[] and value['receipt']['status']=='needs_reconciliation'
    else:
        assert value['queued']==[] and value['receipt']['status']=='succeeded'
        service.dispatch(receipt['receipt_id'])
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==(1 if point in ('after_business','before_publish') else 0)


@pytest.mark.parametrize('at,valid',[('before',False),('issued',True),('last',True),('expires',False)])
def test_exact_card_time_boundaries(actions,at,valid):
    service,sid,*_=actions
    card=service.issue(sid,proposal(actions))
    value={'before':card['card']['issued_at_ms']-1,'issued':card['card']['issued_at_ms'],
           'last':card['card']['expires_at_ms']-1,'expires':card['card']['expires_at_ms']}[at]
    service.clock=lambda:value
    if valid:assert service.submit(sid,card['action'])['status']=='accepted'
    else:denied('ACTION_EXPIRED',lambda:service.submit(sid,card['action']))


@pytest.mark.parametrize('field',['tool','handler','server_project_id','expires_at_ms'])
def test_http_rejects_client_authority_fields_without_echo(actions,field):
    service,sid,*_=actions
    app=actions[5]
    card=service.issue(sid,proposal(actions))
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        prefix=f'/api/v1/agent/sessions/{sid}/operator-actions'
        body=card['action']|{field:'secret-client-authority'}
        response=client.post(prefix,json=body)
        assert response.status_code==400 and response.json()['error']=='ACTION_INVALID'
        assert 'secret-client-authority' not in response.text


def test_only_real_input_facts_can_clear_runtime_conditions(actions):
    service,sid,draft,cube,*_=actions
    dataset,_=service.runner.registry.get(cube)
    with open(dataset.data_path,'r+b') as stream:
        stream.write(np.full(actions[6].shape,.5,dtype=np.float64).tobytes())
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,proposal(actions,steps=[step('snv',{'zero_std':'error'})])))
    body=proposal(actions,steps=[step('sg_smooth',{'window':9,'polyorder':2})])
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,body))
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,proposal(actions,steps=[step('pca',{'n_components':7})])))
    # No measured intermediate matrix exists at admission; do not copy the raw
    # finite-row count onto PCA after an earlier transform.
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,proposal(actions,steps=[step(),step('pca',{'n_components':2})])))
    card,receipt=accepted(actions)
    service.dispatch(receipt['receipt_id'])
    assert service.query(sid,receipt['receipt_id'])['status']=='succeeded'


def test_pca_fits_only_after_durable_acceptance_and_query_never_fits(actions,monkeypatch):
    service,sid,*_=actions
    from spectrumagent.preprocess import run
    original=run.fit_pca
    calls=[]
    def fit(*args,**kwargs):
        with connect_database(service.database) as db:
            row=db.execute('SELECT action_id,status FROM operator_action').fetchone()
            assert row[1]=='running'
        folder=service.paths.product_root/'actions'/row[0]
        assert (folder/'intent.json').is_file() and (folder/'receipt.json').is_file()
        calls.append(row[0])
        return original(*args,**kwargs)
    monkeypatch.setattr(run,'fit_pca',fit)
    card,receipt=accepted(actions,steps=[step('pca',{'n_components':2})])
    assert calls==[]
    service.dispatch(receipt['receipt_id'])
    assert len(calls)==1
    assert service.query(sid,receipt['receipt_id'])['status']=='succeeded'
    service.query(sid,receipt['receipt_id']);service.submit(sid,card['action'])
    assert len(calls)==1


def test_baseline_still_performs_real_b01_scale(actions):
    service,sid,draft,cube,*_=actions
    dataset,_=service.runner.registry.get(cube)
    with open(dataset.data_path,'r+b') as stream:stream.write((actions[6]*1000).tobytes())
    header=Path(dataset.header_path)
    with header.open('a',encoding='utf-8') as stream:stream.write('\nscale factor = 1000\n')
    body=proposal(actions)
    body['variant']=dict(variant_id='baseline',baseline=True,recipe_version_id=None,steps=[])
    card=service.issue(sid,body);receipt=service.submit(sid,card['action'])
    service.dispatch(receipt['receipt_id'])
    final=service.query(sid,receipt['receipt_id'])
    assert final['status']=='succeeded'
    run=service.runner.get(final['members'][0]['run_id'])
    report=json.loads((service.paths.artifact_root/next(a['relative_path'] for a in run['artifacts'] if a['kind']=='report')).read_text('utf-8'))
    assert report['steps']==[] and report['b01']['meta']['branch']=='scale'
    np.testing.assert_allclose(ReportReplay(report).apply((actions[6]*1000).reshape(-1,6)),actions[6].reshape(-1,6))


def test_active_actions_block_lifecycle_and_completed_receipts_survive_move_and_archive(actions,tmp_path):
    service,sid,*_=actions
    app=actions[5]
    card,receipt=accepted(actions)
    with connect_database(service.database) as db:
        db.execute("UPDATE operator_action SET status='running',executor=? WHERE action_id=?",(service.executor,receipt['receipt_id']))
    denied('SESSION_BUSY',lambda:app.state.agent_sessions.archive(sid))
    with connect_database(service.database) as db:project=projects.current(db)
    manager=projects.Projects(service.database)
    preview=manager.deletion_preview(project)
    denied('PROJECT_BUSY',lambda:manager.delete(project,preview['name'],preview['confirmation_token']))
    denied('PROJECT_BUSY',lambda:set_project_paths(service.paths,project,'',str(tmp_path/'busy-move')))
    with connect_database(service.database) as db:
        db.execute("UPDATE operator_action SET status='accepted',executor=NULL WHERE action_id=?",(receipt['receipt_id'],))
    service.dispatch(receipt['receipt_id'])
    final=service.query(sid,receipt['receipt_id'])
    set_project_paths(service.paths,project,'',str(tmp_path/'moved'))
    assert service.query(sid,receipt['receipt_id'])==final
    assert (service.paths.product_root/final['evidence_directory']/'intent.json').is_file()
    denied('ACTION_STALE',lambda:service.submit(sid,card['action']))
    app.state.agent_sessions.archive(sid)
    assert service.query(sid,receipt['receipt_id'])==final
    denied('ACTION_SCOPE_MISMATCH',lambda:service.submit(sid,card['action']))


def test_configured_output_loss_has_no_default_location_fallback(actions,tmp_path):
    service,sid,*_=actions
    card=service.issue(sid,proposal(actions))
    root=service.paths.product_root
    hidden=root.with_name(root.name+'-offline')
    root.rename(hidden)
    try:
        denied('ACTION_OUTPUT_UNAVAILABLE',lambda:service.submit(sid,card['action']))
        assert not (service.paths.root/'actions').exists()
        with connect_database(service.database) as db:
            assert db.execute('SELECT COUNT(*) FROM operator_action').fetchone()[0]==0
    finally:
        hidden.rename(root)


def test_actual_same_fixed_key_is_namespaced_by_project_and_session(actions,tmp_path,monkeypatch):
    service,sid,*_=actions
    app=actions[5]
    first,receipt=accepted(actions)
    with connect_database(service.database) as db:first_project=projects.current(db)
    from test_project_storage import annotated
    from uuid import UUID
    second_project=projects.Projects(service.database).create('键命名空间',output_root=str(tmp_path/'keys'))['id']
    with projects.bind(second_project):
        (tmp_path/'other-inputs').mkdir()
        cube,saved,_,_=annotated(app,tmp_path/'other-inputs',second_project,reflectance=True)
        second_sid=app.state.agent_sessions.create(project_id=second_project)['id']
        draft=service.runner.drafts.create(second_sid)
        second_env=(service,second_sid,draft,cube,saved['id'])
        generated=iter([uuid4(),UUID(first['card']['idempotency_key'])])
        with monkeypatch.context() as patch:
            patch.setattr('spectrumagent.actions.service.uuid4',lambda:next(generated))
            second=service.issue(second_sid,proposal(second_env))
        assert second['card']['idempotency_key']==first['card']['idempotency_key']
        other=service.submit(second_sid,second['action'])
        assert other['receipt_id']!=receipt['receipt_id']
        assert service.query(second_sid,other['receipt_id'])['project_id']==second_project
    with projects.bind(first_project):
        assert service.query(sid,receipt['receipt_id'])['project_id']==first_project
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM operator_action WHERE idempotency_key=?',(first['card']['idempotency_key'],)).fetchone()[0]==2


def test_existing_business_confirmation_is_bound_consumed_and_not_bypassed(actions):
    service,sid,draft,*_=actions
    card,receipt=accepted(actions)
    member=receipt['members'][0]
    assert member['confirmation_id'] and member['recipe_version_id']
    with connect_database(service.database) as db:
        row=db.execute('SELECT status,accepted_submission_ref,input_fingerprints,authorization_source FROM recipe_execution_confirmation WHERE confirmation_id=?',
                       (member['confirmation_id'],)).fetchone()
        assert row[0]=='valid' and row[1] is None and actions[3] in json.loads(row[2])
        assert row[3]=='ui_operator_action:'+receipt['receipt_id']
    service.dispatch(receipt['receipt_id'])
    with connect_database(service.database) as db:
        row=db.execute('SELECT status,accepted_submission_ref FROM recipe_execution_confirmation WHERE confirmation_id=?',(member['confirmation_id'],)).fetchone()
        assert tuple(row)==('accepted',receipt['receipt_id'])
    assert service.runner.drafts.get(sid)['draft_id']==draft['draft_id']
    assert service.runner.drafts.get(sid)['revision']==draft['revision']


def test_invalidated_existing_execution_confirmation_cannot_compute(actions):
    service,sid,*_=actions
    _,receipt=accepted(actions)
    with connect_database(service.database) as db:
        db.execute("UPDATE recipe_execution_confirmation SET status='invalid' WHERE confirmation_id=?",(receipt['members'][0]['confirmation_id'],))
    service.dispatch(receipt['receipt_id'])
    result=service.query(sid,receipt['receipt_id'])
    assert result['status']=='failed' and result['members'][0]['error']['error']=='RECIPE_CONFIRMATION_STALE'
    with connect_database(service.database) as db:assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==0


def test_actual_compare_process_crash_retains_first_success_and_pending_branch(actions,tmp_path):
    service,sid,*_=actions
    _,receipt=accepted(actions,'operator_compare_plans')
    worker=launch(actions,'dispatch',receipt['receipt_id'],tmp_path/'lost.json',crash='after_member_record')
    wait_process(worker,73)
    target=tmp_path/'recovery.json'
    fresh=launch(actions,'recover',receipt['receipt_id'],target)
    wait_process(fresh)
    record=json.loads(target.read_text('utf-8'))['value']
    assert record['queued']==[] and record['receipt']['status']=='needs_reconciliation'
    assert [m['status'] for m in record['receipt']['members']]==['succeeded','pending']
    retry=launch(actions,'dispatch',receipt['receipt_id'],tmp_path/'no-repeat.json')
    wait_process(retry)
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM preprocess_run').fetchone()[0]==1


def test_multiple_fixed_sources_are_prechecked_and_each_branch_uses_original_input(actions,tmp_path):
    service,sid,draft,cube,version,app,values,doc=actions
    from spectral.io import envi
    folder=tmp_path/'second-source';folder.mkdir()
    second_values=values*.5
    envi.save_image(str(folder/'second.hdr'),second_values,dtype=np.float64,ext='.dat',metadata={'wavelength':list(range(1000,1060,10))})
    second=str(service.runner.registry.import_path(str(folder/'second.hdr'),raw=True).datasets[0].id)
    document=copy.deepcopy(doc);document['cube_id']=second
    second_version=service.sessions.import_external(second,document)['id']
    body=proposal(actions,'operator_compare_plans')
    body['inputs'].append(dict(cube_id=second,annotation_version_id=second_version))
    card=service.issue(sid,body)
    changed=copy.deepcopy(card['action']);changed['inputs'].reverse()
    denied('ACTION_STALE',lambda:service.submit(sid,changed))
    receipt=service.submit(sid,card['action'])
    service.dispatch(receipt['receipt_id'])
    result=service.query(sid,receipt['receipt_id'])
    assert result['status']=='succeeded' and len(result['members'])==4
    assert {(m['resource_id'],m['variant_id']) for m in result['members']}=={(r,v) for r in (cube,second) for v in ('baseline','processed')}
    assert len({m['run_id'] for m in result['members']})==4


def test_legacy_business_read_cannot_bypass_action_project_ownership(actions,tmp_path):
    service,sid,*_=actions
    _,receipt=accepted(actions)
    from spectrumagent.preprocess import submissions
    other=projects.Projects(service.database).create('旧查询隔离',output_root=str(tmp_path/'legacy-read'))['id']
    with projects.bind(other):
        denied('OPERATION_NOT_FOUND',lambda:submissions.get(service.database,receipt['task_id'],sid))


def test_action_requires_explicit_configured_project_directory(image):
    app,cube,version,*_=image
    service=app.state.operator_actions
    sid=app.state.agent_sessions.create()['id']
    draft=service.runner.drafts.create(sid)
    denied('ACTION_OUTPUT_UNAVAILABLE',lambda:service.issue(sid,proposal((service,sid,draft,cube,version))))
    assert not (service.paths.root/'actions').exists()


def test_action_execution_copy_is_read_only_and_original_recipe_stays_editable(actions):
    service,sid,*_=actions
    original=service.runner.recipes.create('original','original',None,{'steps':[dict(op='snv',version=1,params={})]})
    body=proposal(actions);body['variant']['recipe_version_id']=original['versions'][0]['id']
    card=service.issue(sid,body);receipt=service.submit(sid,card['action'])
    with connect_database(service.database) as db:
        recipe=db.execute('SELECT recipe_id FROM preprocess_recipe_version WHERE id=?',(receipt['members'][0]['recipe_version_id'],)).fetchone()[0]
    denied('RECIPE_EXECUTION_READ_ONLY',lambda:service.runner.recipes.update_current(recipe,{'steps':[]}))
    # Accepted tasks use their fixed copy, independent of later library edits.
    service.runner.recipes.update_current(original['id'],{'steps':[]})
    service.dispatch(receipt['receipt_id'])
    assert service.query(sid,receipt['receipt_id'])['status']=='succeeded'
    denied('ACTION_STALE',lambda:service.submit(sid,card['action']))


def test_unknown_execution_allows_archive_and_delete_but_still_blocks_move(actions,tmp_path):
    service,sid,*_=actions
    app=actions[5]
    _,receipt=accepted(actions)
    def fault(stage):
        if stage=='before_business':raise Crash()
    service.fault=fault
    with pytest.raises(Crash):service.dispatch(receipt['receipt_id'])
    assert service.query(sid,receipt['receipt_id'])['status']=='needs_reconciliation'
    with connect_database(service.database) as db:project=projects.current(db)
    denied('PROJECT_BUSY',lambda:set_project_paths(service.paths,project,'',str(tmp_path/'unknown-move')))
    original=service.query(sid,receipt['receipt_id'])
    assert app.state.agent_sessions.archive(sid)['archived']
    assert service.query(sid,receipt['receipt_id'])==original
    manager=projects.Projects(service.database)
    preview=manager.deletion_preview(project)
    assert manager.delete(project,preview['name'],preview['confirmation_token'])['deleted']


def test_undispatched_action_does_not_block_removal_or_restart_after_deletion(actions):
    service,sid,*_=actions
    app=actions[5]
    _,receipt=accepted(actions)
    original=service.query(sid,receipt['receipt_id'])
    assert app.state.agent_sessions.archive(sid)['archived']
    assert service.query(sid,receipt['receipt_id'])==original
    denied('ACTION_SCOPE_MISMATCH',lambda:service.dispatch(receipt['receipt_id']))
    with connect_database(service.database) as db:project=projects.current(db)
    manager=projects.Projects(service.database)
    preview=manager.deletion_preview(project)
    assert manager.delete(project,preview['name'],preview['confirmation_token'])['deleted']
    worker=service.start(receipt['receipt_id'])
    worker.join(timeout=5)
    assert not worker.is_alive()
    with connect_database(service.database) as db:
        assert not db.execute('SELECT 1 FROM operator_action WHERE action_id=?',(receipt['receipt_id'],)).fetchone()


def test_catalog_null_without_reasons_is_not_an_admission_grant(actions,monkeypatch):
    from spectrumagent.actions import image as action_image
    original=action_image.describe
    def incomplete(*args,**kwargs):
        row=original(*args,**kwargs)
        row['capabilities']['execute'].update(applicable=None,reasons=[],pending=[])
        return row
    monkeypatch.setattr(action_image,'describe',incomplete)
    service,sid,*_=actions
    denied('ACTION_REQUIREMENT_UNMET',lambda:service.issue(sid,proposal(actions)))
    with connect_database(service.database) as db:
        assert db.execute('SELECT COUNT(*) FROM operator_action_card').fetchone()[0]==0
