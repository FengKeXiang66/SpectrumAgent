"""Classification input masks. No estimator, fitted transforms or artifact writer."""
from io import BytesIO
from base64 import b64encode

import numpy as np
from PIL import Image
from pydantic import ValidationError

from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import Issue, Recommendation, describe_field, issue_text
from . import inference as core
from .foreground_sources import require

FIELDS = dict(wavelengths_nm=('探测波长', 'nm'), threshold=('亮度阈值', '缩放亮度'),
              top_min=('顶部屏蔽', '行'), bottom_min=('底部屏蔽', '行'),
              left_min=('左侧至少', '列'), right_min=('右侧至少', '列'),
              edge_search_columns=('每侧搜索', '列'), edge_bad_fraction=('异常比例', ''),
              edge_low=('异常下界', '缩放亮度'), edge_high=('异常上界', '缩放亮度'))
CAUSES = ('亮度', '边缘', '质量或邻域', '图像边界')
CURRENT = 'current'
MIB = 1024**2
COLORS = np.array([[30, 200, 150], [250, 180, 30], [219, 67, 139],
                   [108, 108, 233], [50, 177, 255]], dtype=np.float32)


def describe(key, width=None):
    field = describe_field(core.BrightnessEdges, key, key, *FIELDS[key])
    if key in ('left_min', 'right_min') and width:
        field.constraints.maximum = width - 1
        field.constraints.requires = f'左右合计小于 {width} 列'
    if key == 'wavelengths_nm':
        field.constraints.requires = '有限、互异，须命中原始通道'
    if key in ('edge_low', 'edge_high'):
        field.constraints.requires = '下界严格小于上界'
    return field


def problem(key, values, reason, width=None, options=(), current=None):
    field = describe(key, width)
    if key in values:
        field.specified = values[key]
    if current and key in current:
        field.current = current[key]
        field.origin = 'configured'
    rec = Recommendation(tuple(options), '按当前图宽、最近原始通道或字段边界',
                         limitation='需重新试算，未评价分类效果') if options else None
    return Issue(key, 'foreground_parameter', reason, rec).details(field)


def validate(values, current, width=None, wave=None, tolerance=None, *, partial=False, height=None):
    if values.get('mode') == 'none':
        return None
    for key in ('left_min','right_min','top_min','bottom_min','edge_search_columns'):
        if values.get(key, 0) < 0:
            return problem(key, values, '行列数须为非负整数', width, [0], current)
    if not 0 < values.get('edge_bad_fraction', 1) <= 1:
        return problem('edge_bad_fraction', values, '异常比例超出范围', width, [1], current)
    if values.get('edge_low', -np.inf) >= values.get('edge_high', np.inf):
        return problem('edge_high', values, f"必须高于下界 {values['edge_low']}", width, current=current)
    waves = values.get('wavelengths_nm', [])
    if len(waves) != len(set(waves)):
        return problem('wavelengths_nm', values, '请明确不同的探测波长', current=current)
    if height and values.get('top_min', 0) + values.get('bottom_min', 0) >= height:
        key = 'bottom_min' if values.get('top_min', 0) < height else 'top_min'
        return problem(key, values, '上下屏蔽后没有剩余行', current=current)
    if width and values.get('left_min',0) + values.get('right_min',0) >= width:
        key = 'right_min' if values.get('left_min',0) < width else 'left_min'
        return problem(key, values, '屏蔽后没有剩余列', width,
                       [max(0,width-1-values.get('left_min',0))] if key=='right_min' else [0], current)
    if wave is not None:
        for value in waves:
            nearest = float(wave[np.abs(wave-value).argmin()])
            if abs(nearest-value) > tolerance:
                return problem('wavelengths_nm', values, f'{value} nm 超出 ±{tolerance} nm 容差',
                               width, [nearest], current)
    if not partial:
        try:
            core.BrightnessEdges.model_validate(values)
        except ValidationError:
            missing = set(FIELDS) - values.keys()
            return problem(next(iter(sorted(missing)), 'threshold'), values, '请补齐完整亮度参数', width)
    return None


