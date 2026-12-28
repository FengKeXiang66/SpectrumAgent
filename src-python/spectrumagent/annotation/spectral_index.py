"""Spectral proposals, connected components and optional spatial verification.

Uses original channel indices and reader values only. No class or project state
is available to these stages. All coordinates refer to full resolution pixels.
"""
from dataclasses import dataclass
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from spectrumagent.data import DataError
from .band_selection import otsu, reading_limits
from .spectral_quality import bad_band_list
from .spectral_units import length_unit


VERSION = '1'
Number = Annotated[float, Field(strict=True)]
Channel = Annotated[Number, Field(ge=0)]
Fraction = Annotated[Number, Field(ge=0, le=1)]
Percentile = Annotated[Number, Field(gt=0, le=100)]
Radius = Annotated[StrictInt, Field(ge=0, le=64)]
Stride = Annotated[StrictInt, Field(ge=1, le=64)]
Sigma = Annotated[Number, Field(ge=0, le=32)]


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, allow_inf_nan=False)


class IndexParameters(Settings):
    operator: Literal['single', 'ratio', 'normalized_difference'] = 'single'
    bands: tuple[Channel, ...] = Field(min_length=1, max_length=2)
    unit: Literal['index', 'nm'] = 'index'
    tolerance_nm: Channel = 4
    polarity: Literal['bright', 'dark'] = 'bright'
    threshold: Number | None = None  # Otsu, recomputed for each image.
    strict_dark: StrictBool = False
    nonnegative: StrictBool = False
    precision: Literal['float32', 'float64'] = 'float64'
    sigma: Sigma = 0
    # Brightness gate on the single channel or the second operand.
    floor_fraction: Fraction = 0
    floor_percentile: Percentile = 99
    floor_stride: Stride = 1
    highlight_band: Channel | None = None
    highlight_percentile: Percentile = 100
    highlight_stride: Stride = 1
    highlight_fraction: Annotated[Number, Field(gt=0, le=1)] = 1
    highlight_sigma: Sigma = 0

    @property
    def channels(self):
        return self.bands if self.highlight_band is None else (*self.bands, self.highlight_band)

    @model_validator(mode='after')
    def check_channels(self):
        if len(self.bands) != (1 if self.operator == 'single' else 2):
            raise ValueError('单波段需要一个波段，比值和归一化差值需要两个波段')
        if self.unit == 'index' and any(not float(b).is_integer() for b in self.channels):
            raise ValueError('原始波段索引必须为从 0 开始的整数')
        if self.unit == 'nm' and min(self.channels) <= 0:
            raise ValueError('波长必须大于 0')
        return self


class ComponentParameters(Settings):
    connectivity: Literal[4, 8] = 8
    components: Literal['all', 'largest'] = 'all'
    min_area: Annotated[StrictInt, Field(ge=1, le=2**31-1)] = 1
    opening: Radius = 0
    closing: Radius = 0
    fill: StrictBool = False
    max_secondary_fraction: Fraction = 1


