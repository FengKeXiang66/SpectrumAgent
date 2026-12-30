"""Online task selection never confers authority to mutate the selected task."""
import json
from uuid import uuid4

import pytest

from spectrumagent.agent.llm import ChatResult
from backend.database import connect_database
from test_model_planning import (ScriptedModel, application, end, owner, run, steps, stream,
                                 tool, workspace)


def controls(app, sid):
    with connect_database(app.state.experiments.paths.database) as db:
        return db.execute('SELECT action,phase FROM agent_task_control WHERE session_id=? ORDER BY rowid',
                          (sid,)).fetchall()


@pytest.mark.parametrize('case,text', [
    ('progress_no_stop','别停训练，只告诉我现在到哪一步了。'),
    ('progress_continue','让训练继续，只告诉我现在到哪一步了。'),
    ('report_quote','同事说“停止训练”，这句话会影响已经保存的模型吗？'),
    ('report_no_quote','如果中断训练，会影响已经保存的模型吗？'),
    ('definition','请解释早停和过拟合之间的关系。'),
    ('overfit','请解释提前结束训练和过拟合之间的关系。'),
    ('compound_cancel','不要取消训练，然后解释一下 SG 和 SNV 的顺序。'),
    ('compound_continue','保持训练运行，然后解释一下 SG 和 SNV 的顺序。'),
])
def test_full_message(application, owner, case, text):
    progress = case.startswith('progress')
    model = ScriptedModel(*([tool('tasks.observe', {'domain': 'training'})] if progress else []),
                          ChatResult(content='', finish_reason='stop') if progress else end())
    events = run(application, owner, text, model)
    assert not controls(application, owner)
    dialogue = application.state.agent_tools.experiment_dialogue
    assert not dialogue.tasks.latest(owner) and not dialogue.study.latest(owner)
    assert not dialogue.confirmations(owner)
    assert model.requests and model.requests[0][0][-1] == {'role': 'user', 'content': text}, events
    assert steps(events) == (['tasks.observe'] if progress else [])
    if progress:
        assert '未查到' in events[-1][1]['content']
    else:
        assert events[-1][1]['content'] == end().content


from test_ui_actions import client, action, step
from test_experiment_study import grouped_draft, until, SpectralPipeline
from threading import Event


def propose(app, sid, domain='study', **kwargs):
    model = ScriptedModel(tool('tasks.observe', dict(domain=domain, detail='propose_stop', **kwargs)))
    events = run(app, sid, '停止后台任务', model)
    assert steps(events) == ['tasks.observe'] and events[-1][0] == 'done', events
    return next(v['result_summary'] for k,v in events if k == 'step')


@pytest.mark.parametrize('domain,code', [('training', 'EXPERIMENT_DEGENERATE'), ('study', 'CNN1D_RUNTIME_UNAVAILABLE')])
def test_failed_task_observation_uses_only_controlled_cause(application, client, tmp_path, monkeypatch, domain, code):
    from spectrumagent.data import DataError
    from test_experiment_conversation import confirm_current, wait_task
    base, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)

    def fail(*args, **kwargs):
        raise DataError(code, 'private/synthetic_sample.csv')

    if domain == 'training':
        assert base.presented(sid, str(uuid4()))['can_run']
        monkeypatch.setattr(base, 'run_confirmed', fail)
        confirm_current(application, sid)
        state = wait_task(base.tasks, sid, base.tasks.latest(sid))
    else:
        draft = step(action(client, sid, 'study_auto_start', revision=base._read(sid)['revision'], folds=3),
                     'experiments.study_preview')
        monkeypatch.setattr(base.study, 'prepare_evaluation', fail)
        task = step(action(client, sid, 'study_confirm', study_preview_id=draft['study_preview_id']), 'experiments.study')
        state = until(base.study, sid, task['study_id'])
    assert state['status'] == 'failed'
    model = ScriptedModel(tool('tasks.observe', dict(domain=domain, basis='latest', detail='errors')), end())
    events = run(application, sid, '核对刚才的失败原因', model)
    assert steps(events) == ['tasks.observe']
    result = next(m['content'] for m in reversed(model.requests[1][0]) if m['role'] == 'tool')
    assert 'synthetic_sample' not in result
    public = json.loads(result)
    assert public['raw_status'] == 'failed' and public['error'] == code and public['reason']


