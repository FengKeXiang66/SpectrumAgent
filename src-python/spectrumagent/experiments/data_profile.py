"""Read-only spectral diagnostics; only bounded aggregate facts enter the agent."""
import base64
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256 as content_sha256
from itertools import combinations
import json
from pathlib import Path
import re
from time import time
from typing import Literal, get_args
from uuid import UUID, uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.actions.evidence import output_root
from spectrumagent.agent.workflow_rules import training_inspectable
from spectrumagent.data import DataError
from spectrumagent.exports.common import safe_path
from spectrumagent.storage import guard
from .inputs import WAVELENGTH_UNITS
from .schema import grid_hint, segment_edges
from .service import encode, sha256, write_json


SourceKind = Literal['project_csv', 'workspace_annotations', 'active_draft']
PlotName = Literal['mean_curves.png', 'band_separability.png', 'processed_mean_curves.png', 'processed_band_separability.png']
PLOTS = get_args(PlotName)
ANNOTATION_PLOT = re.compile(r'^annotation_\d{3}\.png$')
MAX_ANNOTATION_PREVIEWS = 40
REPORT_LIMIT = 32 * 1024 * 1024
CAP = 20_000
MAX_CAP = 100_000
SEED = 42
EPSILON = 1e-12
NOTICE = '探索性数据体检，仅作分布与质量观察，不替代独立测试评价'
DISTANCES = {
    'sam_deg': '光谱角 SAM 比较曲线方向，单位为度。整体正比例缩放不改变光谱角。',
    'cosine': '余弦距离比较曲线方向，越小越相似，主要反映形状差异。',
    'euclidean': '欧氏距离比较逐波段差值，受整体亮度、光谱幅值和数值单位影响。',
}
SKIPPED = '至少需要两个有有效光谱的类别；无标签或单类数据只显示质量统计与均值曲线。'


def public_name(value, fallback):
    from spectrumagent.agent.llm import ABSOLUTE_FRAGMENT, _egress_blocked

    name = ' '.join(str(value or '').split())[:100]
    return name if name and not ABSOLUTE_FRAGMENT.search(name) and not _egress_blocked(name) and '\\' not in name else fallback


@dataclass
class ProfileInput:
    name: str
    features: int
    waves: np.ndarray | None
    batches: Iterable[tuple[np.ndarray, list[str | None] | None]]
    note: str
    targets: object = None


def wavelength_axis(values, unit, features):
    factors = dict.fromkeys(WAVELENGTH_UNITS['nm'], 1) | dict.fromkeys(WAVELENGTH_UNITS['um'], 1000)
    factor = factors.get(str(unit or '').lower())
    if values is None or factor is None:
        return None
    waves = np.asarray(values, dtype=float) * factor
    if (waves.shape != (features,) or not np.isfinite(waves).all() or np.any(waves <= 0)
            or np.any(np.diff(waves) <= 0)):
        return None
    return waves


def blocks(X, labels):
    for start in range(0, len(X), 2048):
        yield X[start:start+2048], labels[start:start+2048] if labels is not None else None