class SpatialParameters(Settings):
    min_area_fraction: Fraction = 0
    max_area_fraction: Fraction = 1
    # The final contour can differ from the component after refinement. Omit
    # unset overrides so existing frozen schemes keep their geometry identity.
    max_mask_fraction: Annotated[Number, Field(gt=0, le=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    min_support: Fraction = 0
    min_aspect: Channel = 0
    max_aspect: Annotated[Number, Field(gt=0)] | None = None
    min_fill: Fraction = 0
    center_margin: Annotated[Number, Field(ge=0, lt=.5)] = 0
    exclude_border: StrictBool = False

    # Optional annulus test and bright spill removal share the component scale.
    radius_min: Stride = 1
    radius_fraction: Fraction = 0
    ring_threshold: Number | None = None
    ring_coverage: Annotated[Number, Field(ge=0, le=2)] = 0
    highlight_min_opening: Radius = 0
    highlight_opening_fraction: Fraction = 0
    smooth_fraction: Fraction = 0
    mask_cutoff: Annotated[Number, Field(gt=0, lt=1)] = .5
    min_retention: Fraction = 0
    warn_retention: Fraction = 0

    @model_validator(mode='after')
    def compatible(self):
        if self.min_area_fraction > self.max_area_fraction:
            raise ValueError('面积占比下限超过上限')
        if self.max_aspect is not None and self.max_aspect <= self.min_aspect:
            raise ValueError('高宽比上限必须大于下限')
        return self


class Parameters(IndexParameters, ComponentParameters, SpatialParameters):
    """Flat settings for importing presets and legacy callers only."""


def resolve(ds, params: IndexParameters, valid_indices) -> list[int]:
    """Convert requests to original indices. Never silently shift excluded channels."""
    if np.dtype(getattr(ds, 'dtype', float)).kind == 'c':
        raise DataError('INDEX_BANDS', '复数图像不支持实数光谱指数')
    if params.unit == 'nm':
        try:
            unit = length_unit(ds.metadata)
        except ValueError as exc:
            raise DataError('INDEX_BANDS', '波长选取需要可核实的波长单位') from exc
        nm = np.asarray(ds.wavelengths, dtype=float) * (1000 if unit == 'um' else 1)
        if not unit or nm.shape != (ds.shape[2],) or not np.isfinite(nm).all():
            raise DataError('INDEX_BANDS', '缺少可核实的波长或单位，请改用原始波段索引')
        indices = []
        for target in params.channels:
            i = int(np.argmin(abs(nm - target)))
            if abs(nm[i] - target) > params.tolerance_nm:
                raise DataError('INDEX_BANDS', f'未找到 {target:g} ± {params.tolerance_nm:g} nm 的波段')
            indices.append(i)
    else:
        indices = [int(b) for b in params.channels]
    if len(params.bands) == 2 and indices[0] == indices[1]:
        raise DataError('INDEX_BANDS', '两个运算波段映射到了同一通道，请调整选取范围')
    allowed = set(valid_indices)
    flags = bad_band_list(ds)
    for i in indices:
        if not 0 <= i < ds.shape[2] or i not in allowed or (flags and str(flags[i]).strip() == '0'):
            raise DataError('INDEX_BANDS', f'原始索引 {i} 不存在、已排除或标记为坏波段')
    return indices


@dataclass(slots=True)
class Proposal:
    index: np.ndarray
    valid: np.ndarray
    selected: np.ndarray
    highlight_ok: np.ndarray | None
    evidence: dict


@dataclass(slots=True)
class Segmented:
    proposal: Proposal
    labels: np.ndarray
    component_ids: np.ndarray
    settings: ComponentParameters


def _smooth(values, sigma):
    if not sigma:
        return values
    from scipy import ndimage as ndi
    good = np.isfinite(values)
    if good.all():
        return ndi.gaussian_filter(values, sigma)
    # Missing/saturated pixels must neither bleed into neighbours nor be selected.
    weight = ndi.gaussian_filter(good.astype(values.dtype), sigma)
    total = ndi.gaussian_filter(np.where(good, values, 0), sigma)
    return np.divide(total, weight, out=np.full_like(values, np.nan), where=good & (weight > 0))


def _percentile(values, percentile, stride):
    sample = values[::stride, ::stride]
    sample = sample[np.isfinite(sample)]
    return np.percentile(sample, percentile) if sample.size else np.nan


def propose(ds, params: IndexParameters, indices, check) -> Proposal | None:
    """Read only the resolved planes. No valid contrast means no proposal."""
    check()
    h, w = ds.shape[:2]
    raw = ds.read_subimage(range(h), range(w), indices)
    ignore, limit = reading_limits(ds) if hasattr(ds, 'dtype') else (None, None)
    valid = np.isfinite(raw)
    if ignore is not None:
        valid &= raw != ignore
    if limit is not None:
        valid &= raw < limit
    # Own the buffer even if the reader returned a view onto source data.
    planes = raw.astype(params.precision, copy=True)
    planes[~valid] = np.nan
    valid = valid.all(axis=2)
    del raw
    first = _smooth(planes[:, :, 0], params.sigma)
    signal = first if params.operator == 'single' else _smooth(planes[:, :, 1], params.sigma)
    floor = None
    if params.floor_fraction:
        floor = float(params.floor_fraction * _percentile(signal, params.floor_percentile, params.floor_stride))
        if not np.isfinite(floor) or floor <= 0:
            return None
        valid &= signal > floor
    with np.errstate(divide='ignore', over='ignore', invalid='ignore'):
        if params.operator == 'single':
            index = first
        elif params.operator == 'ratio':
            valid &= signal > 0
            index = first / signal
        else:
            index = (first - signal) / (first + signal)
    valid &= np.isfinite(index)
    if params.nonnegative:
        valid &= first >= 0
    values = index[valid]
    if not values.size:
        return None
    low, high = float(values.min()), float(values.max())
    if low == high:
        return None
    cut = params.threshold
    if cut is None:
        cut = otsu(values.astype(float, copy=False), low, high)
    if params.polarity == 'bright':
        selected = index > cut
    elif params.strict_dark and params.threshold is not None:
        # Cross multiplication retains the exact strict boundary of ratio presets.
        selected = first < cut * signal if params.operator == 'ratio' else index < cut
    else:
        selected = index <= cut
    selected &= valid
    if not selected.any():
        return None
    check()
    highlight_ok = None
    ceiling = None
    if params.highlight_band is not None:
        light = planes[:, :, -1]
        ceiling = float(params.highlight_fraction * _percentile(
            light, params.highlight_percentile, params.highlight_stride))
        if not np.isfinite(ceiling):
            return None
        highlight_ok = _smooth(light, params.highlight_sigma) < ceiling
    evidence = dict(version=VERSION, operator=params.operator, indices=list(indices),
                    polarity=params.polarity, threshold=cut, automatic=params.threshold is None,
                    floor=floor, ceiling=ceiling, valid=int(values.size))
    return Proposal(index, valid, selected, highlight_ok, evidence)


def _opening(mask, radius, ndi):
    size = 2 * radius + 1
    return ndi.maximum_filter(ndi.minimum_filter(mask, size), size) if radius else mask


def _components(mask, params, ndi, *, largest):
    labels, _ = ndi.label(mask, structure=ndi.generate_binary_structure(2, 1 if params.connectivity == 4 else 2))
    sizes = np.bincount(labels.ravel())[1:]
    if largest and sizes.size:
        if (sizes.size > 1 and params.max_secondary_fraction < 1 and
                np.partition(sizes, -2)[-2] > params.max_secondary_fraction * sizes.max()):
            return labels, np.empty(0, dtype=int)
        return labels, np.array([sizes.argmax() + 1])
    return labels, np.flatnonzero(sizes >= params.min_area) + 1


def segment(proposal: Proposal | None, params: ComponentParameters, check) -> Segmented | None:
    if proposal is None:
        return None
    check()
    from scipy import ndimage as ndi
    mask = _opening(proposal.selected, params.opening, ndi)
    if params.closing:
        size = 2 * params.closing + 1
        mask = ndi.minimum_filter(ndi.maximum_filter(mask, size), size)
    # Fill before labeling multiple targets to avoid nested duplicate objects.
    largest = params.components == 'largest'
    if params.fill and not largest:
        mask = ndi.binary_fill_holes(mask)
    labels, ids = _components(mask & proposal.valid, params, ndi, largest=largest)
    from .contours import LIMIT, screened_limit
    limit = screened_limit(labels.size) if 'screen_score' in proposal.evidence else LIMIT
    if ids.size > limit:
        raise DataError('AUTO_COMPLEX', f'本图有 {ids.size} 个独立区域，超过 {limit} 个，请调大最小区域或调整阈值')
    if not largest and proposal.evidence.get('screen_version') == '2':
        from .band_screening import split_touching
        from .contours import EXPANDED_LIMIT
        labels, ids = split_touching(proposal, labels, ids, params, check, EXPANDED_LIMIT)
    return Segmented(proposal, labels, ids, params)


def _validate(body, source: Proposal, params: SpatialParameters, components: ComponentParameters, ndi):
    count = int(body.sum())
    if count < components.min_area or not params.min_area_fraction <= count/body.size <= params.max_area_fraction:
        return None
    support = float(source.selected[body].mean())
    if support < params.min_support:
        return None
    (ys, xs), = ndi.find_objects(body, max_label=1)
    h, w = body.shape
    height, width = ys.stop - ys.start, xs.stop - xs.start
    aspect = height / width
    margin = params.center_margin
    if (aspect <= params.min_aspect or (params.max_aspect is not None and aspect >= params.max_aspect)
            or count < params.min_fill * height * width
            or not margin*h < (ys.start + ys.stop)/2 < (1-margin)*h
            or not margin*w < (xs.start + xs.stop)/2 < (1-margin)*w
            or params.exclude_border and (ys.start == 0 or xs.start == 0 or ys.stop == h or xs.stop == w)):
        return None
    radius = max(params.radius_min, round(min(height, width) * params.radius_fraction))
    ring_value = None
    if params.ring_threshold is not None:
        ring = ndi.maximum_filter(body, 2*radius+1) & ~body & source.valid
        if not ring.any() or ring.sum() < params.ring_coverage * radius * (height + width):
            return None
        ring_value = float(np.median(source.index[ring]))
        if (ring_value <= params.ring_threshold if source.evidence['polarity'] == 'dark' else ring_value >= params.ring_threshold):
            return None
    core = body
    if source.highlight_ok is not None:
        opening = max(params.highlight_min_opening, round(radius * params.highlight_opening_fraction))
        cleaned = _opening(body & source.highlight_ok, opening, ndi)
        labels, ids = _components(cleaned, components, ndi, largest=True)
        if not ids.size:
            return None
        core = labels == ids[0]
        if components.fill:
            core = ndi.binary_fill_holes(core)
        core &= body
    if params.smooth_fraction:
        # Bound the kernel for arbitrarily large connected components.
        sigma = min(32., radius * params.smooth_fraction)
        core = body & (ndi.gaussian_filter(core.astype(np.float32), sigma) > params.mask_cutoff)
    area = int(core.sum())
    retained = area / count
    if retained < params.min_retention or area < components.min_area:
        return None
    evidence = dict(source.evidence, support=support, ring=ring_value, retained=retained,
                    original_pixels=count, final_pixels=area)
    return dict(segmentation=core, area=area, bright_edge=retained < params.warn_retention, evidence=evidence)


def refine(segmented: Segmented | None, params: SpatialParameters, check) -> list[dict]:
    result = []
    if segmented is None:
        return result
    from scipy import ndimage as ndi
    from .contours import LIMIT, pack_mask
    # Keep the original allocation budget even for hundreds of targets.
    # 512 packed masks occupy less than 128 full-frame boolean arrays.
    dense = len(segmented.component_ids) > LIMIT
    # Watershed cells are disjoint subsets of the threshold mask. For the
    # default spatial check the only remaining test is minimum component size,
    # applied above. Pack one reusable canvas instead of holding N full masks.
    if (dense and segmented.proposal.evidence.get('split_method') == 'watershed'
            and params == SpatialParameters() and not segmented.settings.fill
            and not segmented.settings.closing and not segmented.settings.opening):
        boxes = ndi.find_objects(segmented.labels)
        canvas = np.zeros(segmented.labels.shape, dtype=bool)
        for i in segmented.component_ids:
            check()
            box = boxes[i-1]
            tile = canvas[box]
            np.equal(segmented.labels[box], i, out=tile)
            area = int(tile.sum())
            evidence = dict(segmented.proposal.evidence, support=1., ring=None, retained=1.,
                            original_pixels=area, final_pixels=area)
            result.append(dict(bits=pack_mask(canvas), area=area, bright_edge=False, evidence=evidence))
            tile.fill(False)
        return result
    for i in segmented.component_ids:
        check()
        body = segmented.labels == i
        if segmented.settings.fill and segmented.settings.components == 'largest':
            body = ndi.binary_fill_holes(body) & segmented.proposal.valid
        candidate = _validate(body, segmented.proposal, params, segmented.settings, ndi)
        if candidate is not None:
            if dense:
                candidate['bits'] = pack_mask(candidate.pop('segmentation'))
            result.append(candidate)
    return result


class InsetParameters(SpatialParameters):
    fraction: Annotated[Number, Field(gt=0, le=.45)] = .05


def relative_inset(segmented, params: InsetParameters, check):
    """Optional refinement. Measure distance inside each object, not across the scene."""
    result = []
    candidates = refine(segmented, params, check)
    if not candidates:
        return result
    from scipy import ndimage as ndi
    from .contours import decode, pack_mask
    for item in candidates:
        check()
        mask = decode(item, segmented.labels.shape)
        (window,) = ndi.find_objects(mask, max_label=1)
        # Explicit background padding makes edge-touching objects symmetric.
        distance = ndi.distance_transform_edt(np.pad(mask[window], 1))[1:-1, 1:-1]
        radius = float(distance.max()) * params.fraction
        mask[window] &= distance > radius
        area = int(mask.sum())
        evidence = item['evidence']
        retained = area / evidence['original_pixels']
        if area < segmented.settings.min_area or retained < params.min_retention:
            continue
        evidence.update(inset_radius=radius, retained=retained, final_pixels=area)
        if 'bits' in item:
            item['bits'] = pack_mask(mask)
        item.update(area=area, bright_edge=retained < params.warn_retention)
        result.append(item)
    return result


class ScreenParameters(Settings):
    polarity: Literal['auto', 'bright', 'dark'] = 'auto'


def _screen_cut(values):
    """Ignore a clipped white/black plateau when estimating the two classes."""
    lo,hi = float(values.min()),float(values.max())
    if not lo<hi:
        return None
    v = values
    for peak in (lo,hi):
        if (v==peak).mean()>.08:
            other = v[v!=peak]
            if other.size>=.45*values.size and other.min()<other.max():
                v=other
    return otsu(v,float(v.min()),float(v.max()))


def _repeated(labels, sizes, minimum):
    # Only apply the repeated-object prior when enough comparable, interior
    # islands exist. Avoid turning the backing sheet or a reference panel
    # into a target just because it also passes the threshold.
    edge = np.unique(np.concatenate((labels[0],labels[-1],labels[:,0],labels[:,-1])))
    valid = sizes>=minimum
    valid[0] = False
    valid[edge] = False
    if valid.sum()<8:
        return None
    typical = np.median(sizes[valid])
    upper = min(8*typical, max(.025*labels.size, 2*typical))
    keep = (sizes>=max(minimum,.16*typical)) & (sizes<=upper)
    keep[0]=False
    if (valid & keep).sum()<8:
        return None
    return keep


def screen_single(ds, params: ScreenParameters, indices, check):
    from .band_screening import screen
    return screen(ds, params, indices, check)


def screen_single_v1(ds, params: ScreenParameters, indices, check):
    """Rank channels on a bounded grid and recompute Otsu at native resolution."""
    from scipy import ndimage as ndi
    h,w = ds.shape[:2]
    if min(h,w)<3 or not indices:
        return None
    ys = np.linspace(0,h-1,min(h,72),dtype=int).tolist()
    xs = np.linspace(0,w-1,min(w,72),dtype=int).tolist()
    edge = np.ones((len(ys),len(xs)),bool)
    edge[1:-1,1:-1] = False
    ignore,limit = reading_limits(ds)
    best = None
    for start in range(0,len(indices),32):
        check()
        block = indices[start:start+32]
        sample = np.asarray(ds.read_subimage(ys,xs,block),dtype=np.float64)
        for k,band in enumerate(block):
            plane = sample[:,:,k]
            valid = np.isfinite(plane)
            if ignore is not None:
                valid &= plane!=ignore
            if limit is not None:
                valid &= plane<limit
            values = plane[valid]
            if values.size<max(8,plane.size*.6) or not (valid & edge).any():
                continue
            cut = _screen_cut(values)
            if cut is None:
                continue
            for polarity in (('bright','dark') if params.polarity=='auto' else (params.polarity,)):
                mask = valid & ((plane>cut) if polarity=='bright' else (plane<=cut))
                labels,_ = ndi.label(mask)
                sizes = np.bincount(labels.ravel())
                keep = _repeated(labels,sizes,5)
                if keep is not None:
                    mask = keep[labels]
                f = mask.sum()/values.size
                if f<.005 or f>.85 or (params.polarity=='auto' and f>.55):
                    continue
                bg = valid & (labels==0)
                if not bg.any():
                    continue
                contrast = plane[mask].mean()-plane[bg].mean()
                separation = contrast**2/max(float(plane[mask].var()+plane[bg].var()+contrast**2),1e-30)
                boundary = np.count_nonzero(mask[1:]!=mask[:-1])+np.count_nonzero(mask[:,1:]!=mask[:,:-1])
                coherence = 1/(1+boundary/max(1,mask.sum()))
                coverage = float(mask[valid & edge].mean())
                score = separation*coherence*(1-coverage)**2*values.size/plane.size
                if keep is not None:
                    score *= 1+min(4,keep.sum()/12)*min(1,f/.12)
                if score>0 and np.isfinite(score) and (best is None or score>best[0]):
                    best = float(score),int(band),polarity,keep is not None
    check()
    if best is None:
        return None
    score,band,polarity,repeated = best
    result = propose(ds,IndexParameters(bands=(band,),polarity=polarity),[band],check)
    if result is None:
        return None
    cut = _screen_cut(result.index[result.valid])
    if cut is None:
        return None
    mask = result.valid & ((result.index>cut) if polarity=='bright' else (result.index<=cut))
    if repeated:
        labels,_ = ndi.label(mask,structure=np.ones((3,3),bool))
        keep = _repeated(labels,np.bincount(labels.ravel()),max(4,int(h*w*.0004)))
        if keep is not None:
            for i,box in enumerate(ndi.find_objects(labels),1):
                if box and keep[i]:
                    sides = [sl.stop-sl.start for sl in box]
                    if max(sides)>6*min(sides):
                        keep[i] = False
            mask = keep[labels]
    result.selected=mask
    result.evidence.update(threshold=cut,screen_score=score,screen_count=len(indices),
                           repeated_filter=bool(repeated and keep is not None))
    return result
