import { invoke } from '@tauri-apps/api/core';
import type { AutoStart, SkippedReference } from './auto-api.ts';

export type PreparationItem = { cube_id: string; display_name: string;
  status: 'pending' | 'processing' | 'ready' | 'no_candidates' | 'failed' | 'not_attempted'; action?: string;
  statistics?:import('./auto-api.ts').SearchStats; reused_contours?:boolean; cache_notice?:string;
  retry_single?: boolean; image_label_id?: string; candidate_count?: number; covered_count?: number; superpixel_count?: number; auto_job_ref?: string;
  error?: { code: string; detail: string } | null };
export type PreparationJob = { job_ref: string | null;
  scheme?:import('./scheme-api.ts').Scheme;
  mode?:'folder_spectral'|'expected'; binding_version?:string; folder_batch?:string|null; inner_dark?:boolean;
  reference_summary?: { count:number; skipped:SkippedReference[]; reason:string };
  status: 'empty' | 'queued' | 'running' | 'canceling' | 'canceled' | 'completed' | 'failed' | 'interrupted';
  method?: 'sam' | 'superpixels'; current_cube_id?: string | null; items: PreparationItem[];
  attempt_count?:number; dialogue_owned?:boolean; by_folder?:boolean;
  ready_count?: number; failed_count?: number; empty_count?: number; processed_count?: number; total?: number;
  detail?: { search_png?: string; phase: string; completed: number; total: number };
  error?: { code: string; detail: string } | null };
export type PreparationRequest =
  | { op: 'preparation_start'; id: string; body: { request_id: string; cube_ids: string[]; mode?:'folder_spectral'|'expected';
      folder_batch?:string; resegment_from?:string; single_object?:boolean; inner_dark?:boolean;
      scheme?:import('./scheme-api.ts').Scheme; method: 'sam' | 'superpixels'; sam?: AutoStart; auto_bands?: boolean } }
  | { op: 'preparation_read' | 'preparation_cancel'; id: string; body: { job_ref?: string } }
  | { op:'preparation_retry'; id:string; body:{ job_ref:string; target_id?:string } };
export function preparationClient(send: <T>(command: string, args: { request: PreparationRequest }) => Promise<T> = invoke) {
  const forward = (request: PreparationRequest) => send<PreparationJob>('annotations_forward', { request });
  return {
    start: (id: string, body: Extract<PreparationRequest, { op: 'preparation_start' }>['body']) => forward({ op: 'preparation_start', id, body }),
    read: (id: string) => forward({ op: 'preparation_read', id, body: {} }),
    cancel: (id: string, job_ref: string) => forward({ op: 'preparation_cancel', id, body: { job_ref } }),
    retryOne: (target_id:string, job_ref:string) => forward({op:'preparation_retry',id:target_id,body:{job_ref,target_id}}),
    retry: (id: string, job_ref: string) => forward({ op: 'preparation_retry', id, body: { job_ref } }),
  };
}
export const preparation = preparationClient();
export const preparationRunning = (job: PreparationJob | null) => !!job && ['queued', 'running', 'canceling'].includes(job.status);

// A ready row may contain only existing manual regions, with no new contours.
export function latestResult(job: PreparationJob, order?:string[]) {
  if (job.method !== 'sam') return;
  for (let i = job.items.length - 1; i >= 0; i--) {
    const row = job.items[i];
    if ((!order || order.includes(row.cube_id)) && row.status === 'ready' && row.auto_job_ref && row.candidate_count !== 0) return row;
  }
}

// Freeze the viewing order once, omitting retained results during retries.
// The worker can finish several images between two UI updates.
export function livePreparation(job: PreparationJob | null) {
  if (!job?.job_ref || job.method !== 'sam' || !preparationRunning(job)) return null;
  if (job.current_cube_id && !job.items.some(row => row.cube_id === job.current_cube_id)) return null;
  const order = job.items.filter(row => row.status === 'processing' || row.status === 'pending')
    .map(row => row.cube_id);
  return order.length ? { jobRef: job.job_ref, order, index: 0 } : null;
}

export type Playback = NonNullable<ReturnType<typeof livePreparation>>;
export function playbackFrame(job: PreparationJob | null, playback: Playback | null) {
  if (!job || !playback || job.job_ref !== playback.jobRef || job.method !== 'sam' ||
    (!preparationRunning(job) && job.status !== 'completed')) return null;
  const id = playback.order[playback.index];
  const item = job.items.find(row => row.cube_id === id);
  if (!item) return null;
  return { ...playback, item, detail: job.current_cube_id === id ? job.detail : undefined };
}
