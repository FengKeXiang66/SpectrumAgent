"""Refine an unreviewed SAM proposal using local hyperspectral superpixels."""
import numpy as np

from .raster import decode_rle, encode_rle


def _directions(values):
    return values / np.maximum(np.linalg.norm(values, axis=-1, keepdims=True), 1e-10)


def refine(ds, mask, blank, examples, minimum, check, *, reflectance):
    """Only remove pixels connected to the outer boundary, never grow a mask.

    A local outside ring is a comparison sample, not a background label. Require
    agreement between the surrounding spectra, the deep interior and the
    authorized project references. Abstain when the contrast is inconclusive.
    """
    from scipy import ndimage as ndi
    from .engines.superpixels import slic_map
    from .references import valid_pixels

    y, x = np.nonzero(mask)
    if len(y) < max(64, minimum) or len(y) > mask.size * .5:
        return mask
    a, b = max(0, int(y.min())-5), min(mask.shape[0], int(y.max())+6)
    c, d = max(0, int(x.min())-5), min(mask.shape[1], int(x.max())+6)
    # Bound the feature volume independently of image size and band count.
    if (b-a)*(d-c) > 100_000:
        return mask
    part = mask[a:b, c:d]
    depth = ndi.distance_transform_edt(part)
    interior = depth >= max(2., depth.max()*.6)
    ring = (ndi.binary_dilation(part, iterations=5) & ~ndi.binary_dilation(part, iterations=2)
            & blank[a:b, c:d])
    if min(interior.sum(), ring.sum()) < 12:
        return mask
    check()
    # Average adjacent bands for boundary decisions only. Narrow spikes in
    # noisy dark pixels should not dominate the shape of a local superpixel.
    channels = ds.shape[2]
    if not examples or any(len(r['curve']) != channels for r in examples):
        from .references import fail
        fail('修边图像与参考曲线的有效波段数不一致，请重新核对波段配置并冻结')
    bands = np.linspace(0, channels, min(channels, 16)+1, dtype=int)[:-1]
    widths = np.diff(np.append(bands, channels))
    valid = np.zeros(part.shape, bool)
    raw = np.empty((*part.shape, len(bands)), float)
    step = max(1, 500_000 // (channels*(d-c)))
    for start in range(a, b, step):
        check()
        end = min(start+step, b)
        block = ds.read_region(start, end, c, d)
        valid[start-a:end-a] = valid_pixels(ds, block, reflectance=reflectance)
        if not reflectance:
            block = block.astype(float, copy=False)
        raw[start-a:end-a] = np.add.reduceat(block, bands, axis=2) / widths
        del block
    interior &= valid
    ring &= valid
    if min(interior.sum(), ring.sum()) < 12:
        return mask
    inside = np.median(raw[interior], axis=0)
    outside = np.mean(raw[ring], axis=0)
    contrast = np.linalg.norm(inside-outside)
    if contrast < .08 * max(np.linalg.norm(inside), np.linalg.norm(outside)):
        return mask
    raw[~valid] = outside
    # Smooth spatially for SLIC and the local pixel check, not the block means.
    feature = ndi.gaussian_filter(raw.astype(np.float32), (.8, .8, 0))
    check()
    segments = slic_map(feature, min(1600, max(12, part.size//20)), .18)
    check()
    indices = segments[valid]
    count = np.bincount(indices, minlength=int(segments.max())+1)
    means = np.zeros((len(count), len(bands)))
    np.add.at(means, indices, raw[valid])
    means /= np.maximum(count[:, None], 1)
    refs = _directions(np.add.reduceat(np.array([r['curve'] for r in examples]), bands, axis=1) / widths)
    # Compare each block to its closest authorized material as well as the
    # local interior. A bright/dark change alone is insufficient to trim.
    directions = _directions(means)
    near = np.max(directions @ refs.T, axis=1)
    bg = directions @ _directions(outside)
    fg = directions @ _directions(inside)
    # Projection along the local background-to-interior spectrum estimates
    # where a block lies between the two endmembers (0 outside, 1 inside).
    axis = (inside-outside) / contrast**2
    projection = (means-outside) @ axis
    local = (feature-outside) @ axis
    coherent = np.linalg.norm(means-outside, axis=1) < .52*contrast
    aligned = (bg > near + .002) & (bg > fg + .002)
    distinct = np.linalg.norm(_directions(inside)-_directions(outside)) > .07
    strong = distinct and contrast > .5*max(np.linalg.norm(inside), np.linalg.norm(outside))
    background = (count >= 3) & coherent & (aligned | (strong & (projection < .24)))
    # A block may straddle the actual edge. Protect its object side and
    # permit only strongly background-like pixels on its outer side.
    boundary = distinct & (local < .17) & (projection[segments] < .55) & coherent[segments]
    removable = (background[segments] | boundary) & part & ~interior & valid & (local < .33)
    if removable.sum() < .04*len(y):
        return mask
    # Holes and pixels protected by manual edits must not seed a cut.
    exterior = ~ndi.binary_fill_holes(part) & blank[a:b, c:d]
    rim = part & ndi.binary_dilation(exterior)
    cut = ndi.binary_propagation(removable & rim, mask=removable)
    retained = part & ~cut
    if (cut & rim).sum() < .25*rim.sum() or cut.sum() < .04*len(y) or retained.sum() < max(minimum, .4*len(y)):
        return mask
    if ndi.label(retained)[1] > ndi.label(part)[1]:
        return mask
    result = mask.copy()
    result[a:b, c:d] = retained
    return result


def apply(candidate, ds, blank, examples, minimum, check, *, reflectance):
    before = decode_rle(candidate['rows'], blank.shape)
    after = refine(ds, before, blank, examples, minimum, check, reflectance=reflectance)
    removed = int(before.sum() - after.sum())
    if removed:
        rows = encode_rle(after)
        excluded = encode_rle(before & ~after)
        if len(rows) + len(excluded) > 10_000:
            return
        candidate.update(rows=rows, pixel_count=int(after.sum()), spectral_removed=removed,
                         spectral_excluded=excluded)


def restore(candidate, previous, shape):
    """Reapply a prior boundary cut after a local edit, without reading spectra."""
    if not previous or not previous.get('spectral_excluded'):
        return
    cut = decode_rle(previous['spectral_excluded'], shape)
    mask = decode_rle(candidate['rows'], shape)
    candidate.update(rows=encode_rle(mask & ~cut), pixel_count=int((mask & ~cut).sum()),
                     spectral_excluded=previous['spectral_excluded'], spectral_removed=int((mask & cut).sum()))
