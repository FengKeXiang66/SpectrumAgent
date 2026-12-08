export const EXPORT_FILES = ['data.csv', 'data.npz', 'data.mat', 'processed_cube.img', 'processed_cube.hdr',
  'meta.json', 'manifest.json', 'region_map.npz', 'row_missing.npz', 'fitted_states.json'] as const;
export type ExportFilename = typeof EXPORT_FILES[number];
export type ExportManifest = { export_id:string; scope:'table'|'full_cube'; format:'csv'|'npz'|'mat'|'envi';
  files:{filename:ExportFilename;bytes:number;sha256:string}[] };
export function exportFilenames(manifest:ExportManifest):ExportFilename[] {
  const names = manifest.files.map(file=>file.filename);
  if (names.some(name=>!EXPORT_FILES.includes(name))) throw new Error('导出清单包含不支持的文件名');
  return [...new Set([...names, 'manifest.json' as const])];
}
