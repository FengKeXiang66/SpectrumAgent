"""On-demand WebView data. Neither curves nor bitmaps are included in auto/read."""
from base64 import b64encode
from io import BytesIO

import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation, binary_erosion

from spectrumagent.data import DataError
from .engines.sam import SamView
from .raster import decode_rle


def _thumb(rgb, mask):
    y, x = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    pad = max(2, int(max(np.ptp(x), np.ptp(y)) * .16))
    crop = np.s_[max(0,y.min()-pad):y.max()+1+pad, max(0,x.min()-pad):x.max()+1+pad]
    values = rgb[crop].copy()
    core = mask[crop]
    values[~core] //= 2
    values[core & ~binary_erosion(core)] = [255,209,50]
    image = Image.fromarray(values)
    image.thumbnail((112, 80))
    stream = BytesIO()
    image.save(stream, 'PNG')
    return b64encode(stream.getvalue()).decode()


def _curves(dataset, mask, project_reference=False, *, reflectance=True):
    surround = binary_dilation(mask, iterations=3) & ~mask
    bands = dataset.shape[2]
    indices = np.linspace(0, bands-1, min(256,bands), dtype=int)
    sums = np.zeros((2,len(indices)), dtype=float)
    counts = [0,0]
    for row in range(0, mask.shape[0], 8):
        part = slice(row,min(row+8,mask.shape[0]))
        columns = np.flatnonzero(mask[part].any(axis=0) | surround[part].any(axis=0))
        if not columns.size:
            continue
        span = slice(int(columns[0]), int(columns[-1]) + 1)
        block = dataset.read_region(part.start, part.stop, span.start, span.stop)
        if project_reference:
            from .references import valid_pixels
            valid = valid_pixels(dataset, block, reflectance=reflectance)
        else:
            valid = np.isfinite(block).all(axis=2)
        for i, area in enumerate((mask, surround)):
            values = block[area[part, span] & valid]
            counts[i] += len(values)
            sums[i] += values[:,indices].sum(axis=0, dtype=float)
    means = [(sums[i]/n).tolist() if n else None for i,n in enumerate(counts)]
    axis = np.asarray(dataset.wavelengths)
    known = axis.shape == (bands,) and np.isfinite(axis).all() and np.all(np.diff(axis)>0)
    from .spectral_units import length_unit
    try:
        unit = length_unit(dataset.metadata) if known else None
    except ValueError as exc:
        if project_reference:
            raise DataError('AUTO_AXIS_UNIT', str(exc)) from exc
        unit = None
    return dict(mean=means[0], surround=means[1], counts=counts,
                axis=axis[indices].tolist() if unit else (indices+1).tolist(), unit=unit or '波段')


def detail(service, cube, job, request, shape):
    refs = request.candidates if request.mode == 'thumbnails' else [request.candidate_ref]
    available = {c['candidate_ref']:c for c in job['candidates']}
    if not refs or job['status'] != 'ready' or any(ref not in available for ref in refs):
        raise DataError('AUTO_DETAIL', '候选不可用，请刷新')
    if request.mode == 'thumbnails':
        # Never reinterpret a retired frozen view using a different stretch.
        # The verified overlay and region counts can still be shown without it.
        if job['request']['view'].get('stretch', 'auto') not in ('auto', 'none'):
            return dict(images={})
        if service.sessions.resources:
            service.sessions.resources.ensure(int(np.prod(shape))*48,cube=str(cube))
        rgb = service.sam._render(cube, SamView.model_validate(job['request']['view']))
        return dict(images={ref: _thumb(rgb,decode_rle(available[ref]['rows'] or available[ref]['original_rows'],shape)) for ref in refs})
    data, _ = service.registry.readable(cube,raw=False)
    if service.sessions.resources:
        service.sessions.resources.ensure(8*shape[1]*data.shape[2]*24, cube=str(cube))
    candidate = available[refs[0]]
    mask = decode_rle(candidate.get('check_rows', candidate['rows']), shape)
    # Respect declared invalid pixels in the shape diagnostics even without a reference round.
    from .spectral_quality import physical_ceiling
    # Calibrated transmittance also has a ceiling of one.
    reflectance = (data.metadata['measurement']['values']['quantity'] == 'reflectance'
                   and physical_ceiling(data) == 1)
    curves = _curves(data, mask, project_reference=True, reflectance=reflectance)
    return dict(candidate_ref=refs[0], **curves)
