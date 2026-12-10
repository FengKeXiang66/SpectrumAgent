import {invoke} from '@tauri-apps/api/core';
import type {WorkflowReview} from './csv-workflow';
export type PredictionModel={id:string;name:string;protocol:string;task:'classification'|'regression';model:string;classes:string[]|null;
  input_axis:Record<string,unknown>;raw_axis:Record<string,unknown>;input_values:Record<string,unknown>;raw_values:Record<string,unknown>;
  raw_transform:string|null;input_transform:string|null;extraction:{method:string}|null;upstream:unknown[];selected:unknown[];
  capabilities:{csv:boolean;csv_reason:string|null;envi:boolean;envi_reason:string|null};frozen_state_sha256:string|null;score_definition:string;[key:string]:unknown};
export type PredictionResult={record:{id:string;task:'classification'|'regression';model:PredictionModel;observations:number;excluded_observations:number;
  truth_provided:false;metrics:null;score_definition:string;score_note:string;display_mapping:{image_value:number;class_code:string;name:string;color:number[]}[];
  visuals:{image:number;source_id:string;png:string;scale:{minimum:number;maximum:number;unit:string|null}|null}[];[key:string]:unknown};
  preview:Record<string,string>[];files:PredictionFile[]};
export type PredictionReview=WorkflowReview&{model:PredictionModel;source:{kind:'csv'|'table'|'envi';path:string|null;table_id:string|null;paths:string[];regions_path:string|null};prediction?:PredictionResult|null};
export type PredictionFile='predictions.csv'|'result.json'|'report.html'|'maps.zip';
export type PredictionAction='models'|'prepare'|'current'|'locate'|'history'|'review'|'accept-answer'|'commit'|'task'|'reconcile'|'cancel'|'cancel-draft'|'abandon'|'result';
export const predictionApi={
  call:<T>(action:PredictionAction,body:Record<string,unknown>)=>invoke<T>('agent_forward',{request:{op:'prediction',action,body}}),
  download:(session_id:string,run_id:string,filename:PredictionFile,destination:string)=>invoke('agent_forward',{request:{op:'prediction_download',session_id,run_id,filename,destination}}),
};
