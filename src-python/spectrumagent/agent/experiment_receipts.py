"""Presentation only. The loop records each display step before requesting the next."""
import json
from collections.abc import Iterator
from dataclasses import dataclass

from spectrumagent.data import DataError
from .draft_actions import profile_card, retained_study, training_receipt
from .llm import _json


def partition_facts(document):
    """The grouping key and the origin of the test rows are independent facts."""
    from spectrumagent.experiments.csv_training import GROUP_NAMES
    csv = document['csv_selection']
    kind = csv.get('group_kind')
    rows = csv.get('split_counts') or {}
    external = bool(csv.get('test_table_id'))
    method = 'external_table' if external else 'same_table' if rows.get('test') else 'train_only'
    facts = dict(external_test=external, group_kind=kind, split_basis=GROUP_NAMES.get(kind),
                 train_rows=rows.get('train'), test_rows=rows.get('test'),
                 split_method=csv.get('split_method', method))
    for side, count in csv.get('split_group_counts', {}).items():
        facts[side + '_groups'] = count
    if external:
        facts['evaluation_scope'] = '另一张表，未重划训练行。分组编号或表不同本身不能证明实物独立。'
    elif rows.get('test') and kind == 'row':
        from .experiment_context import ROW_HOLDOUT
        facts['evaluation_scope'] = ROW_HOLDOUT
    return facts


def saved_configuration(record, previous=None):
    """Project saved parameters without source paths, review tickets or member lists."""
    doc = record.get('document') or {}
    split = (doc.get('csv_selection') or {}).get('split_counts')
    if not split:
        split = {}
        for side in ('train', 'test'):
            spec = doc.get(side) or {}
            split[side] = len(spec['members']) if spec.get('members') else bool(spec)
    result = dict(revision=record.get('revision', 0), preprocessing=_json(doc.get('preprocessing', [])),
                  model=_json(doc.get('model', {})), comparison=_json(doc.get('comparison')),
                  split_counts=_json(split), test_usage=doc.get('test_usage'))
    from . import model_views as views
    for key, value in (('extraction', doc.get('train')), ('axis', doc.get('axis')),
                       ('excluded_ranges_nm', doc.get('excluded_ranges_nm', []))):
        if (public := views.configuration[key](value)) is not None:
            result[key] = public
    if selection := doc.get('csv_selection'):
        result.update(partition_facts(doc))
        for key in ('table_id', 'test_table_id'):
            if selection.get(key):
                result[key] = selection[key]
    if previous is not None:
        fields = ('name', 'csv_selection', 'train', 'test', 'axis', 'excluded_ranges_nm', 'preprocessing', 'model',
                  'comparison', 'additional_metrics', 'test_usage', 'sample_evaluation')
        result['changed_fields'] = _json([k for k in fields if previous.get(k) != doc.get(k)])
    return result


@dataclass(frozen=True)
class DisplayStep:
    tool: str
    summary: dict


@dataclass(frozen=True)
class Reply:
    text: str
    clarify: bool


def observation_reply(name, result):
    """Terminal read receipts carry only facts, never invoke a card presenter."""
    from .observations import ANNOTATION, SUMMARY, INFERENCE
    if name == 'workspace.current':
        total, saved = result['sample_count'], result['annotated_count']
        return (f'当前项目共 {total} 张，已保存标注 {saved} 张，待保存或需重新核对 {total-saved} 张。'
                f'当前有效配方结果 {result["current_recipe_result_count"]} 张。', 'succeeded', 'observed')
    if name == 'experiments.draft_get' or name == INFERENCE and not result.get('query') and not result.get('local_answer'):
        from .training_handoff import draft_answer
        if result.get('outcome')=='needs_input':
            return draft_answer(name,result), 'needs_input', 'needs_input'
        return draft_answer(name, result), 'succeeded', 'observed'
    if name == ANNOTATION or 'local_answer' in result and (result.get('topic') == 'task' or name == INFERENCE):
        conclusion = result.get('conclusion', 'needs_input')
        outcome = 'needs_input' if conclusion in ('needs_input', 'preview', 'unavailable', 'absent', 'ambiguous', 'changed', 'result_invalid', 'unverified') else 'succeeded'
        return result['local_answer'], outcome, conclusion
    if name == SUMMARY:
        from .session_summary import next_steps
        conclusion = 'pending' if result['pending_count'] else 'working' if result['running_json'] != '[]' else 'idle'
        return next_steps(result), 'succeeded', conclusion
    if name != INFERENCE or result.get('query') not in ('current', 'latest'):
        return '未取得目标查询回执，请重新指定对象。', 'needs_input', 'unverified'
    from .inference_flow import observation_answer
    text, outcome = observation_answer(result)
    conclusion = 'result_invalid' if result.get('result_verified') is False else result.get('status', result['target'])
    return text, outcome, conclusion


