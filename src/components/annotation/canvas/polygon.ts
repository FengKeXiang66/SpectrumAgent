import type { Pixel } from '../types.ts';
import { imagePoint, type Viewport } from './viewport.ts';

// CSS-pixel dimensions stay usable at every image zoom and device pixel ratio.
export const POLYGON_VERTEX_RADIUS = 5;
export const POLYGON_CLOSE_RADIUS = 10;
export type CanvasPosition = { x: number; y: number };

function canClose(vertices: Pixel[]): boolean {
  if (vertices.length < 3) return false;
  const [a, b] = vertices;
  return vertices.some(c => (b[0]-a[0])*(c[1]-a[1]) !== (b[1]-a[1])*(c[0]-a[0]));
}

export function polygonStartHit(vertices: Pixel[], position: CanvasPosition, view: Viewport): boolean {
  if (!canClose(vertices)) return false;
  const [row, column] = vertices[0];
  return Math.hypot(position.x-(view.x+(column+.5)*view.scale),
    position.y-(view.y+(row+.5)*view.scale)) <= POLYGON_CLOSE_RADIUS;
}

export function polygonClick(vertices: Pixel[], position: CanvasPosition, view: Viewport, lines: number, samples: number):
  { kind: 'close' | 'append'; vertices: Pixel[] } | { kind: 'ignore' } {
  if (polygonStartHit(vertices, position, view)) {
    // The backend already closes the final edge. Do not duplicate the start vertex.
    return { kind: 'close', vertices: vertices.map(([row, column]) => [row, column]) };
  }
  const point = imagePoint(position.x, position.y, view, lines, samples);
  if (!point || vertices.some(([row, column]) => row === point[0] && column === point[1])) return { kind: 'ignore' };
  return { kind: 'append', vertices: [...vertices, point] };
}
