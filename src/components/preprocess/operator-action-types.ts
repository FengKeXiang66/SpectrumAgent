// Service DTOs for future consumers; importing these types grants no execution.
export type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };
export type OperationIdentity = { canonical_id: string; adapter: string; implementation_version: string };
export type TransformStep = {
  operation: OperationIdentity; params: Record<string, JsonValue>;
  fit_state: 'not_required' | 'unfitted' | 'frozen' | 'unknown';
  fitted_state_sha256: string | null; fitted_state_ref: string | null;
};
export type InputSnapshot = { resource_id: string; snapshot_id: string; data_fingerprint: string };
export type PlanVariant = { variant_id: string; baseline: boolean; recipe_version_id: string | null; steps: TransformStep[] };
type ActionBase = { card_id: string; idempotency_key: string; plan_id: string; plan_revision: number; inputs: InputSnapshot[] };
export type OperatorAction = ActionBase & (
  { kind: 'operator_add_to_plan'; steps: TransformStep[]; insert_at: number } |
  { kind: 'operator_execute_once'; variant: PlanVariant } |
  { kind: 'operator_compare_plans'; variants: PlanVariant[]; split_id: string | null; seed: number }
);
export type ActionCard = {
  kind: 'operator_action_card'; project_id: string; session_id: string; card_id: string;
  idempotency_key: string; intent_sha256: string; issued_at_ms: number; expires_at_ms: number;
};
export type IssuedAction = { card: ActionCard; action: OperatorAction };
export type ActionReceipt = {
  receipt_id: string; project_id: string; session_id: string; card_id: string;
  idempotency_key: string; intent_sha256: string; kind: OperatorAction['kind'];
  status: 'accepted' | 'running' | 'succeeded' | 'failed' | 'needs_reconciliation';
  task_id: string | null; plan_revision: number; evidence_directory: string;
  members: {
    member_id: string; variant_id: string; resource_id: string; recipe_version_id: string; confirmation_id: string;
    status: 'pending' | 'calling' | 'succeeded' | 'failed' | 'needs_reconciliation';
    operation_id: string | null; run_id: string | null;
    result: Record<string, JsonValue> | null; error: Record<string, JsonValue> | null;
  }[];
};
