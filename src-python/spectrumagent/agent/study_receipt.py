"""Closed Study vocabulary shared by local summaries and model re-projection."""
import math

from spectrumagent.experiments.study_confusion import public_confusion, sample_confusion


# Protocol, scoring, target, task and the treatment of tied votes.
PROTOCOLS = {
    'study_pixel_fold_v1': ('fold_mean_macro_f1', 'pixel', 'classification', None),
    'study_sample_oof_v1': ('pooled_oof_sample_macro_f1', 'sample', 'classification', 'exclude'),
    'study_sample_oof_v2': ('pooled_oof_sample_macro_f1_fixed_cohort_v2', 'sample', 'classification',
                            'count_as_error'),
    'regression_cv_v1': ('fold_mean_rmse', 'pixel', 'regression', None),
}
ERRORS = ('preprocessing_failed', 'rank_exceeded', 'fit_or_predict_failed', 'svm_not_converged',
          'svr_not_converged', 'sample_metric_undefined', 'CNN1D_RUNTIME_UNAVAILABLE',
          'EXPERIMENT_INPUT_INVALID', 'EXPERIMENT_DEGENERATE', 'STUDY_FAILED', 'STUDY_CANCELLED')
LEGACY_ERRORS = {'预处理方案无效': 'preprocessing_failed', '预处理无法在全部折计算': 'preprocessing_failed',
                 '潜变量超出至少一折的训练特征秩': 'rank_exceeded'}


def failure_code(row):
    code = row.get('error_code')
    if code in ERRORS:
        return code
    text = row.get('error')
    return LEGACY_ERRORS.get(text, 'unknown') if isinstance(text, str) else 'unknown'


def _number(value):
    return type(value) in (int, float) and abs(value) <= 10**15 and math.isfinite(value)


def validation_group_counts(data):
    sizes, total, folds = data.get('validation_group_counts'), data.get('group_count'), data.get('folds')
    if (data.get('grouping') == 'npz_group' and type(total) is int and 0 < total <= 10**15
            and type(folds) is int and 2 <= folds <= 10 and isinstance(sizes, list) and len(sizes) == folds
            and all(type(n) is int and 0 < n <= total for n in sizes) and sum(sizes) == total):
        return sizes.copy()


def metadata(data):
    """Use recorded protocols, never infer physical objects from input units or groups."""
    out = dict(validation_scope='training_internal')
    target, task = data.get('evaluation_target'), data.get('task_type')
    protocol, scoring = data.get('protocol'), data.get('scoring')
    if target in ('sample', 'pixel'):
        out['evaluation_target'] = target
    if task in ('classification', 'regression'):
        out['task_type'] = task
    if isinstance(protocol, str) and protocol in PROTOCOLS:
        out['protocol'] = protocol
    if any(scoring == p[0] for p in PROTOCOLS.values()):
        out['scoring'] = scoring
    if data.get('evaluation_unit') in ('region', 'spectrum', 'center_pixel', 'pixel', 'observation'):
        out['evaluation_unit'] = data['evaluation_unit']
    if type(data.get('folds')) is int and 2 <= data['folds'] <= 10:
        out['folds'] = data['folds']
    if data.get('grouping') == 'npz_group' and data.get('validation_group_basis') in (
            'source', 'batch', 'confirmed_sample', 'external'):
        out['validation_group_basis'] = data['validation_group_basis']
    if data.get('recommendation_rule') in ('best_cv_f1', 'best_pooled_oof', 'one_se'):
        out['recommendation_rule'] = data['recommendation_rule']
    if _number(data.get('one_se_threshold')):
        out['one_se_threshold'] = data['one_se_threshold']
    if data.get('ranking_status') in ('ready', 'sample_metric_undefined'):
        out['ranking_status'] = data['ranking_status']

    rule = data.get('recommendation_rule')
    matches = [p for key, p in PROTOCOLS.items()
               if (protocol is None or key == protocol) and (scoring is None or p[0] == scoring)
               and (target is None or p[1] == target) and (task is None or p[2] == task)
               and (rule is None or rule == ('one_se' if p[2] == 'regression' else
                                             'best_pooled_oof' if p[1] == 'sample' else 'best_cv_f1'))
               and data.get('tie_policy') in (None, p[3])
               and data.get('aggregation') in (None, 'pooled_oof' if p[1] == 'sample' else 'fold_mean')
               and data.get('scoring_unit') in (None, 'sample' if p[1] == 'sample' else 'observation')]
    if not matches or data.get('metadata_status') == 'inconsistent':
        out['metadata_status'] = 'inconsistent'
        out.pop('ranking_status', None)
        out.pop('one_se_threshold', None)
        return out
    if len({entry[1] for entry in matches}) == 1:
        target = matches[0][1]
    if len(matches) == 1:
        _, target, task, tie = matches[0]
        out['task_type'] = task
        if tie:
            out['tie_policy'] = tie
    if target in ('sample', 'pixel'):
        out.update(scoring_unit='sample' if target == 'sample' else 'observation',
                   aggregation='pooled_oof' if target == 'sample' else 'fold_mean')
    if target == 'sample':
        out['task_type'] = 'classification'
    if any(data.get(k) is not None and data[k] != out.get(k) for k in ('scoring_unit', 'aggregation', 'tie_policy')):
        out['metadata_status'] = 'inconsistent'
    elif data.get('metadata_status') == 'legacy' or data.get('legacy_defaults'):
        out['metadata_status'] = 'legacy'
        defaults = data.get('legacy_defaults')
        if isinstance(defaults, list):
            for key in ('scoring', 'protocol', 'recommendation_rule'):
                if key in defaults:
                    out.pop(key, None)
    elif not all(k in out for k in ('protocol', 'scoring', 'evaluation_target', 'recommendation_rule', 'folds')):
        out['metadata_status'] = 'partial'
    else:
        out['metadata_status'] = 'recorded'
    return out


