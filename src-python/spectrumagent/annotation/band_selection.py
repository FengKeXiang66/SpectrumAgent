"""Single-band geometry, in source pixels and reader units throughout."""
from base64 import b64encode
from io import BytesIO
from typing import Annotated, Literal

import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from spectrumagent.data import DataError
from .spectral_quality import reading_limits


MAX_PIXELS = 16_777_216


class Parameters(BaseModel):
    model_config = ConfigDict(extra='forbid')
    band: Annotated[StrictInt, Field(ge=0)]
    polarity: Literal['bright', 'dark']
    # Null means Otsu. A numeric zero is a real manual threshold.
    threshold: Annotated[float, Field(strict=True, allow_inf_nan=False)] | None
    min_area: Annotated[StrictInt, Field(ge=1, le=2**31-1)]
    fill: StrictBool
    picks: list[tuple[StrictInt, StrictInt]] = Field(max_length=512)


def read_plane(ds, band, *, check=None, before_read=None):
    ignore, limit = reading_limits(ds)
    height, width = ds.shape[:2]
    plane = np.empty((height, width), dtype=np.float64)
    step = max(1, 262144 // width)
    for y in range(0, height, step):
        if check:
            check()
        if not y and before_read:
            before_read()
        rows = range(y, min(y + step, height))
        with np.errstate(over='ignore', invalid='ignore'):
            block = ds.read_subimage(rows, range(width), [band])[:, :, 0]
        target = plane[y:y+step]
        target[:] = block
        if ignore is not None:
            target[block == ignore] = np.nan
        if limit is not None:
            target[block >= limit] = np.nan
    return plane


def otsu(values, low, high):
    # Normalize before histogramming to avoid overflow for opposite extremes.
    # Choose the last actual value on the lower side of the winning split.
    scale = max(abs(low), abs(high))
    unit = values / scale
    unit -= low / scale
    unit /= high / scale - low / scale
    bins = np.minimum(unit * 256, 255).astype(np.uint8)
    counts = np.bincount(bins, minlength=256)
    left = counts.cumsum()[:-1]
    right = values.size - left
    sums = (counts * np.arange(256, dtype=float)).cumsum()
    gap = sums[:-1] / left - (sums[-1] - sums[:-1]) / right
    cut = np.argmax(left * right * gap**2)
    return float(values[bins <= cut].max())


def components_at_threshold(plane, params):
    valid = np.isfinite(plane)
    values = plane[valid]
    if not values.size:
        raise DataError('BAND_SELECTION', '本波段无有效像素，请换一个波段')
    low, high = float(values.min()), float(values.max())
    if low == high:
        raise DataError('BAND_SELECTION', '有效像素读数相同，常数图无法分割，请切换波段')
    threshold = params.threshold
    if threshold is None:
        threshold = otsu(values, low, high)
    mask = valid & ((plane > threshold) if params.polarity == 'bright' else (plane <= threshold))
    from scipy import ndimage
    if params.fill:
        mask = ndimage.binary_fill_holes(mask) & valid
    labels, count = ndimage.label(mask, structure=np.ones((3, 3), bool))
    return valid, low, high, threshold, labels, np.bincount(labels.ravel(), minlength=count+1)


def segment(plane, params):
    valid, low, high, threshold, labels, sizes = components_at_threshold(plane, params)
    keep = sizes >= params.min_area
    keep[0] = False
    components = int(keep.sum())
    candidates = keep[labels]
    chosen = set()
    missed = picked = False
    for y, x in params.picks:
        if not (0 <= y < plane.shape[0] and 0 <= x < plane.shape[1]):
            raise DataError('BAND_SELECTION', '点选位置超出原图范围')
        index = int(labels[y, x])
        missed = not keep[index]
        if not missed:
            picked = True
            chosen.symmetric_difference_update([index])
    # A miss alone leaves the default selection intact. Toggling the last
    # selected component off must yield an empty selection, never "all".
    if picked:
        keep[:] = False
        if chosen:
            keep[list(chosen)] = True
    selected = keep[labels]
    return candidates, selected, dict(low=low, high=high, threshold=threshold,
        valid=int(valid.sum()), components=components, kept=int(keep.sum()),
        pixels=int(selected.sum()), missed=bool(missed))


def provenance(project, cube, revision, label, ds, info, source, params, stats):
    return dict(method='band_threshold', choice='band_manual', reviewed_label_id=label,
        project_id=project, cube_id=cube, source_hash=source, revision=revision,
        **params.model_dump(mode='json', exclude={'threshold'}), connectivity=8, protect_existing=True,
        threshold=stats['threshold'], threshold_method='otsu_256' if params.threshold is None else 'manual',
        threshold_unit=info['mode'], scale_factor=info['scale'], reading=info['reading'],
        wavelength=ds.wavelengths[params.band] if ds.wavelengths else None, wavelength_unit=info['unit'],
        measurement_revision=ds.metadata['measurement']['revision'],
        setting={k: info[k] for k in ('indices', 'revision', 'axis_hash', 'configuration')},
        selected_pixels=stats['pixels'], overlap=stats['overlap'], applied_pixels=stats['available'])



def overlay(candidates, selected, available):
    # Two-bit indexed PNG keeps full-resolution overlays within the IPC limit.
    colors = np.zeros(selected.shape, np.uint8)
    colors[candidates] = 1
    colors[selected] = 2
    colors[available] = 3
    image = Image.fromarray(colors)
    image.putpalette([0, 0, 0, 105, 156, 255, 255, 152, 35, 0, 218, 184])
    output = BytesIO()
    image.save(output, format='PNG', bits=2, transparency=bytes([0, 90, 190, 150]), compress_level=2)
    return dict(width=image.width, height=image.height, png_base64=b64encode(output.getvalue()).decode('ascii'))
