import { invoke } from '@tauri-apps/api/core';
import type { EraseRun, ReviewPreview, SamView } from './types.ts';

export type AutoModel = { id: string; name: string; score_definition: string;
  classes: { id: string; name: string; label_id: string | null }[] };
export const riskNames = {normal:'正常推荐',background:'疑似背景',unknown:'未知类别',conflict:'类别冲突',
  mixed:'混合区域',segmentation:'分割异常',miss:'可能漏检'} as const;
export type Risk = keyof typeof riskNames;
export type ReferenceRow = {
  key:string; cube_id:string; region_id:string; image:string; name:string; label_id:string;
  material_eligible?:boolean; unregistered?:boolean; object_group?:string; batch_group?:string;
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
  qualification?:{refinement:string|null;examples:number;purification:boolean;material:boolean;material_reason:string;comparisons:number};
  bands?:{indices:number[];total:number}; params:ReferenceParams};
export type TestDeclaration = Pick<ReferenceRow,'key'|'revision'|'image'|'region_id'|'object_id'|'batch'>;
export type QuickState = 'new'|'pending'|'retry'|'saved'|'draft'|'review'|'busy'|'protected'|'unavailable'|'source_unavailable';
export type ExpectationSummary = {name?:string;label_id?:string|null;status:string; material:boolean; batch_id:string|null};
export type ReferenceCatalog = {expectations?:Record<string,ExpectationSummary>;expected_only?:boolean;folder_directories?:Record<string,string>;quick_status?:Record<string,QuickState>;folder_scope?:import('./types.ts').ImportTreeScope|null;remaining?:string[];history?:TestDeclaration[]; rows:ReferenceRow[]; skipped:{cube_id:string;image:string;reason:string}[]};
type ReferenceChange = Pick<ReferenceRow,'key'|'purpose'|'allowed'|'object_id'|'batch'|'revision'>;
export type ReferenceRequest = {action:'catalog'|'configure';remaining_only?:boolean;targets?:string[];changes?:ReferenceChange[];grouping?:'object'|'batch'}
  | {action:'preview'|'freeze';remaining_only?:boolean;cross_acquisition?:boolean;edge_mode?:'spectral'|'sam'|'purify';angle_limit?:number;standard_id?:string;selected:string[];targets:string[];grouping:'object'|'batch';preview?:string};
export type ReferenceMatch = {passed?:boolean; failure?:string; params:ReferenceParams; count:number; supported?:number; support_fraction?:number; spread?:number; gap?:number;
  nearest:{label_id:string;name:string;angle:number;object_id:string;image:string;region_id:string;batch:string}[]};
export type Curves = { median?:number[]; reference_id?:string; references?:{name:string;values:number[]}[]; candidate_ref:string; axis:number[]; unit:string; counts:number[];
  mean:number[] | null; surround:number[] | null };
export type PurificationSummary = {before:number; after:number; removed:number; skipped:string[]};
export type MaterialBlock = {source:'original'|'geometry'|'spectral'; bounds:[number,number,number,number];
  pixels:number; angle:number; gap:number; spread:number; support:number; mask?:number};
export type MaterialSpatial = {params:{version:string;[key:string]:number|string}; valid?:number; unknown?:number;
  min_area?:number; codes:string[]; incomplete:boolean; primary?:string; secondary?:string; display_primary?:string;
  classes:{label_id:string; name:string; code:number; pixels:number; fraction:number; largest:number; blocks:MaterialBlock[]}[]};
export type MaterialSummary = Record<'verified'|'conflict'|'unverified',number> & {
  primary_status?:MaterialCheck['status']|'mixed'|'reviewed'; mixed?:boolean; incomplete?:boolean;
  names?:string[]; labels?:string[]; codes?:string[]; regions?:number; resolved?:number; unresolved?:number;
  prefill_allowed?:boolean; batch_allowed?:boolean; fast_save_allowed?:boolean;
  removed?:boolean; review_required?:number; automatic_blocked?:boolean};
export type MaterialCheck = {
  policy:'off'|'check'|'independent'; batch_id:string|null; checked_hash:string; final_hash:string; reasons?:string[];
  spatial?:MaterialSpatial; review_required?:boolean; review_reason?:string; image_mixed?:boolean; incomplete?:boolean;
  geometric_pixels?:number; geometric_hash?:string; original_hash?:string; trim_radius?:number;
  proposed_hash?:string; proposed_pixels?:number;
  initial_risk?:Risk; initial_reason?:string;
  version:string; status:'verified'|'conflict'|'unverified'; reason_code:string; reason:string;
  expected_id:string|null; detected_id:string|null; detected_name?:string; reference_id:string|null;
  checked_pixels:number; final_pixels:number; prefill_allowed:boolean; batch_allowed:boolean;
};
export type SearchStats = {material?:MaterialSummary|null;partial_index?:boolean;purification?:PurificationSummary; density:number;raw:number;small:number;large:number;strip:number;
  duplicate:number;covered:number;overlap:number;at_limit:boolean;unprocessed:number;background_removed?:number;
  outside_brush?:number;skipped_masks?:number;subject_missing?:boolean;subject?:{index:number;enclosed:boolean;checked_raw?:boolean;inner_dark?:boolean;index_mask?:boolean;bright_edge?:boolean}};
