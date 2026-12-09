import {invoke} from '@tauri-apps/api/core';
import type {ExtractionReview} from './extraction-api';
export {boundExtractionAnswer as boundModelingAnswer} from './extraction-api';

export type ModelingParameters={task?:'classification'|'regression';model?:'pls'|'svm'|'rf';split_mode?:'holdout'|'batch';
  grouping?:'sample'|'source'|'independent';seed?:number;test_fraction?:number;train_batches?:string[];test_batches?:string[];
  independent_rows_confirmed?:boolean;n_components?:number;C?:number;n_estimators?:number};
export type CsvModelRun={id:string;protocol:'csv-model/1';session_id:string;task_id:string;table_id:string;name:string;
  task:'classification'|'regression';model:'pls'|'svm'|'rf';n_train:number;n_test:number;model_sha256:string;split_sha256:string;
  input:Record<string,string>;metrics:Record<string,Record<string,number|null>>;score_definition:string;independence:string};
export type ModelingReview=Omit<ExtractionReview,'dataset'|'method'|'inputs'> & {run?:CsvModelRun|null;input:Record<string,string>;input_error?:unknown;result_error?:unknown};
export type ModelFile='model.joblib'|'split.json'|'evaluation.json'|'predictions.csv'|'training.json'|'result.json';
export type ModelingAction='methods'|'inputs'|'prepare'|'current'|'review'|'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'|'result';
// N06c owns selection/composer UI. Stable client_request_id and operation_ref are
// retained by that controller; querying/reconciliation never creates a new model.
export const csvModeling={
  call:<T>(action:ModelingAction,body?:Record<string,unknown>)=>invoke<T>('agent_forward',{request:{op:'csv_modeling',action,...(body?{body}:{})}}),
  download:(session_id:string,run_id:string,filename:ModelFile,destination:string)=>invoke<{saved:boolean;bytes:number}>('agent_forward',{
    request:{op:'csv_model_download',session_id,run_id,filename,destination}}),
};
