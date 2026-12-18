"""Single-band geometry, in source pixels and reader units throughout."""
from base64 import b64encode
from io import BytesIO
from typing import Annotated, Literal

import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from scipy import ndimage

from spectrumagent.data import DataError
from spectrumagent.data.readers.header import key_name
from .spectral_quality import ignore_value, saturation_limit


class Parameters(BaseModel):
    model_config = ConfigDict(extra='forbid')
    band: Annotated[StrictInt, Field(ge=0)]
    polarity: Literal['bright', 'dark']
    # Null means Otsu. A numeric zero is a real manual threshold.
    threshold: Annotated[float, Field(strict=True, allow_inf_nan=False)] | None
    min_area: Annotated[StrictInt, Field(ge=1, le=2**31-1)]
    fill: StrictBool
    picks: list[tuple[StrictInt, StrictInt]] = Field(max_length=512)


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


def read_plane(ds, band):
    ignore, limit = reading_limits(ds)
    height, width = ds.shape[:2]
    plane = np.empty((height, width), dtype=np.float64)
    step = max(1, 262144 // width)
    for y in range(0, height, step):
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


def segment(plane, params):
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
    if params.fill:
        mask = ndimage.binary_fill_holes(mask) & valid
    labels, count = ndimage.label(mask, structure=np.ones((3, 3), bool))
    keep = np.bincount(labels.ravel(), minlength=count+1) >= params.min_area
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
        valid=int(values.size), components=components, kept=int(keep.sum()),
        pixels=int(selected.sum()), missed=bool(missed))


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
