"""Read selected fields from spectral archives without exporting their values."""
from functools import wraps
from pathlib import Path
from zipfile import BadZipFile

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import DiagnosticValueError


MAX_MAT_BYTES = 512 * 1024 * 1024
HDF_SIGNATURE = b'\x89HDF\r\n\x1a\n'
ARCHIVE_SUFFIXES = {'.npz', '.mat'}
CUBE_NOTE = '检测到三维立方体，当前仅支持二维光谱矩阵 N×B，不自动展平。'
UNSUPPORTED = {'struct', 'object', 'function', 'opaque'}


def is_archive_path(path):
    return Path(path).suffix.lower() in ARCHIVE_SUFFIXES


def _ordinary(path):
    resolved = Path(path).resolve()
    if (resolved.name.casefold() == 'samples.npz' and resolved.parent.parent.name.casefold() == 'sample-sets'
            and (len(resolved.parent.name) == 64 or resolved.parent.name.startswith('.pending-'))):
        raise DataError('EXPERIMENT_INPUT_INVALID', '受管样本不能按普通归档读取，请使用已登记的草稿。', reason_code='archive_managed_input')


def archive_files(path):
    path = Path(path)
    files = (sorted(entry for entry in path.rglob('*') if is_archive_path(entry) and entry.is_file())
             if path.is_dir() else [path] if is_archive_path(path) else [])
    for file in files:
        _ordinary(file)
    if len({file.suffix.lower() for file in files}) > 1:
        raise DiagnosticValueError('archive_mixed_formats', '目录内同时包含 NPZ 与 MAT 文件，请分别指定文件或分开存放')
    return files


def _format(path):
    if path.suffix.lower() == '.npz':
        return 'npz'
    if path.suffix.lower() != '.mat':
        raise DiagnosticValueError('archive_unreadable', '需要 NPZ 或 MAT 文件。')
    size = path.stat().st_size
    if size > MAX_MAT_BYTES:
        raise DataError('EXPERIMENT_INPUT_INVALID', 'MAT 文件超过 512 MiB，请分成较小的光谱文件。', reason_code='archive_memory_limit')
    with path.open('rb') as stream:
        offset = 0
        # MATLAB normally writes a 512-byte user block before the HDF5 signature.
        while offset + len(HDF_SIGNATURE) <= size:
            stream.seek(offset)
            if stream.read(8) == HDF_SIGNATURE:
                return 'mat_v73'
            offset = offset * 2 if offset else 512
    return 'mat_v5'


def _v5_read(path, keys=None):
    from scipy.io import loadmat, whosmat
    from scipy.io.matlab import MatReadError

    try:
        if keys is None:
            return whosmat(path)
        return loadmat(path, variable_names=list(keys), squeeze_me=False,
                       chars_as_strings=False, struct_as_record=False)
    except MatReadError:
        raise DiagnosticValueError('archive_unreadable', 'MAT 文件头或数据字段损坏，无法读取。') from None


def _hdf():
    try:
        import h5py
    except ImportError:
        raise DataError('EXPERIMENT_INPUT_INVALID', '读取 MATLAB v7.3 需要 h5py，请安装项目锁定的运行依赖。', reason_code='archive_dependency_required') from None
    return h5py


def _decode_cells(array, decoder):
    cells = as_1d_vector(array, '文本单元格')
    return np.asarray([decoder(cell) for cell in cells], dtype=str)


def _v5_text(value):
    if isinstance(value, (str, np.str_)):
        return str(value).rstrip()
    if isinstance(value, np.ndarray) and value.dtype.kind in 'US' and value.ndim <= 2:
        if value.size == 0:
            return ''
        if value.ndim < 2 or value.shape[0] == 1:
            return ''.join(value.astype(str).ravel()).rstrip()
    raise DiagnosticValueError('archive_unsupported_field', 'MAT 文本单元格仅支持字符串，不支持结构体或混合对象。')


