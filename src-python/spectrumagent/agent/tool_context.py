"""Request-local server identity, never an argument offered to the model."""
from contextvars import ContextVar
from dataclasses import dataclass

# Set and reset around one synchronous dispatch. Never persist a caller on a session.
dispatch = ContextVar('tool_dispatch', default=None)

@dataclass(frozen=True)
class DraftBinding:
    # None means creation was admitted. Absence of the binding is a direct call.
    reuse_id: str | None


draft_binding = ContextVar('recipe_draft_binding', default=None)
experiment_inputs = ContextVar('experiment_inputs', default=None)
preprocess_review = ContextVar('preprocess_review', default=None)
owner_session = ContextVar('tool_owner_session', default=None)
owner_turn = ContextVar('tool_owner_turn', default=None)
request_control = ContextVar('tool_request_control', default=None)
selection_store = ContextVar('tool_selection_store', default=None)
band_request = ContextVar('band_request', default=None)
annotation_request = ContextVar('annotation_request', default=None)
observation_request = ContextVar('observation_request', default=None)
