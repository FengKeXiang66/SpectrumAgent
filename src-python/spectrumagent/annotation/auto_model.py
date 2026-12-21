"""Read-only adapter to trusted experiment archives; never fits a model."""
import numpy as np

from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import mapping_weights, quality_mask
from .spectral_units import length_unit


ARCHIVE_STALE = '归档模型缺失、内容或类别映射已变化，请核对归档后更新推荐，或手工指定类别'


def joint_signature(db, identifier, mapping, meta):
    """Bind only mapped project labels. Unrelated label additions are harmless."""
    from spectrumagent import projects
    from .references import digest

    project = projects.current(db)
    classes = {str(k): v for k, v in meta['classes'].items()}
    if (not classes or set(classes) != set(mapping)
            or meta.get('experiment_id', identifier) != identifier):
        raise DataError('AUTO_MODEL_CHANGED', ARCHIVE_STALE)
    labels = {key: (code, name, background) for key, code, name, background in db.execute(
        'SELECT id,code,name,is_background FROM label WHERE project_id=? AND deleted_at IS NULL',
        (project,)) if key in mapping.values()}
    if set(labels) != set(mapping.values()):
        raise DataError('AUTO_MODEL_CHANGED', ARCHIVE_STALE)
    return digest([project, identifier, mapping, labels, dict(meta, classes=classes)])