def _v5_array(value):
    if not isinstance(value, np.ndarray):
        raise DiagnosticValueError('archive_unsupported_field', 'MAT 不支持稀疏矩阵、不透明对象或函数句柄，请提供普通数组。')
    if value.dtype.kind == 'O':
        return _decode_cells(value, _v5_text)
    if value.dtype.kind in 'US':
        if value.ndim == 3 and value.shape[-1] == 1:
            value = value[..., 0]
        if value.ndim > 2:
            raise DiagnosticValueError('archive_unsupported_field', 'MAT 字符数组须为一行或按行排列的字符矩阵。')
        return np.asarray([_v5_text(row) for row in np.atleast_2d(value)], dtype=str)
    return value


def _hdf_class(dataset):
    value = dataset.attrs.get('MATLAB_class', '')
    return value.decode('ascii', errors='replace') if isinstance(value, bytes) else value


def _hdf_local(dataset, h5py):
    if (not isinstance(dataset, h5py.Dataset) or dataset.is_virtual or dataset.external
            or _hdf_class(dataset) in UNSUPPORTED):
        raise DiagnosticValueError('archive_unsupported_field', 'MAT 不支持结构体、稀疏矩阵或引用外部文件的数据集。')


def _hdf_array(dataset, h5py):
    _hdf_local(dataset, h5py)
    if dataset.nbytes > MAX_MAT_BYTES:
        raise DiagnosticValueError('archive_memory_limit', 'MAT 解码字段超过 512 MiB。')
    kind = _hdf_class(dataset)
    if kind == 'char' and dataset.dtype.kind == 'u' and dataset.dtype.itemsize == 2:
        codes = dataset[()].T
        if codes.ndim > 2:
            raise DiagnosticValueError('archive_unsupported_field', 'MAT 字符数组须为一行或按行排列的字符矩阵。')
        return np.asarray([row.astype('<u2').tobytes().decode('utf-16-le').rstrip()
                           for row in np.atleast_2d(codes)], dtype=str)
    if h5py.check_dtype(ref=dataset.dtype) is not None:
        def text(ref):
            if not ref or not isinstance(ref, h5py.Reference) or isinstance(ref, h5py.RegionReference):
                raise DiagnosticValueError('archive_unsupported_field', 'MAT 文本单元格须引用文件内的字符串。')
            target = dataset.file[ref]
            if _hdf_class(target) != 'char':
                raise DiagnosticValueError('archive_unsupported_field', 'MAT 文本单元格仅支持字符串，不支持结构体或混合对象。')
            _hdf_local(target, h5py)
            if h5py.check_dtype(ref=target.dtype) is not None:
                raise DiagnosticValueError('archive_unsupported_field', 'MAT 字符数据集不能包含引用。')
            values = _hdf_array(target, h5py)
            if values.size != 1 or values.dtype.kind not in 'US':
                raise DiagnosticValueError('archive_unsupported_field', 'MAT 文本单元格须对应单个字符串。')
            return values[0]
        return _decode_cells(dataset[()].T, text)
    if dataset.dtype.kind not in 'biufc':
        if dataset.dtype.names and {'real', 'imag'} <= set(dataset.dtype.names):
            raise DiagnosticValueError('archive_unsupported_field', 'MAT 不支持复数数组。')
        raise DiagnosticValueError('archive_unsupported_field', 'MAT 字段类型暂不支持。')
    return dataset[()].T


def _bounded_v5(rows, keys):
    from math import prod

    item_sizes = {'single': 4, 'double': 8, 'logical': 1, 'char': 4, 'cell': 8}
    selected = {name: kind for name, _, kind in rows if name in keys and kind not in UNSUPPORTED | {'sparse'}}
    # MATLAB compressed fields can be much larger than the input file.
    if sum(prod(shape) * item_sizes.get(kind, 8) for name, shape, kind in rows if name in selected) > MAX_MAT_BYTES:
        raise DiagnosticValueError('archive_memory_limit', 'MAT 解码字段超过 512 MiB，请分成较小的光谱文件。')
    return selected


