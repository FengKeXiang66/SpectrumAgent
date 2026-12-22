"""Project spectral selection and bounded, on-demand image diagnostics."""
from hashlib import sha256
import json

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.data.readers.header import key_name
from .spectral_units import bandwidths, length_unit

CHANGED = '有效波段配置或源轴已变化，请在数据集“波段质量”中核对后重新预览并冻结参考谱'


def axis_identity(ds):
    try:
        unit = length_unit(ds.metadata)
        widths = bandwidths(ds, unit) if unit else ds.fwhm
    except ValueError as exc:
        raise DataError('REFERENCE_INVALID', f'{ds.name} 的{exc}') from exc
    key = [ds.shape[2], ds.wavelengths, unit, widths]
    return sha256(json.dumps(key).encode()).hexdigest(), unit


def selection(db, cube):
    return db.execute('SELECT revision,source_hash,axis_hash,indices FROM dataset_band_selection '
                      'WHERE cube_id=?', (str(cube),)).fetchone()


def validate(indices, count):
    if len(indices) < 3:
        raise DataError('REFERENCE_INVALID', '有效波段不足，请在波段质量中至少保留 3 个波段')
    if (any(type(i) is not int or not 0 <= i < count for i in indices)
            or sorted(set(indices)) != indices):
        raise DataError('REFERENCE_INVALID', '波段越界、重复或顺序错误，请按原始编号重新选择')


def current(db, cube, ds, source):
    axis_hash, _ = axis_identity(ds)
    row = selection(db, cube)
    if row and row[1:3] != (source, axis_hash):
        raise DataError('REFERENCE_INVALID', CHANGED)
    indices = json.loads(row[3]) if row else list(range(ds.shape[2]))
    validate(indices, ds.shape[2])
    return indices, dict(revision=row[0] if row else 0, axis_hash=axis_hash,
                         selection_hash=sha256(json.dumps(indices).encode()).hexdigest())


class SelectedBands:
    """Translate local offsets to original channels on every read, including median slabs."""
    def __init__(self, ds, indices):
        self.source = ds
        self.indices = indices
        self.shape = (*ds.shape[:2], len(indices))
        self.wavelengths = [ds.wavelengths[i] for i in indices] if ds.wavelengths is not None and len(ds.wavelengths) else None
        self.fwhm = None if ds.fwhm is None else [ds.fwhm[i] for i in indices]
        self.metadata, self.dtype = ds.metadata, ds.dtype
        self.saturation = saturation_limit(ds)

    def read_region(self, top, bottom, left, right):
        if len(self.indices) == self.source.shape[2]:
            return self.source.read_region(top, bottom, left, right)
        return self.source.read_subimage(range(top, bottom), range(left, right), self.indices)

    def read_subimage(self, rows, columns, bands):
        return self.source.read_subimage(rows, columns, [self.indices[i] for i in bands])


def selected(ds, spec):
    # Pre-selection rounds keep the original reader and legacy pixel rules.
    return SelectedBands(ds, spec['indices']) if 'indices' in spec else ds


def declared_value(ds, keys, label):
    fields = [v for k, v in ds.metadata.items() if key_name(k) in keys]
    if not fields:
        return None
    if len(fields) != 1:
        raise DataError('REFERENCE_INVALID', f'重复的{label}声明，请检查头文件')
    value = fields[0]
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    # Round to on-disk precision before applying the reader's divisor once.
    try:
        raw = float(str(value))
        dtype = np.dtype(ds.dtype)
        if not np.isfinite(raw):
            raise ValueError
        if dtype.kind in 'iu':
            bounds = np.iinfo(dtype)
            if not raw.is_integer() or not bounds.min <= raw <= bounds.max:
                raise ValueError
        with np.errstate(over='raise', invalid='raise'):
            result = float(dtype.type(raw))
        if ds.metadata.get('scale_applied'):
            result /= ds.metadata['scale_factor']
        if not np.isfinite(result):
            raise ValueError
        return result
    except (TypeError, ValueError, ArithmeticError, KeyError) as exc:
        raise DataError('REFERENCE_INVALID', f'无法解析源文件{label}声明，请核对原始数据类型和数值') from exc


