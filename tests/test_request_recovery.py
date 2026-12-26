"""Recovery must not replace a failed edit or follow-up answer with a read-only summary."""
from uuid import uuid4

from spectrumagent.agent.llm import ChatResult, LLMError
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.state import AgentStore, StateMachine
from test_csv_primary_store import csv_env
from test_csv_unified_workflow import actions, publish, step
from test_experiment_conversation import ScriptedModel, application, tool, workspace  # noqa: F401


class TimeoutModel:
    def __init__(self):
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append((messages, tools))
        raise LLMError('LLM_TRANSPORT', 'transport_error', '模型请求超时，请重试')


def machine_for(app, owner, model, rid):
    store = AgentStore(app.state.experiments.paths.database)
    return StateMachine(store, owner, model, ScopedToolRegistry(
        app.state.agent_tools, app.state.agent_sessions, owner, request_id=rid))


def failed_request(app, owner, content):
    history = SessionHistory(app.state.agent_sessions)
    app.state.agent_sessions.activate(owner)
    failed = str(uuid4())
    timeout = TimeoutModel()
    events = list(history.execute(owner, {'content': content},
                                  lambda _: machine_for(app, owner, timeout, failed), failed))
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'LLM_TRANSPORT'
    assert timeout.requests
    return history, failed


def recover(app, history, owner, failed, model):
    rid = str(uuid4())
    return list(history.execute(owner, {'recover_request_id': failed},
                                lambda _: machine_for(app, owner, model, rid), rid))


def test_failed_content_recovery_does_not_turn_edit_into_read_only_summary(csv_env, tmp_path):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env, tmp_path, group=None, unit='um')
    step(actions(app, owner, ui_action={'kind': 'csv_start_training', 'table_id': table}),
         'experiments.draft_presentation')
    before = base._read(owner)

    history, failed = failed_request(app, owner, '测试集选用每一批次类别的最后两个数据')
    recovery = TimeoutModel()
    recovered = recover(app, history, owner, failed, recovery)
    assert recovery.requests == []
    assert recovered[-1][0] == 'done'
    assert '未执行' in recovered[-1][1]['content'] and '重新发送' in recovered[-1][1]['content']
    assert base._read(owner) == before


def test_continuation_without_interruption_goes_to_model(csv_env):
    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    model = ScriptedModel(ChatResult(content='请说明要继续的任务。',finish_reason='stop'))
    rid = str(uuid4())
    list(SessionHistory(app.state.agent_sessions).execute(owner, {'content':'接着做'},
        lambda _: machine_for(app,owner,model,rid),rid))
    assert len(model.requests)==1
    assert any(m['role']=='user' and m['content']=='接着做' for m in model.requests[0][0])
    assert not app.state.agent_tools.experiment_dialogue.tasks.latest(owner)


def test_model_split_tail_per_class_updates_csv_draft(csv_env, tmp_path):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env, tmp_path, group=None, unit='um')
    step(actions(app, owner, ui_action={'kind': 'csv_start_training', 'table_id': table}),
         'experiments.draft_presentation')
    history = SessionHistory(app.state.agent_sessions)
    app.state.agent_sessions.activate(owner)
    model = ScriptedModel(tool('experiments.csv_split', {'test_tail_per_class': 2}),
                          ChatResult(content='已按每个类别末尾两行留出测试集。', finish_reason='stop'))
    rid = str(uuid4())
    events = list(history.execute(owner, {'content': '测试集选用每一批次类别的最后两个数据，按 label 类别分组'},
                                  lambda _: machine_for(app, owner, model, rid), rid))
    assert events[-1][0] != 'error' and '确认保存表格划分' not in str(events), events
    assert sum(k == 'step' and v['tool'] == 'experiments.csv_split' and v['status'] == 'ok'
               for k, v in events) == 1
    assert base._read(owner)['document']['csv_selection']['split_counts'] == {'train': 44, 'test': 4}


def _reopen_interrupted_plan(root, owner, rid, table):
    from pathlib import Path
    from backend.paths import AppPaths
    from backend.identity import EngineIdentity
    from spectrumagent.app import create_app

    app = create_app(AppPaths(Path(root)), EngineIdentity())
    app.state.agent_sessions.activate(owner)
    history = SessionHistory(app.state.agent_sessions)
    base = app.state.agent_tools.experiment_dialogue
    model = ScriptedModel()
    before = base._read(owner)
    assert before['revision'] == 1 and before['document']['csv_selection']['table_id'] == table
    result = recover(app, history, owner, rid, model)
    assert result[-1][0] == 'done' and '没有再次建稿' in str(result), result
    assert not model.requests and base._read(owner) == before and not base.tasks.latest(owner)


