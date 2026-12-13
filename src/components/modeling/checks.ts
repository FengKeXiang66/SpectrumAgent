import type { CurrentMember } from '../preprocess/current.ts';
import type { PreflightBody } from './api.ts';

export function regressionCheck(n: number, ratio: number, strategy: 'kfold' | 'loo', folds: number, lv: string) {
  if (n < 4) return '至少需要 4 个已预处理且有测量值的样品。';
  if (!(ratio > 0 && ratio < 1)) return '测试集比例应在 0 和 1 之间。';
  // Match Python round() at half-integers, including odd sample counts.
  const exact = n * (1 - ratio);
  const train = exact % 1 === .5 ? 2 * Math.round(exact / 2) : Math.round(exact);
  if (train < 3 || train >= n) return '请调整比例，至少保留 3 个训练样品和 1 个测试样品。';
  const k = strategy === 'loo' ? train : folds;
  if (!Number.isInteger(k) || k < 2 || k > train) return `训练集有 ${train} 个样品，请将折数设为 2 至 ${train}，或选择留一法。`;
  const max = train - Math.ceil(train / k) - 1;
  if (max < 1) return '内层训练样品不足，请增加样品或选择留一法。';
  if (lv.trim() && (!Number.isInteger(Number(lv)) || Number(lv) < 1 || Number(lv) > max))
    return `按内层样品数，LV 须为 1 至 ${max} 的整数，或留空自动选择。`;
  return '';
}

export function classificationPlan(members: CurrentMember[], folds: number, groups: Record<string, string>, physical: boolean,
  protocol: 'nested_group_cv' | 'exploratory_group_cv'): string | PreflightBody {
  if (!members.length || members.some(row => !row.run_id || !row.annotation_id)) return '请选择已保存标注并完成预处理的图像。';
  const ids = members.map(row => row.cube_id);
  const values = ids.map(id => physical ? groups[id]?.trim() : id);
  if (values.some(value => !value)) return '请为每张所选图像填写实物样品编号，同一实物的多张图使用相同编号。';
  const count = new Set(values).size;
  if (!Number.isInteger(folds) || folds < 2 || folds > count) return `当前有 ${count} 组。折数至少为 2，且不能超过分组数。`;
  if (protocol === 'nested_group_cv' && count - Math.ceil(count / folds) < 2) return '嵌套验证要求每折训练侧至少有两组，请增加分组或调整折数。';
  return { cube_ids: ids, annotation_version_ids: members.map(row => row.annotation_id!),
    preprocess_run_ids: members.map(row => row.run_id!), target: 'label', task: 'classification',
    cv_strategy: 'group_kfold', cv_folds: folds, seed: 17, evaluation_protocol: protocol,
    ...(physical ? { sample_groups: Object.fromEntries(ids.map((id, index) => [id, values[index]])) } : {}) };
}
