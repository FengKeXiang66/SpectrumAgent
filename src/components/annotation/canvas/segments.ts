import type { Blocks, EditAction, Label, SegmentsMap } from '../types.ts';

export type DecodedSegments = { ids: Uint16Array; shape: [number, number]; bounds: Uint32Array };

// The bytes come only from a full-resolution, unscaled RGB id PNG.
export function decodeSegments(rgba: Uint8ClampedArray, map: SegmentsMap): DecodedSegments {
  const [lines, samples] = map.shape;
  if (rgba.length !== lines * samples * 4) throw new Error('超像素 id 图尺寸不一致。');
  const ids = new Uint16Array(lines * samples), counts = new Uint32Array(map.counts.length);
  // Store half-open pixel bounds alongside the verified IDs. This costs
  // sixteen bytes per segment, independent of the image resolution.
  const bounds = new Uint32Array(counts.length * 4);
  for (let i = 0; i < ids.length; i++) {
    const id = rgba[4 * i] + 256 * rgba[4 * i + 1];
    if (id >= counts.length) throw new Error('超像素 id 超出块范围。');
    ids[i] = id;
    const x = i % samples, y = Math.floor(i / samples), at = 4 * id;
    if (counts[id]++ === 0) {
      bounds[at] = x; bounds[at + 1] = y; bounds[at + 2] = x + 1;
    } else {
      if (x < bounds[at]) bounds[at] = x;
      if (x >= bounds[at + 2]) bounds[at + 2] = x + 1;
    }
    bounds[at + 3] = y + 1;
  }
  if (map.counts.some((count, id) => count !== counts[id])) throw new Error('超像素 id 图像素计数不一致。');
  return { ids, shape: map.shape, bounds };
}

export function overlayBounds({ bounds, shape: [height, width] }: DecodedSegments, ids: Iterable<number>) {
  let x = width, y = height, right = 0, bottom = 0;
  for (const id of ids) {
    const at = id * 4;
    if (!bounds[at + 3]) continue;
    x = Math.min(x, bounds[at]); y = Math.min(y, bounds[at + 1]);
    right = Math.max(right, bounds[at + 2]); bottom = Math.max(bottom, bounds[at + 3]);
  }
  return right > x ? { x, y, width: right - x, height: bottom - y } : null;
}

export function hitTest(map: DecodedSegments, r: number, c: number): number | null {
  const [lines, samples] = map.shape;
  return Number.isInteger(r) && Number.isInteger(c) && r >= 0 && c >= 0 && r < lines && c < samples
    ? map.ids[r * samples + c] : null;
}

export function isBlockClick(startX: number, startY: number, x: number, y: number): boolean {
  return Math.hypot(x - startX, y - startY) <= 3;
}

export function blockAction(button: number, shiftKey: boolean): EditAction | null {
  return button === 2 ? 'erase' : button === 0 ? shiftKey ? 'uncertain' : 'confirm' : null;
}

export function blockBadge(id: number, counts: number[], blocks: Blocks, labels: Label[]): string {
  const label = blocks.label[id], purity = blocks.purity[id], count = blocks.label_count[id];
  const name = label === -1 ? '未标注' : label === -2 ? '不确定' : labels[label]?.name ?? '';
  return `块 ${id} · ${counts[id]} px · ${name}${label === -1 ? '' : ` ${purity}%`}${count >= 2 ? ` · 含 ${count} 种标记` : ''}`;
}