def _field(name, shape, dtype, note=None):
    if getattr(dtype, 'kind', '') == 'c':
        note = '不支持复数数组。'
    return dict(name=name, shape=tuple(shape), dtype=str(dtype), is_3d_cube=len(shape) == 3,
                supported=note is None and len(shape) != 3, note=note or (CUBE_NOTE if len(shape) == 3 else None))


def _array_field(name, array):
    note = None if array.dtype.kind in 'biufUSc' else '字段类型暂不支持。'
    return _field(name, array.shape, array.dtype, note)


def _reader(function):
    @wraps(function)
    def read(path, *args, **kwargs):
        try:
            _ordinary(path)
            return function(Path(path), *args, **kwargs)
        except (DataError, DiagnosticValueError):
            raise
        except (BadZipFile, OSError, KeyError, ValueError, TypeError, NotImplementedError, OverflowError):
            raise DiagnosticValueError('archive_unreadable', '无法读取光谱归档或所选字段，请核对文件格式与字段名。') from None
    return read


@_reader
def inspect_archive(path):
    fmt = _format(path)
    fields = []
    if fmt == 'npz':
        with np.load(path, allow_pickle=False) as archive:
            for name in archive.files:
                try:
                    with archive.zip.open(name + '.npy') as stream:
                        version = np.lib.format.read_magic(stream)
                        if version == (1, 0):
                            shape, _, dtype = np.lib.format.read_array_header_1_0(stream)
                        elif version == (2, 0):
                            shape, _, dtype = np.lib.format.read_array_header_2_0(stream)
                        else:
                            fields.append(_array_field(name, archive[name]))
                            continue
                    note = None if dtype.kind in 'biufUSc' else '字段类型暂不支持。'
                    fields.append(_field(name, shape, dtype, note))
                except (KeyError, ValueError):
                    fields.append(_field(name, (), 'unknown', '字段类型暂不支持或头部损坏。'))
    elif fmt == 'mat_v5':
        rows = _v5_read(path)
        keys = _bounded_v5(rows, {name for name, _, _ in rows})
        arrays = _v5_read(path, keys)
        for name, shape, kind in rows:
            if kind in UNSUPPORTED:
                continue
            if kind == 'sparse':
                fields.append(_field(name, shape, kind, '不支持稀疏矩阵，请提供普通数组。'))
                continue
            try:
                fields.append(_array_field(name, _v5_array(arrays[name])))
            except ValueError:
                fields.append(_field(name, shape, kind, '不支持稀疏矩阵、结构体或混合对象。'))
    else:
        h5py = _hdf()
        with h5py.File(path, 'r') as archive:
            for name in archive:
                if name in {'#refs#', '#subsystem#'} or not isinstance(archive.get(name, getlink=True), h5py.HardLink):
                    continue
                dataset = archive[name]
                try:
                    _hdf_local(dataset, h5py)
                    if _hdf_class(dataset) in {'char', 'cell'} or dataset.dtype.kind == 'O':
                        fields.append(_array_field(name, _hdf_array(dataset, h5py)))
                    else:
                        note = None if dataset.dtype.kind in 'biufc' else (
                            '不支持复数数组。' if dataset.dtype.names and {'real', 'imag'} <= set(dataset.dtype.names)
                            else '字段类型暂不支持。')
                        fields.append(_field(name, dataset.shape[::-1], dataset.dtype, note))
                except ValueError:
                    fields.append(_field(name, getattr(dataset, 'shape', ())[::-1],
                                         getattr(dataset, 'dtype', 'struct'), '不支持此 MAT 对象类型。'))
    return {'format': fmt, 'fields': fields}


