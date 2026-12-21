import { invoke } from '@tauri-apps/api/core';
import type { PurificationSummary } from './auto-api.ts';
import type { SampleRun } from './types.ts';

export const assignmentNames = {
  folder:'按文件夹名称', folder_spectral:'文件夹＋光谱辅助', manual:'手动指定类别',
  archive:'归档模型', reference:'参考谱匹配', joint:'参考谱与归档模型',
};
export type SchemeSource = keyof typeof assignmentNames;
type Operator = 'single' | 'ratio' | 'normalized_difference';
export type IndexParams = {
  operator: Operator; unit: 'index' | 'nm'; bands: number[]; threshold: number | null;
  polarity: 'dark' | 'bright'; min_area: number; components: 'all' | 'largest'; fill: boolean;
  tolerance_nm?: number; sigma?: number; opening?: number; closing?: number; floor_fraction?: number;
  exclude_border?: boolean; [key: string]: unknown;
};
export type Calibration = {
  basis: string; assumptions: string; examples: string[];
  condition_hash?: string;
  images?: { cube_id: string; source_hash: string; profile_hash: string }[];
  trial_images?: Calibration['images'];
};
export type Scheme = {
  id: string; version: number; name: string; class_source: string;
  based_on?: string;
  recommended_single?: boolean;
  steps: { id: string; version: string; params: Record<string, unknown> }[];
  calibration?: Calibration | null;
};
export type SchemeCatalog = {
  schemes: Scheme[]; sam_available: boolean;
  capabilities: { id: string; version: string; name?: string }[];
};
export type Compatibility = { index: number; compatible: boolean; failed: number; condition_hash?: string;
  issues: { cube_id: string; reason: string }[] };
export type Probe = {
  candidates: { bands: number[]; operator: Operator; polarity: 'bright' | 'dark'; threshold: number;
    score: number; snr: number | null; saturation: number | null; zero_fraction: number }[];
  notes: string[]; calibration: Calibration;
};
export type Trial = {
  results: { before_png?:string; purification?:PurificationSummary; index: number; cube_id: string; issue?: string; png_base64?: string; count?: number;
    pixels?: number; fraction?: number; elapsed_ms?: number; cached?: boolean; threshold?: number }[];
  calibration: Calibration;
};
type Scope = { reference_id?:string; project_id: string; cube_ids: string[]; class_source: SchemeSource;
  references_available: boolean; single_object: boolean; edge_trim_radius: number; min_pixels: number };
type SchemeRequest = { project_id: string; action: 'catalog' }
  | { project_id: string; action: 'probe'; cube_ids: string[]; brushes?: Record<string, SampleRun[]> }
  | (Scope & { action: 'check' | 'compare'; schemes: Scheme[] });

function read<T>(id: string, body: SchemeRequest) {
  return invoke<T>('annotations_forward', { request: { op: 'scheme_preview', id, body } });
}

export const schemes = {
  catalog: (id: string, project_id: string) => read<SchemeCatalog>(id, { project_id, action: 'catalog' }),
  check: (id: string, scope: Scope, items: Scheme[]) =>
    read<{ checks: Compatibility[] }>(id, { ...scope, action: 'check', schemes: items }),
  probe: (id: string, project_id: string, cube_ids: string[], runs?: SampleRun[]) =>
    read<Probe>(id, { project_id, action: 'probe', cube_ids, ...(runs ? { brushes: { [id]: runs } } : {}) }),
  compare: (id: string, scope: Scope, items: Scheme[]) =>
    read<Trial>(id, { ...scope, action: 'compare', schemes: items }),
};

export type TargetBrush = {cube_id:string; configuration:string; runs:SampleRun[]};
export type PurificationSource = 'interior'|'brush'|'samples';

export function purificationPlan(source:PurificationSource, brush?:TargetBrush):Scheme {
  const params = source==='brush' ? {source,...brush} : {source};
  return {id:'sam_purify',name:'SAM + 光谱提纯',version:1,class_source:'folder_spectral',
    steps:['sam_grid','sam_amg','sam_purify','folder_spectral'].map(id=>({
      id,version:'1',params:id==='sam_purify'?params:{},
    }))};
}

export const operators: Record<Operator, string> = {
  single: '单波段', ratio: '比值', normalized_difference: '归一化差值',
};

export function withSource(scheme: Scheme, source: SchemeSource): Scheme {
  return { ...scheme, class_source: source, steps: scheme.steps.map((step, i) =>
    i === 3 ? { ...step, id: source } : step) };
}

export function probeLabel(item: Probe['candidates'][number]) {
  return operators[item.operator] + ' ' + item.bands.map(i => '#' + i).join('、') +
    ' · ' + (item.polarity === 'dark' ? '暗' : '亮') + ' · 阈值 ' + Number(item.threshold.toPrecision(5));
}

export function probeStats(item: Probe['candidates'][number]) {
  const pct = (value: number | null) => value == null ? '未知' : (value * 100).toFixed(1) + '%';
  return '可分性 ' + item.score.toFixed(2) + ' · 信噪比 ' + (item.snr?.toFixed(2) ?? '未知') +
    ' · 饱和 ' + pct(item.saturation) + ' · 零值 ' + pct(item.zero_fraction);
}
