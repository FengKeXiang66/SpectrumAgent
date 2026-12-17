"""Read validated project CSVs or explicit external CSV columns for prediction."""
import csv
from pathlib import Path

import numpy as np

from spectrumagent.api.registry import safe_name
from spectrumagent.contracts.csv_v3 import decode_csv
from spectrumagent.contracts.schema_v3 import DataModelV3
from spectrumagent.csv_store.store import CsvStore, safe_path
from spectrumagent.data import DataError
from .csv_training import wavelengths


ID_COLUMNS = ('row_id', 'sample_id', 'source_id')


def inputs(paths, spec, check=None):
    from .inference import filtered_files

    if spec.table_ids:
        store = CsvStore(paths)
        entries = [(safe_path(store.root(), store.record(identifier)['data_relative']), identifier) for identifier in spec.table_ids]
    else:
        entries = [(path, None) for path in filtered_files(spec, check)[0]]
    if len({path for path, _ in entries}) != len(entries):
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 输入包含重复表。')
    return entries


def _canonical(path):
    sidecar = path.with_name('metadata.json')
    if not sidecar.is_file():
        return None
    try:
        doc = DataModelV3.model_validate_json(sidecar.read_bytes())
        table = decode_csv(path.read_bytes(), doc)
    except (OSError, ValueError, TypeError):
        return None
    return sidecar, doc, table


def _external(path, spec, check):
    if not spec.spectral_columns or not spec.wavelengths_nm:
        raise DataError('INFERENCE_INPUT_INVALID', '外部 CSV 缺少可核验的波长元数据。请明确给出有序的光谱列名及对应 nm 波长。')
    columns, values, row_info = spec.spectral_columns, [], []
    try:
        with path.open('r', encoding=spec.encoding, newline='') as stream:
            rows = csv.DictReader(stream, strict=True)
            header = rows.fieldnames or []
            if len(header) != len(set(header)) or not set(columns).issubset(header):
                raise DataError('INFERENCE_INPUT_INVALID', 'CSV 表头重复或缺少指定光谱列。')
            identifiers = tuple(name for name in ID_COLUMNS if name in header)
            for row in rows:
                if check:
                    check()
                if None in row or any(value is None for value in row.values()):
                    raise DataError('INFERENCE_INPUT_INVALID', 'CSV 有行列数与表头不一致。')
                values.append([float(row[column]) for column in columns])
                row_info.append({name: row[name] for name in identifiers})
    except (OSError, csv.Error, UnicodeError, ValueError) as error:
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 无法按声明编码读取，或光谱列包含空值或非数值。') from error
    return np.asarray(values), np.asarray(spec.wavelengths_nm), row_info, identifiers, None, path.name


def align_indices(axis, target):
    target = np.asarray(target)
    positions = np.searchsorted(axis, target)
    right = np.minimum(positions, len(axis)-1)
    left = np.maximum(positions-1, 0)
    nearest = np.where(abs(axis[left]-target) <= abs(axis[right]-target), left, right)
    if (np.any(abs(axis[nearest]-target) > 1e-6) or np.any(np.diff(nearest) <= 0) or
            np.any((left != right) & (abs(axis[left]-target) <= 1e-6) & (abs(axis[right]-target) <= 1e-6))):
        raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 物理波段不包含模型所需的全部波长，或匹配不唯一；请核对 nm 波长。')
    return nearest


def alignment(axis, target, method=None):
    axis = np.asarray(axis, dtype=float)
    if len(axis) < 2 or not np.isfinite(axis).all() or np.any(np.diff(axis) <= 0):
        raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 波长须有限且严格递增，不可重复。')
    try:
        return align_indices(axis, target)
    except DataError:
        if method not in ('linear', 'spline'):
            raise
        if axis[0] > target[0]+1e-9 or axis[-1] < target[-1]-1e-9:
            raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 波长范围未覆盖模型目标波长，禁止外推。') from None
        return None


def values(paths, path, table_id, spec, target, check=None, *, method=None, applied=None):
    sidecar, name = None, path.name
    if table_id:
        data = CsvStore(paths).read(table_id, cache=False)
        doc, table, X = data.metadata, data.table, data.X
        sidecar = path.with_name('metadata.json')
        name = safe_name(data.record['name'])
    elif canonical := _canonical(path):
        sidecar, doc, table = canonical
        X = np.asarray(table.X, dtype=doc.matrix.storage_dtype)
    else:
        X, axis, rows, identifiers, _, name = _external(path, spec, check)
        return _aligned(X, axis, target, method, applied), rows, identifiers, sidecar, name
    if doc.fitting.scope != 'none' or doc.processing.state != 'known':
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 已经过拟合或处理历史未知，请提供与归档模型入口一致的光谱。')
    axis = wavelengths(doc.axis, 'INFERENCE_AXIS_MISMATCH')
    identifiers = tuple(name for name in ID_COLUMNS if any(row.get(name) is not None for row in table.row_info))
    return _aligned(X, axis, target, method, applied), table.row_info, identifiers, sidecar, name


def _aligned(X, axis, target, method=None, applied=None):
    if X.ndim != 2 or not len(X) or X.shape[1] != len(axis) or not np.isfinite(X).all():
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 必须包含非空、有限且与波长列一一对应的光谱矩阵。')
    if X.dtype.kind in 'iu' and any(int(float(value)) != int(value) for value in X.flat):
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 含无法精确转换为模型输入的整数特征。')
    columns = alignment(axis, target, method)
    if applied is not None:
        applied.append(method if columns is None else None)
    if columns is not None:
        return X[:, columns]
    from spectrumagent.preprocess.operators.resample import resample
    result, _ = resample(X, dict(source=axis, target=np.clip(target, axis[0], axis[-1]), method=method))
    if not np.isfinite(result).all():
        raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 重采样结果包含无效光谱。')
    return result


def describe(path):
    """Only column names and row count cross the tool boundary."""
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            with path.open('r', encoding=encoding, newline='') as stream:
                reader = csv.reader(stream, strict=True)
                columns = next(reader, [])
                if not columns or len(set(columns)) != len(columns):
                    raise ValueError
                rows = sum(1 for _ in reader)
        except (OSError, csv.Error, UnicodeError, ValueError):
            continue
        return dict(csv_columns=columns, csv_rows=rows, csv_encoding=encoding,
                    csv_has_metadata=path.with_name('metadata.json').is_file())
    raise DataError('INFERENCE_INPUT_INVALID', '无法读取 CSV 表头，请核对编码和列定义。')
