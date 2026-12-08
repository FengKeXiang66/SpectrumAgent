export type Capability = { available: boolean; applicable: boolean | null; reasons: string[]; pending: string[] };
export type OperatorDescription = {
  op: string; version: number; implemented: boolean; adapter: string; implementation_version: string;
  identity: { canonical_id: string; adapter: string; implementation_version: string } | null;
  capabilities: Record<'execute' | 'plan' | 'save_full_result' | 'replay' | 'modeling', Capability>;
  publication: { recipe_editor: boolean; classification_editor: boolean; agent: boolean };
};

// An empty server list means closed, never fall back to an invented operator.
export function editorNames(rows: OperatorDescription[]): string[] {
  return [...new Set(rows.filter(row => row.implemented && row.capabilities.plan.available).map(row => row.op))];
}
