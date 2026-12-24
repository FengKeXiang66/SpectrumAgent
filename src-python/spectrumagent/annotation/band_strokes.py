"""Request-local L1 evidence. Keep coordinates, samples and masks out of receipts."""
from collections import Counter
from hashlib import sha256
import math

import numpy as np

from spectrumagent.data import DataError
from . import band_recommendation as rec
from .band_trials import Problem
from .spectral_quality import physical_ceiling, reading_limits


BOUNDARY = 'L1 仅反映当前笔画。同一批笔画用于推荐和比较，结果可能偏乐观，不能外推整图。'
WEIGHTS = {'balanced': (1, 1), 'target': (2, 1), 'background': (1, 2), 'gentle_background': (2, 3)}
GUIDE = '请打开「波段选区 → 推荐波段」，在目标和背景各涂至少 4 个不同像素，抬笔后再问。也可明确选择 L0 仅比较形态。'


def totals(canvas):
    runs = (canvas.get('strokes') or {}).get('runs', [])
    return sum(n for _, _, n in runs if n > 0), sum(-n for _, _, n in runs if n < 0)


def require_samples(canvas):
    a, b = totals(canvas)
    if canvas.get('strokes') and canvas.get('unfinished', True):
        raise Problem('请先完成画布操作并核对当前波段选区。' + GUIDE, 'strokes')
    if min(a, b) < 4:
        raise Problem(f'已画目标 {a}、背景 {b} 像素。' + GUIDE, 'strokes', 'missing_strokes')
    return a, b


def threshold(values, target, polarity, preference):
    """Scan distinct attainable splits once. Use integer cross-products for ties."""
    levels, inverse = np.unique(values, return_inverse=True)
    if levels.size < 2:
        raise Problem('有效笔画读数相同，没有可实现的分界。', 'threshold')
    a, b = int(target.sum()), int((~target).sum())
    left_a = np.bincount(inverse[target], minlength=len(levels)).astype(np.int64).cumsum()[:-1]
    left_b = np.bincount(inverse[~target], minlength=len(levels)).astype(np.int64).cumsum()[:-1]
    miss, false = (left_a, b-left_b) if polarity == 'bright' else (a-left_a, left_b)
    wa, wb = WEIGHTS[preference]
    cost = wa * miss * b + wb * false * a
    worst = np.maximum(miss * b, false * a)
    best = np.lexsort((levels[:-1], worst, cost))[0]
    return float(levels[best])


def counts(valid, target, selected):
    a, b = valid & target, valid & ~target
    positives, negatives = int(a.sum()), int(b.sum())
    hits, false = int((selected & a).sum()), int((selected & b).sum())
    return dict(target=positives, background=negatives, hits=hits, missed=positives-hits,
                false_hits=false, retention=hits/positives, false_rate=false/negatives)


def enough(valid, target):
    return all((n := int((valid & group).sum())) >= 4 and n*5 >= int(group.sum())*4
               for group in (target, ~target))