class ObservationSample:
    """Retain the smallest random keys per class for uniform, bounded sampling."""

    def __init__(self, cap_per_class=None):
        self.cap = CAP if cap_per_class is None else cap_per_class
        if type(self.cap) is not int or not 1 <= self.cap <= MAX_CAP:
            raise DataError('DATA_PROFILE_INPUT_INVALID', f'体检每类上限须为 1 至 {MAX_CAP} 的整数。',
                            reason_code='profile_cap_invalid')
        self.rng = np.random.default_rng(SEED)
        self.counts = defaultdict(int)
        self.valid = defaultdict(int)
        self.rows = {}
        self.cutoffs = {}
        self.n = self.nan = self.inf = self.flat = self.zero = self.small_norm = 0

    def _merge_indexed(self, label, source, indices, scores, scale=None):
        count = len(indices)
        self.valid[label] += count
        if label not in self.rows:
            if count > self.cap:
                keep = np.argpartition(scores, self.cap - 1)[:self.cap]
                indices, scores = indices[keep], scores[keep]
            sample = (np.divide(source[indices], scale, dtype=np.float64) if scale is not None
                      else np.array(source[indices], dtype=np.float64, copy=True))
            self.rows[label] = (sample, scores.copy())
            if len(scores) >= self.cap:
                self.cutoffs[label] = float(scores.max())
            return

        previous, previous_scores = self.rows[label]
        prev_len = len(previous_scores)
        if prev_len < self.cap:
            total = prev_len + count
            if total <= self.cap:
                added = (np.divide(source[indices], scale, dtype=np.float64) if scale is not None
                         else np.asarray(source[indices], dtype=np.float64))
                merged_rows = np.concatenate((previous, added))
                merged_scores = np.concatenate((previous_scores, scores))
                self.rows[label] = (merged_rows, merged_scores)
                if total == self.cap:
                    self.cutoffs[label] = float(merged_scores.max())
                return
            all_scores = np.concatenate((previous_scores, scores))
            keep = np.argpartition(all_scores, self.cap - 1)[:self.cap]
            keep_prev = keep[keep < prev_len]
            keep_new = keep[keep >= prev_len] - prev_len
            added = (np.divide(source[indices[keep_new]], scale, dtype=np.float64) if scale is not None
                     else np.asarray(source[indices[keep_new]], dtype=np.float64))
            merged_rows = np.concatenate((previous[keep_prev], added))
            merged_scores = np.concatenate((previous_scores[keep_prev], scores[keep_new]))
            self.rows[label] = (merged_rows, merged_scores)
            self.cutoffs[label] = float(merged_scores.max())
            return

        cutoff = self.cutoffs[label]
        take = scores < cutoff
        if not take.any():
            return
        cand_idx = indices[take]
        cand_scores = scores[take]
        k = len(cand_scores)
        if k > self.cap:
            top = np.argpartition(cand_scores, self.cap - 1)[:self.cap]
            cand_idx, cand_scores = cand_idx[top], cand_scores[top]
            k = self.cap
        worst = np.argpartition(previous_scores, self.cap - k)[self.cap - k:]
        worst = worst[np.argsort(previous_scores[worst])[::-1]]
        inc_order = np.argsort(cand_scores)
        r = int(np.count_nonzero(cand_scores[inc_order] < previous_scores[worst]))
        if r:
            dst = worst[:r]
            chosen = cand_idx[inc_order[:r]]
            previous[dst] = (np.divide(source[chosen], scale, dtype=np.float64) if scale is not None
                             else source[chosen])
            previous_scores[dst] = cand_scores[inc_order[:r]]
            self.cutoffs[label] = float(previous_scores.max())

    def add(self, X, labels, *, scale=None):
        arr = np.asarray(X)
        if not len(arr):
            return
        self.n += len(arr)
        if arr.dtype.kind in ('i', 'u'):
            rmin = arr.min(axis=1)
            rmax = arr.max(axis=1)
            finite = None
            self.flat += int(np.count_nonzero(rmin == rmax))
            zeros = (rmin == 0) & (rmax == 0)
            zcount = int(np.count_nonzero(zeros))
            self.zero += zcount
            eff_scale = 1.0 if scale is None else float(scale)
            if 1.0 / eff_scale > EPSILON:
                self.small_norm += zcount
            else:
                cand = (np.maximum(np.abs(rmin.astype(np.float64)), np.abs(rmax.astype(np.float64)))
                        / eff_scale <= EPSILON)
                if cand.any():
                    sub = np.divide(arr[cand], eff_scale, dtype=np.float64)
                    self.small_norm += int(np.count_nonzero(np.linalg.norm(sub, axis=1) <= EPSILON))
        else:
            arr = np.asarray(arr, dtype=np.float64)
            if scale is not None and scale != 1.0:
                arr = np.divide(arr, scale, dtype=np.float64)
            scale = None
            rmin = arr.min(axis=1)
            rmax = arr.max(axis=1)
            bad = ~(np.isfinite(rmin) & np.isfinite(rmax))
            if bad.any():
                bad_v = arr[bad]
                self.nan += int(np.isnan(bad_v).any(axis=1).sum())
                self.inf += int(np.isinf(bad_v).any(axis=1).sum())
                finite = ~bad
                rmin_ok, rmax_ok = rmin[finite], rmax[finite]
                valid_idx = np.flatnonzero(finite)
            else:
                finite = None
                rmin_ok, rmax_ok = rmin, rmax
                valid_idx = None
            self.flat += int(np.count_nonzero(rmin_ok == rmax_ok))
            self.zero += int(np.count_nonzero((rmin_ok == 0) & (rmax_ok == 0)))
            cand = np.maximum(np.abs(rmin_ok), np.abs(rmax_ok)) <= EPSILON
            if cand.any():
                sub = arr[valid_idx[cand]] if valid_idx is not None else arr[cand]
                self.small_norm += int(np.count_nonzero(np.linalg.norm(sub, axis=1) <= EPSILON))

        keys = self.rng.random(len(arr))
        if labels is None:
            self.counts[None] += len(arr)
            idx = np.arange(len(arr), dtype=np.intp) if finite is None else np.flatnonzero(finite)
            if len(idx):
                self._merge_indexed(None, arr, idx, keys[idx], scale=scale)
            return
        if isinstance(labels, np.ndarray) and labels.dtype.kind != 'O':
            for label in np.unique(labels).tolist():
                mask = labels == label
                self.counts[label] += int(np.count_nonzero(mask))
                idx = np.flatnonzero(mask if finite is None else (mask & finite))
                if len(idx):
                    self._merge_indexed(label, arr, idx, keys[idx], scale=scale)
            return
        if len(arr) <= 1024:
            groups = defaultdict(list)
            for i, label in enumerate(labels):
                self.counts[label] += 1
                if finite is None or finite[i]:
                    groups[label].append(i)
            for label, indices in groups.items():
                idx = np.asarray(indices, dtype=np.intp)
                self._merge_indexed(label, arr, idx, keys[idx], scale=scale)
            return
        label_arr = np.asarray(labels, dtype=object)
        has_none = False
        seen = []
        for item in dict.fromkeys(labels):
            if item is None:
                has_none = True
            else:
                seen.append(item)
        if has_none:
            mask = np.fromiter((v is None for v in labels), dtype=bool, count=len(arr))
            self.counts[None] += int(np.count_nonzero(mask))
            idx = np.flatnonzero(mask if finite is None else (mask & finite))
            if len(idx):
                self._merge_indexed(None, arr, idx, keys[idx], scale=scale)
        for label in seen:
            mask = label_arr == label
            self.counts[label] += int(np.count_nonzero(mask))
            idx = np.flatnonzero(mask if finite is None else (mask & finite))
            if len(idx):
                self._merge_indexed(label, arr, idx, keys[idx], scale=scale)


def distance(metric, X, center):
    if metric == 'euclidean':
        return np.linalg.norm(X - center, axis=1)
    dot = (X / np.linalg.norm(X, axis=1)[:, None]) @ (center / np.linalg.norm(center))
    dot = np.clip(dot, -1., 1.)
    return np.degrees(np.arccos(dot)) if metric == 'sam_deg' else 1. - dot


def distance_summary(groups, names):
    prepared = {}
    for key, X in groups.items():
        keep = np.linalg.norm(X, axis=1) > EPSILON
        retained = X if keep.all() else X[keep]
        if len(retained):
            prepared[key] = (retained, retained.mean(axis=0))
    if len(prepared) < 2:
        return {}

    metrics = {}
    for metric, explanation in DISTANCES.items():
        centers, statistics = [], []
        for key, (X, center) in prepared.items():
            if metric != 'euclidean' and np.linalg.norm(center) <= EPSILON:
                continue
            d = distance(metric, X, center)
            centers.append(center)
            statistics.append(dict(name=names[key], n=len(d), mean=float(d.mean()), std=float(d.std()),
                                   median=float(np.median(d))))
        if len(centers) < 2:
            metrics[metric] = dict(explanation=explanation, within=statistics, between=[], separability=[],
                                   closest=None, note='至少两个类别中心须具有非零范数才能比较光谱方向。')
            continue
        centers = np.asarray(centers)
        pairs = [distance(metric, centers, center).tolist() for center in centers]
        for i, row in enumerate(pairs):
            row[i] = 0.0
        ratios = []
        closest = None
        for i, row in enumerate(pairs):
            values = []
            for j, value in enumerate(row):
                denominator = (statistics[i]['std'] + statistics[j]['std']) / 2
                separation = value / denominator if i != j and denominator > EPSILON else None
                values.append(separation)
                if j > i and separation is not None and (closest is None or separation < closest['ratio']):
                    closest = dict(first=statistics[i]['name'], second=statistics[j]['name'],
                                   distance=value, ratio=separation)
            ratios.append(values)
        metrics[metric] = dict(explanation=explanation, within=statistics, between=pairs, separability=ratios,
                               closest=closest, note=None)
    return metrics


