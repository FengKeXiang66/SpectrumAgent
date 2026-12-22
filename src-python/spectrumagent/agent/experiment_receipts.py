"""Presentation only. The loop records each display step before requesting the next."""
from collections.abc import Iterator
from dataclasses import dataclass

from .draft_actions import profile_card, retained_study
from .llm import _json


@dataclass(frozen=True)
class DisplayStep:
    tool: str
    summary: dict


@dataclass(frozen=True)
class Reply:
    text: str
    clarify: bool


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

    def after_tool(self, call, result, error, *, last, turn, note, check) -> Iterator[DisplayStep | Reply]:
        name = call['name']
        if error:
            if name == 'experiments.workspace_split' and error.code in {
                    'REGION_SNAPSHOT_REQUIRED', 'REGION_COUNT_INSUFFICIENT', 'SPATIAL_POSITION_INVALID', 'SPATIAL_DRAFT_REQUIRED'}:
                yield Reply(result['detail'], True)
            elif error.code == 'STUDY_PREPARE_INVALID':
                detail = '\n\n'.join(dict.fromkeys(filter(None,
                    (error.payload.detail, call['arguments'].get('advice'), note))))
                yield from self.study_rejected(detail)
            elif name in {'experiments.draft_cancel', 'experiments.csv_training_prepare',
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
        yield from self._present(name, result, turn, note, check)

    def _present(self, name, result, turn, note, check) -> Iterator[DisplayStep | Reply]:
        receipt = self._card(name, result, turn, note, check)
        if receipt is None:
            return
        tool, summary, answer, clarify = receipt
        if tool:
            if summary.get('foreground_probe'):
                yield DisplayStep('experiments.foreground_probe', {'foreground_probe': True})
            yield DisplayStep(tool, {k:v for k,v in summary.items() if k!='foreground_probe'})
        yield Reply(self.context.redact(answer), clarify)

    def _card(self, name, summary, turn, note, check):
        """Publish the existing desktop cards after a local tool completes."""

        if name == 'experiments.draft_cancel':
            if summary['cancelled_draft']:
                return 'experiments.draft_cancelled', {}, '已关闭当前未提交的训练方案草稿（历史归档保留）。', False
            return None, {}, '当前没有可关闭的未提交训练方案草稿。', False
        if name == 'experiments.inference_cancel':
            cancelled = summary['cancelled_draft']
            answer = '已退出未提交的推理草稿。' if cancelled else '当前没有待取消的推理草稿。'
            answer = '\n\n'.join(filter(None, (answer, summary.get('inference_advice'), note)))
            return 'experiments.inference_draft_cancelled' if cancelled else None, {}, answer, False
        if name == 'experiments.study_cancel':
            cancelled = summary['cancelled_preview']
            notice = '已取消待确认的寻优方案。' if cancelled else '当前没有待确认的寻优预览。'
            record = self.dialogue._read(self.owner) if cancelled else None
            if not (record and record['active'] and record['run_status'] == 'idle' and record['document']):
                return None, {}, '\n\n'.join(filter(None, (notice, summary.get('draft_advice'), note))), False
            summary = {**summary, 'draft_changed': False, 'draft_notice': notice}
        if name in {'experiments.draft_update', 'experiments.workspace_split', 'experiments.csv_split', 'experiments.archive_split',
                    'experiments.paired_training_prepare',
                    'experiments.workspace_training_prepare', 'experiments.csv_training_prepare', 'experiments.draft_resume', 'experiments.study_cancel',
                    'experiments.study_adopt', 'experiments.reuse_bands'}:
            from .draft_actions import training_review
            card, answer = training_review(self.dialogue, self.owner, turn, summary, check=check,
                                           redact=self.context.redact, note=note)
            return 'experiments.draft_presentation', card, answer, True
        if name == 'experiments.sampling_draft':
            return 'experiments.sampling_presentation', summary, '采样方案表单已打开，可直接在卡片中切换「像元级 / 样品级 / 聚类采样」并调整参数，核对后点击「确认执行采样」才会开始计算。', True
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
        if name == 'experiments.inference_update':
            view = self.dialogue.inference.presented(self.owner, turn, check=check, previous_document=self.context.previous_inference,
                                            expected_revision=summary.get('revision'))
            presentation = view['presentation']
            if advice := summary.get('inference_advice'):
                presentation['advice'] = self.context.redact(advice)
            if note and note != advice:
                presentation['notes'] = self.context.redact(note)
            card = {'inference_card_json': _json(presentation)}
            if view.get('probe'):
                card['foreground_probe'] = True
            answer = '\n\n'.join(filter(None, (presentation.get('advice'), presentation.get('notes'), view['plan'], view['question'])))
            return 'experiments.inference_presentation', card, answer, True
        if name in {'experiments.sample_evaluation_get', 'experiments.sample_evaluation_update'}:
            from .sample_evaluation import report_reply
            return None, {}, report_reply(summary, saved=name == 'experiments.sample_evaluation_update'), False
        if name == 'experiments.history_select':
            from .experiment_flow import archive_summary
            result = self.dialogue.result(self.owner)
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
