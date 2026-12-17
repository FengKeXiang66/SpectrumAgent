import {invoke} from '@tauri-apps/api/core';

export type TableStage = 'raw_dn'|'reflectance'|'preprocessed'|'unknown'|'absorbance';
export type SpectralTable = {id:string;name:string;n_samples:number;n_bands:number;has_target:boolean;sample_grouped:boolean;
  storage_kind:'csv_v3'|'legacy_readonly';sha256:string;stage:TableStage;wavelengths_nm:number[];history:unknown[];data_relative:string;created_at:string};
export type CsvPreview = {name:string;sha256:string;columns:string[];row_count:number;preview:string[][];
  suggested_spectra:string[];suggested_target:string;suggested_sample:string};
export type ProbePreviewRequest = {session_id:string;source_ref:string;expected_sha256:string;
  encoding?:string;delimiter?:string;header_row?:number;preview_rows?:number};
export type ProbePreview = {sha256:string;columns:string[];preview:string[][];row_count:number|null;
  column_count:number|null;encoding:string;delimiter:string|null;header_row:number|null};
export type TableStep = {op:string;[key:string]:string|number|boolean};
type ViewKeys = 'matrix_key'|'wavelength_key'|'label_key'|'sample_key';
export type SpectralViewRequest = {
  offset?:number; limit?:number; band_offset?:number; band_limit?:number;
  search?:string; label_filter?:string; row_indices?:number[];
};
export type FileViewRequest = SpectralViewRequest & Partial<Record<ViewKeys,string>> & {
  path:string; encoding?:'utf-8-sig'|'gb18030';
};
type Measure = number|null;
export type SpectralViewData = {
  source:{kind:'local_file'|'project_table';format:'csv'|'npz'|'mat_v5'|'mat_v73'|'legacy_readonly'|'csv_v3';
    name:string;table_id?:string|null;sha256?:string|null;stage?:string|null;storage_kind?:string|null;encoding?:string|null};
  fields:{name:string;shape:number[];dtype:string;note:string|null}[];
  selected:Record<ViewKeys,string|null>|null;
  stats:{
    n_rows:number;n_bands:number;dtype:string;min:Measure;max:Measure;mean:Measure;p5:Measure;p50:Measure;p95:Measure;
    nan_count:number;inf_count:number;zero_count:number;zero_ratio:number;saturated_count:number;
    wavelength_min:Measure;wavelength_max:Measure;uniform_step:boolean|null;min_step:Measure;max_step:Measure;wavelength_unit_note:string;
    target_summary:{kind:'none'|'numeric'|'categorical';column:string|null;missing_count:number;total_classes:number;
      counts:{label:string;count:number}[];min:Measure;max:Measure;mean:Measure;std:Measure};
  };
  table:{offset:number;limit:number;total_rows:number;filtered_rows:number;band_offset:number;band_limit:number;total_bands:number;
    meta_columns:{key:string;label:string}[];band_headers:string[];
    rows:{row_index:number;meta:Record<string,Measure|string>;values:(Measure|string)[]}[]};
  curves:{x_values:number[];x_label:string;downsampled:boolean;series:{
    id:string;label:string;kind:'class_mean'|'overall_mean'|'row';row_index?:number|null;group?:string|null;y_values:Measure[]}[]};
};
export type PredictionOrder = 'row'|'prediction_asc'|'prediction_desc';
export type PredictionRequest = {
  model_id:string;run_id:string;file_index:number;offset?:number;limit?:number;
  search?:string;label_filter?:string;sort_by?:PredictionOrder;
};
export type PredictionView = {
  task_type:'regression'|'classification';file_index:number;columns:string[];classes:string[];
  total_rows:number;filtered_rows:number;offset:number;limit:number;sort_by:PredictionOrder;
  rows:Record<string,string|number|null>[];
};
export const spectralTables = {
  viewInferencePredictions:(body:PredictionRequest):Promise<PredictionView> =>
    spectralTables.call('read',{mode:'inference_predictions',...body}),
  viewTable:(body:SpectralViewRequest & {table_id:string}):Promise<SpectralViewData> =>
    spectralTables.call('read',{mode:'viewer',...body}),
  viewFile:(body:FileViewRequest):Promise<SpectralViewData> =>
    spectralTables.call('inspect',{mode:'viewer',...body}),
  probePreview:(body:ProbePreviewRequest)=>invoke<ProbePreview>('agent_forward',{request:{op:'spectral_tables',action:'probe-preview',body}}),
  download:(table_id:string,filename:string,destination:string)=>invoke<{saved:boolean;bytes:number}>('agent_forward',{request:{op:'spectral_table_download',table_id,filename,destination}}),
  call:<T>(action:'list'|'inspect'|'import'|'prepare'|'commit'|'accept-answer'|'cancel-draft'|'review'|'task'|'resume'|'read'|'download',body?:Record<string,unknown>) =>
    invoke<T>('agent_forward',{request:{op:'spectral_tables',action,...(body?{body}:{})}}),
};