def test_active_study(application, client, tmp_path, monkeypatch):
    base, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    entered, release = Event(), Event()
    fit = SpectralPipeline.fit_transform
    cancel = base.study.cancel
    signals = []

    def pause(pipe, *args, **kwargs):
        entered.set()
        assert release.wait(200)
        return fit(pipe, *args, **kwargs)

    def stop(*args, **kwargs):
        signals.append(args)
        return cancel(*args, **kwargs)

    monkeypatch.setattr(SpectralPipeline, 'fit_transform', pause)
    monkeypatch.setattr(base.study, 'cancel', stop)
    draft = step(action(client, sid, 'study_auto_start', revision=base._read(sid)['revision'], folds=3),
                 'experiments.study_preview')
    task = step(action(client, sid, 'study_confirm', study_preview_id=draft['study_preview_id']), 'experiments.study')
    key = task['study_id']
    try:
        assert entered.wait(45)
        model = ScriptedModel(tool('tasks.observe', {'domain': 'study'}), ChatResult(content='', finish_reason='stop'))
        events = run(application, sid, '别停寻优，只查进度', model)
        assert steps(events) == ['tasks.observe'] and '寻优' in events[-1][1]['content'], events
        for text in ['同事说“停止寻优”，会怎样？', '解释早停', '不要取消，解释一下 SG']:
            assert not steps(run(application, sid, text, ScriptedModel(end())))
        assert not controls(application, sid) and not signals
        assert base.study.status(sid, key)['status'] == 'running'
        offer = propose(application, sid)
        assert 'control_offer' in offer and not signals, offer
        assert not controls(application, sid)
        wrong = action(client, sid, 'task_reconcile_confirm', offer_id=offer['control_offer'])
        assert not signals and not controls(application, sid), wrong
        action(client, sid, 'task_stop_confirm', offer_id=offer['control_offer'])
        assert not signals and not controls(application, sid)
        offer = propose(application, sid)
        request = str(uuid4())
        body = dict(ui_action=dict(kind='task_stop_confirm', offer_id=offer['control_offer']))
        offline = ScriptedModel()
        events = stream(application, sid, body, offline, request)
        for kind, data in events:
            if kind == 'step':
                break
        events.close()
        assert signals == [(sid, key)], data
        assert base.study.status(sid, key)['cancel_requested']
        replay = list(stream(application, sid, body, offline, request))
        assert '停止信号' in replay[-1][1]['content'], replay
        list(stream(application, sid, body, offline, str(uuid4())))
        assert not offline.requests and len(signals) == 1
        assert propose(application, sid)['conclusion'] == 'duplicate'
    finally:
        release.set()
    assert until(base.study, sid, key)['status'] == 'cancelled'
    assert propose(application, sid)['conclusion'] == 'terminal'
    assert controls(application, sid) == [('stop', 'accepted'), ('stop', 'signal')]
    assert len(signals) == 1


def test_no_authority(application, owner):
    from spectrumagent.agent.tools.task_observe import TaskObserve
    with pytest.raises(ValueError):
        TaskObserve(detail='propose_stop', confirm=True)
    assert propose(application, owner)['conclusion'] == 'absent'
    assert not controls(application, owner)


def test_multiple_tasks(application, owner, monkeypatch):
    from spectrumagent.agent import task_index, task_query
    rows = [task_index.record('training', str(uuid4()), 'running', 100-i, [i], revision=i)
            for i in (1, 2)]
    monkeypatch.setattr(task_query, 'inventory', lambda *args: ('scope', list(rows)))
    result = propose(application, owner, 'training')
    assert result['choices'] and 'control_offer' not in result
    rows.reverse()
    from spectrumagent.agent import task_control
    monkeypatch.setattr(task_control, 'inventory', lambda *args: ('scope', list(rows)))
    assert propose(application, owner, 'training', ordinal=2)['control_offer']
    assert not controls(application, owner)


from test_operator_actions import actions, image, accepted, Crash


def test_reconcile_interrupted_operator_once(actions, monkeypatch):
    from spectrumagent.actions import service as execution
    service, sid, _, _, _, app, *_ = actions
    app.state.agent_sessions.activate(sid)
    _, receipt = accepted(actions)

    def interrupt(stage):
        if stage == 'after_member_record':
            raise Crash()

    service.fault = interrupt
    with pytest.raises(Crash):
        service.dispatch(receipt['receipt_id'])
    monkeypatch.setattr(service, 'dispatch', lambda *a: pytest.fail('must not dispatch'))
    original = execution.process_alive
    monkeypatch.setattr(execution, 'process_alive',
                        lambda stamp: stamp != service.executor and original(stamp))
    model = ScriptedModel(tool('tasks.observe', dict(domain='operator', detail='reconcile', basis='latest')))
    events = run(app, sid, '核对这次中断的算子执行', model)
    result = next(v['result_summary'] for k, v in events if k == 'step')
    assert 'control_offer' in result and not controls(app, sid), events
    body = dict(ui_action=dict(kind='task_reconcile_confirm', offer_id=result['control_offer']))
    request = str(uuid4())
    for _ in range(2):
        events = list(stream(app, sid, body, ScriptedModel(), request))
        assert controls(app, sid) == [('reconcile', 'accepted'), ('reconcile', 'checked')], events
    final = service.query(sid, receipt['receipt_id'])
    assert final['status'] == 'succeeded' and final['task_id'] == receipt['task_id']
    with connect_database(service.database) as db:
        assert db.execute('SELECT count(*) FROM preprocess_run').fetchone() == (1,)


@pytest.mark.parametrize('change', ['expired', 'project'])
def test_stale_task_offer(application, owner, tmp_path, monkeypatch, change):
    from spectrumagent import projects
    from spectrumagent.agent import observations, task_index, task_query, task_control
    rows = [task_index.record('training', str(uuid4()), 'running', 100, [1], revision=1)]
    for module in (task_index, task_query, task_control):
        monkeypatch.setattr(module, 'inventory', lambda *args: ('scope', list(rows)))
    offer = propose(application, owner, 'training')
    body = dict(ui_action=dict(kind='task_stop_confirm', offer_id=offer['control_offer']))
    model = ScriptedModel()
    if change == 'expired':
        monkeypatch.setattr(observations, 'TTL', 0)
    else:
        manager = projects.Projects(application.state.experiments.paths.database)
        project = manager.create('另一个项目', output_root=str(tmp_path/'other'))['id']
        manager.select(project)
    events = list(stream(application, owner, body, model, str(uuid4())))
    assert any(k == 'step' and v['result_summary'].get('conclusion') == 'changed' for k, v in events), events
    assert not model.requests and not controls(application, owner)
