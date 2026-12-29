"""Numerical summaries and directly viewable reports for completed experiments."""
from html import escape
import os
from pathlib import Path

import numpy as np

from .classifiers import SCORE_DEFINITIONS, SCORE_NOTES
from .class_order import class_key


IMPORTANCE_LABELS = {
    "plsr_vip": ("PLSR VIP","VIP","PLSR 关键波段"),
    "svr_linear_weight": ("SVR weights","Absolute weight","线性 SVR 权重"),
    "rfr_importance": ("Forest importance","Importance","回归森林重要性"),
    "plsda_vip": ("PLS-DA wavelength importance", "VIP", "关键波段贡献（VIP）"),
    "rf_gini_importance": ("Random forest wavelength importance", "Gini importance", "随机森林波段重要性"),
    "svm_linear_weight": ("Linear SVM wavelength weights", "Weight norm", "线性 SVM 波段权重"),
}


def regression_metrics(y, prediction):
    from sklearn.metrics import r2_score
    from spectrumagent.data import DataError
    if not np.isfinite(prediction).all():
        raise DataError('EXPERIMENT_DEGENERATE','回归预测非有限')
    delta = prediction-y
    rmse=float(np.sqrt(np.mean(delta**2)))
    std=float(np.std(y))
    return dict(n=len(y),r2=float(r2_score(y,prediction)) if len(y)>1 and std else None,
                rmse=rmse,mae=float(np.mean(abs(delta))),bias=float(np.mean(delta)),
                rpd=std/rmse if std and rmse else None,y_std=std,y_min=float(min(y)),y_max=float(max(y)),
                definition='continuous_v1; residual=prediction-truth; std ddof=0')


def regression_text(score):
    names = [('n','观测数'), ('r2','R²'), ('rmse','RMSE'), ('mae','MAE'), ('rpd','RPD'),
             ('bias','Bias'), ('y_min','实测最小值'), ('y_max','实测最大值'), ('y_std','实测标准差')]
    return '残差为预测减实测 · ' + ' · '.join(f'{label} {score[key]:.6g}' for key, label in names
                                         if score.get(key) is not None)


def regression_plots(folder,train,test,predictions):
    from matplotlib.figure import Figure
    from spectrumagent.storage import guard as storage
    labels = {'train': '训练集', 'test': '测试集'}
    font = _label_font([*labels.values(), '实测值', '预测值', '残差（预测 − 实测）'])
    for residual in (False,True):
        fig=Figure(figsize=(7,5), constrained_layout=True)
        ax=fig.subplots()
        sides = [('train', train)] + ([('test', test)] if test is not None else [])
        for role, y in sides:
            pred=predictions[role]
            ax.scatter(pred if residual else y,pred-y if residual else pred,label=labels[role],s=12,alpha=.6)
        if residual:
            ax.axhline(0,color='grey')
            ax.set_xlabel('预测值', fontproperties=font)
            ax.set_ylabel('残差（预测 − 实测）', fontproperties=font)
        else:
            axis=[min(y.min() for _, y in sides), max(y.max() for _, y in sides)]
            ax.plot(axis,axis,'k--')
            ax.set_xlabel('实测值', fontproperties=font)
            ax.set_ylabel('预测值', fontproperties=font)
        ax.legend(prop=font)
        file='regression_residuals.png' if residual else 'regression_scatter.png'
        with storage.atomic_output(folder/file,kind='EXPERIMENT_PLOT') as stream:
            fig.savefig(stream, format='png')


