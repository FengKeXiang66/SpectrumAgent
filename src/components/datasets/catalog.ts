import { describeError, type CatalogRecord, type DatasetRecord, type DatasetTransport, type ImportedId } from './types.ts';

export type CatalogState = { records: CatalogRecord[]; phase: 'idle' | 'loading' | 'ready' | 'error'; error: string };
export const emptyCatalog = (): CatalogState => ({ records: [], phase: 'idle', error: '' });

export function catalogRecord(record: DatasetRecord): CatalogRecord {
  const data = record.dataset;
  return { id: record.id, display_name: record.display_name ?? data.name, shape: data.shape,
    wavelength_range: data.wavelengths.length ? [Math.min(...data.wavelengths), Math.max(...data.wavelengths)] : null,
    raw: data.metadata.value_mode === 'raw_dn', source_path: data.header_path, available: true };
}

export async function readCatalog(api: Pick<DatasetTransport, 'catalog'>, current = () => true): Promise<CatalogRecord[]> {
  const rows = new Map<string, CatalogRecord>();
  let offset = 0;
  for (;;) {
    const page = await api.catalog(200, offset);
    if (!current()) return [];
    if (page.offset !== offset || page.limit < 1 || page.total < 0
        || (!page.datasets.length && offset < page.total)) throw new Error('数据目录分页不完整，请重新加载。');
    for (const row of page.datasets) rows.set(row.id, row);
    offset += page.datasets.length;
    if (offset >= page.total) return [...rows.values()];
  }
}

// Own the async boundary independently of React renders. Every engine generation
// and newer refresh invalidates earlier success AND failure callbacks.
export function createCatalogController(api: Pick<DatasetTransport, 'catalog'>, changed: (state: CatalogState) => void) {
  let state = emptyCatalog(), generation: number | null = null, ticket = 0;
  const publish = (next: CatalogState) => { state = next; changed(next); };
  const refresh = async (mode: 'replace' | 'names', additions: string[] = []) => {
    const request = ++ticket, engine = generation;
    if (engine === null) return;
    publish({ ...state, phase: 'loading', error: '' });
    try {
      const all = await readCatalog(api, () => engine === generation && request === ticket);
      if (engine !== generation || request !== ticket) return;
      const visible = mode === 'names' ? new Set([...state.records.map(row => row.id), ...additions]) : null;
      publish({ records: visible ? all.filter(row => visible.has(row.id)) : all, phase: 'ready', error: '' });
    } catch (failure) {
      if (engine === generation && request === ticket) publish({ ...state, phase: 'error', error: describeError(failure) });
    }
  };
  return {
    reset(engine: number) { ticket++; generation = engine; publish(emptyCatalog()); },
    cancel() { ticket++; generation = null; },
    load: (engine?: number) => { if (engine !== undefined) generation = engine; return refresh('replace'); },
    snapshot: () => state,
    updateWorkflow(statuses: Map<string, CatalogRecord['workflow_status']>) {
      if (generation === null || !statuses.size) return;
      const records = state.records.map(row => {
        const status = statuses.get(row.id);
        return status && row.workflow_status !== status ? { ...row, workflow_status: status } : row;
      });
      if (records.some((row, index) => row !== state.records[index])) publish({ ...state, records });
    },
    refreshNames: (additions: string[] = []) => refresh('names', additions),
    imported: (batch: ImportedId[]) => refresh('names', batch.map(row => row.id)),
    opened(detail: DatasetRecord) {
      if (state.phase !== 'ready') return;
      const index = state.records.findIndex(row => row.id === detail.id);
      if (index < 0) return;
      const previous = state.records[index];
      if (previous.available && previous.display_name === detail.display_name
          && previous.source_path === detail.dataset.header_path) return;
      const records = state.records.slice();
      records[index] = { ...previous, ...catalogRecord(detail) };
      publish({ ...state, records });
    },
    remove(ids: string[]) {
      const removed = new Set(ids);
      ticket++;
      publish({ ...state, records: state.records.filter(row => !removed.has(row.id)) });
    },
  };
}
