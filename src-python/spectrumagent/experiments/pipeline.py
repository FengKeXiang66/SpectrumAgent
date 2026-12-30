"""Training-only fitted transformations with a serializable parameter definition."""
import numpy as np

from spectrumagent.data import DataError
from .schema import aggregate_bins, segment_edges


class SpectralPipeline:
    def __init__(self, steps, excluded_ranges_nm=()):
        self.excluded_ranges_nm = excluded_ranges_nm
        self.steps = steps
        self.fitted = None

    @staticmethod
    def _step(X, step, fitted=None, *, skip_degenerate=False):
        if step.op == "savgol":
            from scipy.signal import savgol_filter
            def apply(block):
                return savgol_filter(block, step.window, step.polyorder, deriv=step.derivative,
                                     delta=step.delta_nm, mode=step.mode, axis=1)
            X = (np.concatenate([apply(X[:, a:b]) for a, b in zip(fitted, fitted[1:])], axis=1)
                 if fitted is not None else apply(X))
        elif step.op == "l2":
            norm = np.linalg.norm(X, axis=1, keepdims=True)
            X = X / np.where(norm > step.epsilon, norm, 1.)
        elif step.op == "snv":
            std = X.std(axis=1, ddof=step.ddof, keepdims=True)
            if skip_degenerate:
                std[(std <= 1e-12) | ~np.isfinite(std)] = np.nan
            elif np.any(std <= 1e-12):
                raise DataError("EXPERIMENT_DEGENERATE", "SNV包含零方差光谱", reason_code='snv_zero_variance')
            X = (X-X.mean(axis=1, keepdims=True))/std
        elif step.op == "absorbance":
            if step.clip:
                X = np.maximum(X, step.epsilon)
            elif skip_degenerate:
                X = np.where(X > 0, X, np.nan)
            elif np.any(X <= 0):
                raise DataError("EXPERIMENT_DEGENERATE", "吸光度变换要求反射率严格为正", reason_code='absorbance_non_positive')
            X = -np.log10(X)
        elif step.op == "msc":
            reference = X.mean(axis=0) if fitted is None else fitted
            reference_mean = reference.mean()
            centered = reference - reference_mean
            denominator = float(np.dot(centered, centered))
            if not np.isfinite(denominator) or denominator <= step.epsilon:
                raise DataError("EXPERIMENT_DEGENERATE", "MSC 参考谱包含非有限值或波段间变化过小",
                                reason_code='msc_reference_degenerate')
            if fitted is None:
                fitted = reference.copy()
            means = X.mean(axis=1, keepdims=True)
            slopes = ((X - means) @ centered)[:, None] / denominator
            if skip_degenerate:
                slopes[(np.abs(slopes) <= step.epsilon) | ~np.isfinite(slopes)] = np.nan
            elif np.any(np.abs(slopes) <= step.epsilon):
                raise DataError("EXPERIMENT_DEGENERATE", "MSC 回归斜率为零或过小", reason_code='msc_degenerate')
            intercepts = means - slopes * reference_mean
            X = (X - intercepts) / slopes
        elif step.op == "band_select":
            X = X[:, fitted]
        elif step.op == "band_aggregate":
            reduce = np.mean if step.reducer == "mean" else np.median
            X = np.column_stack([reduce(X[:, group], axis=1) for group in fitted["groups"]])
        elif step.op == "continuum":
            from spectrumagent.preprocess.operators.continuum import upper_hull

            bands = np.arange(X.shape[1])
            output = np.empty_like(X)
            for index, row in enumerate(X):
                vertices = upper_hull(row) if step.method == "convex_hull" else [0, len(row)-1]
                baseline = np.interp(bands, vertices, row[vertices])
                if np.any(np.abs(baseline) <= step.epsilon):
                    if skip_degenerate:
                        output[index] = np.nan
                        continue
                    raise DataError("EXPERIMENT_DEGENERATE", "连续统包络线包含零值或过小值", reason_code='continuum_zero')
                output[index] = row / baseline
            X = output
        else:
            if fitted is None:
                from sklearn.decomposition import PCA
                from sklearn.preprocessing import StandardScaler
                fitted = (PCA(n_components=step.n_components, svd_solver="full") if step.op == "pca"
                          else StandardScaler(with_std=step.op == "standard_scale"))
                fitted.fit(X)
            X = fitted.transform(X)
        if not skip_degenerate and not np.isfinite(X).all():
            raise DataError("EXPERIMENT_DEGENERATE", "预处理产生非有限数值", op=step.op, reason_code='preprocessing_nonfinite')
        return X, fitted

    def fit_transform(self, X, y=None, *, default_components=None, wavelengths_nm=None):
        X = np.asarray(X, dtype=np.float64)
        current_axis = None if wavelengths_nm is None else np.asarray(wavelengths_nm, dtype=np.float64)
        self.fitted = []
        for step in self.steps:
            fitted = None
            if step.op == "savgol" and getattr(self, 'excluded_ranges_nm', ()):
                step.check_axis(current_axis, self.excluded_ranges_nm)
                fitted = segment_edges(current_axis, self.excluded_ranges_nm)
            if step.op == "band_select":
                from .band_selection import select_bands

                fitted = select_bands(X, step, y, default_components, wavelengths_nm=current_axis)
                if current_axis is not None:
                    current_axis = current_axis[fitted]
            elif step.op == "pca":
                current_axis = None
            elif step.op == "band_aggregate":
                if current_axis is None or current_axis.shape != (X.shape[1],):
                    raise DataError("EXPERIMENT_AXIS_INVALID", "波段聚合需要与输入波段对应的物理波长轴",
                                    reason_code='aggregate_requires_physical_axis')
                try:
                    groups, centers = aggregate_bins(current_axis, step)
                except ValueError as error:
                    raise DataError("EXPERIMENT_AXIS_INVALID", str(error), reason_code='aggregate_axis_invalid') from error
                fitted = {"groups": groups, "centers_nm": centers}
                current_axis = np.asarray(centers, dtype=np.float64)
            X, fitted = self._step(X, step, fitted)
            self.fitted.append(fitted)
        return X

    def transform(self, X, *, skip_degenerate=False):
        if self.fitted is None or len(self.fitted) != len(self.steps):
            raise DataError("EXPERIMENT_MODEL_INVALID", "预处理尚未拟合", reason_code='pipeline_not_fitted')
        X = np.asarray(X, dtype=np.float64)
        if skip_degenerate:
            valid = np.isfinite(X).all(axis=1)
            if not valid.all():
                X = X[valid]
        for step, fitted in zip(self.steps, self.fitted):
            if step.op in {'center','standard_scale','pca','msc','band_select','band_aggregate'} and fitted is None:
                raise DataError('EXPERIMENT_MODEL_INVALID', '归档预处理缺少训练时拟合参数，拒绝在推理数据上重新拟合',
                                reason_code='archive_missing_fitted_preprocess')
            if not skip_degenerate:
                X, _ = self._step(X, step, fitted)
            elif len(X):
                # Compact before the next operator, preserving original pixel order.
                with np.errstate(over='ignore', invalid='ignore', divide='ignore'):
                    X, _ = self._step(X, step, fitted, skip_degenerate=True)
                keep = np.isfinite(X).all(axis=1)
                if not keep.all():
                    valid[valid] = keep
                    X = X[keep]
        return (X, valid) if skip_degenerate else X

    def output_wavelengths(self, wavelengths_nm):
        if self.fitted is None or len(self.fitted) != len(self.steps):
            raise DataError("EXPERIMENT_MODEL_INVALID", "预处理尚未拟合", reason_code='pipeline_not_fitted')
        axis = np.asarray(wavelengths_nm, dtype=np.float64)
        for step, fitted in zip(self.steps, self.fitted):
            if step.op == "pca":
                return None
            if step.op == "band_select":
                if fitted is None:
                    raise DataError("EXPERIMENT_MODEL_INVALID", "归档预处理缺少冻结波段索引",
                                    reason_code='archive_missing_band_indices')
                axis = axis[fitted]
            elif step.op == "band_aggregate":
                if fitted is None:
                    raise DataError("EXPERIMENT_MODEL_INVALID", "归档预处理缺少冻结波段箱",
                                    reason_code='archive_missing_band_bins')
                axis = np.asarray(fitted["centers_nm"], dtype=np.float64)
        return axis.tolist()
