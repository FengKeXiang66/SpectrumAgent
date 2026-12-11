import { invoke } from '@tauri-apps/api/core';
import type { AutoStart } from './auto-api.ts';

export type PreparationItem = { cube_id: string; display_name: string;
  status: 'pending' | 'processing' | 'ready' | 'no_candidates' | 'failed' | 'not_attempted'; action?: string;
  candidate_count?: number; covered_count?: number; superpixel_count?: number; auto_job_ref?: string;
  error?: { code: string; detail: string } | null };
export type PreparationJob = { job_ref: string | null;
  status: 'empty' | 'queued' | 'running' | 'canceling' | 'canceled' | 'completed' | 'failed' | 'interrupted';
  method?: 'sam' | 'superpixels'; current_cube_id?: string | null; items: PreparationItem[];
  ready_count?: number; failed_count?: number; empty_count?: number; processed_count?: number; total?: number;
  detail?: { phase: string; completed: number; total: number };
  error?: { code: string; detail: string } | null };
export type PreparationRequest =
  | { op: 'preparation_start'; id: string; body: { request_id: string; cube_ids: string[]; method: 'sam' | 'superpixels'; sam?: AutoStart } }
  | { op: 'preparation_read' | 'preparation_cancel' | 'preparation_retry'; id: string; body: { job_ref?: string } };
export function preparationClient(send: <T>(command: string, args: { request: PreparationRequest }) => Promise<T> = invoke) {
  const forward = (request: PreparationRequest) => send<PreparationJob>('annotations_forward', { request });
  return {
    start: (id: string, body: Extract<PreparationRequest, { op: 'preparation_start' }>['body']) => forward({ op: 'preparation_start', id, body }),
    read: (id: string) => forward({ op: 'preparation_read', id, body: {} }),
    cancel: (id: string, job_ref: string) => forward({ op: 'preparation_cancel', id, body: { job_ref } }),
    retry: (id: string, job_ref: string) => forward({ op: 'preparation_retry', id, body: { job_ref } }),
  };
}
export const preparation = preparationClient();
export const preparationRunning = (job: PreparationJob | null) => !!job && ['queued', 'running', 'canceling'].includes(job.status);
