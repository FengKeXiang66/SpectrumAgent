"""Visibility views of the live v2 policies. Authorization stays with the scoped registry."""
from types import MappingProxyType

from .tool_policy import EXPERIMENT_KITS, KIT_NAMES, V2_POLICIES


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
