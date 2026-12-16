"""Interpret ENVI length declarations without rewriting source metadata."""
from decimal import Decimal

import numpy as np

from spectrumagent.data.readers.header import key_name


def length_unit(metadata, field='wavelength units'):
    key = key_name(field)
    keys = {key, 'fwhmunit'} if key == 'fwhmunits' else {key}
    values = [value for name, value in metadata.items() if key_name(name) in keys]
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(field + ' 重复或矛盾')
    value = values[0]
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if isinstance(value, str):
        unit = value.strip().casefold()
        if unit in ('nm', 'nanometer', 'nanometers', 'nanometre', 'nanometres'):
            return 'nm'
        if unit in ('um', 'μm', 'micrometer', 'micrometers', 'micrometre', 'micrometres', 'micron', 'microns'):
            return 'um'
    raise ValueError(field + ' 未知或无法核实，仅支持 nm 和 μm')


def bandwidths(ds, unit):
    """Express measured widths in the axis unit, preserving the legacy default."""
    declared = length_unit(ds.metadata, 'FWHM units')
    width_unit = declared or unit
    if ds.fwhm is None:
        if declared is not None:
            raise ValueError('声明了 FWHM 单位但缺少实测带宽')
        return None
    widths = np.asarray(ds.fwhm, float)
    if widths.shape != (ds.shape[2],) or not np.isfinite(widths).all() or np.any(widths <= 0):
        raise ValueError('FWHM 带宽无效')
    if width_unit == unit:
        return ds.fwhm
    # Scale the decimal header values once, so 0.0044 um and 4.4 nm
    # produce identical frozen axes even after JSON round trips.
    shift = 3 if width_unit == 'um' else -3
    converted = [float(Decimal(str(v)).scaleb(shift)) for v in widths]
    if not np.isfinite(converted).all() or min(converted) <= 0:
        raise ValueError('FWHM 单位换算后带宽超出范围')
    return converted
