"""A00. Export actual v2 catalogues from a disposable, fully assembled app."""
import json
import os
from pathlib import Path

from test_experiment_conversation import application, workspace
from spectrumagent.agent import annotation_dialogue, execution, mapping_tools, single_loop, workflow
from spectrumagent.agent.scope import POLICIES, ScopedToolRegistry
from spectrumagent.agent.tools import _parameters, validate_snapshot
from spectrumagent.agent.tool_policy import RETIRED_NAMES, RETIRED_PREFIXES, is_retired


def names(snapshot):
    return {item["function"]["name"] for item in snapshot}


def catalogue(registry, scoped=None):
    snapshot = registry.snapshot()
    validate_snapshot(snapshot)
    visible = {item["function"]["name"]: item["function"] for item in snapshot}
    offered = names(scoped.snapshot()) if scoped else set(visible)
    for name, spec in sorted(registry._tools.items()):
        parameters = _parameters(spec.adapter)
        if name in visible:
            assert visible[name]["parameters"] == parameters
        row = dict(name=name, domain=name.split(".")[0], description=spec.description,
                   registered=True, visible=name in visible, hidden=name in registry.hidden_names,
                   ready=spec.ready, human_check=spec.human_check, parameters=parameters)
        if scoped:
            row.update(global_visible=name in offered, kits=sorted(workflow.tool_kits(name)),
                       core=name in workflow.CORE_TOOLS, policy=POLICIES.get(name),
                       read=name in workflow.READ_TOOLS, numerical=name in execution.NUMERICAL_RUNS)
        yield row


def test_v2_inventory(application):
    app = application.state
    base = app.agent_tools
    assert base.catalogue_version == 2
    sid = app.agent_sessions.create()["id"]
    scoped = ScopedToolRegistry(base, app.agent_sessions, sid)
    planner = annotation_dialogue.registry_for(None)  # snapshot only, no handlers invoked
    mapping = mapping_tools.MappingTools(None).registry
    obsolete, retired_prefixes = RETIRED_NAMES, RETIRED_PREFIXES
    assert {"annotations.ensure_labels", "labels.samples", "workspace.classify", "modeling.classify"} <= obsolete
    assert {"versions.", "training_sets."} <= set(retired_prefixes)
    actual = set(base._tools)
    kits = single_loop.KITS | single_loop.WORKSPACE_ADDITIONS
    snapshot = scoped.snapshot()
    offers = {kit: sorted(names(workflow.request_tools(snapshot, {kit}))) for kit in sorted(kits)}
    cold = names(workflow.request_tools(snapshot, set()))
    data = dict(main=list(catalogue(base, scoped)), planner=list(catalogue(planner)),
                mapping=list(catalogue(mapping)),
                hidden=sorted(base.hidden_names), core=sorted(workflow.CORE_TOOLS),
                cold=sorted(cold), offers=offers, obsolete=sorted(obsolete),
                retired_prefixes=retired_prefixes,
                policy_only=sorted(POLICIES.keys() - actual), unscoped=sorted(actual - POLICIES.keys()),
                read_only_in_rules=sorted(workflow.READ_TOOLS - actual),
                numerical_only_in_rules=sorted(execution.NUMERICAL_RUNS - actual))
    if path := os.getenv("A00_INVENTORY"):
        Path(path).write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)+"\n",
                              encoding="utf-8", newline="\n")
    assert not data["policy_only"]
    assert not data["read_only_in_rules"]
    assert not data["numerical_only_in_rules"]
    assert not data["unscoped"]
    assert not any(map(is_retired, actual))
    assert not obsolete & actual
    assert not any(name.startswith(retired_prefixes) for name in actual)
    assert names(base.snapshot()) == actual - base.hidden_names
    assert cold == workflow.CORE_TOOLS
    assert set().union(cold, *offers.values()) == names(snapshot)
    assert not base.hidden_names.intersection(names(snapshot))
    assert not names(planner.snapshot()).intersection(actual)
    assert not names(mapping.snapshot()).intersection(actual)
