"""Build the summary for the local training report from verified archive records."""
from html import escape
import json
import math

from spectrumagent.data import DataError


def _format(value, percent=False):
    if type(value) not in (float, int) or not math.isfinite(value):
        return '—'
    return f'{value:.2%}' if percent else f'{value:.4f}'


def _name(value):
    return escape(str(value))


def _table(headers, rows):
    return ('<div style="overflow:auto"><table><thead><tr>'
            + ''.join(f'<th>{_name(k)}</th>' for k in headers) + '</tr></thead><tbody>'
            + ''.join('<tr>'+''.join(f'<td>{_name(v)}</td>' for v in row)+'</tr>' for row in rows)
            + '</tbody></table></div>')


def _study(dialogue, owner, record):
    """A candidate number alone is not a join key. Resolve the owned, frozen study."""
    selection = record['config'].get('study_selection') or {}
    if not selection.get('study_id'):
        return ''
    heading = '<h3>训练集内的候选对比</h3>'
    unavailable = '<p>原寻优结果在当前会话中无法核验，以下仅展示正式训练结果。</p>'
    try:
        result = dialogue.study.result(owner, selection['study_id'])
    except (DataError, FileNotFoundError):
        return heading + unavailable
    candidates = result.get('candidates', [])
    selected = selection.get('candidate_id')
    picked = next((c for c in candidates if c['id'] == selected), None)
    if (result.get('study_id') != selection['study_id'] or not picked or
            picked.get('model_kind') != record['config']['model']['kind'] or
            result.get('scoring') != selection.get('scoring')):
        return heading + unavailable
    if record.get('task_type') == 'regression':
        return heading + f'<p>已采用候选 {_name(selected)}。验证误差和正式测试误差应分别解读。</p>'
    rows = []
    for item in candidates:
        steps = ' → '.join(str(step.get('op', '')).upper() for step in item.get('preprocessing', ()))
        rows.append((str(item['id']) + (' · 已采用' if item['id'] == selected else ''),
                     steps or '原谱', item.get('model_label') or item.get('model_kind'),
                     _format(item.get('cv_f1')), _format(item.get('cv_accuracy'), True)))
    spread = picked.get('cv_accuracy_sd')
    variation = (f'各折准确率的标准差为 {spread * 100:.2f} 个百分点。'
                 if type(spread) in (float, int) and math.isfinite(spread) else '')
    return (heading + f'<p>{_name(result.get("folds"))} 折交叉验证，共 {len(rows)} 个候选。'
            f'已采用候选 {_name(selected)}，验证宏平均 F1 为 {_format(picked.get("cv_f1"))}。'
            + variation + '这些分数仅用于选方案。正式训练与测试另列如下。</p>'
            + '<details><summary>查看全部候选及验证分数</summary>'
            + _table(('编号', '预处理', '模型', '验证宏平均 F1', '验证准确率'), rows) + '</details>')


def overview(dialogue, owner, record, prediction=None):
    cfg = record['config']
    partition = record.get('csv_partition') or {}
    model = cfg['model']
    regression = record.get('task_type') == 'regression'
    rows = []
    for key, title in [('train', '训练拟合'), ('test', '测试')]:
        score = record['metrics'].get(key)
        if not score:
            continue
        if key == 'test':
            title = ('开发复核' if score.get('purpose') == 'development_regression'
                     else partition.get('evaluation_scope') or '测试')
        values = ([_format(score.get('r2')), _format(score.get('rmse'))] if regression else
                  [_format(score.get('accuracy'), True), _format(score.get('macro_f1'))])
        rows.append([title, partition.get(key+'_groups') or '—', score.get('n', '—'), *values])
    steps = ' → '.join(step['op'].upper() for step in cfg.get('preprocessing', [])) or '无附加预处理'
    sampling = ((cfg['train'].get('spectrum') or {}).get('sampling') or {})
    size = sampling.get('patch_size')
    sampling_text = f'{size}×{size} 无重叠块均值 · ' if sampling.get('method') == 'patch_mean' and size else ''
    parts = ['<section data-model-report="B"><h2>B 训练模型报告</h2>',
             f'<p>{_name(sampling_text)}{_name(steps)} → <strong>{_name(model["kind"].upper())}</strong>'
             f'　模型 {_name(record["experiment_id"][:8])}</p>',
             '<details><summary>正式训练参数</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
             + _name(json.dumps(dict(模型=model, 预处理=cfg.get('preprocessing', [])), ensure_ascii=False, indent=2))
             + '</pre></details>', _study(dialogue, owner, record), '<h3>正式训练与评价</h3>',
             _table(['用途', '组数', '观测数', *(['R²', 'RMSE'] if regression else ['准确率', '宏平均 F1'])], rows)]
    if not record['metrics'].get('test'):
        parts.append('<p>未设置测试集。训练拟合分数不能用于评价新数据表现。</p>')
    elif record['metrics']['test'].get('purpose') == 'development_regression':
        parts.append('<p>本次测试用于开发复核，不能作为独立新批次的验证结果。</p>')
    elif partition and (record.get('split_checks') or {}).get('physical_sample_independence') != 'verified':
        parts.append('<p>分组可隔离光谱来源。实物或采集批次是否独立仍需核实。</p>')
    if prediction is not None:
        from .inference_presentation import prediction_summary
        if (not record.get('model_sha256') or prediction.get('model_id') != record['experiment_id']
                or prediction.get('model_sha256') != record['model_sha256']):
            raise DataError('INFERENCE_ARTIFACT_CHANGED', '模型与预测记录不匹配，无法合并报告。')
        parts.append(f'<h3>本次预测 · {_name(prediction["run_id"][:8])}</h3>')
        parts.append('<p>'+_name(prediction_summary(prediction))+'</p>')
        score = prediction.get('metrics') or {}
        by_class = score.get('per_class', [])
        if (not regression and by_class and score.get('n') and
                sum(row['support'] for row in by_class) == score['n']):
            parts.append('<details><summary>各类别复核明细</summary>' + _table(['预测复核', '已知标签数', '精确率', '召回率', 'F1'], [
                [row['name'], row['support'], _format(row.get('precision'), True),
                 _format(row.get('recall'), True), _format(row.get('f1'))] for row in by_class
            ]) + '</details>')
        for note in dict.fromkeys(row['input_note'] for row in prediction['files'] if row.get('input_note')):
            parts.append('<p>'+_name(note)+'</p>')
        parts.append('<p>分类占比以光谱记录为单位。预测明细见同一结果包内的 CSV。</p>' if not regression
                     else '<p>逐条预测值见同一结果包内的 CSV。</p>')
    return ''.join(parts) + '</section>'


def prediction_report(results, owner, prediction):
    record = results.record(owner, experiment_id=prediction['model_id'])
    body = overview(results.dialogue, owner, record, prediction)
    return ('<!doctype html><html lang="zh"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>B 训练模型报告</title>'
            '<style>body{font:16px/1.72 "Microsoft YaHei",sans-serif;color:#18364a;background:#f3f8f9;'
            'max-width:850px;margin:32px auto;padding:0 14px}section{padding:clamp(14px,4vw,34px);'
            'border:1px solid #dae6eb;background:white;border-radius:18px}h2,h3{margin:1em 0 .3em}'
            'h2{margin-top:0}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}'
            'th,td{text-align:left;padding:9px;border-bottom:1px solid #e1ecee}th{background:#eaf6f7}'
            'summary{cursor:pointer;color:#076c79}p{overflow-wrap:anywhere}</style>'+body+'</html>').encode()
