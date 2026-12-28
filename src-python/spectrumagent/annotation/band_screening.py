"""Single-band screening and conservative splitting of touching objects.

Only one physical band defines the foreground. Watershed can partition that
foreground, but cannot add background pixels or fill gaps between objects.
"""
import numpy as np
from scipy import ndimage as ndi

from .band_selection import reading_limits
from .spectral_index import IndexParameters, _repeated, _screen_cut, propose

VERSION = '2'
_NEIGHBOURS = np.ones((3, 3), dtype=bool)


def _foreground(values, valid, cut, polarity):
    return valid & ((values > cut) if polarity == 'bright' else (values <= cut))


def _islands(mask, minimum, *, native=False):
    """Remove a reference panel only if smaller, comparable objects are present."""
    labels, _ = ndi.label(mask, structure=_NEIGHBOURS)
    sizes = np.bincount(labels.ravel())
    keep = _repeated(labels, sizes, minimum)
    if keep is None:
        return None, sizes
    if native:
        for i, box in enumerate(ndi.find_objects(labels), 1):
            if box and keep[i]:
                height, width = (s.stop - s.start for s in box)
                # Narrow frame fragments can resemble isolated targets on the grid.
                y, x = box
                margin = min(y.start, x.start, mask.shape[0] - y.stop, mask.shape[1] - x.stop)
                aspect = max(height, width) / min(height, width)
                if aspect > 6 or (margin < .025 * min(mask.shape) and aspect > 2.5):
                    keep[i] = False
    return keep[labels], sizes


def _rank(plane, valid, edge, cut, polarity, auto):
    raw = _foreground(plane, valid, cut, polarity)
    border = raw[edge].mean()
    if auto and border > .62:
        return None
    # Score the complete foreground first. An arbitrarily small set of bright
    # fragments must not win merely because it contains many similar islands.
    islands, sizes = _islands(raw, 5)
    repeated = islands is not None and (islands.sum() >= .60 * raw.sum() or border > .07)
    mask = islands if repeated else raw
    count = mask.sum()
    coverage = count / valid.sum()
    if not .005 <= coverage <= (.55 if auto else .85):
        return None
    hit, miss = plane[mask], plane[valid & ~raw]
    if not miss.size:
        return None
    gap = abs(hit.mean() - miss.mean())
    if not gap:
        return None
    # Fisher separation penalizes in-object texture. A populated histogram
    # valley is unstable under a small threshold change (blurred edges).
    separation = gap**2 / (gap**2 + 4 * (hit.var() + miss.var()))
    # Otsu returns the last observed value of the lower class. Measuring
    # distance to that sample would penalize a perfectly separated plateau.
    # Only score the margin at the gap midpoint. Keep the actual cut for replay.
    upper = hit.min() if polarity == 'bright' else miss.min()
    midpoint = cut * .5 + upper * .5
    near = (np.abs(hit - midpoint) < gap * .15).mean() + (np.abs(miss - midpoint) < gap * .15).mean()
    noise = sizes[1:][sizes[1:] <= 2].sum() / count
    score = (separation * max(.1, 1 - .65 * near) * max(.1, 1 - noise)
             * (1 - mask[edge].mean())**2 * valid.mean())
    return float(score * (1.1 if repeated else 1)), bool(repeated)


