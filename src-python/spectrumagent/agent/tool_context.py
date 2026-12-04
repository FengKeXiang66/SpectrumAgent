"""Request-local server identity, never an argument offered to the model."""
from contextvars import ContextVar

owner_session = ContextVar('tool_owner_session', default=None)
owner_turn = ContextVar('tool_owner_turn', default=None)
request_control = ContextVar('tool_request_control', default=None)
