import type { ChatEntry, Scalars } from './sse.ts';

// Only fill gaps in the existing cards. The user message bounds one request.
export function draftFacts(entries: ChatEntry[], end: number): string[] {
  const cards = new Set<string>();
  const facts = new Map<string, Scalars>();
  for (let i = end - 1; i >= 0; i--) {
    const entry = entries[i];
    if (['user', 'done', 'clarify', 'error'].includes(entry.event)) break;
    if (entry.event !== 'step') continue;
    const {tool, status, result_summary: s} = entry.data;
    if (s.historical) continue;
    const key = tool === 'experiments.csv_training_created' || s.object_ref === 'new_training'
      ? 'new_training' : 'training';
    if (status === 'ok' && (tool === 'experiments.draft_presentation' || tool === 'experiments.csv_training_created')) {
      cards.add(key);
    }
    if (s.operation !== 'read' && s.operation !== 'write') continue;
    const last = facts.get(key);
    if (!last || (last.operation === 'read' && s.operation === 'write') ||
        (s.committed && !last.committed && !last.write_status)) facts.set(key, s);
  }
  const result: string[] = [];
  for (const [key, s] of facts) {
    const title = key === 'training' ? '训练方案' : '新训练方案';
    if (s.write_status === 'unknown') result.push(title + '提交结果待核对，请按请求号查询，勿重复提交。');
    else if (s.committed && s.unapplied_notes)
      result.push(title + '已保存至第 ' + s.revision + ' 版，另有部分要求未生效，请核对说明。');
    else if (s.error && !s.committed) continue;
    else if (cards.has(key)) continue;
    else if (s.committed) result.push(title + '已保存至第 ' + s.revision + ' 版。');
    else if (s.turn_draft_changed) result.push(title + '本轮已有修改保存。');
    else if (s.operation === 'read' && s.revision) result.push('已读取' + title + '第 ' + s.revision +
      ' 版，本轮未修改。' + (s.preflight === 'existing' ? '沿用已有预检。' : ''));
    else if (s.operation === 'write' && s.previous_revision === s.revision && s.revision)
      result.push(title + '已符合，第 ' + s.revision + ' 版未改动。');
  }
  return result;
}
