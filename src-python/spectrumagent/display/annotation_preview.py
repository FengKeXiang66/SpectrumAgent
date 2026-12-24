"""Reusable false-color RGB + semi-transparent annotation overlay screenshot renderer."""
from io import BytesIO
import math

import numpy as np
from PIL import Image, ImageColor, ImageDraw

from spectrumagent.annotation.labels import LABEL_COLORS
from spectrumagent.experiments.class_order import class_key
from .falsecolor import map_values, select_feature_bands


DEFAULT_MAX_SIDE = 720


def adaptive_max_side(image_count: int) -> int:
    if image_count <= 12:
        return 720
    if image_count <= 24:
        return 560
    return 440


def _channel_indices(dataset) -> tuple[tuple[int, int, int], list[float] | None]:
    shape = dataset.shape
    bands = shape[2]
    waves = list(dataset.wavelengths) if getattr(dataset, 'wavelengths', None) is not None else []
    if bands >= 3:
        r, g, b, fallback = select_feature_bands(dataset, shape, waves)
        indices = (r, g, b)
    elif bands == 2:
        indices, fallback = (1, 0, 0), True
    else:
        indices, fallback = (0, 0, 0), True
    if not fallback and len(waves) == bands:
        unit = str((getattr(dataset, 'metadata', None) or {}).get('wavelength units') or '').strip().lower()
        factor = 1000.0 if unit in {'um', 'µm', 'μm', 'micrometers', 'micrometer', 'microns', 'micron'} else 1.0
        selected_waves = [round(float(waves[i]) * factor, 2) for i in indices]
    else:
        selected_waves = None
    return indices, selected_waves


def falsecolor_rgb(dataset, *, max_side: int = DEFAULT_MAX_SIDE) -> tuple[np.ndarray, list[float] | None, int]:
    """Read a bounded false-color RGB array (H', W', 3 uint8) aligned with `::stride` masks."""
    height, width = dataset.shape[:2]
    stride = max(1, math.ceil(max(height, width) / max(1, max_side)))
    (r_idx, g_idx, b_idx), preview_waves = _channel_indices(dataset)
    channel_tuple = [r_idx, g_idx, b_idx]
    if hasattr(dataset, 'read_subimage'):
        rows = range(0, height, stride)
        cols = range(0, width, stride)
        planes = {}
        for idx in channel_tuple:
            if idx not in planes:
                planes[idx] = np.asarray(dataset.read_subimage(rows, cols, [idx])[:, :, 0], dtype=np.float32)
        cube = np.stack((planes[r_idx], planes[g_idx], planes[b_idx]), axis=2)
    else:
        row_indices = range(0, height, stride)
        out_h = len(row_indices)
        out_w = len(range(0, width, stride))
        cube = np.empty((out_h, out_w, 3), dtype=np.float32)
        out_row = 0
        chunk = max(32, stride * 16)
        for start in range(0, height, chunk):
            stop = min(height, start + chunk)
            first_offset = (stride - (start % stride)) % stride
            local_rows = range(first_offset, stop - start, stride)
            if not local_rows:
                continue
            block = dataset.read_region(start, stop, 0, width)
            sampled = block[first_offset::stride, ::stride, :][:, :, channel_tuple]
            count = sampled.shape[0]
            cube[out_row:out_row + count] = np.asarray(sampled, dtype=np.float32)
            out_row += count
    rgb = map_values(cube, 'auto')
    return rgb, preview_waves, stride


def _boundary_mask(mask: np.ndarray, region_ids: np.ndarray | None = None) -> np.ndarray:
    """1-pixel inner contour separating each annotated region from background and neighbors."""
    if not mask.any():
        return np.zeros_like(mask, dtype=bool)
    ref = np.where(mask, region_ids, 0) if region_ids is not None else mask.astype(np.int32)
    edge = np.zeros_like(mask, dtype=bool)
    edge[0, :] |= mask[0, :]
    edge[-1, :] |= mask[-1, :]
    edge[:, 0] |= mask[:, 0]
    edge[:, -1] |= mask[:, -1]
    if mask.shape[0] > 1:
        diff_v = ref[1:, :] != ref[:-1, :]
        edge[1:, :] |= mask[1:, :] & diff_v
        edge[:-1, :] |= mask[:-1, :] & diff_v
    if mask.shape[1] > 1:
        diff_h = ref[:, 1:] != ref[:, :-1]
        edge[:, 1:] |= mask[:, 1:] & diff_h
        edge[:, :-1] |= mask[:, :-1] & diff_h
    return edge


def _normalize_hex(color: str | None, fallback_index: int) -> str:
    if isinstance(color, str):
        candidate = color.strip()
        if len(candidate) == 7 and candidate.startswith('#') and all(c in '0123456789abcdefABCDEF' for c in candidate[1:]):
            return candidate.lower()
    return LABEL_COLORS[fallback_index % len(LABEL_COLORS)].lower()


def _brighten(rgb: tuple[int, int, int]) -> np.ndarray:
    arr = np.asarray(rgb, dtype=np.float32)
    return np.clip(arr * 0.85 + 255.0 * 0.15, 0, 255).astype(np.uint8)


