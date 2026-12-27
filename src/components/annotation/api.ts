import { invoke } from '@tauri-apps/api/core';
import { parseSuperpixelView } from './types.ts';
import type { AnnotationApi, AnnotationRequest, DiffuseOptions, EditAction, Geometry, LabelBody, SaveOptions, Seed, SuperpixelOptions } from './types.ts';
import type { AssignSamples, ImportTreeScope, ImportTreeApply, LabelPatch, MergeLabels, MappingRequest, MappingResponse } from './types.ts';

// Explicit projections: view-only state (including time estimates) cannot leak
// into IPC even if a caller passes an object with additional runtime properties.
export const requests = {
  getSuperpixels: (id: string): AnnotationRequest => ({ op: 'get_superpixels', id }),
  superpixels: (id: string, p: SuperpixelOptions = {}): AnnotationRequest => ({ op: 'superpixels', id,
    ...(p.n_segments !== undefined ? { n_segments: p.n_segments } : {}),
    ...(p.compactness !== undefined ? { compactness: p.compactness } : {}),
    ...(p.pca_components !== undefined ? { pca_components: p.pca_components } : {}),
    ...(p.force !== undefined ? { force: p.force } : {}) }),
  diffuse: (id: string, seed: Seed, p: DiffuseOptions = {}): AnnotationRequest => ({ op: 'diffuse', id, seed: promptBody(seed),
    ...(p.threshold !== undefined ? { threshold: p.threshold } : {}),
    ...(p.queue_min_similarity !== undefined ? { queue_min_similarity: p.queue_min_similarity } : {}) }),
  regions: (id: string, geometry: Geometry, action: EditAction, labelId?: string): AnnotationRequest => ({ op: 'regions', id, geometry: geometryBody(geometry), action,
    ...(labelId !== undefined ? { label_id: labelId } : {}) }),
  undo: (id: string): AnnotationRequest => ({ op: 'undo', id }),
  working: (id: string): AnnotationRequest => ({ op: 'working', id }),
  validate: (id: string): AnnotationRequest => ({ op: 'validate', id }),
  save: (id: string, p: SaveOptions = {}): AnnotationRequest => ({ op: 'save', id, ...(p.note !== undefined ? { note: p.note } : {}) }),
  current: (id: string): AnnotationRequest => ({ op: 'current', id }),
  projects: (): AnnotationRequest => ({ op: 'projects' }),
  labels: (projectId: string): AnnotationRequest => ({ op: 'labels', project_id: projectId }),
  addLabel: (body: LabelBody): AnnotationRequest => {
    const project_id = body.project_id;
    if ('from_catalog' in body) return { op: 'add_label', body: { project_id, from_catalog: body.from_catalog, codes: body.codes } };
    if ('schema' in body) {
      const s = body.schema;
      return { op: 'add_label', body: { project_id, schema: { name: s.name, tree_path: s.tree_path, field_type: s.field_type,
        ...(s.unit !== undefined ? { unit: s.unit } : {}), ...(s.config !== undefined ? { config: s.config } : {}) } } };
    }
    if ('code' in body) return { op: 'add_label', body: { project_id, code: body.code, name: body.name, tree_path: body.tree_path, color_hex: body.color_hex,
      ...(body.shortcut_key !== undefined ? { shortcut_key: body.shortcut_key } : {}),
      ...(body.is_background !== undefined ? { is_background: body.is_background } : {}) } };
    return { op: 'add_label', body: { project_id, name: body.name, color_hex: body.color_hex } };
  },
  catalog: (): AnnotationRequest => ({ op: 'catalog' }),
  patchLabel: (labelId: string, body: LabelPatch): AnnotationRequest => ({ op: 'patch_label', label_id: labelId, body: {
    ...(body.name !== undefined ? { name: body.name } : {}), ...(body.color_hex !== undefined ? { color_hex: body.color_hex } : {}),
    ...(body.shortcut_key !== undefined ? { shortcut_key: body.shortcut_key } : {}), ...(body.tree_path !== undefined ? { tree_path: body.tree_path } : {}) } }),
  deleteLabel: (labelId: string, onlyUnused = false): AnnotationRequest => ({ op: 'delete_label', label_id: labelId, confirm: true,
    ...(onlyUnused ? { only_unused: true } : {}) }),
  mergeLabels: (body: MergeLabels): AnnotationRequest => ({ op: 'merge_labels', body: { source_id: body.source_id, target_id: body.target_id } }),
  importTreePreview: (body: ImportTreeScope): AnnotationRequest => ({ op: 'import_tree_preview', body: treeScope(body) }),
  folderContext: (project_id:string):AnnotationRequest => ({op:'folder_context',body:{project_id}}),
  folderUndo: (project_id:string,batch_id:string):AnnotationRequest => ({op:'folder_undo',body:{project_id,batch_id}}),
  importTreeApply: (body: ImportTreeApply): AnnotationRequest => ({ op: 'import_tree_apply', body: {
    ...treeScope(body), preview_token:body.preview_token } }),
  assignSamples: (body: AssignSamples): AnnotationRequest => ({ op: 'assign_samples', body: { project_id: body.project_id,
    cube_ids: [...body.cube_ids], label_id: body.label_id, source: body.source } }),
  sampleLabels: (projectId?: string): AnnotationRequest => ({ op: 'sample_labels', ...(projectId !== undefined ? { project_id: projectId } : {}) }),
};

