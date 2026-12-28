"""Model-visible kit boundaries, same-turn activation and schema reduction."""
import json
from itertools import combinations
from types import SimpleNamespace
from typing import Annotated

import pytest
from pydantic import Field, TypeAdapter, ValidationError

from test_experiment_conversation import application, machine_for, session_for, tool, workspace
from backend.database import connect_database
from spectrumagent.agent import observations, single_loop, workflow, tool_catalog, workbench_turn
from spectrumagent.agent.llm import ChatResult, _workflow_wire
from spectrumagent.agent.scope import POLICIES, ScopedToolRegistry
from spectrumagent.agent.tool_policy import CORE_TOOLS, FOCUSED_CORE, PLANNING, EXPERIMENT_GROUPS, NUMERICAL_RUNS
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
    visible = names(offered)
    assert CORE_TOOLS | {'experiments.draft_update', 'experiments.inspect', 'experiments.request_run'} <= visible
    # The per-request plan control is offered to ordinary and numbered turns alike.
    assert visible - (CORE_TOOLS | observations.READS | tool_catalog.ORCHESTRATION) == {'steps.change'}
    assert visible.isdisjoint(HIDDEN_CLASSIFICATION_TOOLS | NUMERICAL_RUNS | {
        'preprocess.adoption', 'settings.llm_get', 'experiments.draft_cancel'})
    assert not CATALOG['experiments.request_run'].effect({}).writes
    assert not any(kind == 'step' for kind, _ in events)

    registry = application.state.agent_tools
    snapshot = names(registry.snapshot())
    assert not snapshot & HIDDEN_CLASSIFICATION_TOOLS
    assert all(registry.resolve(name).ready for name in HIDDEN_CLASSIFICATION_TOOLS)
    assert not [name for name in snapshot if name not in CORE_TOOLS and not workflow.tool_kits(name)]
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
        assert (bool(spec.core)) == (name in CORE_TOOLS)
    assert set(POLICIES.values()) <= {'public', 'cube', 'modeling_write', 'run', 'global',
                                     'modeling_read', 'nested', 'batch', 'discovery'}
    assert live - visible == HIDDEN_CLASSIFICATION_TOOLS | {
        'annotations.draft_add_region', 'annotations.draft_select_candidates'}
    kits = tool_catalog.KIT_MEMBERS
    assert set(EnableKitArguments.model_json_schema()['properties']['kit']['enum']) == set(kits)
    for kit, members in kits.items():
        assert members == {name for name in visible if kit in workflow.tool_kits(name)}, kit
    assert set.union(set(CORE_TOOLS), *kits.values()) == visible
    experiments = {n for n in visible if CATALOG[n].experiment}
    assert experiments == {n for n in visible if single_loop.experiment_tool(n)}
    writes = {n for n in experiments if single_loop._draft_write(n)}
    assert 'experiments.draft_update' in writes and not writes & workflow.READ_TOOLS
    assert all(CATALOG[n].count_as=='write' for n in writes)
    assert not (CORE_TOOLS | writes) & (live - visible)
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
    service = SimpleNamespace(scope=lambda _: {'scope_kind': 'dataset_version'}, annotation_epoch=0, active_session=None, registry=None)
    work = ScopedToolRegistry(registry, service, 'work')
    assert not work.allowed('unknown.tool')
    assert not work.allowed('experiments.reuse_bands')
    assert single_loop._draft_write('experiments.reuse_bands')
    assert names(work.snapshot()) == {n for n in names(registry.snapshot()) if work.allowed(n)}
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
    for invalid in (tool_catalog.KIT_MEMBERS['experiment'] | {'experiments.deleted'},
                    tool_catalog.KIT_MEMBERS['experiment'] - {'experiments.draft_update'}):
        with monkeypatch.context() as patch:
            patch.setattr(tool_catalog, 'KIT_MEMBERS', {**tool_catalog.KIT_MEMBERS, 'experiment':invalid})
            with pytest.raises(AssertionError):
                check_live_catalog(registry)
    for wrong in (workflow.READ_TOOLS | {'experiments.draft_update'}, workflow.READ_TOOLS - {'experiments.draft_get'}):
        with monkeypatch.context() as patch:
            patch.setattr(workflow, 'READ_TOOLS', wrong)
            with pytest.raises(AssertionError):
                check_live_catalog(registry)


