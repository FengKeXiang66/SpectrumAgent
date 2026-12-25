"""A02-1. Current catalogue, independent registries and confirmation boundaries."""
from dataclasses import FrozenInstanceError, replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spectrumagent.agent import annotation_planner, execution, regression_plan, tool_catalog, workflow
from spectrumagent.agent.scope import POLICIES, ScopedToolRegistry
from spectrumagent.agent.tool_policy import CORE_TOOLS, KIT_NAMES, PLANNING, V2_POLICIES, index_policies, is_retired
from spectrumagent.agent.tools import ENABLE_KIT, NoArguments, ToolRegistry, build_registry
from spectrumagent.data import DataError
from test_experiment_conversation import ScriptedModel, application, machine_for, tool, workspace
from test_regression_plan import prepared


def names(snapshot):
    return {item["function"]["name"] for item in snapshot}


@pytest.fixture
def assemble(monkeypatch):
    # Exercise the actual registration blocks without initializing storage or services.
    for constructor in ("spectrumagent.agent.tools.current.CurrentWorkspace",
                        "spectrumagent.experiments.conversation.ExperimentDialogue",
                        "spectrumagent.agent.regression_plan.RegressionPlans",
                        "spectrumagent.clarification.DraftService"):
        monkeypatch.setattr(constructor, Mock(side_effect=lambda *a, **kw: Mock()))

    def build(datasets, **overrides):
        services = {name: Mock() for name in (
            "runner", "comparison", "database", "sessions", "diffusion", "batch_prepare", "training",
            "models", "inferences", "versions", "engine", "recycle", "paths", "experiments")}
        services.update(overrides)
        return build_registry(catalogue_version=2, require_complete_v2=True, datasets=datasets, **services)

    return build


def test_complete_and_independent_catalogues(assemble):
    def source(label):
        datasets = Mock()
        datasets.get.return_value = SimpleNamespace(shape=(2, 3, 4), dtype="float32", interleave="bil"), None
        datasets.display_names.return_value = {"sample": label}
        return datasets

    a, b = source("first"), source("second")
    first = assemble(a)
    snapshot = first.snapshot()
    original = dict(first._tools)
    assert original.keys() == V2_POLICIES.keys() == POLICIES.keys()
    assert set(tool_catalog.ANALYSIS_KITS | tool_catalog.WORKSPACE_KITS) == set(KIT_NAMES)
    assert set(first.resolve(ENABLE_KIT).adapter.json_schema()["properties"]["kit"]["enum"]) == set(KIT_NAMES)
    assert first.hidden_names == {name for name, p in V2_POLICIES.items() if p.hidden}
    assert names(snapshot) == original.keys() - first.hidden_names
    for name, item in original.items():
        p = item.policy
        assert item.ready and p is V2_POLICIES[name]
        assert name == p.name and POLICIES[name] == p.scope
        assert item.human_check == p.human_check
        assert (name in workflow.READ_TOOLS) == (p.count_as == "read")
        assert (name in execution.NUMERICAL_RUNS) == p.numerical
        assert (name in CORE_TOOLS) == bool(p.core)
        assert tool_catalog.tool_kits(name) == set(p.kits)
    with pytest.raises(TypeError):
        POLICIES["datasets.list"] = "public"
    with pytest.raises(FrozenInstanceError):
        first.resolve("datasets.list").policy.scope = "public"

    legacy = build_registry()
    partial = build_registry(catalogue_version=2)
    custom = ToolRegistry()
    custom.register("test.write", NoArguments, "test", lambda _: {"ok": True}, human_check=True)
    # Annotation and mapping now share the main registry, with visibility
    # scoped to the live planning request.
    assert {'labels.plan', 'mapping.plan'} <= PLANNING == annotation_planner.TOOLS.keys()
    assert PLANNING <= names(snapshot)
    assert not names(tool_catalog.request_tools(snapshot, {'annotation'})) & PLANNING
    assert names(tool_catalog.request_tools(snapshot, {'annotation'}, planning=PLANNING,
                                           expanded=True)) & PLANNING == PLANNING
    assert legacy.catalogue_version == 1 and "annotations.draft_add_region" in names(legacy.snapshot())
    assert partial._tools.keys() < original.keys() and "workspace.current" not in partial._tools
    assert not partial.resolve("datasets.list").ready
    assert "annotations.draft_add_region" not in names(partial.snapshot())
    assert all(item.policy is V2_POLICIES[name] for name, item in partial._tools.items())
    assert custom.resolve("test.write").human_check and custom.invoke("test.write", {}) == {"ok": True}
    for independent in (legacy, custom):
        assert all(item.policy is None for item in independent._tools.values())
    second = assemble(b)
    assert snapshot == first.snapshot() == second.snapshot()
    assert all(first.resolve(k) is v and second.resolve(k).policy is v.policy for k, v in original.items())
    assert first.resolve("datasets.describe").handler is not second.resolve("datasets.describe").handler
    a.get.assert_not_called()
    b.get.assert_not_called()
    for registry, label in ((first, "first"), (second, "second"), (first, "first")):
        assert registry.invoke("datasets.describe", {"dataset_id": "sample"})["display_name"] == label
    assert a.get.call_count == 2 and b.get.call_count == 1


