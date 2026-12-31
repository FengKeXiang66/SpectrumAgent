"""Conversational collection with deterministic review and execution boundaries."""
from time import perf_counter_ns

from spectrumagent.data import DataError
from .execution import RequestCancelled
from .workflow_rules import receipt_outcome, task_phase, training_editable
from .llm import _json
from spectrumagent.experiments.conversation import CONFIRM, PATHS
from spectrumagent.experiments.inputs import split_check_text
from spectrumagent.experiments.archive import evaluation_label, prediction_goal, score_summary
from spectrumagent.experiments.schema import EVALUATION_UNITS


def number(value):
    return '未定义' if value is None else f'{value:.6f}'


def archive_summary(result):
    """Keep the chat reply short when the complete archive card is already visible."""
    from .study_lineage import training_method

    if result['status'] != 'succeeded':
        label = {'interrupted': '已中断', 'cancelled': '已取消', 'failed': '失败', 'running': '执行中'}.get(result['status'], '未完成')
        return '实验 ' + result['experiment_id'] + '：' + label + '。已完成产物保留，不自动续训或宣称完整结果。'
    has_test = 'test' in result['metrics']
    score = result['metrics']['test'] if has_test else result['metrics']['train']
    unit = EVALUATION_UNITS.get(score['evaluation_unit'], '观测')
    purpose = evaluation_label(result) if has_test else '训练集拟合（无留出测试集）'
    lines = [f"实验 {result['experiment_id'][:8]} 已持久归档。{training_method(result['config'])}"]
    if 'rmse' in score:
        lines.append(prediction_goal(result['config']))
        values = '，'.join(f'{label} {number(score[key])}' for key, label in
                          (('r2', 'R²'), ('rmse', 'RMSE'), ('mae', 'MAE')))
        lines.append(f"{purpose}（{score['n']} 个{unit}）{values}。")
    else:
        lines.append(f"{purpose}按{unit}计，准确率 {score['accuracy']:.2%}（{score['correct']}/{score['n']}），"
                     f"宏平均 F1 {score['macro_f1']:.4f}。")
        names = {item['label']: item['name'] for item in score['per_class']}
        labels = score['confusion_labels']
        errors = [(count, names[actual], names[predicted]) for actual, row in zip(labels, score['confusion'])
                  for predicted, count in zip(labels, row) if actual != predicted and count]
        if errors:
            errors.sort(key=lambda item: item[0], reverse=True)
            lines.append('主要误判（真值 → 预测）为' + '、'.join(
                f'{actual} → {predicted}（{count} 个）' for count, actual, predicted in errors[:2]) + '。')
    checks = result.get('split_checks') or {}
    if saved := result['config'].get('workspace_evidence'):
        lines.append(saved['audit']['summary'])
    if not has_test:
        lines.append('本次仅训练拟合定型，无留出测试集成绩；归档模型可直接用于推理。')
    elif score['purpose'] == 'development_regression':
        lines.append('本次仅用于开发复现，不能据此评估独立泛化能力。')
    elif checks.get('physical_sample_independence', 'unknown') == 'unknown':
        lines.append('实物独立性未知。')
    if checks.get('conflicts') or checks.get('duplicate_test_spectra'):
        lines.append('划分核验发现重叠，请先查看报告中的核验详情。')
    return '\n\n'.join(lines)


def regression_answer(result):
    has_test = 'test' in result['metrics']
    lines = [('训练与测试已完成。' if has_test else '仅训练拟合已完成（无留出测试集）。') + '实验编号：' + result['experiment_id']]
    lines.append(prediction_goal(result['config']))
    for role, name in (('train', '训练集拟合'), ('test', evaluation_label(result) if has_test else '')):
        if role not in result['metrics']:
            continue
        metrics = result['metrics'][role]
        lines.append(name+' · '+ '，'.join(k+' '+number(metrics[k]) for k in ('r2','rmse','mae','bias','rpd')))
    score = result['metrics']['test'] if has_test else result['metrics']['train']
    lines.append(split_check_text(result.get('split_checks'), show_conflicts=False))
    lines.append('评价单位：' + score['evaluation_unit'] + '；测试用途：' + (score['purpose'] if has_test else 'none（无留出测试集）') + '。')
    if has_test and score['purpose'] == 'development_regression':
        lines.append('本次测试用于既有数据的开发复现核验，不能当作新的独立泛化成绩。')
    lines.append('已保存回归模型、散点图、残差图、整体均值曲线和 HTML 报告。')
    lines.append('实验与模型已持久归档，重启后可查询；模型编号：' + result.get('model_id', result['experiment_id']) + '（实验阶段）。')
    lines.append('下一步可查询报告、讨论新实验，或点击“使用此模型推理”并提供推理数据文件或目录。')
    return '\n'.join(lines)


