"""Bounded observe/act loop for the versioned conversational workflow skill."""
from hashlib import sha256
import json
import sqlite3
from time import perf_counter_ns

from spectrumagent.data import DataError
from spectrumagent.data.validation import PARAMETER_ERRORS, INPUT_ERRORS, parameter_answer, safe_error
from . import context as memory, observations, route_trace
from .llm import validate_tool_response
from .open_access import OPEN_ACCESS, MAX_TOOL_CALLS, MAX_WORKFLOW_BATCHES, MAX_WORKFLOW_STEPS
from . import authorization, workbench_turn as workbench
from .execution import RequestCancelled, confirmation_for, display_only, plan_summary
from .tool_policy import ENABLE_KIT, Effect, validated_arguments
from .local_admin import require_agent_access
from .tool_catalog import ToolOffer, missing_kit, request_tools as request_tools, tool_kits
from .tool_context import experiment_inputs
from .effects import check_repeat, decide_group, prior_effect, review_calls
from .experiment_arguments import IMAGE_PREVIEW, IMAGE_READS, parameter_call
from .task_evidence import artifacts, draft_parameter_stall
from .workflow_messages import RequestMessages, instructions, readable, request_hints


def _messages(machine, version, state, content, turn_id, *, reasoning_by_round, offer, facts,
              context, preview_names, preview_turn, correction, inquiry=None):
    request = RequestMessages(offer, preview_names, read_only=offer.observation or bool(context and context.image_read_only))
    if context and not offer.observation:
        context.project_sources(offer.kits)
    instructions(request, version, state, has_paths=bool(context and context.paths))
    if offer.observation:
        observations.instructions(request, facts, inquiry)
    elif context:
        context.system(request, facts.workflow)
    if preview_names:
        from .annotation_planner import preview_messages
        preview_messages(request, preview_turn, state, facts)
    if not offer.observation:
        request.extend(machine._history_messages(version, exclude_turn_id=turn_id), 'history')
    request_hints(request, state, content, facts)
    request.extend([{'role': 'user', 'content': content}], 'input')
    if turn_id:
        for row in machine.store.turn_rounds(machine.session_id, turn_id):
            reasoning = reasoning_by_round.get(row["id"])
            request.extend(machine._round_messages(row, reasoning_content=reasoning), 'feedback')
    if correction:
        request.add('correction', correction, 'feedback')
    if context:
        request.messages = context.messages(request.messages, content, offer.kits)
    return request