def connected_region_map(label_map: np.ndarray) -> np.ndarray:
    """Assign distinct integer region IDs to 4-connected components within each positive class."""
    from scipy.ndimage import label as cc_label

    regions = np.zeros(label_map.shape, dtype=np.int32)
    next_id = 1
    for cid in np.unique(label_map):
        if cid <= 0:
            continue
        comp, count = cc_label(label_map == cid)
        if count:
            mask = comp > 0
            regions[mask] = comp[mask] + (next_id - 1)
            next_id += int(count)
    return regions


def render_annotation_overlay(
    dataset,
    label_map: np.ndarray,
    class_names: dict[int, str],
    class_colors: dict[int, str] | None = None,
    *,
    region_map: np.ndarray | None = None,
    held_out_mask: np.ndarray | None = None,
    held_out_regions: int = 0,
    spatial_line: dict | None = None,
    max_side: int = DEFAULT_MAX_SIDE,
    fill_alpha: float = 0.38,
) -> tuple[bytes, dict]:
    """Render a single intuitive PNG: false-color RGB + semi-transparent class fills + crisp contours."""
    full_h, full_w = dataset.shape[:2]
    rgb, preview_waves, stride = falsecolor_rgb(dataset, max_side=max_side)
    canvas = rgb.astype(np.float32)

    down_labels = label_map[::stride, ::stride]
    down_regions = region_map[::stride, ::stride] if region_map is not None else None
    down_held = held_out_mask[::stride, ::stride] if held_out_mask is not None else None

    if down_held is not None and down_held.any():
        # Subtle muted wash + dashed light-gray contour for held-out regions excluded from this view.
        tint = np.array([210.0, 218.0, 226.0], dtype=np.float32)
        canvas[down_held] = canvas[down_held] * 0.78 + tint * 0.22
        held_edge = _boundary_mask(down_held)
        rows, cols = np.ogrid[:down_held.shape[0], :down_held.shape[1]]
        dashed = ((rows + cols) % 4) < 2
        canvas[held_edge & dashed] = np.array([232.0, 238.0, 245.0], dtype=np.float32)

    present_ids = [int(v) for v in np.unique(label_map) if int(v) > 0 and int(v) in class_names]
    present_ids.sort(key=lambda cid: class_key(class_names[cid]))
    color_lookup = class_colors or {}
    class_stats = []
    total_regions = 0 if region_map is not None else None

    for idx, cid in enumerate(present_ids):
        hex_color = _normalize_hex(color_lookup.get(cid), idx)
        rgb_color = ImageColor.getrgb(hex_color)
        fill = np.asarray(rgb_color, dtype=np.float32)
        border = _brighten(rgb_color).astype(np.float32)

        down_mask = down_labels == cid
        if down_mask.any():
            canvas[down_mask] = canvas[down_mask] * (1.0 - fill_alpha) + fill * fill_alpha
            edge = _boundary_mask(down_mask, down_regions)
            canvas[edge] = border

        full_mask = label_map == cid
        pixel_count = int(full_mask.sum())
        region_count = None
        if region_map is not None:
            rids = np.unique(region_map[full_mask])
            region_count = int(np.count_nonzero(rids > 0))
            total_regions += region_count
        class_stats.append({
            'name': class_names[cid],
            'color': hex_color,
            'pixels': pixel_count,
            'regions': region_count,
        })

    image = Image.fromarray(np.clip(np.rint(canvas), 0, 255).astype(np.uint8), mode='RGB')

    if spatial_line and spatial_line.get('axis') in ('vertical', 'horizontal'):
        horizontal = spatial_line['axis'] == 'horizontal'
        fraction = float(spatial_line.get('fraction', spatial_line.get('position', 0.5)))
        basis = spatial_line.get('basis', 'annotations')
        length = full_h if horizontal else full_w
        low, high = 0, length
        if basis == 'annotations':
            occupied = (label_map > 0) | (held_out_mask if held_out_mask is not None else False)
            if occupied.any():
                indices = np.flatnonzero(np.any(occupied, axis=1 if horizontal else 0))
                low, high = int(indices[0]), int(indices[-1]) + 1
        pos_ratio = (low + fraction * (high - low)) / max(1, length)
        out_w, out_h = image.size
        coord = min((out_h if horizontal else out_w) - 1, max(0, int(round(pos_ratio * (out_h if horizontal else out_w)))))
        draw = ImageDraw.Draw(image)
        line_coords = (0, coord, out_w, coord) if horizontal else (coord, 0, coord, out_h)
        draw.line(line_coords, fill=(255, 232, 72), width=2 if max(out_w, out_h) >= 320 else 1)

    buf = BytesIO()
    image.save(buf, format='PNG', optimize=True)
    stats = {
        'shape': [full_h, full_w],
        'preview_shape': [image.height, image.width],
        'preview_wavelengths_nm': preview_waves,
        'total_annotated_pixels': int((label_map > 0).sum()),
        'total_regions': total_regions,
        'held_out_regions': int(held_out_regions),
        'classes': class_stats,
    }
    return buf.getvalue(), stats
