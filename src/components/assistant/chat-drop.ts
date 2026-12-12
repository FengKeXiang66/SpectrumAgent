export const MAX_DROPPED_PATHS = 20;

export function sanitizeDroppedPaths(paths: readonly string[]) {
  const unique = new Set<string>();
  let rejected = 0;
  for (const raw of paths) {
    const path = raw.trim();
    if (!path || /["\r\n]/.test(raw)) rejected++;
    else unique.add(path);
  }
  return {
    paths: [...unique].slice(0, MAX_DROPPED_PATHS),
    rejected,
    truncated: Math.max(0, unique.size - MAX_DROPPED_PATHS),
  };
}

export function formatDroppedPaths(existing: string, paths: readonly string[]): string {
  if (!paths.length) return existing;
  const quoted = paths.map(path => `"${path}"`).join(' ');
  if (existing.trim()) return (existing.trimEnd() + ' ' + quoted).trimStart();
  if (paths.every(path => /\.csv$/i.test(path))) return '导入并检查 CSV ' + quoted;
  if (paths.every(path => /\.(npz|mat)$/i.test(path))) return '检查光谱文件 ' + quoted;
  const basename = paths[0].split(/[\\/]/).pop() ?? '';
  if (paths.length === 1 && (/\.hdr$/i.test(basename) || !basename.includes('.')))
    return '导入路径 ' + quoted + ' 下的数据';
  return quoted;
}

export function isDropInside(
  position: {x: number; y: number},
  rect: {left: number; top: number; right: number; bottom: number},
  scaleFactor = 1,
): boolean {
  const scale = scaleFactor > 0 && Number.isFinite(scaleFactor) ? scaleFactor : 1;
  const x = position.x / scale;
  const y = position.y / scale;
  return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
}