def test_every_kit_combination_preserves_scope_and_order(application):
    registry = application.state.agent_tools
    service = SimpleNamespace(scope=lambda _: {'scope_kind': 'dataset_version'}, annotation_epoch=0, active_session=None, registry=None)
    kits = EnableKitArguments.model_json_schema()['properties']['kit']['enum']
    for view in (registry, ScopedToolRegistry(registry, service, 'work')):
        snapshot = view.snapshot()
        available = names(snapshot)
        for size in range(len(kits) + 1):
            for selection in combinations(kits, size):
                # No group projection can expand the underlying scoped registry.
                offer = tool_catalog.ToolOffer(snapshot, selection, EXPERIMENT_GROUPS)
                active = offer.kits
                assert active <= set(selection)
                assert offer.eligible == available - PLANNING
                core = FOCUSED_CORE if active and active <= {'experiment', 'results', 'inference'} else CORE_TOOLS
                expected = [n for tool in snapshot if (n := tool['function']['name']) not in PLANNING
                            and (n in core or active.intersection(CATALOG[n].kits))]
                assert [t['function']['name'] for t in offer.snapshot()] == expected, selection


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
        visible = names(tool_catalog.request_tools(tools, {kit}, EXPERIMENT_GROUPS))
        assert representative in visible
        assert not visible & (set(kits.values()) - {representative})
        assert ENABLE_KIT in visible
    for key in ('selected_cube_id', 'annotation_pending_target', 'candidate_ref', 'annotation_selection'):
        assert workbench_turn.context_kits({key: 'cube', 'recipe_editing': True}) == {'annotation'}
    reuse = CATALOG['experiments.reuse_bands']
    assert reuse.scope == 'global' and reuse.kits == ('experiment',) and reuse.effect({}).writes


def test_regression_continuation_requires_recent_edit_in_same_session(application):
    from spectrumagent.agent.tool_policy import validated_arguments

    owner = application.state.agent_sessions.create()['id']
    other = application.state.agent_sessions.create()['id']
    with connect_database(application.state.experiments.paths.database) as db:
        db.execute("INSERT INTO agent_regression_plan (session_id,revision,document,status) "
                   "VALUES (?,1,'{}','draft')", (owner,))

    def ask(sid, *steps):
        model = Model(*steps, answer())
        events = list(workflow.generate(machine_for(application, sid, model), content='请继续说明目前进展'))
        assert events[-1][0] == 'done', events
        return model.requests

    get = 'modeling.regression_plan_get'
    reopen = (tool(ENABLE_KIT, {'kit': 'regression'}), tool(get, {}))
    requests = ask(owner, *reopen)
    assert get not in names(requests[0][1]) and get in names(requests[1][1])
    # Returning to the original session restores discovery even without a recent edit.
    assert get in names(ask(owner)[0][1])
    assert get not in names(ask(other)[0][1])
    assert get in names(ask(owner)[0][1])
    for status in ('failed', 'interrupted', 'running', 'reviewed'):
        with connect_database(application.state.experiments.paths.database) as db:
            db.execute('UPDATE agent_regression_plan SET status=? WHERE session_id=?', (status, owner))
        assert application.state.agent_tools.regression_plans.has_active(owner)
        assert get in names(ask(owner)[0][1])

    assert CATALOG[get].scope == 'global' and not CATALOG[get].effect({}).writes
    scoped = machine_for(application, owner, Model()).tools
    assert validated_arguments(scoped, get, {}) == {}
    with pytest.raises(DataError) as invalid:
        validated_arguments(scoped, get, {'session_id': other})
    assert invalid.value.code == 'TOOL_ARGS_INVALID'
    service = SimpleNamespace(scope=lambda _: {'scope_kind': 'dataset_version'}, annotation_epoch=0)
    work = ScopedToolRegistry(application.state.agent_tools, service, 'work')
    with pytest.raises(DataError) as denied:
        validated_arguments(work, get, {})
    assert denied.value.code == 'SESSION_SCOPE_MISMATCH'


