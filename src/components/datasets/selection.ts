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
