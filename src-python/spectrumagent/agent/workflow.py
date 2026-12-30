"""Bounded observe/act loop for the versioned conversational workflow skill."""
from hashlib import sha256
import json
import sqlite3
from time import perf_counter_ns

from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import SYSTEM_ERRORS
from spectrumagent.data.validation import PARAMETER_ERRORS, INPUT_ERRORS, parameter_answer, safe_error
from . import context as memory, observations, route_trace, step_plan
from .llm import ABSOLUTE_FRAGMENT, _mask_drive_paths, validate_tool_response
from .open_access import MAX_TOOL_CALLS, MAX_WORKFLOW_BATCHES, MAX_WORKFLOW_STEPS
from . import authorization, workbench_turn as workbench
from .execution import RequestCancelled, confirmation_for, display_only
from .tool_policy import BAND_READS, TRIAL_READS, ENABLE_KIT, PLANNING, READ_TOOLS, SCOPES, Effect, call_is_read_only, validated_arguments
from . import preprocess_adoption, preprocess_intent as image_trial, foreground_intent as foreground
from .local_admin import require_agent_access
from .tool_catalog import ToolOffer, missing_kit, tool_kits
from .tool_context import experiment_inputs
from .argument_debug import record_rejection
from .experiment_receipts import saved_configuration
from .effects import check_repeat, decide_group, prior_effect, review_calls
from .experiment_arguments import IMAGE_PREVIEW, IMAGE_READS, bind_revision, preview_call
from .task_evidence import artifacts, draft_parameter_stall
from .workflow_messages import RequestMessages, instructions, readable, request_hints


def _messages(machine, version, state, content, turn_id, *, reasoning_by_round, offer, facts,
              context, planning, correction, inquiry=None, prior_query=None, edit_target=None):
    from . import sam_intent
    request = RequestMessages(offer, read_only=offer.observation or bool(context and context.image_read_only))
    step = step_plan.current_request(machine.session_id)
    # Leave business parameters to the selected read or released step.
    choosing_step = bool(edit_target)
    if context and not offer.observation and offer.names:
        context.project_sources(offer.kits)
    instructions(request, version, state, has_paths=bool(context and context.paths))
    from .session_summary import business_line
    request.add('business', business_line(facts), 'business')
    if prior_query and observations.READS & request.names:
        request.fact('query.prior', {'previous_query': prior_query})
        request.add('query.follow', '仅在追问上次查询时沿用 previous_query。任务追问用 tasks.observe 的 prior，'
                    '列表第几项传 ordinal。标注目录翻页用 follow_up=true。过期、指代有歧义时先澄清。')
    if observations.READS & request.names and not offer.observation and not choosing_step:
        request.add('queries', '标注完成须核对保存状态、范围和已有草稿。仅声明完成时只建议下一步。')
    if 'datasets.describe' in request.names and 'experiments.data_profile' in request.names:
        request.add('catalog', f'每批最多 {MAX_TOOL_CALLS} 次调用。独立查询可并行，光谱体检单独调用。')
    if not offer.observation:
        from .workflow_messages import trial_context
        trial_context(request, machine.tools)
    if foreground.TOOL in request.names:
        foreground.instructions(request, machine.tools)
    if preprocess_adoption.APPLIED in request.names:
        preprocess_adoption.instructions(request, machine.tools)
    if image_trial.TOOL in request.names:
        image_trial.instructions(request, machine.tools, facts)
    if sam_intent.TOOL in request.names:
        sam_intent.instructions(request, machine.tools)
    if request.names & BAND_READS:
        from .band_trials import instructions as band_instructions
        band_instructions(request, machine.tools)
    if offer.observation and not request.names & TRIAL_READS:
        observations.instructions(request, facts, inquiry)
    elif context and not offer.observation and offer.names and not choosing_step:
        if step and step.released_input and step_plan.kind(step.record) == 'query' and observations.DRAFT in request.names:
            # Replace the normal draft advice to skip reads of known parameters.
            request.add('draft', 'draft_get 空参核对一次版本，同版参数直接用 experiment_draft 回答。')
        context.system(request, facts.workflow)
    if request.previews:
        from .annotation_planner import instructions as planning_instructions
        planning_instructions(request, planning, state, facts)
    # A released paragraph already has an authoritative source. Earlier
    # discussion (including assistant paraphrases) is not a plan amendment.
    if not offer.observation and not edit_target and not (step and step.online and step.released_input):
        from .experiment_authorization import history_for_model
        history = machine._history_messages(version, exclude_turn_id=turn_id)
        request.extend(history_for_model(history), 'history')
    if inquiry and inquiry.tool:
        # Task filters and ordinals have already been bound locally. Keep raw
        # filenames, member questions and previous choices off the wire.
        content = '按已绑定的条件核实任务状态。' + ('同时核对工作台标注。' if '工作台' in content else '') + (
            '同时核对训练草稿。' if '草稿' in content else '') + ('同时核对会话待办。' if '待办' in content else '')
    elif not choosing_step and not (step and step.released_input and step_plan.kind(step.record) == 'answer'):
        request_hints(request, state, content, facts)
    if planning or observations.READS & request.names:
        from .conversation import reference_message
        content = reference_message(content)
    if step and step.online and step.record and not edit_target:
        if not step.released_input:
            position = step_plan.summary(step.record)
            request.fact('steps', {'step_plan': position})
        else:
            from .llm import _hide_user_paths
            preamble = step.record['document'].get('preamble', '')
            extra = ('' if step.record['document'].get('source_request') == machine.tools.request_id
                     or step_plan.numbered(step.released_input)
                     else step.released_input)
            constraints = '\n'.join(filter(None, (preamble, extra)))
            if constraints:
                request.extend(_hide_user_paths([{'role': 'user', 'content': constraints}]), 'input')
            request.add('released', '只处理当前步骤，不延伸其他主题。进度和等待提示由系统显示。')
            if step_plan.kind(step.record) == 'query':
                request.add('query.step', '本步需实际调用查询工具核实后回答。')
    request.extend([{'role': 'user', 'content': content}], 'input')
    if turn_id and not edit_target:
        for row in machine.store.turn_rounds(machine.session_id, turn_id):
            reasoning = reasoning_by_round.get(row["id"])
            request.extend(machine._round_messages(row, reasoning_content=reasoning), 'feedback')
    if correction:
        request.add('correction', correction, 'feedback')
    if context:
        request.messages = context.messages(request.messages, content, offer.kits)
    from .model_scope import scoped_messages
    request.messages = scoped_messages(machine, request.messages)
    from .profile_view import profile_context
    for message in request.messages:
        text = message.get('content')
        if message['role'] == 'system' and isinstance(text, str) and ('profile' in text or '体检' in text):
            message['content'] = profile_context(text)
    # Substitute only after ownership filtering. Keep persisted arguments and
    # the server-side receipt unchanged, including across tool-call replays.
    if context and context.sample_alias:
        for message in request.messages:
            if isinstance(message.get('content'),str):
                message['content']=message['content'].replace(*context.sample_alias)
            if message.get('tool_calls'):
                message['tool_calls']=[dict(call,function=dict(call['function'],
                    arguments=call['function']['arguments'].replace(*context.sample_alias)))
                    for call in message['tool_calls']]
    return request