def ignore_value(ds):
    return declared_value(ds, {'dataignorevalue'}, '无效像素')


def saturation_limit(ds):
    # Only explicit raw upper limits. A dtype maximum conveys no sensor information.
    keys = {'saturationdn', 'rawsaturationvalue', 'rawsaturationthreshold', 'saturationvaluedn',
            'saturationthresholddn'}
    info = ds.metadata.get('measurement', {})
    if (not info.get('conflicts') and info.get('values', {}).get('quantity') == 'dn'
            and ds.metadata.get('scale_factor') == 1):
        keys.update(('saturationvalue', 'saturationthreshold'))
    try:
        value = declared_value(ds, keys, '原始饱和阈值')
        return value if value is not None and value > 0 else None
    except DataError:
        return None


def reading_limits(ds):
    if np.dtype(ds.dtype).kind == 'c':
        raise DataError('BAND_SELECTION', '复数图像不支持实数阈值，请选择其他图片')
    # A floating-point NaN/Inf sentinel is already excluded by isfinite.
    sentinels = [v for k, v in ds.metadata.items() if key_name(k) == 'dataignorevalue']
    if len(sentinels) == 1 and isinstance(sentinels[0], list):
        sentinels = sentinels[0]
    nonfinite = (np.dtype(ds.dtype).kind == 'f' and len(sentinels) == 1
                 and str(sentinels[0]).strip().lower().lstrip('+-') in {'nan', 'inf', 'infinity'})
    return None if nonfinite else ignore_value(ds), saturation_limit(ds)


def physical_ceiling(ds):
    info = ds.metadata['measurement']
    values = info['values']
    physical = (not info['conflicts'] and ds.metadata['scale_applied']
                and values['processing'] == 'none' and values['calibration'] in ('calibrated', 'white_dark'))
    ceiling = None
    if physical and values['imaging'] == 'reflection':
        ceiling = {'reflectance': 1, 'percent': 100}.get(values['quantity'])
    if physical and values['imaging'] == 'transmission' and values['quantity'] == 'transmittance':
        ceiling = 1
    return ceiling


def bad_band_list(ds):
    flags = [v for k, v in ds.metadata.items() if key_name(k) in ('bbl', 'badbandslist')]
    return flags[0] if len(flags) == 1 and isinstance(flags[0], list) and len(flags[0]) == ds.shape[2] else None


def valid_display_pixels(reader, values, indices):
    """Check reader units without modifying the samples passed to map_values."""
    metadata = getattr(reader, 'metadata', {})
    ignore, limit = reading_limits(reader) if hasattr(reader, 'dtype') and hasattr(reader, 'metadata') else (None, None)
    ceiling = physical_ceiling(reader) if metadata.get('measurement') else None
    valid = np.isfinite(values)
    if ignore is not None:
        valid &= values != ignore
    if limit is not None:
        valid &= values < limit
    if ceiling is not None:
        valid &= (values >= 0) & (values <= ceiling * 1.000001)
    # SelectedBands keeps the full header. Only the flags need projecting here:
    # read_subimage and the caller already translate the pixel and result indices.
    source = reader.source if isinstance(reader, SelectedBands) else reader
    flags = bad_band_list(source) if metadata else None
    if flags:
        for i, index in enumerate(indices):
            original = reader.indices[index] if isinstance(reader, SelectedBands) else index
            if str(flags[original]).strip() == '0':
                valid[..., i] = False
    return valid


