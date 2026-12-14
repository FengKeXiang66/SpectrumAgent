import type { Label } from '../annotation/types.ts';
import type { CatalogRecord } from './types.ts';

export type DatasetStatus = '' | 'unlabeled' | 'labeled' | 'processed' | 'unavailable';
type Materials = Readonly<Record<string, readonly Label[]>>;

const normalized = (value: string) => value.normalize('NFKC').toLowerCase();

export function filterDatasets(
  rows: CatalogRecord[], materials: Materials, query: string, status: DatasetStatus, materialId: string,
): CatalogRecord[] {
  const terms = normalized(query).split(/\s+/).filter(Boolean);
  return rows.filter(row => {
    const workflow = row.workflow_status ?? 'need_annotation';
    if (status === 'unavailable' && row.available) return false;
    if (status === 'unlabeled' && (!row.available || workflow !== 'need_annotation')) return false;
    if (status === 'labeled' && (!row.available || workflow === 'need_annotation')) return false;
    if (status === 'processed' && (!row.available || workflow !== 'ready')) return false;
    const labels = materials[row.id] ?? [];
    if (materialId && !labels.some(label => label.id === materialId)) return false;
    if (!terms.length) return true;
    const text = normalized([row.display_name, row.source_path, ...labels.flatMap(label => [label.name, label.code])].join(' '));
    return terms.every(term => text.includes(term));
  });
}