def test_interrupted_plan_recovers_in_fresh_process(csv_env, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    table = publish(csv_env, tmp_path, group='source')
    history = SessionHistory(app.state.agent_sessions)
    rid = str(uuid4())
    model = ScriptedModel(tool('experiments.tables_list', {}), tool('experiments.csv_training_prepare', {
        'table_id': table, 'test_fraction': 1/3, 'seed': 0, 'continue_planning': True}))
    body = {'content': '查表后建方案，按来源留三分之一测试，种子0，再加SNV。'}
    pending = history.execute(owner, body, lambda _: machine_for(app, owner, model, rid), rid)
    for kind, event in pending:
        if kind == 'step' and event['tool'] == 'experiments.csv_training_prepare':
            break
    assert kind == 'step' and event['status'] == 'ok'
    pending.close()
    base = app.state.agent_tools.experiment_dialogue
    saved = base._read(owner)
    assert saved['revision'] == 1 and not saved['document']['preprocessing']
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (root/'tests', root/'src-python', root/'backend', root))))
    subprocess.run([sys.executable, '-c', 'import sys; from test_request_recovery import '
                    '_reopen_interrupted_plan; _reopen_interrupted_plan(*sys.argv[1:])',
                    str(app.state.experiments.paths.root), owner, rid, table], cwd=root, env=env, check=True, timeout=120)
    assert base._read(owner) == saved and not base.tasks.latest(owner)


def test_interrupted_goal_uses_fresh_request_and_local_recovery(csv_env, tmp_path):
    from backend.database import connect_database
    from test_model_planning import stream, end
    app, _, caller = csv_env
    owner = caller.session_id
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path)
    actions(app, owner, ui_action=dict(kind='csv_start_training', table_id=table))

    def snapshot():
        with connect_database(base.database) as db:
            return (base._read(owner,db), base.confirmations(owner,db),
                    db.execute("SELECT count(*) FROM preprocess_adoption WHERE session_id=?", (owner,)).fetchone(),
                    base.tasks.latest(owner), base.study.latest(owner))

    before = snapshot()
    for text in ('接着做', '把刚才没做完的部分接下去做吧', '不继续，告诉我到哪了'):
        history, failed = failed_request(app, owner, '把测试集留出数量改成每类两个')
        model = ScriptedModel(end())
        rid = str(uuid4())
        events = list(stream(app, owner, dict(content=text), model, rid))
        assert len(model.requests) == 1 and events[-1][0] == 'done'
        messages = model.requests[0][0]
        assert text == messages[-1]['content'] and 'prior_request_status' in str(messages)
        assert '每类两个' in str(messages) and str(tmp_path) not in str(messages)
        with connect_database(base.database) as db:
            assert db.execute('SELECT root FROM agent_request_progress WHERE request_id=?',(rid,)).fetchone() == (rid,)
        assert snapshot() == before
        local = ScriptedModel()
        assert recover(app,history,owner,failed,local)[-1][0] == 'done'
        assert not local.requests and snapshot() == before
    failed_request(app,owner,'把测试集留出数量改成每类两个')
    rid = str(uuid4())
    body = dict(content='照刚才说的划分吧，保留其他设置')
    model = ScriptedModel(tool('experiments.csv_split', {'test_tail_per_class': 2}))
    events = list(stream(app,owner,body,model,rid))
    assert sum(k=='step' and v['tool']=='experiments.csv_split' and v['status']=='ok' for k,v in events)==1
    saved = snapshot()
    assert saved[0]['revision']==before[0]['revision']+1 and not any(saved[-2:])
    assert saved[0]['document']['csv_selection']['split_counts']=={'train':44,'test':4}
    list(stream(app,owner,body,ScriptedModel(),rid))
    assert snapshot()==saved


def test_disconnect_after_ordinary_save(csv_env, tmp_path):
    from backend.database import connect_database
    from test_model_planning import stream
    from test_preprocess_adoption import training
    app, owner, base, record, group = training(csv_env, tmp_path)
    rid = str(uuid4())
    body = dict(content='把这个方案命名为蓝莓分类')
    model = ScriptedModel(tool('experiments.draft_update', dict(expected_revision=2, name='蓝莓分类')))
    events = stream(app, owner, body, model, rid)
    assert next(v for k,v in events if k=='step')['tool']=='experiments.draft_update'
    events.close()
    saved = base._read(owner)
    assert saved['document']['name']=='蓝莓分类' and saved['revision']==3
    with connect_database(base.database) as db:
        assert db.execute('SELECT phase,revision FROM agent_request_progress WHERE request_id=?',
                          (rid,)).fetchone()==('draft',3)
        assert not base.confirmations(owner, db)
    local = ScriptedModel()
    duplicate = list(stream(app, owner, body, local, rid))
    assert '第 3 版' in duplicate[-1][1]['content']
    events = recover(app, SessionHistory(app.state.agent_sessions), owner, rid, local)
    assert '第 3 版' in events[-1][1]['content']
    assert base._read(owner)==saved and not local.requests
    assert not base.tasks.latest(owner) and not base.study.latest(owner)
