"""Group statistics from frozen paired counts. No access to labels, predictions or storage."""
from fractions import Fraction
from statistics import mean, stdev

from .band_scoring import METRICS

RULE = 'paired_group_v1'
NAMES = dict(recall='召回率', iou='IoU', precision='精确率', false_rate='背景误选率',
             miss_rate='小区域完全漏选率')
MINIMIZE = {'false_rate', 'miss_rate'}
COUNTS = ('tp', 'fp', 'fn', 'tn', 'small', 'missed', 'partial', 'unrated')


def ratio(counts, metric):
    if metric == 'miss_rate':
        return Fraction(counts['missed'], counts['small']) if counts['small'] else None
    keys = METRICS[metric]
    if any(counts[k] is None for k in keys):
        return None
    total = sum(counts[k] for k in keys)
    return Fraction(counts[keys[0]], total) if total else None


def combine(items):
    return {k: sum(s[k] for s in items) if all(s[k] is not None for s in items) else None
            for k in COUNTS}


def missing(row, letters, metric):
    if row.get('error'):
        return row['error']
    if all(ratio(row['scores'][l], metric) is not None for l in letters):
        return ''
    if metric == 'miss_rate':
        return '没有完整可评小区域'
    if not row['evaluated_bg']:
        return '核实背景全部失效' if row['background_confirmed'] else '缺少核实背景'
    return '至少一个方案没有预测正例'


def paired(rows, letters, metric):
    excluded = {}
    selected = []
    for row in rows:
        if reason := missing(row, letters, metric):
            excluded[str(row['number'])] = reason
        else:
            selected.append(row)
    counts = {l: combine([r['scores'][l] for r in selected]) for l in letters} if selected else {}
    return dict(numbers=[r['number'] for r in selected], excluded=excluded, counts=counts,
                rates={l: float(ratio(c, metric)) for l, c in counts.items()})


def spread(values, scale=1):
    sample = [x * scale for x in values]
    return dict(min=float(min(sample)), max=float(max(sample)),
                sd=stdev(sample) if len(sample) >= 2 else None)


def extremes(values):
    peak = max(map(abs, values.values()))
    return [gid for gid, value in values.items() if abs(value) == peak]


def sensitivity(deltas, metric):
    # Store differences in percentage points, signed as candidate minus baseline.
    overall = mean(deltas.values())
    direction = -1 if metric in MINIMIZE else 1
    result = dict(spread(deltas.values()), by_group={k: float(v) for k, v in deltas.items()},
                  mean=float(overall), largest=extremes(deltas),
                  better=sum(direction*v > 0 for v in deltas.values()),
                  same=sum(v == 0 for v in deltas.values()),
                  worse=sum(direction*v < 0 for v in deltas.values()))
    if len(deltas) >= 3:
        without = {k: mean(v for g, v in deltas.items() if g != k) for k in deltas}
        changes = {k: v-overall for k, v in without.items()}
        result.update(without={k: dict(mean=float(v), change=float(changes[k]), reversed=v*overall < 0)
                               for k, v in without.items()},
                      low=float(min(without.values())), high=float(max(without.values())),
                      influential=extremes(changes), reversal=any(v*overall < 0 for v in without.values()))
    return result


def across(groups, rows, letters, metric):
    counts = {gid: item['metrics'][metric]['counts'] for gid, item in groups.items()
              if item['metrics'][metric]['counts']}
    data = paired(rows, letters, metric)
    values, differences = {}, {}
    if counts:
        for letter in letters:
            sample = {gid: ratio(c[letter], metric) for gid, c in counts.items()}
            values[letter] = dict(spread(sample.values()), mean=float(mean(sample.values())) if len(counts)>1 else None,
                                  pooled=data['rates'][letter],
                                  image_mean=float(mean(ratio(r['scores'][letter], metric)
                                                        for r in rows if r['number'] in data['numbers'])))
            if letter != letters[0] and len(counts) >= 2:
                differences[letter] = sensitivity({
                    gid: 100*(value-ratio(counts[gid][letters[0]], metric)) for gid, value in sample.items()
                }, metric)
    return dict(groups=list(counts), numbers=data['numbers'], values=values, differences=differences)


def choose(training_counts, letters, objective):
    """The entire selection input is the OTHER groups' paired integer counts."""
    usable = [gid for gid, counts in training_counts.items() if counts]
    scores = {l: mean(ratio(training_counts[gid][l], objective) for gid in usable) for l in letters} if usable else {}
    if len(usable) < 2:
        return dict(usable=usable, scores={l: float(v) for l, v in scores.items()}, tied=[], selected=None,
                    reason='选择侧共同可评组不足两个，不能选方案')
    best = (min if objective in MINIMIZE else max)(scores.values())
    tied = [l for l in letters if scores[l] == best]
    return dict(usable=usable, scores={l: float(v) for l, v in scores.items()}, tied=tied, selected=tied[0])


def leave_out(plan, groups, rows_by_group, letters):
    objective = plan['objective']
    folds, wins = [], dict.fromkeys(letters, 0)
    results = {m: [] for m in NAMES}
    for split in plan['folds']:
        decision = choose({g: groups[g]['metrics'][objective]['counts'] for g in split['training']},
                          letters, objective)
        fold = dict(split, **decision, held_scores={}, missing={})
        folds.append(fold)
        letter = decision['selected']
        if not letter:
            continue
        wins[letter] += 1
        # Commit the letter first. Never salvage a failed holdout by dropping failed images.
        held = rows_by_group[split['held']]
        for metric in NAMES:
            data = paired(held, [letter], metric)
            if any(r.get('error') for r in held) or not data['counts']:
                fold['missing'][metric] = '、'.join(f"第{n}张 {why}" for n, why in data['excluded'].items())
                continue
            score = ratio(data['counts'][letter], metric)
            results[metric].append(score)
            fold['held_scores'][metric] = dict(score=float(score), numbers=data['numbers'],
                                               counts=data['counts'][letter], excluded=data['excluded'])
    return dict(folds=folds, wins=wins, successful=len(results[objective]),
                metrics={m: dict(n=len(values), mean=float(mean(values)) if values else None)
                         for m, values in results.items()})


def summarize(plan, rows, letters):
    index = {r['number']: r for r in rows}
    members = {g['id']: [index[n] for n in g['numbers']] for g in plan['groups']}
    groups = {}
    for gid, subset in members.items():
        valid = [r for r in subset if not r.get('error')]
        groups[gid] = dict(metrics={m: paired(subset, letters, m) for m in NAMES},
                           small={l: {k: sum(r['scores'][l][k] for r in valid)
                                      for k in ('small', 'missed', 'partial', 'unrated')} for l in letters})
    result = dict(groups=groups, metrics={m: across(groups, rows, letters, m) for m in NAMES})
    if plan['protocol'] == 'leave_one_group_out':
        result['selection'] = leave_out(plan, groups, members, letters)
    return result
