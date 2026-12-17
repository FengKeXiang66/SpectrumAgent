/** Toggle the current page while preserving selections from other pages. */
export function toggleSelectAll(checkedIds: string[], ids: string[]): string[] {
  const checked = new Set(checkedIds);
  if (ids.every(id => checked.has(id))) {
    for (const id of ids) checked.delete(id);
  } else {
    for (const id of ids) checked.add(id);
  }
  return [...checked];
}

// Catalog IDs are unique. Preserve batch order and skip missing members.
export function recordsInOrder<T extends { id: string }>(records: readonly T[], ids: readonly string[]): T[] {
  const byId = new Map(records.map(row => [row.id, row]));
  const result: T[] = [];
  for (const id of ids) {
    const record = byId.get(id);
    if (record) result.push(record);
  }
  return result;
}
