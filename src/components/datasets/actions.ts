import { describeError, type CatalogRecord, type ImportedId, type DatasetTransport, type DeletePreview } from './types.ts';
import type { BatchDeletePreview } from './types.ts';

export type DatasetDialog = { kind: 'delete'; record: CatalogRecord; preview: DeletePreview };
export type BatchDatasetDialog = { kind: 'batch-delete'; preview: BatchDeletePreview };
type FailedImport = { path: string; error: string };
export type ActionState = { busy: boolean; dialog: DatasetDialog | null; batchDialog: BatchDatasetDialog | null; message: string; error: string; done: number; total: number;
  failedImports: { raw: boolean; items: FailedImport[] } | null };
export const emptyActions = (): ActionState => ({ busy: false, dialog: null, batchDialog: null, message: '可以选择光谱文件或目录。项目保存数据引用，源文件保持只读。', error: '', done: 0, total: 0, failedImports: null });

export function createDatasetActions(api: DatasetTransport, callbacks: {
  imported(batch: ImportedId[]): Promise<void>; deleted(ids: string[]): Promise<void>;
}, changed: (state: ActionState) => void, projectId?: string) {
  let state = emptyActions(), live = true, decision: ((confirmed: boolean) => void) | null = null;
  const update = (patch: Partial<ActionState>) => { if (live) { state = { ...state, ...patch }; changed(state); } };
  const ask = (dialog: DatasetDialog) => new Promise<boolean>(resolve => { decision = resolve; update({ dialog }); });
  const askBatch = (batchDialog: BatchDatasetDialog) => new Promise<boolean>(resolve => { decision = resolve; update({ batchDialog }); });
  const start = () => {
    if (!live || state.busy) return false;
    update({ busy: true, error: '', dialog: null, done: 0, total: 0 }); return true;
  };
  const finish = () => update({ busy: false, dialog: null });
  async function importPaths(paths: string[], raw: boolean) {
    const unique = [...new Set(paths)];
    const records = new Map<string, ImportedId>();
    const failures: FailedImport[] = [];
    update({ total: unique.length, failedImports: null });
    for (const [index, path] of unique.entries()) {
      if (!live) break;
      update({ message: `正在登记第 ${index + 1} 项，共 ${unique.length} 项…` });
      try {
        const result = projectId && api.importReceipt
          ? await api.importReceipt(path, raw, projectId)
          : await api.importDirectory(path, raw, undefined, projectId);
        for (const row of result.datasets) {
          const addedInBatch = records.get(row.id)?.existing === false;
          records.set(row.id, addedInBatch ? { ...row, existing: false } : row);
        }
      } catch (failure) {
        failures.push({ path, error: describeError(failure) });
      }
      update({ done: index + 1 });
    }
    const registered = [...records.values()];
    const existing = registered.filter(row => row.existing).length;
    update({
      failedImports: failures.length ? { raw, items: failures } : null,
      message: `新增 ${registered.length - existing} 个数据集，已有 ${existing} 个。${failures.length ? `${failures.length} 项未登记。` : ''}`,
    });
    // Publish acknowledged imports once, including an in-flight import that
    // finished after leaving the panel. The caller checks the project scope.
    if (registered.length) {
      try {
        await callbacks.imported(registered);
      } catch (failure) {
        update({ error: `已登记的数据可重新加载查看。\n${describeError(failure)}` });
      }
    }
  }
  return {
    async choose(raw: boolean, choosePaths = api.chooseDirectories) {
      if (!start()) return;
      try {
        const paths = await choosePaths();
        if (!live) return;
        if (!paths?.length) { update({ message: '已取消选择。' }); return; }
        await importPaths(paths, raw);
      } catch (failure) {
        update({ error: describeError(failure), message: '未能完成本次导入。' });
      } finally { finish(); }
    },
    async retryFailedImports() {
      const failed = state.failedImports;
      if (!failed || !start()) return;
      try {
        await importPaths(failed.items.map(item => item.path), failed.raw);
      } finally { finish(); }
    },
    async requestDelete(record: CatalogRecord) {
      if (!start()) return;
      try {
        const preview = await api.deletePreview(record.id);
        if (!live) return;
        if (!await ask({ kind: 'delete', record, preview }) || !live) return;
        update({ dialog: null });
        const result = await api.delete(record.id, preview.preview_token, true);
        if (!live) return;
        await callbacks.deleted([record.id]);
        update({ message: result.pending_directories.length
          ? `记录已永久删除；${result.pending_directories.length} 个产物目录待下次启动清理。`
          : '已永久删除：数据库记录与产物文件已清除，不可恢复；原始 ENVI 源文件未改动。' });
      } catch (failure) { update({ error: describeError(failure) }); }
      finally { finish(); }
    },
    async requestBatchDelete(ids: string[]) {
      if (!ids.length || !start()) return;
      try {
        const preview = await api.batchDeletePreview([...new Set(ids)].sort());
        if (!live) return;
        if (!await askBatch({ kind: 'batch-delete', preview }) || !live) return;
        update({ batchDialog: null });
        const result = await api.batchDelete([...preview.cube_ids], preview.preview_token, true);
        if (!live) return;
        await callbacks.deleted(result.cube_ids);
        if (!live) return;
        update({ message: result.pending_directories.length
          ? `已永久删除 ${result.cube_ids.length} 个数据集及 ${result.training_runs} 条关联实验；${result.pending_directories.length} 个产物目录待下次启动清理。`
          : `已永久删除 ${result.cube_ids.length} 个数据集及 ${result.training_runs} 条关联实验，不可恢复；原始 ENVI 源文件未改动。` });
      } catch (failure) { update({ error: describeError(failure) }); }
      finally { update({ batchDialog: null }); finish(); }
    },
    decide(confirmed: boolean) { const resolve = decision; decision = null; resolve?.(confirmed); },
    dispose() { live = false; const resolve = decision; decision = null; resolve?.(false); },
  };
}
