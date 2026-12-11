import type { ReviewPreview } from '../types.ts';
import type { Viewport } from './viewport.ts';

// Screen-space brackets remain legible when a large image is fitted to the window.
export function drawReviewFocus(ctx: CanvasRenderingContext2D, bounds: NonNullable<ReviewPreview['focus_bounds']>,
  view: Viewport, size: {width: number; height: number}) {
  const [r0, c0, r1, c1] = bounds;
  const left = view.x + c0 * view.scale, right = view.x + c1 * view.scale;
  const top = view.y + r0 * view.scale, bottom = view.y + r1 * view.scale;
  if (right < 0 || bottom < 0 || left > size.width || top > size.height) return;
  const x0 = Math.max(3, left - 5), y0 = Math.max(3, top - 5);
  const x1 = Math.min(size.width - 3, right + 5), y1 = Math.min(size.height - 3, bottom + 5);
  if (x1 <= x0 || y1 <= y0) return;
  const length = Math.min(18, (x1 - x0) / 3, (y1 - y0) / 3);
  ctx.save();
  ctx.lineJoin = 'round'; ctx.lineCap = 'round';
  ctx.beginPath();
  for (const [x, y, dx, dy] of [[x0,y0,1,1],[x1,y0,-1,1],[x0,y1,1,-1],[x1,y1,-1,-1]]) {
    ctx.moveTo(x + dx * length, y); ctx.lineTo(x, y); ctx.lineTo(x, y + dy * length);
  }
  ctx.strokeStyle = '#0c121a'; ctx.lineWidth = 7; ctx.stroke();
  ctx.strokeStyle = '#ffe600'; ctx.lineWidth = 3; ctx.stroke();
  ctx.font = 'bold 13px sans-serif'; ctx.textBaseline = 'middle';
  const text = '当前待标', width = ctx.measureText(text).width + 16, height = 24;
  const x = Math.max(1, Math.min(x0, size.width - width - 1));
  const preferredY = y0 >= height + 5 ? y0 - height - 4 : y1 + height + 5 < size.height ? y1 + 4 : y0 + 5;
  const y = Math.max(1, Math.min(preferredY, size.height - height - 1));
  ctx.fillStyle = '#0c121a'; ctx.fillRect(x - 1, y - 1, width + 2, height + 2);
  ctx.fillStyle = '#ffe600'; ctx.fillRect(x, y, width, height);
  ctx.fillStyle = '#0c121a'; ctx.fillText(text, x + 8, y + height / 2);
  ctx.restore();
}
