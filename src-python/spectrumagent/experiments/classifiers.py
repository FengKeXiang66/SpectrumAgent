"""Classifier construction and responses shared by experiments and Study."""
import numpy as np

from spectrumagent.data import DataError


SCORE_DEFINITIONS = {**dict.fromkeys(("plsr","svr","rfr"),"continuous_estimate"),
    "lda": "shrinkage_lda_posterior",
    "plsda": "uncalibrated_pls_response",
    "svm": "uncalibrated_svm_margin",
    "rf": "rf_tree_vote_fraction",
    "cnn1d": "uncalibrated_cnn_logit",
}
SCORE_NOTES = {"continuous_estimate":"输出为连续回归估计。",
    SCORE_DEFINITIONS["lda"]: "收缩 LDA 分数为模型后验概率，未额外校准。",
    SCORE_DEFINITIONS["plsda"]: "PLS响应不是概率。",
    SCORE_DEFINITIONS["svm"]: "SVM 决策分数不是概率。",
    SCORE_DEFINITIONS["cnn1d"]: "1D-CNN 输出为网络原始分类响应（logits），未经概率校准。",
    SCORE_DEFINITIONS["rf"]: "随机森林分数为各树叶节点类别频率的平均值，未经概率校准。",
}
MODEL_NAMES = {"lda":"收缩 LDA","plsr":"PLSR","svr":"SVR","rfr":"随机森林回归","plsda": "PLS-DA", "svm": "SVM", "rf": "随机森林", "cnn1d": "1D-CNN"}
SVM_MAX_ITER = 20_000
SVC_CACHE_SIZE_MB = 1024


def svm_convergence_warning(max_iter):
    return f'SVM 达到最大迭代次数（{max_iter}）未收敛；建议先加入 SNV／标准化预处理、减小 C 或适当增大采样步长'


def svm_not_converged(estimator, caught_warnings=()):
    if getattr(estimator, "fit_status_", 0) != 0:
        return True
    from sklearn.exceptions import ConvergenceWarning
    return any(isinstance(item.message, ConvergenceWarning) for item in caught_warnings)


def make_estimator(kind, parameters):
    parameters = {key: value for key, value in parameters.items() if key != "kind"}
    if kind == "lda":
        from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
        return LinearDiscriminantAnalysis(**parameters)
    if kind == "svr":
        from sklearn.svm import SVR
        parameters.setdefault("cache_size", SVC_CACHE_SIZE_MB)
        return SVR(**parameters)
    if kind == "rfr":
        from sklearn.ensemble import RandomForestRegressor
        return RandomForestRegressor(**parameters,n_jobs=1)
    if kind in ("plsda","plsr"):
        from sklearn.cross_decomposition import PLSRegression
        return PLSRegression(**parameters)
    if kind == "svm":
        parameters.setdefault("max_iter", SVM_MAX_ITER)
        if parameters.get("kernel") == "linear":
            from sklearn.svm import LinearSVC
            linear = {key: value for key, value in parameters.items() if key not in ("kernel", "gamma")}
            linear.setdefault("dual", "auto")
            linear.setdefault("random_state", 42)
            return LinearSVC(**linear)
        from sklearn.svm import SVC
        parameters.setdefault("cache_size", SVC_CACHE_SIZE_MB)
        return SVC(**parameters, decision_function_shape="ovr", break_ties=True)
    if kind == "cnn1d":
        from .cnn1d import SpectralCNN1DClassifier
        return SpectralCNN1DClassifier(**parameters)
    from sklearn.ensemble import RandomForestClassifier
    return RandomForestClassifier(**parameters, n_jobs=1)


def fit_estimator(estimator, kind, features, y, classes, *, check=None):
    if kind == "cnn1d":
        estimator.fit(features, y, classes=classes, check=check)
        return
    target = (y[:, None] == classes).astype(float) if kind == "plsda" else y
    estimator.fit(features, target)


def responses_for(estimator, kind, features, classes):
    if kind in ("plsr","svr","rfr"):
        values = np.asarray(estimator.predict(features),dtype=float).reshape(-1,1)
        if len(values)!=len(features) or not np.isfinite(values).all():
            raise DataError("EXPERIMENT_DEGENERATE","回归预测非有限或维度异常")
        return values
    if kind == "svm":
        margins = np.asarray(estimator.decision_function(features), dtype=np.float64)
        if margins.ndim == 1:
            responses = np.column_stack((-margins, margins))
            # At an exact zero libsvm can pick the positive class. Keep that
            # decision in the ordered response matrix without altering other margins.
            tied = margins == 0
            if tied.any():
                positive = estimator.predict(features[tied]) == classes[1]
                responses[tied, 1] = np.where(positive, np.nextafter(0., 1.), 0.)
        else:
            responses = margins
    elif kind in ("rf", "lda"):
        responses = estimator.predict_proba(features)
    elif kind == "cnn1d":
        responses = estimator.decision_function(features)
    else:
        responses = estimator.predict(features)

    responses = np.asarray(responses, dtype=np.float64)
    if responses.shape != (len(features), len(classes)) or not np.isfinite(responses).all():
        raise DataError("EXPERIMENT_DEGENERATE", "模型分数维度不符或包含非有限值")
    return responses