def publish_csv_card(tools, card):
    """Only the owning session gets an actionable card. The source records a navigation receipt."""
    from backend.database import connect_database
    from .experiment_authorization import require, verify_csv_target
    from .session_history import SessionHistory
    target, revision = tools.training_target, card['draft_revision']
    with connect_database(tools.service.database) as db:
        db.execute('BEGIN IMMEDIATE')
        verify_csv_target(db, tools, target, revision)
        row = db.execute("""SELECT json_extract(document_json,'$.csv_selection.table_id')
            FROM experiment_dialogue WHERE session_id=? AND revision=?""", (target, revision)).fetchone()
        require(row and row[0])
        key = f'csv:{tools.request_id}:{revision}'
        SessionHistory._append(db, target, 'step', dict(seq=revision, tool='experiments.draft_presentation',
            status='ok', result_summary=card), origin='business_receipt', source_key=key)
        SessionHistory._append(db, target, 'done', dict(content='已在新对话保存训练方案，原方案已保留。',
            step_count=1, task_result='succeeded'), origin='business_receipt', source_key=key+':done')
    return DisplayStep('experiments.csv_training_created', dict(target_session_id=target,
                       revision=revision, table_id=row[0], draft_ready=card['draft_ready']))


class ExperimentReceipts:
    def __init__(self, context):
        self.context = context
        self.dialogue, self.owner = context.dialogue, context.owner
        self.confirmation = self.dialogue.confirmation(self.owner, 'study')
        self.explanation = ''

    def study_rejected(self, detail) -> Iterator[DisplayStep | Reply]:
        summary, suffix = retained_study(self.dialogue, self.owner, self.confirmation)
        if summary:
            yield DisplayStep('experiments.study_preview_retained', summary)
        yield Reply(self.context.redact(detail + suffix), True)

    def restart(self, turn, check):
        # Present the already recorded restart choice without another update.
        return self._present('experiments.inference_update', {}, turn, '', check)

    def after_tool(self, call, result, error, *, last, turn, note, check, display_only=False) -> Iterator[DisplayStep | Reply]:
        name = call['name']
        if name == 'experiments.inference_inspect' and result.get('restart_requested'):
            yield from self.restart(turn, check)
            return
        if name == 'experiments.workspace_split_preview':
            if error:
                yield Reply(result.get('detail') or '无法核对图片清单，请重新查看当前训练草稿。', True)
                return
            if result.get('discarded'):
                yield Reply('已放弃本次预览，训练草稿和原确认均未修改。', False)
                return
            issue = result.get('issue')
            if issue:
                valid = result.get('valid_numbers')
                answer = issue + (f' 有效图片编号为 {valid}。' if valid and not result.get('combined') else '')
                if result.get('issue_count'):
                    problems = [result[f'problem_{i}'] for i in range(1, 5)
                                if f'problem_{i}' in result and result[f'problem_{i}'] != issue]
                    if problems:
                        answer += '\n' + '\n'.join(problems)
                    if result['issue_count'] > 4:
                        answer += f"\n共 {result['issue_count']} 项问题，完整清单见卡片。"
                    retained = []
                    if result.get('requested_test'):
                        retained.append('测试图片 ' + result['requested_test'])
                    if 'candidate_trees' in result:
                        retained.append(f"随机森林 {result['candidate_trees']} 棵")
                    if retained:
                        answer += '\n候选仍保留' + '、'.join(retained) + '。'
                    answer += '请指定修正值后重新预检。'
            elif result.get('combined'):
                answer = (f"共 {result['change_count']} 项变化，参数预检通过。" + result['independence']
                          + '仅检查配置，未拟合模型。可继续调整，或点击「应用到训练草稿」。')
            elif result.get('preview_mode') == 'audit':
                answer = result['independence'] + '可展开查看缺号、关联组与类别，或预览分组。'
            elif result.get('preview_mode') == 'mapping':
                answer = f"匹配 {result['matched']} 张，实物编号覆盖率 {result['coverage']}%。请核对后点击确认映射。"
            else:
                answer = (f"拟将 {result['proposed_test']} 张图片用于测试，其余 {result['proposed_train']} 张训练。"
                          + result['independence'] + "可继续调整，或点击「应用此划分」。")
            yield Reply(self.context.redact('仅预览，训练草稿尚未修改。' + answer), True)
            return
        if error:
            if name == 'experiments.workspace_split' and error.code in {
                    'INVALID_SPLIT', 'EXPERIMENT_INPUT_CHANGED', 'REGION_SNAPSHOT_REQUIRED', 'REGION_COUNT_INSUFFICIENT', 'SPATIAL_POSITION_INVALID', 'SPATIAL_DRAFT_REQUIRED'}:
                yield Reply(self.context.redact(result['detail']), True)
            elif name == 'experiments.csv_split' and error.code in {
                    'CSV_PREVIEW_SCOPE', 'CSV_SPLIT_OVERLAP', 'CSV_SNAPSHOT_CHANGED',
                    'MANAGED_HOLDOUT', 'INVALID_SPLIT'}:
                yield Reply('划分未保存。' + self.context.redact(error.payload.detail), True)
            elif error.code == 'STUDY_PREPARE_INVALID':
                detail = '\n\n'.join(dict.fromkeys(filter(None,
                    (error.payload.detail, call['arguments'].get('advice'), note))))
                yield from self.study_rejected(detail)
            elif name == 'experiments.draft_update' and error.code in {
                    'INVALID_SPLIT', 'EXPERIMENT_CONFIG_INVALID', 'EXPERIMENT_SAMPLING_INVALID',
                    'SPLIT_MEMBERS_FIXED', 'SPLIT_EXTRACTION_CONFLICT', 'EXPERIMENT_STEP_NOT_FOUND',
                    'EXPERIMENT_AXIS_INVALID', 'CSV_TRAINING_INPUT_FIXED', 'MANAGED_HOLDOUT',
                    'EXPERIMENT_INPUT_CHANGED'} and (detail := error.payload.detail or result.get('detail')):
                yield Reply(self.context.redact(detail), True)
            elif name == 'experiments.inference_update' and error.code in {
                    'INFERENCE_INPUT_INVALID', 'INFERENCE_SOURCE_CHANGED', 'INFERENCE_REGION_INVALID',
                    'INFERENCE_STAGE_MISMATCH', 'INFERENCE_FOREGROUND_INVALID'} and (
                    detail := result.get('detail') or error.payload.detail):
                yield Reply(self.context.redact(detail), True)
            elif name in {'experiments.draft_cancel', 'experiments.csv_training_prepare',
                          'experiments.workspace_training_prepare',
                          'experiments.study_cancel', 'experiments.inference_cancel',
                          'experiments.draft_resume', 'experiments.study_adopt', 'experiments.reuse_bands',
                          'experiments.study_result', 'experiments.data_profile'} and result.get('detail'):
                yield Reply(self.context.redact(result['detail']), True)
            return
        if name == 'experiments.workspace_split' and result.get('spatial_id'):
            from spectrumagent.experiments.spatial_split import answer
            yield Reply(answer(result), True)
            return
        if name == 'experiments.explain_result' and result.get('topic') == 'coefficients':
            self.explanation = result['answer']
        if name == 'experiments.data_profile' and result.get('status') == 'succeeded':
            yield DisplayStep('experiments.data_profile_presentation', profile_card(result))
        if name == 'experiments.study_cancel' and result.get('cancelled_preview'):
            yield DisplayStep('experiments.study_preview_cancelled', {})
        if not last:
            return
        if name in {'experiments.draft_update', 'experiments.workspace_split', 'experiments.csv_split',
                    'experiments.paired_training_prepare', 'experiments.workspace_training_prepare',
                    'experiments.study_prepare', 'experiments.inference_update'}:
            note = '\n\n'.join(filter(None, (self.explanation, note)))
        yield from self._present(name, result, turn, note, check, display_only=display_only)

    def _present(self, name, result, turn, note, check, *, display_only=False) -> Iterator[DisplayStep | Reply]:
        receipt = self._card(name, result, turn, note, check)
        if receipt is None:
            return
        tool, summary, answer, clarify = receipt
        if (name == 'experiments.csv_split' and tool == 'experiments.draft_presentation'
                and summary.get('csv_selection') and not summary.get('needs_test')
                and type(result.get('revision')) is int and result['revision'] == summary.get('draft_revision')):
            # The split is committed already. A failed optional report must not undo it or suppress the draft.
            try:
                report = self.dialogue.data_profiles.split_profile(self.owner, result['revision'], check)
                if report and report.get('status') == 'succeeded':
                    yield DisplayStep('experiments.data_profile_presentation', profile_card(report))
                    summary['analysis_profile_id'] = report['profile_id']
                elif report:
                    summary['analysis_warning'] = '划分已保存。暂未生成 A 报告，请核对训练集后重试。'
            except (DataError, OSError, ValueError, TypeError, KeyError, ArithmeticError):
                summary['analysis_warning'] = '划分已保存。暂未生成 A 报告，请核对训练集后重试。'
        if tool:
            if summary.get('foreground_probe'):
                yield DisplayStep('experiments.foreground_probe', {'foreground_probe': True,
                    'probe_id':json.loads(summary['inference_card_json'])['probe_id']})
            yield DisplayStep(tool, {k:v for k,v in summary.items() if k!='foreground_probe'})
        if not display_only:
            yield Reply(self.context.redact(answer), clarify)

    def _card(self, name, summary, turn, note, check):
        """Publish the existing desktop cards after a local tool completes."""

        review = name in {'experiments.inspect', 'experiments.request_run'}
        if review:
            note = ''
        if name == 'experiments.draft_cancel':
            if summary['cancelled_draft']:
                return 'experiments.draft_cancelled', {}, '已关闭当前未提交的训练方案（历史归档保留）。', False
            return None, {}, '当前没有可关闭的未提交训练方案。', False
        if name == 'experiments.inference_cancel':
            cancelled = summary['cancelled_draft']
            answer = '已退出未提交的推理草稿。' if cancelled else '当前没有待取消的推理草稿。'
            answer = '\n\n'.join(filter(None, (answer, summary.get('inference_advice'), note)))
            return 'experiments.inference_draft_cancelled' if cancelled else None, {}, answer, False
        if name == 'experiments.study_cancel':
            from .workflow_rules import training_editable
            cancelled = summary['cancelled_preview']
            notice = '已取消待确认的寻优方案。' if cancelled else '当前没有待确认的寻优预览。'
            record = self.dialogue._read(self.owner) if cancelled else None
            if not (record and training_editable(record) and record['document']):
                return None, {}, '\n\n'.join(filter(None, (notice, summary.get('draft_advice'), note))), False
            summary = {**summary, 'draft_changed': False, 'draft_notice': notice}
        from .experiment_authorization import TRAINING_WRITES
        if name in TRAINING_WRITES or name == 'experiments.study_cancel' or (review and summary['flow'] == 'training'):
            preflight, self.context.preflight = self.context.preflight, None
            return training_receipt(self.dialogue, self.owner, turn, name, summary, check=check,
                                    redact=self.context.redact, note=note, preflight=preflight)
        if name == 'experiments.sampling_draft':
            if summary.get('preset'):
                from spectrumagent.experiments.sampling_preset import LABELS
                text=f"已在采样表选择「{LABELS[summary['preset']]}」。未试算、建方案或训练。"
                return 'experiments.sampling_presentation', summary, text, False
            if summary.get('missing'):
                question = {'method':'请选择取谱方式', 'patch_size':'请指定采样块边长',
                            'n_clusters':'请指定每区域簇数'}[summary['missing']]
                return 'experiments.sampling_presentation', summary, question+'，可在对话中直接回复。', True
            if summary.get('target_kind')=='regression':
                return 'experiments.sampling_presentation', summary, '请填写各区域的实测值和单位。', True
            if summary.get('method')=='patch_mean' and 'estimated_rows' in summary:
                size=summary['patch_size']
                prefix='推荐用 ' if summary.get('auto_size') and summary.get('meets_goal') else '按 '
                text=(f"{prefix}{size}×{size}，预计取 {summary['estimated_rows']} 条光谱，覆盖 "
                      f"{summary['covered']}/{summary['regions']} 个区域。")
                if summary['estimated_rows']:
                    text+='可直接说新尺寸，或点击「确认采样」。'
                else:
                    text+='请减小边长或改用区域均值。'
                return 'experiments.sampling_presentation', summary, text, True
            return 'experiments.sampling_presentation', summary, '请核对预览，合适就点「确认采样」。', True
        if name == 'experiments.csv_import_draft':
            state = self.dialogue.csv_import.read(self.owner, summary['source_ref'])
            if imported := (state.get('native') or {}).get('imported'):
                return 'experiments.csv_import_presentation', imported, '此 CSV 已导入，可在卡片中选择下一步。', False
            card = state['card']
            from spectrumagent.csv_store.chat_import import review_answer

            return 'experiments.csv_import_presentation', card, review_answer(card), True
        if name == 'experiments.study_prepare':
            card = {k: v for k, v in summary.items() if k not in {'study_reply', 'study_advice'}}
            if advice := summary.get('study_advice'):
                card['study_advice'] = self.context.redact(advice)
            if note and note != advice:
                card['study_notes'] = self.context.redact(note)
            answer = '\n\n'.join(filter(None, (card.get('study_advice'), card.get('study_notes'), summary['study_reply'])))
            return 'experiments.study_preview', card, answer, True
        if name == 'experiments.inference_update' or review:
            view = self.dialogue.inference.presented(
                self.owner, turn, check=check, previous_document=self.context.previous_inference,
                expected_revision=summary.get('revision'), expected_record=self.context.infer if review else None)
            presentation = view['presentation']
            if advice := summary.get('inference_advice'):
                presentation['advice'] = self.context.redact(advice)
            if note and note != advice:
                presentation['notes'] = self.context.redact(note)
            card = {'inference_card_json': _json(presentation), 'submitted': False}
            if view.get('probe'):
                card['foreground_probe'] = True
            # The tool round's progress note already belongs to the card.
            answer = '\n\n'.join(filter(None, (presentation.get('advice'), view['plan'], view['question'])))
            return 'experiments.inference_presentation', card, answer, True
        if name in {'experiments.sample_evaluation_get', 'experiments.sample_evaluation_update'}:
            from .sample_evaluation import report_reply
            return None, {}, report_reply(summary, saved=name == 'experiments.sample_evaluation_update'), False
        if name == 'experiments.history_select':
            from .experiment_flow import archive_summary
            result = self.dialogue.service.get(summary['archived_experiment_id'])
            return None, {}, archive_summary(result), result['status'] != 'succeeded'
        if name == 'experiments.history_compare':
            from .experiment_flow import comparison_answer
            return None, {}, comparison_answer(summary), False
        if name == 'experiments.group_split_preview':
            card = {k: v for k, v in summary.items() if k != 'answer'}
            return 'experiments.group_split', card, '数据划分 · ' + summary['answer'], True
        if name == 'experiments.explain_result' and summary.get('topic') == 'coefficients':
            return None, {}, summary['answer'], False
        if name == 'experiments.pairing_preview':
            return None, {}, summary['answer'], True
        return None
