"""Ephemeral target/background separability. No label, draft or path inputs."""
from collections import Counter
from dataclasses import dataclass
from statistics import harmonic_mean, median

import numpy as np

from spectrumagent.data import DataError
from .band_selection import reading_limits
from .spectral_quality import bad_band_list, physical_ceiling


@dataclass(slots=True)
class Evidence:
    target: int
    background: int
    signal: float
    contrast: float
    quality: float
    neighbors: int = 0
    score: float = 0.


@dataclass(slots=True)
class Analysis:
    scores: dict[int, Evidence]
    diagnostics: dict[str, int]
    saturation_known: bool
    valid_range: dict[str, tuple[int, int]]


def sample_rows(shape, runs):
    """Sorted disjoint horizontal runs. Positive lengths indicate target."""
    height, width = shape[:2]
    rows = {}
    groups = []
    end = 0
    for y, x, length in runs:
        stop = x + abs(length)
        if (not 0 <= y < height or not 0 <= x < stop <= width or y*width+x < end
                or len(groups) + abs(length) > 32768):
            raise DataError('BAND_SELECTION', '采样越界、重叠或超过 32768 个像素，请缩小范围后重画')
        end = y*width + stop
        rows.setdefault(y, []).extend(range(x, stop))
        groups.extend([length > 0] * abs(length))
    target = np.asarray(groups, dtype=bool)
    if min(target.sum(), (~target).sum()) < 4:
        raise DataError('BAND_SELECTION', '请在目标和背景各涂至少 4 个不同像素')
    return rows, target


def valid_samples(values, ignore, limit, ceiling, rejected):
    good = np.isfinite(values)
    if ignore is not None:
        good &= values != ignore
    if not good.all():
        rejected['含缺失或无效值'] += 1
    if limit is not None:
        saturated = good & (values >= limit)
        if saturated.any():
            rejected['含声明饱和值'] += 1
            good &= ~saturated
    if ceiling is not None:
        outside = good & ((values < 0) | (values > ceiling * 1.000001))
        if outside.any():
            rejected['超出物理范围'] += 1
            good &= ~outside
    return good


def measure(values, target, ignore, limit, ceiling, rejected, counts):
    good = valid_samples(values, ignore, limit, ceiling, rejected)
    a, b = values[good & target], values[good & ~target]
    counts.append((a.size, b.size))
    n = int(target.sum())
    fraction = min(a.size/n, b.size/(target.size-n))
    count = min(a.size, b.size)
    if count < 4 or fraction < .8:
        rejected['有效不足 4 个或 80%'] += 1
        return None
    # Normalize before either median to bound even extreme opposite readings.
    # The floor also penalizes tiny offsets between two perfectly flat patches.
    scale = float(max(np.abs(a).max(), np.abs(b).max()))
    if scale:
        a, b = a/scale, b/scale
    ma, mb = float(np.median(a)), float(np.median(b))
    spread = float(np.median(np.abs(a-ma)) + np.median(np.abs(b-mb)))
    signal = max(abs(ma), abs(mb))
    contrast = (ma-mb)/(spread + max(.01*signal, 1e-9))
    quality = fraction * min(1., (count/32)**.5)
    return Evidence(a.size, b.size, signal*scale, contrast, quality)


