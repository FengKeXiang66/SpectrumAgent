import { invoke } from '@tauri-apps/api/core';
import { open } from '@tauri-apps/plugin-dialog';
import { normalizePath } from './paths.ts';
import type { BandPreview, BandReport } from './types.ts';
import type { ImportedId, Measurement, MeasurementPreview, MeasurementScope, RelinkRequest, RelinkResult } from './types.ts';
import type { BatchDeletePreview, BatchDeleteResult, CatalogPage, DatasetRecord, DatasetTransport, DeletePreview, DeleteResult, ImportResponse, MeanSpectrum, Preview, PreviewOptions, SpectrumRegion } from './types.ts';

// One auditable exit for dataset IPC. No URL, port, method or token is accepted.
export type Request = { op: 'import'; path: string; raw: boolean; confirm_new?: boolean; project_id?: string } | ({ op: 'preview'; id: string } & PreviewOptions)
  | { op: 'spectra_mean'; id: string; region: SpectrumRegion } | { op: 'get' | 'open'; id: string }
  | { op: 'import_receipt'; path: string; raw: boolean; project_id: string }
  | { op: 'catalog'; limit: number; offset: number } | { op: 'delete_preview'; id: string }
  | { op: 'delete'; id: string; confirm: boolean; preview_token: string }
  | ({ op: 'relink' } & RelinkRequest)
  | ({ op: 'measurements'; preview?: string; declaration?: Measurement } & MeasurementScope)
  | ({ op: 'band_quality'; preview?: string; diagnose?: string; indices?: number[] } & MeasurementScope)
  | { op: 'batch_preview'; ids: string[] }
  | { op: 'batch_delete'; ids: string[]; confirm: boolean; preview_token: string }
;
export function spectraMeanRequest(id: string, region: SpectrumRegion): Request {
  return { op: 'spectra_mean', id, region: { l0: region.l0, l1: region.l1, s0: region.s0, s1: region.s1,
    ...(region.raw === undefined ? {} : { raw: region.raw }) } };
}
export function previewRequest(id: string, selection: number | PreviewOptions): Request {
  const options = typeof selection === 'number' ? { band: selection } : selection;
  return { op: 'preview', id,
    ...(options.band !== undefined ? { band: options.band } : {}),
    ...(options.bands !== undefined ? { bands: options.bands } : {}),
    ...(options.stretch !== undefined ? { stretch: options.stretch } : {}),
    ...(options.size !== undefined ? { size: options.size } : {}) };
}
function forward<T>(request: Request): Promise<T> {
  return invoke<T>('datasets_forward', { request });
}

export function datasetClient(chooseDirectories: DatasetTransport['chooseDirectories'], send: typeof forward = forward): DatasetTransport {
  return {
    chooseDirectories,
    bandPreview: scope => send<BandPreview>({ op: 'band_quality', ...scope }),
    diagnoseBands: (scope, preview, diagnose) => send<BandReport>({ op: 'band_quality', ...scope, preview, diagnose }),
    saveBands: (scope, preview, indices) => send<{ changed: number }>({ op: 'band_quality', ...scope, preview, indices }),
    measurements: scope => send<MeasurementPreview>({ op: 'measurements', ...scope }),
    confirmMeasurements: (scope, preview, declaration) =>
      send<{ saved: number; conflicts: number }>({ op: 'measurements', ...scope, preview, declaration }),
    chooseSource: directory => open({ directory, multiple: false, title: directory ? '选择移动后的对应目录' : '定位同名头文件',
      ...(directory ? {} : { filters: [{ name: '光谱头文件', extensions: ['hdr', 'json', 'txt'] }] }) }),
    relink: request => send<RelinkResult>({ op: 'relink', ...request, path: normalizePath(request.path) }),
    get: id => send<DatasetRecord>({ op: 'get', id }),
    open: id => send<DatasetRecord>({ op: 'open', id }),
    importReceipt: (path, raw, projectId) => send<{ datasets: ImportedId[] }>({
      op: 'import_receipt', path: normalizePath(path), raw, project_id: projectId,
    }),
    importDirectory: (path, raw, confirmNew, projectId) => send<ImportResponse>({ op: 'import', path: normalizePath(path), raw,
      ...(confirmNew === undefined ? {} : { confirm_new: confirmNew }),
      ...(projectId === undefined ? {} : { project_id: projectId }) }),
    catalog: (limit = 100, offset = 0) => send<CatalogPage>({ op: 'catalog', limit, offset }),
    deletePreview: id => send<DeletePreview>({ op: 'delete_preview', id }),
    delete: (id, previewToken, confirm) => send<DeleteResult>({ op: 'delete', id, confirm, preview_token: previewToken }),
    batchDeletePreview: ids => send<BatchDeletePreview>({ op: 'batch_preview', ids }),
    batchDelete: (ids, previewToken, confirm) => send<BatchDeleteResult>({ op: 'batch_delete', ids, confirm, preview_token: previewToken }),
    preview: (id, selection) => send<Preview>(previewRequest(id, selection)),
    spectraMean: (id, region) => send<MeanSpectrum>(spectraMeanRequest(id, region)),
  };
}

async function chooseDataPaths(directory: boolean) {
  const result = await open({ directory, multiple: true, filters: [{ name: '光谱图像', extensions: ['hdr', 'img', 'spe', 'raw', 'bin', 'dat', 'bil', 'bsq', 'bip', 'json', 'txt'] }] });
  return result === null ? null : Array.isArray(result) ? result : [result];
}

export const datasets = {
  ...datasetClient(() => chooseDataPaths(true)),
  chooseFiles: () => chooseDataPaths(false),
};
