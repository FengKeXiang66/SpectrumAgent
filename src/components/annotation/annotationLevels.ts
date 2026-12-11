import type { Tool } from './shortcuts.ts';

export type AnnotationLevel = 'L0' | 'L1' | 'L2';
export type AssistedMethod = 'sam' | 'superpixels' | 'diffuse' | 'prompt';
export type AnnotationMode = 'manual' | 'automatic' | AssistedMethod;

export const LEVELS = [
  { id: 'L0', name: '手工', available: true, description: '手绘或多边形选区，再确认标签；橡皮可修正已有标注。' },
  { id: 'L1', name: '辅助', available: true, description: '选择 SAM、超像素或光谱扩散生成选区，再由你确认类别。' },
  { id: 'L2', name: '半自动', available: true, description: '批量生成物体选区并自动去边，可使用归档光谱模型推荐类别；逐个核对确认后保存。' },
  { id: 'L3', name: '自动+抽检', available: false, description: '自动生成区域和类别并供人工核对，尚未开放。' },
  { id: 'L4', name: '自动闭环', available: false, description: '自动标注与反馈闭环，尚未开放。' },
] as const;

export const ASSISTED_METHODS: { id: AssistedMethod; name: string }[] = [
  { id: 'sam', name: 'SAM 智能选物' }, { id: 'superpixels', name: '超像素' },
  { id: 'diffuse', name: '光谱扩散' }, { id: 'prompt', name: '扩散提示' },
];

export function modeTools(mode: AnnotationMode): Tool[] {
  if (mode === 'automatic') return [];
  if (mode === 'manual') return ['brush', 'polygon', 'erase'];
  if (mode === 'superpixels') return ['click', 'erase'];
  if (mode === 'prompt') return ['diffuse', 'brush', 'erase'];
  return ['diffuse', 'erase'];
}

export function modeToolName(mode: AnnotationMode, tool: Tool): string {
  if (tool === 'diffuse') return mode === 'sam' ? 'SAM 选物' : mode === 'prompt' ? '选区提示' : '扩散选区';
  if (tool === 'brush') return mode === 'prompt' ? '涂鸦提示' : '手绘选区';
  return { polygon: '多边形', erase: '橡皮', click: '超像素点选' }[tool];
}
