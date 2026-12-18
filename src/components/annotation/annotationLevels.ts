import type { Tool } from './shortcuts.ts';

export type AnnotationLevel = 'L0' | 'L1' | 'L2';
export type AssistedMethod = 'sam' | 'superpixels' | 'diffuse' | 'prompt';
export type AnnotationMode = 'manual' | 'automatic' | 'band' | AssistedMethod;

export const ASSISTED_METHODS: { id: AssistedMethod; name: string }[] = [
  { id: 'sam', name: 'SAM 智能选物' }, { id: 'superpixels', name: '超像素' },
  { id: 'diffuse', name: '光谱扩散' }, { id: 'prompt', name: '扩散提示' },
];

export function modeTools(mode: AnnotationMode): Tool[] {
  if (mode === 'automatic' || mode === 'band') return [];
  if (mode === 'manual') return ['brush', 'polygon', 'erase'];
  if (mode === 'superpixels') return ['click', 'erase'];
  if (mode === 'prompt') return ['diffuse', 'brush', 'erase'];
  return ['diffuse', 'erase'];
}

export function modeToolName(mode: AnnotationMode, tool: Tool): string {
  if (mode === 'band') return '波段选区';
  if (tool === 'diffuse') return mode === 'sam' ? 'SAM 选物' : mode === 'prompt' ? '选区提示' : '扩散选区';
  if (tool === 'brush') return mode === 'prompt' ? '涂鸦提示' : '手绘选区';
  return { polygon: '多边形', erase: '橡皮', click: '超像素点选' }[tool];
}
