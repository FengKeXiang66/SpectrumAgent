"""Controlled service boundaries. Only mocks may reach a numerical or model endpoint."""
import json
import sqlite3
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database, guarded_by
from spectrumagent.agent import goals, instructions, session_migrations
from spectrumagent.agent.execution import RequestControl
from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.state import AgentStore, StateMachine
from spectrumagent.data import DataError
from spectrumagent.experiments.admission import Submission, TaskClaim
from test_model_planning import ScriptedModel, owner, run, tool, end


@pytest.fixture(scope='module')
def application(tmp_path_factory):
    # One isolated app and a fresh session per test. No fixture touches a desktop root.
    from backend.paths import AppPaths
    from backend.identity import EngineIdentity
    from spectrumagent.api.registry import DatasetRegistry
    from spectrumagent.projects import Projects
    from spectrumagent.app import create_app
    from spectrumagent.storage import guard
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(guard,'_guards',{})
        patch.setattr(guard,'_current',None)
        paths = AppPaths(tmp_path_factory.mktemp('g')/'app')
        paths.create_directories()
        DatasetRegistry(paths.database)
        session_migrations.initialize(paths.database)
        Projects(paths.database).create('默认项目')
        identity=EngineIdentity()
        app=create_app(paths,identity)
        app.state.testing_identity=identity
        yield app
        for instance in guard._guards.values():
            instance.close()


def uid():
    return str(uuid4())


@pytest.fixture
def env(application, owner):
    history = SessionHistory(application.state.agent_sessions)
    project = instructions.describe(history,owner)['project_id']
    def payload(text='不要再试 SVM', mode='revise'):
        state = instructions.describe(history,owner)
        return dict(project_id=project, request_id=uid(), goal_id=state['goal_id'],
                    goal_version=state['goal_version'], mode=mode, content=text)
    def change():
        assert instructions.accept(history, owner, payload()) == ('effective',False)
    return SimpleNamespace(h=history, p=payload, change=change, sid=owner, db=history.database,
                           registry=application.state.agent_tools, app=application)


def test_queue_http_and_replay(env):
    app, sid = env.app, env.sid
    model = ScriptedModel(ChatResult(content='SG 是局部多项式平滑。',finish_reason='stop'),
                          tool(goals.TOOL, dict(intent='revise')))
    app.state.agent_llm_factory = lambda _:model
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer ' + app.state.testing_identity.token
        url = '/api/v1/agent/sessions/'+sid+'/instructions'
        post = lambda body:client.post(url,json=body)
        assert client.get(url).json()['goal_version']==0
        data = env.p('建立分类方案')
        assert post(data).json()['goal_version']==1
        assert post(data).json()['goal_version']==1 and not model.requests
        assert post(dict(data, content='不同')).status_code==409
        assert post(dict(data, request_id=uid())).json()['receipt']=='conflict'
        assert post(dict(env.p(), project_id=uid())).status_code in (404,409)
        q = env.p('SG 平滑做什么','message')
        assert post(q).json()['receipt']=='accepted'
        assert post(q).json()['receipt']=='processed'
        assert len(model.requests)==1 and client.get(url).json()['goal_version']==1
        r = env.p(mode='message')
        assert post(r).json()['receipt']=='accepted'
        state = client.get(url).json()
        assert state['goal_version']==2 and state['constraints']==[r['content']]
        assert len(model.requests)==2 and not state['paused']
        assert all([t['function']['name'] for t in names]==[goals.TOOL] for _,names in model.requests)


def test_inline_goal_and_ordinary(env):
    assert run(env.app,env.sid,'SG 平滑做什么',ScriptedModel(end()))[-1][0]=='done'
    assert env.p()['goal_version']==0
    model = ScriptedModel(tool(goals.TOOL, dict(intent='revise')))
    events = run(env.app,env.sid,'跨回合比较分类器',model)
    assert env.p()['goal_version']==1, events
    model = ScriptedModel(end())
    run(env.app,env.sid,'解释误差',model)
    assert '跨回合比较分类器' in str(model.requests[0][0])
    with pytest.raises(DataError):
        env.registry.invoke(goals.TOOL,dict(intent='revise'))


def test_two_messages_clarification_restart_and_isolation(env):
    sid,h = env.sid, env.h
    other = h.service.create()['id']
    a,b = env.p(mode='message'),env.p('仅用训练集','message')
    for data in (a,b):
        assert instructions.accept(h,sid,data)==('accepted',True)
    assert instructions.describe(h,other)['instructions']==[]
    model = ScriptedModel(*(tool(goals.TOOL,dict(intent='revise')) for _ in range(2)))
    instructions.drain(h,sid,lambda _:model,lambda:env.registry)
    assert a['content'] in str(model.requests[1][0])
    assert env.p()['goal_version']==2
    with pytest.raises(DataError):
        instructions.accept(h,other,env.p())
    instructions.accept(h,sid,env.p('换一下','message'))
    instructions.drain(h,sid,lambda _:ScriptedModel(tool(goals.TOOL,dict(intent='clarify'))),lambda:env.registry)
    assert instructions.describe(h,sid)['paused']
    with pytest.raises(DataError):
        h.start(sid,dict(content='old'))
    instructions.accept(h,sid,env.p('保持','keep'))
    data = env.p(mode='message')
    instructions.accept(h,sid,data)
    assert instructions.take(h,sid)
    with connect_database(env.db) as db:
        instructions.recover(db,uid())
    assert instructions.accept(h,sid,data)==('interrupted',False)
    instructions.drain(h,sid,lambda _:pytest.fail(),lambda:env.registry)
    assert env.p()['goal_version']==2


