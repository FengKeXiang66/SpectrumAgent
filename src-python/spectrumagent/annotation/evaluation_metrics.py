"""Geometry first. The same matches and denominators feed every replay method."""
from collections import Counter
import numpy as np

from .raster import decode_rle

IOU = .5
RELATED = .1
HIGH = .8


def bounds(mask):
    y, x = np.nonzero(mask)
    return [int(x.min()), int(y.min()), int(x.max())+1, int(y.max())+1]


def geometry(owner, objects, candidates, complete, ignored, check):
    """Maximize match count, then total IoU. No classes or predictions enter assignment."""
    from scipy.optimize import linear_sum_assignment

    n, m = len(objects), len(candidates)
    sizes = np.bincount(owner.ravel(), minlength=n+1)[1:]
    shared = np.zeros((n, m), dtype=np.int64)
    areas = np.zeros(m, dtype=np.int64)
    boxes, masked = [], []
    for j, c in enumerate(candidates):
        check()
        mask = decode_rle(c['original_rows'], owner.shape)
        boxes.append(bounds(mask))
        areas[j] = mask.sum()
        shared[:, j] = np.bincount(owner[mask], minlength=n+1)[1:]
        masked.append(bool(ignored[mask].any()))
    iou = shared / np.maximum(1, sizes[:, None]+areas-shared)
    valid = iou >= IOU
    left, right = linear_sum_assignment(valid*(min(n, m)+1+iou), maximize=True)
    matches = {int(i): int(j) for i, j in zip(left, right) if valid[i, j]}
    # Topology includes substantial containment even for small fragments.
    links = (shared > 0) & (shared >= RELATED*np.minimum(sizes[:, None], areas))
    rows = []
    for i, obj in enumerate(objects):
        j = matches.get(i)
        issues = [] if j is not None else ['miss']
        if links[i].sum() > 1:
            issues.append('split')
        rows.append(dict(**obj, candidate=j, issues=issues,
                         iou=float(iou[i, j]) if j is not None else None))
    for j, box in enumerate(boxes):
        issues = []
        if links[:, j].sum() > 1:
            issues.append('merge')
        if j not in matches.values():
            issues.append('extra' if shared[:, j].any() else
                          'background' if complete and not masked[j] else 'unmarked')
        if issues:
            rows.append(dict(candidate=j, box=box, issues=issues))
    return rows


def score(rows, predictions, known):
    """Class metrics use matched instances only. Unknown acceptance counts as a false positive."""
    out = []
    for row in rows:
        j = row['candidate']
        if j is None or 'label' not in row:
            continue
        rec = predictions[j]
        truth = row['label'] if row['label'] in known and not row.get('unknown') else None
        guess = rec.get('label_id')
        issues = []
        if truth is None:
            issues.append('unknown_accept' if guess else 'unknown_reject')
        elif not guess:
            issues.append('reject')
        elif truth != guess:
            issues.append('wrong')
        if guess and guess != truth and (rec.get('agreement') or 0) >= HIGH:
            issues.append('high_vote')
        out.append(dict(region=row['region'], candidate=j, truth=truth, guess=guess, issues=issues))
    return out


def summarize(images):
    total = 0
    counts = Counter()
    effort = Counter()
    methods = {}
    for r in images:
        total += 1
        if r['status'] != 'done':
            continue
        rows = r['rows']
        counts.update(images=1, objects=sum('label' in x for x in rows),
                      candidates=r['count'], zero=int(not r['count']), excluded=r['excluded'],
                      matched=sum('label' in x and x['candidate'] is not None for x in rows),
                      complete=int(r['complete']), negatives=int(r['negative']))
        counts.update(k for x in rows for k in x['issues'])
        if r['effort'] is not None:
            effort.update(r['effort'])
            effort['recorded'] += 1
        if r['seconds'] is not None:
            effort.update(seconds=r['seconds'], timed=1)
        for method, result in r['methods'].items():
            item = methods.setdefault(method, dict(counts=Counter(), matrix=Counter(), labels=set()))
            item['labels'].update(result['known'])
            c = item['counts']
            c.update(images=1, objects=sum('label' in x for x in rows),
                     candidates=r['count'], manual=sum(not p['label_id'] for p in result['predictions']))
            for match in result['matches']:
                truth, guess = match['truth'], match['guess']
                if truth:
                    item['labels'].add(truth)
                item['matrix'][truth, guess] += 1
                c.update(matched=1, known=int(bool(truth)), unknown=int(not truth),
                         offered=int(bool(guess)), correct=int(bool(truth and guess == truth)))
                c.update(match['issues'])
    for item in methods.values():
        matrix = item.pop('matrix')
        item['classes'] = [dict(label=k, tp=matrix[k, k],
                                predicted=sum(v for (_, p), v in matrix.items() if p == k),
                                actual=sum(v for (t, _), v in matrix.items() if t == k))
                           for k in sorted(item.pop('labels'))]
        item['confusion'] = [dict(truth=t, guess=p, count=v) for (t, p), v in matrix.items()]
        item['counts']['excluded_images'] = total-item['counts']['images']
    return dict(geometry=counts, methods=methods, excluded_images=total-counts['images'],
                effort=dict(effort, per100_seconds=100*effort['seconds']/effort['timed'] if effort['timed'] else None))
