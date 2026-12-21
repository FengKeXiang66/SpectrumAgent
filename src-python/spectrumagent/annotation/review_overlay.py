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


def material_overlay(candidates, focus, free):
    """Only paint evidence inside still-editable pixels, including split children."""
    from .raster import decode_rle
    from .material_regions import spatial, is_mixed
    from scipy.ndimage import binary_erosion
    by_ref = {c['candidate_ref']: c for c in candidates}
    marks = np.zeros(free.shape, np.uint8)
    for c in candidates:
        if c['status'] not in ('pending', 'later', 'trim') or focus and c['candidate_ref'] != focus:
            continue
        owner = c
        while owner.get('parent_ref'):
            owner = by_ref[owner['parent_ref']]
        if not is_mixed(owner):
            continue
        visible = free & decode_rle(c['rows'], free.shape)
        evidence = spatial(owner)
        for item in evidence['classes']:
            color = 1 if item['label_id'] == evidence.get('display_primary', evidence.get('primary')) else 2
            for block in item['blocks']:
                if 'mask' in block:
                    mask = decode_rle(owner['material_masks'][block['mask']], free.shape)
                else:
                    y, x, bottom, right = block['bounds']
                    mask = np.zeros(free.shape, bool)
                    mask[y:bottom, x:right] = True
                    mask &= ~binary_erosion(mask)
                marks[visible & mask] = 3 if block['source'] != 'original' else color
        if owner.get('proposed_rows'):
            proposed = decode_rle(owner['proposed_rows'], free.shape)
            marks[visible & proposed & ~binary_erosion(proposed)] = 4
    return marks


def review_overlay(pending, selected=None, original=None, guide=None, *, painted=None, marks=None):
    from scipy.ndimage import binary_dilation, binary_erosion

    rgba = painted if painted is not None else np.zeros((*pending.shape, 4), dtype=np.uint8)
    rgba[pending] = [34, 211, 238, 85]
    if marks is not None:
        rgba[marks == 1] = [20, 192, 165, 145]
        rgba[marks == 2] = [224, 58, 215, 205]
        rgba[marks == 3] = [255, 126, 12, 245]
        rgba[marks == 4] = [255, 255, 255, 255]
    bounds = None
    if selected is not None and original is not None and original.any():
        colored = bool(rgba[selected, 3].any()) and not pending[selected].any()
        if marks is not None:
            rgba[selected & (marks == 0)] = [255, 211, 0, 95]
        elif not colored:
            rgba[selected] = [255, 211, 0, 95]
        # Sparse stripes keep the object's texture visible and distinguish focus
        # from both class colors and the other pending objects.
        rows, cols = np.ogrid[:pending.shape[0], :pending.shape[1]]
        if not colored and marks is None:
            rgba[selected & ((rows + cols) % 10 < 3)] = [255, 230, 0, 175]
        halo = binary_dilation(original, iterations=2) & ~original
        edge = original & ~binary_erosion(original, iterations=2, border_value=0)
        rgba[halo] = [12, 18, 26, 255]
        if not colored:
            rgba[edge if marks is None else original & ~binary_erosion(original)] = [255, 230, 0, 255]
        if guide is not None:
            rgba[guide] = [255, 72, 88, 255]
        ys, xs = np.nonzero(original)
        bounds = [int(ys.min()), int(xs.min()), int(ys.max()) + 1, int(xs.max()) + 1]
    stream = BytesIO()
    Image.fromarray(rgba).save(stream, format='PNG')
    return {'width': pending.shape[1], 'height': pending.shape[0], 'mime': 'image/png',
            'png_base64': base64.b64encode(stream.getvalue()).decode(), 'focus_bounds': bounds}
