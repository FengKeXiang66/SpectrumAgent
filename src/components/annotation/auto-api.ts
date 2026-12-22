import { invoke } from '@tauri-apps/api/core';
import type { ReviewPreview, SamView } from './types.ts';

export type AutoModel = { id: string; name: string; score_definition: string;
  classes: { id: string; name: string; label_id: string | null }[] };
export const riskNames = {normal:'正常推荐',background:'疑似背景',unknown:'未知类别',conflict:'类别冲突',
  mixed:'混合区域',segmentation:'分割异常',miss:'可能漏检'} as const;
export type Risk = keyof typeof riskNames;
export type ReferenceRow = {
  key:string; cube_id:string; region_id:string; image:string; name:string; label_id:string;
  unregistered?:boolean; object_group?:string; batch_group?:string;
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
  bands?:{indices:number[];total:number}; params:ReferenceParams};
export type TestDeclaration = Pick<ReferenceRow,'key'|'revision'|'image'|'region_id'|'object_id'|'batch'>;
export type QuickState = 'new'|'pending'|'retry'|'saved'|'draft'|'review'|'busy'|'protected'|'unavailable';
export type ReferenceCatalog = {folder_directories?:Record<string,string>;quick_status?:Record<string,QuickState>;folder_scope?:import('./types.ts').ImportTreeScope|null;remaining?:string[];history?:TestDeclaration[]; rows:ReferenceRow[]; skipped:{cube_id:string;image:string;reason:string}[]};
type ReferenceChange = Pick<ReferenceRow,'key'|'purpose'|'allowed'|'object_id'|'batch'|'revision'>;
export type ReferenceRequest = {action:'catalog'|'configure';remaining_only?:boolean;targets?:string[];changes?:ReferenceChange[];grouping?:'object'|'batch'}
  | {action:'preview'|'freeze';remaining_only?:boolean;cross_acquisition?:boolean;edge_mode?:'spectral'|'sam';angle_limit?:number;standard_id?:string;selected:string[];targets:string[];grouping:'object'|'batch';preview?:string};
export type ReferenceMatch = {params:ReferenceParams; count:number; supported?:number; support_fraction?:number; spread?:number; gap?:number;
  nearest:{label_id:string;name:string;angle:number;object_id:string;image:string;region_id:string;batch:string}[]};
export type Curves = { median?:number[]; reference_id?:string; references?:{name:string;values:number[]}[]; candidate_ref:string; axis:number[]; unit:string; counts:number[];
  mean:number[] | null; surround:number[] | null };
export type SearchStats = {density:number;raw:number;small:number;large:number;strip:number;
  duplicate:number;covered:number;overlap:number;at_limit:boolean;unprocessed:number;background_removed?:number;expanded?:boolean;
  skipped_masks?:number;subject_missing?:boolean;subject?:{index:number;enclosed:boolean;inner_dark?:boolean;index_mask?:boolean;bright_edge?:boolean}};
export type FolderHint = {directory:string; name:string; label_id:string; batch_id:string;
  reason:string; token?:string; conflict?:boolean; single_object?:boolean; spectral_warning?:string};
export type AutoCandidate = { angle_skipped?:boolean; focus_bounds?: [number, number, number, number]; draft_label_id?: string | null; folder?:FolderHint; folder_decision?:FolderHint; candidate_ref: string; reviewed_label_id?: string; status: 'pending' | 'accepted' | 'rejected' | 'trim' | 'later' | 'non_target' | 'exclude' | 'split'; pixel_count: number;
  batch_allowed?:boolean; risk?:Risk; stability_score?:number|null; foreground?:string; contour_quality?:string;
  segmentation_evidence?:{id:string;version:string;operator:string;indices:number[];threshold:number;automatic:boolean;retained:number};
  area_fraction?:number; border_fraction?:number; parent_ref?:string; spectral_removed?:number;
  predicted_iou?: number | null; recommendation: { standard?:StandardSource; project?:{label_id:string|null;reason:string;reference:ReferenceMatch}; reference?:ReferenceMatch; archive?:{label_id:string|null;reason:string;agreement?:number}; label_id: string | null; reason: string; agreement?: number;
    valid_pixels?: number; valid_fraction?: number; ranking?: {class_id:string; label_id:string; votes:number;score:number}[];
    score_gap?:number; outlier_fraction?:number; score_definition?: string } };
export type AutoJob = { standard?:StandardSource; reference_id?:string; reference_issue?:string; reference_skipped?:SkippedReference[]; folder?:FolderHint; job_ref: string | null; status: 'empty' | 'queued' | 'running' | 'canceling' | 'canceled' | 'interrupted' | 'failed' | 'ready';
  mode?:'folder_spectral'; folder_batch?:string; folder_check?:FolderHint; folder_issue?:string; single_object?:boolean; inner_dark?:boolean;
  scheme?:import('./scheme-api.ts').Scheme;
  region_legend?:{name:string;color:string;count:number}[];
  needs_refresh?:string; statistics?:SearchStats; reused_contours?:boolean; cache_notice?:string;
  expand_limit?:number; has_review_edits?:boolean;
  current_revision?: number; image_review?: { status: 'checked' | 'no_target'; revision: number }; saved_revision?: number;
  candidates: AutoCandidate[]; covered_count?: number; phase?: string; completed?: number; total?: number; model?: { name: string } | null;
  error?: { code: string; detail: string } | null };
export type AutoStart = { reference_id?:string;  revision: number; view: SamView; model_id: string | null; class_mapping: Record<string, string>;
  edge_trim_radius: number; points_per_side: 8 | 16 | 24; min_pixels: number; resegment?:boolean };
export type AutoRequest =
  | { op:'auto_standards'; id:string; body:StandardRequest }
  | { op: 'auto_references'; id:string; body:ReferenceRequest }
  | { op: 'auto_models'; id: string }
  | { op: 'auto_start'; id: string; body: AutoStart }
  | { op: 'auto_read' | 'auto_cancel'; id: string; body: { job_ref?: string } }
  | { op: 'auto_pick'; id: string; body: { job_ref: string; point: [number, number] } }
  | { op: 'auto_preview'; id: string; body: { job_ref: string; candidate_ref?: string; mode?:'spectra'|'thumbnails'; candidates?:string[];
      axis?:'x'|'y'; position?:number; revision?:number } }
  | { op: 'auto_review'; id: string; body: { job_ref: string; candidate_ref: string; revision: number;
      action: ReviewAction; reference_id?:string; choice?:'manual'|'recommendation'|'folder'; folder_token?:string; axis?:'x'|'y'; position?:number; label_id?: string; reason?: string } }
  | { op: 'auto_decide'; id: string; body: { job_ref: string; revision: number; action: Decision; reference_id?:string; folder_batch?:string; candidates?: string[] } };
export type Decision = 'adopt' | 'checked' | 'no_target' | 'discard' | 'expand_limit';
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
    models: (id: string) => forward<{ items: AutoModel[] }>({ op: 'auto_models', id }),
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

export function defaultClassMapping(model: AutoModel | undefined): Record<string, string> {
  return Object.fromEntries(model?.classes.filter(c => c.label_id).map(c => [c.id, c.label_id!]) ?? []);
}