def analyze(ds, indices, runs, *, check=None, valid_counts=None, verify_masks=None, before_read=None):
    rows, target = sample_rows(ds.shape, runs)
    ignore, limit = reading_limits(ds)
    ceiling = physical_ceiling(ds)
    flags = bad_band_list(ds)
    bands = [i for i in indices if not flags or str(flags[i]).strip() != '0']
    if target.size * len(bands) > 16_777_216:
        raise DataError('BAND_SELECTION', f'采样量过大，请将两组像素合计减至 {16_777_216//len(bands)} 以内')
    rejected = Counter()
    if len(indices) != len(bands):
        rejected['头文件坏波段'] = len(indices)-len(bands)
    evidence, counts = {}, []
    # Bound scratch memory independently of image extent and spectral depth.
    step = max(1, 500_000 // target.size)
    for start in range(0, len(bands), step):
        if check:
            check()
        chunk = bands[start:start+step]
        block = np.empty((target.size, len(chunk)), dtype=float)
        offset = 0
        with np.errstate(over='ignore', invalid='ignore'):
            for pos, (y, columns) in enumerate(rows.items()):
                if check and pos and pos % 128 == 0:
                    check()
                if not start and not pos and before_read:
                    before_read()
                block[offset:offset+len(columns)] = ds.read_subimage([y], columns, chunk)[0]
                offset += len(columns)
        for i, column in zip(chunk, block.T):
            item = measure(column, target, ignore, limit, ceiling, rejected, counts)
            if valid_counts is not None:
                valid_counts[i] = counts[-1]
            if verify_masks is not None and i in verify_masks:
                verify_masks[i] = valid_samples(column, ignore, limit, ceiling, Counter())
            if item:
                evidence[i] = item

    typical = float(np.quantile([e.signal for e in evidence.values()], .5, method='nearest')) if evidence else 0.
    reliable = {}
    for i, e in evidence.items():
        if not e.contrast:
            rejected['两组中位数相同'] += 1
        elif abs(e.contrast) < 1:
            rejected['差异相对离散度过小'] += 1
        elif e.signal < typical*.05 or (ceiling and e.signal <= ceiling*1e-5):
            rejected['信号过低'] += 1
        else:
            reliable[i] = e
    scores = {}
    for i, e in reliable.items():
        # Original channel adjacency only. Never bridge an exclusion or BBL gap.
        adjacent = [reliable[j] for j in (i-1, i+1) if j in reliable]
        if any(other.contrast*e.contrast < 0 for other in adjacent):
            rejected['相邻亮暗冲突'] += 1
            continue
        e.neighbors = len(adjacent)
        strength = abs(e.contrast)
        support = sum(min(strength, abs(v.contrast))/max(strength, abs(v.contrast)) for v in adjacent)
        signal_weight = min(1., e.signal/(typical*.25)) if typical*.25 else 1.
        e.score = strength * e.quality * signal_weight * (.6 + .2*support)
        if e.score >= .5:
            scores[i] = e
        else:
            rejected['综合证据不足'] += 1
    valid_range = {key: (min(group), max(group))
                   for key, group in zip(('target', 'background'), zip(*counts))}
    return Analysis(scores, dict(rejected), limit is not None, valid_range)


def rank(analyses, indices):
    common = set(indices)
    for analysis in analyses:
        common.intersection_update(analysis.scores)
    candidates = []
    conflicts = 0
    for i in sorted(common):
        items = [analysis.scores[i] for analysis in analyses]
        bright = items[0].contrast > 0
        if any((e.contrast > 0) != bright for e in items):
            conflicts += 1
            continue
        # Equal image weights, penalize a weak worst case. No pooling of pixels.
        scores = [e.score for e in items]
        stability = min(scores)/max(scores)
        score = harmonic_mean(scores) * (.5 + .5*stability)
        candidates.append(dict(band=i, polarity='bright' if bright else 'dark', score=round(score, 3),
                               target=min(e.target for e in items), background=min(e.background for e in items),
                               contrast=round(median(abs(e.contrast) for e in items), 2),
                               neighbors=min(e.neighbors for e in items), stability=round(stability, 3)))
    candidates.sort(key=lambda item: -item['score'])
    # Prefer distinct spectral neighborhoods, then backfill supported neighbors.
    chosen = []
    for item in candidates:
        if all(abs(item['band']-v['band']) > 1 for v in chosen):
            chosen.append(item)
            if len(chosen) == 5:
                break
    if len(chosen) < 3:
        chosen.extend([v for v in candidates if v not in chosen][:3-len(chosen)])
    chosen.sort(key=lambda item: -item['score'])
    notes, valid_range = [], None
    if len(analyses) == 1:
        valid_range = analyses[0].valid_range or None
        notes.extend(f'{key} {count}' for key, count in analyses[0].diagnostics.items())
    else:
        notes.append(f'共同通过质量筛选 {len(common)} 个，跨图亮暗冲突 {conflicts} 个')
    if not all(analysis.saturation_known for analysis in analyses):
        notes.append('饱和阈值未知，不按数据类型推断')
    return dict(candidates=chosen, images=len(analyses), notes=notes, valid_range=valid_range)
