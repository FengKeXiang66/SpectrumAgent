import {invoke} from '@tauri-apps/api/core';

export type TableStage = 'raw_dn'|'reflectance'|'preprocessed'|'unknown'|'absorbance';
export type SpectralTable = {id:string;name:string;n_samples:number;n_bands:number;has_target:boolean;sample_grouped:boolean;
  storage_kind:'csv_v3'|'legacy_readonly';sha256:string;stage:TableStage;wavelengths_nm:number[];history:unknown[];data_relative:string;created_at:string};
export type TableRun = {id:string;kind:'model'|'prediction';table_id:string;name:string;task?:'classification'|'regression';model?:string;
  n_train?:number;n_test?:number;n_samples?:number;output_relative:string;metrics?:Record<'train'|'test',Record<string,number|null>>};
export type CsvPreview = {name:string;sha256:string;columns:string[];row_count:number;preview:string[][];
  suggested_spectra:string[];suggested_target:string;suggested_sample:string};
export type ProbePreviewRequest = {session_id:string;source_ref:string;expected_sha256:string;
  encoding?:string;delimiter?:string;header_row?:number;preview_rows?:number};
export type ProbePreview = {sha256:string;columns:string[];preview:string[][];row_count:number|null;
  column_count:number|null;encoding:string;delimiter:string|null;header_row:number|null};
export type TableStep = {op:string;[key:string]:string|number|boolean};
export const spectralTables = {
  probePreview:(body:ProbePreviewRequest)=>invoke<ProbePreview>('agent_forward',{request:{op:'spectral_tables',action:'probe-preview',body}}),
  download:(table_id:string,filename:string,destination:string)=>invoke<{saved:boolean;bytes:number}>('agent_forward',{request:{op:'spectral_table_download',table_id,filename,destination}}),
  call:<T>(action:'list'|'inspect'|'import'|'prepare'|'commit'|'accept-answer'|'cancel-draft'|'review'|'task'|'resume'|'read'|'download'|'preprocess'|'train'|'predict',body?:Record<string,unknown>) =>
    invoke<T>('agent_forward',{request:{op:'spectral_tables',action,...(body?{body}:{})}}),
};