def band_scores(groups, positions):
    count, classes = sum(map(len, groups.values())), len(groups)
    if classes < 2 or count <= classes:
        return None, [], []
    means = np.stack([X.mean(axis=0) for X in groups.values()])
    sizes = np.asarray([len(X) for X in groups.values()])
    mean = np.average(means, axis=0, weights=sizes)
    between = (sizes[:, None] * (means - mean)**2).sum(axis=0) / (classes - 1)
    within = sum(np.square(X - center).sum(axis=0) for X, center in zip(groups.values(), means)) / (count - classes)
    # Compare variances in squared spectral units. Suppress floating-point residue of constant bands.
    floor = (np.maximum(1.0, np.max(np.abs(means), axis=0)) * EPSILON)**2
    scores = np.divide(between, within, out=np.zeros_like(between), where=within > floor)
    order = np.argsort(-scores, kind='stable')[:32]
    top = [dict(band=int(i)+1, position=float(positions[i]), score=float(scores[i])) for i in order if scores[i] > 0]
    ranges = []
    for band in sorted(row['band'] for row in top):
        position = float(positions[band-1])
        if ranges and ranges[-1]['last_band'] == band - 1:
            ranges[-1].update(last_band=band, stop=position)
        else:
            ranges.append(dict(first_band=band, last_band=band, start=position, stop=position))
    return scores, top, ranges


def analyze(source, *, cap_per_class=None, check=lambda: None, excluded=()):
    sample = ObservationSample(cap_per_class)
    for batch in source.batches:
        check()
        if len(batch) == 3:
            sample.add(batch[0], batch[1], scale=batch[2])
        else:
            sample.add(batch[0], batch[1])
    if not sample.n:
        raise DataError('DATA_PROFILE_INPUT_REQUIRED', '当前来源没有可分析的观测。')
    labels = sorted(key for key in sample.counts if key is not None)
    names = {None: '无分类标签'}
    for i, label in enumerate(labels, 1):
        name = public_name(label, f'类别 {i}')
        names[label] = name if name not in names.values() else f'{name}（类别 {i}）'
    groups = {key: sample.rows[key][0] for key in labels if key in sample.rows}
    valid = sum(sample.valid.values())
    axis = source.waves if source.waves is not None else np.arange(1, source.features+1, dtype=float)
    # Keep all finite observations in the distribution; only distances require nonzero norms.
    distributions = [dict(name=names[key], count=sample.counts[key], fraction=sample.counts[key]/sample.n,
                          valid_count=sample.valid[key], selected_count=len(sample.rows[key][0]) if key in sample.rows else 0)
                     for key in [*labels, *([None] if None in sample.counts else [])]]
    class_counts = [sample.counts[key] for key in groups]
    imbalance = max(class_counts)/min(class_counts) if len(class_counts) >= 2 else None
    distances = distance_summary(groups, names)
    scores, top, ranges = band_scores(groups, axis)
    # Mixed labeled/unlabeled datasets display only the known class curves.
    if labels:
        curves = [(names[key], X) for key, X in groups.items()]
    else:
        curves = [('Overall', sample.rows[None][0])] if valid else []
    equal = not bool(grid_hint(source.waves)) if source.waves is not None and len(source.waves) >= 2 else None
    summary = dict(source_name=source.name, source_note=source.note, notice=NOTICE, total_count=sample.n, valid_count=valid,
                   feature_count=source.features, wavelength_range_nm=[float(axis.min()), float(axis.max())] if source.waves is not None else None,
                   equidistant=equal, sg_ready=equal is True and source.features >= 3, classes=distributions,
                   sampled=any(count > sample.cap for count in sample.valid.values()), cap_per_class=sample.cap, seed=SEED,
                   imbalance_ratio=imbalance, imbalanced=imbalance is not None and imbalance >= 3.0,
                   quality=dict(nan_rows=sample.nan, inf_rows=sample.inf, zero_variance_rows=sample.flat,
                                all_zero_rows=sample.zero, small_norm_rows=sample.small_norm),
                   distances=distances, distance_note=None if distances else SKIPPED,
                   top_bands=top, high_score_ranges=ranges,
                   band_note=None if scores is not None else '逐波段 F 值需要至少两个有效类别，且有效观测数大于类别数。')
    if excluded and source.waves is not None:
        edges = segment_edges(source.waves, excluded)
        if len(edges) > 2 and not grid_hint(source.waves, excluded):
            shortest = int(min(np.diff(edges)))
            summary['sg_ready'] = shortest >= 3
            summary['sg_note'] = (f'屏蔽后按 {len(edges)-1} 段分别计算 SG，段内等距，窗口最多 {shortest if shortest%2 else shortest-1} 个波段。'
                                  if shortest >= 3 else '屏蔽后最短区间不足 3 个波段，暂不支持 SG。')
    if source.targets is not None:
        y = np.asarray(source.targets, dtype=float)
        finite = y[np.isfinite(y)]
        stats = dict(n=int(finite.size), missing=int(np.isnan(y).sum()), nonfinite=int(np.isinf(y).sum()))
        if finite.size:
            stats.update(mean=float(finite.mean()), std=float(finite.std()), min=float(finite.min()),
                         median=float(np.median(finite)), max=float(finite.max()))
        summary.update(target_distribution=stats, distance_note='连续回归目标展示整体光谱，不计算类间距离。',
                       band_note=None, classes=[])
    return summary, axis, curves, scores


def compare_distances(before, after, names):
    def lookup(stat):
        indices = {row['name']: i for i, row in enumerate(stat.get('within', []))}

        def values(first, second):
            if first not in indices or second not in indices or not stat.get('between'):
                return None, None
            i, j = indices[first], indices[second]
            return stat['between'][i][j], stat['separability'][i][j]
        return values

    old, new = lookup(before), lookup(after)
    pairs = []
    for first, second in combinations(names, 2):
        d0, s0 = old(first, second)
        d1, s1 = new(first, second)
        delta = s1 - s0 if s0 is not None and s1 is not None else None
        relative = delta / s0 if delta is not None and abs(s0) > EPSILON else None
        pairs.append(dict(first=first, second=second, before_distance=d0, after_distance=d1,
                          before_ratio=s0, after_ratio=s1, delta_ratio=delta,
                          relative_change=relative if relative is not None and np.isfinite(relative) else None))
    pairs.sort(key=lambda p: (p['after_ratio'] is None, p['after_ratio']))

    def mean(field):
        values = [p[field] for p in pairs if p[field] is not None]
        return float(np.mean(values)) if values else None

    m0, m1 = mean('before_ratio'), mean('after_ratio')
    return dict(before_closest=before.get('closest'), after_closest=after.get('closest'), pairs=pairs,
                mean_separability_before=m0, mean_separability_after=m1,
                delta_mean_separability=m1-m0 if m0 is not None and m1 is not None else None)