def test_model_send_response_and_dispatch(env):
    sid,h = env.sid, env.h
    rid,_ = h.start(sid,dict(content='比较 SVM'))
    control = RequestControl(rid)
    control.goal = goals.load(env.db,sid,rid)
    tools = ScopedToolRegistry(env.registry,h.service,sid,request_id=rid)
    tools.control = control
    tools._invoke_project = Mock()
    svm = tool('experiments.draft_update',dict(model=dict(kind='svm')))
    def redirect(_):
        env.change()
        return svm
    model = ScriptedModel(redirect)
    machine = StateMachine(AgentStore(env.db),sid,model,tools)
    machine.control = control
    def plan():
        chat = machine._chat([dict(role='user',content='比较 SVM')],[])
        try:
            next(chat)
        except StopIteration as done:
            for call in done.value.tool_calls:
                tools.invoke(call.name, json.loads(call.arguments_json))
    for operation in (plan, plan, lambda:tools.invoke(svm.tool_calls[0].name,{'model':{'kind':'svm'}})):
        with pytest.raises(goals.Obsolete):
            operation()
    assert len(model.requests)==1
    tools._invoke_project.assert_not_called()
    h.finish(sid,rid,'interrupted',False)
    with pytest.raises(DataError,match='.*') as error:
        h.start(sid,dict(recover_request_id=rid))
    assert error.value.code=='GOAL_CHANGED'


def test_serial_commit_and_claim(env):
    sid,h = env.sid,env.h
    rid,_ = h.start(sid,dict(content='SVM'))
    binding = goals.load(env.db,sid,rid)
    control = RequestControl(rid)
    control.goal = binding
    from spectrumagent.agent.step_plan import StepRequest
    request = StepRequest(sid,None,control=control)
    submission = Submission(sid,'experiment',binding.project,binding.project,None,request,None)
    first, second = [TaskClaim(submission,uid(),1,1.) for _ in range(2)]
    with connect_database(env.db) as db:
        db.execute('CREATE TABLE test_writes (name TEXT)')
        for task in (first,second):
            submission.enqueue(db,task.task_id)
    first.start(claim=True)
    ready,release = Event(), Event()
    def write():
        with guarded_by(binding), connect_database(env.db) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO test_writes VALUES ('earlier')")
            ready.set()
            assert release.wait(5)
    worker = Thread(target=write)
    worker.start()
    assert ready.wait(5)
    data=env.p()
    contender=Thread(target=instructions.accept,args=(h,sid,data))
    contender.start()
    release.set()
    worker.join(5)
    contender.join(5)
    assert env.p()['goal_version']==1
    with pytest.raises(goals.Obsolete), guarded_by(binding), connect_database(env.db) as db:
        db.execute("INSERT INTO test_writes VALUES ('stale')")
    with pytest.raises(goals.Obsolete), connect_database(env.db) as db:
        submission.enqueue(db,uid())
    engine=Mock()
    for task,claim in ((first,False),(second,True)):
        with pytest.raises(DataError) as error:
            task.start(claim=claim)
            engine()
        assert error.value.code=='GOAL_CHANGED'
    engine.assert_not_called()
    with connect_database(env.db) as db:
        assert db.execute('SELECT * FROM test_writes').fetchall()==[('earlier',)]
        assert db.execute("SELECT state FROM agent_goal_task WHERE session_id=?",(sid,)).fetchall()==[('obsolete',)]*2


def test_upgrade():
    db=sqlite3.connect(':memory:')
    db.execute('CREATE TABLE agent_session(id TEXT PRIMARY KEY, created_at TEXT)')
    db.execute("INSERT INTO agent_session VALUES ('old','before')")
    db.execute('CREATE TABLE agent_request_read(session_id TEXT, request_id TEXT, round_id TEXT)')
    session_migrations.migrate(db)
    session_migrations.migrate(db)
    assert goals.latest(db,'old')==(None,0,{})
    assert db.execute('SELECT session_id FROM agent_session_scope').fetchone()==('old',)
    db.close()