def comparison_answer(summary):
    lines = ['历史实验指标对比（直接读取归档）：']
    for prefix in ('first', 'second'):
        if prefix+'_test_rmse' in summary:
            lines.append(summary[prefix]+f" 测试 R² {summary[prefix+'_test_r2']}，RMSE {summary[prefix+'_test_rmse']}")
            continue
        if prefix+'_test_accuracy' in summary:
            lines.append(summary[prefix] + f"：训练准确率 {summary[prefix+'_train_accuracy']:.2%}，测试准确率 {summary[prefix+'_test_accuracy']:.2%}，测试宏平均F1 {summary[prefix+'_test_macro_f1']:.6f}；"
                         + summary[prefix+'_test_evaluation_unit'] + '，' + summary[prefix+'_test_purpose'])
        elif prefix+'_train_rmse' in summary:
            lines.append(summary[prefix]+f" 训练拟合 R² {summary[prefix+'_train_r2']}，RMSE {summary[prefix+'_train_rmse']}（无留出测试集）")
        else:
            lines.append(summary[prefix] + f"：训练拟合准确率 {summary[prefix+'_train_accuracy']:.2%}，宏平均F1 {summary[prefix+'_train_macro_f1']:.6f}（无留出测试集）")
    lines.append('输入与评价口径一致。' if summary['comparable'] else '输入或评价口径不同，仅并列展示，不能据此直接判断优劣。')
    lines.append(summary['note'])
    return '\n'.join(lines)


def image_error_answer(service, result, role):
    """Local text only. No filenames, label text or member lists in the model view."""
    from collections import Counter, defaultdict
    from spectrumagent.experiments.image_errors import image_errors, supported_roles

    config = result['config']
    role = role or ('test' if config.get('test') else 'train')
    if not config.get(role):
        return '这份归档没有留出测试集，可查看训练集拟合的逐图统计。'
    if role not in supported_roles(config):
        score = result['metrics'].get(role)
        if score and 'confusion' in score:
            return _classification_answer(result, role) + '\n这份归档仅支持按类别核对，不能定位到单张原图。'
        return '逐图错分统计仅适用于原图与标注区域的分类实验。这份结果不支持逐图统计。'
    data = image_errors(service, result, role)
    if config[role].get('kind') == 'managed_v1':
        text = _classification_answer(result, role, brief=True)
        worst = next((row for row in data['rows'] if row['wrong']), None)
        if worst:
            from spectrumagent.api.registry import safe_name
            image = safe_name(worst['name']).replace('`', '｀')
            classes = config['classes']
            destinations = '、'.join(f"{classes[str(item['label'])]} {item['count']} 条"
                                    for item in worst['destinations'][:5])
            extra = '，其余见逐图明细' if len(worst['destinations']) > 5 else ''
            text += (f"\n按原图和类别统计，`{image}`（第 {worst['index']} 个输入）的"
                     f"{classes[str(worst['label'])]}错分最多，{worst['n']} 条中错分 {worst['wrong']} 条。"
                     f"被判为{destinations}{extra}。可在实验结果中点「查看全部原图」核对。")
        return text
    unit = EVALUATION_UNITS.get(data['evaluation_unit'], '观测')
    title = '训练集拟合' if role == 'train' else evaluation_label(result)
    lines = [f"实验 {result['experiment_id'][:8]} · {title} · 按{unit}统计。"
             f"共 {data['n']} 条，判对 {data['correct']} 条，错分 {data['n'] - data['correct']} 条。"]
    groups = defaultdict(list)
    predicted = Counter()
    for row in data['rows']:
        groups[row['label']].append(row)
        predicted[row['label']] += row['correct']
        for item in row['destinations']:
            predicted[item['label']] += item['count']

    def name(label):
        text = str(config['classes'][str(label)])
        return ' '.join(text.split()).replace('|', '｜').replace('`', '｀')

    for label, rows in sorted(groups.items(), key=lambda pair: -sum(r['wrong'] for r in pair[1]))[:10]:
        total = sum(row['n'] for row in rows)
        correct = sum(row['correct'] for row in rows)
        note = '没有任何观测被预测为该类，精确率未定义。' if not predicted[label] else ''
        lines.append(f"**{name(label)}** · 判对 {correct}/{total}，召回率 {correct/total:.2%}，错分 {total-correct} 条。{note}")
        if correct == total:
            continue
        details = ['| 原图 | 判对 / 真值 | 召回率 | 错分数 | 错分去向 |', '|---|---:|---:|---:|---|']
        for row in rows[:5]:
            image = f"#{row['number']}" if row['number'] is not None else f"第 {row['index']} 个输入"
            wrong = '、'.join(f"{name(d['label'])} {d['count']}" for d in row['destinations']) or '—'
            details.append(f"| {image} | {row['correct']}/{row['n']} | {row['correct']/row['n']:.2%} | {row['wrong']} | {wrong} |")
        lines.append('\n'.join(details))
    if len(groups) > 10 or any(len(rows) > 5 for rows in groups.values()):
        lines.append('按错分数降序列出前 10 类、每类前 5 张图。完整明细见实验结果的「查看全部原图」。')
    return '\n\n'.join(lines)