def generate(machine, *, content=None, workspace=None, continuation=None, decision=None, plan=None, guard=None,
             planning=None, inquiry=None, trial_only=False, edit_action=None, proposal=None, read_only=False):
    from . import experiment_authorization as edits
    from . import sam_intent
    from .state import State
    from .task_commands import Command
    if isinstance(inquiry, Command):
        # Like an adoption confirmation this turn has no model-callable write surface.
        if continuation or planning or trial_only or decision or plan or guard:
            observations.deny('mixed')
        from .task_control import respond
        yield from respond(machine,content,inquiry)
        return
    from .single_loop import SingleLoop
    from .task import evaluate_task, RECOVERABLE, REVISION_CONFLICTS, SOURCE_ERRORS
    store, session_id = machine.store, machine.session_id
    step_request = step_plan.current_request(session_id)
    from .plan_rules import kind as step_kind
    released_scope = step_kind(step_request.record) if step_request and step_request.released_input else None
    interactive = bool(step_request and step_request.online and not (step_request.released_input or continuation
                       or inquiry or read_only or trial_only or edit_action))
    edit_target = None
    preview_messages = []
    row, turn_id, creation_attempted = None, None, False
    reasoning_by_round = {}
    replay_scope = object()
    workspace_sent = None
    observed = workbench.Observations()
    state = {}
    mapping = ""
    model_note = ''
    control = getattr(machine, 'control', None)
    check_request = control.check if control else None

    def settle_round(destination='process'):
        # Nested step releases share the control and hence the model counter.
        if machine.streaming:
            yield 'round_state', dict(seq=control.model_seq, state=destination)
            control.check()

    correction, correction_used, write_attempted = None, False, False
    prepared = False
    native_calls = 0
    describe_replanned = False
    discovery_replanned = False
    unavailable_replanned = False
    batch_replanned = False
    unresolved_scope = None
    scope_rechecked = False
    revision_retry = None
    range_options = None
    retried_revisions = set()
    enabled_kits, enabled_groups, expansions = set(), set(), set()
    recovered = set()
    from .query_plan import DISCOVERY_READS, ReadPlan, FOLLOW, FOLLOW_UP, tool_progress
    reads = ReadPlan(machine)
    study_read = None
    catalogues = set()
    observing = inquiry is not None or trial_only or read_only
    requested_read = None  # Only isolated trials have a single admissible mode.
    trial_correction = None
    if trial_only:
        from . import band_eligibility, band_validation
        if getattr(machine.tools, 'foreground_turn', False):
            requested_read = foreground.TOOL
            if getattr(machine.tools,'foreground_control',None):
                from .foreground_adoption import respond
                yield from respond(machine,content)
                machine.state = State.DONE
                return
        elif image_trial.relevant(content, machine.tools):
            requested_read = image_trial.TOOL
        elif sam_intent.relevant(content, machine.tools):
            requested_read = sam_intent.TOOL
        elif band_validation.relevant(content, machine.tools):
            requested_read = band_validation.TOOL
        elif band_eligibility.relevant(content, tools=machine.tools):
            requested_read = band_eligibility.TOOL
    business_started = False
    training_saved = False
    write_completed = False
    context_pending = False

    def commit_context(batch=()):
        """Commit a provisional workspace only on a non-query path, never on discovery."""
        nonlocal context_pending
        if context_pending:
            context_pending = False
            machine.tools.check_workspace(workspace)
            try:
                if planning or getattr(machine.tools, 'online', False):
                    machine.tools.capture_intent(content, workspace, state, batch=batch)
                else:
                    machine.tools.capture_intent(content, workspace, state)
            finally:
                store.save_context(session_id, state)

    def current_offer():
        if observing:
            only = {requested_read} if requested_read else BAND_READS
            if requested_read in image_trial.READS:
                only = image_trial.READS
            return ToolOffer(tools, (), blocked=single.context.blocked if single else (),
                             only=only if trial_only else observations.READS,
                             observation=True)
        active = workbench.context_kits(state) | enabled_kits
        if followup_kit:
            active.add(followup_kit)
        options = {}
        if planning and context_pending and not business_started and not (single and single.context.image_read_only):
            eligible, preferred = planning.candidates(facts)
            if not reads.issues and any(key[0]=='workspace.current' for key in reads.answers):
                # A real imported batch now has a verified workspace receipt.
                # Offer the preview, never a start/save capability.
                if (planning.intake.get('stage') == 'imported' and planning.intake.get('imported_ids')
                        and not planning.task and 'automatic.plan' in eligible):
                    preferred.add('automatic.plan')
            options = dict(planning=eligible, preferred=preferred, expanded='annotation' in enabled_kits)
        if prepared:
            edits.require(edits.pin(single.context) == single.context.initial_training)
        return ToolOffer.for_turn(
            tools, active, enabled_groups, single.context if single else None, facts.workflow, reads,
            catalogues=catalogues, adoption=bool(preprocess_adoption.available(machine.tools)), **options)

    def expand(target):
        kit, group = target
        enabled_kits.add(kit)
        if group:
            enabled_groups.add(group)
        expansions.add(target)

    def execute(call, *, query=None, pending=None, binding=None, local=False):
        nonlocal business_started
        if control:
            control.check_goal()
        from .tool_context import annotation_request, observation_request, band_request
        if trial_only:
            if call['name'] not in TRIAL_READS | image_trial.READS or requested_read != call['name']:
                observations.deny('target')
        elif query:
            query.validate(call['name'], call['arguments'], content)
        elif observing:
            observations.deny('target')
        if not query and call['name'] != ENABLE_KIT:
            from .request_recovery import checkpoint
            checkpoint(machine,'acting')
        business_started |= call['name'] != ENABLE_KIT and not query and call['name'] not in DISCOVERY_READS
        from .tool_policy import Caller
        from .tool_context import dispatch
        if pending:
            caller = Caller.CONFIRM
        elif continuation and row['id'] == continuation[0]['id']:
            caller = Caller.RESUME
        elif requested_edit:
            caller = Caller.BUTTON if single.context.edit.ui else Caller.INTERNAL
        elif local:
            caller = Caller.INTERNAL
        else:
            caller = Caller.MODEL
        source = dispatch.set((machine.tools, caller, call['name'], observations.digest(call['arguments'])))
        token = experiment_inputs.set(single.context if single and not observing and not query else None)
        band_token = band_request.set(machine.tools if trial_only or call['name'] == preprocess_adoption.APPLIED else None)
        read_token = observation_request.set((machine, query) if query else None)
        plan_token = annotation_request.set(planning if call['name'] in PLANNING else None)
        try:
            if single and call['name'] in edits.TRAINING_WRITES:
                return machine._execute(row, call, pending, binding=binding, draft_context=single.context)
            return machine._execute(row, call, pending, binding=binding)
        finally:
            band_request.reset(band_token)
            annotation_request.reset(plan_token)
            observation_request.reset(read_token)
            experiment_inputs.reset(token)
            dispatch.reset(source)

    def turn_step_count():
        return sum(len(store.steps(session_id, batch['id'])) for batch in store.turn_rounds(session_id, turn_id))

    def finish_query(text, outcome, conclusion):
        nonlocal row, turn_id
        if (study_read and not write_attempted and not reads.answers and set(reads.issues) == {observations.TASKS}
                and text == reads.issues[observations.TASKS]):
            # A secondary status query cannot replace a verified study result or grant access.
            from .model_views import study_view
            from .study_receipt import verified_recommendation
            verified = verified_recommendation(study_view(study_read))
            if verified:
                text = verified + '\n未能另行核对任务状态。'
        if row is None or not any(r['id']==row['id'] and r['status']=='running'
                                  for r in store.turn_rounds(session_id,turn_id)):
            row = store.new_round(session_id, content, [], 'running',turn_id=turn_id)
            turn_id = row['turn_id']
        store.save_answer(row['id'], text)
        store.round_status(row['id'], 'done')
        machine.state = State.DONE
        route_trace.observation('finished', conclusion=conclusion)
        yield 'done', dict(content=text, step_count=turn_step_count(), request_status='finished',
                           **({'topic':'task_query'} if reads.local or inquiry and inquiry.topic not in ('session','references','rounds') else {}),
                           **({'topic': 'foreground_trial'} if requested_read == foreground.TOOL else {}),
                           **({'topic': 'sam_trial'} if requested_read == sam_intent.TOOL else {}),
                           **({'topic': 'preprocess_trial'} if requested_read in image_trial.READS else {}),
                           reply_status='needs_input' if outcome == 'needs_input' else 'replied', task_result=outcome)

    def local_query(reason):
        """Resolve the original target locally, including after a partial response."""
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
        if row is None:
            row = store.new_round(session_id, content, [], 'running')
            turn_id = row['turn_id']
        step, error = execute(call, query=inquiry, local=True)
        if not error:
            reads.record(name, json.loads(step['result_summary']), inquiry)
        else:
            reads.issues[name] = observations.UNAVAILABLE
        yield machine._step_event(step)
        yield from finish_query(*reads.final())

    def conclude(reason='no_evidence', note=''):
        if inquiry and not reads.primary_done and inquiry.required_tool in offer.names and (
                not row or turn_step_count() < MAX_WORKFLOW_STEPS):
            yield from local_query(reason)
        else:
            yield from finish_query(*reads.final(note))

    def planning_reply(answer, result, *, recorded=False):
        from .annotation_dialogue import reply_state
        if not recorded:
            store.save_answer(row['id'], answer)
            store.round_status(row['id'], 'done')
        status = reply_state(result)
        machine.state = State.DONE
        route_trace.planning('finished', status['reply_status'])
        yield 'done', dict(content=answer, step_count=turn_step_count(), request_status='finished', **status)

    def conflict():
        state = edits.pin(single.context)
        edits.require(state == single.context.initial_training)
        summary = saved_configuration(state['record'])
        return dict(summary, error='EXPERIMENT_DRAFT_CONFLICT', latest_revision=summary['revision'],
                    retryable=False, next_action='read_revision', operation='write', committed=False, draft_changed=False,
                    detail='版本已变化，未写入。核对当前参数后可按最新修订重新提交。')

    def refresh_training(call, result, note='', *, can_finish=True):
        """Publish the current card, then bind the next edit to the reviewed revision."""
        nonlocal prepared, training_saved, single
        if single.context.owner != getattr(machine.tools, 'training_target', single.context.owner):
            # Keep the source journal and lease. Rebuild aliases, review state and facts for the new draft.
            target = machine_facts(machine, include_document=True)
            single = SingleLoop(machine, tools, '', target.workflow)
            training_saved = True
        single.context.edit = None
        unchanged = (can_finish and call['name'] == edits.UPDATE and result.get('draft_changed') is False
                     and not result.get('unapplied_notes'))
        finish_preview = (can_finish and call['name'] == edits.CSV_PREPARE
                          and single.context.owner == session_id and not result.get('unapplied_notes'))
        if (yield from present(single.after_tool(call, result, None, last=True, turn=turn_id,
                                                note=note, check=check_request, display_only=not unchanged,
                                                finish_preview=finish_preview))):
            return True
        pinned = edits.pin(single.context)
        edits.require(pinned['record'].get('revision') == result['revision'])
        before = (single.context.initial_training or {}).get('record') or {}
        training_saved |= (call['name'] in edits.TRAINING_WRITES
                           and result['revision'] > before.get('revision', 0))
        single.context.initial_training = pinned
        # A write by this turn invalidates its old trial snapshot. Retain
        # external-change checks for the newly pinned revision.
        if hasattr(machine.tools, 'preview_sources'):
            del machine.tools.preview_sources
        prepared = True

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
                if single.context.owner != session_id and item.tool == 'experiments.draft_presentation':
                    from .experiment_receipts import publish_csv_card
                    item = publish_csv_card(machine.tools, item.summary)
                yield machine._step_event(store.add_step(row, item.tool, {}, 'ok', item.summary, 0))
                continue
            store.save_answer(row['id'], item.text)
            store.round_status(row['id'], 'done')
            yield ('clarify' if item.clarify else 'done'), {
                'question' if item.clarify else 'content': item.text, 'step_count': turn_step_count(),
                'task_result': 'needs_input' if item.clarify else (
                    'succeeded' if write_completed or training_saved else 'observed'),
            }
            return True
        return False

    def propose(edit):
        nonlocal row, turn_id
        row = store.new_round(session_id, content, [], 'running', turn_id=turn_id)
        turn_id = row['turn_id']
        summary = dict(offer_id=edit.proposal['offer_id'], revision=edit.revision, expires=edit.expires,
                       label='重置训练方案' if edit.name == edits.UPDATE else edits.LABELS[edit.name])
        yield machine._step_event(store.add_step(row, edits.REVIEW, edit.proposal, 'ok', summary, 0))
        from .experiment_receipts import Reply
        yield from present([Reply(edit.question, True)])

    def parameter_reply(error):
        # Reserved for hard boundaries and local, read-only previews.
        answer = parameter_answer(error).rstrip('。') + '。'
        if any(step['status'] == 'ok' and step['tool'] != ENABLE_KIT
               for batch in store.turn_rounds(session_id, turn_id) for step in store.steps(session_id, batch['id'])):
            answer += '此前完成项已保留。'
        if observing:
            route_trace.observation('finished', reason='arguments', conclusion='needs_input')
        store.save_answer(row['id'], answer)
        store.round_status(row['id'], 'done')
        yield 'clarify', {'question': answer, 'task_result': 'needs_input',
                         'request_status': 'finished', 'reply_status': 'needs_input'}

    def task_result():
        evidence = artifacts(store.database, session_id, turn_id, state,
                             last_status=observed.last_status, batch_status=observed.batch_status)
        outcome = evaluate_task(state, evidence)
        if outcome in ('working', 'succeeded', 'modeling_succeeded') and not evidence['batch_prepare_status']:
            if training_saved:
                return 'succeeded'
            if not write_completed and not state.get('last_error'):
                return 'observed'
        return outcome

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
        nonlocal state, followup_kit, write_completed, correction, unresolved_scope, study_read
        if not error and call['name'] in ('experiments.tables_list', 'experiments.history_list'):
            catalogues.add(call['name'])
        if call['name'] == 'experiments.csv_probe' and single and not error:
            ref = call['arguments']['source_ref']
            if path := single.context.sources['experiment'].get(ref):
                single.context.probed_csv[ref] = path
        if followup_kit and not error and followup_kit not in tool_kits(call['name']):
            followup_kit = None
        if call['name'] == ENABLE_KIT and not error:
            target = offer.expansion(call['arguments'])
            expand(target)
            route_trace.discovery('enabled', kit=target[0], group=target[1])
            yield machine._step_event(step)
            return None, False

        result = json.loads(step['result_summary'])
        if call['name'] == 'experiments.study_result':
            study_read = None if error else result
        if not error and effect.writes and call['name'] not in edits.TRAINING_WRITES:
            write_completed |= result.get('draft_changed') is not False
        if single and not error and call['name'] in ('experiments.input_inspect', 'experiments.inference_inspect'):
            single.context.remember_fields(call['name'], result)
        state = observed.observe(state, call, result, effect, not error, row['id'])
        # A preview must still verify the original session snapshot. Publishing
        # a transient catalogue page here invalidates that snapshot ourselves.
        if not context_pending or call['name'] not in DISCOVERY_READS:
            store.save_context(session_id, state)
        yield machine._step_event(step)
        if result.get('write_status') == 'unknown':
            raise DataError('TOOL_FAILED', '提交结果待核对，请按请求号查询，勿重复提交。')
        if feedback := workbench.scope_feedback(call, result, error):
            if isinstance(feedback, workbench.Answer):
                yield from reference_answer(feedback)
                return result, True
            unresolved_scope = call['arguments']
            correction = json.dumps(feedback, ensure_ascii=False)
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
        canvas = getattr(machine.tools, 'annotation_workspace', None) or {}
        no_canvas = not canvas.get('cube_id') or canvas.get('canvas_detached')
        canvas_hint = '单图波段试算需先打开标注画布。训练数据的波长请在方案卡查看波长详情。'
        if no_canvas:
            # Historical validation reports do not require the original canvas.
            report = 'annotations.band_validation'
            tools = [t for t in tools if t['function']['name'] not in BAND_READS
                     or (requested_read == report and t['function']['name'] == report)]
            if trial_only and (requested_read is None or requested_read in BAND_READS - {report}):
                yield from finish_query(canvas_hint, 'needs_input', 'needs_input')
                return
        available_names = {tool['function']['name'] for tool in tools}
        from .session_facts import machine_facts
        include_document = 'experiments.draft_get' in available_names
        task_read = bool(inquiry and inquiry.topic not in ('session','references','rounds'))
        facts = machine_facts(machine, include_document=include_document, query=task_read)
        if not observing and not continuation:
            # Capture once, before any discovery or query round changes the journal tip.
            reads.previous = observations.recent(machine)
        if not trial_only and not continuation and not (edit_action or proposal) and not getattr(machine.tools,'recovery_root',None):
            from .request_recovery import checkpoint
            checkpoint(machine,'planning')
        if trial_only:
            if observations.PRIVATE_HANDLE.search(content):
                yield from finish_query('试算不接受操作凭据或其他对象引用，请指定图片或组内字母。',
                                        'needs_input', 'needs_input')
                return
            from .annotation_planner import offline_reason
            if not TRIAL_READS & available_names or requested_read and requested_read not in available_names or offline_reason(machine.llm):
                yield from finish_query('当前会话的试算工具不可用，请核对活动会话和模型设置。',
                                        'needs_input', 'unavailable')
                return
        if planning:
            planning.bind_task(facts, available_names)
        if inquiry:
            if observations.PRIVATE_HANDLE.search(content):
                route_trace.observation('denied', reason='arguments', topic=inquiry.topic)
                yield from finish_query('查询无需任务标识或操作凭据，请只说明任务类型、筛选条件和页码。',
                                        'needs_input', 'needs_input')
                return
            inquiry = observations.resolve(machine, inquiry, facts, available_names)
            if inquiry.blocked:
                reason = 'page' if inquiry.blocked == observations.PAGE_CHOICE else 'changed'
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
        prior_steps = [] if observing else store.steps(session_id)
        # Restore discovery from this session's journal, never from chat prose.
        # The live scoped registry still intersects every restored capability.
        for previous in prior_steps:
            if previous['tool'] == ENABLE_KIT and previous['status'] == 'ok':
                args = json.loads(previous['arguments_json'])
                kit, group_name = args.get('kit'), args.get('group')
            elif previous['status'] == 'rejected':
                result = json.loads(previous['result_summary'])
                kit, group_name = result.get('reload_kit'), result.get('reload_group')
            else:
                continue
            if kit:
                enabled_kits.add(kit)
                if group_name:
                    enabled_groups.add(group_name)
        single = review = None
        requested_edit = edit_action
        source_text = continuation[0]['user_message'] if continuation else content
        if proposal:
            review, source_text = proposal
            requested_edit = review['name'], review['arguments']
        if not trial_only and not task_read and not (planning and planning.sam_transfer) and getattr(machine.tools, 'experiment_dialogue', None):
            single = SingleLoop(machine, tools, source_text, facts.workflow, observation=observing)
        state = {} if observing else memory.upgrade_context(store.context(session_id))
        if not observing and hasattr(machine.tools, 'hydrate'):
            state = machine.tools.hydrate(state)
            if not planning and not machine.tools.defer_context(content):
                machine.tools.check_workspace(workspace)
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
        if requested_edit:
            name, args = requested_edit
            if edit_action and name == edits.RESUME and 'revision' in args:
                expected = args.get('revision')
                if expected is None:
                    args.pop('revision', None)
                else:
                    edits.require(expected == facts.workflow.training_revision)
            edits.require(single and name in single.context.names and name not in single.context.blocked)
            # A local action has one server-selected target. It needs the live
            # scope and Edit checks, never a model discovery round.
            if edit_action and name == 'experiments.csv_split':
                from spectrumagent.experiments.csv_training import matches_group_split
                # Check the same snapshot Edit pins through the write transaction.
                record = (single.context.initial_training or {}).get('record') or {}
                edits.require(matches_group_split(record, args),
                              '方案已变化，或划分后有类别缺失。请核对最新分组，确保每类两边都有数据。')
                args = {'test_numbers': args['test_numbers']}
            offer = ToolOffer(tools, (), only={name}, blocked=single.context.blocked)
            edits.require(name in offer.names)
            single.context.project_sources(offer.kits)
            args = validated_arguments(machine.tools, name, args)
            single.prepare(name, args, source_text, offer)
            call = dict(id='local_experiment_edit', name=name, arguments=args)
            calls, offset = [call], 0
            group = decide_group(machine.tools, calls, experiment=True)
            edit = edits.Edit(machine, single.context, call, content, review=review,
                              ui=bool(review or edit_action and machine.tools.annotation_original is None))
            single.context.edit = edit
            row = store.new_round(session_id, content, calls, 'running')
            turn_id = row['turn_id']
        elif observing:
            from .annotation_planner import offline_reason
            offer = current_offer()
            if read_only and getattr(machine.tools,'recovery_root',None):
                for batch,bindings in reads.restore(offer,facts,inquiry,content,single):
                    if row:
                        store.round_status(row['id'],'done')
                    row = store.new_round(session_id,content,batch,'running',turn_id=turn_id)
                    turn_id = row['turn_id']
                    yield from reads.run(row,batch,bindings,inquiry,execute,facts)
                if reads.issues or not reads.answers and not inquiry:
                    yield from finish_query(*reads.final())
                    return
                if reads.answers:
                    correction = '已恢复原请求的核验结果，仅补充未完成的查询。'
            if reason := offline_reason(machine.llm):
                yield from conclude(reason)
                return
            calls, offset, followup_kit = None, 0, None
        elif released_scope:
            # A stored paragraph cannot grant canvas permissions.
            calls, offset, followup_kit = None, 0, None
        elif continuation is None and step_request and step_request.online:
            # Project the actual canvas without extracting a command or a grant from prose.
            state.pop('preprocess_selection', None)
            if workspace and workspace.get('cube_id'):
                state['canvas_focus'] = dict(workspace)
            context_pending = True
            calls, offset = None, 0
        elif continuation is None and planning and planning.sam_transfer:
            context_pending = True
            calls, offset, followup_kit = None, 0, None
        elif continuation is None:
            action = None if planning else workbench.initial_action(machine.tools, state, content, workspace)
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
            if planning or hasattr(machine.tools, 'defer_context') and machine.tools.defer_context(content):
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
                    blocked = authorization.request_refusal(state, {
                        'name': pending['tool'], 'arguments': json.loads(pending['arguments_json'])
                    })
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
                    write_completed |= previous.writes and step['status'] == 'ok' and result.get('draft_changed') is not False
                    business_started |= step['tool'] != ENABLE_KIT
                    observed.batch(step['tool'], result, previous, step['status']=='ok')
            calls = group.calls
            if pending:
                completed = [step for step in prefix if step["status"] != "rejected"]
                call, effect = calls[offset - 1], group.effects[offset - 1]
                check_repeat(machine, turn_id, call, effect)
                if getattr(machine, 'control', None) is not None:
                    yield 'progress', tool_progress(call)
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
                    facts = machine_facts(machine, include_document=include_document, query=task_read)
                    if single and not trial_only:
                        single.context.refresh(facts.workflow)
                offer = current_offer()
                expanded_steps = 'steps' in enabled_kits
                can_plan = interactive and not (single and single.context.image_read_only)
                if can_plan and not (step_request.record or expanded_steps) and ENABLE_KIT in offer.names:
                    offer.allowed.add('steps')
                if can_plan:
                    definition = step_plan.definition(step_request.record,
                                                      expanded=expanded_steps, edit_target=edit_target)
                    offer.steps(definition)
                document = facts.workflow.training_document or {}
                bound = single and not single.context.paths
                offered_tools = offer.snapshot(
                    workspace_parameters=bool(single and single.context.workspace_revision is not None),
                    active_grid=bool(single and single.context.initial_training
                                     and single.context.initial_training['record'].get('active')
                                     and document.get('comparison')),
                    table_task=facts.workflow.training.task_type if bound and document.get('csv_selection') else None,
                    fixed_images=bool(bound and (document.get('workspace_selection') or document.get('split_id'))),
                    empty_training=bool(single and not (facts.workflow.training_document or single.context.paths
                        or any(not path.lower().endswith('.csv') for path in single.context.sources['experiment'].values())
                        or facts.workflow.focus or (single.context.initial_training or {}).get('selected'))))
                from . import goals
                goal_offer = bool(can_plan and control and control.goal and row is None and not continuation
                                  and not preview_messages and not write_attempted and content)
                if goal_offer:
                    offered_tools.extend(t for t in machine.tools.base.snapshot() if t['function']['name'] == goals.TOOL)
                request = _messages(machine, version, state, content, turn_id,
                                    reasoning_by_round=reasoning_by_round, offer=offer, facts=facts,
                                    context=single.context if single and not trial_only else None, planning=planning,
                                    correction=None if preview_messages else correction, inquiry=inquiry, prior_query=reads.prior_summary(),
                                    edit_target=edit_target)
                if preview_messages:
                    request.extend(preview_messages, 'feedback')
                    if correction:
                        request.add('correction', correction, 'feedback')
                if image_trial.TOOL in offer.names:
                    image_trial.narrow(offered_tools, machine.tools)
                reasons = {'observation'} if observing else set(single.context.reasons) if single else set()
                if workbench.context_kits(state) & offer.kits:
                    reasons.add('canvas')
                if followup_kit in offer.kits:
                    reasons.add('editor')
                if enabled_kits & offer.kits:
                    reasons.add('discovery')
                if request.previews:
                    reasons.add('annotation_planning')
                route_trace.offered(offered_tools, offer=offer, reasons=reasons or {'core'})
                route_trace.context(request, offered_tools)
                try:
                    # A confirmation or recovery replays the original input.
                    # Only the current user's own turn supersedes the bound goal.
                    replay = continuation or getattr(machine.tools, 'recovery_root', None)
                    boundary = ('feedback',) if replay else ('input', 'feedback')
                    input_start = next((i for i, part in enumerate(request.categories) if part in boundary), None)
                    reply = yield from machine._chat(request.messages, offered_tools, available_names=available_names,
                                                     input_start=input_start,
                                                     replay_scope=replay_scope, filenames=tuple(single.context.csv_names) if single else ())
                    validate_tool_response(reply)
                except RequestCancelled:
                    raise
                except Exception as error:
                    yield from settle_round()
                    if getattr(error, 'code', None) == 'EGRESS_BLOCKED':
                        raise
                    import structlog
                    route_trace.decision('model_failure')
                    structlog.get_logger().warning(
                        'agent_chat_error',
                        error_type=type(error).__name__,
                        error_code=getattr(error, 'code', None),
                    )
                    if (getattr(error,'code',None)=='LLM_TOOL_PROTOCOL' and not correction_used
                            and not write_attempted and not trial_only and not continuation):
                        correction_used = True
                        correction = '上次回复无法解析，未执行。请按当前可见工具定义重新核对原目标。'
                        continue
                    if check_request:
                        check_request()
                    if (observing and not trial_only or reads.answers) and not write_attempted:
                        if (not reads.issues and not observing
                                and any(key[0] == observations.WORKSPACE for key in reads.answers)):
                            text, outcome, conclusion = reads.final()
                            yield from finish_query(text + '\n模型后续请求失败。以上仅为已核实的结果，其余操作未执行。',
                                                    outcome, conclusion)
                        else:
                            yield from conclude('model_error', '模型后续请求失败，其余操作未执行。')
                        return
                    raise
                route_trace.selected(reply, offered_tools)
                correction = None
                # Reject the complete proposal before dynamic steps, recovery or kit expansion.
                require_agent_access(call.name for call in reply.tool_calls)
                selected = {c.name for c in reply.tool_calls}
                if selected:
                    yield from settle_round()
                if unresolved_scope is not None:
                    if not selected:
                        yield from settle_round('answer')
                        question = readable(_mask_drive_paths(reply.content or ''), state)
                        yield from reference_answer(workbench.Answer(question or '请明确图片范围。', clarify=True))
                        return
                    if scope_rechecked or not workbench.same_scope(unresolved_scope, reply.tool_calls):
                        yield from reference_answer(workbench.Answer('尚未确定图片范围，请先选定目标。', clarify=True))
                        return
                    scope_rechecked = True
                if preview_messages and not selected:
                    yield from settle_round()
                    yield 'done', dict(content=preview_note, step_count=1)
                    return
                if released_scope == 'query' and not (selected or reads.answers or reads.issues or correction_used):
                    yield from settle_round()
                    correction_used = True
                    correction = '尚无查询回执。需要核实数据时请调用对应工具。'
                    continue
                if goals.TOOL in selected:
                    if not goal_offer or len(reply.tool_calls) != 1:
                        raise DataError('GOAL_INTENT_INVALID', '目标修订不能附带执行请求。')
                    result = goals.record_message(control.goal, machine.tools.base, reply)
                    yield 'step', dict(seq=1, tool=goals.TOOL, status='ok', operation_receipt=True, result_summary=result)
                    yield 'done', dict(content=reply.content or '', step_count=1,
                                       reply_status='needs_input' if result['intent']=='clarify' else 'replied')
                    return
                if step_plan.TOOL in selected:
                    if (can_plan and not correction_used and len(selected) > 1
                            and selected - {step_plan.TOOL} <= observations.READS):
                        correction_used = True
                        correction = step_plan.mixed_feedback(reply.tool_calls, step_plan.numbered(content))
                        continue
                    if not can_plan or len(reply.tool_calls) != 1 or selected != {step_plan.TOOL}:
                        raise DataError('PLAN_STEP_BOUNDARY', '分步操作必须单独提交，未执行。')
                    call = reply.tool_calls[0]
                    try:
                        record, result = step_plan.commit(machine, content, call, edit_target=edit_target)
                    except step_plan.PlanInputError as error:
                        if correction_used:
                            raise
                        correction_used = True
                        edit_target = error.payload.context.get('step', edit_target)
                        correction = safe_error(error)['reason']
                        continue
                    if result['action'] == 'together':
                        interactive = False
                        correction = '按本轮普通请求处理，未建立计划，未执行任何写入。'
                        continue
                    if row:
                        store.round_status(row['id'], 'done')
                    count = 2 if preview_messages else 1
                    yield 'step', dict(seq=count, tool=step_plan.TOOL, status='ok', operation_receipt=True,
                                       result_summary=result)
                    if result['action'] == 'preview':
                        from .conversation import step_preview
                        edit_target = result['step']
                        body = record['document']['steps'][edit_target - 1]
                        preview_note = f"第{edit_target}步预览：{body}（未执行）"
                        if facts.approvals:
                            yield 'done', dict(content=preview_note, step_count=1)
                            return
                        # Keep the observation local to this turn. Only the inspected item can be edited.
                        inspected = dict(id=call.id, name=call.name, arguments=json.loads(call.arguments_json))
                        preview_messages = [
                            machine._assistant_tool_message([inspected], reply.reasoning_content),
                            dict(role='tool', tool_call_id=call.id, content=step_preview(edit_target, body))]
                        continue
                    if result['action'] == 'edit':
                        yield 'done', dict(content=step_plan.edit_note(result), step_count=count)
                        return
                    if not record:
                        yield 'done', dict(content='逐步计划已取消。', step_count=1)
                        return
                    released = record['document']['steps'][record['step']]
                    from .router import confirmation_command
                    from .regression_plan import PREFIX
                    if (step_kind(record) in ('regression', 'experiment', 'inference', 'study')
                            or confirmation_command(released) or released.startswith(PREFIX)):
                        yield 'clarify', dict(question='已进入当前步骤。请核对对应方案并独立确认运行，尚未提交。',
                                              reply_status='needs_input')
                        return
                    # Start with a fresh tool offer and history. Never dispatch
                    # stored text through user confirmation or command handlers.
                    yield from generate(machine, content=released, workspace=workspace)
                    return
                # Catalogue lookups may be batched. Never admit a write from a mixed batch.
                lookup = ('preprocess.operators' in selected & offer.names
                          and len(reply.tool_calls) <= MAX_TOOL_CALLS
                          and (prepared or (selected & edits.LABELS.keys() and not observing and not write_attempted)))
                if reply.tool_calls and (range_options or (
                        revision_retry and selected != {'experiments.draft_get'})):
                    edits.require(len(reply.tool_calls) == 1 and selected == {edits.UPDATE}, edits.NO_PROPOSAL)
                if getattr(machine.tools, 'work', False) and any(SCOPES.get(name) == 'global' for name in selected):
                    raise DataError('SESSION_SCOPE_MISMATCH', '工作会话不提供全局工具，整组未执行。')
                if (selected == {'datasets.describe'} and selected <= offer.names
                        and not write_attempted and not continuation and not observing
                        and len(reply.tool_calls) > MAX_TOOL_CALLS):
                    if describe_replanned:
                        yield from finish_query(f'本批未执行。每批最多查询 {MAX_TOOL_CALLS} 张图片的形状，请缩小范围。',
                                                'needs_input', 'needs_input')
                        return
                    describe_replanned = True
                    correction = (f'逐图查询超过单批 {MAX_TOOL_CALLS} 次上限，整批未执行。'
                                  '仅需形状时分批查询。光谱差异可在已核验的训练范围内使用 active_draft 体检。')
                    continue
                if reply.tool_calls:
                    native_calls += len(reply.tool_calls)
                    if native_calls > MAX_TOOL_CALLS:
                        raise DataError('AGENT_BUDGET_EXCEEDED', '本轮工具调用已达上限，已保留进度。')
                if no_canvas and selected & BAND_READS - available_names:
                    yield from finish_query(canvas_hint, 'needs_input', 'needs_input')
                    return
                if (single and not (observing or continuation or business_started or write_attempted or prepared)
                        and selected & {'experiments.inference_update', 'experiments.inference_inspect'}
                        and selected <= {'experiments.inference_update', 'experiments.inference_inspect',
                                        'experiments.inference_get', 'experiments.session_summary', 'experiments.history_list'}
                        and selected <= offer.names and single.stage_restart(reply.tool_calls)):
                    yield from present()
                    return
                if (selected and not selected & available_names and not trial_only and not write_attempted
                        and not continuation and not correction_used and not unavailable_replanned):
                    # No arguments were admitted and no handler ran. Correcting a
                    # tool name must not consume a later preview's parameter retry.
                    unavailable_replanned = True
                    correction = '上次选择不可用，未执行。请使用本轮展示的能力重新规划。'
                    continue
                # Rejected groups are never queued. Only visible, non-executing
                # proposals are eligible for a fresh model decision.
                if (len(reply.tool_calls) > 1 and not batch_replanned
                        and not (observing or continuation or business_started or write_attempted
                                 or read_only or trial_only or single and single.context.image_read_only)
                        and selected <= offer.names and selected <= offer.eligible
                        and (selected & PLANNING and planning and not (planning.target or planning.sam_transfer)
                             or reads.answers and not selected & observations.READS)
                        and selected <= (PLANNING | FOLLOW_UP | edits.REVERSIBLE | observations.READS
                                         | DISCOVERY_READS) and not selected <= edits.REVERSIBLE):
                    batch_replanned = True
                    correction = workbench.batch_feedback(selected, reads)
                    calls = None
                    continue
                # Split BEFORE group preflight or any side-effecting handler. Only
                # admitted reads become executable calls. Never queue the write tail.
                if not trial_only and not (planning and planning.target) and (
                        lookup or selected & observations.READS or observing
                        or (reads.answers or reads.issues) and not selected and not (reply.content or '').strip()):
                    if not lookup and not selected & observations.READS:
                        if not selected:
                            yield from settle_round()
                        if selected and not reads.stalls:
                            reads.stalls += 1
                            correction = '只核实当前目标。请按本次可用的查询补充依据。'
                            continue
                        yield from conclude(note='已核对可用信息，其他操作尚未执行。' if reads.split and not observing else '')
                        return
                    if continuation or (write_attempted and not prepared):
                        observations.deny('prior_operation')
                    batches = store.turn_rounds(session_id,turn_id) if turn_id else []
                    remaining = MAX_WORKFLOW_STEPS - (turn_step_count() if turn_id else 0)
                    if len(batches) >= MAX_WORKFLOW_BATCHES or remaining <= 0:
                        yield from conclude(note='已保留本次核实结果，还有部分内容待核对。')
                        return
                    limit = min(remaining, MAX_TOOL_CALLS)
                    batch, bindings = reads.prepare(reply.tool_calls[:limit], offer, facts, inquiry, content, single)
                    if row:
                        store.round_status(row['id'],'done')
                    row = store.new_round(session_id,content,batch,'running',turn_id=turn_id)
                    if reply.reasoning_content is not None:
                        reasoning_by_round[row['id']] = reply.reasoning_content
                    if not business_started:
                        from .request_recovery import checkpoint
                        checkpoint(machine,'reading',row=row,bindings=bindings,facts=facts)
                    turn_id = row['turn_id']
                    # Provider reasoning can contain discarded actions and private selectors.
                    # Only the validated call/receipt pairs are returned to the planner.
                    yield from reads.run(row,batch,bindings,inquiry,execute,facts,on_expand=expand)
                    if (reads.prediction_read and not prepared and not reads.issues and not reads.split
                            and not reads.target_changed and batch and len(batch) == len(reply.tool_calls)
                            and all(call['name'] in (observations.INFERENCE, observations.TASKS) for call in batch)):
                        from .inference_flow import prediction_question
                        if prediction_question(content):
                            yield from finish_query(*reads.prediction_read)
                            return
                    if (not prepared and not reads.issues and not reads.split and len(batch) == 1
                            and batch[0]['name'] == observations.TASKS
                            and batch[0]['arguments'].get('detail') in ('propose_stop', 'reconcile')):
                        yield from conclude()
                        return
                    if reads.target_changed or reads.stalls >= 2 or len(reply.tool_calls)>limit:
                        yield from conclude(note='还有部分请求未完成。' if reads.split or len(reply.tool_calls)>limit else '')
                        return
                    if reads.argument_errors:
                        failed_tools = '、'.join(sorted(reads.argument_errors))
                        correction = (f'{failed_tools} 查询参数未通过校验。请根据工具定义只重试未成功的查询，'
                                      '省略无关的可选字段。成功的查询仍有效，核实前不执行写入。')
                        if 'experiments.draft_get' in reads.argument_errors and 'experiments.inspect' in offer.names:
                            correction += '查看完整训练方案卡用 experiments.inspect({})。查询预处理参数须指定步骤 step 或算子 op。'
                    elif training_saved:
                        correction = '本轮已保存最新训练修订。若目标已满足，请直接总结答复，不重复提交相同配置。'
                    elif can_plan and step_request.record and not reads.issues:
                        correction = '本轮已查询，计划未改。请依据实际回执继续。'
                    else:
                        correction = FOLLOW if not observing else '只读。按回执补充必要查询，已有依据就结束。'
                    if reads.split and reads.split <= offer.names and not observing:
                        correction += workbench.batch_feedback(reads.split, reads)
                    calls = None
                    continue
                if (reads.answers or reads.issues) and selected and not (
                        selected <= {ENABLE_KIT}
                        or not observing and all(call_is_read_only(c, exclude=observations.READS) for c in reply.tool_calls)
                        and selected <= offer.eligible
                        or selected <= edits.REVERSIBLE and selected <= offer.eligible
                        or prepared and selected == {image_trial.TOOL} and not reads.issues
                        or len(reply.tool_calls) == 1 and (
                            selected <= edits.LABELS.keys() and selected <= offer.eligible and not (
                                edits.IMAGE_PREVIEW in selected and not preview_call(reply.tool_calls[0])) or
                            not observing and not write_attempted and not continuation
                            and selected <= offer.eligible and (
                                selected <= PLANNING or single and selected <= FOLLOW_UP))):
                    if (ENABLE_KIT in selected and len(reply.tool_calls) > 1 and not discovery_replanned
                            and not (observing or continuation or business_started or write_attempted)):
                        discovery_replanned = True
                        correction = '请先单独调用 tools.enable_kit 展开所需工具组，不要与后续操作混在同一批；收到新工具定义后再执行后续步骤。'
                        calls = None
                        continue
                    route_trace.decision('permission_denied' if selected - offer.eligible else 'mixed_after_read',
                                         selected)
                    if (len(reply.tool_calls) > 1 and not batch_replanned and selected <= offer.names
                            and selected <= offer.eligible and not (observing or continuation or business_started
                            or write_attempted or read_only or single and single.context.image_read_only)
                            and all(c.name in FOLLOW_UP | PLANNING | edits.REVERSIBLE or
                                    call_is_read_only(c, exclude=observations.READS) for c in reply.tool_calls)):
                        batch_replanned = True
                        correction = workbench.batch_feedback(selected, reads)
                        calls = None
                        continue
                    yield from conclude(note='已保留核对结果，其他操作尚未执行。')
                    return
                if preprocess_adoption.APPLIED in selected and (
                        len(reply.tool_calls) != 1 or observing or continuation or write_attempted or business_started
                        or content != machine.tools.annotation_original):
                    observations.deny('mixed')
                selected_plan = selected & PLANNING
                if trial_only and trial_correction is None and requested_read == image_trial.TOOL and selected == {image_trial.CATALOG}:
                    requested_read = image_trial.CATALOG
                if selected & TRIAL_READS or trial_only and requested_read == image_trial.CATALOG:
                    if (len(reply.tool_calls) != 1 or continuation or (business_started or write_attempted) and not prepared
                            or not trial_only and (observing or single and single.context.image_read_only)
                            or requested_read and selected != {requested_read}):
                        observations.deny('mixed')
                    observing = trial_only = True
                    requested_read = reply.tool_calls[0].name
                    trial_topic = 'foreground' if requested_read == foreground.TOOL else 'preprocess' if requested_read in image_trial.READS else 'sam' if requested_read == sam_intent.TOOL else 'bands'
                    route_trace.observation('selected', tool=requested_read, topic=trial_topic)
                elif trial_only and selected:
                    observations.deny('mixed')
                if selected_plan or planning and planning.target:
                    if (observing or not planning or business_started or continuation or write_attempted
                            or single and single.context.image_read_only or len(reply.tool_calls) != 1
                            or not selected_plan or planning.target and selected_plan != {planning.target}):
                        route_trace.planning('denied', 'mixed' if len(reply.tool_calls) > 1 else 'prior_operation')
                        raise DataError('OPERATION_NOT_AUTHORIZED', '标注规划须在新请求中单独执行，本组未执行。')
                    planning.target = reply.tool_calls[0].name
                    route_trace.planning('selected')
                if trial_only and not selected:
                    yield from settle_round()
                    yield from finish_query('未取得试算结果，请核对当前对象。', 'needs_input', 'needs_input')
                    return
                if (single and len(reply.tool_calls) > 1 and selected.intersection(edits.LABELS)
                        and not selected <= edits.REVERSIBLE):
                    route_trace.discovery('mixed_experiment_edit')
                    if selected & edits.HIGH_IMPACT_CANCELS:
                        raise DataError('EXPERIMENT_TOOL_PROTOCOL', '取消操作须单独发起，本组未执行。')
                    raise edits.EditDenied('训练方案编辑、寻优变更和工作台预检须单独提出，本组未执行。')
                if single and selected == {edits.STUDY}:
                    # A structured proposal can omit a sampling change from the original request.
                    # Reject the whole proposal before allowing even unrelated changes to the study.
                    from spectrumagent.experiments.study import check_extraction_request
                    from spectrumagent.data.error_catalog import DiagnosticValueError
                    try:
                        check_extraction_request(single.context.raw)
                    except DiagnosticValueError as exc:
                        raise edits.EditDenied(str(exc)) from exc
                preview_locked_this_batch = bool(single and not single.context.image_read_only
                                                 and any(preview_call(c) for c in reply.tool_calls))
                if preview_locked_this_batch:
                    single.context.image_read_only = True
                if (not selected and single and not (discovery_replanned or write_attempted or business_started
                        or observing or trial_only or continuation or correction_used or reads.issues
                        or single.context.image_read_only or getattr(machine.tools, 'recovery_root', None))
                        and (released_scope == 'draft' and not step_request.draft_revision
                             or reads.split & {edits.UPDATE, 'experiments.workspace_training_prepare',
                                           'experiments.csv_training_prepare'} & offer.names
                             # An inventory or an absent draft alone is a complete read.
                             or ('experiments.workspace_training_prepare' in offer.names
                                 and not facts.workflow.training_document and not reads.stalls
                                 and expansions & {('experiment', 'inputs'), ('experiment', 'draft')}
                                 and any(key[0] == 'experiments.draft_get' for key in reads.answers)))):
                    discovery_replanned = True
                    yield from settle_round()
                    correction = ('本轮尚无保存或执行回执。若用户要求操作且信息充分，'
                                  '现在调用相应工具。仅查询、预览或缺少必要信息时直接回答。')
                    continue
                model_text = (single.context.redact(reply.content or "") if single
                              else ABSOLUTE_FRAGMENT.sub('本地输入源', reply.content or ""))
                # Keep formula backslashes and slashes in user-facing prose. Explicit
                # drive paths are masked locally instead of erasing the entire answer.
                model_text = _mask_drive_paths(model_text)
                model_note = model_text.strip()
                if not reply.tool_calls:
                    yield from settle_round('answer')
                    if not (single and single.context.image_read_only):
                        commit_context()
                    if row is None:
                        creation_attempted = True
                        row = store.new_round(session_id, content, [], "done")
                        turn_id = row["turn_id"]
                    else:
                        store.round_status(row["id"], "done")
                    answer = readable(model_text, state)
                    if mapping:
                        answer = mapping + "\n" + answer
                    store.save_answer(row["id"], answer)
                    if step_request and step_request.released_input and not reads.issues:
                        step_request.answered = bool((reply.content or '').strip() and answer.strip()
                                                     and (released_scope != 'query' or reads.answers))
                    count = turn_step_count()
                    machine.state = State.DONE
                    # A successful table/archive lookup is a read receipt.
                    # Kit discovery alone still has no business outcome.
                    has_work = business_started or write_attempted or bool(reads.answers or reads.issues)
                    if not business_started and (reads.answers or reads.issues):
                        outcome = reads.final()[1]
                    else:
                        outcome = task_result() if has_work else 'observed'
                    yield "done", {"content": answer, "step_count": count, 'request_status':'finished',
                                   **observed.reply_status(machine.tools, state, count if has_work or catalogues else 0, outcome)}
                    return
                batches = store.turn_rounds(session_id, turn_id) if turn_id else []
                step_count = sum(len(store.steps(session_id, batch["id"])) for batch in batches)
                if len(batches) >= MAX_WORKFLOW_BATCHES or step_count >= MAX_WORKFLOW_STEPS:
                    raise DataError("AGENT_BUDGET_EXCEEDED", "本次任务达到连续执行上限，已保留进度，请检查执行记录后继续")
                names = [call.name for call in reply.tool_calls]
                calls, rejected = [], []
                sequential = (len(names) > 1 and single and not (observing or continuation or single.context.image_read_only)
                              and selected <= edits.REVERSIBLE and selected <= offer.names
                              and len(names) <= min(MAX_TOOL_CALLS, MAX_WORKFLOW_STEPS - step_count))
                invalid_calls = {}
                missing, requested_expansions = {}, set()
                repeated_expansion = None
                for index, call in enumerate(reply.tool_calls):
                    started = perf_counter_ns()
                    try:
                        if single and single.context.image_read_only and (
                                call.name not in IMAGE_READS or write_attempted or
                                IMAGE_PREVIEW in names and len(names) != 1):
                            raise DataError('TOOL_ARGS_INVALID', '本轮仅可读取草稿或单独预检工作台训练方案。',
                                            reason_code='read_only_preview')
                        if index >= MAX_TOOL_CALLS or step_count + index >= MAX_WORKFLOW_STEPS:
                            raise DataError("TOOL_SEQUENCE_LIMIT", "工具序列超限")
                        if call.name not in offer.names:
                            machine.tools.resolve(call.name)
                            if (single and call.name == 'experiments.study_cancel'
                                    and single.context.dialogue.study.has_active(session_id)):
                                raise DataError('STUDY_RUNNING', '后台寻优正在运行，请在任务卡核对进度或停止。')
                            if single and call.name == 'experiments.inference_cancel':
                                inf_service = single.context.dialogue.inference.service
                                inf_row = single.context.infer
                                inf_running = inf_service.has_active(session_id) or bool(
                                    inf_row and inf_row.get('run_id') and inf_row.get('document', {}).get('model_id')
                                    and inf_service.status(inf_row['document']['model_id'], inf_row['run_id'],
                                                           owner=session_id).get('status') in ('queued', 'running'))
                                if inf_running:
                                    raise DataError('INFERENCE_RUNNING', '后台推理正在运行，请在推理任务卡点击“取消推理”。')
                            missing[call.name] = missing_kit(call.name, offer)
                            raise DataError('TOOL_KIT_NOT_ENABLED', '本次未执行，正在展开对应工具。')
                        if selected_plan:
                            raw_plan = planning.validate(call)
                        if call.name == sam_intent.TOOL:
                            sam_intent.precheck(call)
                        raw_args = bind_revision(single.context, call, inherit_grid=len(names) == 1) if single else call.arguments_json
                        arguments = validated_arguments(machine.tools, call.name, raw_args)
                        if single and single.context.resolve_fields(call.name, arguments):
                            arguments = validated_arguments(machine.tools, call.name, arguments)
                        if edits.reserved_commands(arguments.get('advice')):
                            # Model advice can also reach a later presentation card.
                            # It cannot issue local controls, even alongside a valid call.
                            arguments.pop('advice')
                        if call.name == foreground.TOOL:
                            foreground.validate(arguments, machine.tools)
                        elif call.name == image_trial.TOOL:
                            image_trial.validate(arguments, machine.tools)
                        elif trial_only and call.name == image_trial.CATALOG:
                            arguments.setdefault('adapter', 'preprocess.image_run')
                            if arguments['adapter'] not in ('experiments.pipeline','csv.preprocess','preprocess.image_run'):
                                raise DataError('TOOL_ARGS_INVALID','当前仅查询真实可试算的预处理适配器。')
                        elif trial_only:
                            if no_canvas and call.name in BAND_READS and arguments.get('mode') != 'report':
                                raise DataError('OPERATION_NOT_AUTHORIZED', canvas_hint)
                            from .band_trials import validate_input
                            validate_input(call, arguments, machine.tools)
                        if call.name == ENABLE_KIT:
                            target = offer.expansion(arguments)
                            if target[1]:
                                # Pin the actual default for kit-only callers across a pause.
                                arguments['group'] = target[1]
                            if target in expansions or target in requested_expansions:
                                if len(names) == 1 and not (observing or continuation or business_started or write_attempted):
                                    repeated_expansion = target
                                raise DataError('AGENT_NO_PROGRESS', '本轮已经展开该能力，请直接使用已展示的工具。')
                            requested_expansions.add(target)
                        if single and not trial_only and not sequential:
                            single.prepare(call.name, arguments, content, offer)
                            if (call.name == 'experiments.inference_inspect' and single.context.closed_inference
                                    and single.context.paths and len(names) != 1):
                                raise DataError('EXPERIMENT_TOOL_PROTOCOL', '新建推理不能与其他业务操作混合执行，旧记录已保留。')
                        if not selected_plan and not trial_only:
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
                        record_rejection(call, error)
                        raw = call.arguments_json.encode("utf-8")
                        rejected.append((call.name, {"_raw_sha256": sha256(raw).hexdigest(),
                            "_raw_bytes": len(raw)}, error,
                            (perf_counter_ns() - started) // 1_000_000))
                        if sequential:
                            invalid_calls[call.id] = error
                            calls.append(dict(id=call.id, name=call.name, arguments=rejected[-1][1]))
                if row is not None:
                    store.round_status(row["id"], "done")
                if any(error.code == 'SESSION_SCOPE_MISMATCH' for _, _, error, _ in rejected):
                    raise DataError('SESSION_SCOPE_MISMATCH','本组包含范围外操作，整组未执行')
                if sequential:
                    # One journal slot per call. Each tool consumes its own scoped edit,
                    # never a blanket authorization for the rest of the batch.
                    row = store.new_round(session_id, content, calls, 'running', turn_id=turn_id)
                    turn_id = row['turn_id']
                    if reply.reasoning_content is not None:
                        reasoning_by_round[row['id']] = reply.reasoning_content
                    failures = []
                    for index, item in enumerate(calls, 1):
                        name, args = item['name'], item['arguments']
                        try:
                            if item['id'] in invalid_calls:
                                raise invalid_calls[item['id']]
                            if edits.is_high_impact(name, args, single.context):
                                raise DataError('OPERATION_NOT_AUTHORIZED', '覆盖现有方案需要独立确认。')
                            effect = decide_group(machine.tools, [item], experiment=True).effects[0]
                            check_repeat(machine, turn_id, item, effect)
                            # Never carry the source revision into a dependent edit in this same batch.
                            if (name == edits.UPDATE and edits.CSV_PREPARE in names[:index-1]
                                    and 'expected_revision' not in json.loads(reply.tool_calls[index-1].arguments_json)):
                                args['expected_revision'] = single.context.initial_training['record'].get('revision', 0)
                            single.prepare(name, args, content, offer)
                            single.context.edit = edits.Edit(machine, single.context, item, content)
                        except DataError as error:
                            if item['id'] not in invalid_calls:
                                record_rejection(reply.tool_calls[index-1], error)
                            summary = safe_error(error)
                            summary['latest_revision'] = single.context.initial_training['record'].get('revision', 0)
                            if args.get('expected_revision', summary['latest_revision']) != summary['latest_revision']:
                                summary = conflict()
                            summary.setdefault('detail', '本项未执行，请核对当前对象及操作权限。')
                            yield machine._step_event(store.add_step(row, name, args, 'rejected', summary, 0,
                                                                     tool_call_id=item['id']))
                            failures.append(f"{index} {name} 未执行。{summary['detail']}")
                            if name == edits.CSV_PREPARE:
                                break
                            continue
                        if control:
                            yield 'progress', tool_progress(item)
                        step, error = execute(item)
                        result, stop = yield from observe_step(item, effect, step, error)
                        if stop:
                            return
                        edit, single.context.edit = single.context.edit, None
                        if error:
                            record_rejection(reply.tool_calls[index-1], error)
                            if error.code in SYSTEM_ERRORS or result.get('write_status') == 'unknown':
                                raise error
                            # This correction goes back to the model, including on a partial batch failure.
                            reason = result.get('reason') or safe_error(error)['reason']
                            failures.append(f'{index} {name} {reason}')
                            if name == edits.CSV_PREPARE:
                                break
                            continue
                        edit.readback(result)
                        write_attempted = True
                        if (yield from refresh_training(item, result, can_finish=index == len(calls) and not failures)):
                            return
                    if failures:
                        correction = '\n'.join(failures + ['按逐项回执继续，只修正未成功项。'])
                    calls = None
                    continue
                reload_targets = set(missing.values()) - recovered
                if reload_targets:
                    for target in reload_targets:
                        expand(target)
                    if missing.keys() <= current_offer().names:
                        recovered.update(reload_targets)
                        for kit, group_name in reload_targets:
                            route_trace.discovery('reloaded', kit=kit, group=group_name)
                    else:
                        reload_targets.clear()
                        route_trace.discovery('conflict')
                retryable_parameter = SingleLoop.correction_error(rejected) if (single or observing) and not missing else None
                if rejected:
                    calls = []
                if (not observing and not selected_plan and not (single and single.context.image_read_only)
                        and not any(edits.protected(c['name'], c['arguments']) for c in calls)
                        and any(call['name'] != ENABLE_KIT and call['name'] not in DISCOVERY_READS for call in calls)):
                    commit_context(calls)
                group = decide_group(machine.tools, calls, experiment=bool(single) or observing)
                if calls and edits.protected(calls[0]['name'], calls[0]['arguments']):
                    edits.require(single and not (observing or continuation or (write_attempted and not prepared) or
                                  single.context.image_read_only), edits.DENIED)
                    # Do not rebase silently. A corrected revision is a new model call
                    # against the same pinned object, never a grant for a different patch.
                    call = calls[0]
                    pinned = single.context.initial_training
                    if revision_retry:
                        if call['arguments']['expected_revision'] != revision_retry['expected_revision']:
                            raise DataError('EXPERIMENT_DRAFT_CONFLICT', edits.STALE)
                        edits.require(call['arguments'] == revision_retry, edits.STALE)
                    if call['name'] == edits.UPDATE and pinned:
                        revision = pinned['record'].get('revision', 0)
                        if call['arguments']['expected_revision'] != revision:
                            revision_retry = dict(call['arguments'], expected_revision=revision)
                            row = store.new_round(session_id, content, calls, 'running', turn_id=turn_id)
                            turn_id = row['turn_id']
                            if reply.reasoning_content is not None:
                                reasoning_by_round[row['id']] = reply.reasoning_content
                            record_rejection(reply.tool_calls[0], DataError('EXPERIMENT_DRAFT_CONFLICT', edits.STALE))
                            yield machine._step_event(store.add_step(row, call['name'], call['arguments'],
                                'error', conflict(), 0, tool_call_id=call['id']))
                            correction = f'请核对最新 expected_revision 为 {revision}。重新提交时仅修正版本号。'
                            calls = None
                            continue
                    needs_proposal = edits.is_high_impact(call['name'], call['arguments'], single.context)
                    try:
                        edit = edits.Edit(machine, single.context, call, content, preview_only=needs_proposal)
                    except DataError as error:
                        if error.code != 'EXPERIMENT_CONFIG_INVALID':
                            raise
                        record_rejection(reply.tool_calls[0], error)
                        row = store.new_round(session_id, content, calls, 'running', turn_id=turn_id)
                        turn_id = row['turn_id']
                        if reply.reasoning_content is not None:
                            reasoning_by_round[row['id']] = reply.reasoning_content
                        yield machine._step_event(store.add_step(row, call['name'], call['arguments'],
                            'error', safe_error(error), 0, tool_call_id=call['id']))
                        calls = None
                        continue
                    if range_options:
                        edits.require(calls[0]['arguments'] in range_options,
                                      '纠正波长范围时其他参数也发生变化，本轮未写入。请核对原设置。')
                    elif edit.name == edits.UPDATE and not correction_used:
                        args = calls[0]['arguments']
                        alternative = edits.grid_alternative(single.context, args)
                        if alternative:
                            correction, grid = alternative
                            range_options = [args, dict(args, axis=grid)]
                            if grid['method'] == 'linear':
                                range_options.append(dict(args, axis={k:v for k,v in grid.items() if k != 'method'}))
                            correction_used = True
                            calls = None
                            continue
                    if not edit.authorized:
                        yield from propose(edit)
                        return
                    single.context.edit = edit
                creation_attempted = True
                row = store.new_round(session_id, content, calls, "running",
                                      turn_id=turn_id, draft_bindings=group.bindings)
                turn_id = row["turn_id"]
                if not observing and not selected_plan and not context_pending and hasattr(machine.tools, 'bind_annotation_turn'):
                    machine.tools.bind_annotation_turn(row)
                if reply.reasoning_content is not None:
                    reasoning_by_round[row["id"]] = reply.reasoning_content
                for name, arguments, error, elapsed in rejected:
                    summary = safe_error(error)
                    if name == edits.UPDATE and single and single.context.initial_training:
                        summary.update(latest_revision=single.context.initial_training['record'].get('revision', 0),
                                       draft_changed=False)
                    if name in missing:
                        route_trace.decision('not_offered', [name])
                    route_trace.experiment('not_offered' if name in missing else 'invalid_arguments', name)
                    if selected_plan:
                        from spectrumagent.parameter_feedback import issue_summary
                        summary.update(issue_summary(getattr(planning, 'issues', [])))
                        route_trace.planning('denied', 'arguments' if not missing else 'unavailable')
                    if reload_targets and name in missing:
                        kit, group_name = missing[name]
                        summary.update(reload_kit=kit, reload_group=group_name,
                                       detail='整组未执行。已展开所需工具，请根据新定义重新选择。')
                    yield machine._step_event(store.add_step(row, name, arguments, "rejected", summary, elapsed))
                if repeated_expansion:
                    if discovery_replanned:
                        from .experiment_receipts import Reply
                        question = '还没确定下一步操作，未修改数据。'
                        if 'experiments.group_split_preview' in offer.names:
                            question += '要先核对原图和标注的配对，还是按实物分组预览训练集和测试集？'
                        else:
                            question += '请说明要处理的对象和希望得到的结果。'
                        yield from present([Reply(question, True)])
                        return
                    discovery_replanned = True
                    correction = offer.discovery_hint(repeated_expansion)
                    calls = None
                    continue
                if (not discovery_replanned and not (observing or continuation or business_started or write_attempted)
                        and len(rejected) == 1 and rejected[0][0] == ENABLE_KIT
                        and rejected[0][2].code == 'TOOL_GROUP_UNAVAILABLE' and offer.options):
                    discovery_replanned = True
                    available = '、'.join(sorted(offer.options))
                    correction = (f'所选实验工具组当前不可用，业务操作未执行。'
                                  f'当前可用的实验组为 {available}，请展开所需工具组后继续原任务。')
                    calls = None
                    continue
                if reload_targets:
                    labels = '、'.join(sorted(group or kit for kit, group in reload_targets))
                    correction = f'已开启 {labels} 工具包，本组尚未执行，请继续调用。'
                    if edits.UPDATE in missing and single and single.context.initial_training:
                        revision = single.context.initial_training['record'].get('revision', 0)
                        if facts.workflow.training_revision == revision:
                            correction += f'最新 expected_revision 为 {revision}。'
                    calls = None
                    continue
                if trial_only and rejected:
                    error = rejected[0][2]
                    fields = error.payload.context.get('fields', [])
                    if (requested_read in (sam_intent.TOOL, image_trial.TOOL, foreground.TOOL) and not correction_used and not missing and fields
                            and all(f.get('field','').split('.')[-1] == 'mode' and f.get('rule') == 'missing' for f in fields)):
                        trial_correction = json.loads(reply.tool_calls[0].arguments_json)
                        correction_used = True
                        correction = '仅补齐试算的 mode，其余字段保持不变，单独调用原工具。'
                        calls = None
                        continue
                    if requested_read == image_trial.TOOL:
                        image_trial.block_rejected(machine.tools,reply.tool_calls)
                    if requested_read == foreground.TOOL:
                        foreground.block_rejected(machine.tools,reply.tool_calls)
                    if requested_read == foreground.TOOL and error.code == 'TOOL_ARGS_INVALID':
                        answer = parameter_answer(error).rstrip('。') + '。保留原值，请核对图号、有限亮度、互异波长和整数列数。草稿未变。'
                    elif requested_read == sam_intent.TOOL and error.code == 'TOOL_ARGS_INVALID':
                        answer = parameter_answer(error).rstrip('。') + '。请分别查询、回看或试算。仅 1–3 张不同图片、1–4 组，续改须有明确非空变化。'
                    else:
                        answer = parameter_answer(error)
                    yield from finish_query(answer, 'needs_input', 'needs_input')
                    return
                if selected_plan and rejected:
                    error = rejected[0][2]
                    fields = error.payload.context.get('fields', [])
                    if (error.code == 'TOOL_ARGS_INVALID' and fields and not correction_used
                            and all(f.get('rule') == 'missing' for f in fields)
                            and all(f['field'] in {'mode', 'action', 'operation'} for f in fields)):
                        planning.correction = raw_plan, {f['field'] for f in fields}
                        correction_used = True
                        correction = SingleLoop.correction_hint(error) + ' 仅补齐缺失字段，同一工具，原参数原样保留。'
                        calls = None
                        continue
                    if getattr(planning, 'issues', None):
                        from spectrumagent.parameter_feedback import issue_text
                        answer = '。'.join(issue_text(issue) for issue in planning.issues) + '。请指定合法值，原方案未变。'
                    elif missing or error.code == 'TOOL_GROUP_UNAVAILABLE':
                        answer = '本轮缺少有效批次、任务、已选范围或参考引用。请核对本次操作的对象。'
                    else:
                        answer = parameter_answer(error) if error.code == 'TOOL_ARGS_INVALID' else error.payload.detail
                    yield from planning_reply(answer, {'stage': 'blocked'})
                    return
                if missing:
                    raise DataError('TOOL_KIT_NOT_ENABLED', '整组未执行。请核对已完成的步骤和所需工具后继续。')
                if stale := next((error for _, _, error, _ in rejected if error.code in {
                        'STUDY_RUNNING', 'INFERENCE_RUNNING', 'WORKSPACE_PLAN_EXPIRED', 'WORKSPACE_PLAN_REFERENCE_REQUIRED'}), None):
                    yield from parameter_reply(stale)
                    return
                if blocked := next((error for _, _, error, _ in rejected if error.code in {
                        'TOOL_GROUP_UNAVAILABLE', 'AGENT_NO_PROGRESS'}), None):
                    raise blocked
                if retryable_parameter and retryable_parameter.code == 'TOOL_ARGS_INVALID':
                    if names == ['annotations.status_batch'] and not calls:
                        try:
                            scope_args = json.loads(reply.tool_calls[0].arguments_json)
                        except ValueError:
                            scope_args = None
                        if (not isinstance(scope_args, dict) or not safe_error(retryable_parameter).get('retryable')
                                or not workbench.scope_query(names[0], scope_args)):
                            yield from parameter_reply(retryable_parameter)
                            return
                        unresolved_scope = scope_args
                    # Never retry a typed preview with different user-supplied values;
                    # allow one structural correction for extra_forbidden fields or wrong spatial tool.
                    param_fields = retryable_parameter.payload.context.get('fields') or []
                    extra_only = bool(param_fields) and all(
                        isinstance(f, dict) and f.get('rule') in ('extra_forbidden', 'wrong_spatial_tool') for f in param_fields)
                    wrong_spatial_tool = extra_only and any(
                        f.get('rule') == 'wrong_spatial_tool' for f in param_fields)
                    if IMAGE_PREVIEW in names and not extra_only and not (
                            len(names) == 1 and retryable_parameter.payload.context.get('reason_code') == 'plan_reference_required'):
                        yield from parameter_reply(retryable_parameter)
                        return
                    if ((correction_used or write_attempted) and (
                            observing or continuation or single and single.context.image_read_only)) or any(
                            err.code != 'TOOL_ARGS_INVALID'
                            or err.payload.context.get('reason_code') == 'operation_context_forbidden'
                            for _, _, err, _ in rejected):
                        yield from parameter_reply(retryable_parameter)
                        return
                    if wrong_spatial_tool and preview_locked_this_batch and single:
                        single.context.image_read_only = False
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
                offset = 0
            for index in range(offset, len(calls)):
                call, effect = calls[index], group.effects[index]
                if answer := authorization.request_refusal(state, call):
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
                    yield 'progress', tool_progress(call)
                binding = group.binding(index, store.steps(session_id, row['id'])) if group.bindings else None
                step, error = execute(call, binding=binding)
                if error and single and not requested_edit and call['name'] in edits.TRAINING_WRITES | {'experiments.inspect'}:
                    record_rejection(reply.tool_calls[index], error)
                    if json.loads(step['result_summary']).get('retryable'):
                        single.context.edit = None
                        yield machine._step_event(step)
                        break
                if effect.writes and not (error and error.code in REVISION_CONFLICTS):
                    write_attempted = True
                if call['name'] == preprocess_adoption.APPLIED:
                    yield machine._step_event(step)
                    result = json.loads(step['result_summary'])
                    answer = error.payload.detail if error else result['local_answer']
                    yield from finish_query(answer, 'needs_input' if error else 'observed', 'adoption')
                    return
                if trial_only:
                    result = json.loads(step['result_summary'])
                    yield machine._step_event(step)
                    failed = error or result.get('issue_code')
                    answer = result.get('local_answer') or (
                        '前景试算未完成，请核对原推理草稿和参数。' if requested_read==foreground.TOOL
                        else '本次试算未完成，请核对画布与参数后重试。')
                    outcome = 'needs_input' if failed else 'observed'
                    route_trace.observation('executed', tool=call['name'], topic=trial_topic, conclusion=outcome)
                    if (prepared and requested_read == image_trial.TOOL and not failed
                            and result.get('preview_source') == 'training' and result.get('paired')):
                        # This read belongs to a live configuration turn. Return
                        # its sanitized receipt, without granting adoption.
                        observing = trial_only = False
                        requested_read = None
                        break
                    yield from finish_query(answer, outcome, outcome)
                    return
                if call['name'] in PLANNING:
                    result = json.loads(step['result_summary'])
                    if error:
                        answer = ABSOLUTE_FRAGMENT.sub('本地来源', getattr(planning, 'failure', error.payload.detail))[:500]
                    else:
                        answer = planning.answer
                    route_trace.planning('receipt', result.get('stage', 'error'))
                    yield machine._step_event(step)
                    yield from planning_reply(answer, result, recorded=not error)
                    return
                if single and single.context.edit:
                    edit = single.context.edit
                    if error:
                        route_trace.experiment('conflict' if error.code in REVISION_CONFLICTS else 'blocked',
                                               edit.name, edit.revision)
                    else:
                        edit.readback(json.loads(step['result_summary']))
                result, stop = yield from observe_step(call, effect, step, error)
                if stop:
                    return
                if unresolved_scope is not None:
                    break
                if result is None:
                    continue
                if error and (error.code in SYSTEM_ERRORS or result.get('write_status') == 'unknown'):
                    raise error
                if error and (call['name'] == IMAGE_PREVIEW or
                              call['name'] == 'experiments.draft_get' and call['arguments'].get('query')):
                    yield from parameter_reply(error)
                    return
                if error and single and single.context.edit:
                    if (yield from present(single.after_tool(call, result, error, last=True,
                                          turn=turn_id, note='', check=check_request))):
                        single.context.edit = None
                        return
                    raise error
                if error and error.code in REVISION_CONFLICTS:
                    if call['name'] in retried_revisions:
                        raise error
                    retried_revisions.add(call['name'])
                    revision = result.get('latest_revision')
                    if type(revision) is int:
                        correction = (f"{call['name']} 未应用。最新 expected_revision 为 {revision}。"
                                      "仅重试一次，仍只提交用户要求的修改。")
                    break
                if error and error.code in SOURCE_ERRORS and effect is Effect.READ:
                    break  # Give the model a clean chance to inspect the right source before any dependent write.
                if (not error and single and not requested_edit and not continuation and not result.get('spatial_id')
                        and call['name'] in edits.TRAINING_WRITES | {'experiments.inspect'}):
                    if (yield from refresh_training(call, result, model_note, can_finish=index + 1 == len(calls))):
                        return
                    revision_retry = range_options = None
                    continue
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
        if isinstance(exc, edits.EditDenied) or getattr(exc, 'code', None) in (
                'OPERATION_NOT_AUTHORIZED', 'SESSION_SCOPE_MISMATCH'):
            route_trace.decision('permission_denied')
        if (reads.answers and not write_attempted and row and not continuation
                and getattr(exc, 'code', None) not in SYSTEM_ERRORS):
            if isinstance(exc, DataError):
                detail = single.context.redact(exc.payload.detail) if single else exc.payload.detail
                note = ABSOLUTE_FRAGMENT.sub('本地来源', detail)
            else:
                import structlog
                import traceback
                frames = traceback.extract_tb(exc.__traceback__)
                structlog.get_logger().error('agent_unhandled_after_read', error_type=type(exc).__name__,
                    function=frames[-1].name if frames else '', line=frames[-1].lineno if frames else 0)
                note = '后续操作未完成，请核对当前目标和授权。'
            yield from finish_query(note, 'needs_input', 'needs_input')
            return
        if isinstance(exc, edits.EditDenied):
            route_trace.discovery('binding_changed' if exc.payload.detail == edits.STALE else 'authorization_denied')
            if not continuation and not observing and not write_attempted:
                from .experiment_receipts import Reply
                if row:
                    store.cancel_running(row['id'])
                row = None
                yield from present([Reply(exc.payload.detail, True)])
                return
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