def metrics(y, prediction, classes, extras):
    if not classes:
        return regression_metrics(y,prediction)
    from sklearn.metrics import cohen_kappa_score, confusion_matrix, precision_recall_fscore_support

    labels = sorted(classes)
    precision, recall, f1, support = precision_recall_fscore_support(y, prediction, labels=labels, zero_division=0)
    present = support > 0
    matrix = confusion_matrix(y, prediction, labels=labels)
    result = {"n": len(y), "correct": int((y == prediction).sum()), "accuracy": float((y == prediction).mean()),
              "macro_precision": float(precision[present].mean()), "macro_recall": float(recall[present].mean()),
              "macro_f1": float(f1[present].mean()), "macro_labels": np.asarray(labels)[present].tolist(),
              "confusion_labels": labels, "confusion": matrix.tolist(),
              "definition": "macro over classes present in truth; zero precision contributes zero to macro", "per_class": []}
    for i, label in enumerate(labels):
        predicted = int(matrix[:, i].sum())
        result["per_class"].append({"label": label, "name": classes[label], "support": int(support[i]),
                                    "predicted": predicted, "precision": float(precision[i]) if predicted else None,
                                    "recall": float(recall[i]) if support[i] else None,
                                    "f1": float(f1[i]) if support[i] else None})
    if "kappa" in extras:
        value = float(cohen_kappa_score(y, prediction, labels=labels))
        result["kappa"] = value if np.isfinite(value) else None
    if "weighted_f1" in extras:
        result["weighted_f1"] = float(np.average(f1, weights=support))
    if "balanced_accuracy" in extras:
        result["balanced_accuracy"] = result["macro_recall"]
    return result


def representative_curves(X, y, classes, axis):
    if not classes:
        classes,y={1:'Overall'},np.ones(len(y))
    rows = []
    for label in sorted(classes):
        values = X[y == label]
        rows.append({"label": label, "name": classes[label], "count": len(values),
                     "mean": values.mean(axis=0).tolist() if len(values) else None,
                     "std": values.std(axis=0, ddof=0).tolist() if len(values) else None})
    return {"axis": axis, "aggregation": "equal_weight_per_observation", "std_ddof": 0, "classes": rows}


def vip_scores(estimator):
    scores, loadings, weights = estimator.x_scores_, estimator.y_loadings_, estimator.x_weights_
    ssy = np.sum(scores**2, axis=0) * np.sum(loadings**2, axis=0)
    total = ssy.sum()
    if not np.isfinite(total) or total <= 0:
        return None
    active = ssy > 0
    weights = weights[:, active]
    norms = np.linalg.norm(weights, axis=0)
    if not np.isfinite(norms).all() or np.any(norms <= 0):
        return None
    vip = np.sqrt(len(weights) * ((weights / norms)**2 @ (ssy[active] / total)))
    return vip if np.isfinite(vip).all() else None


def wavelength_importance(estimator, wavelengths_nm, classes):
    if wavelengths_nm is None:
        return None

    from sklearn.cross_decomposition import PLSRegression
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.svm import LinearSVC, SVC

    from sklearn.ensemble import RandomForestRegressor
    from sklearn.svm import SVR
    extras = {}
    if isinstance(estimator, RandomForestRegressor):
        method,key,values='rfr_importance','score',estimator.feature_importances_
    elif isinstance(estimator, SVR) and estimator.kernel=='linear':
        method,key,values='svr_linear_weight','score',abs(estimator.coef_[0])
    elif isinstance(estimator, PLSRegression) and not classes:
        method,key,values='plsr_vip','score',vip_scores(estimator)
        if values is None:return None
    elif isinstance(estimator, PLSRegression):
        method, key = "plsda_vip", "vip"
        values = vip_scores(estimator)
        if values is None:
            return None
        # Reverse sklearn's output-unit rescaling for coefficients on the PLS fit scale.
        coefficients = estimator.coef_ * estimator._x_std / estimator._y_std[:, None]
        extras = {"above_one_count": int((values >= 1).sum()), "coefficient_space": "pls_fit",
                  "coefficients_by_class": [{"label": label, "name": classes[label], "coefficients": row.tolist()}
                                            for label, row in zip(sorted(classes), coefficients, strict=True)],
                  "mean_absolute_coefficient": np.abs(coefficients).mean(axis=0).tolist()}
    elif isinstance(estimator, RandomForestClassifier):
        method, key = "rf_gini_importance", "score"
        values = estimator.feature_importances_
    elif isinstance(estimator, LinearSVC) or (isinstance(estimator, SVC) and estimator.kernel == "linear"):
        method, key = "svm_linear_weight", "score"
        values = np.linalg.norm(estimator.coef_, axis=0)
    else:
        return None
    if values.shape != (len(wavelengths_nm),) or not np.isfinite(values).all():
        return None
    wavelengths = np.asarray(wavelengths_nm, dtype=np.float64)
    winners = np.argsort(-values, kind="stable")[:32]
    return {"method": method, "title": IMPORTANCE_LABELS[method][0], "band_count": len(wavelengths),
            "wavelengths_nm": wavelengths.tolist(), key: values.tolist(), **extras,
            "top_wavelengths": [{"rank": rank, "wavelength_nm": float(wavelengths[index]), key: float(values[index])}
                                for rank, index in enumerate(winners, 1)]}


