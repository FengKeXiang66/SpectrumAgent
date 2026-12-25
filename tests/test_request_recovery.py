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