@_reader
def load_archive_arrays(path, keys, *, check=None):
    fmt = _format(path)
    keys = list(dict.fromkeys(keys))
    if check:
        check()
    if fmt == 'npz':
        from .inputs import CheckedStream

        with path.open('rb') as stream, np.load(CheckedStream(stream, check) if check else stream, allow_pickle=False) as archive:
            arrays = {key: archive[key] for key in keys}
    elif fmt == 'mat_v5':
        supported = _bounded_v5(_v5_read(path), keys)
        if any(key not in supported for key in keys):
            raise DiagnosticValueError('archive_unsupported_field', 'MAT 所选字段不存在或属于不支持的稀疏矩阵、结构体、函数句柄或不透明对象。')
        values = _v5_read(path, keys)
        arrays = {key: _v5_array(values[key]) for key in keys}
    else:
        h5py = _hdf()
        with h5py.File(path, 'r') as archive:
            if any(key.startswith('#') or '/' in key or
                   not isinstance(archive.get(key, getlink=True), h5py.HardLink) for key in keys):
                raise DiagnosticValueError('archive_unsupported_field', 'MAT 所选字段必须是文件内的顶层数组。')
            arrays = {key: _hdf_array(archive[key], h5py) for key in keys}
    if check:
        check()
    if any(array.dtype.kind == 'c' for array in arrays.values()):
        raise DiagnosticValueError('archive_unsupported_field', '本字段包含复数，光谱归档仅支持实数数组。')
    return arrays


def as_1d_vector(array, name):
    if array.ndim == 1 or (array.ndim == 2 and 1 in array.shape):
        return array.reshape(-1)
    raise DiagnosticValueError('archive_shape_invalid', f'本字段（{name}）须为一维向量、单列或单行。')


def spectra_matrix(array):
    if array.ndim == 3:
        raise DiagnosticValueError('archive_shape_invalid', CUBE_NOTE)
    if array.ndim != 2 or not all(array.shape) or array.dtype.kind not in 'iuf' or not np.isfinite(array).all():
        raise DiagnosticValueError('archive_shape_invalid', '本字段（光谱）须为非空、有限实数的二维矩阵 N×B。')
    return array


def wavelengths_nm(array, unit):
    waves = as_1d_vector(array, '波长')
    if waves.dtype.kind not in 'iuf':
        raise DiagnosticValueError('archive_wavelengths_invalid', '本字段（波长）须为有限、正值且严格递增的数值。')
    if unit == 'um':
        waves = waves.astype(float) * 1000
    if len(waves) < 2 or not np.isfinite(waves).all() or waves[0] <= 0 or np.any(waves[1:] <= waves[:-1]):
        raise DiagnosticValueError('archive_wavelengths_invalid', '本字段（波长）须为有限、正值且严格递增的数值。')
    return waves


def archive_labels(array, classes):
    labels = as_1d_vector(array, '标签')
    if labels.dtype.kind in 'US':
        by_name = {name: label for label, name in classes.items()}
        try:
            return np.asarray([by_name[name] for name in labels.astype(str)], dtype=np.int64)
        except KeyError:
            raise DiagnosticValueError('archive_labels_invalid', '本字段（标签）包含方案中未声明的类别名称。') from None
    if labels.dtype.kind not in 'iu' or not np.isin(labels, list(classes)).all():
        raise DiagnosticValueError('archive_labels_invalid', '本字段（标签）须使用方案中声明的整数编号或类别名称。')
    return labels


def archive_groups(array, count):
    groups = as_1d_vector(array, '分组')
    if len(groups) != count or groups.dtype.kind not in 'iuUS':
        raise DiagnosticValueError('archive_groups_invalid', '本字段（分组）须为逐条对应的整型或字符串。')
    groups = groups.astype(str)
    if any(not value.strip() for value in groups):
        raise DiagnosticValueError('archive_groups_invalid', '本字段（分组）含空组。')
    return groups
