"""Visibility views of the live v2 policies. Authorization stays with the scoped registry."""
from types import MappingProxyType

from .tool_policy import CORE_TOOLS, EXPERIMENT_KITS, FOCUSED_CORE, KIT_NAMES, V2_POLICIES


KIT_MEMBERS = MappingProxyType({
    kit: frozenset(p.name for p in V2_POLICIES.values() if not p.hidden and kit in p.kits)
    for kit in KIT_NAMES
})
ANALYSIS_KITS = MappingProxyType({kit: KIT_MEMBERS[kit] for kit in EXPERIMENT_KITS})
WORKSPACE_KITS = MappingProxyType({kit: members for kit, members in KIT_MEMBERS.items()
                                   if kit not in EXPERIMENT_KITS})


def tool_kits(name):
    policy = V2_POLICIES.get(name)
    return frozenset(policy.kits) if policy else frozenset()


def unavailable_analysis_kits(available_names):
    # Shared reads (dataset discovery, operator catalogue) never unlock a kit.
    return {kit for kit, members in ANALYSIS_KITS.items()
            if not any(V2_POLICIES[name].experiment for name in members & available_names)}


def request_tools(tools, active_kits):
    """Select tools from the already scope-filtered live catalogue."""
    focused = active_kits & ANALYSIS_KITS.keys() and not active_kits & WORKSPACE_KITS.keys()
    core = FOCUSED_CORE if focused else CORE_TOOLS
    return [tool for tool in tools
            if (policy := V2_POLICIES.get(tool['function']['name'])) and not policy.hidden
            and (policy.name in core or not active_kits.isdisjoint(policy.kits))]


def missing_kit(name, available_names, unavailable):
    from spectrumagent.data import DataError
    kits = tool_kits(name) - unavailable
    if name not in available_names or not kits:
        raise DataError("TOOL_NOT_FOUND", "工具未在当前会话中提供")
    return 'results' if 'results' in kits else min(kits)
