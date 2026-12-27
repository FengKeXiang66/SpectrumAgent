// Wire contracts: Rust AnnotationRequest (R21), Python api/annotations.py.
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type Pixel = [number, number]; // [line, sample], never canvas [x,y].
export type ReviewPreview = Png & { erase_key?: string; revision?: number; legend?: {id:string; name:string; color:string; count:number}[]; unassigned?: number; focus_bounds?: [number, number, number, number] | null };
export type Seed = { point: Pixel } | { box: [number, number, number, number] } | { doodle: Pixel[] };
export type EraseRun = [number, number, number]; // row, first column, length
export type Geometry = { superpixels: number[] } | { polygon: Pixel[] } | { erase_runs: EraseRun[]; revision: number };
export type EditAction = 'confirm' | 'erase' | 'uncertain';
export type SuperpixelOptions = { n_segments?: number; compactness?: number; pca_components?: number; force?: boolean };
export type DiffuseOptions = { threshold?: number; queue_min_similarity?: number };
export type SaveOptions = { note?: string | null };
export type FieldType = 'enum' | 'bool' | 'continuous' | 'ordinal';
export type SchemaInput = { name: string; tree_path: string; field_type: FieldType; unit?: string | null; config?: Json };
export type LabelBody =
  | { project_id: string; from_catalog: 'plastic'; codes: string[] }
  | { project_id: string; code: string; name: string; tree_path: string; color_hex: string; shortcut_key?: number | null; is_background?: boolean }
  | { project_id: string; schema: SchemaInput }
  | { project_id: string; name: string; color_hex: string };
export type BandInfo = {
  configuration: string; revision: number; indices: number[]; unit: string | null; reading: string;
  mode?: 'raw_dn' | 'scaled'; scale?: number;
};
export type BandParameters = {
  band: number; polarity: 'bright' | 'dark'; threshold: number | null;
  min_area: number; fill: boolean; picks: Pixel[];
};
export type BandOrigin = { cube_id: string; configuration: string };
export type Representative = BandOrigin & { token: string };
export type SampleRun = [number, number, number]; // row, start column, signed length (+ target, - background)
type BandContext = { project_id: string; configuration: string };
export type BandRequest = BandContext & { revision: number; params: BandParameters; origins?: BandOrigin[] };
export type BandAnalysis = BandContext & (
  | { action: 'recommend'; runs: SampleRun[]; retained: string[] }
  | { action: 'compare'; representatives: Representative[] }
);
export type BandReuse = BandContext & { origins: BandOrigin[]; band: number };
export type BandRanking = {
  images: number; token?: string; notes: string[];
  valid_range: { target: [number, number]; background: [number, number] } | null;
  candidates: {
    band: number; polarity: BandParameters['polarity']; score: number; target: number; background: number;
    contrast: number; neighbors: number; stability: number;
  }[];
};
export type BandApply = BandRequest & { token: string; label_id: string };
export type BandPreview = {
  overlay: Png; token: string | null; threshold: number; low: number; high: number;
  valid: number; components: number; kept: number; pixels: number; available: number; overlap: number; missed: boolean;
};
export type AnnotationRequest =
  | { op: 'band_selection'; id: string; body: { action: 'info'; project_id: string }
      | BandAnalysis | ({ action: 'reuse' } & BandReuse)
      | ({ action: 'preview' } & BandRequest) | ({ action: 'apply' } & BandApply) }
  | { op: 'sam_status' }
  | { op: 'sam_view'; id: string; body: SamView }
  | { op: 'sam_predict'; id: string; body: { view_ref: string; revision: number; prompt: SamPrompt; edge_trim_radius?: number } }
  | { op: 'sam_trim'; id: string; body: { candidate_ref: string; revision: number; radius: number } }
  | { op: 'sam_accept'; id: string; body: { candidate_ref: string; revision: number; label_id: string } }
  | { op: 'sam_reject'; id: string; body: { candidate_ref: string } }
  | { op: 'get_superpixels'; id: string }
  | ({ op: 'superpixels'; id: string } & SuperpixelOptions)
  | ({ op: 'diffuse'; id: string; seed: Seed } & DiffuseOptions)
  | { op: 'regions'; id: string; geometry: Geometry; action: EditAction; label_id?: string | null }
  | { op: 'image_class'; id: string; body: {revision:number; previous:string|null; label_id:string} }
  | { op: 'undo' | 'working' | 'validate' | 'current'; id: string }
  | ({ op: 'save'; id: string } & SaveOptions)
  | { op: 'export'; id: string; format: 'csv' | 'npz' | 'mat'; annotation_version_id?:string; precision?:'preserve'|'float32_lossy' }
  | { op: 'projects' | 'catalog' }
  | { op: 'labels'; project_id: string }
  | { op: 'add_label'; body: LabelBody | { project_id: string; names: string[] } }
  | { op: 'patch_label'; label_id: string; body: LabelPatch }
  | { op: 'delete_label'; label_id: string; confirm: boolean; only_unused?: true }
  | { op: 'merge_labels'; body: MergeLabels }
  | { op: 'folder_context'; body: {project_id:string} }
  | { op: 'folder_mapping'; body: MappingRequest }
  | { op: 'folder_undo'; body: {project_id:string; batch_id:string} }
  | { op: 'import_tree_preview'; body: ImportTreeScope }
  | { op: 'import_tree_apply'; body: ImportTreeApply }
  | { op: 'assign_samples'; body: AssignSamples }
  | { op: 'sample_labels'; project_id?: string };

