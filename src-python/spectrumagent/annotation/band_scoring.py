"""Pixel comparisons on paired development images. Display resampling is last."""
from collections import defaultdict

import numpy as np
from PIL import Image

from spectrumagent.data import DataError
from . import band_selection as bands, band_trials as trials
from .raster import rasterize, rasterize_with_conflicts_v1

RULE = 'paired_binary_v1'
METRICS = {'recall': ('tp', 'fn'), 'precision': ('tp', 'fp'),
           'iou': ('tp', 'fp', 'fn'), 'false_rate': ('fp', 'tn')}


def truth(snap):
    doc, labels = snap.document, snap.label_map
    _, conflicts = rasterize_with_conflicts_v1(doc, labels.shape)
    # Repeat the frozen raster rule with operation ordinal as ink. Zero means untouched.
    regions = doc['regions']
    operations = [dict(geometry=r['geometry'], op='add', class_index=i)
                  for i, r in enumerate(regions)]
    owner = rasterize(dict(doc, regions=operations), labels.shape) + 1
    fg = (labels >= 0) & ~conflicts
    bg = (labels == -1) & (owner == 0) & ~conflicts
    ids = [r.get('region_id') for r in regions if r.get('op', 'add') == 'add']
    if not all(ids) or len(ids) != len(set(ids)):
        raise trials.Problem('正式区域标识缺失或重复，请重新核查保存。', 'images')
    if any(r.get('op', 'add') not in ('add', 'erase', 'uncertain') for r in regions):
        bg.fill(False)
    owner[~fg] = 0
    return fg, bg, owner


def ranges(snap):
    fg, bg, owner = truth(snap)
    sizes = np.bincount(owner.ravel())
    regions = {snap.document['regions'][i-1]['region_id']: int(sizes[i])
               for i in range(1, len(sizes)) if sizes[i]}
    return dict(pixels=fg.size, foreground=int(fg.sum()), candidate=int(bg.sum()), regions=regions)


def metric(counts, name):
    keys = METRICS[name]
    if any(counts[k] is None for k in keys):
        return None
    total = sum(counts[k] for k in keys)
    return counts[keys[0]] / total if total else None


def aggregate(rows, letters):
    # Each metric uses the same image set for all letters, including precision with empty predictions.
    valid = [row for row in rows if not row.get('error')]
    summary = {}
    for name, keys in METRICS.items():
        paired = [r for r in valid if all(r['scores'][l][name] is not None for l in letters)]
        values = {}
        for letter in letters:
            items = [r['scores'][letter] for r in paired]
            if items:
                counts = {k: sum(s[k] for s in items) for k in keys}
                values[letter] = dict(mean=sum(s[name] for s in items)/len(items),
                                      pooled=metric(counts, name), counts=counts)
        summary[name] = dict(numbers=[r['number'] for r in paired], values=values)
    tiny = {}
    for letter in letters:
        tiny[letter] = {key: sum(r['scores'][letter][key] for r in valid)
                        for key in ('small', 'missed', 'partial', 'unrated')}
    return dict(metrics=summary, small=tiny, included=len(valid))


def preview(mask, size):
    # Retain the raw prediction separately from scoreability (including ignored predictions).
    return trials.png(Image.fromarray(mask).resize(size, Image.Resampling.NEAREST))


def predict(ds, schemes, check, before_read):
    by_band = defaultdict(list)
    for letter, proof in schemes.items():
        params = bands.Parameters.model_validate(proof['params'])
        by_band[params.band].append((letter, params))
    common = np.ones(ds.shape[:2], bool)
    masks, scores, images = {}, {}, {}
    for index, plans in by_band.items():
        check()
        plane = bands.read_plane(ds, index, check=check, before_read=before_read)
        common &= np.isfinite(plane)
        for letter, params in plans:
            check()
            try:
                _, selected, stats = bands.segment(plane, params)
            except DataError as exc:
                if exc.code != 'BAND_SELECTION':
                    raise
                return dict(error=f'{letter} · #{index} · {exc.payload.detail}，整图不参与比较'), {}
            raw = plane > stats['threshold'] if params.polarity == 'bright' else plane <= stats['threshold']
            masks[letter] = selected, raw
            scores[letter] = dict(threshold=stats['threshold'], predicted=stats['pixels'], valid=stats['valid'])
            if not images:
                images['base'], _ = trials.backdrop(plane, stats)
        del plane
    return (common, masks, scores), images


def score(prediction, images, truth_masks, background, limit, check):
    common, masks, scores = prediction
    fg, bg, owner = truth_masks
    if not background:
        bg.fill(False)
    known = fg | bg
    area = common & known
    positive = fg & common
    negative = bg & common
    result = dict(background=int(bg.sum()), ignored=int((~known).sum()), invalid=int((~common).sum()),
                  lost=int((known & ~common).sum()), common=int(area.sum()), evaluated_fg=int(positive.sum()),
                  evaluated_bg=int(negative.sum()))
    if not result['evaluated_fg']:
        return dict(result, error='共同评价范围为空' if not area.any() else '前景全部失效，无法比较'), {}
    sizes = np.bincount(owner.ravel())
    tiny = (sizes > 0) & (sizes <= limit)
    tiny[0] = False
    complete = tiny & (np.bincount(owner[positive], minlength=len(sizes)) == sizes)
    h, w = area.shape
    scale = min(1, 1536/max(h, w))
    size = (max(1, round(w*scale)), max(1, round(h*scale)))
    # Gray codes are decoded locally. 0 TN, 1 TP, 2 FN, 3 FP, 4/5 ignored absent/present.
    for letter, (selected, raw) in masks.items():
        check()
        hits = positive & selected
        counts = np.bincount(owner[hits], minlength=len(sizes))
        tp = int(hits.sum())
        fp = int((negative & selected).sum()) if result['evaluated_bg'] else None
        row = scores[letter]
        # With picks disallowed, threshold-positive pixels can only be lost to area filtering.
        # A threshold-negative pixel may have been filled and then filtered, so state only its raw test.
        missed = positive & ~selected
        row.update(tp=tp, fn=result['evaluated_fg']-tp, fp=fp,
                   fn_threshold=int((missed & ~raw).sum()), fn_area=int((missed & raw).sum()),
                   fp_fill=int((negative & selected & ~raw).sum()) if fp is not None else None,
                   tn=result['evaluated_bg']-fp if fp is not None else None,
                   small=int(complete.sum()), missed=int((complete & (counts == 0)).sum()),
                   partial=int((complete & (counts > 0) & (counts < sizes)).sum()),
                   unrated=int((tiny & ~complete).sum()))
        row.update({name: metric(row, name) for name in METRICS})
        code = np.zeros(area.shape, np.uint8)
        code[positive] = 2
        code[hits] = 1
        code[negative & selected] = 3
        code[~area] = 4
        code[~area & selected] = 5
        images[letter] = preview(code * 40, size)
    return dict(result, scores=scores), images
