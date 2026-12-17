import type { Label } from '../annotation/types.ts';
import type { CatalogRecord } from './types.ts';

export type DatasetStatus = '' | 'unlabeled' | 'labeled' | 'processed' | 'unavailable';
type Materials = Readonly<Record<string, readonly Label[]>>;

const normalized = (value: string) => value.normalize('NFKC').toLowerCase();

export function datasetSearchText(row: CatalogRecord, materials: Materials) {
  const labels = materials[row.id] ?? [];
  return normalized([row.display_name, row.source_path, ...labels.flatMap(label => [label.name, label.code])].join(' '));
}

export function filterDatasets(
  rows: CatalogRecord[], materials: Materials, query: string, status: DatasetStatus, materialId: string,
  searchText?: readonly string[],
): CatalogRecord[] {
  const terms = normalized(query).split(/\s+/).filter(Boolean);
  if (!terms.length && !status && !materialId) return rows;
  return rows.filter((row, index) => {
    const workflow = row.workflow_status ?? 'need_annotation';
    if (status === 'unavailable' && row.available) return false;
    if (status === 'unlabeled' && (!row.available || workflow !== 'need_annotation')) return false;
    if (status === 'labeled' && (!row.available || workflow === 'need_annotation')) return false;
    if (status === 'processed' && (!row.available || workflow !== 'ready')) return false;
    const labels = materials[row.id] ?? [];
    if (materialId && !labels.some(label => label.id === materialId)) return false;
    if (!terms.length) return true;
    const text = searchText?.[index] ?? datasetSearchText(row, materials);
    return terms.every(term => text.includes(term));
  });
}
