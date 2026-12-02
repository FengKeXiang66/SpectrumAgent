import type { SamCandidate } from './types.ts';

// Review hints only: predicted IoU is not a calibrated probability of correctness.
export function candidateWarnings(candidate: SamCandidate): string[] {
  const warnings: string[] = [];
  if (candidate.predicted_iou < .8) warnings.push('轮廓预测分数偏低，请核对边界或补点。');
  if ((candidate.component_count ?? 0) > 1) {
    warnings.push(`包含 ${candidate.component_count} 个不连通区域，请核对是否混入其他物体。`);
  }
  if ((candidate.image_fraction ?? 0) > .5) warnings.push('选区超过半张图，请核对是否选中了背景。');
  return warnings;
}
