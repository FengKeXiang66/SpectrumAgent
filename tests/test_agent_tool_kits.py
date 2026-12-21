"""Model-visible kit boundaries, same-turn activation and schema reduction."""
import json
from itertools import combinations
from types import SimpleNamespace
from typing import Annotated

import pytest
from pydantic import Field, TypeAdapter, ValidationError

from test_experiment_conversation import application, machine_for, tool, workspace
from backend.database import connect_database
from spectrumagent.agent import single_loop, workflow
from spectrumagent.agent.llm import ChatResult, _workflow_wire
from spectrumagent.agent.scope import POLICIES, ScopedToolRegistry
from spectrumagent.agent.tool_catalog import WORKSPACE_KITS
from spectrumagent.agent.tool_policy import V2_POLICIES as CATALOG, ToolPolicy, index_policies
from spectrumagent.agent.tools import ENABLE_KIT, EnableKitArguments, NoArguments, ToolInput, _parameters, build_registry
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


def test_core_and_hidden_compatibility_handlers(application):
    owner = application.state.agent_sessions.create()['id']
    model = Model(answer())
    events = list(machine_for(application, owner, model).message(content='请整理一下当前的信息'))
    assert events[-1][0] == 'done', events
    _, offered = model.requests[0]
    assert names(offered) == workflow.CORE_TOOLS
    assert len(offered) == 5

    registry = application.state.agent_tools
    snapshot = names(registry.snapshot())
    assert not snapshot & HIDDEN_CLASSIFICATION_TOOLS
    assert all(registry.resolve(name).ready for name in HIDDEN_CLASSIFICATION_TOOLS)
    assert not [name for name in snapshot if name not in workflow.CORE_TOOLS and not workflow.tool_kits(name)]
    assert POLICIES.keys() == registry._tools.keys()
    with pytest.raises(DataError, match='工具未注册'):
        registry.resolve('training_sets.confirm')


def check_live_catalog(registry):
    from spectrumagent.agent import scope
    live = set(registry._tools)
    visible = names(registry.snapshot())
    assert live == set(scope.POLICIES) == set(CATALOG)
    for name, spec in CATALOG.items():
        assert spec.scope == scope.POLICIES[name]
        assert (spec.count_as == 'read') == (name in workflow.READ_TOOLS)
        assert set(spec.kits) == workflow.tool_kits(name)
        assert (spec.hidden) == (name not in visible)
        assert (bool(spec.core)) == (name in workflow.CORE_TOOLS)
    assert set(POLICIES.values()) <= {'public', 'cube', 'modeling_write', 'run', 'global',
                                     'modeling_read', 'nested', 'batch', 'discovery'}
    assert live - visible == HIDDEN_CLASSIFICATION_TOOLS | {
        'annotations.draft_add_region', 'annotations.draft_select_candidates'}
    kits = single_loop.KITS | WORKSPACE_KITS
    assert set(EnableKitArguments.model_json_schema()['properties']['kit']['enum']) == set(kits)
    for kit, members in kits.items():
        assert members == {name for name in visible if kit in workflow.tool_kits(name)}, kit
    assert set.union(set(workflow.CORE_TOOLS), *kits.values()) == visible
    reads, writes = single_loop.READS, single_loop.WRITES
    assert not reads & writes
    assert reads | writes == {name for name in visible if name.startswith('experiments.')} | {
        'datasets.list', 'datasets.resolve', 'preprocess.operators'}
    assert reads <= workflow.READ_TOOLS
    assert not writes & workflow.READ_TOOLS
    assert not (workflow.CORE_TOOLS | writes) & (live - visible)
    # Only the frozen v1 catalogue can replay the old training-set queries.
    assert workflow.READ_TOOLS - live <= {'training_sets.list', 'training_sets.members', 'training_sets.candidates'}


def test_catalog_rejects_ambiguous_or_incomplete_declarations():
    from dataclasses import replace
    spec = ToolPolicy('experiments.example', 'global', 'read', ('experiment',))
    for invalid in ({'scope': 'unknown'}, {'count_as': 'typo'}, {'kits': ()}, {'kits': ('typo',)},
                    {'kits': ('results', 'results')}, {'core': 'typo'}):
        with pytest.raises(ValueError):
            index_policies([replace(spec, **invalid)])
    with pytest.raises(ValueError):
        index_policies([spec, replace(spec, scope='public')])


