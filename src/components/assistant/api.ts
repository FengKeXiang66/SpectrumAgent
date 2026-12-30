import { Channel, invoke } from '@tauri-apps/api/core';
import type { AgentEvent, PlanDecision, PreviewEvent } from './sse.ts';

export type StudyStatus = {study_id:string;cancel_requested?:boolean;status:'queued'|'running'|'succeeded'|'failed'|'cancelled'|'interrupted';
  phase:string;fold_stage?:'preprocessing'|'fitting';started_at?:number;finished_at?:number|null;candidate?:number;total?:number;component?:number|null;model_label?:string;fold?:number;folds?:number;
  file_index?:number;file_total?:number;rows_done?:number;rows_total?:number;error?:string};
export type StudyCandidate = {id:number;name:string;n_components?:number|null;preprocessing:{op:string;[key:string]:unknown}[];
  model_kind?:'plsr'|'svr'|'rfr'|'plsda'|'lda'|'svm'|'rf'|'cnn1d';model_label?:string;model_complexity?:number[];
  model_params?:Record<string,number|boolean|string|null>;
  evaluation_target?:'sample'|'pixel';pixel_rank?:number;sample_rank?:number;rank_change?:number|null;
  pixel_oof_f1?:number;pixel_oof_accuracy?:number;pixel_fold_f1?:number;pixel_fold_f1_sd?:number;
  fold_f1_mean?:number;fold_f1_sd?:number;error_code?:string;
  sample_oof?:import('./sample-evaluation-form').SampleRole & {defined:boolean;missing_classes:number[]};
  sample_folds?:(import('./sample-evaluation-form').SampleRole & {fold:number;defined:boolean;missing_classes:number[]})[];
  cv_precision?:number;cv_precision_sd?:number;cv_recall?:number;cv_recall_sd?:number;
  pixel_oof_precision?:number;pixel_oof_recall?:number;
  cv_rmse?:number;cv_rmse_sd?:number;cv_r2?:number;cv_mae?:number;cv_rpd?:number;train_rmse?:number;
  cv_f1?:number;cv_f1_sd?:number;cv_accuracy?:number;cv_accuracy_sd?:number;train_f1?:number;train_accuracy?:number;error?:string};
export type StudyResult = {goal?:string;task_type?:'classification'|'regression';study_id:string;best:number|null;recommended?:number|null;one_se_threshold?:number|null;folds:number;
  evaluation_target?:'sample'|'pixel';scoring?:string;protocol?:string;recommendation_rule?:string;ranking_status?:string;
  sample_evaluation?:{mode:string;minimum_valid:number}|null;pixel_ranking?:number[];
  classes?:Record<string,string>;
  grouping:string;group_count:number|null;samples:number;evaluation_unit:string;candidates:StudyCandidate[];
  component_upper?:number|null;component_upper_reached?:boolean};
export type ForegroundProbe = {revision?:number;probe_id?:string;sample:string;rows:number;width?:number;suggestion:Record<string,unknown>;png_base64?:string;
  brightness_preview?:{columns:number;height:number;f64le:string};
  brightness_quantiles?:{p02:number;p05:number;p25:number;p50:number;p95:number;p995:number};
  note:string;estimated_left?:number;estimated_right?:number;sample_retained?:number;current:boolean};

export type ExperimentTask = {task_type?:string;task_id:string;session_id:string;status:'queued'|'running'|'succeeded'|'failed'|'cancelled'|'interrupted';
  phase:string|null;completed_phases:string[];elapsed_seconds:number;cancel_requested:boolean;
  experiment_id:string|null;error:string|null;failed_phase:string|null;train_accuracy:number|null;test_accuracy:number|null;
  subprogress?:{role:'train'|'test';file_index:number;file_total:number;rows_done:number;rows_total:number|null}|null};
export type ExperimentScore = {r2?:number;rmse?:number;mae?:number;bias?:number;rpd?:number|null;n:number;correct:number;accuracy:number;macro_precision:number;macro_recall:number;macro_f1:number;
  kappa?:number|null;weighted_f1?:number|null;balanced_accuracy?:number|null;evaluation_unit:string;purpose:string;
  confusion:number[][];confusion_labels:number[];macro_labels:number[];confusion_unclassified?:number[];unclassified?:number;
  per_class:{label:number;name:string;support:number;precision:number|null;recall:number|null;f1:number|null}[]};
export type ImageErrors = {role:'train'|'test';evaluation_unit:string;purpose:string;n:number;correct:number;
  rows:{index:number;number:number|null;name:string;label:number;n:number;correct:number;wrong:number;
    destinations:{label:number;count:number}[]}[]};
export type ExperimentResult = {image_error_roles?:('train'|'test')[];model_holdout_available?:boolean;reserved_image_count?:number;task_type?:'classification'|'regression';experiment_id:string;name:string;classes:Record<string,string>;processed_axis:'component'|'wavelength_nm';
  processed_wavelengths_nm?:number[];
  wavelength_importance?:{method:string;band_count:number;above_one_count?:number|null;
    top_wavelengths:{rank:number;wavelength_nm:number;vip?:number;score?:number}[];selected_wavelengths_nm?:number[]}|null;
  has_importance_plot?:boolean;
  sample_evaluation?:import('./sample-evaluation-form').SampleView;
  training_sampling?:{max_per_class:number;sampling_seed:number;class_counts:Record<string,{eligible:number;selected:number}>}|null;
  split_checks:{status:string;conflicts?:string[];duplicate_test_spectra?:number|null;physical_sample_independence?:string};
  split_check_text:string;split_warning?:string|null;
  metrics:{train:ExperimentScore;test?:ExperimentScore};score_definition:string;
  model:{csv_partition?:{evaluation_scope?:string;train_groups?:number;test_groups?:number;
    train_source_table_id?:string;independent_test_source_table_id?:string;development_regression_source_table_id?:string};goal?:string;spectrum_label?:string;model_id:string;experiment_id:string;stage:string;sha256:string;wavelengths_nm:number[];preprocessing:{op:string;[key:string]:unknown}[];
    parameters:Record<string,number|boolean|string|null>;input_stage:string;neighborhood:number;evaluation_unit:string;region_sampling?:string}};
export type ArchivedExperiment = {evaluation_scope?:string;goal?:string;score_summary?:string;test_r2?:number;test_rmse?:number;task_type?:'classification'|'regression';experiment_id:string;name:string;status:string;created_at:string;model_id:string|null;
  train_accuracy?:number|null;test_accuracy?:number|null;evaluation_unit?:string;test_usage?:string;phase?:string|null;error?:string|null};