def _label_font(labels):
    from matplotlib.font_manager import FontProperties
    from matplotlib.ft2font import FT2Font

    glyphs = {ord(char) for label in labels for char in label if ord(char) > 127}
    if not glyphs:
        return None

    from unicodedata import name as character_name
    han = {code for code in glyphs if character_name(chr(code), '').startswith('CJK UNIFIED IDEOGRAPH')}
    fonts = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    best, rank = None, (0, 0)
    for name in ('msyh.ttc', 'simhei.ttf', 'simsun.ttc'):
        candidate = fonts / name
        if not candidate.is_file():
            continue
        font = FT2Font(str(candidate))
        covered = glyphs.intersection(font.get_charmap())
        if covered == glyphs:
            return FontProperties(fname=candidate)
        score = (len(han & covered), len(covered))
        if score > rank:
            best, rank = font.family_name, score

    # A fixed filename prevents Matplotlib from falling back for missing symbols.
    families = [best] if best else []
    if (fonts / 'seguisym.ttf').is_file():
        families.append('Segoe UI Symbol')
    return FontProperties(family=families) if families else None


def importance_plot(importance, path, title):
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    has_vip = importance["method"] == "plsda_vip"
    key = "vip" if has_vip else "score"
    metric = IMPORTANCE_LABELS[importance["method"]][1]
    figure = Figure(figsize=(10, 7 if has_vip else 4), constrained_layout=True)
    FigureCanvasAgg(figure)
    axes = figure.subplots(2 if has_vip else 1, sharex=True, squeeze=False)[:, 0]
    axis = axes[0]
    wavelengths = importance["wavelengths_nm"]
    axis.plot(wavelengths, importance[key], marker=".", color="#1260a1")
    if has_vip:
        axis.axhline(1.0, linestyle="--", color="#65717d", label="VIP = 1.0")
        axis.legend(loc="lower left")
    peaks = sorted(importance["top_wavelengths"][:5], key=lambda row: row["wavelength_nm"])
    axis.scatter([row["wavelength_nm"] for row in peaks], [row[key] for row in peaks],
                 color="#b45309", zorder=3)
    axis.set(title=title, ylabel=metric)
    axis.margins(y=.30)
    # Space labels across the top even when several of the strongest bands are adjacent.
    left, right = axis.get_xlim()
    positions = []
    for row in peaks:
        x = (row["wavelength_nm"] - left) / (right - left)
        positions.append(max(x, positions[-1] + .10 if positions else .07))
    ceiling = .93
    for index in range(len(positions)-1, -1, -1):
        positions[index] = min(positions[index], ceiling)
        ceiling = positions[index] - .10
    for row, x in zip(peaks, positions):
        axis.annotate(f'{row["wavelength_nm"]:g} nm', xy=(row["wavelength_nm"], row[key]),
                          xytext=(x, .94), textcoords="axes fraction", ha="center", fontsize=8,
                          arrowprops={"arrowstyle": "-", "color": "#b45309", "linewidth": .7})
    if has_vip:
        coef_axis = axes[1]
        for row in sorted(importance["coefficients_by_class"], key=lambda row: class_key(row["name"])):
            coef_axis.plot(wavelengths, row["coefficients"], label=row["name"])
        coef_axis.plot(wavelengths, importance["mean_absolute_coefficient"], color="#313943", linestyle="--",
                       label="Mean |coefficient|")
        coef_axis.set_ylabel("PLS fit coefficients")
        coef_axis.legend(prop=_label_font(row["name"] for row in importance["coefficients_by_class"]))
    axes[-1].set_xlabel("Wavelength (nm)")
    for axis in axes:
        axis.grid(alpha=.2)
    figure.savefig(path, dpi=140, format='png')


