import { invoke } from '@tauri-apps/api/core';
import type { EraseRun, ReviewPreview, SamView } from './types.ts';

export const riskNames = {normal:'轮廓正常',background:'疑似背景',unknown:'未知类别',conflict:'类别冲突',
  mixed:'混合区域',segmentation:'分割异常',miss:'可能漏检'} as const;
export type Risk = keyof typeof riskNames;
export type ReferenceRow = {
  key:string; cube_id:string; region_id:string; image:string; name:string; label_id:string;
  reference_eligible?:boolean; unregistered?:boolean; object_group?:string; batch_group?:string;
  origin:string; pixels:number; valid?:number; spread?:number; reason:string; reserved?:boolean; restrictions?:string[];
  object_id:string; batch:string; allowed:boolean; purpose:'reference'|'exclude'|'test'; revision:number;
};
export type StandardMeta = {
  instrument:string; conditions:string; source:string; version:string; unit:'nm'|'um'|'μm'|'µm';
  quantity:'unknown'|'reflectance'|'percent'|'dn'|'absorbance'; processing:'unknown'|'none'|'processed';
  sampling:'centers'|'dense';
};
export type StandardPlot = { axis:number[]; series:{name:string;values:number[]}[] };
export type StandardFile = { path:string; sha256:string; names:string[]; bands:number; plot:StandardPlot };
type Mapping = {mapping:(string|null)[]; metadata:StandardMeta};
export type StandardVersion = StandardFile & Mapping & {labels:Record<string,{name:string;code:string}>};
export type StandardState = { revision:string|null; active:StandardVersion|null; issue:string };
type StandardRequest = {revision?:string|null} & (
  {action:'current'|'revoke'} | {action:'inspect';path:string}
  | ({action:'preview'|'apply'; path:string; sha256:string;preview?:string} & Mapping)
);
type StandardSource = {id:string;sha256:string;metadata:StandardMeta;alignment:string;algorithm:string};
type StandardReport = { source:StandardSource; plot:StandardPlot; reason:string; counts:{name:string;objects:number}[];
  checks:{key:string; closest:string; label:string; angle:number; gap:number|null; passed:boolean}[] };
type ReferenceParams = {algorithm?:string; rule?:'nearest_angle'|'manual_angle'; grouping:'object'|'batch'; comparisons:number; max_angle:number|null; min_gap:number|null; reason:string};
export type SkippedReference = Pick<ReferenceRow,'key'|'image'|'region_id'|'name'|'pixels'|'reason'> & {valid:number; spread:number|null};
export type ReferencePlan = {external?:StandardReport;preview:string; examples:ReferenceRow[]; skipped?:SkippedReference[];
  qualification?:{refinement:string|null;examples:number;purification:boolean;comparisons:number};
  bands?:{indices:number[];total:number}; params:ReferenceParams};
export type TestDeclaration = Pick<ReferenceRow,'key'|'revision'|'image'|'region_id'|'object_id'|'batch'>;
export type QuickState = 'new'|'pending'|'retry'|'saved'|'draft'|'review'|'busy'|'protected'|'unavailable'|'source_unavailable';
export type ExpectationSummary = {name?:string;label_id?:string|null;status:string; batch_id:string|null};
export type RescanTarget = {saved?:boolean; token:string; label_id:string; folder_batch:string|null; density:number|null; cache_missing:boolean};
export type ReferenceCatalog = {rescans?:Record<string,RescanTarget>;expectations?:Record<string,ExpectationSummary>;expected_only?:boolean;folder_directories?:Record<string,string>;folder_skipped?:Record<string,string>;quick_status?:Record<string,QuickState>;folder_scope?:import('./types.ts').ImportTreeScope|null;remaining?:string[];history?:TestDeclaration[]; rows:ReferenceRow[]; skipped:{cube_id:string;image:string;reason:string}[]};
type ReferenceChange = Pick<ReferenceRow,'key'|'purpose'|'allowed'|'object_id'|'batch'|'revision'>;
export type ReferenceRequest = {action:'catalog'|'configure';remaining_only?:boolean;targets?:string[];changes?:ReferenceChange[];grouping?:'object'|'batch'}
  | {action:'preview'|'freeze';remaining_only?:boolean;cross_acquisition?:boolean;edge_mode?:'spectral'|'sam'|'purify';angle_limit?:number;standard_id?:string;selected:string[];targets:string[];grouping:'object'|'batch';preview?:string};
