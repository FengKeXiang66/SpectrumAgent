import type { SamCandidate } from './types.ts';

// Review hints only: predicted IoU is not a calibrated probability of correctness.
export function candidateWarnings(candidate: SamCandidate): string[] {
  const warnings: string[] = [];
  if (candidate.edge_trim && candidate.edge_trim.radius > 0) {
    if (!candidate.pixel_count) warnings.push('去边后没有可标注像素，请减小宽度或关闭自动去边。');
    else if (candidate.pixel_count < candidate.edge_trim.original_pixels * .25) warnings.push('去边后保留不足原选区的 25%，请核对小物体或细长区域。');
  }
  if (candidate.predicted_iou < .8) warnings.push('轮廓预测分数偏低，请核对边界或补点。');
  if ((candidate.component_count ?? 0) > 1) {
    warnings.push(`包含 ${candidate.component_count} 个不连通区域，请核对是否混入其他物体。`);
  }
  if ((candidate.image_fraction ?? 0) > .5) warnings.push('选区超过半张图，请核对是否选中了背景。');
  return warnings;
}