function treeScope(body: ImportTreeScope): ImportTreeScope {
  return { project_id: body.project_id, root: body.root, cube_ids:[...body.cube_ids],
    ...(body.rules ? {rules:body.rules.map(({directory,name,label_id,same_class,exclude})=>
      ({directory,name,label_id,same_class,exclude}))} : {}), ...(body.mode ? {mode:body.mode}:{}), ...(body.depth !== undefined ? { depth: body.depth } : {}) };
}

function promptBody(seed: Seed): Seed {
  if ('point' in seed) return { point: [seed.point[0], seed.point[1]] };
  if ('box' in seed) return { box: [seed.box[0], seed.box[1], seed.box[2], seed.box[3]] };
  return { doodle: seed.doodle.map(([line, sample]) => [line, sample]) };
}
function geometryBody(geometry: Geometry): Geometry {
  if ('erase_runs' in geometry) return { erase_runs: geometry.erase_runs.map(([row,col,n])=>[row,col,n]), revision:geometry.revision };
  return 'superpixels' in geometry ? { superpixels: [...geometry.superpixels] } : { polygon: geometry.polygon.map(([line, sample]) => [line, sample]) };
}

export type InvokeAnnotation = <T>(command: string, args: { request: AnnotationRequest }) => Promise<T>;
export function annotationClient(send: InvokeAnnotation = invoke): AnnotationApi {
  // The only annotation invoke in the frontend. No URL/port/token parameters.
  const forward = <T>(request: AnnotationRequest) => send<T>('annotations_forward', { request });
  return {
    bandInfo: (id, project_id) => forward({ op: 'band_selection', id, body: { action: 'info', project_id } }),
    bandAnalysis: (id, body) => forward({ op: 'band_selection', id, body }),
    bandReuse: (id, body) => forward({ op: 'band_selection', id, body: { ...body, action: 'reuse' } }),
    bandPreview: (id, body) => forward({ op: 'band_selection', id, body: { ...body, action: 'preview' } }),
    bandApply: (id, body) => forward({ op: 'band_selection', id, body: { ...body, action: 'apply' } }),
    samStatus: () => forward({ op: 'sam_status' }),
    samView: (id, body) => forward({ op: 'sam_view', id, body: { ...body, bands: [...body.bands] } }),
    samPredict: (id, body) => forward({ op: 'sam_predict', id, body }),
    samTrim: (id, body) => forward({ op: 'sam_trim', id, body }),
    samAccept: (id, body) => forward({ op: 'sam_accept', id, body }),
    samReject: (id, candidate_ref) => forward({ op: 'sam_reject', id, body: { candidate_ref } }),
    getSuperpixels: async id => parseSuperpixelView(await forward(requests.getSuperpixels(id)), id),
    superpixels: (id, p) => forward(requests.superpixels(id, p)),
    diffuse: (id, seed, p) => forward(requests.diffuse(id, seed, p)),
    regions: (id, geometry, action, labelId) => forward(requests.regions(id, geometry, action, labelId)),
    imageClass: (id, revision, previous, label_id) => forward({op:'image_class',id,body:{revision, previous, label_id}}),
    undo: id => forward(requests.undo(id)), working: id => forward(requests.working(id)),
    validate: id => forward(requests.validate(id)), save: (id, p) => forward(requests.save(id, p)),
    current: id => forward(requests.current(id)),
    export: (id, format) => forward({op:'export',id,format}),
    projects: () => forward(requests.projects()), labels: id => forward(requests.labels(id)),
    ensureLabels: (project_id, names) => forward({ op: 'add_label', body: { project_id, names } }),
    addLabel: body => forward(requests.addLabel(body)), catalog: () => forward(requests.catalog()),
    patchLabel: (id, body) => forward(requests.patchLabel(id, body)), deleteLabel: (id, onlyUnused) => forward(requests.deleteLabel(id, onlyUnused)),
    mergeLabels: body => forward(requests.mergeLabels(body)), importTreePreview: body => forward(requests.importTreePreview(body)),
    folderContext: project => forward(requests.folderContext(project)),
    folderMapping: <T extends MappingRequest>(body:T) => forward<MappingResponse<T>>({op:'folder_mapping',body}),
    folderUndo: (project,batch) => forward(requests.folderUndo(project,batch)),
    importTreeApply: body => forward(requests.importTreeApply(body)), assignSamples: body => forward(requests.assignSamples(body)),
    sampleLabels: id => forward(requests.sampleLabels(id)),
  };
}
export const annotations = annotationClient();