export type PairingSection = 'pairs' | 'unused' | 'issues';
export type PairingRole = '训练' | '测试';
export type PairingRow = {index:number;role:PairingRole;hdr:string;annotation:string;labels:string[];regions:number};
export type PairingPage = {status:'ready';preview_id:string;items:(PairingRow|{index:number;text:string})[];
  total:number;labels:string[];counts:Record<PairingSection,number>}
  | {status:'stale'|'empty';preview_id:string|null};
export type PairingQuery = {preview_id?:string;section:PairingSection;offset:number;limit:number;
  search?:string;role?:PairingRole;label?:string};

export type ExperimentHistory = {items:ArchivedExperiment[];total:number;offset:number;limit:number;selected_experiment_id:string|null};
export type ExperimentComparison = {task_type?:'classification'|'regression';first:string;second:string;comparable:boolean;checks:Record<string,boolean>;
  metrics:{train:ExperimentScore;test?:ExperimentScore}[];note:string};
export type InferenceStatus = {run_id:string;model_id:string;status:'queued'|'running'|'succeeded'|'failed'|'cancelled'|'interrupted';
  kind:'npz'|'envi'|'csv'|null;phase:string;checked_files?:number;completed_files:number;total_files:number;completed_rows:number;total_rows:number;elapsed_seconds:number;
  error:string|null;can_cancel:boolean;cancel_requested:boolean};
export type InferenceResult = {metrics?:ExperimentScore;target_name?:string;target_unit?:string;artifacts?:Record<string,unknown>;distribution?:Record<string,number>;task_type?:'classification'|'regression';run_id:string;model_id:string;model_sha256:string;kind:'npz'|'envi'|'csv';classes:Record<string,string>;colors:Record<string,string>;
  excluded_files?:{file:string;reason:string}[];
  background_colors?:{brightness:string;other:string}|null;
  evaluation_unit:string;note:string;training_unit_note?:string;foreground?:{mode:string;[key:string]:unknown}|null;region?:{mode:string;[key:string]:unknown}|null;
  files:{file_index:number;name:string;row_counts?:{spectrum_rows:number;distinct_sample_ids?:number;source_count?:number;batch_count?:number;region_count?:number;matched_truth_rows:number};relative_path?:string;classified:number;excluded:number;total:number;counts:Record<string,number>;
    shape?:number[];edges?:{left:number;right:number};region?:{mode:string;row_start:number;row_end:number;col_start:number;col_end:number;full_shape:number[];shape:number[];training_overlap_pixels?:number};exclusion_counts?:Record<string,number>;preview_wavelengths_nm?:number[]}[]};

export type BandCanvas = {
  strokes?: {generation:string; runs:import('../annotation/types').SampleRun[]};
  revision: number; display_index?: number; configuration?: string;
  selection?: import('../annotation/types').BandParameters; label_id?: string; unfinished: boolean;
};
type BandChannel = { index:number; original:number; valid_position:number; wavelength:number|null; unit:string|null;
    requested?:number; requested_unit?:string; delta_nm?:number; tolerance_nm?:number };
type BandDistribution = {valid:number;low:number;high:number;median:number;p05:number;p95:number;otsu:number};
export type BandLetter = 'A'|'B'|'C';
type BandCounts = {
  target:number; background:number; hits:number; missed:number; false_hits:number; retention:number; false_rate:number;
};
type LocalEvidence = {
  score:number; contrast:number; neighbors:number; suggested:number;
  preference:'balanced'|'target'|'background'|'gentle_background'; raw:BandCounts; selected:BandCounts;
};
export type BandApplied = {
  evidence?:'L0'|'L1';
  stage:'applied'; band_group:string; letter:BandLetter; cube_id:string; image:string; label:string;
  label_id:string; added:number; before:number; revision:number; saved_version:number|null;
};
type BandOutcome = {
  threshold_mode?:'otsu'|'manual'|'strokes'|'adjacent'; local?:LocalEvidence; shared?:BandCounts;
  hits_delta?:number; false_delta?:number; threshold_delta?:number; changed_fraction?:number; small_delta?:number;
  selection:BandTrialView['selection'];
  letter: 'A'|'B'|'C'; error?: never;
  channel:BandChannel; distribution:BandDistribution;
  low:number; high:number; source:string; threshold:number; valid:number; pixels:number; coverage:number; common_coverage?:number;
  candidates:number; components:number; kept:number; overlap:number; available:number|null;
  area_min?:number; area_median?:number; area_max?:number; small:number; missed:boolean; unmatched_picks:boolean;
  small_added_at?:[number,number]; small_lost_at?:[number,number];
  added?:number; lost?:number; small_lost_pixels?:number; small_added_pixels?:number;
};
export type BandRow = BandOutcome | {
  letter:'A'|'B'|'C'; error:string; source?:string;
  channel?:BandChannel; distribution?:Partial<BandDistribution>;
};
export type BandTrialView = {
  evidence?:'L0'|'L1'; inherited_channel?:BandLetter;
  drawn_target?:number; drawn_background?:number; common_target?:number; common_background?:number;
  image:string; label:string|null; current:boolean; blocked:string; selected:BandLetter|null;
  parent?:BandLetter; changes?:string[]; apply_refs?:Partial<Record<BandLetter,string>>;
  common:number; width:number; height:number; expires_in:number; small_limit:number;
  selection:{polarity:'bright'|'dark';fill:boolean;min_area:number;picks:number};
  known:boolean; notes:string[]; reading:string; rows:BandRow[]; images: Record<string,string>;
};
export type WorkspaceContext = { canvas_detached?: boolean; band_canvas?: BandCanvas; cube_id?: string; gesture_ref?: string; candidate_ref?: string; view_ref?: string; annotation_method?: 'sam' | 'superpixels' };
// Local validated batch models only; AgentRequest/MessageBody wire stays unchanged.
export type BatchMember = { cubeId: string; displayName: string; status: 'ready' | 'failed' | 'conflict' | 'not_attempted';
  action: 'generated' | 'reused' | 'restored' | 'retained' | 'none'; superpixelCount: number | null; errorCode: string | null; detail: string | null };
export type BatchResult = { status: 'need_version' | 'need_scope' | 'blocked' | 'ready' | 'partial' | 'failed'; datasetVersionId: string | null;
  batchRef: string | null; retryOf: string | null; authorizationId?:string; memberCount: number; requestedCount: number; readyCount: number;
  failedCount: number; conflictCount: number; notAttemptedCount: number; autoOpen: boolean; openCubeId: string | null;
  members: BatchMember[]; readyMembers: BatchMember[]; detail: string | null; elapsedMs: number;
  admission?: { code: string; constraint: string; actual: number | string | null; limit: number | string | null; checkedAt: string } | null };