def test_direct_regression_followup_requires_success_and_editable_plan():
    for status, editable in [('ok', True), ('error', True), ('ok', False)]:
        tools = SimpleNamespace(has_active_regression_plan=lambda *, editable_only: editable_only and editable)
        step = dict(round_id='last', tool='modeling.regress', status=status)
        expected = 'regression' if status == 'ok' and editable else None
        assert workbench_turn.editor_followup(tools, {}, [step], {'last'}) == expected
        assert workbench_turn.editor_followup(tools, {}, [step], {'other'}) is None


def test_recipe_switch_and_return_preserves_draft_without_extra_calls(application, tmp_path):
    from test_experiment_conversation import patch_for

    sid = application.state.agent_sessions.create()['id']

    def ask(text, *steps):
        model = Model(*steps, answer())
        events = list(session_for(application, sid, model).message(content=text))
        assert events[-1][0] == 'done', events
        assert len(model.requests) == len(steps) + 1
        return model.requests

    enable = tool(ENABLE_KIT, {'kit': 'preprocess_recipe'})
    get = 'preprocess.draft_get'
    ask('打开工作台高级配方', enable, tool(get, {}))
    drafts = application.state.preprocess_runner.drafts
    draft = drafts.get(sid)
    update = tool('preprocess.draft_update', dict(draft_id=draft['draft_id'], expected_revision=draft['revision'],
                                                  steps=[{'op': 'snv', 'version': 1}]))
    assert get in names(ask('加一步 SNV', update)[0][1])
    before = drafts.get(sid)
    assert before['pipeline']['steps'][0]['op'] == 'snv'
    history = ask('先看实验记录', tool(ENABLE_KIT, {'kit':'results'}), tool('experiments.history_list', {}))
    assert any(
        step['tool']=='experiments.history_list' and step['status']=='ok'
        for step in application.state.agent_sessions.store.steps(sid))
    assert get in names(history[0][1])
    assert {get, 'experiments.history_list'} <= names(history[-1][1])
    assert drafts.get(sid)['revision'] == before['revision']
    messages, tools = ask('谢谢')[0]
    # Discovery persists in this session. It must not change the active draft.
    assert CORE_TOOLS | {get} <= names(tools)
    assert 'recipe_editing' not in messages[1]['content']

    config, patch = patch_for(tmp_path)
    model = Model(tool(ENABLE_KIT,{'kit':'experiment','group':'draft'}),tool('experiments.draft_update', patch), answer())
    content = f'训练 "{config["train"]["paths"][0]}"，测试 "{config["test"]["paths"][0]}"'
    events = list(session_for(application, sid, model).message(content=content))
    assert any(k == 'step' and p['tool'] == 'experiments.draft_presentation' for k, p in events), events
    assert get in names(model.requests[0][1])
    dialogue = application.state.agent_tools.experiment_dialogue
    training = dialogue._read(sid)
    inference = ask('看看推理方案', tool(ENABLE_KIT, {'kit':'inference'}), tool('experiments.inference_get', {}))
    assert all(get in names(tools) for _, tools in inference)
    back = ask('继续原配方', tool(get, {}))
    assert get in names(back[0][1])
    assert drafts.get(sid) == before
    assert dialogue._read(sid)['document'] == training['document']
    assert dialogue._read(sid)['revision'] == training['revision']


def test_recipe_does_not_block_canvas_or_grant_annotation_save(application, tmp_path):
    from test_data_intake import source

    sid = application.state.agent_sessions.create()['id']
    scoped = machine_for(application, sid, Model()).tools
    images, _ = source(tmp_path)
    registry = application.state.dataset_registry
    cube = str(registry.import_path(str(images / 'plastic0.hdr')).datasets[0].id)
    state = {'recipe_editing': True, 'selected_cube_id': cube, 'candidate_ref': 'candidate'}
    scoped.capture_intent('标注全部数据', None, state)
    assert scoped.annotation_choice_target(state) == [cube]
    target = scoped.service.annotation_targets[sid]
    registry.import_path(str(images / 'plastic1.hdr'))
    for text in ('保存', '保存配方', '保存配方，返回画布'):
        scoped.capture_intent(text, None, state)
        assert 'operation_authorization' not in state
        assert state['annotation_pending_target']['target_id'] == target['target_id']
    scoped.capture_intent('逐张生成', None, state)
    grant = scoped.service.authorization_records[state['operation_authorization']['authorization_id']]
    assert grant['target_selection_id'] == state['annotation_pending_target']['target_id']
    assert grant['catalog_snapshot_id'] == target['catalog_snapshot_id']
    assert grant['baselines'] == target['baselines']
    assert grant['cube_ids'] == [cube] and grant['operations'] == ['prepare']
    for text in ('请用 SAM 选中当前图片', '开始智能选物，当前图片'):
        scoped.capture_intent(text, {'cube_id': cube}, state)
        grant = scoped.service.authorization_records[state['operation_authorization']['authorization_id']]
        assert grant['cube_ids'] == [cube]
        assert 'sam' in grant['operations'] and 'save' not in grant['operations']
    assert state['candidate_ref'] == 'candidate' and state['selected_cube_id'] == cube


