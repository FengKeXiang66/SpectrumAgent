"""SAM candidate-only inward trim; raw masks and saved raster rules stay intact."""
import numpy as np


MAX_RADIUS = 10


def trim_mask(mask, radius):
    """One square erosion, in source pixels; holes and outside-image are excluded."""
    if type(radius) is not int or not 0 <= radius <= MAX_RADIUS:
        raise ValueError('去边宽度须为 0–10 的整数像素')
    if radius == 0:
        return mask.copy()
    from scipy.ndimage import minimum_filter

    return minimum_filter(mask, size=2*radius+1, mode='constant', cval=0).astype(bool)


def trim_summary(original, retained, radius):
    before, after = int(np.count_nonzero(original)), int(np.count_nonzero(retained))
    return {'radius': radius, 'original_pixels': before, 'retained_pixels': after,
            'removed_pixels': before-after}
