export type Dataset = {
  name: string;
  shape: [number, number, number];
  dtype: string;
  interleave: 'bsq' | 'bil' | 'bip';
  wavelengths: number[];
  fwhm: number[] | null;
  data_path: string;
  header_path: string;
  metadata: Record<string, unknown>;
};
export type DatasetRecord = { id: string; dataset: Dataset; existing: boolean; display_name?: string };
export type ImportedId = Pick<DatasetRecord, 'id' | 'existing'>;
export type ImportResponse = {
  datasets: DatasetRecord[];
  all_datasets: DatasetRecord[];
  summary: { total: number; imported: number; existing: number };
};

export type DatasetReference = DatasetRecord | { id: string; display_name: string };
export function displayName(record: DatasetReference): string {
  return record.display_name ?? ('dataset' in record ? record.dataset.name : '数据集');
}
export type Preview = { id: string; band: number; width: number; height: number; mime: 'image/png'; png_base64: string;
  bands?: [number, number, number]; wavelengths?: number[]; fallback?: boolean };
export type PreviewOptions = { band?: number; bands?: string; stretch?: 'auto' | 'none'; size?: 'preview' | 'full' };
export type SpectrumRegion = { l0: number; l1: number; s0: number; s1: number; raw?: boolean };
export type MeanSpectrum = { id: string; shape: [number, number]; count: number; mean: (number | null)[]; nan_bands: number[] };
export type CatalogRecord = { id: string; display_name: string; shape: [number, number, number];
  wavelength_range: [number, number] | null; raw: boolean; source_path: string; available: boolean; availability_reason?:string|null;
  workflow_status?: 'need_annotation' | 'need_preprocess' | 'ready' };
export type CatalogPage = { datasets: CatalogRecord[]; total: number; limit: number; offset: number };
export type DeletePreview = { cube_id: string; annotation_versions: number; preprocess_runs: number;
  training_runs: number; inference_runs: number; directories: { path: string; bytes: number }[];
  total_bytes: number; preview_token: string; expires_at: string };
export type DeleteResult = { deletion_id: string; deleted_at: string; permanent: true;
  pending_directories: string[]; cube_id: string; annotation_versions: number; preprocess_runs: number;
  training_runs: number; inference_runs: number; directories: { path: string; bytes: number }[];
  total_bytes: number };
export type BatchDirectory = { path: string; bytes: number; cube_id: string };
export type BatchDeletePreview = { cube_ids: string[]; linked_runs: { id: string; cube_ids: string[]; status: string }[];
  per_cube: { cube_id: string; annotation_versions: number; preprocess_runs: number; inference_runs: number;
    directories: BatchDirectory[]; total_bytes: number }[];
  directories: BatchDirectory[]; shared_directories: { path: string; bytes: number; representative_cube_id: string; run_id: string }[];
  total_bytes: number; training_runs: number; preview_token: string; expires_at: string };
export type BatchDeleteResult = Omit<BatchDeletePreview, 'preview_token' | 'expires_at'> & {
  deletion_id: string; deleted_at: string; permanent: true; pending_directories: string[] };