def curve_plot(curves, path, title):
    # Object API avoids changing pyplot's global backend in the desktop server.
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    figure = Figure(figsize=(10, 5), constrained_layout=True)
    FigureCanvasAgg(figure)
    ax = figure.subplots()
    for row in sorted(curves["classes"], key=lambda row: class_key(row["name"])):
        if row["mean"] is None:
            continue
        mean, std = np.asarray(row["mean"]), np.asarray(row["std"])
        line, = ax.plot(curves["axis"], mean, label=f'{row["name"]} (n={row["count"]})')
        ax.fill_between(curves["axis"], mean-std, mean+std, color=line.get_color(), alpha=.12)
    ax.set(title=title, xlabel="Wavelength (nm) / component index", ylabel="Mean +/- population SD")
    ax.legend(prop=_label_font(row['name'] for row in curves['classes'] if row['mean'] is not None))
    ax.grid(alpha=.2)
    figure.savefig(path, dpi=140, format='png')


def split_warning_banner(test_usage, checks):
    from .inputs import independent_duplicate_warning
    warning = independent_duplicate_warning(test_usage, checks)
    return ('<p data-split-warning="true" role="alert" style="padding:12px;border:2px solid #a22820;'
            'background:#fff2ef;color:#721b15;font-weight:bold">'+escape(warning)+'</p>') if warning else ''


def configuration_html(config):
    names = {'lda':'收缩 LDA', 'plsda':'PLS-DA', 'plsr':'PLSR', 'svm':'SVM', 'svr':'SVR', 'rf':'随机森林分类', 'rfr':'随机森林回归', 'cnn1d':'1D-CNN',
             'savgol':'SG 平滑与导数', 'standard_scale':'训练集标准化', 'center':'训练集中心化',
             'snv':'SNV 标准正态变量变换', 'l2':'L2 归一化', 'msc':'多元散射校正',
             'continuum':'连续统去除', 'absorbance':'吸光度变换', 'pca':'PCA 降维',
             'band_select':'波段选择', 'band_aggregate':'波段聚合'}
    params = {'kernel':'核函数', 'max_iter':'迭代上限', 'scale':'内部缩放', 'tol':'收敛容差',
              'epsilon':'容忍间隔', 'class_weight':'类别权重', 'window':'窗口', 'polyorder':'多项式阶数', 'derivative':'导数阶数',
              'delta_nm':'间隔（nm）', 'mode':'模式', 'method':'方法', 'n_estimators':'树数量',
              'max_depth':'最大深度', 'min_samples_leaf':'叶节点最少样本数', 'random_state':'随机种子',
              'epochs':'训练轮数', 'learning_rate':'学习率', 'batch_size':'批大小', 'patience':'早停耐心',
              'top_k':'保留波段数', 'threshold':'阈值', 'target_bands':'目标波段数',
              'width_nm':'聚合宽度（nm）', 'tolerance_nm':'匹配容差（nm）', 'wavelengths_nm':'固定波段'}

    def describe(item, key):
        kind = item.get(key, 'plsda')
        parts = []
        for k, v in item.items():
            if k == key or (k == 'gamma' and item.get('kernel') == 'linear'):
                continue
            if v is None and k not in ('class_weight', 'max_depth'):
                continue
            label = params.get(k, k)
            if k == 'n_components':
                label = '潜变量数' if kind != 'pca' else '主成分数'
            if isinstance(v, list):
                if k == 'wavelengths_nm' and len(v) > 8 and all(isinstance(x, (int, float)) for x in v):
                    value = f'共 {len(v)} 个（{min(v):g}–{max(v):g} nm）'
                elif len(v) > 8:
                    value = f'共 {len(v)} 项'
                else:
                    value = '、'.join(f'{x:g}' if isinstance(x, (int, float)) else str(x) for x in v)
            else:
                value = '无' if v is None else ('开启' if v else '关闭') if isinstance(v, bool) else str(v)
            parts.append(f'{label} {value}')
        return escape(' · '.join([names.get(kind, kind.upper()), *parts]))

    steps = ''.join('<li>'+describe(step, 'op')+'</li>' for step in config['preprocessing'])
    from .schema import exclusion_summary
    waves = config['wavelengths_nm']
    mask = exclusion_summary(config.get('excluded_ranges_nm'), len(waves), len(config.get('unmasked_wavelengths_nm') or waves))
    return ('<section data-experiment-config="1" style="overflow-wrap:anywhere"><h2>模型与预处理</h2>'
            '<p><b>模型</b>　'+describe(config['model'], 'kind')+'</p>'
            f'<p>输入波长 {waves[0]:g}–{waves[-1]:g} nm，共 {len(waves)} 个波段</p>'
            + ('<p>'+escape(mask)+'</p>' if mask else '')
            + '<b>预处理（按执行顺序）</b>'+('<ol>'+steps+'</ol>' if steps else '<p>无附加步骤</p>')+'</section>')


