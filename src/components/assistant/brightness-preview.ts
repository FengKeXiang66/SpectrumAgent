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
  // Match the probe's evenly spaced original-image coordinates (ties to even).
  const positions = (size:number, count:number) => Array.from({length:count}, (_,i)=>{
    const x = i*(size-1)/Math.max(1,count-1);
    return x%1===0.5 ? 2*Math.round(x/2) : Math.round(x);
  });
  return {columns,rows,aspect:probe.width / grid.height,values,gray,width:probe.width,height:grid.height,
    x:positions(probe.width,columns),y:positions(grid.height,rows)};
}

export function paintBrightness(grid: NonNullable<ReturnType<typeof decodeBrightness>>,
    threshold: number, rgba: Uint8ClampedArray, crop:Record<string,number>={}) {
  let kept = 0;
  for (let i = 0; i < grid.values.length; i++) {
    const v = grid.values[i];
    const x=grid.x[i%grid.columns], y=grid.y[Math.floor(i/grid.columns)];
    const keep = x >= (crop.left_min ?? 0) && x < grid.width-(crop.right_min ?? 0)
      && y >= (crop.top_min ?? 0) && y < grid.height-(crop.bottom_min ?? 0)
      && Number.isFinite(v) && v > threshold;
    if (keep) kept++;
    rgba[4*i] = rgba[4*i+1] = rgba[4*i+2] = keep ? grid.gray[i] : 0;
    rgba[4*i+3] = 255;
  }
  return kept / grid.values.length;
}
