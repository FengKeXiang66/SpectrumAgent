"""Bounded observe/act loop for the versioned conversational workflow skill."""
from hashlib import sha256
import json
import sqlite3
from time import perf_counter_ns

from spectrumagent.data import DataError
from spectrumagent.data.validation import PARAMETER_ERRORS, INPUT_ERRORS, parameter_answer, safe_error
from . import context as memory, route_trace
from .llm import validate_tool_response
from .open_access import OPEN_ACCESS, MAX_TOOL_CALLS, MAX_WORKFLOW_BATCHES, MAX_WORKFLOW_STEPS
from . import authorization, workbench_turn as workbench
from .execution import RequestCancelled, confirmation_for, display_only, plan_summary
from .tool_policy import ENABLE_KIT, Effect, validated_arguments
from .local_admin import require_agent_access
from .tool_catalog import missing_kit, request_tools, tool_kits, unavailable_analysis_kits
from .effects import check_repeat, decide_group, prior_effect, review_calls
from .task_evidence import artifacts, draft_parameter_stall
from .workflow_messages import instructions, readable, request_hints


def _messages(machine, version, state, content, turn_id, *, reasoning_by_round=None, active_kits=frozenset(),
              facts=None):
    result = instructions(version, state, active_kits)
    result.extend(machine._history_messages(version, exclude_turn_id=turn_id))
    result.extend(request_hints(state, content, active_kits, facts))
    result.append({"role": "user", "content": content})
    if turn_id:
        for row in machine.store.turn_rounds(machine.session_id, turn_id):
            reasoning = reasoning_by_round.get(row["id"]) if reasoning_by_round is not None else None
            result.extend(machine._round_messages(row, reasoning_content=reasoning))
    return result


