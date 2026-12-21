import type { Pixel, EraseRun } from '../types.ts';
import { brushRows } from './bandBrush.ts';

// Keep the union of all dabs as disjoint intervals. Retracing a stroke
// must not bring back pixels when the canvas uses an even-odd clip.
export class EraserStroke {
  private readonly spans = new Map<number, [number, number][]>();
  private last: Pixel | null = null;
  private readonly width: number;
  private readonly height: number;
  readonly radius: number;

  constructor(radius: number, width: number, height: number) {
    this.radius = radius;
    this.width = width;
    this.height = height;
  }

  extend(point: Pixel | null) {
    const previous = this.last;
    this.last = point;
    if (!point || (previous && previous[0] === point[0] && previous[1] === point[1])) return;
    brushRows(previous, point, this.radius, this.width, this.height, (row, start, end) => {
      const spans = this.spans.get(row);
      if (!spans) {
        this.spans.set(row, [[start,end]]);
        return true;
      }
      let i = 0;
      while (i < spans.length && spans[i][1] < start) i++;
      let j = i;
      while (j < spans.length && spans[j][0] <= end) {
        start = Math.min(start, spans[j][0]);
        end = Math.max(end, spans[j][1]);
        j++;
      }
      spans.splice(i, j-i, [start,end]);
      return true;
    });
  }

  clip(ctx: CanvasRenderingContext2D) {
    ctx.beginPath();
    ctx.rect(0, 0, this.width, this.height);
    for (const [row, spans] of this.spans)
      for (const [start, end] of spans) ctx.rect(start, row, end-start, 1);
    ctx.clip('evenodd');
  }

  runs(): EraseRun[] {
    const result: EraseRun[] = [];
    for (const row of [...this.spans.keys()].sort((a,b)=>a-b))
      for (const [start,end] of this.spans.get(row)!) result.push([row,start,end-start]);
    return result;
  }
}
