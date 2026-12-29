"""Manual extended barriers. Never permit a numerical worker to reach data."""
from threading import Event, Thread, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.database import connect_database
from spectrumagent.agent import goals, instructions
from spectrumagent.agent.execution import RequestControl
from spectrumagent.agent.step_plan import StepRequest
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.experiments import study, inference
from spectrumagent.experiments.admission import Submission, TaskClaim, InferenceClaim
from test_model_planning import stream, tool, ScriptedModel, owner
from test_round28 import application, env, uid


def test_live_lease_svm_redirect(env,monkeypatch):
    sent,release=Event(),Event()
    calls=[]
    original=ScopedToolRegistry.invoke
    def spy(self,name,args):
        calls.append(name)
        return original(self,name,args)
    monkeypatch.setattr(ScopedToolRegistry,'invoke',spy)

    def delayed(messages):
        sent.set()
        assert release.wait(10)
        return tool('experiments.draft_update',{'model':{'kind':'svm','kernel':'linear','C':1}})
    model=ScriptedModel(delayed)
    rid=uid()
    events=[]
    lease=stream(env.app,env.sid,dict(content='比较 SVM 和其他分类方案'),model,rid)
    worker=Thread(target=events.extend,args=(lease,))
    worker.start()
    try:
        assert sent.wait(10)
        change=env.p('不再试 SVM','message')
        assert instructions.accept(env.h,env.sid,change)==('accepted',True)
        decider=ScriptedModel(tool(goals.TOOL,dict(intent='revise')))
        instructions.drain(env.h,env.sid,lambda _:decider,lambda:env.registry)
        assert env.p()['goal_version']==1
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive() and len(model.requests)==1 and not calls
    assert events[-1][1]['code']=='GOAL_CHANGED'
    assert env.h.request_state(env.sid,rid)['status']=='interrupted'


@pytest.mark.parametrize('flow',['study','inference'])
def test_worker_before_data(env,monkeypatch,tmp_path,flow):
    rid,_=env.h.start(env.sid,dict(content='任务'))
    control=RequestControl(rid)
    control.goal=goals.load(env.db,env.sid,rid)
    project=control.goal.project
    request=StepRequest(env.sid,None,control=control)
    sub=Submission(env.sid,flow,project,project,None,request,None)
    task=uid()
    with connect_database(env.db) as db:
        sub.enqueue(db,task)
    env.change()
    cancel=Event()
    service=Mock()
    worker=SimpleNamespace(lock=RLock())
    state=dict(status='queued',started_at=1.,phase='checking')
    if flow=='study':
        state.update(study_id=task,session_id=env.sid)
        worker.dialogue=Mock(database=env.db)
        worker.service=service
        worker.active={task:(env.sid,cancel)}
        save=Mock(return_value=True)
        engine=Mock(side_effect=AssertionError)
        monkeypatch.setattr(study,'update_task',save)
        monkeypatch.setattr(study,'load_input',engine)
        study.StudyService.run(worker,{},state,cancel,TaskClaim(sub,task,1,1.),tmp_path)
        assert state['error_code']=='GOAL_CHANGED'
        save.assert_called_once()
    else:
        config=SimpleNamespace(model_id=uid())
        worker.active={(config.model_id,task):(env.sid,cancel)}
        worker.experiments=service
        worker._finish=Mock()
        worker._inspect_review=engine=Mock(side_effect=AssertionError)
        claim=InferenceClaim(sub,task,1,1.,config.model_id,uid())
        inference.InferenceService._work(worker,config,task,{},state,claim,tmp_path)
        worker._finish.assert_called_once()
        assert state['error']=='GOAL_CHANGED'
    assert not worker.active and state['status']=='failed'
    service.lock.release.assert_called_once()
    engine.assert_not_called()
    env.h.finish(env.sid,rid,'interrupted',False)