export type LabelPatch = { name?: string; color_hex?: string; shortcut_key?: number | null; tree_path?: string };
export type MergeLabels = { source_id: string; target_id: string };
export type FolderRule = {directory:string; name?:string; label_id?:string; exclude?:boolean; same_class?:boolean};
export type ImportTreeScope = { project_id:string; root:string; depth?:number; cube_ids:string[];
  mode?:'image'|'prefill'|'folder_spectral'; rules?:FolderRule[] };
export type ImportTreeCandidate = {directory:string; code:string; name:string; color_hex:string; sample_count:number;
  cube_ids:string[]; reuse:boolean; label_id:string|null; reason:string; conflict:string; metadata:string[];
  other_labels:number; prefill_allowed:boolean; same_class:boolean};
export type TreePreview = {root:string; depth:number; preview_token:string; matched:number;
  candidates:ImportTreeCandidate[]; skipped:{cube_id:string; name:string; reason:string}[];
  changes:{cube_id:string; before:string; after:string; previous_label:string; next_label:string; source_changed:boolean}[]};
export type ImportTreeApply = ImportTreeScope & {preview_token:string};
export type MappingRule = {source:'directory'|'file';level:number;method:'full'|'split'|'prefix'|'suffix'|'regex';
  separator:string;index:number;length:number;pattern:string};
export type MappingOverride = {ref:string;basis:string;name?:string|null;label_id?:string|null;exclude?:boolean;reset?:boolean};
export type MappingPlan = {version:1;basis:string;table:string;sheet:string;header:number;height:number;key:number;target:number;
  rule:MappingRule;normalize:'nfkc_casefold'|'exact';merge:{raw:string;name:string}[];keep:string[];
  overrides:MappingOverride[];unresolved:'review'|'skip'};
export type MappingRequest = {project_id:string;session_id:string;intake_id:string} & (
  {action:'edit';preview_token:string} |
  {action:'discover'} | {action:'suggest';table?:string;sheet?:string;preview_token?:string} |
  {action:'preview';plan?:MappingPlan;page?:number;status?:string;preview_token?:string} |
  {action:'apply';plan:MappingPlan;preview_token:string;confirm_changes:boolean});
export type MappingReceipt = AppliedTree & {expected:number;total:number};
export type MappingResponse<T extends MappingRequest> = T extends {action:'edit'} ? {editing:boolean} :
  T extends {action:'discover'} ? MappingDiscovery :
  T extends {action:'apply'} ? MappingReceipt : MappingPreview;
export type MappingDiscovery = {tables:{ref:string;name:string}[];suggested:boolean;active:boolean;changed:boolean;receipt:MappingReceipt|null};
export type MappingPreview = Pick<MappingDiscovery,'tables'|'active'> & {
  preview_token:string;review_ref:string;plan:MappingPlan;origin:string;
  inspection:null|{sheets:string[];headers:number[];fields:{column:number;name:string;kind:string;role:string}[];
    samples:{row:number;cells:string[]}[]};
  stats:{total:number;directories:number;matched:number;pending:number;hits:number;duplicates:number;conflicts:number;
    missing_keys:number;changes:number;affected:number;corrections:number;detached:number;basis_changed:boolean;review_required:boolean;counts:Record<string,number>};
  categories:{name:string;count:number;reuse:boolean}[];
  by_file:boolean;row_count:number;rows:{ref:string;group:string;directory:string;file:string;code:string;raw:string;name:string;previous?:string;
    status:string;original:string;count:number;manual:boolean;match_count:number;records:{row:number;value:string}[]}[];
};
export type FolderContext = {project_name:string; roots:string[]; labels:Pick<Label,'id'|'name'|'code'>[];
  batches:(AppliedTree & {created_at:string; root:string; mode:string; undone:boolean})[]};