export type ReferenceMatch = {passed?:boolean; failure?:string; params:ReferenceParams; count:number; supported?:number; support_fraction?:number; spread?:number; gap?:number;
  nearest:{label_id:string;name:string;angle:number;object_id:string;image:string;region_id:string;batch:string}[]};
export type Curves = { median?:number[]; reference_id?:string; references?:{name:string;values:number[]}[]; candidate_ref:string; axis:number[]; unit:string; counts:number[];
  mean:number[] | null; surround:number[] | null };
export type PurificationSummary = {before:number; after:number; removed:number; skipped:string[]};
export type SearchStats = {partial_index?:boolean;purification?:PurificationSummary; density:number;raw:number;small:number;large:number;strip:number;
  duplicate:number;covered:number;overlap:number;at_limit:boolean;unprocessed:number;expanded?:boolean;background_removed?:number;
  outside_brush?:number;skipped_masks?:number;subject_missing?:boolean;subject?:{index:number;enclosed:boolean;checked_raw?:boolean;inner_dark?:boolean;index_mask?:boolean;bright_edge?:boolean}};
export type AutoCandidate = { focus_bounds?: [number, number, number, number]; draft_label_id?: string | null; candidate_ref: string; reviewed_label_id?: string; status: 'pending' | 'accepted' | 'rejected' | 'trim' | 'later' | 'non_target' | 'exclude' | 'split' | 'merged'; pixel_count: number;
  batch_allowed?:boolean; risk?:'normal'|'background'|'segmentation'|'miss'; stability_score?:number|null; foreground?:string; contour_quality?:string;
  segmentation_evidence?:{id:string;version:string;operator:string;indices:number[];threshold:number;automatic:boolean;retained:number};
  purification?:{algorithm:string; source:'interior'|'brush'|'samples'; before:number; after:number; original:number;
    removed:number; bands:number; trim_skip_reason?:string; restored?:boolean};
  area_fraction?:number; border_fraction?:number; parent_ref?:string; spectral_removed?:number;
  predicted_iou?:number|null; reason?:string };
export type AutoJob = { replace_saved?:boolean; image_label_id?:string; can_prefill?:boolean; reference_id?:string; reference_issue?:string; job_ref: string | null; status: 'empty' | 'queued' | 'running' | 'canceling' | 'canceled' | 'interrupted' | 'failed' | 'ready';
  mode?:'prefill'|'folder_spectral'|'expected'; folder_batch?:string|null; folder_issue?:string; single_object?:boolean; inner_dark?:boolean;
  scheme?:import('./scheme-api.ts').Scheme;
  region_legend?:{name:string;color:string;count:number}[];
  expand_limit?:number; has_review_edits?:boolean;
  needs_refresh?:string; statistics?:SearchStats; reused_contours?:boolean; cache_notice?:string;
  current_revision?: number; image_review?: { status: 'checked' | 'no_target'; revision: number }; saved_revision?: number;
  candidates: AutoCandidate[]; covered_count?: number; phase?: string; completed?: number; total?: number;
  error?: { code: string; detail: string } | null };
export type AutoStart = { reference_id?:string; revision:number; view:SamView; image_label_id?:string;
  edge_trim_radius: number; points_per_side: 8 | 16 | 24 | 48 | 64; min_pixels: number; resegment?:boolean };
