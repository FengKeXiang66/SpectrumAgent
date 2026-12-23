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

    def emit(self, event, **fields):
        try:
            structlog.get_logger().info(event, trace_id=self.trace_id, entry=self.entry,
                                        route=self.route, round_number=self.round_number, **fields)
        except (OSError, ValueError):
            # A full disk or closed log stream must not interrupt a business action.
            pass

    def finish(self, status, code=None):
        error = code or self.error
        if error and (not isinstance(error, str) or not re.fullmatch('[A-Za-z0-9_]{1,80}', error)):
            error = 'UNKNOWN_ERROR'
        self.emit('agent_route_end', status=status, error_code=error)


def mark(route):
    if trace := _current.get():
        trace.route = route


def offered(tools):
    if trace := _current.get():
        trace.round_number += 1
        trace.emit('agent_route_offer', visible=sorted(t['function']['name'] for t in tools))


def selected(reply, tools):
    if trace := _current.get():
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
