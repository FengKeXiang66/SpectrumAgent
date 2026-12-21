"""Per-call decisions for the bounded workflow. No provider-supplied effect flags."""
from dataclasses import dataclass
import json

from spectrumagent.data import DataError
from .tool_context import DraftBinding
from .tool_policy import DraftFact, Effect, V2_POLICIES


def stale():
    return DataError("DRAFT_BINDING_CHANGED", "原草稿或执行依据已变化，请重新核对方案")


def _receipt(call, steps):
    """Look up one native call in its own round, excluding controller projections."""
    for step in steps:
        if (step["status"] == "ok" and step["tool_call_id"] == call["id"]
                and step["tool"] == call["name"] and json.loads(step["arguments_json"]) == call["arguments"]):
            return json.loads(step["result_summary"])
    return None


@dataclass
class Group:
    calls: list
    effects: list[Effect]
    # Original zero-based positions, independent of provider ids and plan slicing.
    # A value of null admits creation, a string pins a read, an int binds a receipt.
    bindings: dict
    start: int
    # In-memory only. A predicted source is not proof that the save succeeded.
    save_dependencies: dict[int, dict]

    def binding(self, index, steps):
        slot = str(self.start + index)
        if slot not in self.bindings:
            return None
        target = self.bindings[slot]
        if type(target) is int:
            if not self.start <= target < self.start + index:
                raise stale()
            producer = self.calls[target - self.start]
            receipt = _receipt(producer, steps)
            target = receipt.get("draft_id") if receipt else None
            if not isinstance(target, str) or not target:
                raise stale()
        save = self.save_dependencies.get(self.start + index)
        if save is not None:
            receipt = _receipt(save, steps)
            if (not receipt or receipt.get("draft_id") != target
                    or receipt.get("recipe_id") != save["arguments"].get("recipe_id")
                    or receipt.get("recipe_version_id") != self.calls[index]["arguments"]["source_recipe_version_id"]):
                raise stale()
        return DraftBinding(target)


def decide_group(tools, calls, *, resumed=None, start=0, steps=()):
    """Simulate only changes to draft identity/source. Keep all domain gates."""
    effective = (tools.preflight_group(calls) if hasattr(tools, "preflight_group")
                 else [c["arguments"] for c in calls])
    effects, bindings = [], {}
    saved = json.loads(resumed.get("draft_bindings_json") or "{}") if resumed else None
    current = None
    loaded = False
    saves, dependencies = {}, {}
    for index, (call, args) in enumerate(zip(calls, effective, strict=True), start):
        policy = tools.resolve(call["name"]).policy
        if policy is None:
            raise DataError("TOOL_NOT_FOUND", "工具缺少执行策略")
        rule = policy.count_as
        if rule == "draft" and not args.get("draft_id"):
            slot = str(index)
            if saved is None:
                if not loaded and not args.get("new_plan"):
                    current = tools.draft_fact()
                    loaded = True
                fact = current
            else:
                # Never classify a historical call using today's current pointer.
                if slot not in saved and not args.get("new_plan"):
                    raise stale()
                target = saved.get(slot)
                bindings[slot] = target
                if target is None:
                    effects.append(Effect.WRITE)
                    continue
                if type(target) is int:
                    if not start <= target < index or args.get("new_plan"):
                        raise stale()
                    effects.append(Effect.READ)
                    continue
                if not isinstance(target, str) or not target:
                    raise stale()
                fact = tools.draft_fact(target)
            # A completed read may precede a save that has already changed its source.
            receipt = _receipt(call, steps)
            if receipt is not None:
                if receipt.get("draft_id") != fact.target:
                    raise stale()
                fact = DraftFact(fact.target, receipt.get("source_recipe_version_id"))
            elif fact and fact.target in saves and args.get("source_recipe_version_id") and not args.get("new_plan"):
                save, recipe_id = saves[fact.target]
                # Only pending overwrites predict a known source. After a human
                # pause a completed save must already be reflected in the database.
                if _receipt(save, steps) is None:
                    fact = DraftFact(fact.target, tools.recipe_source(recipe_id) if recipe_id else None)
            effect = policy.effect(args, fact)
            if effect.writes:
                if saved is not None:
                    raise stale()
                current = DraftFact(index, args.get("source_recipe_version_id"))
                loaded = True
                bindings[slot] = None
            else:
                bindings[slot] = fact.target
                if fact.target in saves and args.get("source_recipe_version_id"):
                    dependencies[index] = saves[fact.target][0]
        else:
            effect = policy.effect(args)
            if saved is None and rule == "edit_recipe":
                current = DraftFact(index, tools.recipe_source(args["recipe_id"]))
                loaded = True
            if rule == "save_recipe":
                saves[args["draft_id"]] = call, args.get("recipe_id")
        effects.append(effect)
    return Group(calls, effects, bindings, start, dependencies)


def _key(tools, name, arguments):
    # Include defaults even for old rows. Patches retain omission vs explicit null.
    tool = tools.resolve(name)
    args = tools.validate(name, arguments).model_dump(
        mode="json", exclude_unset=name.startswith("experiments.") or name == "modeling.regression_plan_update")
    return tool.policy.repeat_key(args)


def check_repeat(machine, turn_id, call, effect):
    name = call["name"]
    key = _key(machine.tools, name, call["arguments"])
    limit = 2 if effect is Effect.READ else 1
    if effect.writes and hasattr(machine.tools, "explicit_repeat_limit"):
        limit = machine.tools.explicit_repeat_limit(name)
    for batch in machine.store.turn_rounds(machine.session_id, turn_id):
        steps = machine.store.steps(machine.session_id, batch["id"])
        for step in steps:
            if step["status"] not in {"ok", "error"} or step["tool"] != name:
                continue
            if _key(machine.tools, name, json.loads(step["arguments_json"])) == key:
                if effect.writes and prior_effect(batch, step, steps) is Effect.READ:
                    continue
                limit -= 1
                if not limit:
                    raise DataError("AGENT_NO_PROGRESS", "助手重复了相同操作，已停止重复执行并保留进度")


def prior_effect(batch, step, steps=()):
    """Conservative recovery for old steps, including failed or unprojected writes."""
    policy = V2_POLICIES.get(step["tool"])
    if not policy:
        return Effect.WRITE
    args = json.loads(step["arguments_json"])
    if policy.count_as == "draft" and not args.get("draft_id"):
        if step["status"] != "ok" or args.get("new_plan") or not step.get("tool_call_id"):
            return Effect.WRITE
        bindings = json.loads(batch.get("draft_bindings_json") or "{}")
        calls = json.loads(batch["calls_json"])
        slots = [i for i, call in enumerate(calls) if call["id"] == step["tool_call_id"]]
        if len(slots) != 1:
            return Effect.WRITE
        index = slots[0]
        receipt = _receipt(calls[index], [step])
        target = bindings.get(str(index))
        if type(target) is int and 0 <= target < index:
            producer = _receipt(calls[target], steps)
            target = producer.get("draft_id") if producer else None
        if (not receipt or not isinstance(target, str) or not target
                or receipt.get("draft_id") != target):
            return Effect.WRITE
        return policy.effect(args, DraftFact(target, receipt.get("source_recipe_version_id")))
    if policy.count_as == "task":
        args.setdefault("action", "get")
    return policy.effect(args)
