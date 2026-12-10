import {invoke} from '@tauri-apps/api/core';
import type {ExtractionReview} from './extraction-api';
export {boundExtractionAnswer as boundModelingAnswer} from './extraction-api';

export type TrainingOp='center'|'standard_scale'|'pca'|'msc';
export type TrainingStep={op:TrainingOp;params:Record<string,unknown>};
export type SearchChain={op:'snv'|'l2'|'savgol'|'absorbance'|'continuum'|'crop'|'resample';params:Record<string,unknown>}[];
export type ModelingParameters={task?:'classification'|'regression';model?:'pls'|'svm'|'rf';split_mode?:'holdout'|'batch';
  grouping?:'sample'|'source'|'independent';seed?:number;test_fraction?:number;train_batches?:string[];test_batches?:string[];
  independent_rows_confirmed?:boolean;n_components?:number;C?:number;n_estimators?:number;training_order?:TrainingOp[];
  search_model_mode?:'manual'|'automatic';search_folds?:number;search_preprocessing?:SearchChain[];search_models?:('pls'|'svm'|'rf')[];search_components?:number[];search_C?:number[];search_trees?:number[];
  [key:`t${number}_${TrainingOp}_${string}`]:unknown};
export type TrainingSummary={profile:string;fit_scope:string;input_n_features:number;output_n_features:number;
  input_axis:{axis_kind:string};output_axis:{axis_kind:string};split_id:string;state_sha256:string;transform_fingerprint:string};
export type CsvModelRun={id:string;protocol:'csv-model/1'|'csv-model/2'|'csv-model/3';session_id:string;task_id:string;table_id:string;name:string;
  task:'classification'|'regression';model:'pls'|'svm'|'rf';n_train:number;n_test:number;model_sha256:string;split_sha256:string;
  input:Record<string,string>;metrics:Record<string,Record<string,number|null>>;score_definition:string;independence:string;
  grouping:string;classes:string[]|null;config:ModelingParameters;implementation:unknown;created_at:string;preprocessing?:TrainingSummary};
export type SplitSummary={train_rows:number;test_rows:number;sha256:string;grouping:string;independence:string;excluded:unknown[];folds?:{train_rows:number;validation_rows:number}[]};
export type ModelingMethods={protocol:string;implementation_version:string;configuration_version?:2;
  search?:{configuration_version:3;protocol:string;fit_scope:string;models:('pls'|'svm'|'rf')[];preprocessing_presets:{label:string;steps:SearchChain}[]};
  training_operators?:Partial<Record<TrainingOp,{label:string;canonical_id:string;adapter:string;implementation_version:string;fit_scope:string;parameters:unknown}>>;
  tasks:Record<NonNullable<ModelingParameters['task']>,Record<NonNullable<ModelingParameters['model']>,string>>;
  split_modes:NonNullable<ModelingParameters['split_mode']>[];grouping:NonNullable<ModelingParameters['grouping']>[];limitations:string[]};
export type SearchReport={metric:string;direction:string;selection_scope:string;test_used_for_selection:boolean;best:number;selected_preprocessing:SearchChain;
  candidates:{id:number;preprocessing:SearchChain;model_parameters:{model:'pls'|'svm'|'rf';n_components?:number;C?:number;n_estimators?:number};score:number|null;error:unknown;fold_scores:Record<string,number>[];warnings:string[]}[];
  folds:{train_row_ids:string[];validation_row_ids:string[]}[]};
export type ModelingResult={record:CsvModelRun;evaluation:{metrics:CsvModelRun['metrics'];score_definition:string;score_note:string;
  classes:string[]|null;class_names:Record<string,string>;score_columns:{column:string;class_code:string}[];target_dtype:string;target_unit:string|null};
  training:Record<string,unknown>;split:{train_row_ids:string[];test_row_ids:string[];grouping:string;independence:string;
    rule:string;seed:number;split_mode:string;grouping_scope:unknown;excluded:unknown[]};preview:Record<string,string>[];files:ModelFile[];preprocessing?:TrainingSummary;search?:SearchReport};
export type ModelingReview=Omit<ExtractionReview,'dataset'|'method'|'inputs'|'draft'> & {draft?:(NonNullable<ExtractionReview['draft']>&{split_summary?:SplitSummary|null;configuration_version?:number;fit_scope?:string;fit_note?:string});run?:CsvModelRun|null;input:Record<string,string>;input_error?:unknown;result_error?:unknown};
export type ModelFile='model.joblib'|'split.json'|'evaluation.json'|'predictions.csv'|'training.json'|'result.json'|'preprocessing.json'|'search.json';
export type ModelingAction='methods'|'inputs'|'prepare'|'current'|'review'|'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'|'result'|'abandon';
// N06c owns selection/composer UI. Stable client_request_id and operation_ref are
// retained by that controller; querying/reconciliation never creates a new model.
export const csvModeling={
  call:<T>(action:ModelingAction,body?:Record<string,unknown>)=>invoke<T>('agent_forward',{request:{op:'csv_modeling',action,...(body?{body}:{})}}),
  download:(session_id:string,run_id:string,filename:ModelFile,destination:string)=>invoke<{saved:boolean;bytes:number}>('agent_forward',{
    request:{op:'csv_model_download',session_id,run_id,filename,destination}}),
};