export type AutoRequest =
  | { op:'auto_standards'; id:string; body:StandardRequest }
  | { op: 'auto_references'; id:string; body:ReferenceRequest }
  | { op: 'auto_start'; id: string; body: AutoStart }
  | { op: 'auto_read' | 'auto_cancel'; id: string; body: { job_ref?: string } }
  | { op: 'auto_pick'; id: string; body: { job_ref: string; point: [number, number] } }
  | { op: 'auto_preview'; id: string; body: { job_ref: string; candidate_ref?: string; mode?:'spectra'|'thumbnails'; candidates?:string[];
      axis?:'x'|'y'; position?:number; revision?:number } }
  | { op: 'auto_review'; id: string; body: { job_ref: string; candidate_ref: string; revision: number;
      action: ReviewAction; axis?:'x'|'y'; position?:number; reason?: string } }
  | { op: 'auto_decide'; id: string; body: { job_ref: string; revision: number; action: Decision; candidates?: string[] }
      | { job_ref:string; revision:number; action:'erase'; erase_key:string; erase_runs:EraseRun[] } };
export type Decision = 'adopt' | 'merge' | 'checked' | 'no_target' | 'discard' | 'expand_limit' | 'finalize';
export type ReviewAction = 'split' | 'accept' | 'reject' | 'trim' | 'later' | 'exclude' | 'non_target';
export const unresolved = (c: AutoCandidate) => ['pending', 'trim', 'later'].includes(c.status);
export function autoClient(send: <T>(command: string, args: { request: AutoRequest }) => Promise<T> = invoke) {
  const forward = <T>(request: AutoRequest) => send<T>('annotations_forward', { request });
  return {
    standards: <T extends StandardRequest>(id:string, body:T) =>
      forward<T extends {action:'inspect'} ? StandardFile : T extends {action:'preview'} ?
        StandardVersion & {preview:string} : StandardState>({op:'auto_standards',id,body}),
    references: <T extends ReferenceRequest>(id:string, body:T) =>
      forward<T extends {action:'catalog'|'configure'} ? ReferenceCatalog : ReferencePlan>({op:'auto_references',id,body}),
    start: (id: string, body: AutoStart) => forward<{ job_ref: string }>({ op: 'auto_start', id, body }),
    read: (id: string, job_ref?: string) => forward<AutoJob>({ op: 'auto_read', id, body: job_ref ? { job_ref } : {} }),
    cancel: (id: string, job_ref: string) => forward<AutoJob>({ op: 'auto_cancel', id, body: { job_ref } }),
    pick: (id: string, job_ref: string, point: [number, number]) => forward<{candidate_ref: string | null}>({op:'auto_pick',id,body:{job_ref,point}}),
    spectra: (id:string,job_ref:string,candidate_ref:string) => forward<Curves>({op:'auto_preview',id,
      body:{job_ref,candidate_ref,mode:'spectra'}}),
    thumbnails: (id:string,job_ref:string,candidates:string[]) => forward<{images:Record<string,string>}>({
      op:'auto_preview',id,body:{job_ref,candidates,mode:'thumbnails'}}),
    preview: (id: string, job_ref: string, candidate_ref?: string, guide?:{axis:'x'|'y';position:number;revision?:number}, candidates?:string[]) => forward<ReviewPreview & {images?:Record<string,string>}>({ op: 'auto_preview', id,
      body: { job_ref, ...guide, ...(candidate_ref ? { candidate_ref } : {}), ...(candidates?.length ? {candidates} : {}) } }),
    decide: (id: string, body: Extract<AutoRequest, { op: 'auto_decide' }>['body']) => forward({ op: 'auto_decide', id, body }),
    review: (id: string, body: Extract<AutoRequest, { op: 'auto_review' }>['body']) => forward({ op: 'auto_review', id, body }),
  };
}
export const automatic = autoClient();
export const autoRunning = (job: AutoJob | null) => !!job && ['queued', 'running', 'canceling'].includes(job.status);
