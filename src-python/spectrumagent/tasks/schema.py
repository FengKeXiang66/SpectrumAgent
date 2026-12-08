"""Transport bindings are separate from trusted caller and authorization policy."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

Name = Annotated[str, Field(min_length=1, max_length=256, pattern=r'^[A-Za-z0-9:._-]+$')]
Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False, frozen=True)


class Caller(Closed):
    """Construct only from authenticated server context, never from model arguments."""
    project_id: Name
    session_id: Name
    principal: Name
    channel: Name


class Request(Closed):
    draft_id: Name
    revision: Annotated[int, Field(ge=1)]
    execution_ref: Name  # Stable trusted user-intent reference; also the idempotency reference.


class Authorization(Closed):
    """Returned by the installed trusted policy after checking its original record."""
    execution_ref: Name
    intent_sha256: Digest
    caller: Caller
    source: Name
    evidence: Annotated[str, Field(min_length=1, max_length=4096)]


class InputEvidence(Closed):
    reference_id: Name
    kind: Name
    content_sha256: Digest
    size_bytes: Annotated[int, Field(ge=0)]
    verifier: Name
    evidence: Annotated[str, Field(min_length=1, max_length=4096)]


class Output(Closed):
    reference_id: Name
    kind: Name
    content_sha256: Digest
    size_bytes: Annotated[int, Field(ge=0)]
    parents: list[Name]  # Explicit even when empty; adapter checks actual lineage.


class Result(Closed):
    outputs: Annotated[list[Output], Field(min_length=1, max_length=256)]
    summary: dict[str, JsonValue]


class Resolution(Closed):
    state: Literal['succeeded', 'failed', 'unknown']
    evidence: Annotated[str, Field(min_length=1, max_length=4096)]
    result: Result | None = None
    failure: dict[str, JsonValue] | None = None

    @model_validator(mode='after')
    def consistency(self):
        if ((self.state == 'succeeded') != (self.result is not None) or
                (self.state == 'failed') != (self.failure is not None)):
            raise ValueError('Resolution needs exactly the evidence for its terminal state')
        return self