def processed_profile(raw, document, config, samples, check):
    from .inference_presentation import pipeline
    from .pipeline import SpectralPipeline
    from .schema import ExperimentConfig

    label = '当前预处理链'
    check()
    try:
        # The training-only loader clears Study candidate parameters. Restore only
        # the draft pipeline on its isolated, already resolved training configuration.
        validated = ExperimentConfig.model_validate({**config.model_dump(), 'preprocessing': document['preprocessing']})
        label = pipeline([step.model_dump() for step in validated.preprocessing])
        pipe = SpectralPipeline(validated.preprocessing, **validated.mask_options)
        X = pipe.fit_transform(samples.X, samples.y, wavelengths_nm=config.wavelengths_nm,
                               default_components=(document.get('model') or {}).get('n_components'))
        waves = pipe.output_wavelengths(config.wavelengths_nm)
    except (DataError, ValueError, FloatingPointError, np.linalg.LinAlgError) as error:
        reason = '请检查预处理参数、波段数与训练光谱的数值范围'
        if isinstance(error, DataError):
            reason = public_name(error.payload.detail, reason)
        return dict(available=False, pipeline_label=label, reason=reason), None

    if config.train.kind == 'managed_v1':
        config = config.model_copy(update={'classes':{k:f'类别{k}' for k in config.classes}})
    source = ProfileInput(raw['source_name'], X.shape[1], np.asarray(waves) if waves is not None else None,
                          blocks(X, [config.classes[int(i)] for i in samples.y] if config.classes else None),
                          raw['source_note'], None if config.classes else samples.y)
    processed, axis, curves, scores = analyze(source, cap_per_class=raw['cap_per_class'], check=check)
    names = [row['name'] for row in raw['classes']]
    metrics = {key: compare_distances(raw['distances'].get(key, {}), processed['distances'].get(key, {}), names)
               for key in DISTANCES} if config.classes else {}
    comparison = dict(available=True, pipeline_label=label, training_only_note='预处理仅在当前草稿训练侧拟合，未读取留出测试集。',
                      output_feature_count=X.shape[1], output_axis_kind='component' if waves is None else 'wavelength',
                      output_wavelength_range_nm=processed['wavelength_range_nm'], metrics=metrics,
                      processed={key: processed[key] for key in ('distances', 'distance_note', 'top_bands',
                                 'high_score_ranges', 'band_note', 'quality')})
    return comparison, (axis, curves, scores)


def plots(folder, axis, curves, scores, *, physical, processed=False):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from .report import _label_font

    xlabel = 'Wavelength (nm)' if physical else ('Component / feature index' if processed else 'Feature index')
    mean_name, band_name = PLOTS[2:] if processed else PLOTS[:2]
    for name, ylabel in ((mean_name, 'Mean +/- population SD'), (band_name, 'ANOVA F')):
        if name == band_name and scores is None:
            continue
        figure = Figure(figsize=(9, 4), constrained_layout=True)
        FigureCanvasAgg(figure)
        ax = figure.subplots()
        ax.set(xlabel=xlabel, ylabel=ylabel)
        ax.grid(alpha=.2)
        if name == mean_name:
            for label, X in curves:
                mean, std = X.mean(axis=0), X.std(axis=0)
                line, = ax.plot(axis, mean, label=f'{label} (n={len(X)})')
                ax.fill_between(axis, mean-std, mean+std, color=line.get_color(), alpha=.14)
            if curves:
                ax.legend(prop=_label_font(label for label, _ in curves))
            else:
                ax.text(.5, .5, 'No finite spectra', ha='center', transform=ax.transAxes)
        else:
            ax.plot(axis, scores, color='#1260a1')
        figure.savefig(guard.resolve_write(folder/name, kind='DATA_PROFILE_PLOT'), dpi=120)
        yield name


class _ReportScope:
    def __init__(self, dialogue, owner):
        from spectrumagent.agent.experiment_authorization import pin
        self.dialogue, self.owner = dialogue, owner
        self.initial_training = pin(self)

    def verify_sources(self, db):
        from spectrumagent.agent.experiment_authorization import snapshot
        if snapshot(db, self.dialogue, self.owner) != self.initial_training:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请重新核对。')