export type BatchScope = { result: BatchResult; epoch: number; generation: number; targetCubeIds?: string[]; onDemand?: boolean; authorizationId?:string };
export type AnnotationTask = { task_id: string; task_status: 'queued'|'running'|'completed'|'canceled'|'failed'; phase: 'verifying'|'preparing';
  result_status: 'all_ready'|'partial'|'failed'|null; snapshot_version: number; total: number;
  counts: Record<'pending'|'processing'|'ready'|'failed'|'conflict'|'not_attempted',number>;
  cancel_requested: boolean; cancelable: boolean; current_cube_id: string|null; owner_boot_id: string; session_id: string;
  error: string|null; items?: {cube_id:string;display_name:string;status:BatchMember['status']|'pending'|'processing';action:BatchMember['action'];superpixel_count:number|null;error_code:string|null;detail:string|null}[];
  authorization_id?:string;
  next_after?: number|null };
export type TaskCard = {taskId:string;sessionId:string;generation:number;requestId?:string|null;targetCubeIds?:string[];onDemand?:boolean;authorizationId?:string};
export type TaskAccepted = {status:'accepted';task_id:string;task_status:AnnotationTask['task_status'];member_count:number;flow_id?:string};
export type BatchCard = { result: BatchResult | null; stepStatus: string; epoch: number; generation: number; key: string; sessionId?: string; requestId?: string };
import type { UiAction } from './ui-actions';
export type { UiAction } from './ui-actions';
export type MessageBody = ({ recover_request_id: string } | { ui_action: UiAction; workspace?: WorkspaceContext } | { content: string; sampling_cubes?:string[]; sampling_stamp?:string; references?:import('./object-refs').MessagePin[]; workspace?: WorkspaceContext;operator_prompt?:import('./operator-prompt-types').PromptReference } | { check_id: string; decision: 'approve' | 'reject' } | ({ plan_id: string } & PlanDecision)) & { request_id?: string };
export type DataProfilePlotName = 'mean_curves.png' | 'band_separability.png' | 'processed_mean_curves.png' | 'processed_band_separability.png';
export type DataProfileImageName = DataProfilePlotName | `annotation_${string}.png`;
export type DataProfileAnnotationClass = {name:string;color:string;pixels:number;regions:number|null};
export type DataProfileAnnotationPreview = {
  file:`annotation_${string}.png`;title:string;shape:number[];preview_shape?:number[];
  preview_wavelengths_nm?:number[]|null;total_annotated_pixels:number;total_regions:number|null;
  held_out_regions?:number;classes:DataProfileAnnotationClass[];note?:string;
};
export type DataProfileMetric = 'sam_deg' | 'cosine' | 'euclidean';
export type DataProfileDistance = {
  explanation: string; note: string | null;
  within: {name:string; n:number; mean:number; std:number; median:number}[];
  between: number[][];
  separability: (number|null)[][];
  closest: {first:string; second:string; ratio:number} | null;
};
export type DataProfile = {
  analysis?:{
    status:'review'|'explore';kind:'regression'|'classification';revision:number;
    group_count:number|null;group_counts:Record<string,number>;labels?:Record<string,string>;findings:string;plan:string;cautions:string[];
    pca?:{share:[number,number];points:[number,number,string][];count:number}|null;
  };
  ai_advice?:string;
  source_table_id?:string;
  target_distribution?:{n:number;mean?:number;std?:number;min?:number;median?:number;max?:number;missing:number;nonfinite:number};
  preprocessing_comparison?:DataProfileComparison|null;
  profile_id:string;
  source_kind:'project_csv'|'workspace_annotations'|'active_draft';
  source_name:string; source_note:string; notice:string;
  total_count:number; valid_count:number; feature_count:number;
  wavelength_range_nm:[number,number]|null; equidistant:boolean|null; sg_ready:boolean; sg_note?:string;
  sampled:boolean; cap_per_class:number; seed:number; imbalanced:boolean; imbalance_ratio:number|null;
  classes:{name:string;count:number;fraction:number;valid_count:number;selected_count:number}[];
  quality:{nan_rows:number;inf_rows:number;zero_variance_rows:number;all_zero_rows:number;small_norm_rows:number};
  distances:Partial<Record<DataProfileMetric,DataProfileDistance>>; distance_note:string|null;
  top_bands:{band:number;position:number;score:number}[];
  high_score_ranges:{first_band:number;last_band:number;start:number;stop:number}[];
  band_note:string|null; plots:DataProfilePlotName[];
  annotation_previews?:DataProfileAnnotationPreview[];
  annotation_preview_note?:string|null;
  annotation_previews_omitted?:number;
};
export type DataProfileComparisonPair = {
  first:string; second:string; before_distance:number|null; after_distance:number|null;
  before_ratio:number|null; after_ratio:number|null; delta_ratio:number|null; relative_change:number|null;
};
export type DataProfileComparisonMetric = {
  before_closest:DataProfileDistance['closest']; after_closest:DataProfileDistance['closest'];
  mean_separability_before:number|null; mean_separability_after:number|null; delta_mean_separability:number|null;
  pairs:DataProfileComparisonPair[];
};
export type DataProfileComparison = {available:false; pipeline_label:string; reason:string} | {
  available:true; pipeline_label:string; training_only_note:string; output_feature_count:number;
  output_axis_kind:'component'|'wavelength'; output_wavelength_range_nm:[number,number]|null;
  metrics:Record<DataProfileMetric,DataProfileComparisonMetric>;
  processed:Pick<DataProfile,'distances'|'distance_note'|'top_bands'|'high_score_ranges'|'band_note'|'quality'>;
};
import type { GoalState, Instruction } from './goal-state';
export type ObjectQuery = {project_id:string;search?:string;offset?:number;browse?:boolean;bring?:string;group?:string;vote?:string;region?:number};
export type SessionObject = {alias:string;id:string;prefix:string;version:string;kind:string;name:string;origin:string;
  source:string;status:string;time:string;revision?:number;parent?:string;frozen?:boolean;fingerprint?:string};