def _issue(row, key):
    if key not in row:
        previous = row.get('metric_issues')
        issue = previous.get(key) if isinstance(previous, dict) else None
        return issue if issue in ('non_finite', 'unavailable', 'invalid') else 'missing'
    v = row[key]
    if v is None:
        return 'unavailable'
    if type(v) is float and not math.isfinite(v):
        return 'non_finite'
    if not _number(v) or (key.endswith('_sd') and v < 0):
        return 'invalid'
    if key in ('cv_f1', 'cv_accuracy', 'cv_precision', 'cv_recall', 'fold_f1_mean') and not 0 <= v <= 1:
        return 'invalid'
    if key in ('cv_rmse', 'cv_rpd', 'cv_mae') and v < 0:
        return 'invalid'


DECLARATIONS = ('evaluation_target', 'aggregation', 'scoring_unit', 'scoring', 'protocol', 'task_type',
                'tie_policy', 'recommendation_rule')


def check_ranking(summary, rows, meta, *, truncated=False):
    for key in ('best', 'recommended'):
        if key not in summary:
            continue
        matches = [r for r in rows if isinstance(r, dict) and r.get('id') == summary[key]]
        if (meta.get('metadata_status') == 'inconsistent' or meta.get('ranking_status') == 'sample_metric_undefined'
                or not matches and not truncated
                or any(candidate_metrics(r, meta)['score_status'] != 'available' for r in matches)):
            summary.pop(key)


def update_candidate(item, row, meta, *, archive=False):
    item.update(candidate_metrics(row, meta, archive=archive))
    if item['score_status'] != 'available' or meta.get('ranking_status') == 'sample_metric_undefined':
        item.pop('rank', None)
        item.pop('sample_rank', None)


