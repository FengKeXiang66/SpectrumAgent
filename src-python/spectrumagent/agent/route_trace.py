"""Local routing diagnostics. No text, arguments, results or user identifiers."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import re
from uuid import uuid4

import structlog

_current = ContextVar('agent_route_trace', default=None)


@dataclass
class Trace:
    entry: str
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    route: str = 'admission'
    round_number: int = 0
    error: str | None = None
    requests: set = field(default_factory=set, repr=False)
    payloads: set = field(default_factory=set, repr=False)
    previous_offer: set | None = field(default=None, repr=False)

    def emit(self, event, **fields):
        try:
            structlog.get_logger().info(event, trace_id=self.trace_id, entry=self.entry,
                                        route=self.route, round_number=self.round_number, **fields)
        except (OSError, ValueError):
            # A full disk or closed log stream must not interrupt a business action.
            pass

    def decision(self, reason, names=()):
        from .tool_policy import V2_POLICIES
        if reason in ('stop_command', 'reconcile_command', 'context_changed', 'model_failure',
                      'invalid_arguments', 'permission_denied', 'mixed_after_read', 'not_offered'):
            known = {n for n in names if isinstance(n, str) and n in V2_POLICIES}
            self.emit('agent_route_decision', reason=reason, tools=sorted(known))

    def finish(self, status, code=None):
        error = code or self.error
        if error and (not isinstance(error, str) or not re.fullmatch('[A-Za-z0-9_]{1,80}', error)):
            error = 'UNKNOWN_ERROR'
        self.emit('agent_route_end', status=status, error_code=error)


def mark(route):
    if trace := _current.get():
        trace.route = route


def observation(stage, *, origin=None, reason=None, tool=None, conclusion=None, topic=None, count=None, basis=None):
    """Only fixed categories. Never accept raw model names, arguments or error text."""
    if trace := _current.get():
        from .observations import READS
        from .tool_policy import TRIAL_READS
        states = {'pending', 'idle', 'working', 'absent', 'unsubmitted', 'unverified', 'changed',
                  'ambiguous', 'queued', 'registered', 'running', 'cancel_requested', 'cancelled',
                  'failed', 'interrupted', 'completed', 'needs_reconciliation', 'succeeded',
                  'result_invalid', 'unavailable', 'blocked', 'needs_input', 'observed', 'canceled', 'canceling'}
        origins = {'next_answer', 'inference_view_latest', 'natural', 'model', 'automatic.task',
                   'references.catalog', 'task', 'followup', 'explicit'}
        topics = {'workspace','draft','inference_draft','foreground', 'preprocess', 'sam', 'bands', 'task', 'session', 'current', 'latest', 'progress', 'results', 'errors', 'empty', 'references', 'rounds'}
        reasons = {'scope', 'unavailable', 'mixed', 'restore', 'arguments', 'workspace_boundary', 'target',
                   'multiple', 'unique', 'absent', 'changed', 'page', 'explicit',
                   'prior_operation', 'execution', 'no_model', 'unconfigured', 'egress_disabled',
                   'model_error', 'no_evidence'}
        trace.emit('agent_route_query', stage=stage, origin=origin if origin in origins else None,
                   candidate_count=count if type(count) is int and count >= 0 else None,
                   basis=basis if basis in {'domain','current','latest','prior','ordinal','revision',
                         'earlier','retry','original','history','request','adoption','active','clarify'} else None,
                   topic=topic if topic in topics else None,
                   reason=reason if reason in reasons else None,
                   tool=tool if tool in READS | TRIAL_READS | {'preprocess.operators'} else None,
                   conclusion=conclusion if conclusion in states else None)


def task_control(action,domain,basis,outcome):
    if trace := _current.get():
        trace.emit('agent_task_control',action=action if action in ('stop','reconcile') else None,
                   domain=domain if domain in ('training','study','inference','annotation','operation',
                                               'preprocess','operator','adoption') else None,
                   basis=basis if basis in ('active','domain','prior','revision','ordinal','latest','retry','current') else None,
                   outcome=outcome if outcome in ('changed','unavailable','absent','terminal','unverified',
                                                 'duplicate','signal','preview','ambiguous') else None)


def planning(stage, outcome=None):
    if trace := _current.get():
        trace.emit('agent_route_annotation', stage=stage, outcome=outcome if outcome in {
            'mixed', 'prior_operation', 'arguments', 'unavailable', 'changed', 'preview', 'blocked',
            'catalog', 'view', 'guide', 'needs_input', 'needs_confirmation', 'replied', 'error',
            'submitted', 'queued', 'running', 'canceling', 'canceled', 'completed', 'failed',
            'partial', 'interrupted', 'cancelled'} else None)


def decision(reason, names=()):
    """Local control-flow evidence. No user input or provider-supplied identifiers."""
    if trace := _current.get():
        trace.decision(reason, names)


def offered(tools, *, offer=None, reasons=()):
    from .tool_policy import PLANNING
    if trace := _current.get():
        trace.round_number += 1
        visible = {t['function']['name'] for t in tools}
        if trace.previous_offer is not None and trace.previous_offer != visible:
            decision('context_changed', trace.previous_offer ^ visible)
        trace.previous_offer = visible
        trace.emit('agent_route_offer', visible=sorted(visible),
                   planning_candidates=sorted(offer.eligible & PLANNING) if offer else [],
                   visible_count=len(tools), kits=sorted(offer.kits) if offer else [],
                   groups=sorted(offer.groups) if offer else [], reasons=sorted(reasons))


def context(request, tools):
    """Count the scrubbed logical request before provider-specific name conversion."""
    if not (trace := _current.get()):
        return
    from .llm import _json
    counts = dict.fromkeys(('core', 'rules', 'examples', 'facts', 'business', 'history', 'input',
                            'feedback', 'tool_calls', 'tool_results'), 0)
    try:
        for part, message in zip(request.categories, request.messages):
            if calls := message.get('tool_calls'):
                counts['tool_calls'] += len(_json(calls))
            key = 'tool_results' if message['role'] == 'tool' else part
            counts[key] += len(message.get('content') or '')
        counts['tool_definitions'] = len(_json(tools))
        trace.emit('agent_route_context', unit='unicode_chars', blocks=list(request.blocks),
                   sizes=counts, visible_count=len(tools))
        from .request_cost import inputs
        trace.emit('agent_input_estimate', **inputs(request, tools, previous=trace.payloads))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        # Never include the offending content or make tracing a model prerequisite.
        return


def discovery(outcome, *, kit=None, group=None):
    if trace := _current.get():
        from .tool_policy import EXPERIMENT_GROUPS, KIT_NAMES
        trace.emit('agent_route_discovery', outcome=outcome,
                   kit=kit if kit in KIT_NAMES else None, group=group if group in EXPERIMENT_GROUPS else None)


def experiment(stage, name, before=None, after=None):
    from .tool_policy import V2_POLICIES
    policy = V2_POLICIES.get(name)
    if (trace := _current.get()) and policy and policy.experiment:
        trace.emit('agent_experiment_edit', stage=stage, tool=name,
                   before=before if type(before) is int else None,
                   after=after if type(after) is int else None)


def selected(reply, tools):
    if trace := _current.get():
        from .request_cost import outputs
        import json
        repeated = 0
        for call in reply.tool_calls or ():
            try:
                args = json.dumps(json.loads(call.arguments_json), sort_keys=True)
            except (ValueError, TypeError, RecursionError):
                continue
            # Process-local comparison only. Never log a digest or arguments.
            key = hash((call.name, args))
            repeated += int(key in trace.requests)
            trace.requests.add(key)
        try:
            trace.emit('agent_output_estimate', **outputs(reply), repeated_requests=repeated)
        except (AttributeError, TypeError, ValueError, OverflowError):
            pass
        visible = {t['function']['name'] for t in tools}
        # Untrusted model output must never become a free-text log field.
        trace.emit('agent_route_choice', selected=[
            call.name if call.name in visible else '<not_offered>' for call in (reply.tool_calls or [])])


def observe(message):
    """Keep eager admission and bind only during next(), including thread-pool handoffs."""
    @wraps(message)
    def wrapped(machine, **kwargs):
        trace = Trace('ui_action' if kwargs.get('ui_action') else
                      'content' if kwargs.get('content') is not None else 'decision')
        token = _current.set(trace)
        try:
            events = message(machine, **kwargs)
        except Exception as exc:
            trace.finish('rejected', getattr(exc, 'code', type(exc).__name__))
            raise
        finally:
            _current.reset(token)

        def stream():
            status = 'interrupted'
            try:
                while True:
                    token = _current.set(trace)
                    try:
                        kind, payload = next(events)
                    except StopIteration:
                        return
                    finally:
                        _current.reset(token)
                    if kind == 'step' and isinstance(payload.get('result_summary'), dict):
                        code = payload['result_summary'].get('error')
                        if code == 'TOOL_ARGS_INVALID':
                            trace.decision('invalid_arguments', [payload.get('tool')])
                        if isinstance(code, str) and re.fullmatch('[A-Z0-9_]{1,80}', code):
                            trace.error = code
                    elif kind in ('error', 'done', 'clarify', 'human_check', 'plan'):
                        status = payload.get('task_result') or payload.get('reply_status') or kind
                        if kind == 'error':
                            trace.error = payload.get('code')
                    yield kind, payload
            except Exception as exc:
                status = 'failed'
                trace.error = getattr(exc, 'code', type(exc).__name__)
                raise
            finally:
                trace.finish(status)
                if hasattr(events, 'close'):
                    events.close()
        return stream()
    return wrapped
