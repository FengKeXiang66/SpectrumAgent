import type { Pixel, SampleRun } from '../types.ts';

export type BrushMode = 'target' | 'background' | 'erase';
export type BandBrush = {
  mode: BrushMode; radius: number; runs: SampleRun[];
  begin(): void;
  commit(stroke: BrushStroke): void;
};

export const MAX_PIXELS = 32768;
export const brushColors = { target: '#ff3f87', background: '#f9dc33', erase: '#ffffff' };

// Interpolate between pointer events in image coordinates. Each disk is a
// sequence of clipped, half-open scanlines shared by sampling and erasing.
export function brushRows(previous: Pixel | null, point: Pixel, radius: number, width: number, height: number,
  visit: (row:number, start:number, end:number)=>boolean) {
  const [y, x] = point;
  const [top, left] = previous ?? point;
  const steps = Math.max(Math.abs(y-top), Math.abs(x-left), 1);
  for (let i = 1; i <= steps; i++) {
    const cy = Math.round(top+(y-top)*i/steps), cx = Math.round(left+(x-left)*i/steps);
    for (let row = Math.max(0, cy-radius); row <= Math.min(height-1, cy+radius); row++) {
      const dx = Math.floor(Math.sqrt(radius**2 - (row-cy)**2));
      if (!visit(row, Math.max(0, cx-dx), Math.min(width, cx+dx+1))) return;
    }
  }
}

// Use source pixel centers for both the displayed footprint and the wire runs.
export class BrushStroke {
  readonly pixels = new Set<number>();
  readonly width: number;
  readonly height: number;
  readonly radius: number;
  readonly mode: BrushMode;
  private last: Pixel | null = null;

  constructor(brush: BandBrush, width: number, height: number) {
    this.width = width;
    this.height = height;
    this.radius = brush.radius;
    this.mode = brush.mode;
  }

  extend(point: Pixel | null) {
    const previous = this.last;
    this.last = point;
    if (!point || this.pixels.size > MAX_PIXELS) return; // No connecting across an excursion outside the image.
    brushRows(previous, point, this.radius, this.width, this.height, (row, start, end) => {
      for (let col = start; col < end; col++) {
        this.pixels.add(row*this.width+col);
        if (this.pixels.size > MAX_PIXELS) return false;
      }
      return true;
    });
  }
}

export function paintSamples(ctx: CanvasRenderingContext2D, brush: BandBrush, stroke: BrushStroke | undefined,
  pointer: Pixel | null, scale: number) {
  ctx.save();
  ctx.globalAlpha = .76;
  for (const [row, col, length] of brush.runs) {
    ctx.fillStyle = length > 0 ? brushColors.target : brushColors.background;
    ctx.fillRect(col, row, Math.abs(length), 1);
  }
  if (stroke) {
    ctx.fillStyle = brushColors[stroke.mode];
    for (const key of stroke.pixels) ctx.fillRect(key % stroke.width, Math.floor(key / stroke.width), 1, 1);
  }
  if (pointer) {
    ctx.beginPath();
    ctx.arc(pointer[1]+.5, pointer[0]+.5, brush.radius+.5, 0, Math.PI*2);
    ctx.strokeStyle = '#142432'; ctx.lineWidth = 3/scale; ctx.stroke();
    ctx.strokeStyle = brushColors[brush.mode]; ctx.lineWidth = 1.5/scale; ctx.stroke();
  }
  ctx.restore();
}

export function mergeStroke(runs: SampleRun[], stroke: BrushStroke): SampleRun[] {
  const pixels = new Map<number, number>();
  for (const [row, col, length] of runs) {
    const start = row*stroke.width+col;
    for (let i = 0; i < Math.abs(length); i++) pixels.set(start+i, Math.sign(length));
  }
  for (const key of stroke.pixels) {
    if (stroke.mode === 'erase') pixels.delete(key);
    else pixels.set(key, stroke.mode === 'target' ? 1 : -1);
  }
  if (stroke.pixels.size > MAX_PIXELS || pixels.size > MAX_PIXELS) {
    throw new Error('笔画未加入。采样最多 32768 个像素，请缩小笔刷或清除部分笔画。');
  }
  const result: SampleRun[] = [];
  for (const key of [...pixels.keys()].sort((a, b) => a-b)) {
    const y = Math.floor(key/stroke.width), x = key%stroke.width, sign = pixels.get(key)!;
    const last = result.at(-1);
    if (last && last[0] === y && last[1]+Math.abs(last[2]) === x && Math.sign(last[2]) === sign) {
      last[2] += sign;
    } else result.push([y, x, sign]);
  }
  // Even at the maximum image dimensions these runs fit the 64 KiB desktop request.
  if (result.length > 2000) throw new Error('笔画未加入。采样区间超过 2000 段，请减少零散笔画。');
  return result;
}