@pytest.mark.parametrize("change, reason", [
    ({}, "duplicate tool policy"),
    ({"scope": "unknown"}, "invalid scope"),
    ({"kits": ("unknown",)}, "invalid kit"),
    ({"count_as": None}, "invalid accounting"),
    ({"kits": ()}, "no kit or core"),
    ({"name": "labels.create"}, "retired"),
    ({"name": "sa_datasets__delete"}, "retired"),
])
def test_invalid_declaration_never_publishes(change, reason):
    policy = V2_POLICIES["labels.continuous_create"]
    rows = [replace(policy, **change)] if change else [policy, policy]
    with pytest.raises(ValueError, match=reason):
        index_policies(rows)


@pytest.mark.parametrize("fault, reason", [
    ("missing", "missing policies.*modeling.regression_plan_execute"),
    ("orphan", "orphan policies.*modeling.regression_plan_execute"),
    ("extra", "missing policies.*modeling.unlisted_write"),
    ("duplicate", "duplicate tool"),
    ("unready", "handler unavailable"),
])
def test_last_registration_fails_before_publication(assemble, monkeypatch, fault, reason):
    from spectrumagent.agent import tools

    execute = "modeling.regression_plan_execute"
    spy, staged = Mock(), []
    original = regression_plan.register

    def register(registry, **services):
        original(registry, **services)
        staged.append(registry)
        if fault == "orphan":
            registry._tools.pop(execute)
        elif fault == "unready":
            registry._tools[execute] = replace(registry._tools[execute], handler=None)
        elif fault == "duplicate":
            registry.register(execute, NoArguments, "duplicate", spy)
        elif fault == "extra":
            registry.register("modeling.unlisted_write", NoArguments, "write", spy)

    if fault == "missing":
        monkeypatch.setattr(tools, "V2_POLICIES", index_policies(
            row for row in V2_POLICIES.values() if row.name != execute))
    monkeypatch.setattr(regression_plan, "register", register)
    datasets = Mock()
    with pytest.raises(ValueError, match=reason):
        assemble(datasets)
    registry, = staged
    with pytest.raises(RuntimeError, match="assembled"):
        registry.snapshot()
    with pytest.raises(RuntimeError, match="assembled"):
        registry.invoke("datasets.describe", {"dataset_id": "sample"})
    spy.assert_not_called()
    datasets.get.assert_not_called()


def test_production_cannot_fall_back_to_partial(assemble):
    with pytest.raises(ValueError, match="orphan policies.*experiments.draft_get"):
        assemble(Mock(), experiments=None)
    with pytest.raises(ValueError, match="orphan policies.*modeling.regression_plan_execute"):
        assemble(Mock(), training=None)


def test_hidden_retired_and_unknown_tools_never_offered(assemble):
    base = assemble(Mock())
    service = SimpleNamespace(annotation_epoch=0, active_session="test", scope=lambda _: {"scope_kind": "global"})
    scoped = ScopedToolRegistry(base, service, "test")
    retired = {"annotations.ensure_labels", "labels.create", "labels.update", "labels.delete", "labels.merge",
               "labels.samples", "versions.new", "training_sets.confirm", "training_sets.list",
               "training_sets.members", "training_sets.candidates", "workspace.classify", "modeling.classify"}
    blocked = retired | {"settings.llm_set", "projects.paths_set", "datasets.delete", "modeling.unlisted_write"}
    blocked |= {"sa_" + n.replace(".", "__") for n in blocked}
    assert all(is_retired(n) for n in retired)
    assert not any(is_retired(n) for n in base._tools)
    assert scoped.resolve("labels.continuous_create").ready
    spy = Mock()
    for name in blocked:
        assert not scoped.allowed(name) and not tool_catalog.tool_kits(name)
        with pytest.raises((ValueError, DataError)):
            base.register(name, NoArguments, "invalid", spy)
        for registry in (base, scoped):
            with pytest.raises(DataError):
                registry.resolve(name)
    # Even an unsanitized list cannot make a hidden handler model-visible via its kit.
    forged = [{"function": {"name": n}} for n in blocked | base.hidden_names]
    assert not tool_catalog.request_tools(forged, set(KIT_NAMES))
    assert not names(scoped.snapshot()) & base.hidden_names
    assert all(scoped.resolve(n).ready for n in base.hidden_names)
    assert not scoped.allowed("experiments.run")
    with pytest.raises(DataError) as unknown:
        scoped.resolve("experiments.run")
    assert unknown.value.code == "TOOL_NOT_FOUND"
    custom = ToolRegistry()
    custom.register("modeling.unlisted_write", NoArguments, "write", spy)
    with pytest.raises(DataError):
        ScopedToolRegistry(custom, service, "test").validate("modeling.unlisted_write", {})
    spy.assert_not_called()


