"""Local, descriptive checks. No model fitting, label inference, or test-set access."""
from collections import defaultdict

import numpy as np


def intake_check(data):
    """Count defects on the sampled rows already in memory. Do not read or publish another table."""
    invalid = flat = 0
    for start in range(0, len(data.X), 2048):
        part = np.asarray(data.X[start:start+2048])
        finite = np.isfinite(part).all(axis=1)
        invalid += int((~finite).sum())
        flat += int(np.count_nonzero(finite & (part.min(axis=1) == part.max(axis=1))))
    sources = data.metadata.rows.source_ids
    return dict(nonfinite=invalid, flat=flat, sources=len(set(sources)) if all(sources) else None)


def _pca(X, y, names, check):
    """A bounded, reproducible scatter plot. The projection is never fed into training."""
    if not 2 <= X.shape[1] <= 512 or len(X) < 3 or len(names) > 12:
        return None
    check()
    rng = np.random.default_rng(42)
    ids = rng.choice(len(X), min(2000, len(X)), replace=False)
    values = np.array(X[ids], dtype=np.float64, copy=True)
    if not np.isfinite(values).all():
        return None
    try:
        with np.errstate(over='raise', invalid='raise', divide='raise'):
            values -= values.mean(axis=0)
            var, vectors = np.linalg.eigh(values.T @ values)
            var = np.maximum(var, 0)
            if not var.sum() or var[-2] <= var[-1] * 1e-12:
                return None
            share = var[-1:-3:-1] / var.sum()
            z = values @ vectors[:, -1:-3:-1]
            bounds = np.max(np.abs(z), axis=0)
            z /= bounds
    except (np.linalg.LinAlgError, FloatingPointError):
        return None
    check()
    n = min(360, len(z))
    return dict(count=len(values), share=share.tolist(), points=[
        [round(x, 4), round(v, 4), names[int(y[idx])]] for (x, v), idx in zip(z[:n], ids[:n])])


def training_analysis(summary, samples, config, doc, check):
    """Only aggregate the already resolved training rows and their verified grouping."""
    from .data_profile import public_name
    regression = not bool(config.classes)
    names = {int(k): f'类别{k}' for k in config.classes} if not regression else {}
    labels = {names[c['label']]: public_name(c.get('name'), names[c['label']])
              for c in doc.get('classes') or [] if c.get('label') in names}
    groups = defaultdict(set)
    sources = set()
    complete = len(samples.origins) == len(samples.y)
    for row, target in zip(samples.origins, samples.y):
        key = row.get('group_id')
        if key is None:
            complete = False
            continue
        sources.add(key)
        groups['全部' if regression else names[int(target)]].add(key)
    counts = {k: len(v) for k, v in groups.items()} if complete else {}
    group_n = len(sources) if complete else None
    least = min(counts.values(), default=0)
    quality = summary['quality']
    issues = []
    if summary['valid_count'] < summary['total_count']:
        issues.append('存在非有限值，先检查缺失值和异常读数。')
    if quality['zero_variance_rows'] or quality['small_norm_rows']:
        issues.append('有恒定或近零光谱，先核对背景、暗区和标注，再考虑归一化。')
    if regression:
        stats = summary.get('target_distribution') or {}
        if not stats.get('std') or stats.get('missing') or stats.get('nonfinite'):
            issues.append('实测值缺失、无效或没有变化，请先核对目标列。')
    elif len({v['name'] for v in summary['classes'] if v['valid_count']}) < 2:
        issues.append('有效类别不足两类，请补充其他类别。')
    if config.train.csv_group_kind == 'row' or not complete or not group_n:
        issues.append('没有可核验的分组，请补充实物或批次编号再做分组验证。')
    elif least < 2:
        issues.append('可用分组不足，建议先补充独立来源。' if regression else '有类别只有一个训练组，请补充该类的其他来源。')
    warnings = list(issues)
    if summary.get('imbalanced'):
        warnings.append('各类光谱条数相差至少 3 倍，请按类别检查召回率和来源覆盖。')
    if config.train.csv_group_kind == 'source':
        warnings.append('按来源分组。同一实物若重复拍摄，请核对是否跨组。')
    if doc.get('test_usage') == 'development_regression':
        warnings.append('当前留出集只作开发验证，不能证明跨实物或跨批次的效果。')
    elif not doc.get('test'):
        warnings.append('当前未留出测试集，需另备独立数据验证。')
    comparison = summary.get('preprocessing_comparison')
    if comparison and not comparison['available']:
        issues.append('预处理试算未完成，请检查参数后再使用这条处理链。')
        warnings.append(issues[-1])
    closest = (summary['distances'].get('sam_deg') or {}).get('closest')
    if regression:
        detail = '连续目标按实测值范围和分布检查，不做类别可分性判断。'
    elif closest:
        first, second = (labels.get(closest[k], closest[k]) for k in ('first', 'second'))
        detail = f"按光谱角的相对分离度，{first}和{second}最接近。验证时重点看这两类的混淆。"
    else:
        detail = '光谱角分离度不足以确定最接近的类别，请核对各类有效观测和类内变化。'
    if issues:
        plan = issues[0]
    else:
        folds = min(3, least)
        baseline = 'PLS 回归，比较 MAE 和 RMSE' if regression else 'PLS-DA，比较宏平均 F1 和各类召回率'
        plan = f'先用 {baseline}。尝试 {folds} 折分组验证，在相同分折下比较输入光谱与 SNV。'
        if comparison and comparison['available']:
            sam = comparison['metrics'].get('sam_deg') or {}
            before, after = sam.get('mean_separability_before'), sam.get('mean_separability_after')
            if before is not None and after is not None and comparison['output_axis_kind']=='wavelength':
                detail += f" {comparison['pipeline_label']} 前后，平均相对分离度从 {before:.3g} 变为 {after:.3g}。"
            plan = f'先用 {baseline}。尝试 {folds} 折分组验证，在相同分折下比较输入光谱与当前预处理。'
        if not regression:
            plan += '每折都要覆盖全部类别。'
    pca = None if regression or issues else _pca(samples.X, samples.y, names, check)
    return dict(status='review' if issues else 'explore', group_count=group_n, group_counts=counts,
                kind='regression' if regression else 'classification', findings=detail, plan=plan,
                cautions=warnings, pca=pca, labels=labels, revision=summary['revision'])

def analysis_guide(summary):
    """Small, public receipt. Only a verified report can determine a comparison."""
    info = summary.get('analysis')
    if not info:
        return {}
    eligible = info['status'] == 'explore' and info.get('group_count')
    folds = min(3, min(info['group_counts'].values(), default=0)) if eligible else 0
    comparison = summary.get('preprocessing_comparison')
    variant = 'SNV' if not comparison or comparison.get('pipeline_label') == 'SNV' else '当前预处理'
    return dict(analysis_revision=info['revision'], analysis_variant=variant,
                analysis_folds=folds if folds >= 2 else 0)
