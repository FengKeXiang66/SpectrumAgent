import type { ForegroundProbe } from './api';

export function decodeBrightness(probe: ForegroundProbe) {
  const grid = probe.brightness_preview;
  const q = probe.brightness_quantiles;
  if (!grid || !q || !probe.width || !(grid.height > 0)) return null;
  const { columns } = grid;
  const { rows } = probe;
  if (!Number.isInteger(columns) || columns < 1 || columns > 512 ||
      !Number.isInteger(rows) || rows < 1 || rows > 128 || grid.f64le.length > 700000) return null;
  let bytes: Uint8Array;
  try {
    bytes = Uint8Array.from(atob(grid.f64le), c => c.charCodeAt(0));
  } catch { return null; }
  if (bytes.length !== rows * columns * 8) return null;
  const view = new DataView(bytes.buffer);
  const values = Float64Array.from({length:rows * columns}, (_,i) => view.getFloat64(i * 8,true));
  const span = q.p995 - q.p02;
  const gray = Uint8ClampedArray.from(values, v => span > 0
    ? 40 + 215 * Math.max(0, (v - q.p02) / span) : 180);
  return {columns,rows,aspect:probe.width / grid.height,values,gray};
}

export function paintBrightness(grid: NonNullable<ReturnType<typeof decodeBrightness>>,
    threshold: number, rgba: Uint8ClampedArray) {
  let kept = 0;
  for (let i = 0; i < grid.values.length; i++) {
    const v = grid.values[i];
    const keep = Number.isFinite(v) && v > threshold;
    if (keep) kept++;
    rgba[4*i] = rgba[4*i+1] = rgba[4*i+2] = keep ? grid.gray[i] : 0;
    rgba[4*i+3] = 255;
  }
  return kept / grid.values.length;
}
