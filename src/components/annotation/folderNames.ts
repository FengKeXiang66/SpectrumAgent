import type { CatalogRecord } from '../datasets/types.ts';

export type FolderSource = Pick<CatalogRecord, 'source_path' | 'available'>;
export type FolderName = { name: string; count: number; suggested: boolean };
export const nameKey = (value: string) => value.trim().toLowerCase();

// A data split, sample number or reference-board directory is unlikely to be a class.
// Keep it visible for correction, but never preselect it as a new label.
const structural = /^(?:(?:train(?:ing)?|test(?:ing)?|val(?:idation)?|训练|测试|验证)(?:集|数据|[ _-]?set)?|数据集?|图像|图片|光谱|原始数据|混合.*|背景|黑板|白板|参考板|mix(?:ed)?|data(?:set)?|images?|spectra|capture|raw|dark|white|background|bg|(?:批次|batch|lot|sample|样本|样品|扫描|id)[ _-]*\d*|[\d._-]+)$/iu;
const ambiguous = /混合|混装|混放|多类|多种|mixed|mixture|^mix$|[+、&]|^(?:背景|参考板|黑板|白板|background|bg$|dark$|white$)/iu;

export function folderNames(records: readonly FolderSource[], depth = 0, existing: ReadonlySet<string> = new Set()): FolderName[] {
  const groups = new Map<string, FolderName>();
  for (const row of records) {
    if (!row.available || !row.source_path) continue;
    const path = row.source_path.split(/[\\/]/);
    // Never suggest a drive, UNC host/share, or the file name.
    const min = !path[0] && !path[1] ? 4 : /:$/.test(path[0]) || !path[0] ? 1 : 0;
    let index = path.length - 1 - (depth || 1);
    if (index < min) continue;
    const leaf = path[index].trim();
    const namedClass = /^\d+$/u.test(leaf) && existing.has(nameKey(leaf));
    if (!depth && index > min && !namedClass && /^(?:capture|raw|(?:sample|样本|样品|扫描|id)[ _-]*\d+|\d+)$/iu.test(leaf)) index--;
    const name = path[index].trim();
    if (!name || name === '.' || name === '..') continue;
    const key = nameKey(name);
    const previous = groups.get(key);
    const suggested = name.length <= 100 && !structural.test(name) &&
      !path.slice(min, -1).some(part => ambiguous.test(part.normalize('NFKC').trim()));
    if (previous) {
      previous.count++;
      previous.suggested &&= suggested;
    } else groups.set(key, { name, count: 1, suggested });
  }
  return [...groups.values()].sort((a,b) => Number(b.suggested) - Number(a.suggested) || b.count - a.count);
}

export function reviewedNames(inputs: string[], existing: Set<string>) {
  const distinct = new Map<string, string>();
  for (const value of inputs) {
    const key = nameKey(value);
    if (key && !existing.has(key) && !distinct.has(key)) distinct.set(key, value.trim());
  }
  return [...distinct.values()];
}
