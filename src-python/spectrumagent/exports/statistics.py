import numpy as np


class MissingScan:
    """Accumulate from actual storage values; never retain cube row arrays."""
    def __init__(self, bands, *, table=False, row_counts=None):
        self.columns = np.zeros(bands, dtype=np.int64)
        self.count = self.bad_rows = self.maximum = self.infinity = 0
        self.table_rows = [] if table else None
        self.row_counts = row_counts

    def update(self, block):
        x = block.reshape(-1, block.shape[-1])
        missing = np.isnan(x)
        counts = missing.sum(axis=1, dtype=np.int64)
        self.columns += missing.sum(axis=0, dtype=np.int64)
        self.bad_rows += int(np.count_nonzero(counts))
        self.maximum = max(self.maximum, int(counts.max(initial=0)))
        self.infinity += int(np.isinf(x).sum())
        if self.table_rows is not None:
            self.table_rows.extend(counts.tolist())
        if self.row_counts is not None:
            self.row_counts[self.count:self.count + len(counts)] = counts
        self.count += len(counts)

    def metadata(self, storage='embedded', ref=None, sha=None):
        return dict(row_missing_storage=storage, row_missing_counts=self.table_rows,
                    rows_with_missing=self.bad_rows, max_row_missing=self.maximum,
                    row_missing_ref=ref, row_missing_sha256=sha,
                    column_missing_counts=self.columns.tolist(),
                    all_missing_columns=np.flatnonzero(self.columns == self.count).tolist(),
                    infinity_count=self.infinity, policy='preserve', target_policy='no_implicit_fill_or_drop')