def diagnose(ds):
    if np.dtype(ds.dtype).kind == 'c':
        raise DataError('BAND_QUALITY', '复数光谱暂不支持实数信号诊断')
    height, width, bands = ds.shape
    total = height * width
    info = ds.metadata['measurement']
    ceiling = physical_ceiling(ds)
    ignore, limit = ignore_value(ds), saturation_limit(ds)
    counts = np.zeros((4, bands), dtype=np.int64)
    # Row-major, uniformly spaced over the entire image. Never sample the counts.
    positions = np.linspace(0, total-1, min(total, 8192, 1_000_000 // bands), dtype=np.int64)
    sample = np.empty((len(positions), bands), dtype=float)
    pixels = max(1, 500_000 // bands)
    rows = max(1, pixels // width)
    for y in range(0, height, rows):
        for x in range(0, width, pixels):
            block = ds.read_region(y, min(height, y+rows), x, min(width, x+pixels)).reshape(-1, bands)
            finite = np.isfinite(block)
            counts[0] += finite.sum(axis=0)
            counts[1] += (block == 0).sum(axis=0)
            good = finite
            if ignore is not None:
                good &= block != ignore
            if limit is not None:
                saturated = good & (block >= limit)
                counts[3] += saturated.sum(axis=0)
                good &= ~saturated
            if ceiling is not None:
                good &= (block >= 0) & (block <= ceiling * 1.000001)
            counts[2] += (~good).sum(axis=0)
            start = y*width+x
            lo, hi = np.searchsorted(positions, [start, start+len(block)])
            local = positions[lo:hi]-start
            sample[lo:hi] = np.where(good[local], block[local], np.nan)
    bbl = bad_band_list(ds)
    result = []
    for i, column in enumerate(sample.T):
        finite, zero, invalid, sat = (counts[:, i] / total).tolist()
        valid = column[np.isfinite(column)]
        q = np.quantile(valid, [.05, .5, .95], method='nearest').tolist() if valid.size else None
        reasons = []
        if bbl and str(bbl[i]).strip() == '0':
            reasons.append('头文件 BBL 标记为坏波段')
        if finite < .95:
            reasons.append('非有限值超过 5%')
        if invalid >= .2:
            reasons.append('无效比例 ≥ 20%')
        if sat >= .01:
            reasons.append('达到声明饱和阈值的像素 ≥ 1%')
        if zero >= .95:
            reasons.append('零值占比 ≥ 95%，请核实背景')
        if q and q[0] == q[2]:
            reasons.append('信号 P5 与 P95 相同')
        if q and ceiling and q[2] <= ceiling * 1e-5:
            reasons.append('有效信号 P95 接近零')
        result.append(dict(finite=finite, zero=zero, invalid=invalid, saturated=sat if limit else None,
                           quantiles=q, deviation=None, reasons=reasons))
    # Relative low signal is a review hint even for counts without calibration.
    amplitudes = [max(abs(q[0]), abs(q[2])) if (q := r['quantiles']) else None for r in result]
    measured = [a for a in amplitudes if a is not None]
    typical = float(np.quantile(measured, .5, method='nearest')) if measured else 0
    for row, amplitude in zip(result, amplitudes):
        if amplitude is not None and amplitude < typical * .05:
            row['reasons'].append('P5、P95 的最大绝对值低于全谱中位水平的 5%')
    for i in range(1, bands-1):
        neighbors = [r['quantiles'] for r in result[i-1:i+2]]
        if not all(neighbors):
            continue
        left, center, right = (q[1] for q in neighbors)
        scale = max(abs(left), abs(right), abs(center))
        if not scale:
            result[i]['deviation'] = 0
            continue
        delta = abs(center/scale - (left/scale + right/scale)/2)
        result[i]['deviation'] = delta
        if delta >= .5 and (center < min(left, right) or center > max(left, right)):
            result[i]['reasons'].append('中位数偏离相邻均值 ≥ 三者最大绝对值的 50%')
    return dict(bands=result, sampled=len(positions), total=total, ignore=ignore, saturation=limit,
                ceiling=ceiling, measurement=info, raw=not ds.metadata['scale_applied'],
                scale=ds.metadata['scale_factor'])