def generate(machine, *, content=None, workspace=None, continuation=None, decision=None, plan=None, guard=None,
             annotation_preview=None, inquiry=None):
    from .state import State
    from .single_loop import SingleLoop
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
    enabled_kits, enabled_groups, expansions = set(), set(), set()
    recovered = set()
    observing = inquiry is not None
    requested_read = inquiry.required_tool if inquiry else None
    business_started = False
    context_pending = False

    def commit_context():
        """Commit a provisional workspace only on a non-query path, never on discovery."""
        nonlocal context_pending
        if context_pending:
            context_pending = False
            machine.tools.check_workspace(workspace)
            try:
                machine.tools.capture_intent(content, workspace, state)
            finally:
                store.save_context(session_id, state)

    def current_offer():
        if observing:
            if single and single.context.image_read_only:
                observations.deny('workspace_boundary')
            return ToolOffer(tools, (), blocked=single.context.blocked if single else (),
                             only=observations.READS, observation=True)
        active = workbench.context_kits(state) | enabled_kits
        if followup_kit:
            active.add(followup_kit)
        if not single:
            return ToolOffer(tools, active)
        context = single.context
        only = IMAGE_READS if context.image_read_only else None
        if context.parameter_read_only:
            only = {'experiments.draft_get'}
        return ToolOffer(tools, active | context.kits, enabled_groups | context.groups,
                         blocked=context.blocked, only=only)

    def expand(target):
        kit, group = target
        enabled_kits.add(kit)
        if group:
            enabled_groups.add(group)
        expansions.add(target)

    def execute(call, *, pending=None, binding=None):
        nonlocal business_started
        from .tool_context import observation_request
        if observing:
            if not observations.allowed(call['name'], call['arguments']):
                observations.deny('arguments')
            if inquiry:
                inquiry.validate(call['name'], call['arguments'], content)
        business_started |= call['name'] != ENABLE_KIT
        token = experiment_inputs.set(single.context if single and not observing else None)
        read_token = observation_request.set((machine, inquiry) if observing else None)
        try:
            return machine._execute(row, call, pending, binding=binding)
        finally:
            observation_request.reset(read_token)
            experiment_inputs.reset(token)

    def turn_step_count():
        return sum(len(store.steps(session_id, batch['id'])) for batch in store.turn_rounds(session_id, turn_id))

    def finish_query(text, outcome, conclusion):
        nonlocal row, turn_id
        if row is None:
            row = store.new_round(session_id, content, [], 'running')
            turn_id = row['turn_id']
        store.save_answer(row['id'], text)
        store.round_status(row['id'], 'done')
        machine.state = State.DONE
        route_trace.observation('finished', conclusion=conclusion)
        yield 'done', dict(content=text, step_count=turn_step_count(), request_status='finished',
                           reply_status='needs_input' if outcome == 'needs_input' else 'replied', task_result=outcome)

    def local_query(reason):
        """Only a known user target, before any handler or rejected proposal."""
        nonlocal row, turn_id
        name, args = inquiry.local_call()
        if not observations.allowed(name, args):
            yield from finish_query('页码或筛选条件不适用于该主题，请重新指定。', 'needs_input', 'needs_input')
            return
        inquiry.validate(name, args, content)
        if name not in offer.names:
            observations.deny('unavailable')
        route_trace.mark('local_query')
        route_trace.observation('fallback', reason=reason)
        call = dict(name=name, arguments=args, id=None)
        decide_group(machine.tools, [call], experiment=True)
        row = store.new_round(session_id, content, [], 'running')
        turn_id = row['turn_id']
        step, error = execute(call)
        yield from query_receipt(name, step, error, last=True)

    def query_receipt(name, step, error, *, last):
        # No workspace observation, context save, draft presentation or model prose.
        if error:
            changed = error.code in ('SESSION_SCOPE_MISMATCH', 'SESSION_REFERENCE_INVALID')
            route_trace.observation('error', tool=name, conclusion='changed' if changed else 'unavailable',
                                    reason='scope' if changed else 'execution')
            yield machine._step_event(step)
            yield from finish_query(observations.CHANGED if changed else observations.UNAVAILABLE,
                                    'needs_input', 'changed' if changed else 'unavailable')
            return
        from .experiment_receipts import observation_reply
        result = json.loads(step['result_summary'])
        topic = result.get('topic') or result.get('query') or 'session'
        if not last or inquiry and (inquiry.required_tool != name or inquiry.topic != topic):
            observations.deny('target')
        text, outcome, conclusion = observation_reply(name, result)
        route_trace.observation('executed', tool=name, topic=topic, conclusion=conclusion)
        yield machine._step_event(step)
        yield from finish_query(text, outcome, conclusion)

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
        if error.payload.detail == '续改请引用当前候选。':
            answer = '未能关联当前预检卡。请重新预检，或先放弃旧预览。训练草稿未因此修改。'
        else:
            answer = parameter_answer(error) + '。此前完成项已保留。'
        if observing:
            route_trace.observation('finished', reason='arguments', conclusion='needs_input')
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
            target = offer.expansion(call['arguments'])
            expand(target)
            route_trace.discovery('enabled', kit=target[0], group=target[1])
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
        # what the model may actually call. Custom prompts and examples retain their original scope.
        tools = machine.tools.snapshot()
        available_names = {tool['function']['name'] for tool in tools}
        from .session_facts import machine_facts
        include_document = 'experiments.draft_get' in available_names
        facts = machine_facts(machine, include_document=include_document)
        initial_facts = facts
        if inquiry:
            if observations.PRIVATE_HANDLE.search(content):
                route_trace.observation('denied', reason='arguments', topic=inquiry.topic)
                yield from finish_query('查询无需任务标识或操作凭据，请只说明任务类型、筛选条件和页码。',
                                        'needs_input', 'needs_input')
                return
            inquiry = observations.resolve(machine, inquiry, facts, available_names)
            requested_read = inquiry.required_tool
            if inquiry.blocked:
                reason = ('mixed' if inquiry.blocked == observations.LIMIT else
                          'page' if inquiry.blocked == observations.PAGE_CHOICE else 'changed')
                route_trace.observation('denied', reason=reason, topic=inquiry.topic)
                yield from finish_query(inquiry.blocked, 'needs_input', 'changed')
                return
            if inquiry.required_tool not in available_names:
                reason = 'scope' if machine.tools.work else 'unavailable'
                route_trace.observation('denied', reason=reason, topic=inquiry.topic)
                yield from finish_query(observations.UNAVAILABLE, 'needs_input', 'unavailable')
                return
            if inquiry.generic:
                route_trace.observation('resolved', topic=inquiry.topic, reason=(
                    'multiple' if len(inquiry.options) > 1 else 'unique' if inquiry.options else 'absent'))
        single = None
        if getattr(machine.tools, 'experiment_dialogue', None):
            single = SingleLoop(machine, tools, continuation[0]['user_message'] if continuation else content,
                                facts.workflow, observation=observing)
        state = {} if observing else memory.upgrade_context(store.context(session_id))
        if not observing and hasattr(machine.tools, 'hydrate'):
            state = machine.tools.hydrate(state)
            if not machine.tools.defer_context(content):
                machine.tools.check_workspace(workspace)
        prior_steps = [] if observing else store.steps(session_id)
        last_tool = next((step["tool"] for step in reversed(prior_steps) if step["status"] in {"ok", "error"}), None)
        prior_rounds = [] if observing else store.rounds(session_id)
        latest_turn = (prior_rounds[-1].get("turn_id") or prior_rounds[-1]["id"]) if prior_rounds else None
        recent_ids = {r["id"] for r in prior_rounds if (r.get("turn_id") or r["id"]) == latest_turn}
        if continuation:
            resumed_id = continuation[0].get('turn_id') or continuation[0]['id']
            earlier = [r for r in prior_rounds if (r.get('turn_id') or r['id']) != resumed_id]
            previous = (earlier[-1].get('turn_id') or earlier[-1]['id']) if earlier else None
            recent_ids = {r['id'] for r in earlier if (r.get('turn_id') or r['id']) == previous}
        followup_kit = workbench.editor_followup(machine.tools, state, prior_steps, recent_ids)
        if observing:
            from .annotation_planner import offline_reason
            offer = current_offer()
            if reason := offline_reason(machine.llm):
                yield from local_query(reason)
                return
            calls, offset, followup_kit = None, 0, None
        elif continuation is None and single and single.context.image_read_only:
            calls, offset = None, 0
            followup_kit = None
        elif continuation is None:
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
            if hasattr(machine.tools, 'defer_context') and machine.tools.defer_context(content):
                context_pending = True
                state.pop('preprocess_selection', None)
            elif hasattr(machine.tools, 'capture_intent'):
                try:
                    machine.tools.capture_intent(content, workspace, state)
                finally:
                    # Explicit refusals/preferences survive an unresolved target.
                    store.save_context(session_id, state)
            else:
                store.save_context(session_id, state)
            calls, offset = None, 0
        else:
            resumed, pending = continuation
            machine.tools.user_content = resumed['user_message']
            try:
                original = review_calls(machine.tools, resumed)
                saved_calls, action_info = store.effective_calls(resumed['id'], plan=plan)
                start = (action_info['rolled_back_from'] or 1) - 1
                batches = store.turn_rounds(session_id, resumed_id)
                by_round = {batch['id']: [] for batch in batches}
                for step in prior_steps:
                    if step['round_id'] in by_round:
                        by_round[step['round_id']].append(step)
                prefix = by_round[resumed['id']]
                observations.check_resume(batches, by_round)
                machine.tools.bind_annotation_turn(resumed, resume=True)
                # Only receipts of this turn can carry discovery across a pause.
                # Rebuild against today's scoped registry before claiming any write.
                offer = current_offer()
                for batch in batches:
                    if batch['id'] == resumed['id']:
                        break
                    for step in by_round[batch['id']]:
                        result = json.loads(step['result_summary'])
                        if step['status'] == 'ok' and step['tool'] == ENABLE_KIT:
                            args = validated_arguments(machine.tools, ENABLE_KIT, json.loads(step['arguments_json']))
                            expand(offer.expansion(args))
                        elif (step['status'] == 'rejected' and result.get('error') == 'TOOL_KIT_NOT_ENABLED'
                              and result.get('reload_kit')):
                            target = missing_kit(step['tool'], offer)
                            if target != (result['reload_kit'], result.get('reload_group')):
                                raise DataError('TOOL_NOT_FOUND', '原工具组已变化，请重新核对。')
                            recovered.add(target)
                            expand(target)
                    offer = current_offer()
                if single:
                    single.context.project_sources(offer.kits)
                for call in original:
                    if call['name'] not in offer.names:
                        route_trace.discovery('restore_denied')
                        raise DataError('TOOL_NOT_FOUND', '原计划超出当前可见工具范围，请重新核对。')
                    if call['name'] == ENABLE_KIT:
                        offer.expansion(call['arguments'])
                    if single:
                        single.prepare(call['name'], dict(call['arguments']), resumed['user_message'], offer)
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
            for batch in batches:
                steps = by_round[batch['id']]
                native_names = {call['name'] for call in json.loads(batch['calls_json'])}
                for step in steps:
                    result = json.loads(step['result_summary'])
                    if step['status'] == 'rejected':
                        correction_used |= result.get('error') == 'TOOL_ARGS_INVALID'
                    if step['status'] not in {'ok', 'error'} or display_only(step, native_names):
                        continue
                    if batch['id'] == resumed['id'] and step['tool'] == ENABLE_KIT and step['status'] == 'ok':
                        expand(offer.expansion(json.loads(step['arguments_json'])))
                    if result.get('error') in REVISION_CONFLICTS:
                        retried_revisions.add(step['tool'])
                    previous = prior_effect(batch, step, steps)
                    write_attempted |= previous.writes
                    business_started |= step['tool'] != ENABLE_KIT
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
                step, error = execute(call, pending=pending, binding=binding)
                _, stop = yield from observe_step(call, effect, step, error)
                if stop:
                    return
                if error:
                    raise error
        while True:
            visible = None if observing else observed.visible(state, content)
            if visible and visible != workspace_sent:
                workspace_sent = visible
                yield "workspace", visible
            if calls is None:
                machine.state = State.PARSE if row is None else State.INTERPRET
                if getattr(machine, 'control', None) is not None:
                    yield 'progress', {'phase': 'model'}
                if row is not None:
                    facts = machine_facts(machine, include_document=include_document)
                    if single:
                        single.context.refresh(facts.workflow)
                offer = current_offer()
                preview_turn = None
                preview_names = set()
                if (annotation_preview and row is None and not observing and
                        not (single and single.context.image_read_only) and observations.ANNOTATION in offer.eligible):
                    offer.names.add(observations.ANNOTATION)
                offered_tools = offer.snapshot()
                if annotation_preview and row is None and not observing and not (single and single.context.image_read_only):
                    from . import annotation_planner
                    turn, before = annotation_preview
                    previews = [t for t in annotation_planner.preview_tools(turn)
                                if t['function']['name'] not in offer.names]
                    preview_names = {tool['function']['name'] for tool in previews}
                    offered_tools = [*offered_tools, *previews]
                    preview_turn = turn
                request = _messages(machine, version, state, content, turn_id,
                                    reasoning_by_round=reasoning_by_round, offer=offer, facts=facts,
                                    context=single.context if single else None, preview_names=preview_names,
                                    preview_turn=preview_turn, correction=correction, inquiry=inquiry)
                reasons = {'observation'} if observing else set(single.context.reasons) if single else set()
                if workbench.context_kits(state) & offer.kits:
                    reasons.add('canvas')
                if followup_kit in offer.kits:
                    reasons.add('editor')
                if enabled_kits & offer.kits:
                    reasons.add('discovery')
                if preview_names:
                    reasons.add('annotation_preview')
                route_trace.offered(offered_tools, offer=offer, reasons=reasons or {'core'})
                route_trace.context(request, offered_tools)
                try:
                    reply = machine._chat(request.messages, offered_tools, available_names=available_names)
                except RequestCancelled:
                    raise
                except Exception:
                    if not inquiry or business_started or row is not None:
                        raise
                    if check_request:
                        check_request()
                    yield from local_query('model_error')
                    return
                route_trace.selected(reply, offered_tools)
                validate_tool_response(reply)
                correction = None
                require_agent_access(call.name for call in reply.tool_calls)
                selected = {c.name for c in reply.tool_calls}
                # A model-initiated summary can inform the next step. Explicit inquiries
                # still use the terminal receipt and cannot acquire write access.
                summary_only = len(reply.tool_calls) == 1 and reply.tool_calls[0].name == observations.SUMMARY
                if not observing and not (summary_only and not continuation and not write_attempted) and any(
                        observations.is_read(c.name, c.arguments_json) for c in reply.tool_calls):
                    if continuation or not context_pending or write_attempted:
                        observations.deny('prior_operation')
                    observing = True
                    requested_read = reply.tool_calls[0].name
                    route_trace.observation('admitted', origin='model')
                if observing:
                    preview_names.clear()
                    if business_started or single and single.context.image_read_only:
                        observations.deny('prior_operation')
                    if not selected <= observations.READS or len(reply.tool_calls) > 1:
                        observations.deny('mixed')
                    if selected and selected != {requested_read}:
                        observations.deny('target')
                    if not selected:
                        if inquiry and row is None:
                            yield from local_query('no_evidence')
                        else:
                            yield from finish_query('未取得查询回执，请明确要核对的对象。', 'needs_input', 'needs_input')
                        return
                if single and any(parameter_call(c) for c in reply.tool_calls):
                    single.context.parameter_read_only = single.context.image_read_only = True
                    preview_names.clear()
                split_writes = {'experiments.workspace_split', 'experiments.draft_update'} <= selected
                if single and (IMAGE_PREVIEW in selected or split_writes and single.context.workspace_revision is not None):
                    single.context.image_read_only = True
                    preview_names.clear()
                if any(call.name in preview_names for call in reply.tool_calls):
                    route_trace.mark("annotation_preview")
                    yield from annotation_planner.execute_preview(turn, before, reply.tool_calls, commit_context)
                    return
                model_note = (reply.content or '').strip()
                if not reply.tool_calls:
                    commit_context()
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
                missing, requested_expansions = {}, set()
                for index, call in enumerate(reply.tool_calls):
                    started = perf_counter_ns()
                    try:
                        if single and single.context.image_read_only and (
                                call.name not in IMAGE_READS or write_attempted or
                                single.context.parameter_read_only and call.name != 'experiments.draft_get' or
                                IMAGE_PREVIEW in names and len(names) != 1):
                            raise DataError('TOOL_ARGS_INVALID', '本轮仅可读取草稿或单独预检工作台训练方案。')
                        if index >= MAX_TOOL_CALLS or step_count + index >= MAX_WORKFLOW_STEPS:
                            raise DataError("TOOL_SEQUENCE_LIMIT", "工具序列超限")
                        if call.name not in offer.names:
                            machine.tools.resolve(call.name)
                            missing[call.name] = missing_kit(call.name, offer)
                            raise DataError('TOOL_KIT_NOT_ENABLED', '该工具未展示，整组未执行。')
                        arguments = validated_arguments(machine.tools, call.name, call.arguments_json)
                        if observing and not observations.allowed(call.name, arguments):
                            raise DataError('TOOL_ARGS_INVALID', '查询参数不适用于当前主题。')
                        if observing and not inquiry and call.name == observations.ANNOTATION:
                            topic = arguments['topic']
                            candidate = observations.Inquiry('model', topic)
                            if topic == 'progress' and '标注' not in content:
                                candidate = observations.Inquiry('task', 'task', generic=True)
                            inquiry = observations.resolve(machine, candidate, initial_facts, available_names)
                            if inquiry.blocked:
                                observations.deny('target')
                        if inquiry:
                            inquiry.validate(call.name, arguments, content)
                            route_trace.observation('selected', tool=call.name, topic=inquiry.topic)
                        if single and call.name == 'experiments.draft_get' and arguments.get('query'):
                            single.context.parameter_read_only = single.context.image_read_only = True
                            if len(names) != 1 or write_attempted:
                                raise DataError('TOOL_ARGS_INVALID', '参数查询须单独执行。')
                        if call.name == ENABLE_KIT:
                            target = offer.expansion(arguments)
                            if target[1]:
                                # Pin the actual default for kit-only callers across a pause.
                                arguments['group'] = target[1]
                            if target in expansions or target in requested_expansions:
                                raise DataError('AGENT_NO_PROGRESS', '本轮已经展开该能力，请直接使用已展示的工具。')
                            requested_expansions.add(target)
                        if single:
                            single.prepare(call.name, arguments, content, offer)
                            if (call.name == 'experiments.inference_inspect' and single.context.closed_inference
                                    and single.context.paths and len(names) != 1):
                                raise DataError('EXPERIMENT_TOOL_PROTOCOL', '新建推理请求须单独核对输入。')
                        arguments = memory.resolve_arguments(state, call.name, arguments)
                        calls.append({"id": call.id, "name": call.name, "arguments": arguments})
                    except DataError as error:
                        if error.code != 'TOOL_KIT_NOT_ENABLED' and (
                                call.name == ENABLE_KIT or call.name not in offer.names or
                                single and single.context.image_read_only):
                            route_trace.discovery('read_only' if single and single.context.image_read_only else {
                                'SESSION_SCOPE_MISMATCH': 'scope', 'TOOL_GROUP_UNAVAILABLE': 'precondition',
                                'AGENT_NO_PROGRESS': 'repeated', 'TOOL_ARGS_INVALID': 'invalid',
                            }.get(error.code, 'unavailable'))
                        raw = call.arguments_json.encode("utf-8")
                        rejected.append((call.name, {"_raw_sha256": sha256(raw).hexdigest(),
                            "_raw_bytes": len(raw)}, error,
                            (perf_counter_ns() - started) // 1_000_000))
                if row is not None:
                    store.round_status(row["id"], "done")
                if any(error.code == 'SESSION_SCOPE_MISMATCH' for _, _, error, _ in rejected):
                    raise DataError('SESSION_SCOPE_MISMATCH','本组包含范围外操作，整组未执行')
                # Never recalculate the offer in the middle of validating a model batch.
                # Recover at most two distinct expansions per turn, only before a write.
                reload_target = None
                if missing:
                    targets = set(missing.values())
                    if (not write_attempted and len(targets) == 1 and len(recovered) < 2
                            and not targets & recovered and all(e.code == 'TOOL_KIT_NOT_ENABLED' for _, _, e, _ in rejected)):
                        reload_target = next(iter(targets))
                        expand(reload_target)
                        if not missing.keys() <= current_offer().names:
                            reload_target = None
                    if reload_target:
                        recovered.add(reload_target)
                        route_trace.discovery('reloaded', kit=reload_target[0], group=reload_target[1])
                    else:
                        route_trace.discovery('reload_blocked' if write_attempted or len(recovered) >= 2 else 'conflict')
                retryable_parameter = SingleLoop.correction_error(rejected) if (single or observing) and not missing else None
                if rejected:
                    calls = []
                if not observing and any(call['name'] != ENABLE_KIT for call in calls):
                    commit_context()
                group = decide_group(machine.tools, calls, experiment=bool(single))
                needs_plan = authorization.plan_required(group, open_access=OPEN_ACCESS)
                creation_attempted = True
                row = store.new_round(session_id, content, calls, "plan_check" if needs_plan else "running",
                                      turn_id=turn_id, draft_bindings=group.bindings)
                turn_id = row["turn_id"]
                if not observing and not context_pending and hasattr(machine.tools, 'bind_annotation_turn'):
                    machine.tools.bind_annotation_turn(row)
                if reply.reasoning_content is not None:
                    reasoning_by_round[row["id"]] = reply.reasoning_content
                for name, arguments, error, elapsed in rejected:
                    summary = safe_error(error)
                    if reload_target:
                        summary.update(reload_kit=reload_target[0], reload_group=reload_target[1],
                                       detail='整组未执行。已展开所需工具，请根据新定义重新选择。')
                    yield machine._step_event(store.add_step(row, name, arguments, "rejected", summary, elapsed))
                if reload_target:
                    correction = '上一组未执行。请只用本次展示的工具继续原任务，重新核对参数和授权。'
                    calls = None
                    continue
                if missing:
                    raise DataError('TOOL_KIT_NOT_ENABLED', '整组未执行。请核对已完成的步骤和所需工具后继续。')
                if stale := next((error for _, _, error, _ in rejected if error.code in {
                        'WORKSPACE_PLAN_EXPIRED', 'WORKSPACE_PLAN_REFERENCE_REQUIRED'}), None):
                    yield from parameter_reply(stale)
                    return
                if blocked := next((error for _, _, error, _ in rejected if error.code in {
                        'TOOL_GROUP_UNAVAILABLE', 'AGENT_NO_PROGRESS'}), None):
                    raise blocked
                if retryable_parameter and retryable_parameter.code == 'TOOL_ARGS_INVALID':
                    # Never retry a typed preview with different user-supplied values.
                    if (observing and not observations.can_correct(inquiry, rejected)
                            or IMAGE_PREVIEW in names and not (
                                len(names) == 1 and retryable_parameter.payload.detail == '续改请引用当前候选。')
                            or single and single.context.parameter_read_only and
                            (len(names) > 1 or any(item.get('rule') in {
                                'literal_error', 'string_pattern_mismatch', 'constraint'
                            } for item in retryable_parameter.payload.context.get('fields', [])))):
                        yield from parameter_reply(retryable_parameter)
                        return
                    if correction_used or write_attempted or any(
                            err.code != 'TOOL_ARGS_INVALID'
                            or err.payload.detail == '模型不得提供服务端操作身份或授权上下文'
                            for _, _, err, _ in rejected):
                        yield from parameter_reply(retryable_parameter)
                        return
                    correction_used = True
                    correction = SingleLoop.correction_hint(retryable_parameter)
                    if observing:
                        correction += ' 仍只读。保留当前主题、筛选和页码，禁止提供任何标识或凭据。'
                    if single and single.context.image_read_only:
                        correction += ' 仅限当前只读工具。保留指定图片和全部参数值，续改须传 based_on，不能完整表达时请追问。'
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
                step, error = execute(call, binding=binding)
                if observing:
                    last = index == len(calls) - 1
                    yield from query_receipt(call['name'], step, error, last=last)
                    if error or last:
                        return
                    continue
                result, stop = yield from observe_step(call, effect, step, error)
                if stop:
                    return
                if result is None:
                    continue
                if error and (call['name'] == IMAGE_PREVIEW or
                              call['name'] == 'experiments.draft_get' and call['arguments'].get('query')):
                    yield from parameter_reply(error)
                    return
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
        if observing:
            route_trace.observation('failed', reason='scope' if getattr(exc, 'code', '') == 'SESSION_SCOPE_MISMATCH'
                                    else 'execution', conclusion='blocked')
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