def generate(machine, *, content=None, workspace=None, continuation=None, decision=None, plan=None, guard=None, annotation_preview=None):
    from .state import State
    from .task import evaluate_task, RECOVERABLE, REVISION_CONFLICTS, SOURCE_ERRORS
    store, session_id = machine.store, machine.session_id
    row, turn_id, creation_attempted = None, None, False
    reasoning_by_round = {}
    workspace_sent = None
    observed = workbench.Observations()
    state = {}
    mapping = ""
    model_note = ''
    control = getattr(machine, 'control', None)
    check_request = control.check if control else None
    correction, correction_used, write_attempted = None, False, False
    retried_revisions = set()

    def turn_step_count():
        return sum(len(store.steps(session_id, batch['id'])) for batch in store.turn_rounds(session_id, turn_id))

    def present(events=None):
        """Persist projections in order. They have no native call id or execution effect."""
        from .experiment_receipts import DisplayStep
        nonlocal row, turn_id
        if row is None:
            row = store.new_round(session_id, content, [], 'running')
            turn_id = row['turn_id']
        if events is None:
            events = single.receipts.restart(turn_id, check_request)
        for item in events:
            if isinstance(item, DisplayStep):
                yield machine._step_event(store.add_step(row, item.tool, {}, 'ok', item.summary, 0))
                continue
            store.save_answer(row['id'], item.text)
            store.round_status(row['id'], 'done')
            yield ('clarify' if item.clarify else 'done'), {
                'question' if item.clarify else 'content': item.text, 'step_count': turn_step_count(),
                'task_result': 'needs_input' if item.clarify else 'succeeded',
            }
            return True
        return False

    def parameter_reply(error):
        # End this request immediately. A later user correction is a new request;
        # no model retry can repeat an invalid call or run dependent writes.
        answer = parameter_answer(error) + '。此前完成项已保留。'
        store.save_answer(row['id'], answer)
        store.round_status(row['id'], 'done')
        yield 'clarify', {'question': answer, 'task_result': 'needs_input',
                         'request_status': 'finished', 'reply_status': 'needs_input'}

    def task_result():
        evidence = artifacts(store.database, session_id, turn_id, state,
                             last_status=observed.last_status, batch_status=observed.batch_status)
        return evaluate_task(state, evidence)

    def reference_answer(reply):
        answer, clarify = reply.text, reply.clarify
        nonlocal row, creation_attempted
        if row is None:
            creation_attempted = True
            row = store.new_round(session_id, content, [], "done")
        else:
            store.round_status(row["id"], "done")
        store.save_context(session_id, state)
        store.save_answer(row["id"], answer)
        visible = observed.visible(state, content)
        if visible:
            yield "workspace", visible
        machine.state = State.CLARIFY if clarify else State.DONE
        payload = {"question" if clarify else "content": answer, "task_result": task_result(),
                   "pending_clarify": state.get("pending_clarify")}
        if not clarify:
            payload["step_count"] = len(store.steps(session_id, row["id"]))
        if reply.needs_targets:
            payload.update(task_result='needs_input', reply_status='needs_input', annotation_target_cube_ids=[])
        yield "clarify" if clarify else "done", payload

    def observe_step(call, effect, step, error):
        """Consume exactly one newly executed native step, including a claimed pending slot."""
        nonlocal state, followup_kit
        if followup_kit and not error and followup_kit not in tool_kits(call['name']):
            followup_kit = None
        if call['name'] == ENABLE_KIT and not error:
            enabled_kits.add(call['arguments']['kit'])
            yield machine._step_event(step)
            return None, False

        result = json.loads(step['result_summary'])
        state = observed.observe(state, call, result, effect, not error, row['id'])
        store.save_context(session_id, state)
        yield machine._step_event(step)
        if reply := workbench.scope_answer(call, result, error):
            yield from reference_answer(reply)
            return result, True
        if not error and (stalled := draft_parameter_stall(store, session_id, turn_id, step, result)):
            store.save_answer(row['id'],stalled)
            store.round_status(row['id'],'done')
            yield 'clarify',{'question':stalled,'task_result':'needs_input'}
            return result, True
        return result, False

    try:
        if continuation and (decision == 'reject' or plan and plan[0] == 'reject'):
            try:
                step, payload = store.reject_confirmation(session_id, continuation, plan, guard)
            except DataError:
                if guard is None:
                    raise
                from .state import _choose_card
                yield from _choose_card()
                return
            if step:
                yield machine._step_event(step)
            machine.state = State.DONE
            yield 'done', payload
            return
        version = store.skill(session_id)
        # The tool catalogue comes from the live registry, not the stored skill row:
        # the two can disagree after an upgrade, and only the live catalogue describes
        # what the model may actually call. Prompt and examples still come from the skill.
        tools = machine.tools.snapshot()
        available_names = {tool['function']['name'] for tool in tools}
        # Shared public reads alone must not unlock a global kit in a work session.
        unavailable_kits = unavailable_analysis_kits(available_names)
        single = None
        if getattr(machine.tools, 'experiment_dialogue', None):
            from .single_loop import SingleLoop
            single = SingleLoop(machine, tools, content)
        enabled_kits = set(single.context.kits) if single else set()
        state = memory.upgrade_context(store.context(session_id))
        if hasattr(machine.tools, 'hydrate'):
            state = machine.tools.hydrate(state)
            machine.tools.check_workspace(workspace)
        prior_steps = store.steps(session_id)
        last_tool = next((step["tool"] for step in reversed(prior_steps) if step["status"] in {"ok", "error"}), None)
        prior_rounds = store.rounds(session_id)
        latest_turn = (prior_rounds[-1].get("turn_id") or prior_rounds[-1]["id"]) if prior_rounds else None
        recent_ids = {r["id"] for r in prior_rounds if (r.get("turn_id") or r["id"]) == latest_turn}
        followup_kit = workbench.editor_followup(machine.tools, state, prior_steps, recent_ids) if continuation is None else None
        if continuation is None:
            action = workbench.initial_action(machine.tools, state, content, workspace)
            if isinstance(action, workbench.Answer):
                yield from reference_answer(action)
                return
            if action:
                store.save_context(session_id, state)
                creation_attempted = True
                row = store.new_round(session_id, content, [], 'running')
                payload = machine.tools.start_annotation_mode(action, state)
                store.save_answer(row['id'], payload['content'])
                store.round_status(row['id'], 'done')
                machine.state = State.DONE
                yield 'done', payload
                return
            requested = memory.reference_request(state, content)
            kind, item, _ = memory.resolve_reference(state, content, last_tool, recent_round_ids=recent_ids)
            state = memory.remember_user(state, content, workspace, last_tool, recent_round_ids=recent_ids)
            local_reference = not single or memory.reference_only(content)
            if local_reference and (refresh := workbench.refresh_request(state)):
                read_tool, arguments = refresh
                creation_attempted = True
                row = store.new_round(session_id, content, [], "running")
                started = perf_counter_ns()
                error = None
                try:
                    result = machine.tools.invoke(read_tool, arguments)
                except Exception as exc:
                    error = exc if isinstance(exc, DataError) else DataError("TOOL_FAILED", "列表刷新失败")
                    result = {"error": error.code}
                # Controller reads are audited but have no model tool_call_id.
                # They must never count as native model calls in L0 evidence.
                step = store.add_step(row, read_tool, arguments, "error" if error else "ok", result,
                                      (perf_counter_ns() - started) // 1_000_000)
                last_status, last_tool = result.get("status"), read_tool
                state = memory.observe(state, read_tool, arguments, result, row["id"])
                store.save_context(session_id, state)
                event, payload = machine._step_event(step)
                yield event, {**payload, "pending_clarify": state.get("pending_clarify")}
                if error:
                    raise error
                recent_ids.add(row["id"])
                kind, item, _ = memory.resolve_reference(state, content, last_tool, recent_round_ids=recent_ids)
                state = memory.remember_user(state, content, workspace, last_tool, recent_round_ids=recent_ids)
                mapping = memory.reference_mapping(kind, item, refreshed=True) if item else "已刷新列表。"
            if local_reference and (question := workbench.clarify_reference(state, mapping)):
                yield from reference_answer(question)
                return
            if requested and item:
                mapping = mapping or memory.reference_mapping(kind, item)
                if memory.reference_only(content):
                    yield from reference_answer(workbench.Answer(mapping))
                    return
            if lookup := workbench.dataset_request(state, content, last_tool, kind, item, local=not single):
                name, query = lookup
                resolved = machine.tools.invoke(name, query)
                if answer := workbench.dataset_question(resolved):
                    creation_attempted = True
                    row = store.new_round(session_id, content, [], "done")
                    store.save_answer(row["id"], answer)
                    store.save_context(session_id, state)
                    yield "clarify", {"question": answer}
                    return
                state = memory.observe(state, name, {}, resolved)
                # Reapply explicit task-local permission AFTER the reference
                # is hydrated, so resolving a new cube cannot inherit old consent.
                state = memory.remember_user(state, content, last_tool=last_tool, recent_round_ids=recent_ids)
            if hasattr(machine.tools, 'capture_intent'):
                try:
                    machine.tools.capture_intent(content, workspace, state)
                finally:
                    # Explicit refusals/preferences survive an unresolved target.
                    store.save_context(session_id, state)
            store.save_context(session_id, state)
            calls, offset = None, 0
        else:
            resumed, pending = continuation
            machine.tools.user_content = resumed['user_message']
            machine.tools.bind_annotation_turn(resumed, resume=True)
            try:
                original = review_calls(machine.tools, resumed)
                saved_calls, action_info = store.effective_calls(resumed['id'], plan=plan)
                start = (action_info['rolled_back_from'] or 1) - 1
                prefix = store.steps(session_id, resumed['id'])
                if single:
                    for call in original:
                        single.prepare(call['name'], dict(call['arguments']), resumed['user_message'], unavailable_kits)
                if original != saved_calls:
                    # Slicing must not make an invalid original group admissible.
                    decide_group(machine.tools, original, resumed=resumed, steps=prefix, experiment=bool(single))
                group = decide_group(machine.tools, saved_calls, resumed=resumed, start=start,
                                     steps=prefix, experiment=bool(single))
                if pending:
                    blocked = authorization.request_refusal(state, resumed['user_message'], {
                        'name': pending['tool'], 'arguments': json.loads(pending['arguments_json'])
                    }, open_access=OPEN_ACCESS)
                    if blocked:
                        raise DataError('OPERATION_NOT_AUTHORIZED', blocked)
                offset = store.claim_confirmation(session_id, continuation, plan=plan, group=group,
                                                  prefix=prefix, guard=guard, tools=machine.tools)
            except DataError:
                if guard is None:
                    raise
                from .state import _choose_card
                yield from _choose_card()
                return
            row = resumed
            turn_id = row.get("turn_id") or row["id"]
            content = row["user_message"]
            for batch in store.turn_rounds(session_id, turn_id):
                steps = store.steps(session_id, batch['id'])
                native_names = {call['name'] for call in json.loads(batch['calls_json'])}
                for step in steps:
                    result = json.loads(step['result_summary'])
                    if step['status'] == 'rejected':
                        correction_used |= result.get('error') in ('TOOL_ARGS_INVALID', 'TOOL_KIT_NOT_ENABLED')
                    if step['status'] not in {'ok', 'error'} or display_only(step, native_names):
                        continue
                    if step['tool'] == ENABLE_KIT and step['status'] == 'ok':
                        enabled_kits.add(json.loads(step['arguments_json'])['kit'])
                    if result.get('error') in REVISION_CONFLICTS:
                        retried_revisions.add(step['tool'])
                    previous = prior_effect(batch, step, steps)
                    write_attempted |= previous.writes
                    observed.batch(step['tool'], result, previous, step['status']=='ok')
            calls = group.calls
            if pending:
                completed = [step for step in prefix if step["status"] != "rejected"]
                call, effect = calls[offset - 1], group.effects[offset - 1]
                check_repeat(machine, turn_id, call, effect)
                if getattr(machine, 'control', None) is not None:
                    yield 'progress', {'phase': 'tool', 'tool': call['name']}
                write_attempted |= effect.writes
                binding = group.binding(offset - 1, completed)
                step, error = machine._execute(row, call, pending, binding=binding)
                _, stop = yield from observe_step(call, effect, step, error)
                if stop:
                    return
                if error:
                    raise error
        while True:
            visible = observed.visible(state, content)
            if visible and visible != workspace_sent:
                workspace_sent = visible
                yield "workspace", visible
            if calls is None:
                machine.state = State.PARSE if row is None else State.INTERPRET
                if getattr(machine, 'control', None) is not None:
                    yield 'progress', {'phase': 'model'}
                if single:
                    single.context.bind(content, enabled_kits)
                    if single.context.restart_pending:
                        yield from present()
                        return
                active_kits = workbench.context_kits(state) | enabled_kits
                if followup_kit:
                    active_kits.add(followup_kit)
                offered_tools = request_tools(tools, active_kits)
                offered_names = {tool['function']['name'] for tool in offered_tools}
                from .session_facts import machine_facts
                facts = machine_facts(machine, include_document=bool(single and single.context.needs_document(enabled_kits)))
                messages = _messages(machine, version, state, content, turn_id, facts=facts,
                                     reasoning_by_round=reasoning_by_round, active_kits=active_kits)
                if single:
                    if correction:
                        messages.append({'role': 'system', 'content': correction})
                    messages = single.context.messages(messages, content, enabled_kits, workflow=facts.workflow)
                preview_names = set()
                if annotation_preview and row is None:
                    from . import annotation_planner
                    turn, before = annotation_preview
                    previews = annotation_planner.preview_tools(turn)
                    preview_names = {tool['function']['name'] for tool in previews}
                    offered_tools = [*offered_tools, *previews]
                    messages.insert(1, annotation_planner.preview_messages(turn))
                route_trace.offered(offered_tools)
                reply = machine._chat(messages, offered_tools, available_names=available_names)
                route_trace.selected(reply, offered_tools)
                correction = None
                validate_tool_response(reply)
                require_agent_access(call.name for call in reply.tool_calls)
                if any(call.name in preview_names for call in reply.tool_calls):
                    route_trace.mark("annotation_preview")
                    yield from annotation_planner.execute_preview(turn, before, reply.tool_calls)
                    return
                model_note = (reply.content or '').strip()
                if not reply.tool_calls:
                    if row is None:
                        creation_attempted = True
                        row = store.new_round(session_id, content, [], "done")
                        turn_id = row["turn_id"]
                    else:
                        store.round_status(row["id"], "done")
                    answer = readable(single.context.redact(reply.content or "") if single else reply.content or "", state)
                    if mapping:
                        answer = mapping + "\n" + answer
                    store.save_answer(row["id"], answer)
                    count = turn_step_count()
                    machine.state = State.DONE
                    yield "done", {"content": answer, "step_count": count, 'request_status':'finished',
                                   **observed.reply_status(machine.tools, state, count, task_result())}
                    return
                batches = store.turn_rounds(session_id, turn_id) if turn_id else []
                step_count = sum(len(store.steps(session_id, batch["id"])) for batch in batches)
                if len(batches) >= MAX_WORKFLOW_BATCHES or step_count >= MAX_WORKFLOW_STEPS:
                    raise DataError("AGENT_BUDGET_EXCEEDED", "本次任务达到连续执行上限，已保留进度，请检查执行记录后继续")
                names = [call.name for call in reply.tool_calls]
                calls, rejected = [], []
                for index, call in enumerate(reply.tool_calls):
                    started = perf_counter_ns()
                    try:
                        if index >= MAX_TOOL_CALLS or step_count + index >= MAX_WORKFLOW_STEPS:
                            raise DataError("TOOL_SEQUENCE_LIMIT", "工具序列超限")
                        if call.name not in offered_names:
                            machine.tools.resolve(call.name)  # work scope still rejects forged global/unknown calls
                            kit = missing_kit(call.name, available_names, unavailable_kits)
                            if not single or not single.enable_missing(kit, content, enabled_kits):
                                raise DataError("TOOL_KIT_NOT_ENABLED",
                                                f"请先调用 tools.enable_kit，kit={kit}，再在后续调用使用该工具", kit=kit)
                            offered_tools = request_tools(tools, active_kits | enabled_kits)
                            offered_names = {tool['function']['name'] for tool in offered_tools}
                            if single.context.restart_pending:
                                break
                        arguments = validated_arguments(machine.tools, call.name, call.arguments_json)
                        if single:
                            single.prepare(call.name, arguments, content, unavailable_kits)
                        arguments = memory.resolve_arguments(state, call.name, arguments)
                        calls.append({"id": call.id, "name": call.name, "arguments": arguments})
                    except DataError as error:
                        raw = call.arguments_json.encode("utf-8")
                        rejected.append((call.name, {"_raw_sha256": sha256(raw).hexdigest(),
                            "_raw_bytes": len(raw)}, error,
                            (perf_counter_ns() - started) // 1_000_000))
                if single and single.context.restart_pending:
                    yield from present()
                    return
                if row is not None:
                    store.round_status(row["id"], "done")
                if any(error.code == 'SESSION_SCOPE_MISMATCH' for _, _, error, _ in rejected):
                    raise DataError('SESSION_SCOPE_MISMATCH','本组包含范围外操作，整组未执行')
                retryable_parameter = single.correction_error(rejected) if single else None
                if rejected:
                    # No partial operation on an invalid group. Kit activation is
                    # the only permitted continuation on a missing-kit response.
                    calls = [c for c in calls if c['name'] == ENABLE_KIT and
                             all(err.code == 'TOOL_KIT_NOT_ENABLED' for _,_,err,_ in rejected)]
                group = decide_group(machine.tools, calls, experiment=bool(single))
                needs_plan = authorization.plan_required(group, open_access=OPEN_ACCESS)
                creation_attempted = True
                row = store.new_round(session_id, content, calls, "plan_check" if needs_plan else "running",
                                      turn_id=turn_id, draft_bindings=group.bindings)
                turn_id = row["turn_id"]
                if hasattr(machine.tools, 'bind_annotation_turn'):
                    machine.tools.bind_annotation_turn(row)
                if reply.reasoning_content is not None:
                    reasoning_by_round[row["id"]] = reply.reasoning_content
                for name, arguments, error, elapsed in rejected:
                    summary = safe_error(error)
                    yield machine._step_event(store.add_step(row, name, arguments, "rejected", summary, elapsed))
                if retryable_parameter and retryable_parameter.code in ('TOOL_ARGS_INVALID', 'TOOL_KIT_NOT_ENABLED'):
                    if correction_used or write_attempted or any(
                            err.code not in ('TOOL_ARGS_INVALID', 'TOOL_KIT_NOT_ENABLED')
                            or err.payload.detail == '模型不得提供服务端操作身份或授权上下文'
                            for _, _, err, _ in rejected):
                        yield from parameter_reply(retryable_parameter)
                        return
                    correction_used = True
                    correction = single.correction_hint(retryable_parameter)
                    if not calls:
                        calls = None
                        continue
                invalid = next((error for _, _, error, _ in rejected if error.code in PARAMETER_ERRORS), None)
                if single and rejected:
                    events, invalid = single.rejected_group(names, rejected, retryable_parameter, invalid, turn_id, check_request)
                    if events is not None:
                        yield from present(events)
                        return
                if invalid is not None:
                    yield from parameter_reply(invalid)
                    return
                if rejected and not retryable_parameter:
                    raise rejected[0][2]
                if needs_plan:
                    machine.state = State.PLAN_CHECK
                    yield "plan", {"plan_id": row["id"], "steps": [
                        {"seq": i, "tool": call["name"], "summary": plan_summary(call),
                         "gpu": machine.tools.resolve(call["name"]).gpu,
                         "estimate_ms": machine.tools.resolve(call["name"]).estimate_ms}
                        for i, call in enumerate(calls, 1)], "reason": (mapping + "\n" if mapping else "") + "执行计划待确认"}
                    return
                offset = 0
            for index in range(offset, len(calls)):
                call, effect = calls[index], group.effects[index]
                if answer := authorization.request_refusal(state, content, call, open_access=OPEN_ACCESS):
                    if mapping:
                        answer = mapping + "\n" + answer
                    store.save_answer(row["id"], answer)
                    store.round_status(row["id"], "done")
                    yield "clarify", {"question": answer, "task_result": task_result()}
                    return
                tool = machine.tools.resolve(call["name"])
                check_repeat(machine, turn_id, call, effect)
                approval = confirmation_for(tool, call)
                if approval:
                    step = store.add_step(row, call['name'], call['arguments'], 'human_check_pending',
                                          approval.summary, 0, tool_call_id=call['id'])
                    machine.state = State.HUMAN_CHECK
                    yield 'human_check', {'check_id':step['id'], 'tool':call['name'], 'summary':approval.public,
                                          'reason':(mapping+'\n' if mapping else '') + approval.reason}
                    return
                machine.state = State.CALL_TOOL
                if getattr(machine, 'control', None) is not None:
                    yield 'progress', {'phase': 'tool', 'tool': call['name']}
                write_attempted |= effect.writes
                binding = group.binding(index, store.steps(session_id, row['id'])) if group.bindings else None
                step, error = machine._execute(row, call, binding=binding)
                result, stop = yield from observe_step(call, effect, step, error)
                if stop:
                    return
                if result is None:
                    continue
                if error and error.code in REVISION_CONFLICTS:
                    if call['name'] in retried_revisions:
                        raise error
                    retried_revisions.add(call['name'])
                    revision = result.get('latest_revision')
                    if revision is not None:
                        correction = (f"{call['name']} 未应用。最新 expected_revision 为 {revision}。"
                                      "仅重试一次，仍只提交用户要求的修改。")
                    break
                if error and error.code in SOURCE_ERRORS and effect is Effect.READ:
                    break  # Give the model a clean chance to inspect the right source before any dependent write.
                if single and (yield from present(single.after_tool(
                        call, result, error, last=index==len(calls)-1, turn=turn_id, note=model_note, check=check_request))):
                    return
                if error and error.code in INPUT_ERRORS:
                    yield from parameter_reply(error)
                    return
                visible = observed.visible(state, content)
                if visible and visible != workspace_sent:
                    workspace_sent = visible
                    yield "workspace", visible
                if not error and (answer := workbench.modeling_notice(call['name'], result)):
                    store.save_answer(row['id'], answer)
                    store.round_status(row['id'], 'done')
                    yield 'done', {'content':answer, 'step_count':turn_step_count(), 'task_result':task_result()}
                    return
                if error and (error.code not in RECOVERABLE or effect.writes and error.code != "DRAFT_REVISION_CONFLICT"):
                    raise error
            calls = None
    except (GeneratorExit, RequestCancelled):
        if row is not None:
            store.cancel_running(row["id"])
        raise
    except Exception as exc:
        if not isinstance(exc,DataError):
            import structlog
            import traceback
            frames=traceback.extract_tb(exc.__traceback__)
            structlog.get_logger().error('agent_unhandled',error_type=type(exc).__name__,
                function=frames[-1].name if frames else '',line=frames[-1].lineno if frames else 0)
        machine.state = State.ERROR
        error = exc if isinstance(exc, DataError) else DataError("AGENT_FAILED", "编排执行失败")
        try:
            if row is None and content is not None and not creation_attempted:
                store.new_round(session_id, content, [], "error")
            elif row is not None:
                store.cancel_running(row["id"])
        except (sqlite3.Error, DataError):
            error = DataError("AGENT_STORAGE", "编排留痕存储失败")
        yield "error", {"code": error.code, "detail": error.payload.detail,
                        **({'annotation_target_cube_ids':[]} if error.payload.context.get('annotation_target_required') else {}),
                        "task_result": evaluate_task({**state, "last_error": error.code},
                                                     {"run_status": None, "last_status": observed.last_status})}
    finally:
        machine.state = State.IDLE
