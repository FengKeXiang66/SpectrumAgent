"""Training OOF only. Class numbers are one-based positions in sorted label order."""
from heapq import nsmallest

PAIR_LIMIT = 5


def _count(value):
    return type(value) is int and 0 <= value <= 10**15


def _summary(size, errors):
    top = nsmallest(PAIR_LIMIT + 1, errors, key=lambda p: (-p[2], p[0], p[1]))
    return dict(status='available', class_count=size, truncated=len(top) > PAIR_LIMIT,
                pairs=[dict(truth=i+1, predicted=j+1, count=n) for i, j, n in top[:PAIR_LIMIT]])


def observation_confusion(truth, predicted, labels):
    """Called only after exactly-once coverage. Retain neither labels nor rows."""
    import numpy as np

    wrong = truth != predicted
    size = len(labels)
    # Sparse counts avoid a dense classes-by-classes allocation.
    keys = np.searchsorted(labels, truth[wrong]) * size + np.searchsorted(labels, predicted[wrong])
    indices, counts = np.unique(keys, return_counts=True)
    return _summary(size, ((*divmod(int(k), size), int(n)) for k, n in zip(indices, counts)))


def sample_confusion(report):
    """Project a SampleScorer role. Exclusions and abstentions are disjoint."""
    missing = dict(status='unavailable')
    if not isinstance(report, dict):
        return missing
    for key in ('included', 'excluded'):
        if _count(report.get(key)):
            missing[key] = report[key]
    exclusions = report.get('exclusion_counts')
    if isinstance(exclusions, dict) and _count(exclusions.get('tie')):
        missing['excluded_ties'] = exclusions['tie']
    metrics = report.get('metrics')
    if not isinstance(metrics, dict):
        return missing
    matrix = metrics.get('confusion')
    if not isinstance(matrix, list) or not matrix:
        return missing
    size = len(matrix)
    labels = metrics.get('confusion_labels')
    if labels is not None and (not isinstance(labels, list) or len(labels) != size):
        return missing
    if any(not isinstance(row, list) or len(row) != size or
           not all(_count(n) for n in row) for row in matrix):
        return missing
    unclassified = metrics.get('unclassified')
    if 'confusion_unclassified' in metrics:
        extra = metrics['confusion_unclassified']
        if not isinstance(extra, list) or len(extra) != size or not all(_count(n) for n in extra):
            return missing
        if unclassified is not None and unclassified != sum(extra):
            return missing
        unclassified = sum(extra)
    if unclassified is not None and not _count(unclassified):
        return missing
    total = sum(map(sum, matrix)) + (unclassified or 0)
    for expected in (metrics.get('n'), report.get('included')):
        if expected is not None and (not _count(expected) or total != expected):
            return missing
    errors = ((i, j, n) for i, row in enumerate(matrix) for j, n in enumerate(row) if i != j and n)
    out = {**missing, **_summary(size, errors)}
    if unclassified is not None:
        out['unclassified'] = unclassified
    return out


def public_confusion(value, sample):
    """Recheck compact archives and nested historical summaries independently."""
    out = dict(status='unavailable')
    if not isinstance(value, dict):
        return out
    if sample:
        for key in ('included', 'excluded', 'excluded_ties', 'unclassified'):
            if _count(value.get(key)):
                out[key] = value[key]
    size, pairs = value.get('class_count'), value.get('pairs')
    if (value.get('status') != 'available' or not _count(size) or not size
            or not isinstance(pairs, list) or len(pairs) > PAIR_LIMIT
            or type(value.get('truncated')) is not bool):
        return out
    errors = {}
    for pair in pairs:
        if not isinstance(pair, dict):
            return out
        i, j, n = (pair.get(k) for k in ('truth', 'predicted', 'count'))
        if (not all(_count(x) and x for x in (i, j, n)) or max(i, j) > size
                or i == j or (i, j) in errors):
            return out
        errors[i, j] = n
    out.update(_summary(size, ((i-1, j-1, n) for (i, j), n in errors.items())))
    out['truncated'] = value['truncated']
    return out
