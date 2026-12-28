"""Opt-in, request-local diagnostics. Never attach raw calls to the agent journal."""
import json
import re
from contextvars import ContextVar


rejected_calls: ContextVar[list | None] = ContextVar('rejected_calls', default=None)
_SECRET = re.compile(r'api[_-]?key|authorization|password|secret|(?:access[_-]?)?token|bearer|credential', re.I)
_PRIVATE = re.compile(r'(?i)(?:[a-z]:[\\/]|\\\\|(?<!\w)/[^/\s]|\bsk-[\w-]{8,}|bearer\s+\S+)')


def sanitized(value):
    if isinstance(value, dict):
        return {sanitized(k): '[redacted]' if _SECRET.search(k) else sanitized(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [sanitized(v) for v in value]
    if isinstance(value, str) and _PRIVATE.search(value):
        return '[redacted]'
    return value


def arguments_json(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        return '[redacted]' if _SECRET.search(raw) or _PRIVATE.search(raw) else raw
    clean = sanitized(data)
    return raw if clean == data else json.dumps(clean, ensure_ascii=False)


def record_rejection(call, error):
    if (sink := rejected_calls.get()) is not None:
        sink.append(dict(tool=call.name, call_id=call.id, error=error.code,
                         arguments_json=arguments_json(call.arguments_json)))
