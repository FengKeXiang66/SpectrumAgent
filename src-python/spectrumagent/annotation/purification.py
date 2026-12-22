"""Class-blind spectral refinement of a bounded SAM candidate, never a label writer."""
import numpy as np

from spectrumagent.data import DataError
from .raster import decode_rle, encode_rle
from .spectral_quality import SelectedBands

VERSION = 'pixel-angle-otsu-v1'
# Bound both the input tiles and directions matrix, including on wide cubes.
BLOCK_VALUES = 500_000
MAX_RUNS = 10_000
MIN_SEED = 4


def foreground(library, indices):
    """Keep all authorized foreground examples on the same selected, non-bad bands."""
    positions = {band: i for i, band in enumerate(library['axis']['indices'])}
    if not positions.keys() >= set(indices) or any(len(row['curve']) != len(positions) for row in library['examples']):
        raise DataError('REFERENCE_INVALID', '参考谱波段不匹配，请重新准备')
    return [dict(curve=[row['curve'][positions[i]] for i in indices]) for row in library['examples']]


def summary(candidates):
    rows = [c['purification'] for c in candidates if c.get('purification') and not c['purification'].get('restored')]
    skipped = list(dict.fromkeys(r['trim_skip_reason'] for r in rows if r.get('trim_skip_reason')))
    if any(c.get('purification', {}).get('restored') for c in candidates):
        skipped.append('因材质风险已恢复提纯前的核查范围')
    return dict(before=sum(r['before'] for r in rows), after=sum(r['after'] for r in rows),
                removed=sum(r['removed'] for r in rows), skipped=skipped)


def memory_budget(pixels):
    return pixels * 96 + 48 * 1024**2