def verify_joint(archive, db, job):
    """One live artifact and mapping check per operation, never per candidate."""
    request = job['request']
    identifier = request.get('model_id')
    if not request.get('reference_id') or not identifier:
        return
    expected = job['model']
    try:
        # model_metadata enforces project ownership and verifies both artifacts.
        meta = archive.model_metadata(identifier)
        signature = joint_signature(db, identifier, request['class_mapping'], meta)
        if meta['sha256'] != expected['sha256']:
            raise DataError('AUTO_MODEL_CHANGED', ARCHIVE_STALE)
        if expected.get('joint_signature') == signature:
            return
        # Pre-existing P1-D jobs stored only these four fields. They are
        # still reusable after the live project, labels and classes check.
        # No external round is allowed to use the legacy comparison.
        if 'joint_signature' not in expected:
            from .references import load
            if ('external' not in load(db, request['reference_id'])
                    and all(meta[k] == expected[k] for k in ('name', 'score_definition', 'neighborhood'))):
                return
    except (DataError, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DataError('AUTO_MODEL_CHANGED', ARCHIVE_STALE) from exc
    raise DataError('AUTO_MODEL_CHANGED', ARCHIVE_STALE)


class AnnotationModel:
    def __init__(self, archive, identifier, labels, mapping):
        self.metadata = archive.model_metadata(identifier)
        self.model = archive.load_model(identifier)
        self.identifier = identifier
        self.labels = {str(k): v for k, v in mapping.items()}
        allowed = {item['id'] for item in labels}
        classes = set(map(str, self.metadata['classes']))
        if set(self.labels) != classes or not set(self.labels.values()) <= allowed:
            raise DataError('AUTO_CLASS_MAPPING', '请将模型的每个类别对应到当前项目标签')
        self.config = self.model.config.train

    def prepare(self, dataset):
        target = np.asarray(self.metadata['wavelengths_nm'], dtype=float)
        source = np.asarray(dataset.wavelengths, dtype=float)
        try:
            unit = length_unit(dataset.metadata)
        except ValueError as exc:
            raise DataError('AUTO_AXIS_UNIT', str(exc)) from exc
        if unit == 'um':
            source = source * 1000
        elif unit != 'nm':
            raise DataError('AUTO_AXIS_UNIT', '使用光谱模型前，请在数据头文件中明确波长单位 nm 或 um')
        if (source.shape == target.shape and np.isfinite(source).all() and np.isfinite(target).all()
                and np.all(np.abs(source-target) <= 4*np.spacing(np.abs(target)))):
            self.weights = np.eye(len(source), dtype=np.float32)
        elif getattr(self.config, 'kind', None) == 'roi_images':
            self.weights = mapping_weights(source, target, self.config.mapping_window_nm,
                                           self.config.nearest_tolerance_nm)
        else:
            raise DataError('AUTO_AXIS_MISMATCH', '光谱矩阵模型要求输入波长与训练波长一致')
        self.scale = float(dataset.metadata.get('scale_factor', 1))
        if not np.isfinite(self.scale) or self.scale <= 0:
            raise DataError('AUTO_SCALE_INVALID', '光谱数据缩放系数须为有限正数')
        self.read_multiplier = self.scale if dataset.metadata.get('scale_applied', False) else 1

    def classify(self, dataset, mask, check):
        """Predict training-compatible pixel/neighborhood spectra, then aggregate."""
        from scipy.ndimage import minimum_filter

        k = self.metadata['neighborhood']
        radius = k // 2
        rows, cols = np.nonzero(mask)
        if not len(rows):
            return {'label_id': None, 'reason': '没有有效像素'}
        l0, l1 = max(0, int(rows.min())-radius), min(mask.shape[0], int(rows.max())+radius+1)
        s0, s1 = max(0, int(cols.min())-radius), min(mask.shape[1], int(cols.max())+radius+1)
        # Bounded region reads; never materialize a full spectral cube.
        votes = np.zeros(len(self.model.classes_), dtype=np.int64)
        score_sum = np.zeros(len(votes), dtype=np.float64)
        pipeline = getattr(self.model, 'pipeline', None)
        # Only a first fitted standard scaler acts on the very same input axes.
        # Its pooled training scale is an outlier warning, never a class distance.
        scaler = (pipeline.fitted[0] if pipeline and pipeline.steps and pipeline.fitted
                  and pipeline.steps[0].op == 'standard_scale' else None)
        outliers = 0
        for first in range(l0, l1, 16):
            check()
            last = min(first+16, l1)
            low, high = max(0, first-radius), min(mask.shape[0], last+radius)
            raw = dataset.read_region(low, high, s0, s1).astype(np.float64) * self.read_multiplier
            mapped = (raw / self.scale) @ self.weights
            valid = np.isfinite(mapped).all(axis=-1) & np.any(mapped != 0, axis=-1)
            quality = getattr(self.config, 'quality', None)
            if quality is not None:
                valid &= quality_mask(mapped, raw[:, :, self.weights.sum(axis=1) > 0], quality)
            safe = minimum_filter((valid & mask[low:high, s0:s1]).astype(np.uint8), k,
                                  mode='constant', cval=0)[first-low:last-low] > 0
            if not safe.any():
                continue
            padded = np.pad(mapped, ((radius, radius), (radius, radius), (0, 0)))
            total = np.zeros((last-first, s1-s0, mapped.shape[-1]), np.float64)
            for dr in range(-radius, radius+1):
                for dc in range(-radius, radius+1):
                    r, c = first-low+radius+dr, radius+dc
                    total += padded[r:r+last-first, c:c+s1-s0]
            spectra = (total[safe] / k**2).astype(np.float32)
            for start in range(0, len(spectra), 2048):
                check()
                block = spectra[start:start+2048]
                if scaler is not None:
                    standardized = scaler.transform(block.astype(float))
                    outliers += int(np.count_nonzero(np.mean(np.abs(standardized) > 6,axis=1) >= .5))
                responses = self.model.decision_function(block, self.metadata['wavelengths_nm'])
                responses = np.asarray(responses, dtype=np.float64)
                if responses.ndim != 2 or responses.shape[1] != len(votes):
                    raise DataError('AUTO_RESPONSE', '模型响应与归档类别不匹配')
                responses = responses[np.isfinite(responses).all(axis=1)]
                votes += np.bincount(responses.argmax(axis=1), minlength=len(votes))
                score_sum += responses.sum(axis=0)
        result = vote_evidence(self.model.classes_, self.labels, votes, score_sum, int(mask.sum()),
                             self.metadata['score_definition'])
        if scaler is not None and result['valid_pixels']:
            result['outlier_fraction'] = min(1.,outliers/result['valid_pixels'])
            if result['outlier_fraction'] >= .5:
                result.update(label_id=None,risk='unknown',reason='多数光谱明显偏离训练输入分布，请人工判断')
        return result


def vote_evidence(classes, labels, votes, score_sum, pixels, definition):
    # Response scales differ by classifier. Never interpret a raw margin or
    # the proportion of agreeing pixels as a calibrated correctness estimate.
    n = int(sum(votes))
    keys = [str(int(c)) for c in classes]
    result = dict(label_id=None, valid_pixels=n, valid_fraction=n/pixels, score_definition=definition,
                  class_votes=dict(zip(keys, map(int, votes))), distance_status='unavailable')
    if not n:
        return dict(result, risk='unknown', reason='没有通过光谱及邻域检查的像素')
    scores = np.asarray(score_sum) / n
    order = sorted(range(len(keys)), key=lambda i: (-votes[i], -scores[i]))
    best = order[0]
    ranked = [dict(class_id=keys[i], label_id=labels[keys[i]], votes=int(votes[i]), score=float(scores[i]))
              for i in order]
    result.update(mean_scores=scores.tolist(), ranking=ranked, agreement=float(votes[best]/n))
    if n < 4 or n/pixels < .5:
        return dict(result, risk='unknown', reason='有效像素不足，请检查光谱和边缘')
    if len(set(labels.values())) < 2:
        return dict(result, risk='unknown', reason='缺少不同类别的对照，请人工判断')
    if result['agreement'] < .8:
        return dict(result, risk='mixed', reason='区域内投票分歧较大，请检查是否需要拆分')
    runner = max(scores[i] for i in order[1:])
    gap = float(scores[best]-runner)
    result.update(score_gap=gap)
    if gap < 0:
        return dict(result, risk='conflict', reason='票数领先类别与平均响应领先类别冲突')
    if gap <= .05*max(abs(scores[best]), abs(runner), 1e-8):
        return dict(result, risk='conflict', reason='前两类响应过近，请逐项核查')
    if ((definition in ('rf_tree_vote_fraction','uncalibrated_pls_response') and scores[best] < .5)
            or (definition == 'uncalibrated_svm_margin' and len(order) == 2 and scores[best] < .1)):
        return dict(result, risk='unknown', reason='没有足够的已知类别响应，请人工判断')
    return dict(result, risk='normal', label_id=labels[keys[best]], reason='票数与平均响应一致，仍需人工核查')


def _reference_passed(rec):
    # Only v5 records an explicit verdict. A standard match also depends on
    # the local project comparison. Neither can be overridden by another vote.
    from .references import ALGORITHM
    for item in (rec, rec.get('project') or {}):
        evidence = item.get('reference') or {}
        if (evidence.get('params', {}).get('algorithm') == ALGORITHM
                and evidence.get('passed') is not True):
            return False
    return True


def assess(candidate, rec, possible_miss=False):
    iou, stability = candidate.get('predicted_iou'), candidate.get('stability_score')
    area, border = candidate['area_fraction'], candidate['border_fraction']
    background = (area >= .5 and not candidate.get('subject')) or border >= .5 or candidate.get('like_border', False)
    issues = []
    if candidate['overlap']:
        issues.append('与其他候选轮廓重叠')
    if iou is None or stability is None:
        # Spectral candidates carry their own validation evidence and have no SAM scores.
        if (not candidate.get('subject', {}).get('inner_dark')
                and candidate.get('segmentation_evidence', {}).get('id') != 'spectral_index_threshold'):
            issues.append('缺少轮廓分数')
    else:
        if not iou >= .8:
            issues.append('轮廓 IoU 低于 0.80')
        if not stability >= .85:
            issues.append('稳定度低于 0.85')
    risk, reason = rec['risk'], rec['reason']
    if background:
        risk, reason = 'background', '覆盖大面积图像、边界或与边界信号相似，请检查背景'
    elif issues:
        risk, reason = 'segmentation', '、'.join(issues)+'，请检查边界'
    elif possible_miss:
        risk, reason = 'miss', '已达候选上限，请先逐项核对并回看整图'
    if not _reference_passed(rec):
        if risk == 'normal':
            risk, reason = 'unknown', '参考谱质量检查未通过，请逐项判断'
        if reason != rec['reason']:
            reason += '；' + rec['reason']
    candidate.update(risk=risk, batch_allowed=risk == 'normal' and bool(rec['label_id']),
                     foreground='suspect' if background else 'no_warning',
                     contour_quality='check' if issues else 'pass',
                     recommendation=dict(rec, label_id=rec['label_id'] if risk == 'normal' else None,
                                         reason=reason))


def batch_safe(candidate):
    material = candidate.get('material')
    if material and (material.get('review_required') or material.get('status') != 'verified' or not material.get('batch_allowed')
                     or not material.get('prefill_allowed') or not material.get('detected_id')
                     or material['detected_id'] != material.get('expected_id')
                     or material['detected_id'] != candidate['recommendation'].get('label_id')):
        return False
    return (candidate['status'] == 'pending' and candidate.get('risk') == 'normal'
            and candidate.get('batch_allowed') is True and not candidate.get('overlap')
            and candidate['recommendation'].get('label_id') is not None
            and _reference_passed(candidate['recommendation']))


def purification_origin(plan, binding, baseline, reference_id):
    from .schemes import digest
    from .purification import VERSION
    return dict(model=None, model_id=None, mapping={}, reference_id=reference_id,
                purification=digest([VERSION, plan, binding, baseline, reference_id]))


def matches_source(job, candidate):
    """Bind all active sources, including an optional independent archive."""
    request = job['request']
    from .schemes import purification
    if purification(job.get('scheme')):
        return (bool(job.get('folder_check') and job.get('scheme_input'))
                and not candidate.get('parent_ref') and not request.get('model_id')
                and candidate.get('origin') == purification_origin(
                    job['scheme'], job['scheme_input'], job['baseline'], request.get('reference_id')))
    if request.get('reference_id'):
        return (not candidate.get('parent_ref') and candidate.get('origin') == dict(
            reference_id=request['reference_id'], model=job['model'], model_id=request.get('model_id'),
            mapping=request.get('class_mapping', {})))
    return bool(request.get('model_id') and job.get('model') and not candidate.get('parent_ref')
                and candidate.get('origin') == dict(model=job['model'], model_id=request['model_id'],
                                                    mapping=request['class_mapping']))


def invalidate(candidate, reason):
    candidate.update(risk='unknown', batch_allowed=False,
                     recommendation=dict(label_id=None, reason=reason))
    candidate['origin'] = dict(model=None, model_id=None, mapping={}, invalidated=True)
    candidate.pop('like_border', None)
    candidate.pop('foreground', None)
    candidate.pop('contour_quality', None)


def guard_suggestion(job, candidate):
    if candidate['status'] not in ('pending', 'later', 'trim') or candidate.get('parent_ref'):
        return
    rec = candidate['recommendation']
    if (candidate.get('origin', {}).get('reference_id') or candidate.get('origin', {}).get('model_id') or rec.get('label_id') or rec.get('ranking')
            or rec.get('class_votes')) and not matches_source(job, candidate):
        invalidate(candidate, '推荐来源已变化，请刷新推荐或手动指定')
