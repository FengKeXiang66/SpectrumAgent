"""Issuance proposals contain no trusted card, clock, scope or dispatch fields."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from spectrumagent.contracts.schema_v2 import (Identifier, Index, TransformStep,
    PlanVariant, UiActionV2, ActionCard)


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class ActionImageInput(Closed):
    cube_id: Identifier
    annotation_version_id: Identifier


class Proposal(Closed):
    plan_id: Identifier
    plan_revision: Index
    inputs: Annotated[list[ActionImageInput], Field(min_length=1, max_length=32)]


class AddProposal(Proposal):
    kind: Literal['operator_add_to_plan']
    steps: Annotated[list[TransformStep], Field(min_length=1, max_length=30)]
    insert_at: Index


class ExecuteProposal(Proposal):
    kind: Literal['operator_execute_once']
    variant: PlanVariant


class CompareProposal(Proposal):
    kind: Literal['operator_compare_plans']
    variants: Annotated[list[PlanVariant], Field(min_length=2, max_length=8)]
    split_id: Identifier | None
    seed: Index


CardProposal = Annotated[AddProposal | ExecuteProposal | CompareProposal, Field(discriminator='kind')]
PROPOSAL = TypeAdapter(CardProposal)
ACTION = TypeAdapter(UiActionV2)


class IssuedAction(Closed):
    card: ActionCard
    action: UiActionV2


class MemberReceipt(Closed):
    member_id: str
    variant_id: str
    resource_id: str
    recipe_version_id: str
    confirmation_id: str
    status: Literal['pending','calling','succeeded','failed','needs_reconciliation']
    operation_id: str | None
    run_id: str | None
    result: dict | None
    error: dict | None


class ActionReceipt(Closed):
    receipt_id: str
    project_id: str
    session_id: str
    card_id: str
    idempotency_key: str
    intent_sha256: str
    kind: str
    status: Literal['accepted','running','succeeded','failed','needs_reconciliation']
    task_id: str | None
    plan_revision: int
    evidence_directory: str
    members: list[MemberReceipt]