def _tiles(ds, mask, check):
    rows, cols = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    if not rows.size:
        return
    top, bottom = int(rows[0]), int(rows[-1])+1
    left, right = int(cols[0]), int(cols[-1])+1
    span = max(1, BLOCK_VALUES // ds.shape[2])
    step = max(1, span // (right-left))
    for y in range(top, bottom, step):
        for x in range(left, right, span):
            tile = np.s_[y:min(bottom, y+step), x:min(right, x+span)]
            if mask[tile].any():
                check()
                yield tile, ds.read_region(tile[0].start, tile[0].stop, tile[1].start, tile[1].stop)


def overlaps(candidates, shape, stats, *, force=False):
    """Resolve conflicts on final pixels, including when replaying a cut after undo."""
    if not force and not stats.get('overlap'):
        return
    owners = np.zeros(shape, np.uint16)
    for c in candidates:
        if c['status'] in ('pending', 'later', 'trim'):
            for y, left, length in c['rows']:
                owners[y, left:left+length] += 1
    for c in candidates:
        if c['status'] == 'pending' and not c.get('parent_ref'):
            c['overlap'] = any((owners[y, x:x+n] > 1).any() for y, x, n in c['rows'])
    stats['overlap'] = sum(bool(c.get('overlap')) for c in candidates if c['status'] == 'pending')


def _unit(values):
    return values / np.maximum(np.linalg.norm(values, axis=1, keepdims=True), 1e-10)


def _local_reference(ds, seed, check, valid):
    # Uniform deterministic sampling caps median storage independently of image size.
    pixels = np.flatnonzero(seed)
    limit = max(MIN_SEED, BLOCK_VALUES // ds.shape[2])
    if len(pixels) > limit:
        seed = np.zeros_like(seed)
        seed.flat[pixels[np.linspace(0, len(pixels)-1, limit, dtype=int)]] = True
    samples = []
    for tile, data in _tiles(ds, seed, check):
        values = data[seed[tile]]
        samples.append(values[valid(values)])
    if not samples:
        return None
    values = np.concatenate(samples)
    if len(values) < MIN_SEED:
        return None
    return np.median(values, axis=0, keepdims=True)


def _angles(ds, mask, curves, valid, check):
    # Each reference describes foreground material. No label or directory is read.
    refs = _unit(curves)
    result = np.full(mask.shape, np.inf)
    for tile, data in _tiles(ds, mask, check):
        keep = mask[tile] & valid(data)
        if not keep.any():
            continue
        directions = _unit(data[keep].astype(float, copy=False))
        closest = np.full(len(directions), -1.)
        stride = max(1, BLOCK_VALUES // len(closest))
        for j in range(0, len(refs), stride):
            check()
            cosines = directions @ refs[j:j+stride].T
            np.maximum(closest, cosines.max(axis=1), out=closest)
        result[tile][keep] = np.degrees(np.arccos(np.clip(closest, -1., 1.)))
    return result


def _threshold(values):
    from skimage.filters import threshold_multiotsu
    if len(values) < MIN_SEED or np.ptp(values) < 1e-5:
        return None
    counts, edges = np.histogram(values, bins=256)
    occupied = np.flatnonzero(counts)
    if len(occupied) < 2:
        return None
    if len(occupied) == 2:
        return float((edges[occupied[0]+1] + edges[occupied[1]]) / 2)
    return float(threshold_multiotsu(values, classes=3)[0])


def apply(candidate, ds, indices, params, minimum, check, *, examples=(), reflectance=False):
    """Start with freshly filtered SAM rows, keeping the original mask for replay."""
    from .references import valid_pixels
    mask = decode_rle(candidate['rows'], ds.shape[:2])
    before = int(mask.sum())
    source = params['source']
    evidence = dict(algorithm=VERSION, source=source, before=before, after=before, removed=0,
                    original=candidate['edge_trim']['original_pixels'], bands=len(indices))
    candidate['purification'] = evidence

    def skip(reason):
        evidence['trim_skip_reason'] = reason

    if before < max(minimum, MIN_SEED):
        return skip('候选过小')
    from scipy import ndimage as ndi
    reader = SelectedBands(ds, indices)

    def valid(data):
        return valid_pixels(reader, data, reflectance=reflectance)

    anchor = None
    if source == 'samples':
        if not examples:
            return skip('缺少可用的人工前景参考谱')
        curves = np.asarray([row['curve'] for row in examples], dtype=float)
        if curves.shape != (len(examples), len(indices)):
            raise DataError('REFERENCE_INVALID', '参考谱的有效波段已变化，请重新准备')
        evidence['references'] = len(examples)
    else:
        if source == 'brush':
            anchor = decode_rle(params['runs'], mask.shape) & mask
            if anchor.sum() < MIN_SEED:
                return skip('目标笔画没有覆盖此候选')
        else:
            distance = ndi.distance_transform_edt(np.pad(mask, 1))[1:-1, 1:-1]
            anchor = distance >= .85 * distance.max()
            del distance
        curves = _local_reference(reader, anchor, check, valid)
        if curves is None:
            return skip('目标笔画与轮廓重合不足' if source == 'brush' else '内部有效样本不足')
    if not np.isfinite(curves).all() or np.any(np.linalg.norm(curves, axis=1) <= 1e-10):
        return skip('参考谱无有效方向')
    angles = _angles(reader, mask, curves, valid, check)
    usable = mask & np.isfinite(angles)
    # Avoid treating the masked exterior or holes as real high-angle observations.
    filtered = ndi.median_filter(angles, size=3)
    usable &= np.isfinite(filtered)
    check()
    limit = _threshold(filtered[usable])
    if limit is None:
        return skip('光谱差异不足')
    near = usable & (filtered <= limit)
    labels, count = ndi.label(near, np.ones((3, 3), dtype=bool))
    if not count:
        return skip('未找到相似的连通区域')
    if anchor is not None:
        anchor &= usable
        votes = np.bincount(labels[anchor], minlength=count+1)[1:]
        if votes.max() < max(MIN_SEED, np.count_nonzero(anchor) * .5):
            return skip('内部样本未形成稳定的相似区域')
        evidence['seed_pixels'] = int(anchor.sum())
    else:
        votes = np.bincount(labels.ravel())[1:]
    if np.count_nonzero(votes == votes.max()) != 1:
        return skip('多个相似区域无法区分')
    keep = labels == votes.argmax()+1
    after = int(keep.sum())
    if after < minimum:
        return skip('相似区域小于最小面积')
    if after == before:
        return skip('候选与参考一致，无需提纯')
    check()
    rows, excluded = encode_rle(keep), encode_rle(mask & ~keep)
    if len(rows)+len(excluded) > MAX_RUNS:
        return skip('边界过于破碎')
    evidence.update(after=after, removed=before-after, threshold=limit,
                    components=int(count), retained=after/before)
    candidate.update(rows=rows, pixel_count=after, spectral_removed=before-after,
                     spectral_excluded=excluded)