def candidate_metrics(row, meta, *, archive=False):
    """Rebuild all text from finite numbers. Ignore free-form historical metrics."""
    sample = meta.get('scoring_unit') == 'sample'
    # Old receipts may lack a task type. A previous pass has already removed
    # invalid RMSE values, but retained their typed availability markers.
    prior = row.get('metric_issues')
    has_rmse = 'cv_rmse' in row or (isinstance(prior, dict) and 'cv_rmse' in prior)
    regression = meta.get('task_type') == 'regression' or (
        'task_type' not in meta and has_rmse and not sample)
    failed = (bool(row.get('error') or row.get('error_code')) or row.get('score_status') in ('failed', 'undefined')
              or row.get('status') not in (None, 'succeeded', 'ok'))
    out = {}
    if failed:
        out['error_code'] = failure_code(row)
        out['score_status'] = 'undefined' if row.get('score_status') == 'undefined' or out['error_code'] == 'sample_metric_undefined' else 'failed'
    if (meta.get('metadata_status') == 'inconsistent' or row.get('score_status') == 'inconsistent' or
            row.get('metadata_status') == 'inconsistent' or
            metadata({**meta, **{k: row[k] for k in DECLARATIONS if k in row}})['metadata_status'] == 'inconsistent' or
            any(k in row and k in meta and row[k] != meta[k]
                for k in DECLARATIONS)):
        out.setdefault('score_status', 'inconsistent')
        return out

    if regression:
        keys = ('cv_rmse', 'cv_rmse_sd', 'cv_r2', 'cv_r2_sd', 'cv_mae', 'cv_mae_sd', 'cv_rpd', 'cv_rpd_sd')
    else:
        keys = ('cv_f1', 'cv_accuracy', 'cv_precision', 'cv_recall')
        if sample:
            keys += ('fold_f1_mean', 'fold_f1_sd')
        elif meta.get('scoring_unit') == 'observation':
            keys += ('cv_f1_sd',)
            if 'cv_accuracy_sd' in row or (isinstance(prior, dict) and 'cv_accuracy_sd' in prior):
                keys += ('cv_accuracy_sd',)
        compact = row.get('oof_confusion')
        if sample and archive:
            compact = sample_confusion(row.get('sample_oof'))
        out['oof_confusion'] = public_confusion(compact, sample)
    if failed:
        return out
    issues = {}
    for key in keys:
        issue = _issue(row, key)
        if issue is None:
            out[key] = row[key]
        elif issue != 'missing' or key in (keys[0], 'cv_f1_sd', 'fold_f1_sd', 'fold_f1_mean', 'cv_rmse_sd', 'cv_r2'):
            issues[key] = issue
    if issues and not failed:
        out['metric_issues'] = issues
    out.setdefault('score_status', issues.get(keys[0], 'available'))
    if out['score_status'] != 'available':
        return out
    if regression:
        out['metrics'] = f"交叉验证 RMSE {out['cv_rmse']:.4g}"
        if 'cv_r2' in out:
            out['metrics'] += f"，R² {out['cv_r2']:.4g}"
    elif 'scoring_unit' in meta:
        unit = '实物 pooled OOF' if sample else '观测级 CV 折均值'
        out['metrics'] = f"{unit} Macro-F1 {out['cv_f1']:.2%}"
        if 'cv_accuracy' in out:
            out['metrics'] += f"，准确率 {out['cv_accuracy']:.2%}"
    return out


def verified_recommendation(view):
    """Summarize only the validated current-turn observation, without another task lookup."""
    import json
    if not view or view.get('status') != 'succeeded' or view.get('ranking_status') != 'ready':
        return ''
    pick = view.get('recommended') or view.get('best')
    if not pick:
        return ''
    matches = [c for c in json.loads(view.get('candidates_json', '[]')) if c.get('id') == pick]
    if len(matches) != 1 or matches[0].get('score_status') != 'available' or not matches[0].get('metrics'):
        return ''
    row = matches[0]
    model = {'lda': '收缩 LDA', 'rf': '随机森林', 'plsda': 'PLS-DA', 'plsr': 'PLS 回归',
             'rfr': '随机森林回归'}.get(row.get('model_kind'), row.get('model_kind', ''))
    steps = row.get('preprocessing_ops')
    prep = '' if steps is None else ' · ' + (' → '.join(op.upper() for op in steps) or '原谱')
    spread = row.get('cv_f1_sd')
    risk = f"宏平均 F1 的折间标准差为 {spread:.3f}。" if spread is not None else ''
    return (f"本轮已核实候选 {pick}，{model}{prep}。{row['metrics']}。{risk}"
            "这是训练集内部验证成绩，尚不能据此判断新样本表现。")