def test_question_does_not_cancel_task_or_consume_review(env):
    h,sid = env.h,env.sid
    rid,_=h.start(sid,dict(content='比较模型'))
    binding=goals.load(env.db,sid,rid)
    task = uid()
    with connect_database(env.db) as db:
        goals.enqueue(db,task,'experiment',binding)
        db.execute("INSERT INTO experiment_confirmation VALUES(?,?,?,?)",(sid,'experiment',1,'review'))
    q=env.p('SG 平滑做什么','message')
    instructions.accept(h,sid,q)
    with pytest.raises(goals.Obsolete),guarded_by(binding),connect_database(env.db) as db:
        db.execute("DELETE FROM experiment_confirmation WHERE session_id=?",(sid,))
    model = ScriptedModel(end())
    instructions.drain(h,sid,lambda _:model,lambda:env.registry)
    binding.check()
    goals.start_task(binding,task,claim=True)
    goals.start_task(binding,task)
    with connect_database(env.db) as db:
        assert db.execute('SELECT plan_id FROM experiment_confirmation WHERE session_id=?',(sid,)).fetchone()==('review',)
    env.change()
    with connect_database(env.db) as db:
        assert db.execute('SELECT state FROM agent_goal_task WHERE task_id=?',(task,)).fetchone()==('started',)
        assert not db.execute('SELECT * FROM experiment_confirmation WHERE session_id=?',(sid,)).fetchone()
    h.finish(sid,rid,'interrupted',False)


def test_receipt_not_consent_and_stop_is_separate(env):
    sid,h=env.sid,env.h
    store = AgentStore(env.db)
    plan = store.new_round(sid,'比较分类器',[dict(id='call',name='experiments.draft_update',
        arguments=dict(model=dict(kind='svm')))],'plan_check')
    store.preflight(sid, plan_id=plan['id'])
    env.change()
    with pytest.raises(DataError):
        store.preflight(sid, plan_id=plan['id'])
    machine=SimpleNamespace(tools=object(),message=lambda **_: iter(()))
    rid=uid()
    lease=h.execute(sid,dict(content='解释'),lambda _:machine,rid)
    engine=env.registry.experiment_dialogue.tasks
    from spectrumagent.execution_owner import EXECUTOR
    task=uid()
    row=dict(task_id=task,session_id=sid,revision=1,status='queued',cancel=Event(),cancel_requested=False,
             _project=env.p()['project_id'],_executor=EXECUTOR,started_at=1.,finished_at=None)
    with connect_database(env.db) as db:
        engine._save(db,row)
    engine.rows[task]=row
    try:
        assert h.cancel(sid,rid)['cancel_requested'] and not row['cancel'].is_set()
        lease.close()
        rid2=uid()
        lease=h.execute(sid,dict(content='解释'),lambda _:machine,rid2)
        assert engine.cancel(sid,task)['cancel_requested'] and row['cancel'].is_set()
        assert not h.request_state(sid,rid2)['cancel_requested']
    finally:
        lease.close()
        engine.rows.pop(task)
    assert env.p()['goal_version']==1


def test_worker_rejects_stale_before_engine_and_releases(env,monkeypatch):
    from spectrumagent.agent.step_plan import StepRequest
    from spectrumagent.experiments.tasks import ExperimentTasks
    h,sid=env.h,env.sid
    rid,_=h.start(sid,dict(content='SVM'))
    control=RequestControl(rid)
    control.goal=goals.load(env.db,sid,rid)
    project=control.goal.project
    req=StepRequest(sid,None,control=control)
    claim=TaskClaim(Submission(sid,'experiment',project,project,None,req,None),uid(),1,1.)
    dialogue=Mock(database=env.db)
    manager=ExperimentTasks(dialogue)
    manager.rows[claim.task_id]=dict(session_id=sid,task_id=claim.task_id,status='queued',revision=1,
                                     cancel=Event(),phase=None)
    with connect_database(env.db) as db:
        claim.submission.enqueue(db,claim.task_id)
    persist=Mock()
    monkeypatch.setattr(manager,'_persist',persist)
    env.change()
    manager._work(claim,None,uid(),None)
    dialogue.run_confirmed.assert_not_called()
    dialogue.service.lock.release.assert_called_once()
    assert persist.call_args.args[0]['error']=='GOAL_CHANGED'
    h.finish(sid,rid,'interrupted',False)


def test_disconnect_while_goal_message_is_pending(env):
    sid,h=env.sid,env.h
    data=env.p(mode='message')
    instructions.accept(h,sid,data)
    arrival=Event()
    release=Event()
    def wait(messages):
        arrival.set()
        assert release.wait(5)
        return tool(goals.TOOL,dict(intent='revise'))
    model=ScriptedModel(wait)
    thread=Thread(target=instructions.drain,args=(h,sid,lambda _:model,lambda:env.registry))
    thread.start()
    assert arrival.wait(5)
    try:
        assert instructions.accept(h,sid,data)==('pending',False)
        assert h.cancel(sid,data['request_id'])['cancel_requested']
    finally:
        release.set()
        thread.join(5)
    assert instructions.accept(h,sid,data)==('interrupted',False)
    assert env.p()['goal_version']==0 and len(model.requests)==1
