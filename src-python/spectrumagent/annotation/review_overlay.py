"""L2 display-only focus; never change candidate or saved masks."""
import base64
from io import BytesIO

import numpy as np
from PIL import Image


def review_overlay(pending, selected=None, original=None):
    from scipy.ndimage import binary_dilation, binary_erosion

    rgba = np.zeros((*pending.shape, 4), dtype=np.uint8)
    rgba[pending] = [34, 211, 238, 85]
    bounds = None
    if selected is not None and original is not None and original.any():
        rgba[selected] = [255, 211, 0, 95]
        # Sparse stripes keep the object's texture visible and distinguish focus
        # from both class colors and the other pending objects.
        rows, cols = np.ogrid[:pending.shape[0], :pending.shape[1]]
        rgba[selected & ((rows + cols) % 10 < 3)] = [255, 230, 0, 175]
        halo = binary_dilation(original, iterations=2) & ~original
        edge = original & ~binary_erosion(original, iterations=2, border_value=0)
        rgba[halo] = [12, 18, 26, 255]
        rgba[edge] = [255, 230, 0, 255]
        ys, xs = np.nonzero(original)
        bounds = [int(ys.min()), int(xs.min()), int(ys.max()) + 1, int(xs.max()) + 1]
    stream = BytesIO()
    Image.fromarray(rgba).save(stream, format='PNG')
    return {'width': pending.shape[1], 'height': pending.shape[0], 'mime': 'image/png',
            'png_base64': base64.b64encode(stream.getvalue()).decode(), 'focus_bounds': bounds}
