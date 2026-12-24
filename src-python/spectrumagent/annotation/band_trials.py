"""L0 geometry. All measurements precede display resampling, on original pixels."""
from base64 import b64encode, b64decode
from hashlib import sha256
from io import BytesIO
import math

import numpy as np
from PIL import Image
from scipy import ndimage

from spectrumagent.data import DataError
from spectrumagent.experiments.band_selection import DEFAULT_TOLERANCE_NM
from spectrumagent.parameter_feedback import Issue, Recommendation
from . import band_selection as bands
from .spectral_quality import bad_band_list


class Problem(Exception):
    def __init__(self, reason, field='band', code='band_input', recommendation=None):
        self.issue = Issue(field, code, reason, recommendation, next_action='recheck_band')
        super().__init__(reason)


def channels(ds, info):
    flags = bad_band_list(ds)
    return [i for i in info['indices'] if not flags or str(flags[i]).strip() != '0']


def resolve(ds, info, indices, selector, current):
    kind, value = selector.get('by', 'current'), selector.get('value')
    unit, axis = info['unit'], ds.wavelengths
    match = {}
    if kind == 'current':
        if current is None:
            raise Problem('没有唯一的当前单波段。请切到单波段显示或指定原始 #索引。')
        index = current
    elif kind in ('nm', 'um', 'μm', 'µm'):
        if not unit or not axis or len(axis) != ds.shape[2]:
            raise Problem('缺少可核实的波长轴或单位，请改用原始 #索引。')
        nm = value * (1.0 if kind == 'nm' else 1000.0)
        physical = np.asarray(axis, float) * (1000 if unit == 'um' else 1)
        if not math.isfinite(nm) or not np.isfinite(physical).all() or physical.min() <= 0:
            raise Problem('波长轴或请求值无效，请核对单位或改用 #索引。')
        distance = abs(physical - nm)
        nearest = np.flatnonzero(distance <= distance.min() + 1e-9)
        if len(nearest) != 1:
            raise Problem('最近通道不唯一，请明确指定原始索引 ' +
                          '、'.join(f'#{i}' for i in nearest[:5]) + '。')
        index = int(nearest[0])
        actual = float(physical[index])
        tol = selector.get('tolerance_nm', DEFAULT_TOLERANCE_NM)
        if distance[index] > tol + 1e-9:
            raise Problem(f'{nm:g} nm 最近为 #{index}（{actual:g} nm），超出 {tol:g} nm 容差。请核对波长。',
                          'wavelength', 'outside_tolerance',
                          Recommendation((actual,), '原始轴最近波长（nm）') if index in indices else None)
        match = dict(requested=value, requested_unit=kind, delta_nm=actual-nm, tolerance_nm=tol)
    elif kind == 'index':
        index = value
    elif kind == 'valid':
        if value > len(indices):
            raise Problem(f'有效位置从 1 到 {len(indices)}，请重新指定。')
        index = indices[value-1]
    else:
        index = value - 1
        if kind == 'ordinal' and value <= len(indices) and indices[index] != index:
            raise Problem(f'第 {value} 个原始波段是 #{index}，第 {value} 个有效波段是 #{indices[index]}。请明确编号方式。')
    if index not in indices:
        near = sorted(indices, key=lambda i: (abs(i-index), i))[:2]
        raise Problem(f'#{index} 已禁用或超出范围，请选择有效原始索引。', recommendation=Recommendation(
            tuple(near), '按原始索引距离列出，未替换用户选择'))
    return dict(index=index, original=index+1, valid_position=indices.index(index)+1,
                wavelength=axis[index] if axis else None, unit=unit, **match)


def distribution(plane):
    values = plane[np.isfinite(plane)]
    result = dict(valid=int(values.size))
    if not values.size:
        return result
    low, high = float(values.min()), float(values.max())
    p = np.quantile(values, [.05, .5, .95], method='nearest').tolist()
    result.update(low=low, high=high, p05=p[0], median=p[1], p95=p[2])
    if low != high:
        result['otsu'] = bands.otsu(values, low, high)
    return result


def neighbours(plane, threshold):
    # Equal values stay on the same side of the split, even for integer readers.
    # Avoid an all/none boundary as a generated alternative.
    lower = np.max(plane, where=plane < threshold, initial=-np.inf)
    upper = np.min(plane, where=plane > threshold, initial=np.inf)
    finite = np.isfinite(plane)
    pivot = np.max(plane, where=finite & (plane <= threshold), initial=-np.inf)
    if pivot == threshold:
        left = lower
    else:
        left = np.max(plane, where=finite & (plane < pivot), initial=-np.inf)
    right = upper
    return [float(left) if np.isfinite(left) else None,
            float(right) if np.any(finite & (plane > right)) else None]