export type ObjectPage = {session_id:string;project_id:string;items:SessionObject[];total:number;offset:number};
export type AgentRequest = {op:'session_objects';id:string;body:ObjectQuery} | {op:'instructions';id:string} | ({op:'interrupt';id:string}&Instruction) | {op:'list_projects'} | {op:'create_project';name:string;output_root?:string} | {op:'select_project';project_id:string}
  | {op:'operator_prompts';id:string;action:'options'|'preview'|'get'|'verify';prompt_id?:string;cube_id?:string;body?:unknown}
  | {op:'local_exchange';id:string;body:{request_id:string;user_input:string;answer:string;view_kind?:'settings';failed?:boolean}}
  | {op:'project_deletion_preview';project_id:string} | {op:'delete_project';project_id:string;confirm_name:string;confirmation_token:string}
  | {op:'project_migration_preview'} | ({ op: 'create_session' } & CreateSessionInput)
  | {op:'preprocessing_editor';id:string;kind:'classification'|'recipe';cube_id?:string}
  | {op:'regression_plan';id:string}
  | {op:'study';id:string;study_id:string;action:'get'|'result'|'cancel'}
  | {op:'foreground_probe';id:string}
  | {op:'inference_history';id:string;model_id:string}
  | {op:'inference_task';id:string;model_id:string;run_id:string;action:'get'|'cancel'|'result'|'focus'}
  | {op:'inference_plot';id:string;model_id:string;run_id:string;file_index:number;kind?:'prediction'|'input'}
  | {op:'inference_export';id:string;model_id:string;run_id:string;destination:string}
  | {op:'region_vote';id:string;model_id:string;run_id:string;file_index:number;expected?:string}
  | {op:'region_vote_export';id:string;model_id:string;run_id:string;file_index:number;expected:string;destination:string}
  | {op:'prepare_inference_report';id:string;model_id:string;run_id:string}
  | {op:'experiment_history';id:string;offset?:number;limit?:number}
  | ({op:'pairing_view';id:string} & PairingQuery)
  | {op:'pairing_file';id:string;preview_id:string;index:number;kind:'hdr'|'annotation'}
  | {op:'select_experiment';id:string;experiment_id:string}
  | {op:'compare_experiments';id:string;first_id:string;second_id:string}
  | {op:'band_validation';id:string;reference:string;number:number;workspace?:WorkspaceContext;review?:import('./BandValidationCard').ValidationReview}
  | {op:'band_trial';id:string;group:string;workspace:WorkspaceContext}
  | {op:'foreground_layer';id:string;group:string;number:number;plan:string;reference:string;layer:string}
  | {op:'sam_trial';id:string;group:string;workspace?:WorkspaceContext}
  | {op:'preprocess_trial';id:string;group:string;workspace?:WorkspaceContext;nm?:[number,number];view_step?:number}
  | {op:'spatial_preview';id:string;preview_id:string;number:number}
  | {op:'data_profile';id:string;profile_id:string}
  | {op:'data_profile_plot';id:string;profile_id:string;name:DataProfileImageName}
  | {op:'data_profile_export';id:string;profile_id:string;destination:string}
  | {op:'archived_experiment_result';id:string;experiment_id:string}
  | {op:'experiment_image_errors';id:string;experiment_id:string;role:'train'|'test';project:boolean}
  | {op:'archived_experiment_plot';id:string;experiment_id:string;name:string}
  | {op:'archived_experiment_export';id:string;experiment_id:string;kind:'report'|'bundle';destination:string}
  | {op:'cancel_request'|'get_request';id:string;request_id:string}
  | {op:'experiment_task';id:string;task_id:string;action:'get'|'cancel'}
  | {op:'experiment_result';id:string;task_id:string}
  | {op:'experiment_plot';id:string;task_id:string;name:string}
  | {op:'experiment_export';id:string;task_id:string;kind:'report'|'bundle';destination:string}
  | {op:'start_annotation';id:string;request_id:string;cube_ids:string[];mode:'per_image'|'all'}
  | {op:'annotation_task';id:string;task_id:string;action:'get'|'items'|'cancel'|'retry'|'prepare'|'focus'|'blur';after?:number;limit?:number;version?:number;request_id?:string;mode?:'failed'|'remaining';authorization_id?:string}
  | { op: 'check_batch_prepare'; id: string; dataset_version_id?: string }
  | { op: 'get_session'; id: string }
  | { op: 'activate_session'; id: string }
  | { op: 'automatic_progress'; id: string }
  | { op: 'list_sessions'; query: { kind: 'global'; limit: number; cursor?: string } }
  | { op: 'archive_session'; id: string }
  | { op: 'get_history'; id: string; before?: number; after?: number; limit?: number }
  | { op: 'select_cube'; id: string; cube_id: string | null } | { op: 'get_steps'; id: string } | { op: 'get_runtime' } | { op: 'send_message'; id: string; body: MessageBody };
export type Scope = { kind: 'global' };
export type Project = {id:string;name:string;dataset_count?:number;table_count?:number;session_count?:number};
export type ProjectList = {projects:Project[];current_project_id:string|null};
export type ProjectDeletionPreview = Project & {dataset_count:number;session_count:number;label_count:number;recipe_count:number;experiment_count:number;table_run_count?:number;confirmation_token:string};
export type CreateSessionInput = { scope?: Scope; request_id?: string; project_id?:string };
export type Availability = { available_members: number | null; total_members: number; availability_checked_at: string | null;
  availability_status: 'available' | 'partial' | 'unavailable' | 'unknown' };
