"""False color rendering for cube previews and annotation."""
import base64
import struct
import zlib

import numpy as np
from spectrumagent.data import DataError

FEATURECOLOR_ALGO_VERSION = 2


def select_feature_bands(cube_reader, shape, wavelengths):
    """Select long/middle/short RGB channels without sampling the image."""
    bands = shape[2]
    if bands < 3:
        raise DataError('INVALID_BANDS', '伪彩至少需要三个波段')
    axis = np.asarray(wavelengths, dtype=np.float64)
    if axis.shape != (bands,) or not np.isfinite(axis).all() or np.ptp(axis) == 0:
        # No usable wavelength axis. Round positions to the nearest band.
        g = bands // 2
        b = min(g - 1, int(.2 * (bands - 1) + .5))
        r = max(g + 1, int(.8 * (bands - 1) + .5))
        return r, g, b, True

    order = np.argsort(axis, kind='stable')
    values = axis[order]
    span = values[-1] - values[0]
    selected = []
    start = 0
    for fraction, stop in zip((.2, .5, .8), (bands - 2, bands - 1, bands)):
        # Reserve one distinct band for each remaining channel on sparse axes.
        target = values[0] + fraction * span
        index = start + int(np.argmin(np.abs(values[start:stop] - target)))
        selected.append(int(order[index]))
        start = index + 1
    b, g, r = selected
    return r, g, b, False


def map_values(values, stretch):
    """One range shared by the entire input, including all RGB channels."""
    finite = np.isfinite(values)
    complete = finite.all()
    if not complete and not finite.any():
        return np.zeros(values.shape, dtype=np.uint8)
    selected = values if complete else values[finite]
    low, high = (np.percentile(selected, [2, 98]) if stretch == 'auto'
                 else (selected.min(), selected.max()))
    if high == low:
        return np.zeros(values.shape, dtype=np.uint8)
    scaled = (selected-low)/(high-low)
    scaled *= 255
    np.clip(scaled, 0, 255, out=scaled)
    # none deliberately preserves HEAD's truncation; auto is a new round path.
    if stretch == 'auto':
        np.rint(scaled, out=scaled)
    if complete:
        return scaled.astype(np.uint8)
    result = np.zeros(values.shape, dtype=np.uint8)
    result[finite] = scaled
    return result


def compose_rgb(r, g, b, stretch):
    return encode_rgb(np.stack((r, g, b), axis=2), stretch)


def encode_rgb(image, stretch):
    # Independent channel stretching amplifies low-variance channel noise to
    # full range. Map the joint distribution once, then only assemble RGB.
    rgb = map_values(image, stretch)
    height, width, _ = rgb.shape

    def chunk(tag, data):
        body = tag+data
        return struct.pack('>I', len(data))+body+struct.pack('>I', zlib.crc32(body))

    rows = b''.join(b'\x00'+row.tobytes() for row in rgb)
    data = (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows))+chunk(b'IEND', b''))
    return base64.b64encode(data).decode('ascii')


CONCENTRATION_PALETTE = [[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]]


def concentration_colors(values, low, high):
    """Fixed training-Y range; callers must disclose clipped values separately."""
    values = np.asarray(values, dtype=np.float64)
    if not np.isfinite(values).all() or not np.isfinite([low, high]).all() or high < low:
        raise ValueError("finite values and ordered fixed range required")
    scaled = np.full(values.shape, .5) if high == low else np.clip((values-low)/(high-low), 0, 1)
    palette = np.asarray(CONCENTRATION_PALETTE)
    positions = np.linspace(0, 1, len(palette))
    return np.stack([np.rint(np.interp(scaled, positions, palette[:, channel])).astype(np.uint8)
                     for channel in range(3)], axis=-1)
