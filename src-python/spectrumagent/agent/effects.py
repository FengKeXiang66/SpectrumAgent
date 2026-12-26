"""Per-call decisions for the bounded workflow. No provider-supplied effect flags."""
from dataclasses import dataclass
import json

from spectrumagent.data import DataError
from .tool_context import DraftBinding
from .tool_policy import DraftFact, Effect, V2_POLICIES, validated_arguments


def stale():
    return DataError("DRAFT_BINDING_CHANGED", "草稿或执行依据缺失或已变化，请拒绝旧卡并重新核对方案")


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


def review_calls(tools, row):
    """Check the entire persisted proposal, including skipped and completed slots."""
    from .local_admin import require_agent_access
    from .llm import require_safe_record
    from .open_access import MAX_TOOL_CALLS
    from .tool_policy import is_retired
    from .execution import numerical_confirmation
    calls = json.loads(row['calls_json'])
    if not isinstance(calls, list) or not calls or any(
            not isinstance(c, dict) or not isinstance(c.get('name'), str)
            or not isinstance(c.get('arguments'), dict)
            or not isinstance(c.get('id'), str) or not c['id'] for c in calls):
        raise DataError('INVALID_REQUEST', '原计划缺少调用身份或参数，请拒绝旧卡后重新审阅。')
    require_agent_access(c['name'] for c in calls)
    require_safe_record(row['calls_json'])
    if len(calls) > MAX_TOOL_CALLS:
        raise DataError('TOOL_SEQUENCE_LIMIT', '原计划超出当前工具上限，请拒绝后重新审阅。')
    if len({c['id'] for c in calls}) != len(calls):
        raise DataError('INVALID_REQUEST', '原计划的调用身份重复，请拒绝后重新审阅。')
    bindings = json.loads(row.get('draft_bindings_json') or '{}')
    if not isinstance(bindings, dict):
        raise stale()
    for index, call in enumerate(calls):
        name = call['name']
        if is_retired(name) or name not in V2_POLICIES:
            raise DataError('TOOL_NOT_FOUND', '原计划包含已停用的工具，请拒绝旧卡后重新审阅。')
        policy = tools.resolve(name).policy
        args = validated_arguments(tools, name, call['arguments'])
        if policy.count_as == 'draft' and not args.get('draft_id') and str(index) not in bindings:
            raise stale()
        # Compatibility reads and independently confirmed numerical operations
        # retain their contracts. A historical plan cannot enable hidden mutations.
        effect = policy.effect(args)
        cancellation = effect is Effect.CONTROL and args.get('action') == 'cancel'
        if policy.hidden and effect.writes and not cancellation and numerical_confirmation(call) is None:
            raise DataError('OPERATION_NOT_AUTHORIZED', '该历史操作只能在专用入口处理，请拒绝旧卡。')
    return calls


def resume_offset(db, row, pending, group, steps):
    """Match one native prefix, counting neither displays nor a pending call twice."""
    from .execution import display_only
    from .open_access import MAX_WORKFLOW_BATCHES, MAX_WORKFLOW_STEPS
    calls = group.calls
    names = {call['name'] for call in calls}
    offset = 0
    for step in steps:
        if step['status'] == 'rejected':
            continue
        if pending and display_only(step, names) and step['status'] == 'ok' and step['tool'] not in V2_POLICIES:
            continue
        call = calls[offset] if pending and offset < len(calls) else None
        if (not call or step['tool'] != call['name']
                or step['tool_call_id'] not in (None, call['id'])
                or json.loads(step['arguments_json']) != call['arguments']
                or step['status'] != ('human_check_pending' if step['id'] == pending['id'] else 'ok')):
            raise DataError('INVALID_REQUEST', '已执行步骤与原计划不符，请拒绝旧卡并核对执行记录。')
        offset += 1
    if pending and (not offset or steps[-1] != pending):
        raise DataError('INVALID_REQUEST', '确认对象已变化，请核对当前卡片。')
    batches, count = db.execute("""SELECT COUNT(DISTINCT r.id), COUNT(s.id)
        FROM agent_round r LEFT JOIN agent_step s ON s.round_id=r.id AND s.session_id=r.session_id
        WHERE r.session_id=? AND COALESCE(r.turn_id,r.id)=?""",
        (row['session_id'], row.get('turn_id') or row['id'])).fetchone()
    if batches > MAX_WORKFLOW_BATCHES or count + len(calls) - offset > MAX_WORKFLOW_STEPS:
        raise DataError('AGENT_BUDGET_EXCEEDED', '原任务超出当前执行上限，请核对已有进度后重新审阅。')
    return offset


