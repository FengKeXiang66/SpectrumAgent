"""Strict IO-free envelopes. Absence is a missing key; null is a stored value."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_serializer, model_validator

from spectrumagent.contracts.schema_v2 import OperationIdentity


Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r'^[a-zA-Z0-9_.:-]+$')]
Revision = Annotated[int, Field(strict=True, ge=1)]


class Closed(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False,
                              hide_input_in_errors=True)


class Scope(Closed):
    project_id: Name
    session_id: Name
    draft_id: Name


class InputRef(Closed):
    reference_id: Name
    kind: Name
    content_sha256: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
    validity: Literal['bound', 'stale'] = 'bound'


class Parameter(Closed):
    value: JsonValue
    source: Literal['user', 'trusted_metadata', 'deterministic', 'user_accepted_default', 'model_suggestion']
    evidence: Annotated[str, Field(min_length=1, max_length=2000)]
    verification: Literal['accepted', 'verified_metadata', 'derived', 'proposed', 'stale']

    @model_validator(mode='after')
    def provenance(self):
        allowed = {'user': 'accepted', 'trusted_metadata': 'verified_metadata',
                   'deterministic': 'derived', 'user_accepted_default': 'accepted',
                   'model_suggestion': 'proposed'}
        if self.verification not in (allowed[self.source], 'stale'):
            raise ValueError('parameter source and verification disagree')
        return self


class Issue(Closed):
    field: str
    category: Literal['missing', 'ambiguous', 'invalid', 'conflict', 'stale', 'unconfirmed']
    message: str
    priority: int = 100


class Problem(Closed):
    category: Literal['missing', 'ambiguous', 'invalid', 'conflict', 'input_changed',
                      'resource', 'execution_failed', 'uncertain']
    code: Name
    detail: Annotated[str, Field(min_length=1, max_length=4000)]
    fields: list[Name] = Field(default_factory=list)
    task_ref: Name | None = None
    original_error: JsonValue = None

    @model_validator(mode='after')
    def reference(self):
        if self.category in ('execution_failed', 'uncertain') and self.task_ref is None:
            raise ValueError('original task reference required; never automatically resubmit')
        return self

    @property
    def recovery(self):
        return {'missing': 'ask', 'ambiguous': 'ask', 'invalid': 'correct_fields',
                'conflict': 'correct_fields', 'input_changed': 'revalidate_or_select',
                'resource': 'repair_resource', 'execution_failed': 'inspect_original_task',
                'uncertain': 'query_original_task'}[self.category]


def problem_from_error(error, *, category, fields=(), task_ref=None):
    """Business caller classifies explicitly; never turn every DataError into missing.

    Original structured codes/context survive. This helper neither retries nor queries.
    """
    from spectrumagent.data import DataError
    if isinstance(error, DataError):
        return Problem(category=category, code=error.code, detail=error.payload.detail,
                       fields=list(fields), task_ref=task_ref, original_error=error.as_dict())
    return Problem(category=category, code=type(error).__name__, detail=str(error) or type(error).__name__,
                   fields=list(fields), task_ref=task_ref,
                   original_error={'type':type(error).__name__, 'detail':str(error)})


class Change(Closed):
    field: Name
    action: Literal['set', 'clear', 'suggest']
    value: JsonValue = None

    @model_validator(mode='after')
    def presence(self):
        if self.action != 'clear' and 'value' not in self.model_fields_set:
            raise ValueError('set/suggest requires value, including explicit null')
        if self.action == 'clear' and 'value' in self.model_fields_set:
            raise ValueError('clear has no value')
        return self

    @model_serializer(mode='wrap')
    def serialize(self, handler):
        result = handler(self)
        if self.action == 'clear':
            result.pop('value', None)
        return result


class Patch(Closed):
    scope: Scope
    expected_revision: Revision
    changes: Annotated[list[Change], Field(min_length=1, max_length=64)]

    @model_validator(mode='after')
    def unique(self):
        if len({c.field for c in self.changes}) != len(self.changes):
            raise ValueError('one change per field')
        return self


class Proposal(Closed):
    changes: list[Change]
    utterance: Annotated[str, Field(min_length=1, max_length=8000)]
    verification: Literal['pending_user_review'] = 'pending_user_review'


class Draft(Closed):
    draft_schema: Literal['configuration-draft/1'] = 'configuration-draft/1'
    scope: Scope
    revision: Revision = 1
    provider_id: Name
    field_version: Revision
    operation: OperationIdentity
    inputs: list[InputRef]
    parameters: dict[Name, Parameter] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)
    proposal: Proposal | None = None
    problem: Problem | None = None
    status: Literal['needs_input', 'invalid', 'stale', 'pending_review', 'ready',
                    'resource_error', 'execution_failed', 'uncertain', 'cancelled'] = 'needs_input'
    data_verification: Literal['not_performed'] = 'not_performed'

    @model_validator(mode='after')
    def input_unique(self):
        if len({i.reference_id for i in self.inputs}) != len(self.inputs):
            raise ValueError('duplicate input reference')
        # JsonValue accepts arbitrary floating JSON values; forbid non-finite recursively.
        import json
        json.dumps(self.model_dump(mode='json'), allow_nan=False)
        return self