def explain_result(dialogue, session, content, *, experiment_id=None, inference_only=False, public=None):
    focus = ('experiment', experiment_id, None) if experiment_id else dialogue.focus(session)
    if not focus or (inference_only and focus[0] != 'inference'):
        draft = dialogue.inference.read(session)
        if draft and draft['run_id']:
            focus = ('inference', draft['document']['model_id'], draft['run_id'])
        elif inference_only:
            return '当前会话没有可定位的推理记录，请先打开要分析的推理结果。'
    if focus and focus[0] == 'inference':
        _, model, run = focus
        state = dialogue.inference.service.status(model, run, owner=session)
        if state['status'] != 'succeeded':
            return '当前推理尚无已完成的结果。请在任务卡查看状态。'
        result = dialogue.inference.service.result(model, run)
        source = ''
        if inference_only:
            from .study_lineage import inference_origin
            source = '推理来源：' + _json(inference_origin(dialogue, session, model, run, public=public)) + '\n'
        if result.get('task_type') == 'regression':
            from spectrumagent.experiments.report import regression_text
            evaluation = regression_text(result['metrics']) if result.get('metrics') else ''
            return source + prediction_goal(result) + '。' + result['note'] + '。预测分布：' + str(result['distribution']) + evaluation
        files = result['files']
        total, classified = sum(row['total'] for row in files), sum(row['classified'] for row in files)
        if public is not None:
            public.update(total=total, classified=classified, has_truth=bool(result.get('metrics')),
                          distribution=[sum(row['counts'].get(label, 0) for row in files)
                                        for label in result['classes']],
                          exclusions={key:sum(row.get('exclusion_counts', {}).get(key, 0) for row in files)
                                      for key in ('brightness','side_edges','quality_or_neighborhood','image_boundary')})
        evaluation = (score_summary(result) if result.get('metrics') else '当前关联的是无真值推理，判断错分需要真值。')
        lines = [source + evaluation + f' 已分类 {classified}/{total}。']
        if total:
            lines.append(f'覆盖率 {classified / total:.2%}，不代表准确率。')
        if classified:
            lines.append('已分类预测分布：' + '、'.join(
                f"{name} {sum(row['counts'].get(label, 0) for row in files)}/{classified}"
                for label,name in result['classes'].items()))
        else:
            lines.append('没有已分类观测，无法计算类别占比。')
        reasons = {'brightness':'亮度', 'side_edges':'侧边', 'quality_or_neighborhood':'质量或邻域', 'image_boundary':'图像边界'}
        if any(row.get('exclusion_counts') for row in files):
            lines.append('未分类原因：' + '、'.join(f"{name} {sum(row.get('exclusion_counts', {}).get(key, 0) for row in files)}"
                                                   for key,name in reasons.items()) + f'（共 {total-classified}）')
        if result.get('training_unit_note'):
            lines.append(result['training_unit_note'])
        return '\n'.join(lines)

    result = dialogue.service.get(focus[1]) if focus else dialogue.result(session)
    if not result or result['status'] != 'succeeded':
        return '请先选择一项已完成的训练测试实验，或查询已完成的推理结果。'
    has_test = 'test' in result['metrics']
    score = result['metrics']['test'] if has_test else result['metrics']['train']
    if 'rmse' in score:
        return regression_answer(result)+' 残差为预测减实测，正偏差表示整体高估。'
    return _classification_answer(result, 'test' if has_test else 'train')