def test_live_catalog_contract_and_counterexamples(application, monkeypatch):
    registry = application.state.agent_tools
    check_live_catalog(registry)
    service = SimpleNamespace(scope=lambda _: {'scope_kind': 'dataset_version'}, annotation_epoch=0)
    work = ScopedToolRegistry(registry, service, 'work')
    assert not work.allowed('unknown.tool')
    assert names(work.snapshot()) == {n for n in names(registry.snapshot()) if POLICIES[n] != 'global'}
    with monkeypatch.context() as patch:
        from spectrumagent.agent import scope
        with pytest.raises(TypeError):
            del POLICIES['experiments.draft_update']
        incomplete = dict(POLICIES)
        del incomplete['experiments.draft_update']
        patch.setattr(scope, 'POLICIES', incomplete)
        assert not work.allowed('experiments.draft_update')
        with pytest.raises(AssertionError):
            check_live_catalog(registry)
    for field, invalid in [
        ('READS', single_loop.READS | {'experiments.draft_update'}),
        ('WRITES', single_loop.WRITES - {'experiments.draft_update'}),
        ('KITS', {**single_loop.KITS, 'experiment': single_loop.KITS['experiment'] | {'experiments.deleted'}}),
        ('KITS', {**single_loop.KITS, 'experiment': single_loop.KITS['experiment'] - {'experiments.draft_update'}}),
    ]:
        with monkeypatch.context() as patch:
            patch.setattr(single_loop, field, invalid)
            with pytest.raises(AssertionError):
                check_live_catalog(registry)


def test_every_kit_combination_preserves_scope_and_order(application):
    registry = application.state.agent_tools
    service = SimpleNamespace(scope=lambda _: {'scope_kind': 'dataset_version'}, annotation_epoch=0)
    kits = EnableKitArguments.model_json_schema()['properties']['kit']['enum']
    focused = {'tools.enable_kit', 'datasets.describe', 'workspace.current'}
    for view in (registry, ScopedToolRegistry(registry, service, 'work')):
        snapshot = view.snapshot()
        for size in range(len(kits) + 1):
            for selection in combinations(kits, size):
                active = set(selection)
                core = focused if active and active <= {'experiment', 'results', 'inference'} else workflow.CORE_TOOLS
                expected = [tool for tool in snapshot if (name := tool['function']['name']) in core
                            or active.intersection(CATALOG[name].kits)]
                assert workflow.request_tools(snapshot, active) == expected, selection


def test_no_prefix_grants_kit_membership_and_v1_keeps_its_pinned_tools(monkeypatch):
    from spectrumagent.agent.tools import current

    v1 = build_registry().snapshot()
    assert [t['function']['name'] for t in v1] == [
        'datasets.list', 'datasets.describe', 'annotations.draft_get', 'annotations.draft_add_region',
        'annotations.draft_select_candidates', 'settings.llm_get',
    ]
    for prefix in ('annotations', 'preprocess', 'modeling', 'experiments'):
        assert not workflow.tool_kits(prefix + '.unknown')
    register = current.register_current

    def with_unknown(registry, sessions, runner):
        register(registry, sessions, runner)
        registry.register('annotations.unknown', NoArguments, 'unclassified')

    monkeypatch.setattr(current, 'register_current', with_unknown)
    with pytest.raises(ValueError, match='annotations.unknown'):
        build_registry(catalogue_version=2)


def test_seven_kits_offer_only_tools_for_the_selected_context(application):
    tools = application.state.agent_tools.snapshot()
    kits = {
        'annotation': 'annotations.review', 'preprocess_recipe': 'preprocess.runs',
        'regression': 'modeling.regression_plan_get', 'admin': 'settings.llm_get',
        'experiment': 'experiments.draft_update', 'results': 'experiments.history_select',
        'inference': 'experiments.inference_update',
    }
    for kit, representative in kits.items():
        visible = names(workflow.request_tools(tools, {kit}))
        assert representative in visible
        assert not visible & (set(kits.values()) - {representative})
        assert ENABLE_KIT in visible
    assert workflow.context_kits({'selected_cube_id': 'cube', 'recipe_editing': True}, True) == {
        'annotation', 'preprocess_recipe', 'regression',
    }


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