def confusion_table(score, classes, role):
    labels = score['confusion_labels']
    names = [str(classes.get(str(k), classes.get(k, k))) for k in labels]
    order = sorted(range(len(labels)), key=lambda i: class_key(names[i]))
    matrix = score['confusion']
    peak = max(1, max((value for row in matrix for value in row), default=1))
    title = {'train':'训练集拟合', 'prediction':'光谱预测'}.get(role, '测试集')
    body = ['<div style="overflow-x:auto"><table data-confusion="' + role + '" style="white-space:nowrap;text-align:center">',
            f'<caption>{title}混淆矩阵（计数）</caption><thead><tr><th>真值 ↓ ／预测 →</th>',
            *(f'<th scope="col">{escape(names[i])}</th>' for i in order)]
    missed = score.get('confusion_unclassified')
    if missed is not None:
        body.append('<th scope="col">未分类（计失败）</th>')
    body.append('</tr></thead><tbody>')
    for i in order:
        body.append(f'<tr><th scope="row">{escape(names[i])}</th>')
        for j in order:
            value = matrix[i][j]
            shade = round(110 * value / peak)
            body.append(f'<td style="background:rgb({255-shade},{255-shade//2},255);color:#10243a">{value}</td>')
        if missed is not None:
            body.append(f'<td>{missed[i]}</td>')
        body.append('</tr>')
    indicators = [('macro_precision','宏平均精确率'), ('macro_recall','宏平均召回率'),
                  ('macro_f1','宏平均 F1'), ('kappa','Kappa'), ('balanced_accuracy','均衡准确率'),
                  ('weighted_f1','加权 F1')]
    summary = ' · '.join(f'{title} {score[key]:.6f}' for key, title in indicators if score.get(key) is not None)
    return '<p>'+summary+'</p>'+''.join(body) + '</tbody></table></div>'


def class_metrics_table(score):
    rows = ['<table><tr><th>类别</th><th>真值数</th><th>精确率</th><th>召回率</th><th>F1</th></tr>']
    for row in sorted(score["per_class"], key=lambda row: class_key(row["name"])):
        values = [escape(row['name']), str(row['support'])]
        values.extend('未定义' if row[k] is None else f'{row[k]:.6f}' for k in ('precision','recall','f1'))
        rows.append('<tr>' + ''.join('<td>'+v+'</td>' for v in values)+'</tr>')
    return ''.join(rows)+'</table>'


def spatial_html(figures):
    if not figures:
        return ''
    body = ['<section data-spatial-split="1"><h2>图内空间划分</h2>',
            '<p>蓝色为训练区域，橙色为测试区域，黄色为分界线。跨线区域按重心整体归组。'
            '图示为标注掩膜，计数为划分时的区域数。同图探索性验证，不能视为独立测试。</p>',
            '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(310px,100%),1fr));gap:18px">']
    for name, caption in figures:
        image = f'<img src="{name}" alt="空间划分图">' if name else ''
        body.append(f'<figure style="margin:0;break-inside:avoid">{image}<figcaption>{escape(caption)}</figcaption></figure>')
    return ''.join(body) + '</div></section>'