def areas(selected, small):
    labels, count = ndimage.label(selected, structure=np.ones((3, 3), bool))
    if not count:
        return dict(small=0), np.zeros_like(selected)
    sizes = np.bincount(labels.ravel())[1:]
    tiny = np.r_[False, sizes <= small]
    return dict(area_min=int(sizes.min()), area_median=float(np.median(sizes)),
                area_max=int(sizes.max()), small=int(tiny.sum())), tiny[labels]


def png(image):
    buffer = BytesIO()
    image.save(buffer, format='PNG', compress_level=2, **({'bits': 2} if image.mode == 'P' else {}))
    return b64encode(buffer.getvalue()).decode('ascii')


def backdrop(plane, dist):
    # One shared neutral background, always taken from A.
    low, high = dist.get('low', 0), dist.get('high', 0)
    gray = np.zeros(plane.shape, np.uint8)
    if high > low:
        scale = max(abs(low), abs(high))
        values = plane / scale
        values -= low / scale
        values *= 255 / (high / scale - low / scale)
        gray[:] = np.where(np.isfinite(values), values, 0).clip(0, 255)
    image = Image.fromarray(gray)
    image.thumbnail((1536, 1536))
    return png(image), image.size


def thumbnail(overlay, size):
    with Image.open(BytesIO(b64decode(overlay['png_base64']))) as image:
        return png(image.resize(size, Image.Resampling.NEAREST))


def evaluate(plane, params, occupied, source):
    candidates, selected, stats = bands.segment(plane, params)
    available = selected & ~occupied
    stats['unmatched_picks'] = bool(params.picks) and not any(candidates[y, x] for y, x in params.picks)
    stats.update(coverage=stats['pixels']/stats['valid'], candidates=int(candidates.sum()),
                 overlap=int((occupied & selected).sum()), available=int(available.sum()))
    evidence = dict(params=params.model_dump(), source=source, threshold=stats['threshold'],
                    unmatched_picks=stats['unmatched_picks'],
                    available=stats['available'], valid_hash=sha256(np.isfinite(plane)).hexdigest(),
                    candidates_hash=sha256(candidates).hexdigest(), selected_hash=sha256(selected).hexdigest(),
                    available_hash=sha256(available).hexdigest())
    evidence['threshold_mode'] = threshold_method(params, source)
    return candidates, selected, available, stats, evidence


def measure(plane, params, occupied, small, known, source):
    candidates, selected, available, stats, evidence = evaluate(plane, params, occupied, source)
    area, tiny = areas(selected, small)
    stats.update(area)
    if not known:
        stats['available'] = evidence['available'] = None
        available.fill(False)
    overlay = bands.overlay(candidates, selected, available)
    return stats, selected, tiny, overlay, evidence


def relative_settings(plane, index, threshold, settings, direction, area_step):
    if direction:
        threshold = neighbours(plane, threshold)[int(direction == 'higher')]
        if threshold is None:
            raise Problem('没有可区分的相邻非空读数分界，原组保留。', 'threshold')
    if area_step:
        params = bands.Parameters(band=index, threshold=threshold, **settings)
        sizes = bands.components_at_threshold(plane, params)[-1][1:]
        current = params.min_area
        if area_step == 'higher':
            near = sizes[sizes >= current]
            value = int(near.min()) + 1 if near.size else None
        else:
            near = sizes[sizes < current]
            value = int(near.max()) if near.size else None
        if value is None:
            raise Problem('没有可改变筛选结果的相邻连通域面积，原组保留。', 'min_area')
        settings = dict(settings, min_area=value)
    return threshold, settings


def threshold_method(params, source):
    if params.threshold is None:
        return 'otsu'
    return {'笔画建议': 'strokes', '下档': 'adjacent', '上档': 'adjacent'}.get(source, 'manual')


