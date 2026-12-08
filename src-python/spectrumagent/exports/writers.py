import csv
from pathlib import Path

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage
from .common import tile_width


MAT_MEMORY_BUDGET = 512 * 1024 * 1024
IDS = ('row_id', 'source_id', 'region_id', 'sample_id', 'group_id')


def mat_preflight(count, bands, dtype, identifiers):
    # MAT level-5 has a 32-bit matrix-size field. Include the writer's byte
    # copy plus cell-array/string overhead in our explicit 512 MiB budget.
    matrix_bytes = count * bands * np.dtype(dtype).itemsize
    strings = sum(len(s.encode('utf-8')) + 128 for values in identifiers.values() for s in values)
    estimated = matrix_bytes * 3 + count * 32 + strings * 3 + 4096
    if matrix_bytes + 512 >= 2**32 or estimated > MAT_MEMORY_BUDGET:
        raise DataError('EXPORT_TOO_LARGE', 'MAT 写出预计超过格式或工作内存上限，请选择 NPZ', estimated_bytes=estimated, memory_budget=MAT_MEMORY_BUDGET)
    if np.dtype(dtype).name == 'float16':
        raise DataError('EXPORT_DTYPE_UNSUPPORTED', 'MAT 无法保留 float16 源 dtype，请选择 NPZ')


def text(value):
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    value = float(value)
    if np.isnan(value):
        return 'NaN'
    if np.isposinf(value):
        return '+Inf'
    if np.isneginf(value):
        return '-Inf'
    return repr(value)


def table(instance, dataset, labels, identifiers, row, col, fmt, dtype, scan, *, replay=None, bands=None, peak_bands=None):
    n, bands = len(row), bands if bands is not None else dataset.shape[2]
    if fmt == 'mat':
        mat_preflight(n, bands, dtype, identifiers)
    target = storage.resolve_write(instance.folder / ('data.' + fmt), kind='EXPORT_CREATE')
    with storage.temporary_directory(dir=instance.folder, prefix='.scratch-') as temporary:
        mapped = None
        try:
            if fmt != 'csv':
                mapped = np.lib.format.open_memmap(storage.resolve_write(Path(temporary) / 'X.npy', kind='EXPORT_CREATE'), mode='w+', dtype=dtype, shape=(n, bands))
            with target.open('w', encoding='utf-8-sig', newline='') if fmt == 'csv' else target.open('wb') as stream:
                writer = csv.writer(stream) if fmt == 'csv' else None
                if writer:
                    writer.writerow([*IDS, 'row', 'col', 'y', *[f'x_{i+1}' for i in range(bands)]])
                position = 0
                width = tile_width(dataset.shape[1], dataset.shape[2], bands, peak_bands or bands)
                for line in range(dataset.shape[0]):
                    all_selected = np.flatnonzero(labels[line] >= 0)
                    if not len(all_selected):
                        continue
                    for start in range(int(all_selected[0])//width*width, int(all_selected[-1])+1, width):
                        stop = min(start+width, dataset.shape[1])
                        selected = all_selected[(all_selected >= start) & (all_selected < stop)]
                        if not len(selected):
                            continue
                        with np.errstate(over='ignore', invalid='ignore'):
                            values = dataset.read_region(line, line+1, start, stop)[0, selected-start]
                            if replay is not None:
                                values = replay.apply(values)
                            if values.shape != (len(selected), bands):
                                raise DataError('EXPORT_CALIBRATION_MISMATCH', '冻结重放输出列数不一致')
                            values = values.astype(dtype, copy=False)
                        scan.update(values)
                        if mapped is not None:
                            mapped[position:position+len(selected)] = values
                        if writer:
                            for offset, spectrum in enumerate(values):
                                p = position + offset
                                writer.writerow([*[identifiers[k][p] for k in IDS], int(row[p]), int(col[p]),
                                                 int(labels[row[p], col[p]]), *[text(v) for v in spectrum]])
                        position += len(selected)
                if position != n:
                    raise DataError('EXPORT_SNAPSHOT_CHANGED', '导出行数与冻结快照不一致')
                if mapped is not None:
                    mapped.flush()
                    arrays = dict(X=mapped, y=labels[row, col].astype(np.int32), row=row.astype(np.int64), col=col.astype(np.int64))
                    arrays.update({k: np.asarray(v, dtype=str) for k, v in identifiers.items()})
                    if fmt == 'npz':
                        np.savez_compressed(stream, **arrays)
                    else:
                        from scipy.io import savemat
                        matlab = {k: (v if k == 'X' else v.reshape(n, 1)) for k, v in arrays.items()}
                        # Explicit cells preserve Unicode, empty IDs and column direction.
                        matlab.update({k: np.asarray(v, dtype=object).reshape(n, 1) for k, v in identifiers.items()})
                        savemat(stream, matlab, format='5', do_compression=False, oned_as='column')
        finally:
            if mapped is not None:
                mapped._mmap.close()