export type RelinkRequest = {
  project_id: string; cube_ids: string[]; path: string; directory: boolean;
  preview_token?: string; accept_partial?: boolean;
};
export type RelinkResult = {
  old_root: string; preview_token: string; applied: string[];
  items: { cube_id: string; source: string; target: string; data_path?: string;
    level: 'full' | 'sample' | 'metadata' | 'blocked'; reason?: string }[];
};
export type Measurement = {
  imaging: 'unknown'|'reflection'|'transmission'|'fluorescence'|'emission';
  quantity: 'unknown'|'dn'|'intensity'|'reflectance'|'transmittance'|'absorbance'|'radiance'|'percent';
  calibration: 'unknown'|'uncorrected'|'dark_only'|'white_dark'|'calibrated';
  processing: 'unknown'|'none'|'processed';
  instrument: string; conditions: string; acquisition_batch: string;
};
export type MeasurementScope = { project_id: string; cube_ids: string[] };
export type MeasurementInfo = {
  source: 'unknown'|'header'|'manual'; revision: number; values: Measurement;
  conflicts: string[]; header?: MeasurementInfo;
};
export type MeasurementPreview = {
  preview: string; items: { cube_id: string; raw: boolean; scale_factor: number;
    scale_source: 'header'|'default'; measurement: MeasurementInfo }[];
};
export type BandPreview = {
  preview: string; count: number; wavelengths: number[]; unit: string | null; axis_issue: string | null;
  items: { cube_id: string; revision: number; indices: number[] }[];
};
export type BandReport = {
  total: number; sampled: number; ignore: number | null; saturation: number | null; ceiling: number | null;
  measurement: MeasurementInfo; raw: boolean; scale: number;
  bands: { finite: number; zero: number; invalid: number; saturated: number | null;
    quantiles: number[] | null; deviation: number | null; reasons: string[] }[];
};
export type DatasetTransport = {
  bandPreview(scope: MeasurementScope): Promise<BandPreview>;
  diagnoseBands(scope: MeasurementScope, preview: string, cube: string): Promise<BandReport>;
  saveBands(scope: MeasurementScope, preview: string, indices: number[]): Promise<{ changed: number }>;
  measurements(scope: MeasurementScope): Promise<MeasurementPreview>;
  confirmMeasurements(scope: MeasurementScope, preview: string, declaration: Measurement): Promise<{ saved: number; conflicts: number }>;
  chooseSource(directory: boolean): Promise<string | null>;
  relink(request: RelinkRequest): Promise<RelinkResult>;
  get: (id: string) => Promise<DatasetRecord>;
  open: (id: string) => Promise<DatasetRecord>;
  chooseDirectories: () => Promise<string[] | null>;
  chooseFiles?: () => Promise<string[] | null>;
  importDirectory: (path: string, raw: boolean, confirmNew?: boolean, projectId?: string) => Promise<ImportResponse>;
  importReceipt: (path: string, raw: boolean, projectId: string) => Promise<{ datasets: ImportedId[] }>;
  catalog: (limit?: number, offset?: number) => Promise<CatalogPage>;
  deletePreview: (id: string) => Promise<DeletePreview>;
  delete: (id: string, previewToken: string, confirm: boolean) => Promise<DeleteResult>;
  batchDeletePreview: (ids: string[]) => Promise<BatchDeletePreview>;
  batchDelete: (ids: string[], previewToken: string, confirm: boolean) => Promise<BatchDeleteResult>;
  preview: (id: string, selection: number | PreviewOptions) => Promise<Preview>;
  spectraMean: (id: string, region: SpectrumRegion) => Promise<MeanSpectrum>;
};

export function mergeRecords(previous: DatasetRecord[], incoming: DatasetRecord[]): DatasetRecord[] {
  const merged = new Map(previous.map(record => [record.id, record]));
  for (const record of incoming) merged.set(record.id, record);
  return [...merged.values()];
}

export function describeError(error: unknown): string {
  if (typeof error === 'object' && error !== null && 'context' in error && typeof error.context === 'object'
      && error.context !== null && 'run_id' in error.context && typeof error.context.run_id === 'string'
      && 'cube_ids' in error.context && Array.isArray(error.context.cube_ids)) {
    const detail = 'detail' in error && typeof error.detail === 'string' ? error.detail : '数据请求失败';
    const hint = 'hint' in error.context && typeof error.context.hint === 'string' ? error.context.hint : '';
    return `${detail}\n实验 ${error.context.run_id}\n关联数据集：${error.context.cube_ids.join('、')}\n${hint}`;
  }
  if (typeof error === 'object' && error !== null && 'detail' in error) {
    const detail = typeof error.detail === 'string' ? error.detail : '数据请求失败';
    const context = 'context' in error ? `\n${JSON.stringify(error.context, null, 2)}` : '';
    return detail + context;
  }
  return error instanceof Error ? error.message : typeof error === 'string' ? error : '数据请求失败，请查看引擎状态。';
}