def screen(ds, params, indices, check):
    h, w = ds.shape[:2]
    if min(h, w) < 3 or not indices:
        return None
    ys = np.linspace(0, h - 1, min(h, 112), dtype=int).tolist()
    xs = np.linspace(0, w - 1, min(w, 112), dtype=int).tolist()
    edge = np.ones((len(ys), len(xs)), bool)
    edge[1:-1, 1:-1] = False
    ignore, limit = reading_limits(ds)
    auto = params.polarity == 'auto'
    best = None
    for start in range(0, len(indices), 32):
        check()
        block = indices[start:start+32]
        planes = np.asarray(ds.read_subimage(ys, xs, block), dtype=np.float64)
        for k, band in enumerate(block):
            plane = planes[:, :, k]
            valid = np.isfinite(plane)
            if ignore is not None:
                valid &= plane != ignore
            if limit is not None:
                valid &= plane < limit
            values = plane[valid]
            perimeter = valid & edge
            if values.size < max(8, plane.size * .6) or not perimeter.any():
                continue
            cut = _screen_cut(values)
            if cut is None:
                continue
            for polarity in (('bright', 'dark') if auto else (params.polarity,)):
                ranked = _rank(plane, valid, perimeter, cut, polarity, auto)
                if ranked and np.isfinite(ranked[0]) and ranked[0] > (best[0] if best else 0):
                    best = ranked[0], int(band), polarity, ranked[1]
    check()
    if best is None:
        return None
    score, band, polarity, repeated = best
    result = propose(ds, IndexParameters(bands=(band,), polarity=polarity), [band], check)
    if result is None:
        return None
    cut = _screen_cut(result.index[result.valid])
    if cut is None:
        return None
    mask = _foreground(result.index, result.valid, cut, polarity)
    filtered = False
    if repeated:
        islands, _ = _islands(mask, max(4, int(h * w * .0004)), native=True)
        # Grid sampling can disconnect a large cluster. Do not discard it
        # unless the frame actually contains a border reference/background.
        border = np.r_[mask[0], mask[-1], mask[1:-1, 0], mask[1:-1, -1]].mean()
        if islands is not None and islands.any() and (border > .07 or islands.sum() >= .60 * mask.sum()):
            mask, filtered = islands, True
    result.selected = mask
    result.evidence.update(threshold=cut, screen_score=score, screen_count=len(indices),
                           screen_version=VERSION, repeated_filter=filtered)
    return result


def split_touching(proposal, labels, ids, params, check, limit):
    """Use a marker-controlled watershed only for a dense field of similar peaks."""
    if not ids.size or ids.size >= limit:
        return labels, ids
    sizes = np.bincount(labels.ravel())
    if sizes[ids].max() < .08 * labels.size:
        return labels, ids
    active = np.zeros(len(sizes), bool)
    active[ids] = True
    mask = active[labels]
    background = proposal.valid & ~proposal.selected
    if not background.any():
        return labels, ids
    # Require actual gaps between objects. A textured but solid single sample
    # (or a sheet of calibration material) should never be diced into pieces.
    holes, _ = ndi.label(~mask)
    holesizes = np.bincount(holes.ravel())
    holesizes[np.unique(np.r_[holes[0], holes[-1], holes[:, 0], holes[:, -1], 0])] = 0
    if np.count_nonzero(holesizes >= 4) < 8:
        return labels, ids
    del holes
    check()
    distance = ndi.distance_transform_edt(mask).astype(np.float32)
    radius = np.percentile(distance[mask], 80) / .64
    if not 3 <= radius <= min(96, min(labels.shape) / 6):
        return labels, ids
    base = np.median(proposal.index[background])
    delta = np.median(proposal.index[mask]) - base
    if not np.isfinite(delta) or delta == 0:
        return labels, ids
    scaled = np.zeros(labels.shape, dtype=np.float32)
    scaled[proposal.valid] = np.clip((proposal.index[proposal.valid] - base) / delta, 0, 1.4)
    light = ndi.gaussian_filter(scaled, sigma=radius * .14)
    core = ndi.distance_transform_edt(mask & (light > .87)).astype(np.float32)
    strength = (.20 * np.minimum(distance / radius, 1) + .50 * np.minimum(core / radius, 1) + .30 * light)
    strength = ndi.gaussian_filter(strength, sigma=radius * .12)
    peaks = ((strength == ndi.maximum_filter(strength, size=2 * int(radius * .72) + 1))
             & (distance > radius * .35) & (strength > .45))
    structure = ndi.generate_binary_structure(2, 1 if params.connectivity == 4 else 2)
    markers, count = ndi.label(peaks, structure)
    if count < 12 or count > limit:
        return labels, ids
    # Preserve even faint isolated components that have no local maximum.
    unseeded = np.setdiff1d(ids, labels[peaks])
    if count + len(unseeded) > limit or count + len(unseeded) <= len(ids):
        return labels, ids
    if len(unseeded):
        lookup = np.zeros(len(sizes), dtype=markers.dtype)
        lookup[unseeded] = count + np.arange(1, len(unseeded)+1)
        markers += lookup[labels]
    check()
    from skimage.segmentation import watershed
    regions = watershed(-(.62 * light + .38 * strength), markers, mask=mask, connectivity=structure)
    areas = np.bincount(regions.ravel())[1:]
    median = np.median(areas)
    if (median < params.min_area or np.count_nonzero((areas >= .3*median) & (areas <= 3*median))
            < .75 * len(areas)):
        return labels, ids
    check()
    proposal.evidence['split_method'] = 'watershed'
    return regions, np.flatnonzero(areas >= params.min_area) + 1
