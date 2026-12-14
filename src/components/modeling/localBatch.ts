// One local queue per operation. A stopped batch never interrupts a file write.
type Kind = '预处理' | '批量推理';
type Item = { id: string; name: string };
type Outcome = Item & { run?: string; error?: string };
type View = { kind: Kind; total: number; current: string; results: Outcome[]; running: boolean; stopping: boolean };

export function createBatchMonitor(kind: Kind) {
  const empty = (): View => ({ kind, total: 0, current: '', results: [], running: false, stopping: false });
  let view = empty(), epoch = 0;
  const listeners = new Set<() => void>();
  function publish(next: Partial<View>) {
    view = { ...view, ...next };
    for (const notify of listeners) notify();
  }
  return {
    subscribe(fn: () => void) { listeners.add(fn); return () => { listeners.delete(fn); }; },
    snapshot: () => view,
    reset() { epoch++; publish(empty()); },
    stop() { if (view.running) publish({ stopping: true }); },
    async start(items: Item[], process: (id: string) => Promise<string>) {
      if (view.running) throw new Error('已有批次正在执行，请先查看任务中心。');
      const request = ++epoch;
      publish({ ...empty(), total: items.length, running: true });
      try {
        for (const item of items) {
          if (request !== epoch || view.stopping) break;
          publish({ current: item.name });
          const outcome: Outcome = { ...item };
          try { outcome.run = await process(item.id); }
          catch (failure) { outcome.error = failure instanceof Error ? failure.message : '处理失败，请核对任务记录。'; }
          if (request !== epoch) return;
          publish({ results: [...view.results, outcome] });
        }
      } finally {
        if (request === epoch) publish({ current: '', running: false, stopping: false });
      }
    },
  };
}
export const preprocessing = createBatchMonitor('预处理');
export const inferenceBatch = createBatchMonitor('批量推理');