export type AssignSamples = { project_id: string; cube_ids: string[]; label_id: string; source: 'manual' | 'dialog' };
export type AppliedTree = { batch_id:string; authorized:number; created_labels: number; created_samples: number; skipped: number };

export type Png = { width: number; height: number; mime?: 'image/png'; png_base64: string };
export type SegmentsMap = { png: string; shape: [number, number]; counts: number[] };
export type Blocks = { label: number[]; purity: number[]; label_count: number[] };
export type Parameters = { n_segments: number; compactness: number; pca_components: number; k: number; block_size: number; feature_version: string; pca_batch_size: number };
export type DiffusionCandidate = { method?: 'diffusion'; candidate_ref?: string; superpixels: number[]; pixel_count: number; seed_superpixels: number[]; min_similarity: number; avg_similarity: number; cos_s: number[]; overlay: Png };
export type SamCandidate = { method: 'sam'; candidate_ref: string; view_ref: string; revision: number; group_ref: string; pixel_count: number; predicted_iou: number; model_name: string; overlay: Png;
  edge_trim?: { radius: number; original_pixels: number; retained_pixels: number; removed_pixels: number };
  component_count?: number; largest_component_fraction?: number; image_fraction?: number };
export type Candidate = DiffusionCandidate | SamCandidate;
export type SamView = { bands: [number, number, number]; stretch: 'auto' | 'none'; black: number; white: number; gamma: number };
export type SamPrompt = { points: Pixel[]; point_labels: (0 | 1)[]; box?: [number, number, number, number] };
export type SamStatus = { model_name: string; available: boolean; loaded: boolean; runtime_installed: boolean; weights_installed: boolean; device: string | null; detail: string };
export type Statistics = {
  n_pixels: number; labeled_pixels: number; uncertain_pixels: number; blank_pixels: number;
  labeled_percent: number; uncertain_percent: number; blank_percent: number;
  label_counts: Record<string, number>; pending_pixels: number; dominant_label_id: string | null;
};
export type Working = {
  image_class?: {label_id:string|null; read_only:boolean; conflict:boolean; reason:string; region_count:number};
  draft_revision?: number; dirty?:boolean;
  project_id: string; queue: Candidate[]; superpixel_count: number; params: Parameters | null;
  statistics: Statistics | Record<string, never>; overlay: Png | null; blocks: Blocks;
};
export type SuperpixelReport = {
  action?: 'generated'|'reused'|'restored';
  segments_png: string; segments_shape: [number, number]; block_counts: number[];
  cube_id: string; shape: [number, number, number]; params: Parameters; superpixel_count: number;
  n_before: number; n_after: number; area_cv: number; R: number | null;
  boundary_sum: number; internal_sum: number; boundary_pairs: number; internal_pairs: number; sum_ratio_diagnostic: number | null;
  d_s: number[]; tau: number; subdivided_ids: number[]; parent_children: Record<string, number[]>;
  feature_bytes: number; resident_feature_bytes: number; feature_mean: number[]; feature_std: number[];
  normalized_mean: number[]; normalized_std: number[]; normalized_min: number; normalized_max: number;
  baseline_rss_bytes: number; baseline_peak_rss_bytes: number; peak_rss_bytes: number; peak_rss_delta_bytes: number;
  pca_seconds: number; slic_seconds: number; total_seconds: number; overlay: Png;
};
export type SuperpixelView =
  | { status: 'ready'; segmentation_ref: string; origin: 'memory' | 'disk'; durable: true; load_elapsed_ms: number; report: SuperpixelReport }
  | { status: 'missing'; segmentation_ref: null; origin: null; durable: false; load_elapsed_ms: number; report: null };