export type SummaryItem = { cube_id: string; filename: string; issues: string[]; revision: number;
  overwrite: boolean; classes: Record<string, number>; regions: number; ignored: string[]; uncertain: number; prefilled?: number };
export type SaveSummary = { operation: string | null; items: SummaryItem[] };
export type SaveReceipt = { cube_id: string; saved?: import('./types.ts').Saved; error?: string };
export const publication = {
  summary: (id: string, cube_ids: string[], note: string, includeContours = false, batchRef?: string, narrow = false) => invoke<SaveSummary>('annotations_forward',
    { request: { op: 'auto_summary', id, body: { cube_ids, note: note || null,
      ...(includeContours ? {include_suggestions:true} : {}), ...(batchRef ? {batch_ref:batchRef} : {}),
      ...(narrow && batchRef ? {narrow_to_ready:true} : {}) } } }),
  cancel: (id: string, cancel_operation: string) => invoke('annotations_forward',
    { request: { op: 'auto_summary', id, body: { cancel_operation } } }),
  submit: async (id: string, summary: SaveSummary) => {
    const receipt = await invoke<{operation:string;results: SaveReceipt[]}>('annotations_forward',
    { request: { op: 'auto_submit', id, body: { operation: summary.operation,
      revisions: Object.fromEntries(summary.items.map(item => [item.cube_id, item.revision])) } } });
    const ids=new Set(receipt.results.map(row=>row.cube_id));
    if (receipt.operation!==summary.operation || receipt.results.length!==summary.items.length ||
        summary.items.some(item=>!ids.has(item.cube_id)) ||
        receipt.results.some(row=>
          (row.saved && (row.saved.cube_id!==row.cube_id || !row.saved.id))))
      throw new Error('保存回执与本次操作不一致');
    return receipt;
  },
};