def test_enable_kit_replays_tools_only_in_the_same_session(application):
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
    rejected = next(p['result_summary'] for kind, p in events if kind == 'step' and p['status'] == 'rejected')
    assert rejected['error'] == 'TOOL_KIT_NOT_ENABLED' and rejected['reload_kit'] == 'admin'
    assert any('admin' in m['content'] and '尚未执行' in m['content'] for m in second_messages if m['role'] == 'system')
    steps = [(step['tool'], step['status']) for step in machine.store.steps(owner)]
    assert steps == [('settings.llm_get', 'rejected'), ('settings.llm_get', 'ok')]

    assert list(machine.message(content='请再整理一下现有信息'))[-1][0] == 'done'
    messages, pool = model.requests[-1]
    assert 'settings.llm_get' in names(pool)
    assert names(pool).isdisjoint({'settings.llm_set', 'projects.paths_set', 'datasets.delete'})
    other = application.state.agent_sessions.create()['id']
    fresh = Model(answer())
    assert list(machine_for(application, other, fresh).message(content='请再整理一下现有信息'))[-1][0] == 'done'
    assert 'settings.llm_get' not in names(fresh.requests[0][1])
    wire_messages, wire_tools, _ = _workflow_wire(messages, pool)
    assert 'sa_tools__enable_kit' in names(wire_tools)
    historical_names = {call['function']['name'] for message in wire_messages for call in message.get('tool_calls', [])}
    assert 'sa_settings__llm_get' in historical_names and 'sa_tools__enable_kit' not in historical_names


def test_draft_tool_projection_keeps_model_and_operator_choices(application):
    def schema(tools):
        _, wire, _ = _workflow_wire([], tools)
        return next(t['function']['parameters'] for t in wire if t['function']['name'] == 'sa_experiments__draft_update')

    sid = application.state.agent_sessions.create()['id']
    model = Model(answer())
    assert list(machine_for(application, sid, model).message(content='有哪些分类方法？'))[-1][0] == 'done'
    compact = schema(model.requests[0][1])
    registry = application.state.agent_tools
    offer = tool_catalog.ToolOffer(registry.snapshot(), {'experiment'}, {'draft'})
    full = schema(offer.snapshot())
    fixed = schema(offer.snapshot(fixed_images=True))
    assert fixed['properties']['train']['properties']['kind']['const'] == 'roi_images'
    assert 'anyOf' in full['properties']['train'] and schema(offer.snapshot()) == full
    for key in ('model', 'preprocessing'):
        assert compact['properties'][key] == full['properties'][key]
    choices = compact['properties']['model']['properties']['kind']['enum']
    assert {'svm', 'lda', 'plsda', 'rf', 'plsr'} <= set(choices)
    assert 'preprocessing_edits' in full['properties'] and 'preprocessing_edits' not in compact['properties']


def test_study_selection_wire_allows_rank_or_components(application):
    from spectrumagent.agent.tools.experiments import StudyAdoptDraft
    offer = tool_catalog.ToolOffer(application.state.agent_tools.snapshot(), {'experiment'}, {'study'})
    _, wire, _ = _workflow_wire([], offer.snapshot())
    schema = next(t['function']['parameters'] for t in wire if t['function']['name'] == 'sa_experiments__study_adopt')
    assert schema['required'] == ['study_id']
    for selector in (dict(rank=2, rank_by='precision'), dict(n_components=4), dict(candidate_id=7)):
        args = dict(study_id='10000000-1234-4923-8888-000000000000', **selector)
        assert set(schema['required']) <= args.keys() <= schema['properties'].keys()
        assert StudyAdoptDraft.model_validate(args).model_dump(exclude_unset=True) == args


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