def memory(scene, frozen, count):
    ds, weights = scene[:2]
    h,w,b = ds.shape
    k = frozen['config'].input.neighborhood or frozen['meta']['neighborhood']
    t = weights.shape[1]
    block = min(h,32 + 2*(k//2))*w
    peak = 16*MIB + weights.nbytes + min(h,128)*w*300
    if count:
        peak += h*w*(130+count*12) + block*(40*b+32*t+64)
    else:
        peak += w*b*32
    require(peak <= 768*MIB, '预计峰值超过 768 MiB，请减少方案或换较小代表图。')
    return peak


def screen(scene, frozen, plans, check):
    ds, weights = scene[:2]
    h,w,_ = ds.shape
    meta, spec = frozen['meta'], frozen['config'].input
    target, k = meta['wavelengths_nm'], spec.neighborhood or meta['neighborhood']
    wave = np.asarray(ds.wavelengths)*(1000 if spec.wavelength_unit=='um' else 1)
    rgb_ids = np.abs(wave[:,None]-np.asarray([target[-1],target[len(target)//2],target[0]])).argmin(axis=0)
    preview = np.empty((h,w,3), np.float32)
    levels, candidates, results = {}, {}, {}
    for letter, values in plans.items():
        issue = validate(values, plans[CURRENT], w, wave, spec.nearest_tolerance_nm, height=h)
        if issue:
            results[letter] = dict(error=issue_text(issue), issue=issue)
            continue
        ids = None
        if values['mode']=='none':
            fg = core.NoForeground(mode='none')
        else:
            fg = core.BrightnessEdges.model_validate(values)
            ids = tuple(core.probe_channels(wave, fg, spec.nearest_tolerance_nm))
            if ids not in levels:
                levels[ids] = np.empty((h,w), np.float32)
        candidates[letter] = fg, ids
    if not candidates:
        return dict(results=results)
    for first in range(0,h,32):
        check()
        last = min(first+32,h)
        raw = ds.read_region(first,last,0,w)
        preview[first:last] = raw[:,:,rgb_ids].astype(np.float32)
        for ids,level in levels.items():
            level[first:last] = core.brightness(raw, list(ids), ds)
    del raw
    ready = {}
    for letter,(fg,ids) in candidates.items():
        check()
        level = levels.get(ids)
        try:
            left,right = core.side_widths(level, fg, w)
        except DataError as exc:
            results[letter] = dict(error=exc.payload.detail)
            continue
        reasons = core.exclusion_map(h,w,k//2,level,fg,left,right)
        ready[letter] = level, fg, left, right, reasons
        results[letter] = dict(left=left, right=right, reasons=reasons,
                               channels=[int(i)+1 for i in ids or ()],
                               nm=[float(wave[i]) for i in ids or ()])
    for first in range(0,h,32):
        check()
        last = min(first+32,h)
        low,high = max(0,first-k//2),min(h,last+k//2)
        valid = core.quality_block(ds, weights, spec.quality, low, high, w, masked=bool(meta.get('excluded_ranges_nm')))[1]
        for level,fg,left,right,reasons in ready.values():
            safe = core.valid_centers(valid,k,low,first,last,level,fg,left,right)
            reasons[first:last][safe] = 0
    for row in results.values():
        if 'reasons' in row:
            counts = np.bincount(row['reasons'].ravel(), minlength=5).tolist()
            require(sum(counts)==h*w)
            row.update(total=h*w, kept=counts[0], removed=h*w-counts[0], counts=counts[1:])
    check()
    low,high = np.nanpercentile(preview,[2,99.7],axis=(0,1))
    rgb = np.uint8(np.nan_to_num(np.clip((preview-low)/np.maximum(high-low,1),0,1))*255)
    thumb = Image.fromarray(rgb)
    thumb.thumbnail((800,800),Image.Resampling.NEAREST)
    return dict(results=results, rgb=np.array(thumb), rgb_nm=wave[rgb_ids].tolist())


def delta(row, ref):
    both = int(np.count_nonzero((row['reasons']==0) & (ref['reasons']==0)))
    added, lost = row['kept']-both, ref['kept']-both
    return both, added, lost, row['total']-both-added-lost


def layer(image, letter, reference, kind):
    rgb = image['rgb']
    def codes(key):
        return np.asarray(Image.fromarray(image['results'][key]['reasons']).resize(
            (rgb.shape[1],rgb.shape[0]), Image.Resampling.NEAREST))
    if kind != 'input':
        current = codes(letter)
        include = current == 0
        color = COLORS[current]
        if kind == 'difference':
            before = codes(reference)==0
            color[before & ~include] = [255, 73, 60]
            include = before != include
        elif kind == 'reasons':
            include = ~include
        rgb = rgb.copy()
        rgb[include] = np.uint8(rgb[include]*.28 + color[include]*.72)
    buf = BytesIO()
    Image.fromarray(rgb).save(buf, format='PNG')
    return b64encode(buf.getvalue()).decode('ascii')