def partition_html(record):
    if partition := record.get('csv_partition'):
        return ('<p data-csv-partition="1">归档数据范围 · ' + escape(partition['evaluation_scope'])
                + '。光谱行和分组均不等于独立实物。</p>')
    return ''


def html_report(result, figures=()):
    from .archive import evaluation_label
    from .inputs import split_check_text
    config = result["config"]
    has_test = config.get("test") is not None
    unit_value = (config.get("test") or config["train"])["evaluation_unit"]
    if has_test:
        protocol_line = '<p>训练指标反映拟合效果。测试用途为' + escape(evaluation_label(result)) + '。'
        if result.get('csv_partition') and config['test_usage']=='independent_test':
            protocol_line += '将结果用作独立测试依据前，请核实测试实物未参与训练、预处理拟合或选模。'
        protocol_line += '</p>'
    else:
        protocol_line = '<p>仅训练拟合定型（无留出测试集）。训练指标仅为拟合成绩，导出归档模型可用于推理。</p>'
    body = [f'<h1>{escape(config["name"])}</h1>',
            protocol_line, partition_html(result),
            '<p>评价单位：' + escape({'region':'标注区域','spectrum':'光谱','center_pixel':'中心像元'}.get(unit_value,unit_value)) +
            '。曲线按观测等权，阴影为总体标准差。' +
            SCORE_NOTES.get(result.get('score_definition', SCORE_DEFINITIONS['plsda']), '模型分数未经概率校准。') + '</p>',
            '<p>类别：' + escape('、'.join(f'{k}={v}' for k, v in sorted(config['classes'].items(), key=lambda pair: class_key(pair[1])))) + '</p>']
    if config.get('task_type')=='regression':
        body[-1]='<p>回归目标 '+escape((config.get('target_name') or 'y')+' '+(config.get('target_unit') or ''))+'</p>'
        body.append('<img src="regression_scatter.png"><img src="regression_residuals.png">')
        if config['model']['kind']=='svr' and config['model']['kernel']=='rbf':
            body.append('<p>RBF SVR 无直接线性波段权重。</p>')
    body.append('<p style="white-space:pre-line">' + escape(split_check_text(result.get('split_checks'))) + '</p>')
    from .csv_training import training_spectra
    body.extend('<p>'+escape(line)+'</p>' for line in training_spectra(config))
    if saved := config.get('workspace_evidence'):
        audit = saved['audit']
        body.append(f"<p>工作台审计 · 映射版本 {audit['mapping_version']} · {len(audit['groups'])} 组<br>"
                    + escape(audit['summary']) + '</p>')
    body.append(split_warning_banner(config['test_usage'], result.get('split_checks')))
    if config.get('notes'):
        body.append('<p style="white-space:pre-line">'+escape(config['notes'])+'</p>')
    if config.get('split_manifest'):
        body.append('<p>数据划分：' + escape(config['split_manifest']['split_id']) +
                    '。保存副本为 split_plan.json。</p>')
    for role, title in (('train', '训练'), ('test', '测试')):
        spec = config.get(role)
        if spec and spec.get('csv_group_kind'):
            from .csv_training import sampling_label
            body.append(f'<p>{title}表来源取谱：{escape(sampling_label(spec.get("spectrum")))}。按光谱记录评价，本步不做空间平均。</p>')
        if not spec or spec.get('kind') != 'roi_images':
            continue
        neighborhood, stride = spec['neighborhood'], spec['sampling_stride']
        sampling = (f'{neighborhood}×{neighborhood} 邻域，各标注区域内互不重叠'
                    if spec.get('non_overlapping') else '单像元取谱' if neighborhood == stride == 1
                    else f'{neighborhood}×{neighborhood} 邻域，采样步长 {stride} 像元')
        if spec.get('region_method'):
            from .schema import region_description
            sampling = region_description(spec['region_method'], spec.get('erosion_radius', 1))
        body.append(f'<p>{title}取谱：{len(spec["members"])} 幅原图，{sampling}。</p>')
    body.append(configuration_html(config))
    body.append(spatial_html(figures))
    for role in ("train", "test"):
        if role not in result["metrics"]:
            continue
        score = result["metrics"][role]
        sampling = result.get('datasets', {}).get(role, {}).get('sampling')
        if sampling:
            ordered = sorted(sampling['class_counts'].items(), key=lambda pair: class_key(config['classes'][pair[0]]))
            counts = '、'.join(f'{config["classes"][label]} {item["selected"]}/{item["eligible"]}'
                             for label, item in ordered)
            body.append(f'<p>训练类别抽样上限 {sampling["max_per_class"]}，种子 {sampling["sampling_seed"]}。'
                        f'实际抽样数／合格数 {escape(counts)}。</p>')
        title = '训练集拟合' if role == 'train' else evaluation_label(result)
        if 'rmse' in score:
            body.append(f'<h2>{title}</h2><p>{regression_text(score)}</p>')
            body.append(f'<img src="{role}_input.png"><img src="{role}_processed.png">')
            continue
        body.append(f'<h2>{title}</h2><p>{score["correct"]}/{score["n"]}，准确率 {score["accuracy"]:.4%}</p>')
        body.append(class_metrics_table(score))
        body.append(confusion_table(score, config['classes'], role))
        for stage in ("input", "processed"):
            body.append(f'<img src="{role}_{stage}.png" alt="{role} {stage} class means">')
    importance = result.get("wavelength_importance")
    for step in config.get("preprocessing", []):
        if step["op"] == "band_select" and step.get("method") == "explicit":
            from .inference_presentation import explicit_text
            body.append(f'<p>{escape(explicit_text(step))}</p>')
    if importance:
        method = importance["method"]
        _, metric, title = IMPORTANCE_LABELS[method]
        key = "vip" if method == "plsda_vip" else "score"
        body.append(f'<h2>{title}</h2>')
        if method == "plsda_vip":
            body.append(f'<p>VIP ≥ 1.0 的波段 {importance["above_one_count"]} / {importance["band_count"]}。'
                        '图中系数使用 PLS 拟合尺度，VIP 来自训练模型。</p>')
        elif method in ('plsr_vip','svr_linear_weight','rfr_importance'):
            body.append('<p>回归训练侧波段贡献，不代表因果关系。</p>')
        elif method == "rf_gini_importance":
            body.append('<p>分数为各波段在训练森林中贡献的归一化基尼不纯度下降。</p>')
        else:
            body.append('<p>分数为线性 SVM 判别系数在每个波段的 L2 范数。</p>')
        body.extend([f'<img src="wavelength_importance.png" alt="{title}">',
                     f'<table><caption>{metric} 排名前 {len(importance["top_wavelengths"])} 的波段</caption><tr><th>排名</th><th>波长（nm）</th><th>{metric}</th></tr>'])
        for row in importance["top_wavelengths"]:
            body.append(f'<tr><td>{row["rank"]}</td><td>{row["wavelength_nm"]:g}</td><td>{row[key]:.6f}</td></tr>')
        body.append('</table>')
        if importance.get("selected_wavelengths_nm"):
            selected = '、'.join(str(value) for value in importance["selected_wavelengths_nm"])
            body.append(f'<details><summary>冻结入选波段（nm）</summary><p>{selected}</p></details>')
    elif result['config']['model'].get('kind') == 'cnn1d':
        from .cnn1d import NO_LINEAR_WEIGHTS
        body.append(f'<p>{NO_LINEAR_WEIGHTS}</p>')
    return ('<!doctype html><html lang="zh"><meta charset="utf-8"><title>光谱实验结果</title>'
            '<style>body{font:16px sans-serif;max-width:1100px;margin:30px auto;padding:20px}'
            'table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:8px}img{max-width:100%}</style>'
            + ''.join(body) + '</html>')