export type FolderHint = {material_version?:string; directory:string; name:string; label_id:string|null; batch_id:string|null;
  reason:string; token?:string; conflict?:boolean; single_object?:boolean; spectral_warning?:string};
export type AutoCandidate = { choice?:string; material?:MaterialCheck; angle_skipped?:boolean; focus_bounds?: [number, number, number, number]; draft_label_id?: string | null; folder?:FolderHint; folder_decision?:FolderHint; candidate_ref: string; reviewed_label_id?: string; status: 'pending' | 'accepted' | 'rejected' | 'trim' | 'later' | 'non_target' | 'exclude' | 'split'; pixel_count: number;
  batch_allowed?:boolean; manual_resolved?:boolean; risk?:Risk; stability_score?:number|null; foreground?:string; contour_quality?:string;
  segmentation_evidence?:{id:string;version:string;operator:string;indices:number[];threshold:number;automatic:boolean;retained:number};
  purification?:{algorithm:string; source:'interior'|'brush'|'samples'; before:number; after:number; original:number;
    removed:number; bands:number; trim_skip_reason?:string; restored?:boolean};
  area_fraction?:number; border_fraction?:number; parent_ref?:string; spectral_removed?:number;
  predicted_iou?: number | null; recommendation: { standard?:StandardSource; project?:{label_id:string|null;reason:string;reference:ReferenceMatch}; reference?:ReferenceMatch; archive?:{label_id:string|null;reason:string;agreement?:number}; label_id: string | null; reason: string; agreement?: number;
    valid_pixels?: number; valid_fraction?: number; ranking?: {class_id:string; label_id:string; votes:number;score:number}[];
    score_gap?:number; outlier_fraction?:number; score_definition?: string } };
export type AutoJob = { standard?:StandardSource; reference_id?:string; reference_issue?:string; reference_skipped?:SkippedReference[]; folder?:FolderHint; job_ref: string | null; status: 'empty' | 'queued' | 'running' | 'canceling' | 'canceled' | 'interrupted' | 'failed' | 'ready';
  directory_suggestion?:string; mode?:'folder_spectral'|'expected'; folder_batch?:string|null; folder_check?:FolderHint; folder_issue?:string; single_object?:boolean; inner_dark?:boolean;
  scheme?:import('./scheme-api.ts').Scheme;
  region_legend?:{name:string;color:string;count:number}[];
  needs_refresh?:string; statistics?:SearchStats; reused_contours?:boolean; cache_notice?:string;
  current_revision?: number; image_review?: { status: 'checked' | 'no_target'; revision: number }; saved_revision?: number;
  candidates: AutoCandidate[]; covered_count?: number; phase?: string; completed?: number; total?: number; model?: { name: string } | null;
  error?: { code: string; detail: string } | null };
export type AutoStart = { reference_id?:string;  revision: number; view: SamView; model_id: string | null; class_mapping: Record<string, string>;
  edge_trim_radius: number; points_per_side: 8 | 16; min_pixels: number; resegment?:boolean };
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
  | { op: 'auto_decide'; id: string; body: { job_ref: string; revision: number; action: Decision; reference_id?:string; folder_batch?:string; candidates?: string[] }
      | { job_ref:string; revision:number; action:'erase'; erase_key:string; erase_runs:EraseRun[] } };
export type Decision = 'adopt' | 'checked' | 'no_target' | 'discard';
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
    preview: (id: string, job_ref: string, candidate_ref?: string, guide?:{axis:'x'|'y';position:number;revision?:number}) => forward<ReviewPreview>({ op: 'auto_preview', id,
      body: { job_ref, ...guide, ...(candidate_ref ? { candidate_ref } : {}) } }),
    decide: (id: string, body: Extract<AutoRequest, { op: 'auto_decide' }>['body']) => forward({ op: 'auto_decide', id, body }),
    review: (id: string, body: Extract<AutoRequest, { op: 'auto_review' }>['body']) => forward({ op: 'auto_review', id, body }),
  };
}
export const automatic = autoClient();
export const autoRunning = (job: AutoJob | null) => !!job && ['queued', 'running', 'canceling'].includes(job.status);

export function defaultClassMapping(model: AutoModel | undefined): Record<string, string> {
  return Object.fromEntries(model?.classes.filter(c => c.label_id).map(c => [c.id, c.label_id!]) ?? []);
}
