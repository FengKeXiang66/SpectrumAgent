"""L2 display-only focus; never change candidate or saved masks."""
import base64
from io import BytesIO

import numpy as np
from PIL import Image


def split_parts(mask, axis, position):
    """The red pixels are the first occupied column/row of the second child."""
    from spectrumagent.data import DataError
    coords = np.nonzero(mask)[1 if axis == 'x' else 0]
    if not coords.size:
        raise DataError('AUTO_EMPTY', '该区域已被标注覆盖')
    cut = int(coords.min() + round((np.ptp(coords) + 1) * position / 100))
    rows, cols = np.ogrid[:mask.shape[0], :mask.shape[1]]
    coordinate = cols if axis == 'x' else rows
    first, second = mask & (coordinate < cut), mask & (coordinate >= cut)
    if min(first.sum(), second.sum()) < 4:
        raise DataError('AUTO_SPLIT_SMALL', '拆分后每块至少需要 4 个像素，请调整切线')
    return first, second, second & (coordinate == coords[coords >= cut].min())


def review_overlay(pending, selected=None, original=None, guide=None, *, painted=None):
    from scipy.ndimage import binary_dilation, binary_erosion

    rgba = painted if painted is not None else np.zeros((*pending.shape, 4), dtype=np.uint8)
    rgba[pending] = [34, 211, 238, 85]
    bounds = None
    if selected is not None and original is not None and original.any():
        colored = bool(rgba[selected, 3].any()) and not pending[selected].any()
        if not colored:
            rgba[selected] = [255, 211, 0, 95]
        # Sparse stripes keep the object's texture visible and distinguish focus
        # from both class colors and the other pending objects.
        rows, cols = np.ogrid[:pending.shape[0], :pending.shape[1]]
        if not colored:
            rgba[selected & ((rows + cols) % 10 < 3)] = [255, 230, 0, 175]
        halo = binary_dilation(original, iterations=2) & ~original
        edge = original & ~binary_erosion(original, iterations=2, border_value=0)
        rgba[halo] = [12, 18, 26, 255]
        if not colored:
            rgba[edge] = [255, 230, 0, 255]
        if guide is not None:
            rgba[guide] = [255, 72, 88, 255]
        ys, xs = np.nonzero(original)
        bounds = [int(ys.min()), int(xs.min()), int(ys.max()) + 1, int(xs.max()) + 1]
    stream = BytesIO()
    Image.fromarray(rgba).save(stream, format='PNG')
    return {'width': pending.shape[1], 'height': pending.shape[0], 'mime': 'image/png',
            'png_base64': base64.b64encode(stream.getvalue()).decode(), 'focus_bounds': bounds}