def compute(ds, plans, settings, occupied, known, small, generate, check, *, changes=None,
            study=None, preferences=None, alternatives=None, before_read=None):
    """Group reads by index, keeping the original letter even on failure."""
    common = np.ones(occupied.shape, bool)
    rows, images, masks, bindings = {}, {}, {}, {}
    groups = {}
    for letter, channel, threshold, source in plans:
        groups.setdefault(channel['index'], []).append((letter, channel, threshold, source))
    for index, items in groups.items():
        check()
        plane = bands.read_plane(ds, index, check=check, before_read=before_read)
        dist = distribution(plane)
        valid = np.isfinite(plane)
        common &= valid
        if 'base' not in images:
            images['base'], size = backdrop(plane, dist)
        samples = {}
        if study and 'otsu' in dist:
            for pos, (letter, channel, value, source) in enumerate(items):
                config = settings.get(letter, settings['A'])
                sample = study.sample(index, plane, config['polarity'], preferences[letter])
                samples[letter] = sample
                if source == '笔画建议' and value is None:
                    items[pos] = letter, channel, sample[2]['suggested'], source
            if alternatives:
                _, channel, center, _ = items[0]
                lower, higher = neighbours(plane, center)
                choices = {'otsu': (dist['otsu'], 'Otsu'), 'lower': (lower, '下档'), 'higher': (higher, '上档')}
                seen = {center}
                for letter, key in zip('BC', alternatives):
                    value, label = choices[key] if isinstance(key, str) else (key, '手动')
                    if value is None or value in seen:
                        error = '没有相邻非空分界' if value is None else f'阈值 {value} 与前项重复'
                        rows[letter] = dict(letter=letter, error=label+' · '+error)
                        continue
                    seen.add(value)
                    samples[letter] = samples['A']
                    items.append((letter, channel, None if key == 'otsu' else value, label))
        if generate and 'otsu' in dist:
            _, channel, manual, _ = items[0]
            center = dist['otsu'] if manual is None else manual
            for letter, boundary in zip('BC', neighbours(plane, center)):
                if boundary is None:
                    rows[letter] = dict(letter=letter, error='缺少可区分的相邻非空分界')
                else:
                    items.append((letter, channel, boundary, '下档' if letter == 'B' else '上档'))
        for letter, channel, threshold, source in items:
            check()
            config = settings[letter] if letter in settings else settings['A']
            if changes and letter == 'B' and 'otsu' in dist:
                if changes.threshold_step and threshold is None:
                    threshold = dist['otsu']
                threshold, config = relative_settings(plane, index, threshold, config,
                                                      changes.threshold_step, changes.area_step)
            params = bands.Parameters(band=index, threshold=threshold, **config)
            row = rows[letter] = dict(letter=letter, channel=channel, distribution=dist, source=source)
            if 'otsu' not in dist:
                row['error'] = '常数波段，无法分割' if dist['valid'] else '无有效像素'
                continue
            try:
                stats, selected, tiny, overlay, evidence = measure(plane, params, occupied, small, known, source)
            except DataError as exc:
                if exc.code != 'BAND_SELECTION':
                    raise
                row['error'] = exc.payload.detail
                continue
            method = threshold_method(params, source)
            if study:
                study.evaluate(letter, samples[letter], params, selected, stats, evidence, method)
            row.update(stats, threshold_mode=method, selection={**config, 'picks': len(params.picks)})
            masks[letter] = selected, tiny
            images[letter] = thumbnail(overlay, size)
            bindings[letter] = evidence
            del overlay
        del plane
    denominator = int(common.sum())
    if denominator:
        for letter, (mask, tiny) in masks.items():
            check()
            rows[letter]['common_coverage'] = int((mask & common).sum()) / denominator
            if letter == 'A' or 'A' not in masks:
                continue
            base, small_base = masks['A']
            added, lost = common & mask & ~base, common & base & ~mask
            rows[letter].update(added=int(added.sum()), lost=int(lost.sum()),
                                small_lost_pixels=int((lost & small_base).sum()),
                                small_added_pixels=int((added & tiny).sum()))
            for key, changed in (('small_lost_at', lost & small_base), ('small_added_at', added & tiny)):
                if changed.any():
                    y, x = divmod(int(changed.argmax()), changed.shape[1])
                    rows[letter][key] = [x, y]
            # Orange = lost, turquoise = added, blue = retained.
            images['diff'+letter] = thumbnail(bands.overlay(common & base & mask, added | lost, added), size)
    result = dict(common=denominator, rows=[rows[k] for k in sorted(rows)], images=images,
                  small_limit=small, width=ds.shape[1], height=ds.shape[0])
    if study and bindings:
        study.compare(result)
    return result, bindings
