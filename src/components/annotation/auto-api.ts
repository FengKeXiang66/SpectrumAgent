import { invoke } from '@tauri-apps/api/core';
import type { ReviewPreview, SamView } from './types.ts';

export type AutoModel = { id: string; name: string; score_definition: string;
  classes: { id: string; name: string; label_id: string | null }[] };
export type AutoCandidate = { candidate_ref: string; status: 'pending' | 'accepted' | 'rejected'; pixel_count: number;
  predicted_iou: number; recommendation: { label_id: string | null; reason: string; agreement?: number;
    valid_pixels?: number; valid_fraction?: number; score_definition?: string } };
export type AutoJob = { job_ref: string | null; status: 'empty' | 'queued' | 'running' | 'canceling' | 'canceled' | 'interrupted' | 'failed' | 'ready';
  candidates: AutoCandidate[]; covered_count?: number; phase?: string; completed?: number; total?: number; model?: { name: string } | null;
  error?: { code: string; detail: string } | null };
export type AutoStart = { revision: number; view: SamView; model_id: string | null; class_mapping: Record<string, string>;
  edge_trim_radius: number; points_per_side: 8 | 16; min_pixels: number };
export type AutoRequest =
  | { op: 'auto_models'; id: string }
  | { op: 'auto_start'; id: string; body: AutoStart }
  | { op: 'auto_read' | 'auto_cancel'; id: string; body: { job_ref?: string } }
  | { op: 'auto_pick'; id: string; body: { job_ref: string; point: [number, number] } }
  | { op: 'auto_preview'; id: string; body: { job_ref: string; candidate_ref?: string } }
  | { op: 'auto_review'; id: string; body: { job_ref: string; candidate_ref: string; revision: number;
      action: 'accept' | 'reject'; label_id?: string } };
export function autoClient(send: <T>(command: string, args: { request: AutoRequest }) => Promise<T> = invoke) {
  const forward = <T>(request: AutoRequest) => send<T>('annotations_forward', { request });
  return {
    models: (id: string) => forward<{ items: AutoModel[] }>({ op: 'auto_models', id }),
    start: (id: string, body: AutoStart) => forward<{ job_ref: string }>({ op: 'auto_start', id, body }),
    read: (id: string, job_ref?: string) => forward<AutoJob>({ op: 'auto_read', id, body: job_ref ? { job_ref } : {} }),
    cancel: (id: string, job_ref: string) => forward<AutoJob>({ op: 'auto_cancel', id, body: { job_ref } }),
    pick: (id: string, job_ref: string, point: [number, number]) => forward<{candidate_ref: string | null}>({op:'auto_pick',id,body:{job_ref,point}}),
    preview: (id: string, job_ref: string, candidate_ref?: string) => forward<ReviewPreview>({ op: 'auto_preview', id,
      body: { job_ref, ...(candidate_ref ? { candidate_ref } : {}) } }),
    review: (id: string, body: Extract<AutoRequest, { op: 'auto_review' }>['body']) => forward({ op: 'auto_review', id, body }),
  };
}
export const automatic = autoClient();
export const autoRunning = (job: AutoJob | null) => !!job && ['queued', 'running', 'canceling'].includes(job.status);

export function defaultClassMapping(model: AutoModel | undefined): Record<string, string> {
  return Object.fromEntries(model?.classes.filter(c => c.label_id).map(c => [c.id, c.label_id!]) ?? []);
}
