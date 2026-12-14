// The caller has already scoped this list to available, navigable batch members.
export function pendingImages(rows: { id: string; workflow_status?: string }[], position: number) {
  if (position < 0 || position >= rows.length) return [];
  const pending: number[] = [];
  for (let step = 1; step < rows.length; step++) {
    const index = (position + step) % rows.length;
    if (rows[index].workflow_status === 'need_annotation') pending.push(index);
  }
  return pending;
}
