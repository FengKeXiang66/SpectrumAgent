import type { WorkflowActions, WorkflowObject } from './api';

// Only match the current server projection. Credentials stay on their original cards.
export function objectFor(view: WorkflowActions | null | undefined, domain: string, kind: string,
                          revision?: number, reference?: string) {
  const matches = view?.objects.filter(row => row.domain === domain && row.kind === kind
    && (revision === undefined || row.revision === revision)
    && (reference === undefined || row.reference === reference));
  return matches?.length === 1 ? matches[0] : undefined;
}

export function hint(row: WorkflowObject | undefined, name: string) {
  return row?.actions.find(item => item.action === name);
}

export function showInteraction(row: WorkflowObject | undefined, name: string) {
  const item = hint(row, name);
  if (!item) return false;
  if (name === 'confirm') return item.requires_confirmation && item.phase === 'awaiting_confirmation';
  return item.phase === 'available' || item.phase === 'domain_check' || item.phase === 'reviewable';
}

export function liveTask(row: WorkflowObject) {
  return row.kind === 'task' && ['registered','queued','running','cancel_requested'].includes(row.status ?? '');
}

export function canPrepareCsv(view?: WorkflowActions | null) {
  return !view || showInteraction(objectFor(view,'training','entry',undefined,'csv'),'prepare');
}