export type WorkflowTarget = {
  domain:string; kind:'task'|'draft'|'entry'|'approval'|'archive'|'step';
  reference:string|null; revision:number|null; label:string;
};
export type WorkflowHint = {
  action:string; phase:'available'|'reviewable'|'needs_input'|'domain_check'|'choose'|'blocked'|'awaiting_confirmation'|'eligible_for_claim';
  reason:string; note:string; missing:string[]; unchecked:string[]; requires_confirmation:boolean; recovery:string[];
};
export type WorkflowObject = WorkflowTarget & {status:string|null; note:string; primary:string; actions:WorkflowHint[]};
export type WorkflowActions = {objects:WorkflowObject[]; choices:WorkflowTarget[]; selection?:WorkflowHint|null};
export type WorkflowState = {
  sampling?:'review'|'running'|'succeeded'|'failed'|null;
  stage: 'sampling_review'|'sampling_running'|'empty'|'data_intake'|'csv_review'|'csv_imported'|'training_draft_incomplete'|'training_draft_ready'|
    'training_running'|'study_preview'|'study_running'|'study_completed'|'experiment_archived'|
    'inference_draft_incomplete'|'inference_draft_ready'|'inference_running'|'inference_completed';
  active_confirmation: {kind:'study'|'experiment'|'inference'; revision:number; review_token:string} | null;
  training_draft: {task_type?:'classification'|'regression';active:boolean;revision:number;ready:boolean;awaiting_edit?:boolean;review_token?:string|null;has_preprocessing:boolean;needs_test:boolean;
    input_kind:string|null;run_status:string;experiment_id:string|null;task_id:string|null} | null;
  study: {study_id:string;status:string;preview_pending:boolean;candidate_count:number|null;exploratory?:boolean} | null;
  inference: {active:boolean;revision:number;ready:boolean;review_token?:string|null;run_status:string;run_id:string|null;envi?:boolean;cancel_requested?:boolean} | null;
  csv_import: {pending:boolean;ready:boolean;source_ref:string;table_id:string|null;operation_ref:string|null;review_token:string|null} | null;
  data_intake: {intake_id:string;stage:string;imported_count:number;ready_count:number;paired_count:number;missing_labels:string[]} | null;
  latest_experiment_id: string | null;
};
export type AutomaticProgress = {
  images?:{id:string;name:string;ref:string}[];
  review_saved?:number;
  saved_images?:{id:string;name:string;ref:string}[];
  missing_images?:{id:string;name:string;ref:string}[];
  job_ref:string; control_ref:string; scheme:string; description:string; operation:'start'|'retry'|'verify'|'resegment';
  status:'queued'|'running'|'canceling'|'completed'|'failed'|'canceled'|'interrupted';
  total:number; attempt:number; done:number; ready:number; empty:number; failed:number; pending:number;
  protected:number; untouched:number; canceled:number; phase:string; errors:Record<string,number>; updated:string;
  reused?:number; computed?:number;
};
export type AnnotationCard = {
  mapping_intake_id?:string;
  guide?:'scope'|'method'; chat_method?:'screen'|'sam'|'interior';
  trim?:number; minimum?:number; single?:boolean;
  workbench?:{id:string;name:string}[];
  kind:'labels'|'catalog'|'rounds'|'permission'|'freeze'|'reuse'|'mapping'|'automatic';
  operation?:AutomaticProgress['operation']; independent?:boolean; blocked?:boolean; declared?:boolean; remaining_ms?:number;
  total:number; title?:string; note?:string; lines?:string[]; issues?:string[]; classes?:string[];
  review_ref?:string; view_ref?:string; samples?:string[]; rounds?:string[]; renew?:string[]; page?:number; more?:boolean; cube_id?:string; usable?:number;
};
export type AnnotationBrief = {
  stage:string; imported:number; saved:number; remaining:number; label_count:number; labels:string[];
  mapping_record:boolean; reference_authorized:boolean; round_selected:boolean;
  selected:number|null; browsed:number|null; expired:boolean;
  pending:string|null; card:string|null; last_confirmed:string|null;
  task:Pick<AutomaticProgress,'status'|'operation'|'total'|'done'|'failed'|'empty'>|null;
};
export type SessionDetail = Availability & { workflow_state?: WorkflowState; project_id?:string; project_name?:string; id: string; title: string; created_at: string; updated_at: string; boot_id: string;
  workflow_actions?: WorkflowActions|null;
  regression_rebuild?: {source:string;revision:number;status:'draft'|'assembled'};
  annotation_brief?:AnnotationBrief|null;
  annotation_card?:AnnotationCard; automatic_task?:AutomaticProgress|null; mapping_paused?:boolean; current_intake?:import('./DataIntakeCard').DataIntake;
  annotation_target_request?:string|null;
  annotation_flow?: {task_id:string;request_id?:string;cube_ids:string[];mode:'per_image'|'all';authorization_id:string};
  scope: { kind: 'global'; dataset_version_id: null; member_count: number };
  selected_cube_id: string | null; canvas_focus?: WorkspaceContext; selected_ordinal?: number | null; effective_tool_count: number; history_watermark: number;
  pending: ((Extract<AgentEvent, { event: 'human_check' }>['data'] & {kind: 'human_check'}) |
    (Extract<AgentEvent, {event: 'plan'}>['data'] & {kind: 'plan'})) | null;
  request: { request_id: string; status: 'running' | 'completed' | 'failed' | 'interrupted'; events_complete: number; boot_id: string; created_at?: string } | null };
export type SessionSummary = Pick<SessionDetail, 'id' | 'title' | 'created_at' | 'updated_at' | 'request' | 'history_watermark'>
  & { pending: boolean };
export type SessionListPage = { sessions: SessionSummary[]; next_cursor: string | null };
export type HistoryEvent = { seq: number; created_at?: string; request_id: string | null; kind: Exclude<AgentEvent,PreviewEvent>['event'] | 'user' | 'decision';
  payload: Record<string, unknown>; origin: string };
export type HistoryPage = { session_id: string; events: HistoryEvent[]; watermark: number; has_more: boolean; next_before: number | null; next_after: number | null };
export type Session = { id: string; project_id?: string; title: string; skill_version_id: string; created_at: string;
  skill_name: string; skill_version_no: number; runtime: RuntimeInfo };
export type RuntimeInfo = { skill_name: string | null; skill_version_id: string | null; skill_version_no: number | null;
  assistant_transport?:{protocol:number;progress:boolean;cancel:boolean;context:string;reply_delta?:boolean;annotation_actions?:number};
  desktop_transport?:{protocol:number;stream:boolean;reply_delta?:boolean;annotation_actions?:number};
  tool_catalogue_version: number; tool_count: number; sessions_by_skill: Record<string, number>;
  sessions_upgraded?: number };
export type Steps = { session_id: string; steps: { seq: number; tool: string; status: string; arguments_json: string;
  result_digest: string | null; result_summary: string; latency_ms: number; created_at: string }[] };
export type EventBatch = { events: AgentEvent[] };
export type RequestState = {session_id:string;request_id:string;status:'running'|'completed'|'failed'|'interrupted';cancel_requested:boolean;phase:string;boot_id:string};
export type StreamFrame = AgentEvent | {event:'stream_end';data:null};
export type InvokeAgent = <T>(command: string, args: { request: AgentRequest; onEvent?: Channel<StreamFrame>; replyDelta?:boolean }) => Promise<T>;

export const requests = {
  checkBatchPrepare: (id: string, datasetVersionId?: string): AgentRequest => ({ op: 'check_batch_prepare', id,
    ...(datasetVersionId !== undefined ? { dataset_version_id: datasetVersionId } : {}) }),
  createSession: (body: CreateSessionInput = {}): AgentRequest => ({ op: 'create_session',
    ...(body.scope ? { scope: { kind: 'global' as const } } : {}),
    ...(body.request_id ? { request_id: body.request_id } : {}),
    ...(body.project_id ? {project_id:body.project_id} : {}) }),
  getSession: (id: string): AgentRequest => ({ op: 'get_session', id }),
  getHistory: (id: string, page: {before?: number; after?: number; limit?: number} = {}): AgentRequest => ({op: 'get_history', id,
    ...(page.before !== undefined ? {before: page.before} : {}), ...(page.after !== undefined ? {after: page.after} : {}),
    ...(page.limit !== undefined ? {limit: page.limit} : {})}),
  selectCube: (id: string, cube_id: string | null): AgentRequest => ({op: 'select_cube', id, cube_id}),
  sendMessage: (id: string, body: MessageBody): AgentRequest => ({ op: 'send_message', id,
    body: { ...(body.request_id ? {request_id: body.request_id} : {}), ...('recover_request_id' in body ? {recover_request_id:body.recover_request_id} : 'ui_action' in body ? { ui_action: body.ui_action, ...(body.workspace ? {workspace:workspaceContext(body.workspace)} : {}) } : 'content' in body ? { content: body.content, ...(body.sampling_stamp?{sampling_stamp:body.sampling_stamp}:{}), ...(body.sampling_cubes?{sampling_cubes:body.sampling_cubes}:{}), ...(body.references?{references:body.references}:{}), ...(body.operator_prompt?{operator_prompt:body.operator_prompt}:{}), ...(body.workspace ? { workspace: workspaceContext(body.workspace) } : {}) } : 'check_id' in body ? { check_id: body.check_id, decision: body.decision }
      : body.action === 'approve' ? { plan_id: body.plan_id, action: 'approve' }
        : body.action === 'reject' ? { plan_id: body.plan_id, action: 'reject', reason: body.reason }
          : { plan_id: body.plan_id, action: body.action, step_ref: body.step_ref, reason: body.reason }) } }),
  getSteps: (id: string): AgentRequest => ({ op: 'get_steps', id }),
  getRuntime: (): AgentRequest => ({ op: 'get_runtime' }),
};

