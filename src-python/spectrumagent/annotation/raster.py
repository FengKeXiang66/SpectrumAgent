"""TASK-07 frozen v1 rasterization, independent of HTTP and session state."""
import numpy as np

from spectrumagent.data import DataError


def polygon_mask(shape, vertices):
    """R19: pixel CENTRES, even-odd, exact on-edge inclusion; no dilation."""
    rows = np.arange(shape[0], dtype=np.float64)[:, None] + .5
    cols = np.arange(shape[1], dtype=np.float64)[None, :] + .5
    inside = np.zeros(shape, dtype=bool)
    on_edge = np.zeros(shape, dtype=bool)
    for (r0, c0), (r1, c1) in zip(vertices, vertices[1:] + vertices[:1]):
        cross = (rows-r0)*(c1-c0) - (cols-c0)*(r1-r0)
        on_edge |= ((cross == 0) & (rows >= min(r0, r1)) & (rows <= max(r0, r1))
                    & (cols >= min(c0, c1)) & (cols <= max(c0, c1)))
        if r0 != r1:
            crossing = ((r0 > rows) != (r1 > rows)) & (cols < c0+(rows-r0)*(c1-c0)/(r1-r0))
            inside ^= crossing
    return inside | on_edge


def encode_rle(mask):
    """Canonical row-major runs, never flatten across a row boundary."""
    mask = np.asarray(mask)
    runs = []
    if not mask.size:
        return runs
    occupied = np.flatnonzero(mask.any(axis=1))
    # Bound temporary storage for dense masks, and skip empty scanlines.
    step = max(1, 262144 // mask.shape[1])
    for offset in range(0, len(occupied), step):
        rows = occupied[offset:offset + step]
        padded = np.zeros((len(rows), mask.shape[1] + 2), dtype=bool)
        padded[:, 1:-1] = mask[rows]
        y, x = np.nonzero(padded[:, 1:] != padded[:, :-1])
        runs.extend(np.column_stack((rows[y[::2]], x[::2], x[1::2] - x[::2])).tolist())
    return runs


def _checked_runs(runs, shape):
    for row, start, length in runs:
        if row < 0 or start < 0 or length <= 0 or row >= shape[0] or start + length > shape[1]:
            raise DataError("TOOL_ARGS_INVALID", "RLE 行游程超出数据集范围")
        yield row, start, start + length


def decode_rle(runs, shape):
    mask = np.zeros(tuple(shape[:2]), dtype=bool)
    for row, start, stop in _checked_runs(runs, shape):
        mask[row, start:stop] = True
    return mask


def erase_mask(runs, shape):
    """Only accept sorted, disjoint, positive-length scanlines from the brush."""
    last_row, last_stop = -1, 0
    for row, start, stop in _checked_runs(runs, shape):
        if row < last_row or (row == last_row and start <= last_stop):
            raise DataError('INVALID_REGION', '橡皮笔迹包含重复或乱序的像素区间')
        last_row, last_stop = row, stop
    return decode_rle(runs, shape)


def rle_window(runs, shape):
    """Return a view index and local mask, with the same bounds checks as decode_rle."""
    if not len(runs):
        return np.s_[0:0, 0:0], np.zeros((0, 0), dtype=bool)
    top, left = shape[:2]
    bottom = right = 0
    for row, start, stop in _checked_runs(runs, shape):
        top, left = min(row, top), min(start, left)
        bottom, right = max(row + 1, bottom), max(stop, right)
    mask = np.zeros((bottom - top, right - left), dtype=bool)
    for row, start, length in runs:
        mask[row - top, start - left:start - left + length] = True
    return np.s_[top:bottom, left:right], mask


def rasterize_with_conflicts_v1(document, shape):
    """Frozen R6: label_map NEVER derives from owner/conflict."""
    shape = tuple(shape[:2])
    label_map = np.full(shape, -1, dtype=np.int32)
    owner = np.full(shape, -1, dtype=np.int32)
    conflict = np.zeros(shape, dtype=bool)
    for region in document["regions"]:
        geometry = region["geometry"]
        mask = (polygon_mask(shape, geometry["points"]) if geometry["type"] == "polygon"
                else decode_rle(geometry["rows"], shape))
        op = region.get("op", "add")
        if op == "add":
            index = region["class_index"]
            conflict |= mask & (owner >= 0) & (owner != index)
            owner[mask] = index
            label_map[mask] = index
        else:
            owner[mask] = -1
            conflict[mask] = False
            label_map[mask] = -2 if op == "uncertain" else -1
    return label_map, conflict & (label_map >= 0)


def rasterize_v1(document, shape):
    # R6 uses last-write wins independently of owner and conflict. Interactive
    # edits need just the labels. Confirmation still computes both maps above.
    shape = tuple(shape[:2])
    labels = np.full(shape, -1, dtype=np.int32)
    for region in document["regions"]:
        op = region.get("op", "add")
        value = region["class_index"] if op == "add" else (-2 if op == "uncertain" else -1)
        geometry = region["geometry"]
        if geometry["type"] == "polygon":
            labels[polygon_mask(shape, geometry["points"])] = value
        else:
            for row, start, stop in _checked_runs(geometry["rows"], shape):
                labels[row, start:stop] = value
    return labels


def rasterize(document, shape):
    if document["raster_rule_version"] != 1:
        raise DataError("TOOL_ARGS_INVALID", "不支持的栅格化规则版本")
    return rasterize_v1(document, shape)