def test_numerical_confirmation_summaries(application, monkeypatch):
    # Inspect the actual confirmation builder even for hidden legacy tools.
    # The replay test below uses real project references for authorization.
    registry = application.state.agent_tools
    invoke = Mock()
    monkeypatch.setattr(registry, "invoke", invoke)
    cases = {
        "modeling.regress": (dict(preprocess_run_ids=["r1", "r2", "r3", "r4"], target_schema_id="schema", cv_folds=2),
                             dict(preprocess_run_ids_count=4, target_schema_id="schema", cv_folds=2)),
        "modeling.regression_plan_execute": (dict(expected_revision=4, review_digest="a" * 64),
                                            dict(expected_revision=4, review_digest="a" * 64)),
        "modeling.infer": (dict(model_id="m", cube_id="c"), dict(model_id="m", cube_id="c")),
        "modeling.classification_infer": (dict(model_id="m", cube_ids=["c"]), dict(model_id="m", cube_ids_count=1)),
    }
    assert execution.NUMERICAL_RUNS == cases.keys()
    for name, (arguments, summary) in cases.items():
        call = dict(id="saved", name=name, arguments=registry.validate(name, arguments).model_dump(mode="json"))
        assert execution.confirmation_for(registry.resolve(name), call).public == summary
    invoke.assert_not_called()


@pytest.mark.parametrize("resume", [False, True])
def test_regress_proposal_waits_for_user(prepared, monkeypatch, resume):
    p = prepared
    fit = Mock()
    monkeypatch.setattr(p["app"].state.training_runs, "regress", fit)
    args = dict(preprocess_run_ids=p["runs"], target_schema_id=p["schema"], cv_folds=2, n_components=1)
    model = ScriptedModel(tool(ENABLE_KIT, {"kit": "regression"}), tool("modeling.regress", args))
    machine = machine_for(p["app"], p["sid"], model)
    if resume:
        sid = p["sid"]
        enable = dict(id="discovery", name=ENABLE_KIT, arguments={"kit": "regression"})
        first = machine.store.new_round(sid, "旧计划", [enable])
        machine.store.add_step(first, ENABLE_KIT, enable["arguments"], "ok", {"enabled": True, "kit": "regression"},
                               0, tool_call_id=enable["id"])
        machine.store.round_status(first["id"], "done")
        values = machine.tools.validate("modeling.regress", args).model_dump(mode="json")
        call = dict(id="saved", name="modeling.regress", arguments=values)
        row = machine.store.new_round(sid, "旧计划", [call], "plan_check", turn_id=first["turn_id"])
        plan = machine.store.preflight(sid, plan_id=row["id"])
        events = list(workflow.generate(machine, continuation=plan, plan=("approve", None, None)))
        assert not model.requests
    else:
        events = list(workflow.generate(machine, content="请按当前数据执行回归训练"))
    assert events[-1][0] == "human_check", events
    check = events[-1][1]
    assert check["tool"] == "modeling.regress"
    assert check["summary"]["preprocess_run_ids_count"] == len(p["runs"])
    assert check["summary"]["target_schema_id"] == p["schema"]
    assert list(machine.message(check_id=check["check_id"], decision="reject"))[-1][0] == "done"
    assert not machine.store.pending(p["sid"])
    fit.assert_not_called()


@pytest.mark.parametrize("name", ["modeling.classify", "workspace.classify"])
def test_retired_numerical_receipt_and_pending_card(application, monkeypatch, name):
    service = application.state.agent_sessions
    sid = service.create()["id"]
    machine = machine_for(application, sid, ScriptedModel())
    store = machine.store
    invoke = Mock()
    monkeypatch.setattr(machine.tools, "invoke", invoke)
    call = dict(id="old", name=name, arguments={})
    assert execution.numerical_confirmation(call) is None
    done = store.new_round(sid, "旧结果", [call])
    receipt = {"status": "accepted", "job_id": "past"}
    store.add_step(done, name, {}, "ok", receipt, 1, tool_call_id="old")
    store.round_status(done["id"], "done")
    row = store.new_round(sid, "旧确认", [call])
    check = store.add_step(row, name, {}, "human_check_pending", {}, 0, tool_call_id="old")
    with pytest.raises(DataError) as blocked:
        list(machine.message(check_id=check["id"], decision="approve"))
    assert blocked.value.code == "PROJECT_RECONFIRM_REQUIRED"
    assert store.pending(sid)[1] == check["id"]
    assert list(machine.message(check_id=check["id"], decision="reject"))[-1][0] == "done"
    assert not store.pending(sid)
    assert json.loads(store.steps(sid, done["id"])[0]["result_summary"]) == receipt
    invoke.assert_not_called()