class DataProfiles:
    def __init__(self, dialogue, csv_store, sessions):
        self.dialogue, self.csv_store, self.sessions = dialogue, csv_store, sessions
        self.paths, self.database = dialogue.service.paths, dialogue.database
        with connect_database(self.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS data_profile_run (
                profile_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
                session_id TEXT NOT NULL REFERENCES agent_session(id), source_kind TEXT NOT NULL,
                created_at REAL NOT NULL, digests_json TEXT NOT NULL)''')

    def table_options(self, project):
        with connect_database(self.database) as db:
            rows = db.execute("SELECT id,name FROM spectral_table WHERE project_id=? "
                              "AND json_extract(document,'$.storage_kind')='csv_v3' ORDER BY created_at DESC,id LIMIT 21",
                              (project,)).fetchall()
        return [dict(table_id=row[0], name=public_name(row[1], '项目 CSV')) for row in rows]

    def _csv(self, table_id):
        from . import csv_usage
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            csv_usage.guard_parent(db, self.csv_store, table_id)
            accessed = csv_usage.scope(csv_usage.metadata(self.csv_store, table_id))
            csv_usage.protect(db, self.csv_store, accessed)
            csv_usage.record_development(db, accessed)
        dataset = self.csv_store.read(table_id, cache=False)
        axis, features = dataset.metadata.axis, dataset.X.shape[1]
        waves = wavelength_axis(axis.wavelengths, axis.wavelength_unit, features) if axis.axis_kind == 'wavelength' else None
        labels = dataset.table.y if dataset.metadata.targets.kind == 'classification' else None
        labels = [None if value is None else str(value) for value in labels] if labels is not None else None
        note = '校验 SA-CSV-3 原表，保留其声明的数值阶段。'
        if dataset.metadata.targets.unit:
            note += '连续目标单位 ' + public_name(dataset.metadata.targets.unit, '未显示')
        return ProfileInput(public_name(dataset.record['name'], '项目 CSV'), features, waves,
                            blocks(dataset.X, labels), note,
                            dataset.table.y if dataset.metadata.targets.kind == 'regression' else None)

    def _draft(self, record, check, config=None):
        from .inputs import load_input

        if config is None:
            config = self.dialogue._config(record, training_only=True)
            if config.workspace_evidence:
                from .workspace_evidence import check_files
                check_files(record, training_only=True, check=check)
        check()
        samples = load_input(config.train, config.wavelengths_nm, config.classes, lambda **_: check(),
                             local=self.dialogue.service.paths, **config.mask_options)
        waves = np.asarray(config.wavelengths_nm)
        labels = [config.classes[int(value)] for value in samples.y] if config.classes else None
        if labels and config.train.kind == 'managed_v1':
            labels = [f'类别{int(value)}' for value in samples.y]
        note = '只读取草稿训练侧取谱结果，沿用草稿已有的邻域、质量筛选和抽样。'
        if config.target_unit:
            note += '连续目标单位 ' + public_name(config.target_unit, '未显示')
        name = '受管训练侧' if config.train.kind == 'managed_v1' else public_name(config.name, '当前训练草稿')
        data = ProfileInput(name, len(waves), waves, blocks(samples.X, labels),
                            note, None if config.classes else samples.y)
        return data, config, samples

    def _draft_annotation_previews(self, record, config, check):
        if config.train.kind != 'roi_images':
            return [], 0, '当前来源为光谱矩阵或表格，无对应的原图标注截图。'
        from spectrumagent.annotation.palette import project_colors
        from spectrumagent.data.readers import open_envi
        from spectrumagent.display.annotation_preview import adaptive_max_side, render_annotation_overlay
        from .inputs import roi_maps

        colors = project_colors(self.database, config.classes)
        number_by_roi = {}
        for row in record['document'].get('workspace_selection') or []:
            resolved = record['sources'].get(row['roi_ref'])
            if resolved:
                number_by_roi[str(Path(resolved).resolve())] = row['number']
        members = config.train.members
        selected = members[:MAX_ANNOTATION_PREVIEWS]
        omitted = max(0, len(members) - len(selected))
        max_side = adaptive_max_side(len(selected))
        previews = []
        for idx, member in enumerate(selected, 1):
            check()
            header = Path(member.header_path)
            roi = Path(member.roi_path)
            data_path = Path(member.data_path) if member.data_path else None
            dataset = open_envi(header, data_path, raw=False)
            regions, truth = roi_maps(roi, dataset.shape[:2], config.classes,
                                      region_split=member.region_split, by_region=bool(config.train.region_method))
            if not (regions > 0).any():
                continue
            shifted_labels = np.zeros(truth.shape, dtype=np.int32)
            shifted_names = {}
            shifted_colors = {}
            for new_id, (orig_id, cname) in enumerate(sorted(config.classes.items()), 1):
                mask = (regions > 0) & (truth == orig_id)
                if mask.any():
                    shifted_labels[mask] = new_id
                    shifted_names[new_id] = cname
                    if orig_id in colors:
                        shifted_colors[new_id] = colors[orig_id]
            held_out_mask = None
            held_out_regions = 0
            spatial_line = None
            note = None
            if member.region_split:
                full_regions, _ = roi_maps(roi, dataset.shape[:2], config.classes, region_split=None, by_region=True)
                held_out_mask = (full_regions > 0) & (regions == 0)
                held_out_regions = len(member.region_split.test_ids)
                if member.region_split.spatial:
                    spatial_line = {**member.region_split.spatial.model_dump(), 'fraction': member.region_split.fraction}
                no_test = config.test is None and config.test_usage == 'none'
                note = (f'仅训练侧标注区域参与本次体检；虚线浅灰区为留出侧 {held_out_regions} 个区域（未计入统计'
                        + ('，仅保留供推理' if no_test else '') + '）。')
            png, stats = render_annotation_overlay(
                dataset, shifted_labels, shifted_names, shifted_colors, region_map=regions,
                held_out_mask=held_out_mask, held_out_regions=held_out_regions,
                spatial_line=spatial_line, max_side=max_side,
            )
            base_name = public_name(header.name, f'原图 {idx}')
            num = number_by_roi.get(str(roi.resolve()))
            title = f'第 {num} 张 · {base_name}' if num is not None else base_name
            previews.append(({**stats, 'title': title, **({'note': note} if note else {})}, png))
        return previews, omitted, None if previews else '当前训练侧未检测到可渲染的前景标注区域。'

    def _workspace(self, project, check, identifier):
        from .workspace_evidence import check_profile_holdouts, record_profile
        from .workspace_training import confirmed_cube_ids
        from spectrumagent.display.annotation_preview import (
            adaptive_max_side, connected_region_map, render_annotation_overlay,
        )
        from spectrumagent.exports import snapshots

        with connect_database(self.database) as db:
            cubes = confirmed_cube_ids(db)
            check_profile_holdouts(db, cubes)
            label_rows = db.execute(
                'SELECT id,name,color_hex FROM label WHERE project_id=? AND deleted_at IS NULL AND is_background=0',
                (project,)).fetchall()
            labels = {row[0]: row[1] for row in label_rows}
            label_colors = {row[0]: row[2] for row in label_rows}

        previews = []
        omitted = [0]
        max_side = adaptive_max_side(min(len(cubes), MAX_ANNOTATION_PREVIEWS))

        def batches():
            expected = None
            for cube in cubes:
                check()
                snap = snapshots.capture(self.sessions, cube)
                data, _ = self.sessions.registry.readable(cube, raw=True)
                scale = float(data.metadata.get('scale_factor', getattr(data, '_scale', 1.0)))
                raw_axis = tuple(data.wavelengths)
                features = data.shape[2]
                unit = data.metadata.get('wavelength units')
                waves = wavelength_axis(raw_axis, unit, features)
                signature = (features, tuple(waves) if waves is not None else (unit, raw_axis))
                if expected is None:
                    expected = signature
                    yield features, waves
                elif signature != expected:
                    raise DataError('DATA_PROFILE_AXIS_MISMATCH', '已标注原图的波长轴不一致，请先建立已对齐波长的训练方案。')
                raster = snap.label_map
                if raster.shape != data.shape[:2]:
                    raise DataError('DATA_PROFILE_INPUT_INVALID', '已保存标注与原图尺寸不一致，请重新保存标注。',
                                    reason_code='profile_annotation_size_mismatch')
                indexed = {int(key): labels[value] for key, value in snap.label_index.items() if value in labels}
                indices = list(indexed)
                if indices:
                    max_key = max(indices)
                    max_len = max(1, *(len(name) for name in indexed.values()))
                    lut = np.empty(max_key + 1, dtype=f'<U{max_len}')
                    for key, name in indexed.items():
                        lut[key] = name
                    keep_full = np.isin(raster, indices)
                    if keep_full.any():
                        raw_arr = None
                        if data.interleave == 'bsq':
                            try:
                                raw_arr = data.to_numpy()
                            except (DataError, AttributeError):
                                raw_arr = None
                        if raw_arr is not None:
                            if np.iscomplexobj(raw_arr):
                                raise DataError('DATA_PROFILE_INPUT_INVALID', '体检不支持复数光谱。',
                                                reason_code='profile_complex_input')
                            row_counts = keep_full.sum(axis=1)
                            max_pixels = max(4096, (64 * 1024 * 1024) // max(1, features * raw_arr.dtype.itemsize))
                            r0 = 0
                            height = data.shape[0]
                            while r0 < height:
                                while r0 < height and row_counts[r0] == 0:
                                    r0 += 1
                                if r0 >= height:
                                    break
                                r1 = r0 + 1
                                acc = int(row_counts[r0])
                                while r1 < height and acc + int(row_counts[r1]) <= max_pixels:
                                    acc += int(row_counts[r1])
                                    r1 += 1
                                sub_keep = keep_full[r0:r1]
                                flat_idx = np.flatnonzero(sub_keep)
                                sub_keys = raster[r0:r1].ravel()[flat_idx]
                                raw_buf = np.empty((features, acc), dtype=raw_arr.dtype)
                                for band in range(features):
                                    if band % 16 == 0:
                                        check()
                                    raw_buf[band] = raw_arr[r0:r1, :, band].ravel()[flat_idx]
                                for pos in range(0, acc, 8192):
                                    check()
                                    stop = min(pos + 8192, acc)
                                    chunk = np.ascontiguousarray(raw_buf[:, pos:stop].T)
                                    yield chunk, lut[sub_keys[pos:stop]], scale
                                r0 = r1
                        else:
                            for start in range(0, data.shape[0], 32):
                                check()
                                end = min(start + 32, data.shape[0])
                                keep = keep_full[start:end]
                                if keep.any():
                                    raw_block = data.read_region(start, end, 0, data.shape[1])
                                    if np.iscomplexobj(raw_block):
                                        raise DataError('DATA_PROFILE_INPUT_INVALID', '体检不支持复数光谱。',
                                                        reason_code='profile_complex_input')
                                    yield raw_block[keep], lut[raster[start:end][keep]], scale
                snapshots.check(self.sessions, snap)
                if indices:
                    key_to_label = {int(k): v for k, v in snap.label_index.items() if v in labels}
                    clean_map = np.zeros(raster.shape, dtype=np.int32)
                    shifted_names = {}
                    shifted_colors = {}
                    for new_id, key in enumerate(sorted(indices), 1):
                        mask = raster == key
                        if mask.any():
                            clean_map[mask] = new_id
                            shifted_names[new_id] = indexed[key]
                            shifted_colors[new_id] = label_colors[key_to_label[key]]
                    if (clean_map > 0).any():
                        if len(previews) < MAX_ANNOTATION_PREVIEWS:
                            regions = connected_region_map(clean_map)
                            png, stats = render_annotation_overlay(
                                data, clean_map, shifted_names, shifted_colors, region_map=regions, max_side=max_side,
                            )
                            title = public_name(Path(data.header_path).name, f'原图 {len(previews) + 1}')
                            previews.append(({**stats, 'title': title}, png))
                        else:
                            omitted[0] += 1

        hashes = [sha256(self.sessions.registry.get(cube)[0].data_path, check) for cube in cubes]
        record_profile(self.database, identifier, cubes, hashes)
        stream = batches()
        first = next(stream, None)
        if first is None:
            raise DataError('DATA_PROFILE_INPUT_REQUIRED', '请先保存本项目的前景区域标注。')
        features, waves = first
        return (ProfileInput('工作台已保存标注', features, waves, stream, '统计已保存的前景标注像元，使用 HDR 缩放后的原图数值。'),
                previews, omitted)

    def report_scope(self, owner):
        return _ReportScope(self.dialogue, owner)

    def split_profile(self, owner, revision, check):
        """Re-pin the just-saved revision. A split changes the previous request's snapshot."""
        scope = self.report_scope(owner)
        record = scope.initial_training['record'] or {}
        doc = record.get('document') or {}
        if (record.get('revision') != revision or not doc.get('test') or not doc.get('csv_selection')
                or (doc.get('train') or {}).get('kind') != 'managed_v1'):
            return None
        return self.training_profile(owner, scope, 'active_draft', check=check)

    @staticmethod
    def matches_report(report, record):
        doc = record.get('document') or {}
        binding = (doc.get('train') or {}).get('binding')
        if not binding:
            return False
        stamp = [record['revision'], doc, [binding], report['cap_per_class']]
        return report['training_binding'] == content_sha256(encode(stamp).encode()).hexdigest()

    def training_profile(self, owner, context, source_kind=None, table_id=None, *, cap_per_class=None,
                         check=lambda: None):
        """Only the server-pinned training input may reach an agent-initiated profile."""
        missing = dict(status='needs_source', reason='请先核验当前会话的训练划分、权限和输入版本。')
        if (context is None or context.owner != owner or not context.initial_training or table_id is not None
                or source_kind not in (None, 'active_draft', 'workspace_annotations')):
            return missing
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            projects.require(db, 'session', owner)
            context.verify_sources(db)
            record = self.dialogue._read(owner, db)
        if not record or not record['revision'] or not record['active']:
            return missing
        doc = record['document']
        train = doc.get('train') or {}
        workspace = doc.get('workspace_selection')
        if not train or source_kind == 'workspace_annotations' and not workspace:
            return missing
        if doc.get('csv_selection') and not doc.get('csv_snapshot'):
            return missing
        if (train.get('kind') == 'managed_v1' and doc.get('csv_selection')
                and not doc.get('test') and doc.get('test_usage') != 'none'):
            return dict(status='needs_source', reason='请先确认测试集划分，之后仅分析训练集。')
        if not (doc.get('csv_snapshot') or workspace or doc.get('split_sha256')
                or train.get('archive_split_manifest_sha256') or train.get('source_refs') and doc.get('test')):
            return missing
        try:
            check()
            config = self.dialogue._config(record, training_only=True)
            if doc.get('csv_snapshot') and config.train.kind != 'managed_v1':
                from .csv_training import _read_manifest
                _read_manifest(doc, record['sources'], training_only=True, verify_contents=True)
            if workspace:
                from .workspace_evidence import check_files
                if not config.workspace_evidence or not all(
                        r.get('source_hash') and r.get('roi_sha256') for r in workspace):
                    return missing
                check_files(record, training_only=True, check=check)
            hashes = []
            if config.train.kind == 'managed_v1':
                hashes.append(config.train.binding)
            elif config.train.kind == 'npz':
                for path in config.train.paths:
                    check()
                    hashes.append(sha256(Path(path)))
            elif not workspace and not doc.get('split_sha256'):
                return missing
            binding = content_sha256(encode([record['revision'], doc, hashes, cap_per_class or CAP]).encode()).hexdigest()
            with connect_database(self.database) as db:
                context.verify_sources(db)
                recent = db.execute("SELECT profile_id FROM data_profile_run WHERE project_id=? AND session_id=? "
                                    "AND source_kind='active_draft' ORDER BY created_at DESC LIMIT 4",
                                    (projects.current(db), owner)).fetchall()
            for identifier, in recent:
                check()
                previous = self.summary(owner, identifier)
                if (previous.get('training_binding') == binding
                        and (config.train.kind != 'managed_v1' or not doc.get('csv_selection') or previous.get('analysis'))):
                    return dict(tool_summary(previous), revision=record['revision'], reused=True)
            result = self.run(owner, 'active_draft', cap_per_class=cap_per_class, check=check,
                              training=(context, record, config, binding))
            return dict(result, revision=record['revision'], reused=False)
        except (ValueError, OSError, KeyError, TypeError):
            return missing

    def run(self, owner, source_kind=None, table_id=None, *, cap_per_class=None, check=lambda: None,
            training=None):
        with connect_database(self.database) as db:
            project = projects.require_project(db, projects.current(db))
            projects.require(db, 'session', owner)
            if training is not None:
                context, bound, config, binding = training
                context.verify_sources(db)
                source_kind, table_id = 'active_draft', None
            previous = None
            if cap_per_class is not None and source_kind is None and table_id is None:
                previous = db.execute(
                    'SELECT profile_id,source_kind FROM data_profile_run WHERE project_id=? AND session_id=? '
                    'ORDER BY created_at DESC,rowid DESC LIMIT 1', (project, owner)).fetchone()
        if previous:
            source_kind = previous[1]
            if source_kind == 'project_csv':
                table_id = self.summary(owner, previous[0]).get('source_table_id')
                if not table_id:
                    return dict(status='needs_source', candidate_tables_json=encode(self.table_options(project)[:20]),
                                message='上次体检未记录表编号，请指定要重新体检的光谱表。')
        if table_id is not None and source_kind not in (None, 'project_csv'):
            raise DataError('DATA_PROFILE_INPUT_INVALID', '仅当分析项目 CSV 时才可指定表编号。', reason_code='profile_table_scope')
        kind = 'project_csv' if table_id else source_kind
        record = bound if training is not None else self.dialogue._read(owner)
        has_train = (record and training_inspectable(active=record['active'], status=record['run_status'])
                     and record['document'].get('train'))
        if kind == 'active_draft' and not has_train:
            raise DataError('DATA_PROFILE_INPUT_REQUIRED', '请先准备当前训练草稿的训练侧数据。')
        if kind is None and has_train:
            kind = 'active_draft'
        if kind in (None, 'project_csv') and table_id is None:
            options = self.table_options(project)
            if len(options) > 1:
                return dict(status='needs_source', candidate_tables_json=encode(options[:20]), more_tables=len(options)>20,
                            message='项目中有多张 CSV，请指定要体检的表。')
            if options:
                kind, table_id = 'project_csv', options[0]['table_id']
            elif kind == 'project_csv':
                raise DataError('DATA_PROFILE_INPUT_REQUIRED', '请先导入一张项目 CSV。')
        if kind is None:
            kind = 'workspace_annotations'
        identifier = str(uuid4())
        try:
            ws_previews, ws_omitted = None, None
            if kind == 'project_csv':
                data = self._csv(table_id)
            elif kind == 'active_draft':
                if training is None:
                    config = None
                if config and config.workspace_evidence:
                    from .workspace_evidence import record_access
                    record_access(self.database, config.workspace_evidence, identifier, 'profile')
                data, config, samples = self._draft(record, check, config)
                if training is None and config.workspace_evidence:
                    from .workspace_evidence import record_access
                    record_access(self.database, config.workspace_evidence, identifier, 'profile')
            else:
                data, ws_previews, ws_omitted = self._workspace(project, check, identifier)
            summary, axis, curves, scores = analyze(data, cap_per_class=cap_per_class, check=check,
                                                   excluded=config.excluded_ranges_nm if kind == 'active_draft' else ())
            if kind == 'project_csv':
                annotation_items, annotation_omitted, annotation_note = [], 0, '当前来源为项目 CSV 光谱表，无对应的原图标注截图。'
            elif training is not None:
                summary.update(training_binding=binding, purpose='training_profile', revision=record['revision'])
                annotation_items, annotation_omitted, annotation_note = [], 0, '仅分析已核验训练侧，不生成原图预览。'
            elif kind == 'active_draft':
                annotation_items, annotation_omitted, annotation_note = self._draft_annotation_previews(record, config, check)
            else:
                annotation_items, annotation_omitted, annotation_note = ws_previews, ws_omitted[0], None
            folder = self.folder(project, identifier)
            comparison = processed_plots = None
            if kind == 'active_draft' and record['document'].get('preprocessing') and (
                    config.train.kind != 'managed_v1' or record['document'].get('csv_selection')):
                comparison, processed_plots = processed_profile(summary, record['document'], config, samples, check)
            summary.update(
                profile_id=identifier, source_kind=kind, preprocessing_comparison=comparison,
                annotation_previews=[], annotation_preview_note=annotation_note,
                **({'source_table_id': table_id} if kind == 'project_csv' else {}),
                **({'annotation_previews_omitted': annotation_omitted} if annotation_omitted else {}),
            )
            if (training is not None and config.train.kind == 'managed_v1'
                    and record['document'].get('csv_selection')):
                from .profile_analysis import training_analysis
                summary['analysis'] = training_analysis(summary, samples, config, record['document'], check)
            # Validate JSON before generating files, including finite arithmetic.
            encode(summary)
            guard.mkdir(folder, parents=True)
            try:
                check()
                names = list(plots(folder, axis, curves, scores, physical=data.waves is not None))
                if processed_plots is not None:
                    check()
                    names.extend(plots(folder, *processed_plots, physical=comparison['output_axis_kind']=='wavelength', processed=True))
                annotation_files = []
                annotation_records = []
                for idx, (meta, png) in enumerate(annotation_items, 1):
                    check()
                    fname = f'annotation_{idx:03d}.png'
                    guard.resolve_write(folder / fname, kind='DATA_PROFILE_PLOT').write_bytes(png)
                    annotation_files.append(fname)
                    annotation_records.append({'file': fname, **meta})
                summary['plots'] = names
                summary['annotation_previews'] = annotation_records
                write_json(folder/'summary.json', summary)
                digests = {name:sha256(folder/name) for name in ['summary.json', *names, *annotation_files]}
                check()
                with connect_database(self.database) as db:
                    if training is not None:
                        db.execute('BEGIN IMMEDIATE')
                        context.verify_sources(db)
                    db.execute('INSERT INTO data_profile_run VALUES(?,?,?,?,?,?)',
                               (identifier, project, owner, kind, time(), encode(digests)))
            except BaseException:
                guard.rmtree(folder)
                raise
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            raise DataError('DATA_PROFILE_INPUT_INVALID', '无法生成体检，请核对光谱输入、波长轴、数值范围及项目输出目录。') from None
        return tool_summary(summary)

    def folder(self, project, identifier):
        try:
            if str(UUID(identifier)) != identifier:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise projects.denied() from None
        try:
            root = output_root(self.paths, project)
        except DataError as error:
            if error.code != 'ACTION_OUTPUT_UNAVAILABLE':
                raise
            raise DataError('DATA_PROFILE_OUTPUT_UNAVAILABLE', '请先在项目设置中指定可用的输出目录，再运行数据体检。') from None
        return safe_path(root, f'exports/data-profiles/{identifier}')

    def file(self, owner, identifier, name):
        with connect_database(self.database) as db:
            project = projects.require_project(db, projects.current(db))
            projects.require(db, 'session', owner)
            row = db.execute('SELECT digests_json FROM data_profile_run WHERE profile_id=? AND project_id=? AND session_id=?',
                             (identifier, project, owner)).fetchone()
        digest = json.loads(row[0]).get(name) if row else None
        if not digest:
            raise projects.denied()
        try:
            path = safe_path(self.folder(project, identifier), name)
            with path.open('rb') as stream:
                raw = stream.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024 or content_sha256(raw).hexdigest() != digest:
                raise ValueError
            return raw
        except (ValueError, OSError):
            raise DataError('DATA_PROFILE_ARTIFACT_CHANGED', '体检产物缺失或已变化，请重新生成。') from None

    def summary(self, owner, identifier):
        summary = json.loads(self.file(owner, identifier, 'summary.json'))
        if summary.get('analysis'):
            with connect_database(self.database) as db:
                row = db.execute('SELECT digests_json FROM data_profile_run WHERE profile_id=? AND project_id=? AND session_id=?',
                                 (identifier, projects.current(db), owner)).fetchone()
            if row and 'advice.json' in json.loads(row[0]):
                summary['ai_advice'] = json.loads(self.file(owner, identifier, 'advice.json'))['text']
        return summary

    def save_advice(self, scope, identifier, text):
        # Keep the original measurements immutable. Publish at most one signed supplement.
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            scope.verify_sources(db)
            project = projects.current(db)
            row = db.execute('SELECT digests_json FROM data_profile_run WHERE profile_id=? AND project_id=? AND session_id=?',
                             (identifier, project, scope.owner)).fetchone()
            if not row:
                raise projects.denied()
            digests = json.loads(row[0])
            if 'advice.json' not in digests:
                path = self.folder(project, identifier) / 'advice.json'
                write_json(path, {'text': text})
                digests['advice.json'] = sha256(path)
                db.execute('UPDATE data_profile_run SET digests_json=? WHERE profile_id=? AND project_id=? AND session_id=?',
                           (encode(digests), identifier, project, scope.owner))
                return text
        return self.summary(scope.owner, identifier)['ai_advice']

    def plot(self, owner, identifier, name):
        if name not in PLOTS and not ANNOTATION_PLOT.fullmatch(name):
            raise projects.denied()
        return dict(name=name, png_base64=base64.b64encode(self.file(owner, identifier, name)).decode('ascii'))

    def export_report(self, owner, identifier):
        from .data_profile_report import render_html

        summary = self.summary(owner, identifier)
        plot_images = {name: self.file(owner, identifier, name)
                       for name in summary.get('plots') or [] if name in PLOTS}
        annotation_images = {
            item['file']: self.file(owner, identifier, item['file'])
            for item in summary.get('annotation_previews') or []
            if isinstance(item, dict) and ANNOTATION_PLOT.fullmatch(str(item.get('file', '')))
        }
        data = render_html(summary, plot_images, annotation_images).encode('utf-8')
        if len(data) > REPORT_LIMIT:
            raise DataError('DATA_PROFILE_TOO_LARGE', '体检报告超过导出大小上限，请减少原图数量后重试。')
        return data


def tool_summary(summary):
    from .profile_analysis import analysis_guide
    details = {key: summary[key] for key in (
        'source_name', 'source_kind', 'source_note', 'notice', 'feature_count', 'wavelength_range_nm',
        'equidistant', 'sg_ready', 'sampled', 'cap_per_class', 'seed', 'imbalanced', 'imbalance_ratio', 'quality',
        'top_bands', 'high_score_ranges', 'distance_note', 'band_note')}
    if 'target_distribution' in summary:
        details['target_distribution'] = summary['target_distribution']
    if 'sg_note' in summary:
        details['sg_note'] = summary['sg_note']
    details['class_count'] = len(summary['classes'])
    details['classes'] = summary['classes'][:20]
    details['distances'] = {key: {**{field: metric[field] for field in ('explanation', 'closest', 'note')},
                                  'within': metric['within'][:20]}
                            for key, metric in summary['distances'].items()}
    if comparison := summary.get('preprocessing_comparison'):
        facts = {key: comparison[key] for key in ('available', 'reason', 'output_feature_count',
                                                 'output_axis_kind') if key in comparison}
        facts['pipeline_label'] = comparison['pipeline_label'][:500]
        if comparison['available']:
            facts['metrics'] = {key: {**stat, 'pairs': stat['pairs'][:10]} for key, stat in comparison['metrics'].items()}
        details['preprocessing_comparison'] = facts
    return dict(profile_id=summary['profile_id'], source_kind=summary['source_kind'], status='succeeded',
                total_count=summary['total_count'], valid_count=summary['valid_count'], facts_json=encode(details),
                **analysis_guide(summary))