// The local service extracts band_canvas before generic workspace binding or model projection.
export function workspaceContext(value: WorkspaceContext): WorkspaceContext {
  return { ...(typeof value.cube_id === 'string' && value.cube_id ? { cube_id: value.cube_id } : {}),
    ...(typeof value.gesture_ref === 'string' && value.gesture_ref ? { gesture_ref: value.gesture_ref } : {}),
    ...(typeof value.candidate_ref === 'string' && value.candidate_ref ? { candidate_ref: value.candidate_ref } : {}),
    ...(typeof value.view_ref === 'string' && value.view_ref ? { view_ref: value.view_ref } : {}),
    ...(value.band_canvas ? { band_canvas: value.band_canvas } : {canvas_detached:true}),
    ...(value.annotation_method ? { annotation_method: value.annotation_method } : {}) };
}

export function agentClient(send: InvokeAgent = invoke) {
  const forward = <T>(request: AgentRequest) => send<T>('agent_forward', { request });
  const listSessions = (page: {limit?:number;cursor?:string} = {}) => forward<SessionListPage>({
    op:'list_sessions', query:{kind:'global', limit:page.limit??20, ...(page.cursor?{cursor:page.cursor}:{})},
  });
  return {
    operatorPromptOptions:(id:string,cube_id?:string)=>forward<import('./operator-prompt-types').PromptOptions>({op:'operator_prompts',id,action:'options',...(cube_id?{cube_id}:{})}),
    operatorPromptPreview:(id:string,body:import('./operator-prompt-types').PromptPreview)=>forward<import('./operator-prompt-types').PromptRecord>({op:'operator_prompts',id,action:'preview',body}),
    operatorPromptVerify:(id:string,prompt_id:string,text:string)=>forward<import('./operator-prompt-types').PromptRecord>({op:'operator_prompts',id,action:'verify',prompt_id,body:{text}}),
    operatorPromptGet:(id:string,prompt_id:string)=>forward<import('./operator-prompt-types').PromptRecord>({op:'operator_prompts',id,action:'get',prompt_id}),
    preprocessingEditor: (id:string,kind:'classification'|'recipe',cube_id?:string) => forward<import('./preprocessing-form').EditorState>({op:'preprocessing_editor',id,kind,...(cube_id?{cube_id}:{})}),
    regressionPlan: (id:string) => forward<import('./regression-plan-form').RegressionPlanView>({op:'regression_plan',id}),
    study:(id:string,study_id:string,action:'get'|'cancel'='get')=>forward<StudyStatus>({op:'study',id,study_id,action}),
    studyResult:(id:string,study_id:string)=>forward<StudyResult>({op:'study',id,study_id,action:'result'}),
    foregroundProbe:(id:string)=>forward<ForegroundProbe>({op:'foreground_probe',id}),
    inferenceHistory:(id:string,model_id:string)=>forward<{items:InferenceStatus[]}>({op:'inference_history',id,model_id}),
    inferenceStatus:(id:string,model_id:string,run_id:string)=>forward<InferenceStatus>({op:'inference_task',id,model_id,run_id,action:'get'}),
    focusInference:(id:string,model_id:string,run_id:string)=>forward<InferenceStatus>({op:'inference_task',id,model_id,run_id,action:'focus'}),
    cancelInference:(id:string,model_id:string,run_id:string)=>forward<InferenceStatus>({op:'inference_task',id,model_id,run_id,action:'cancel'}),
    inferenceResult:(id:string,model_id:string,run_id:string)=>forward<InferenceResult>({op:'inference_task',id,model_id,run_id,action:'result'}),
    inferencePlot:(id:string,model_id:string,run_id:string,file_index:number,kind:'prediction'|'input'='prediction')=>forward<{png_base64:string}>({op:'inference_plot',id,model_id,run_id,file_index,kind}),
    prepareInferenceReport:(id:string,model_id:string,run_id:string)=>forward<{ready:boolean}>({op:'prepare_inference_report',id,model_id,run_id}),
    inferenceExport:(id:string,model_id:string,run_id:string,destination:string)=>forward<{saved:boolean;bytes:number}>({op:'inference_export',id,model_id,run_id,destination}),
    regionVote:(id:string,model_id:string,run_id:string,file_index:number,expected?:string)=>
      forward<import('./RegionVote').Vote>({op:'region_vote',id,model_id,run_id,file_index,expected}),
    exportVote:(id:string,model_id:string,run_id:string,file_index:number,expected:string,destination:string)=>
      forward<{saved:boolean;bytes:number}>({op:'region_vote_export',id,model_id,run_id,file_index,expected,destination}),
    pairingView:(id:string,query:PairingQuery)=>forward<PairingPage>({op:'pairing_view',id,...query}),
    pairingFile:(id:string,preview_id:string,index:number,kind:'hdr'|'annotation')=>
      forward<{name:string;text:string}>({op:'pairing_file',id,preview_id,index,kind}),
    experimentHistory:(id:string,offset=0)=>forward<ExperimentHistory>({op:'experiment_history',id,offset,limit:20}),
    selectExperiment:(id:string,experiment_id:string)=>forward<{archived_experiment_id:string;status:string}>({op:'select_experiment',id,experiment_id}),
    compareExperiments:(id:string,first_id:string,second_id:string)=>forward<ExperimentComparison>({op:'compare_experiments',id,first_id,second_id}),
    bandValidation:(id:string, reference:string, workspace:WorkspaceContext, number=0, review?:import('./BandValidationCard').ValidationReview) =>
      forward<import('./BandValidationCard').ValidationView>({op:'band_validation',id,reference,number,review,workspace:workspace.cube_id?workspaceContext(workspace):undefined}),
    preprocessTrial:(id:string,group:string,workspace:WorkspaceContext,nm?:[number,number],view_step?:number) =>
      forward<import('./SpectrumCurves').TrialView>({op:'preprocess_trial',id,group,nm,view_step,
        workspace:workspace.cube_id ? {cube_id:workspace.cube_id,
          canvas_detached:!workspace.band_canvas || !!workspace.canvas_detached,
          band_canvas:workspace.band_canvas && {revision:workspace.band_canvas.revision,
            unfinished:workspace.band_canvas.unfinished}} : undefined}),
    foregroundLayer:(id:string,group:string,number:number,plan:string,reference:string,layer:string)=>
      forward<{png_base64:string;width:number;height:number;expires_in:number}>(
        {op:'foreground_layer',id,group,number,plan,reference,layer}),
    samTrial:(id:string,group:string,workspace:WorkspaceContext) =>
      forward<import('./SamTrialCard').SamTrialView>({op:'sam_trial',id,group,
        workspace:workspace.cube_id ? {cube_id:workspace.cube_id,canvas_detached:!workspace.band_canvas || !!workspace.canvas_detached} : undefined}),
    bandTrial:(id:string,group:string,workspace:WorkspaceContext) =>
      forward<BandTrialView | BandApplied>({op:'band_trial',id,group,workspace:workspaceContext(workspace)}),
    spatialPreview:(id:string,preview_id:string,number:number)=>forward<{
      cube_id:string;width:number;height:number;low:number;high:number;mask:string;regions:number[][];
    }>({op:'spatial_preview',id,preview_id,number}),
    dataProfile:(id:string,profile_id:string)=>forward<DataProfile>({op:'data_profile',id,profile_id}),
    dataProfilePlot:(id:string,profile_id:string,name:DataProfileImageName)=>
      forward<{name:DataProfileImageName;png_base64:string}>({op:'data_profile_plot',id,profile_id,name}),
    dataProfileExport:(id:string,profile_id:string,destination:string)=>
      forward<{saved:boolean;bytes:number}>({op:'data_profile_export',id,profile_id,destination}),
    experimentImageErrors:(id:string,experiment_id:string,role:'train'|'test',project:boolean)=>
      forward<ImageErrors>({op:'experiment_image_errors',id,experiment_id,role,project}),
    archivedExperimentResult:(id:string,experiment_id:string)=>forward<ExperimentResult>({op:'archived_experiment_result',id,experiment_id}),
    archivedExperimentPlot:(id:string,experiment_id:string,name:string)=>forward<{name:string;png_base64:string}>({op:'archived_experiment_plot',id,experiment_id,name}),
    archivedExperimentExport:(id:string,experiment_id:string,kind:'report'|'bundle',destination:string)=>forward<{saved:boolean;bytes:number}>({op:'archived_experiment_export',id,experiment_id,kind,destination}),
    experimentResult:(id:string,task_id:string)=>forward<ExperimentResult>({op:'experiment_result',id,task_id}),
    experimentPlot:(id:string,task_id:string,name:string)=>forward<{name:string;png_base64:string}>({op:'experiment_plot',id,task_id,name}),
    experimentExport:(id:string,task_id:string,kind:'report'|'bundle',destination:string)=>forward<{saved:boolean;bytes:number}>({op:'experiment_export',id,task_id,kind,destination}),
    experimentTask: (id:string,taskId:string,action:'get'|'cancel'='get') => forward<ExperimentTask>({op:'experiment_task',id,task_id:taskId,action}),
    startAnnotation: (id:string, cubeIds:string[], mode:'per_image'|'all', requestId:string) => forward<TaskAccepted>({op:'start_annotation',id,request_id:requestId,cube_ids:[...cubeIds],mode}),
    annotationTask: (id:string, taskId:string, action:'get'|'cancel' = 'get') => forward<AnnotationTask>({op:'annotation_task',id,task_id:taskId,action}),
    taskItems: (id:string, taskId:string, after:number, version:number) => forward<AnnotationTask>({op:'annotation_task',id,task_id:taskId,action:'items',after,limit:100,version}),
    retryTask: (id:string, taskId:string, mode:'failed'|'remaining', requestId:string) => forward<TaskAccepted>({op:'annotation_task',id,task_id:taskId,action:'retry',mode,request_id:requestId}),
    prepareCube: (id:string,cubeId:string,requestId:string,authorizationId?:string)=>forward<TaskAccepted>({op:'annotation_task',id,task_id:cubeId,action:'prepare',request_id:requestId,...(authorizationId?{authorization_id:authorizationId}:{})}),
    focusCanvas:(id:string,cubeId:string,focused:boolean)=>forward<{cube_id:string;focused:boolean}>({op:'annotation_task',id,task_id:cubeId,action:focused?'focus':'blur'}),
    checkBatchPrepare: async (id: string, version?: string) => parseBatchAssessment(
      await forward<unknown>(requests.checkBatchPrepare(id, version)), id, version),
    listProjects: () => forward<ProjectList>({op:'list_projects'}),
    createProject: (name:string,output_root?:string) => forward<Project>({op:'create_project',name,output_root}),
    recordLocalExchange: (id:string,body:{request_id:string;user_input:string;answer:string;view_kind?:'settings';failed?:boolean}) => forward<HistoryPage>({op:'local_exchange',id,body}),
    selectProject: (project_id:string) => forward<{current_project_id:string}>({op:'select_project',project_id}),
    projectDeletionPreview: (project_id:string) => forward<ProjectDeletionPreview>({op:'project_deletion_preview',project_id}),
    deleteProject: (project_id:string,confirm_name:string,confirmation_token:string) => forward<{project_id:string;deleted:boolean;permanent?:boolean;current_project_id:string|null}>({op:'delete_project',project_id,confirm_name,confirmation_token}),
    createSession: (body: CreateSessionInput = {}) => forward<Session>(requests.createSession(body)),
    getSession: (id: string) => forward<SessionDetail>(requests.getSession(id)),
    automaticProgress: (id:string) => forward<{automatic_task:AutomaticProgress|null}>({op:'automatic_progress',id}),
    activateSession: (id: string) => forward<{session_id:string}>({op:'activate_session',id}),
    listSessions,
    latestSession: async () => (await listSessions({limit:1})).sessions[0]?.id ?? null,
    archiveSession: (id:string) => forward<{session_id:string; archived:boolean}>({op:'archive_session',id}),
    getHistory: (id: string, page: {before?: number; after?: number; limit?: number} = {}) => forward<HistoryPage>(requests.getHistory(id, page)),
    selectCube: (id: string, cube: string | null) => forward<SessionDetail>(requests.selectCube(id, cube)),
    sendMessage: async (id: string, body: MessageBody, onEvent?: (event:AgentEvent)=>void, shouldProceed?:()=>boolean) => {
      if (!onEvent) return forward<EventBatch>(requests.sendMessage(id, body));
      let runtime:RuntimeInfo;
      try { runtime=await forward<RuntimeInfo>(requests.getRuntime()); }
      catch {throw {error:'ASSISTANT_RUNTIME_UNAVAILABLE',pre_execution:true};}
      if(runtime.assistant_transport?.protocol!==1||!runtime.assistant_transport.progress||!runtime.assistant_transport.cancel
        ||runtime.desktop_transport?.protocol!==1||!runtime.desktop_transport.stream){
        throw {error:'ASSISTANT_RUNTIME_MISMATCH',pre_execution:true};
      }
      const action='ui_action' in body ? body.ui_action : undefined;
      const requiresUpdatedBridge = action && (action.kind==='intake_preview_folders' ||
        action.kind==='intake_preview_auto' || (action.kind==='annotation_card' && action.operation==='trim'));
      if(requiresUpdatedBridge && (runtime.desktop_transport.annotation_actions!==2 ||
          runtime.assistant_transport.annotation_actions!==2)){
        throw {error:'ASSISTANT_RUNTIME_MISMATCH',pre_execution:true};
      }
      if(shouldProceed&&!shouldProceed())throw {error:'REQUEST_NOT_SENT',pre_execution:true};
      const channel = new Channel<StreamFrame>();
      let end!:()=>void,streamFailure:unknown;
      const finished=new Promise<void>(resolve=>{end=resolve;});
      channel.onmessage = event=>{
        if(event.event==='stream_end'){end();return;}
        try{onEvent(event);}catch(error){streamFailure=error;}
      };
      let result:EventBatch;
      const preview=runtime.assistant_transport.reply_delta===true&&runtime.desktop_transport.reply_delta===true;
      try {result=await send<EventBatch>('agent_stream', {request: requests.sendMessage(id, body), onEvent: channel,
        ...(preview?{replyDelta:true}:{})});}
      catch(error){
        const failure=error as {error?:string;context?:{pre_execution?:boolean}} | null;
        if(failure?.error==='INVALID_REQUEST' && failure.context?.pre_execution===true){
          throw {error:'ASSISTANT_ACTION_REJECTED',pre_execution:true};
        }
        const message=typeof error==='string'?error:error instanceof Error?error.message:'';
        if(/command\s+[`'"]?agent_stream[`'"]?\s+not found|agent_stream.*(?:not allowed|denied)/i.test(message)){
          throw {error:'ASSISTANT_COMMAND_UNAVAILABLE',pre_execution:true};
        }
        throw error;
      }
      // IPC completion may race channel delivery. Drain ordered events before
      // reconciliation so late callbacks cannot overwrite restored history.
      await finished;
      if(streamFailure)throw streamFailure;
      return result;
    },
    objectCounts:(id:string,body:ObjectQuery)=>forward<{total:number;items:{region:number;counts:Record<string,number>}[]}>({op:'session_objects',id,body}),
    objects:(id:string,body:ObjectQuery)=>forward<ObjectPage>({op:'session_objects',id,body}),
    instructions:(id:string)=>forward<GoalState>({op:'instructions',id}),
    interrupt:(id:string,body:Instruction)=>forward<GoalState>({op:'interrupt',id,...body}),
    cancelRequest: (id:string, requestId:string) => forward<RequestState>({op:'cancel_request',id,request_id:requestId}),
    getRequest: (id:string, requestId:string) => forward<RequestState>({op:'get_request',id,request_id:requestId}),
    getSteps: (id: string) => forward<Steps>(requests.getSteps(id)),
    getRuntime: () => forward<RuntimeInfo>(requests.getRuntime()),
  };
}
export const agent = agentClient();

export type BatchAssessment = {
  schema_version: 1; session_id: string; dataset_version_id: string; binding_source: 'explicit' | 'session_scope';
  profile: 'annotation-default-v1'; member_count: number; checked_at: string;
  assessment: 'blocked' | 'within_profile' | 'unknown'; check_code: string; constraint: string;
  actual: number | string | null; limit: number | string | null; runtime_memory_checked: false;
  execution_guaranteed: false; detail: string;
};
export const admissionConstraints: Record<string, string> = {
  MEMBER_COUNT_LIMIT: 'member_count', SHAPE_LIMIT: 'shape', BANDS_LIMIT: 'bands', DTYPE_LIMIT: 'dtype',
  ITEM_SOURCE_BYTES_LIMIT: 'item_source_bytes', TOTAL_SOURCE_BYTES_LIMIT: 'total_source_bytes',
  TOTAL_PIXELS_LIMIT: 'total_pixels', MEMBERS_UNAVAILABLE: 'members_available',
  METADATA_UNAVAILABLE: 'metadata', WITHIN_PROFILE: 'static_profile',
};
export function parseBatchAssessment(value: unknown, sessionId: string, version?: string): BatchAssessment {
  const s = value as BatchAssessment;
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const scalar = (v: unknown) => v === null || typeof v === 'number' && Number.isFinite(v) && v >= 0
    || typeof v === 'string' && v.length <= 64 && /^[A-Za-z0-9_.x-]+$/.test(v);
  if (!s || typeof s !== 'object' || s.schema_version !== 1 || s.session_id !== sessionId
      || !uuid.test(s.dataset_version_id) || version !== undefined && s.dataset_version_id !== version
      || !['explicit', 'session_scope'].includes(s.binding_source) || s.profile !== 'annotation-default-v1'
      || !Number.isSafeInteger(s.member_count) || s.member_count < 1
      || typeof s.checked_at !== 'string' || !Number.isFinite(Date.parse(s.checked_at))
      || !Object.hasOwn(admissionConstraints, s.check_code) || admissionConstraints[s.check_code] !== s.constraint
      || s.assessment !== (s.check_code === 'WITHIN_PROFILE' ? 'within_profile' : s.check_code === 'METADATA_UNAVAILABLE' ? 'unknown' : 'blocked')
      || s.runtime_memory_checked !== false || s.execution_guaranteed !== false
      || !scalar(s.actual) || !scalar(s.limit) || typeof s.detail !== 'string' || s.detail.length > 512
      || /[\\/]|[A-Za-z]:/.test(s.detail)
      || Object.keys(s).some(k => !['schema_version','session_id','dataset_version_id','binding_source','profile','member_count',
        'checked_at','assessment','check_code','constraint','actual','limit','runtime_memory_checked','execution_guaranteed','detail'].includes(k))) {
    throw new Error('批量检查结果无法核验');
  }
  if (s.check_code === 'MEMBER_COUNT_LIMIT' && (s.actual !== s.member_count || s.limit !== 5 || s.member_count <= 5)) throw new Error('数量检查结果无法核验');
  return s;
}