def _classification_answer(result, role, *, brief=False):
    score = result['metrics'][role]
    labels, matrix = score['confusion_labels'], score['confusion']
    names = {item['label']:item['name'] for item in score['per_class']}
    unit = EVALUATION_UNITS.get(score['evaluation_unit'], score['evaluation_unit'])
    title = '已归档' + evaluation_label(result) + '结果' if role == 'test' else '已归档训练拟合结果'
    if 'test' not in result['metrics']:
        title += '（无留出测试集）'
    lines = [f"{title} {result['experiment_id'][:8]}。按{unit}计，共 {score['n']}，预测正确 {score['correct']}。"
             f"准确率 {score['accuracy']:.2%}，宏平均 F1 {score['macro_f1']:.4f}。"]
    if role == 'test' and score.get('purpose') == 'development_regression':
        lines.append('本次留出用于复核已有数据，不能代表新实物的识别效果。')
    recalls = [(row[i] / sum(row), i) for i, row in enumerate(matrix) if sum(row)]
    if len(labels) > 1 and recalls and min(recalls)[0] < 1:
        low, i = min(recalls)
        j = max((j for j in range(len(labels)) if j != i), key=matrix[i].__getitem__)
        lines.append(f"建议先核对{names[labels[i]]}，召回率 {low:.2%}（{matrix[i][i]}/{sum(matrix[i])}），"
                     f"共错分 {sum(matrix[i])-matrix[i][i]} 条，其中 {matrix[i][j]} 条被判为{names[labels[j]]}。"
                     "先检查标签和同类样本的来源差异。")
    if brief:
        if role == 'test' and (result.get('split_checks') or {}).get('physical_sample_independence') == 'unknown':
            lines.append('实物独立性尚未确认。用于新批次前，请用未参与建模的新批次复测。')
        return '\n'.join(lines)
    lines.append(split_check_text(result.get('split_checks'), show_conflicts=False))
    for index in range(len(labels)):
        actual, correct = matrix[index], matrix[index][index]
        predicted = [row[index] for row in matrix]
        name = names[labels[index]]
        wrong = '、'.join(f'{names[label]} {actual[i]}' for i,label in enumerate(labels) if i != index and actual[i])
        false_positives = '、'.join(f'{names[label]} {predicted[i]}' for i,label in enumerate(labels) if i != index and predicted[i])
        lines.append(f'{name} 混淆矩阵摘要。真值 {sum(actual)} 条，判对 {correct} 条' +
                     (f'，错分到 {wrong}' if wrong else '') + f'。预测为 {name} 共 {sum(predicted)} 条' +
                     (f'，其中其他真值为 {false_positives}' if false_positives else '') + '。')
    return '\n'.join(lines)