def decide_group(tools, calls, *, resumed=None, start=0, steps=(), experiment=False):
    """Simulate only changes to draft identity/source. Keep all domain gates."""
    from .tool_policy import TRIAL_READS, PLANNING
    if any(c['name'] in TRIAL_READS for c in calls) and (resumed or len(calls) != 1):
        raise DataError('OPERATION_NOT_AUTHORIZED', '查询和试算仅限本轮单独执行。')
    if any(c['name'] in PLANNING for c in calls) and (resumed or len(calls) != 1):
        raise DataError('OPERATION_NOT_AUTHORIZED', '标注规划只能在本轮单独提出，不能混合执行或从审批恢复。')
    from .experiment_authorization import protected
    from .experiment_arguments import IMAGE_PREVIEW
    for call in calls:
        name, args = call['name'], call['arguments']
        if protected(name, args) or name in (IMAGE_PREVIEW, 'experiments.workspace_split'):
            if resumed or len(calls) != 1:
                raise DataError('OPERATION_NOT_AUTHORIZED', '实验编辑和预检需重新核对独立授权。')
    effective = (list(tools.preflight_group(calls)) if hasattr(tools, "preflight_group")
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
        if call['name'] in TRIAL_READS and (args != call['arguments'] or policy.effect(args) != Effect.READ):
            raise DataError('OPERATION_NOT_AUTHORIZED', '试算参数或权限已变化。')
        if policy.count_as == 'planning' and args != call['arguments']:
            raise DataError('OPERATION_NOT_AUTHORIZED', '标注规划参数已变化，请重新提出。')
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
                if slot not in saved:
                    raise stale()
                target = saved[slot]
                if args.get('new_plan') and target is not None:
                    raise stale()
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
    from .observations import check_group
    check_group(calls, effective, effects)
    if experiment:
        for index, (call, effect) in enumerate(zip(calls, effects)):
            policy = tools.resolve(call["name"]).policy
            if policy.experiment and effect.writes and (
                    index != len(calls)-1 or any(e is not Effect.READ for e in effects[:index])):
                raise DataError('EXPERIMENT_TOOL_PROTOCOL', '请先查询输入，最后只调用一个方案写入工具。')
    from .authorization import scope_query
    if any(e.writes for e in effects) and any(
            scope_query(call['name'], call['arguments']) or scope_query(call['name'], args)
            for call, args in zip(calls, effective, strict=True)):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请单独查询图片范围，本组未执行任何操作')
    return Group(calls, effects, bindings, start, dependencies)


def _key(tools, name, arguments):
    # Include defaults even for old rows. Patches retain omission vs explicit null.
    tool = tools.resolve(name)
    args = validated_arguments(tools, name, arguments)
    return tool.policy.repeat_key(args)


def check_repeat(machine, turn_id, call, effect):
    name = call["name"]
    key = _key(machine.tools, name, call["arguments"])
    limit = 2 if effect is Effect.READ else 1
    for batch in machine.store.turn_rounds(machine.session_id, turn_id):
        steps = machine.store.steps(machine.session_id, batch["id"])
        for step in steps:
            if step["status"] not in {"ok", "error"} or step["tool"] != name:
                continue
            if step['status'] == 'error' and json.loads(step['result_summary']).get('retryable') is True:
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