class Study:
    """One quality sweep per request, then use only the requested original planes."""

    def __init__(self, snapshot, check, *, verify_bands=()):
        canvas, self.ds = snapshot['canvas'], snapshot['ds']
        self.raw = require_samples(canvas)
        prefix = f'已画目标 {self.raw[0]}、背景 {self.raw[1]} 像素。'
        if not canvas.get('configuration') or not canvas.get('selection'):
            raise Problem('请先完成画布操作并核对当前波段选区。' + GUIDE, 'strokes')
        runs = canvas['strokes']['runs']
        self.valid_counts = {}
        # Application only. At most three 32 KiB vectors, released with this request.
        self.verify_masks = dict.fromkeys(verify_bands)
        try:
            rows, self.target = rec.sample_rows(self.ds.shape, runs)
            self.analysis = rec.analyze(self.ds, snapshot['info']['indices'], runs,
                                        check=check, before_read=snapshot.get("before_read"), valid_counts=self.valid_counts, verify_masks=self.verify_masks)
        except DataError as exc:
            if exc.code != 'BAND_SELECTION':
                raise
            raise Problem(prefix + exc.payload.detail, 'strokes', 'stroke_input') from None
        self.positions = np.array([y*self.ds.shape[1]+x for y, cols in rows.items() for x in cols])
        self.limits = (*reading_limits(self.ds), physical_ceiling(self.ds))
        self.measured = {}
        ranked = rec.rank([self.analysis], self.analysis.scores)
        ranges = self.analysis.valid_range
        self.notes = [prefix + '逐通道有效数 ' + '、'.join(
            f'{name} {lo}–{hi}' for name, (lo, hi) in zip(('目标', '背景'),
            (ranges[k] for k in ('target', 'background') if k in ranges))) +
            f'。通过质量筛选 {len(self.analysis.scores)} 个通道。每类至少 4 像素且有效率 ≥80%，少量笔画仅供初筛。']
        if ranked['notes']:
            self.notes.append('通道质量提示（可重叠）· ' + '，'.join(ranked['notes']) + '。')
        self.notes.append('L1 分母另排除超出声明物理范围的读数。全图分割沿用原有效区，笔画选中按后处理结果计，已有占用只影响可新增。')

    def candidates(self, index, polarity, limit):
        indices = [index] if index is not None else sorted(self.analysis.scores)
        if polarity:
            indices = [i for i in indices if i in self.analysis.scores and
                       (self.analysis.scores[i].contrast > 0) == (polarity == 'bright')]
        items = rec.rank([self.analysis], indices)['candidates'][:limit]
        if not items:
            cause = '没有通过筛选的候选。'
            if index is not None:
                a, b = self.valid_counts.get(index, (0, 0))
                cause = f'#{index} 有效目标 {a}、背景 {b}，未通过筛选。'
            if polarity:
                cause += '已限定亮暗方向，请核对与笔画方向是否冲突。'
            raise Problem(cause + ''.join(self.notes[:2]) + '请补画或另选波段。', 'channel', 'stroke_quality')
        return items

    def sample(self, index, plane, polarity, preference):
        item = self.candidates(index, polarity, 1)[0]
        values = plane.ravel()[self.positions]
        valid = rec.valid_samples(values, *self.limits, Counter())
        if not enough(valid, self.target) or (
                int((valid & self.target).sum()), int((valid & ~self.target).sum())) != self.valid_counts[index]:
            raise Problem('原图与推荐采样的有效数不一致，请核对缺失值和读数声明。', 'strokes')
        proposed = threshold(values[valid], self.target[valid], polarity, preference)
        info = dict(score=item['score'], contrast=item['contrast'], neighbors=item['neighbors'],
                    suggested=proposed, preference=preference)
        return values, valid, info

    def evaluate(self, letter, sample, params, selected, stats, proof, method):
        values, valid, info = sample
        actual = stats['threshold']
        if method == 'strokes' and actual != info['suggested']:
            raise Problem('笔画建议值发生变化，请重新试算。', 'threshold')
        raw = values > actual if params.polarity == 'bright' else values <= actual
        final = selected.ravel()[self.positions]
        local = dict(**info, raw=counts(valid, self.target, raw), selected=counts(valid, self.target, final))
        stats['local'] = local
        proof.update(local=local, sample_valid_hash=sha256(valid).hexdigest(),
                     sample_selected_hash=sha256(valid & final).hexdigest())
        self.measured[letter] = valid, final

    def verify_shared(self, result, schemes, row):
        for item in schemes.values():
            mask = self.verify_masks[item['params']['band']]
            if mask is None or sha256(mask).hexdigest() != item['sample_valid_hash']:
                raise Problem('参与比较的有效笔画已变化，请重新试算。', 'strokes')
        common = np.logical_and.reduce(list(self.verify_masks.values()))
        _, selected = self.measured[row['letter']]
        expected = counts(common, self.target, selected) if enough(common, self.target) else None
        if (result['common_target'] != int((common & self.target).sum())
                or result['common_background'] != int((common & ~self.target).sum())
                or expected != row.get('shared')):
            raise Problem('共同笔画统计与所选方案不同，请重新试算。', 'strokes')

    def compare(self, result):
        masks = self.measured
        common = np.logical_and.reduce([valid for valid, _ in masks.values()])
        result.update(evidence='L1', drawn_target=self.raw[0], drawn_background=self.raw[1],
                      common_target=int((common & self.target).sum()),
                      common_background=int((common & ~self.target).sum()))
        if not enough(common, self.target):
            self.notes.append('共同有效笔画不足每类 4 个或 80%，只列各自结果，不比较优劣。')
            return
        rows = {r['letter']: r for r in result['rows'] if r['letter'] in masks}
        for letter, (_, selected) in masks.items():
            rows[letter]['shared'] = counts(common, self.target, selected)
        if 'A' not in rows:
            return
        a = rows['A']
        for letter, row in rows.items():
            if letter == 'A':
                continue
            row.update(hits_delta=row['shared']['hits']-a['shared']['hits'],
                       false_delta=row['shared']['false_hits']-a['shared']['false_hits'])
            if (a['channel']['index'] == row['channel']['index'] and a['selection'] == row['selection']
                    and a['threshold'] != row['threshold'] and 'added' in row):
                delta = row['threshold']-a['threshold']
                if math.isfinite(delta):
                    row['threshold_delta'] = delta
                row['changed_fraction'] = (row['added']+row['lost'])/result['common']
                row['small_delta'] = row['small']-a['small']
