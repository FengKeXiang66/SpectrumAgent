"""Model-visible kit boundaries, same-turn activation and schema reduction."""
import json
from typing import Annotated

import pytest
from pydantic import Field, TypeAdapter, ValidationError

from test_experiment_conversation import application, machine_for, tool, workspace
from test_agent_router import legacy_application
from backend.database import connect_database
from spectrumagent.agent import workflow
from spectrumagent.agent.llm import ChatResult, _workflow_wire
from spectrumagent.agent.scope import POLICIES
from spectrumagent.agent.tools import ENABLE_KIT, ToolInput, _parameters
from spectrumagent.data import DataError


HIDDEN_CLASSIFICATION_TOOLS = {
    'modeling.classification_infer', 'modeling.classification_result',
    'modeling.classification_task', 'workspace.preflight',
}


def names(tools):
    return {tool['function']['name'] for tool in tools}


class Model:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append((messages, tools))
        return next(self.responses)


def answer():
    return ChatResult(content='当前信息已整理。', finish_reason='stop')


def test_core_and_hidden_compatibility_handlers(legacy_application):
    application = legacy_application
    owner = application.state.agent_sessions.create()['id']
    model = Model(answer())
    events = list(machine_for(application, owner, model).message(content='请整理一下当前的信息'))
    assert events[-1][0] == 'done', events
    _, offered = model.requests[0]
    assert names(offered) == workflow.CORE_TOOLS
    assert len(offered) <= 20

    registry = application.state.agent_tools
    snapshot = names(registry.snapshot())
    assert not snapshot & HIDDEN_CLASSIFICATION_TOOLS
    assert all(registry.resolve(name).ready for name in HIDDEN_CLASSIFICATION_TOOLS)
    assert not [name for name in snapshot if not name.startswith('experiments.') and not workflow.tool_kit(name)]
    assert POLICIES.keys() == registry._tools.keys()
    with pytest.raises(DataError, match='工具未注册'):
        registry.resolve('training_sets.confirm')


def test_topic_and_current_workspace_automatically_offer_kits(application):
    tools = application.state.agent_tools.snapshot()
    core = workflow.CORE_TOOLS

    def offered(text='', state=None, **kwargs):
        return names(workflow.request_tools(tools, text, state, **kwargs))

    for kit, state, text, representative in (
        ('annotation', {'selected_cube_id': 'cube'}, '请检查当前画布上的选区', 'annotations.review'),
        ('annotation', {'annotation_pending_target': {'target_id': 'choice'}}, '请撤销上一步', 'annotations.undo'),
        ('preprocess_recipe', {}, '查询预处理状态', 'preprocess.runs'),
        ('regression', {}, '做定量分析，目标值是含量', 'modeling.regression_plan_get'),
        ('admin', {}, '查看模型服务的 temperature', 'settings.llm_get'),
    ):
        expected = {name for name in names(tools) if workflow.tool_kit(name) == kit}
        assert representative in expected
        assert offered(text) == core | expected
        if state:
            assert offered(state=state) == core | expected

    recipe_edit = offered('调整这个配方', {'recipe_editing': True, 'selected_cube_id': 'cube'})
    assert {'preprocess.draft_update', 'workspace.recipe_edit', ENABLE_KIT} <= recipe_edit
    assert not recipe_edit & {'preprocess.recipe_create', 'workspace.preprocess', 'annotations.review'}
    assert 'settings.llm_get' in offered('调整配方', enabled_kits={'admin'})
    assert 'settings.llm_get' not in offered('设置当前配方')
    assert {'settings.llm_get', 'preprocess.recipes'} <= offered('调整配方并查看模型服务 timeout')


def test_active_regression_plan_is_session_local(application):
    owner = application.state.agent_sessions.create()['id']
    other = application.state.agent_sessions.create()['id']
    with connect_database(application.state.experiments.paths.database) as db:
        db.execute("INSERT INTO agent_regression_plan (session_id,revision,document,status) "
                   "VALUES (?,1,'{}','draft')", (owner,))
    for sid in (owner, other):
        model = Model(answer())
        events = list(workflow.generate(machine_for(application, sid, model), content='请继续说明目前进展'))
        assert events[-1][0] == 'done', events
        assert ('modeling.regression_plan_get' in names(model.requests[0][1])) is (sid == owner)


def test_enable_kit_replays_tools_and_does_not_expose_them_in_the_next_turn(application):
    owner = application.state.agent_sessions.create()['id']
    enable = tool(ENABLE_KIT, {'kit': 'admin'})
    enable.tool_calls.extend(tool('settings.llm_get', {}).tool_calls)
    model = Model(enable, tool('settings.llm_get', {}), answer(), answer())
    machine = machine_for(application, owner, model)

    events = list(machine.message(content='请帮我核对当前的信息'))
    assert events[-1][0] == 'done', events
    first_messages, first_tools = model.requests[0]
    second_messages, second_tools = model.requests[1]
    assert 'settings.llm_get' not in names(first_tools)
    assert 'settings.llm_get' in names(second_tools)
    assert 'tools.enable_kit' in ''.join(message['content'] for message in first_messages if message['role'] == 'system')
    feedback = [message['content'] for message in second_messages if message['role'] == 'system']
    assert any('TOOL_KIT_NOT_ENABLED' in text and 'kit=admin' in text for text in feedback)
    steps = [(step['tool'], step['status']) for step in machine.store.steps(owner)]
    assert steps == [('settings.llm_get', 'rejected'), (ENABLE_KIT, 'ok'), ('settings.llm_get', 'ok')]

    assert list(machine.message(content='请再整理一下现有信息'))[-1][0] == 'done'
    messages, pool = model.requests[-1]
    assert 'settings.llm_get' not in names(pool)
    wire_messages, wire_tools, _ = _workflow_wire(messages, pool)
    assert 'sa_tools__enable_kit' in names(wire_tools)
    historical_names = {call['function']['name'] for message in wire_messages for call in message.get('tool_calls', [])}
    assert {'sa_tools__enable_kit', 'sa_settings__llm_get'} <= historical_names


def test_schema_strips_metadata_but_preserves_title_property_and_constraints():
    class Item(ToolInput):
        title: Annotated[str, Field(pattern=r'^[A-Z]+$', description='Display label')]
        count: Annotated[int, Field(ge=1, le=20)]

    class Request(ToolInput):
        title: Item | None
        items: Annotated[list[Item], Field(min_length=1)]

    adapter = TypeAdapter(Request)
    schema = _parameters(adapter)
    item = {
        'type': 'object', 'additionalProperties': False, 'required': ['title', 'count'],
        'properties': {
            'title': {'type': 'string', 'pattern': '^[A-Z]+$', 'description': 'Display label'},
            'count': {'type': 'integer', 'minimum': 1, 'maximum': 20},
        },
    }
    assert schema == {
        'type': 'object', 'additionalProperties': False, 'required': ['title', 'items'],
        'properties': {
            'title': {'anyOf': [item, {'type': 'null'}]},
            'items': {'type': 'array', 'items': item, 'minItems': 1},
        },
    }
    row = {'title': 'PE', 'count': 5}
    assert adapter.validate_json(json.dumps({'title': None, 'items': [row]})).items[0].title == 'PE'
    with pytest.raises(ValidationError):
        adapter.validate_json(json.dumps({'title': None, 'items': [{**row, 'count': 21}]}))