export function parseSuperpixelView(value: unknown, id: string): SuperpixelView {
  const object = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
  const integer = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0;
  const positive = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v > 0;
  const invalid = () => { throw new Error('分割读取响应不完整，未附接画布。'); };
  if (!object(value) || Object.keys(value).sort().join(',') !== 'durable,load_elapsed_ms,origin,report,segmentation_ref,status'
      || !integer(value.load_elapsed_ms)) return invalid();
  if (value.status === 'missing') {
    if (value.segmentation_ref !== null || value.origin !== null || value.durable !== false || value.report !== null) return invalid();
    return value as SuperpixelView;
  }
  if (value.status !== 'ready' || value.durable !== true || !['memory', 'disk'].includes(String(value.origin))
      || typeof value.segmentation_ref !== 'string' || !/^s-[0-9a-f]{64}$/.test(value.segmentation_ref)
      || !object(value.report)) return invalid();
  const r = value.report, p = r.params, shape = r.shape, map = r.segments_shape;
  if (typeof r.cube_id !== 'string' || r.cube_id.toLowerCase() !== id.toLowerCase()
      || !Array.isArray(shape) || shape.length !== 3 || !shape.every(n => integer(n) && n > 0)
      || !Array.isArray(map) || map.length !== 2 || map[0] !== shape[0] || map[1] !== shape[1]
      || !integer(r.superpixel_count) || r.superpixel_count === 0 || r.superpixel_count > 65536
      || !Array.isArray(r.block_counts) || r.block_counts.length !== r.superpixel_count
      || !r.block_counts.every(n => integer(n) && n > 0) || r.block_counts.reduce((a: number, b: number) => a + b, 0) !== shape[0] * shape[1]
      || typeof r.segments_png !== 'string' || !r.segments_png || !object(r.overlay)
      || !integer(r.overlay.width) || !integer(r.overlay.height) || !r.overlay.width || !r.overlay.height
      || r.overlay.width > 512 || r.overlay.height > 512 || typeof r.overlay.png_base64 !== 'string'
      || !object(p) || !integer(p.n_segments) || p.n_segments === 0 || !integer(p.pca_components) || p.pca_components === 0
      || !positive(p.compactness) || !positive(p.k) || !integer(p.block_size) || p.block_size === 0
      || p.pca_batch_size !== p.block_size * shape[1] || typeof p.feature_version !== 'string' || !p.feature_version) return invalid();
  return value as SuperpixelView;
}
export type DiffuseReport = {
  candidate: DiffusionCandidate; candidates: DiffusionCandidate[]; queue: DiffusionCandidate[]; enqueued: boolean;
  not_queued_reasons: { below_queue_min_similarity: number }; params: Required<DiffuseOptions>;
  feature_bytes: number; mean_spectra_bytes: number; peak_rss_bytes: number; elapsed_seconds: number;
};
export type Comparison = { superpixel_id: number; label_index: number; pixel_count: number; cos: number | null; mean: (number | null)[] };
export type Quality = {
  threshold: number; threshold_level: string; reference: string; suspicious: Comparison[]; comparisons: Comparison[];
  references: { label_index: number; mean: (number | null)[] }[];
  high_variance: { d_s: (number | null)[]; tau: number | null; superpixel_ids: number[] }; completeness: Statistics;
  not_applicable: Record<string, string>;
};
export type SaveNote = { event: 'save' | 'overwrite'; at: string; text?: string };
export type SavedAnnotation = { id: string; cube_id: string; snapshot_ref: string; n_pixels: number;
  labeled_pixels: number; auto_ratio: number; params: Parameters | { block_size: number; source: string } | null; note: SaveNote | null; created_at: string };
// Disk truth for exports/<cube_id>/manifest.json; optional for older engines.
export type JsonProjectionStatus = {
  exists: boolean; path: string | null; filename: string | null;
  generated_at: string | null; reason: string | null;
};
export type CurrentAnnotation = { current: SavedAnnotation | null; working: Working; json_projection?: JsonProjectionStatus | null };
export type ExportResult = { ok: boolean; path: string | null; error: string | null };
export type Saved = { id: string; cube_id: string; snapshot_ref: string; created_at: string; note: string | null; export: ExportResult;
  quality: Quality; elapsed_seconds: number; transaction_seconds: number };
export type Project = { id: string; name: string; created_at: string; note: string | null };
export type CatalogItem = { code: string; name: string; color_hex: string };
export type Label = CatalogItem & { id: string; project_id: string; schema_id: string; tree_path: string;
  shortcut_key: number | null; sort_order: number; is_background: number; created_at: string };
export type LabelSchemaRow = { id: string; project_id: string; name: string; tree_path: string; field_type: FieldType;
  unit: string | null; config: Json; created_at: string };
