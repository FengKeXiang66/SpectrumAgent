"""Select physical bands from the current training matrix."""
import numpy as np

from spectrumagent.data import DataError

DEFAULT_TOLERANCE_NM = 1.0


def explicit_indices(width, step, wavelengths_nm):
    axis = np.asarray(wavelengths_nm, dtype=np.float64)
    if axis.shape != (width,) or not axis.size or not np.isfinite(axis).all():
        raise DataError("EXPERIMENT_DEGENERATE", "固定波段选择需要物理波长轴，不能放在 PCA 之后", reason_code='band_select_after_pca')
    tol = DEFAULT_TOLERANCE_NM if step.tolerance_nm is None else float(step.tolerance_nm)
    indices = set()
    for w in step.wavelengths_nm:
        idx = int(np.argmin(np.abs(axis - w)))
        if abs(axis[idx] - w) > tol + 1e-9:
            raise DataError("EXPERIMENT_AXIS_MISMATCH",
                            f"目标波长 {w} nm，最近通道 {axis[idx]} nm，超出容差 {tol:g} nm")
        if idx in indices:
            raise DataError("EXPERIMENT_DEGENERATE", "多个指定波长映射到同一原始波段，请去重或缩小容差", reason_code='band_duplicate_targets')
        indices.add(idx)
    return np.asarray(sorted(indices), dtype=np.int64)


def select_bands(X, step, y, default_components, *, wavelengths_nm=None):
    if step.method == "explicit":
        return explicit_indices(X.shape[1], step, wavelengths_nm)
    if step.top_k is not None and step.top_k > X.shape[1]:
        raise DataError("EXPERIMENT_DEGENERATE", "波段选择 top_k 超过当前输入波段数", reason_code='band_count_invalid')
    if step.method == "spa":
        indices = _spa(X, step.top_k)
    else:
        indices = _vip(X, y, step, default_components)
    return np.asarray(sorted(indices), dtype=np.int64)


def _vip(X, y, step, default_components):
    from sklearn.cross_decomposition import PLSRegression

    from .report import vip_scores

    target = np.asarray(y)
    if target.shape != (len(X),) or len(np.unique(target)) < 2:
        raise DataError("EXPERIMENT_DEGENERATE", "VIP 波段选择需要当前训练子集的标签，且至少有两类", reason_code='vip_labels_missing')
    rank = np.linalg.matrix_rank(X - X.mean(axis=0))
    components = min(step.n_components or default_components or 8, rank, len(X)-1, X.shape[1])
    if components < 1:
        raise DataError("EXPERIMENT_DEGENERATE", "VIP 波段选择需要至少一个有效训练特征", reason_code='vip_empty_features')
    response = target if target.dtype.kind == "f" else (target[:, None] == np.unique(target)).astype(float)
    estimator = PLSRegression(n_components=int(components)).fit(X, response)
    scores = vip_scores(estimator)
    if scores is None:
        raise DataError("EXPERIMENT_DEGENERATE", "训练子集无法计算有效的 VIP", reason_code='vip_degenerate')
    ranked = np.argsort(-scores, kind="stable")
    if step.threshold is not None:
        ranked = ranked[scores[ranked] >= step.threshold]
    indices = ranked[:step.top_k]
    if len(indices) < 2:
        raise DataError("EXPERIMENT_DEGENERATE", "VIP 波段选择后少于 2 个波段", reason_code='vip_too_few_bands')
    return indices


def _spa(X, top_k):
    # Use the thin R factor. Its columns have the same Gram matrix as centered X.
    R = np.linalg.qr(X - X.mean(axis=0), mode="r")
    norms = np.einsum("ij,ij->j", R, R)
    tolerance = norms.max() * (np.finfo(X.dtype).eps * max(X.shape))**2
    best_indices, best_score = None, -np.inf
    for start in range(R.shape[1]):
        residual = R.copy()
        available = norms.copy()
        indices, score = [], 0.
        column = start
        for _ in range(top_k):
            norm_squared = available[column]
            if norm_squared <= tolerance:
                break
            indices.append(column)
            score += np.log(norm_squared)
            if len(indices) == top_k:
                break
            direction = residual[:, column] / np.sqrt(norm_squared)
            residual -= direction[:, None] * (direction @ residual)
            available = np.einsum("ij,ij->j", residual, residual)
            available[indices] = -1.
            column = int(np.argmax(available))
        if len(indices) == top_k:
            subset = tuple(sorted(indices))
            tied = np.isclose(score, best_score, rtol=0, atol=1e-12)
            if best_indices is None or (subset < best_indices if tied else score > best_score):
                best_indices, best_score = subset, score
    if best_indices is None:
        raise DataError("EXPERIMENT_DEGENERATE", "SPA 找不到足够多的线性独立波段，请降低 top_k",
                        reason_code='spa_insufficient_independent_bands')
    return best_indices
