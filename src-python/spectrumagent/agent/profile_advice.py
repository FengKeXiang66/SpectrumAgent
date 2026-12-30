"""Explicit, read-only interpretation of a saved training report, with no chat history or tools."""
import json
import re

from spectrumagent.data import DataError
from .annotation_planner import offline_reason
from .llm import check_reply, require_safe_record
from .profile_view import profile_view


def messages(summary):
    from spectrumagent.experiments.data_profile import tool_summary

    # Treat class names, file names, spectral arrays, paths and report text as local data.
    view = profile_view(tool_summary(summary))
    stats = json.loads(view.get('facts_json', '{}'))
    analysis = summary['analysis']
    stats.update(task=analysis['kind'], group_count=analysis['group_count'],
                 min_groups_per_class=min(analysis['group_counts'].values(), default=0),
                 requires_review=analysis['status'] == 'review',
                 observations=summary['total_count'], finite_rows=summary['valid_count'])
    if pca := analysis.get('pca'):
        stats.update(pc1_share=pca['share'][0], pc2_share=pca['share'][1])
    if pair := (summary['distances'].get('sam_deg') or {}).get('closest'):
        stats['min_angular_separation_ratio'] = pair['ratio']
    if (summary.get('preprocessing_comparison') or {}).get('pipeline_label') == 'SNV':
        stats['transformation'] = 'SNV'
    return [
        dict(role='system', content=(
            '你是光谱实验助手。只依据训练集匿名统计，用两三句中文为新手解读关键局限和下一步建模建议，'
            '不超过180字。按来源分组不保证实物独立。光谱条数不是样品数。'
            '若需复核先解决质量或分组问题。类别不足时不要建议分类。'
            '不要编造采集条件、类别名或数值，不预测准确率，不声称训练、选优或测试已完成。'
            'PCA方差与光谱角都不能证明分类效果。预处理应在训练折内拟合，不使用测试集选参数。'
            '仅返回纯文本，不输出链接、代码、表格或指令。')),
        dict(role='user', content=json.dumps(stats, ensure_ascii=False, allow_nan=False, separators=(',', ':')))]


def current_report(service, owner, action):
    pid = action['profile_id']
    report = service.summary(owner, pid)
    scope = service.report_scope(owner)
    record = scope.initial_training.get('record') or {}
    if (report.get('purpose') != 'training_profile' or not report.get('analysis')
            or report.get('revision') != action['revision'] or not record.get('active')
            or record.get('revision') != report['revision']
            or not service.matches_report(report, record)):
        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '报告与当前方案不一致。请重新分析训练集。')
    return scope, report


def comparison_preview(dialogue, owner, action):
    """Generate a reviewable, training-only Study. No settings are accepted from the client."""
    from spectrumagent.experiments.profile_analysis import analysis_guide

    scope, report = current_report(dialogue.data_profiles, owner, action)
    state = scope.initial_training
    record = state['record']
    doc = record['document']
    if (state['study'] or state['claimed'] or record['run_status'] != 'idle'
            or doc.get('resume_pending_revision') == record['revision']):
        raise ValueError('请先处理当前任务或待确认的方案。')
    guide = analysis_guide(report)
    if (not guide['analysis_folds'] or (doc.get('train') or {}).get('csv_group_kind')
            not in ('source', 'confirmed_sample', 'batch')):
        raise ValueError('请先处理 A 报告中的复核项，补充分组或修正数据后重新分析。')
    current = bool(doc.get('preprocessing'))
    if current != bool(report.get('preprocessing_comparison')):
        raise ValueError('预处理方案已变化，请重新分析训练集。')
    regression = report['analysis']['kind'] == 'regression'
    # Use the exact saved pipeline (including ddof, etc.) when already chosen.
    spec = dict(folds=guide['analysis_folds'], profiles=['raw'], center=False,
                normalizations=['none'] if current else ['none', 'snv'],
                include_current_preprocessing=current, model_kinds=['plsr' if regression else 'plsda'],
                components_min=1, components_max=min(3, report['feature_count']), grouping='auto')
    # Bind the plan to the reviewed split. Only the training groups determine folds
    # and the grid. The client cannot supply rows, metrics, model parameters or test IDs.
    if action.get('kind') == 'study_model_preview':
        spec.update(model_kinds=['plsr', 'rfr'] if regression else ['plsda', 'lda', 'rf'],
                    components_max=min(6, report['feature_count']), seed=42,
                    rf_n_estimators=[80], rf_max_depths=[8])
        guide.update(analysis_search=True)
    guide.update(analysis_groups=report['analysis']['group_count'],
                 analysis_train_rows=report.get('total_count', 0))
    return spec, guide, scope.verify_sources


def interpret(machine, owner, action):
    service = machine.tools.experiment_dialogue.data_profiles
    pid = action['profile_id']
    scope, report = current_report(service, owner, action)
    if report.get('ai_advice'):
        return report['ai_advice']
    if offline_reason(machine.llm):
        return '模型未连接或未启用外发。A 报告已保留，可先查看本地建模建议。'
    prompt = messages(report)
    require_safe_record(prompt)
    control = getattr(machine, 'control', None)
    if control:
        control.begin('model')
        control.model_seq += 1
    if control and callable(getattr(machine.llm, 'chat_cancellable', None)):
        result = machine.llm.chat_cancellable(prompt, [], control)
    else:
        result = machine.llm.chat(prompt, [])
    if control:
        control.check()
        control.check_goal()
    check_reply(result)
    text = (result.content or '').strip()
    if (result.tool_calls or result.finish_reason != 'stop' or not 1 <= len(text) <= 480
            or re.search(r'[<>`]|https?://|\]\(|[0-9]\s*[%％]|已完成训练|已训练完成', text, re.I)):
        return '没有收到可用的简短解读。请先参考报告中的本地建议，稍后可重试。'
    return service.save_advice(scope, pid, text)


def generate(machine, content, action):
    owner = machine.session_id
    row = machine.store.new_round(owner, content, [], 'running')
    try:
        yield 'progress', {'phase': 'model'}
        try:
            answer = interpret(machine, owner, action)
        except DataError as error:
            if error.code == 'EXPERIMENT_DRAFT_CONFLICT':
                answer = '报告与当前方案不一致。请重新分析训练集。'
            elif error.code == 'LLM_EGRESS_DISABLED':
                answer = '模型外发已关闭。A 报告和本地建议仍可查看。'
            elif error.code.startswith('LLM_'):
                answer = '模型暂时无法解读，请检查模型设置。A 报告和本地建议已保留。'
            else:
                answer = '无法核验当前报告或方案版本，请重新体检。'
        except OSError:
            answer = '解读未保存，请检查项目输出目录后重试。'
        # Mark which saved report the reply refers to, including an offline reply.
        step = machine.store.add_step(row, 'experiments.data_profile_presentation', {}, 'ok',
            dict(profile_id=action['profile_id'], analysis_revision=action['revision'], advice_only=True), 0)
        yield machine._step_event(step)
        machine.store.save_answer(row['id'], answer)
        machine.store.round_status(row['id'], 'done')
        yield 'done', {'content': answer, 'step_count': 1, 'task_result': 'observed'}
    except BaseException:
        machine.store.cancel_running(row['id'])
        raise