export type LabelSchema = LabelSchemaRow & { labels: Label[] };
export type AnnotationApi = {
  bandInfo(id: string, projectId: string): Promise<BandInfo>;
  bandAnalysis(id: string, body: BandAnalysis): Promise<BandRanking>;
  bandReuse(id: string, body: BandReuse): Promise<{ compatible: boolean }>;
  bandPreview(id: string, body: BandRequest): Promise<BandPreview>;
  bandApply(id: string, body: BandApply): Promise<{ applied: number }>;
  samStatus(): Promise<SamStatus>;
  samView(id: string, body: SamView): Promise<{ view_ref: string; device: string; elapsed_seconds: number }>;
  samPredict(id: string, body: { view_ref: string; revision: number; prompt: SamPrompt; edge_trim_radius?: number }): Promise<{ candidate_ref: string; revision: number; elapsed_seconds: number }>;
  samTrim(id: string, body: { candidate_ref: string; revision: number; radius: number }): Promise<{ candidate_ref: string; revision: number }>;
  samAccept(id: string, body: { candidate_ref: string; revision: number; label_id: string }): Promise<unknown>;
  samReject(id: string, candidate_ref: string): Promise<unknown>;
  getSuperpixels(id: string): Promise<SuperpixelView>;
  superpixels(id: string, options?: SuperpixelOptions): Promise<SuperpixelReport>;
  diffuse(id: string, seed: Seed, options?: DiffuseOptions): Promise<DiffuseReport>;
  regions(id: string, geometry: Geometry, action: EditAction, labelId?: string): Promise<Omit<Working, 'overlay'>>;
  imageClass(id:string, revision:number, previous:string|null, labelId:string):Promise<Working>;
  undo(id: string): Promise<Working>; working(id: string): Promise<Working>; validate(id: string): Promise<Quality>;
  save(id: string, options?: SaveOptions): Promise<Saved>; current(id: string): Promise<CurrentAnnotation>;
  export(id: string, format: 'csv' | 'npz' | 'mat'): Promise<{path:string;n_spectra:number;annotation_version_id:string}>;
  projects(): Promise<Project[]>;
  labels(projectId: string): Promise<LabelSchema[]>; addLabel(body: LabelBody): Promise<Label | Label[] | LabelSchemaRow>;
  ensureLabels(projectId: string, names: string[]): Promise<Array<Pick<Label, 'id' | 'code' | 'name' | 'color_hex'> & { existing: boolean }>>;
  catalog(): Promise<CatalogItem[]>;
  patchLabel(labelId: string, body: LabelPatch): Promise<Label>;
  deleteLabel(labelId: string, onlyUnused?: boolean): Promise<{ deleted: string }>;
  mergeLabels(body: MergeLabels): Promise<{ target: Label; references: Record<string, number> }>;
  folderContext(project:string): Promise<FolderContext>;
  folderMapping<T extends MappingRequest>(body:T):Promise<MappingResponse<T>>;
  folderUndo(project:string,batch:string): Promise<{removed:number; skipped:{cube_id:string;reason:string}[]}>;
  importTreePreview(body: ImportTreeScope): Promise<TreePreview>;
  importTreeApply(body: ImportTreeApply): Promise<AppliedTree>;
  assignSamples(body: AssignSamples): Promise<{ assigned: number; skipped: number }>;
  sampleLabels(projectId?: string): Promise<Record<string, Label[]>>;
};

export function describeAnnotationError(error: unknown): string {
  if (typeof error === 'object' && error !== null && 'error' in error && 'detail' in error) {
    const code = typeof error.error === 'string' ? error.error : 'REQUEST_FAILED';
    const cacheErrors: Record<string, string> = {
      SEGMENTATION_INCOMPATIBLE: '分割格式或算法不兼容，请显式重新准备。',
      SEGMENTATION_CORRUPT: '分割产物损坏，未自动重新计算。',
      SEGMENTATION_STALE: '分割或源内容已变化，请核查后显式重新准备。',
      CACHE_UNAVAILABLE: '分割存储暂不可用，原标注保持不变。',
      CACHE_MEMORY_BUDGET: '分割或编辑内存预算不足，原标注与历史保持不变。',
      CACHE_DISK_BUDGET: '分割缓存磁盘预算不足，未提交新结果。',
    };
    if (cacheErrors[code]) return `${code}：${cacheErrors[code]}`;
    const detail = typeof error.detail === 'string' ? error.detail : '标注请求失败';
    const context = 'context' in error && error.context && typeof error.context === 'object' && Object.keys(error.context).length
      ? `\n${JSON.stringify(error.context, null, 2)}` : '';
    return `${code}：${detail}${context}`;
  }
  return error instanceof Error ? error.message : typeof error === 'string' ? error : '标注请求失败，请检查引擎状态。';
}