def generate(machine, content, *, pairing=False, group_split=False, study=False, explain=False,
             confirmation=None, pairing_intake_action=None, paired_training=None, wavelength_action=False,
             ui_action=None, view_training=False):
    from .state import State
    dialogue, store, session = machine.tools.experiment_dialogue, machine.store, machine.session_id
    row = None
    facts = ''
    prior_study_confirmation = None
    kind = ui_action['kind'] if ui_action else None
    if kind == 'wavelength_adopt':
        wavelength_action = True
    elif kind == 'pairing_action':
        pairing_intake_action = {'approve': 'accept', 'edit': 'edit'}[ui_action['action']]
    elif kind and kind.startswith('study_'):
        study = True
    elif kind == 'experiment_explain':
        explain = True
    elif kind == 'split_action':
        group_split = True
    elif kind == 'center_action':
        pairing = True
    control = getattr(machine, 'control', None)
    check = control.check if control else None

    def finish(answer, *, clarify=False, outcome='needs_input'):
        store.save_answer(row['id'], answer)
        store.round_status(row['id'], 'done')
        yield 'clarify' if clarify else 'done', {'question' if clarify else 'content': answer,
                'task_result': outcome, 'step_count': len(store.steps(session, row['id'])),
                'request_status': 'finished', 'reply_status': 'needs_input' if clarify else 'replied'}

    def retain_study():
        from .draft_actions import retained_study
        summary, note = retained_study(dialogue, session, prior_study_confirmation)
        if summary:
            step = store.add_step(row, 'experiments.study_preview_retained', {}, 'ok', summary, 0)
            yield machine._step_event(step)
        return note

    def study_clarification(message):
        retained = yield from retain_study()
        yield from finish(dialogue.redact(session, message) + retained, clarify=True)

    def present(summary=None, *, view=None, title=None):
        from .draft_actions import training_review
        card, answer = training_review(dialogue, session, row['turn_id'], summary or {}, check=check,
                                       redact=lambda value: dialogue.redact(session, value), note=facts,
                                       view=view, title=title, split_edit=kind in ("workspace_split_apply", "spatial_apply"))
        yield machine._step_event(store.add_step(row, 'experiments.draft_presentation', {}, 'ok', card, 0))
        yield from finish(answer, clarify=True)

    def confirm_training():
        yield 'progress', {'phase': 'tool', 'tool': 'experiments.run'}
        if getattr(machine, 'control', None) is not None:
            machine.control.begin('tool')
        started = perf_counter_ns()
        try:
            if kind == 'experiment_confirm':
                result = dialogue.tasks.submit_action(session, row['turn_id'], confirmation=confirmation,
                                                      revision=ui_action.get('revision'),
                                                      review_token=ui_action.get('review_token'))
            else:
                result = dialogue.tasks.submit(session, content, row['turn_id'], confirmation=confirmation)
        except Exception as error:
            if isinstance(error, DataError) and error.code == 'CONFIRMATION_AMBIGUOUS':
                yield from finish(error.payload.detail, clarify=True)
                return
            summary = {'error': error.code if isinstance(error, DataError) else 'EXPERIMENT_FAILED'}
            step = store.add_step(row, 'experiments.run', {}, 'error', summary, (perf_counter_ns() - started) // 1_000_000)
            yield machine._step_event(step)
            raise
        summary = {'experiment_task_id': result['task_id'], 'status': result['status']}
        # Controller execution is audited without inventing a native model call ID.
        step = store.add_step(row, 'experiments.run', {}, 'ok', summary, (perf_counter_ns() - started) // 1_000_000)
        yield machine._step_event(step)
        if result.get('existing_task'):
            status = task_phase(result['status'], result.get('cancel_requested'))
            outcome = receipt_outcome(status)
            yield from finish(f'本方案已有训练任务，状态为 {status}。请查看原任务卡，未重复提交。', outcome=outcome)
            return
        yield from finish('实验任务已受理，最新进度和结果见任务卡。可说“停止这次训练”。停止回复不会取消训练。', outcome='working')

    try:
        from spectrumagent.experiments.wavelength_proposal import ADOPT as ADOPT_GRID, CROP
        if kind == 'workspace_repreview':
            from spectrumagent.experiments import image_preview
            row = store.new_round(session, content, [], 'running')
            args = {k: v for k, v in ui_action.items() if k not in ('kind', 'preview_id')}
            card = image_preview.preview(dialogue, session, parent=ui_action['preview_id'], check=check, **args)
            if 'split_details_json' in card:
                yield machine._step_event(store.add_step(row, image_preview.TOOL, {}, 'ok', card, 0))
            yield from finish(card.get('issue') or '仅预览，尚未修改草稿。' + card['independence'], clarify=True)
            return
        if kind in ('workspace_split_apply', 'workspace_split_discard'):
            from backend.database import connect_database
            from spectrumagent.experiments import image_preview
            row = store.new_round(session, content, [], 'running')
            preview_id = ui_action['preview_id']
            if kind == 'workspace_split_discard':
                with connect_database(dialogue.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    image_preview.check_discard(dialogue, db, session, preview_id=preview_id)
                    step = store.add_step_in(db, row, image_preview.CLOSED, {}, 'ok',
                                             {'split_applied': False}, 0, None)
                updated = None
            else:
                updated = image_preview.apply(dialogue, session, preview_id, check)
                step = store.add_step(row, image_preview.CLOSED, {}, 'ok', {'split_applied': True}, 0)
            yield machine._step_event(step)
            if updated:
                try:
                    yield from present(updated)
                except (DataError, OSError, ValueError, KeyError):
                    # The transaction committed. Read the business state, never replay the command.
                    saved = dialogue._read(session)
                    if not saved or saved['revision'] != updated['revision']:
                        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '草稿已保存，当前版本又有变化，请查看最新方案。')
                    yield from finish(f"草稿已保存为修订 {saved['revision']}，审阅卡读取失败。请重新查看训练方案，无需重复应用。", clarify=True)
            else:
                yield from finish('已放弃工作台预览，训练草稿未修改。', outcome='succeeded')
            return
        if kind in ('spatial_apply', 'spatial_move'):
            from spectrumagent.experiments import spatial_split, workspace_training
            row = store.new_round(session, content, [], 'running')
            if kind == 'spatial_move':
                patch = {k:v for k,v in ui_action.items() if k in ('position','image_number') and v is not None}
                card = spatial_split.preview(dialogue, session, patch, preview_id=ui_action['preview_id'])
                yield machine._step_event(store.add_step(row, 'experiments.workspace_split', {}, 'ok', card, 0))
                yield from finish(spatial_split.answer(card), clarify=True)
            else:
                workspace_training.split(dialogue, session, spatial_id=ui_action['preview_id'])
                yield from present({'draft_changed': True})
            return
        if kind == 'apply_explicit_bands':
            from .ui_actions import ApplyExplicitBandsAction
            row = store.new_round(session, content, [], 'running')
            action = ApplyExplicitBandsAction.model_validate(ui_action)
            updated = dialogue.apply_explicit_bands(session, action.wavelengths_nm, tolerance_nm=action.tolerance_nm,
                                                    source_experiment_id=action.source_experiment_id, check=check)
            if updated is None:
                from spectrumagent.data.validation import BAND_REUSE_ERRORS
                yield from finish(BAND_REUSE_ERRORS['BAND_REUSE_DRAFT_REQUIRED'], clarify=True)
            else:
                yield from present(updated)
            return
        if kind == 'csv_start_training':
            from spectrumagent.experiments.csv_training import prepare_from_csv
            row = store.new_round(session, content, [], 'running')
            yield 'progress', {'phase': 'tool', 'tool': 'experiments.csv_start_training'}
            if ui_action.get('revision') is not None:
                from spectrumagent.experiments.csv_training import split_csv
                split_csv(dialogue, dialogue.service.paths, session, test_table_id=ui_action['test_table_id'],
                          expected_source=(ui_action['revision'], ui_action['table_id']))
            else:
                try:
                    prepare_from_csv(dialogue, dialogue.service.paths, session, ui_action['table_id'],
                                     test_table_id=ui_action.get('test_table_id'), preset=ui_action.get('preset'))
                except DataError as error:
                    if error.code != 'SAMPLE_STAGE_INVALID':
                        raise
                    yield from finish('尚未创建训练方案。请先核对这张光谱表的物理量、缩放和预处理记录。'
                                      '如果数值来源不明，请先回到原图核查，避免重复缩放。', clarify=True)
                    return
            yield from present({'draft_changed': True})
            return
        if kind == 'experiment_confirm':
            row = store.new_round(session, content, [], 'running')
            yield from confirm_training()
            return
        if wavelength_action:
            row = store.new_round(session, content, [], 'running')
            try:
                if kind == 'wavelength_adopt':
                    dialogue.apply_wavelength(session, ui_action['revision'], check=check)
                elif match := ADOPT_GRID.fullmatch(content.strip()):
                    dialogue.apply_wavelength(session, int(match[1]) if match[1] else None)
                elif match := CROP.fullmatch(content.strip()):
                    updated = dialogue.apply_wavelength(session, bounds=tuple(map(float, match.groups())), check=check)
                    facts = updated.get('unapplied_notes', '')
                yield from present()
            except (OSError, ValueError, DataError) as error:
                detail = error.payload.detail if isinstance(error, DataError) else str(error)
                yield from finish(dialogue.redact(session,detail), clarify=True)
            return
        if paired_training:
            row = store.new_round(session,content,[],'running')
            try:
                yield 'progress', {'phase':'tool','tool':'experiments.paired_training'}
                dialogue.prepare_paired_baseline(session, check)
                yield from present()
            except (OSError, ValueError, KeyError, TypeError, DataError) as error:
                detail = error.payload.detail if isinstance(error,DataError) else str(error)
                yield from finish('配对转训练方案未完成。'+dialogue.redact(session,detail),clarify=True)
            return
        if pairing_intake_action:
            from spectrumagent.experiments.pairing_intake import respond
            row = store.new_round(session, content, [], 'running')
            answer, result = respond(dialogue,store,session,content,pairing_intake_action,from_card=bool(ui_action))
            scanned = isinstance(result, dict)
            if result:
                operation = 'pairing_preview' if scanned else 'pairing_review'
                summary = result if scanned else {'pairing_ready': True}
                step = store.add_step(row,'experiments.'+operation,{},'ok',summary,0)
                yield machine._step_event(step)
            yield from finish(answer,clarify=not scanned and pairing_intake_action!='cancel',
                              outcome='succeeded' if scanned or pairing_intake_action=='cancel' else 'needs_input')
            return
        if study:
            from spectrumagent.experiments.study import UPPER_BOUND_HINT, CONFIRM as STUDY_CONFIRM
            row = store.new_round(session,content,[],'running')
            text = content.strip()
            manager = dialogue.study
            prior_study_confirmation = dialogue.confirmation(session, 'study')
            try:
                if kind == 'study_cancel':
                    if not manager.cancel_preview(session, expected_id=ui_action.get('study_preview_id')):
                        yield from finish('当前没有待确认的寻优预览。')
                        return
                    yield machine._step_event(store.add_step(row, 'experiments.study_preview_cancelled', {}, 'ok', {}, 0))
                    record = dialogue._read(session)
                    if record and record['active'] and record['run_status'] == 'idle' and record['document']:
                        facts = '已取消待确认的寻优方案。以下为当前训练方案。'
                        yield from present()
                    else:
                        yield from finish('已取消待确认的寻优方案。', outcome='cancelled')
                    return
                if kind == 'study_confirm':
                    state = manager.submit_action(session, row['turn_id'], ui_action['study_preview_id'],
                                                  confirmation=confirmation)
                elif not ui_action and (STUDY_CONFIRM.fullmatch(text) or CONFIRM.fullmatch(text)):
                    state = manager.submit(session, row['turn_id'], text, confirmation=confirmation)
                elif ui_action:
                    verify = guide = None
                    if kind in ('study_profile_preview', 'study_model_preview'):
                        from .profile_advice import comparison_preview
                        yield 'progress', {'phase':'tool', 'tool':'experiments.study_prepare'}
                        spec, guide, verify = comparison_preview(dialogue, session, ui_action)
                    elif kind == 'study_auto_start':
                        record = dialogue._read(session)
                        if not training_editable(record) or record['revision'] != ui_action['revision']:
                            yield from study_clarification('草稿已更新，请查看当前实验方案再发起寻优。')
                            return
                        spec = {'folds': ui_action['folds']}
                    elif kind == 'study_from_archive':
                        spec = {'archive_id': ui_action['experiment_id']}
                    else:
                        current = manager.draft_summary(session)
                        if ui_action.get('study_preview_id') and (not current or current['study_preview_id'] != ui_action['study_preview_id']):
                            yield from study_clarification('寻优方案已更新，请使用最新卡片。')
                            return
                        spec = {'edit': True, 'evaluation_target': ui_action['evaluation_target']}
                    reply, card = manager.prepare_structured(session, row['turn_id'], spec, structured=True,
                        expected_preview=ui_action.get('study_preview_id'), expected_revision=ui_action.get('revision'),
                        verify=verify)
                    if guide:
                        card.update(guide, analysis_profile_id=ui_action['profile_id'])
                    step = store.add_step(row,'experiments.study_preview',{},'ok',card,0)
                    yield machine._step_event(step)
                    yield from finish(reply,clarify=True)
                    return
                else:
                    raise DataError('INVALID_REQUEST', '请明确确认寻优方案。')
                summary = {'study_id': state['study_id']}
                step = store.add_step(row,'experiments.study',{},'ok',summary,0)
                yield machine._step_event(step)
                reply = '寻优任务状态见任务卡。'
                if state['status']=='succeeded':
                    result = manager.result(session,state['study_id'])
                    unit = '实物 pooled OOF ' if result.get('evaluation_target')=='sample' else ''
                    reply = (f'寻优已完成。{unit}最高分候选 {result["best"]}。'
                             if result['best'] is not None else '本次所有候选的实物指标均无定义，没有可采用方案；请查看各折排除原因。')
                    if result.get('component_upper_reached'):
                        reply += '\n' + UPPER_BOUND_HINT
                current = dialogue._read(session) or {}
                if ((current.get('document') or {}).get('train') or {}).get('kind') == 'managed_v1':
                    reply += '\n完成后可采用候选方案。正式训练需另行确认。'
                else:
                    reply += '\n原训练方案已停用。寻优结束后可回复“恢复原训练方案”，或采用有效候选。核对方案后仍需单独确认训练。'
                yield from finish(reply, outcome=receipt_outcome(state['status']))
            except (ValueError,OSError,KeyError,TypeError,DataError) as error:
                if isinstance(error, DataError) and error.code == 'PLAN_STEP_BOUNDARY':
                    raise
                message = error.payload.detail if isinstance(error,DataError) else str(error)
                yield from study_clarification('寻优 · ' + message)
            return
        if explain:
            row = store.new_round(session, content, [], 'running')
            yield from finish(explain_result(dialogue, session, content, experiment_id=ui_action['experiment_id']), outcome='succeeded')
            return
        if group_split:
            from spectrumagent.experiments.group_split import BASELINE, answer, current_split_id
            row = store.new_round(session, content, [], 'running')
            yield 'progress', {'phase': 'tool', 'tool': 'experiments.group_split'}
            start_split = perf_counter_ns()
            baseline = BASELINE.fullmatch(content.strip(' 。！!')) if not ui_action else None
            try:
                if baseline or ui_action and ui_action['action'] == 'baseline':
                    dialogue.prepare_split_baseline(session, baseline[1] if baseline else None,
                                                    saved_id=ui_action.get('split_id') if ui_action else None)
                    view = dialogue.presented(session, row['turn_id'], check=check)
                    step = store.add_step(row, 'experiments.group_split', {}, 'ok',
                                          {'split_baseline_ready':view['can_run'], 'draft_revision':view['revision']}, (perf_counter_ns()-start_split)//1_000_000)
                    yield machine._step_event(step)
                    yield from present(view=view, title='当前基线训练方案：\n')
                    return
                reply, status = answer(dialogue,session,content,PATHS, action=ui_action['action'] if ui_action else None,
                                       split_id=ui_action.get('split_id') if ui_action else None)
            except (ValueError,OSError,KeyError,TypeError,DataError) as error:
                reply = error.payload.detail if isinstance(error,DataError) else str(error)
                yield from finish('数据划分 · '+reply, clarify=True)
                return
            if status in {'ready', 'saved'}:
                step = store.add_step(row,'experiments.group_split',{},'ok',{'split_' + status:True, 'split_id':current_split_id(dialogue, session)},
                                      (perf_counter_ns()-start_split)//1_000_000)
                yield machine._step_event(step)
            yield from finish('数据划分 · '+reply, clarify=status == 'needs_input',
                              outcome='needs_input' if status == 'needs_input' else 'succeeded')
            return
        if pairing:
            from pathlib import Path
            from spectrumagent.experiments import pairing as pairs
            row = store.new_round(session, content, [], 'running')
            if not ui_action and content.strip(' 。！!') == pairs.PREPARE_REPLAY:
                dialogue.prepare_replay(session)
                yield from present()
                return
            if not ui_action and (page := pairs.PAGE.fullmatch(content.strip())):
                report = dialogue.pairing_report(session)
                yield from finish(pairs.details(report, page[1], int(page[2] or 1)) if report else '当前会话还没有配对预览。')
                return
            match = None if ui_action else pairs.REPLAY.match(content)
            verify = bool(ui_action or match)
            operation = 'experiments.center_replay' if verify else 'experiments.pairing_preview'
            yield 'progress', {'phase': 'tool', 'tool': operation}
            started = perf_counter_ns()
            if verify:
                tail = content[match.end():].strip(' ，,：:；;。！!\n\t') if match else ''
                location = PATHS.fullmatch(tail) if tail else None
                if tail and not location:
                    yield from finish('请核对发布目录。', clarify=True)
                    return
                release = Path(location['quoted'] or location['bare']) if location else None
                preview = ui_action['preview_id'] if ui_action else dialogue.pairing_preview_id(session)
                summary = dialogue.verify_centers(session, preview, check or (lambda: None), release)
                answer = summary.pop('answer')
            else:
                try:
                    report = dialogue.preview_pairs(session, pairs.directories(content, PATHS))
                except (OSError, ValueError) as error:
                    yield from finish('未生成新的配对预览。' + str(error), clarify=True)
                    return
                summary = pairs.preview_summary(report)
                answer = pairs.overview(report, legacy=True)
            step = store.add_step(row, operation, {}, 'ok', summary, (perf_counter_ns() - started) // 1_000_000)
            yield machine._step_event(step)
            yield from finish(answer, outcome='succeeded')
            return
        row = store.new_round(session, content, [], 'running')
        if view_training:
            yield from present(view=dialogue.view(session, include_changes=False))
            return
        if kind == 'experiment_cancel':
            if dialogue.cancel(session, expected_revision=ui_action.get('revision')):
                yield machine._step_event(store.add_step(row, 'experiments.draft_cancelled', {}, 'ok', {}, 0))
                yield from finish('已关闭当前未提交的训练方案草稿（历史归档保留）。', outcome='cancelled')
            else:
                yield from finish('当前没有可关闭的未提交训练方案草稿。')
            return
        if CONFIRM.fullmatch(content.strip()):
            yield from confirm_training()
            return
        raise DataError('INVALID_REQUEST', '无法识别该实验快捷操作。')
    except (GeneratorExit, RequestCancelled):
        if row is not None:
            store.cancel_running(row['id'])
        raise
    except Exception as error:
        code = error.code if isinstance(error, DataError) else 'EXPERIMENT_DIALOGUE_FAILED'
        detail = dialogue.redact(session, error.payload.detail) if isinstance(error, DataError) else '实验对话处理失败，请核对草稿后继续。'
        retained = (yield from retain_study()) if row is not None else ''
        if row is not None:
            store.cancel_running(row['id'])
        detail = detail.rstrip('。，,；;、. ')
        stop = '' if detail.endswith(('！', '？', '!', '?')) else '。'
        yield 'error', {'code': code, 'detail': detail + stop + '已保存的草稿和结果保留。' + retained,
                        'task_result': 'needs_input' if code in {'EXPERIMENT_BUSY', 'EXPERIMENT_CONFIRMATION_REQUIRED', 'EXPERIMENT_DRAFT_CONFLICT',
                                                               'EXPERIMENT_INPUT_CHANGED', 'TOOL_ARGS_INVALID', 'INVALID_SPLIT'} else 'failed'}
    finally:
        machine.state = State.IDLE
