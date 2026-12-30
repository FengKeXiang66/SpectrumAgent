"""Experiment adapter for one conversational request. No registration or execution."""
import json

from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error
from .experiment_arguments import IMAGE_READS, validate_arguments
from .experiment_context import TRAINING_INPUT_TOOLS, ExperimentContext, input_references
from .experiment_receipts import ExperimentReceipts
from .tool_policy import V2_POLICIES


def experiment_tool(name):
    policy = V2_POLICIES.get(name)
    return bool(policy and policy.experiment)


def _draft_write(name):
    policy = V2_POLICIES.get(name)
    return bool(policy and policy.experiment and policy.count_as == 'write')


class SingleLoop:
    def __init__(self, machine, tools, content, workflow, *, observation=False):
        self.context = ExperimentContext(machine, tools, content, workflow, observation=observation)
        self.receipts = ExperimentReceipts(self.context)

    def stage_restart(self, calls):
        """Offer a fresh draft from local references, never dispatch a patch against a closed run."""
        context = self.context
        if not context.closed_inference or context.image_read_only:
            return False
        updates = [c for c in calls if c.name == 'experiments.inference_update']
        if len(updates) > 1 or not updates and not context.paths:
            return False
        # Keep the normal audited receipt for a single valid inspect. Invalid
        # selectors cannot authorize reads, but local attachments can still be staged.
        if not updates and len(calls) == 1:
            from .tools.experiments import InspectInput
            try:
                InspectInput.model_validate_json(calls[0].arguments_json)
            except ValueError:
                pass
            else:
                return False
        model = None
        if updates:
            try:
                args = json.loads(updates[0].arguments_json)
            except ValueError:
                return False
            if not isinstance(args, dict) or args.get('probe_id'):
                return False
            model = args.get('model_id')
            if model is not None and not isinstance(model, str):
                return False
        # Only the user's original attachments and a project-verified model can
        # enter the token-bound choice. Never copy proposed paths or parameters.
        return context.inference.request_restart(context.owner, context.raw, online=True,
                                                 expected=context.infer, proposed_model=model)

    def prepare(self, name, arguments, content, offer):
        if self.context.image_read_only and (name not in IMAGE_READS or arguments.get('mode') == 'discard'):
            raise DataError('TOOL_ARGS_INVALID', '本轮只允许查询草稿或预检工作台训练方案。', reason_code='read_only_preview')
        if name == 'preprocess.operators' and not arguments.get('adapter'):
            # The active tool kit determines the documented default. No verb or noun routing.
            arguments['adapter'] = ('experiments.pipeline' if 'experiment' in offer.kits
                                    else 'preprocess.image_run')
        if experiment_tool(name):
            validate_arguments(self.context, name, arguments, content)
            if name in {'experiments.inference_update', 'experiments.inference_inspect'}:
                refs = self.context.sources['inference']
                if name == 'experiments.inference_inspect':
                    from spectrumagent.experiments.inference_dialogue import UUID
                    if UUID.fullmatch(arguments['source_ref']):
                        return
            elif name in TRAINING_INPUT_TOOLS:
                refs = self.context.sources['experiment']
            else:
                return
            if any(ref not in refs for ref in input_references(arguments)):
                # This call stops before the handler. Return only local aliases
                # in the correction prompt, never the paths or a fake receipt.
                prefix = 'I' if name.startswith('experiments.inference_') else 'S'
                aliases = [key for key in refs if key.startswith(prefix) and key[1:].isdecimal()]
                hint = '输入引用不属于当前来源，请核对本轮输入编号。'
                if aliases:
                    hint += '可用引用包含 ' + '、'.join(aliases[:16]) + '。'
                raise DataError('TOOL_ARGS_INVALID', hint,
                                reason_code='input_reference_invalid', available_refs='、'.join(aliases[:12]))

    @staticmethod
    def correction_error(rejected):
        if any(experiment_tool(name) and error.code=='TOOL_NOT_FOUND' for name, _, error, _ in rejected):
            raise DataError('EXPERIMENT_TOOL_PROTOCOL', '该实验工具不可用，请使用已展开的工具。')
        return next((error for name, _, error, _ in rejected
                     if error.code == 'TOOL_ARGS_INVALID'
                     or error.code == 'STUDY_PREPARE_INVALID' and _draft_write(name)), None)

    @staticmethod
    def correction_hint(error):
        from .model_views import error_view, uid
        from .llm import _json
        if error.code == 'TOOL_ARGS_INVALID' and error.payload.context.get('reason_code') == 'result_topic_mismatch':
            from .experiment_arguments import RESULT_TOPIC_HINT
            return '查询未执行。' + RESULT_TOPIC_HINT
        summary = error_view(safe_error(error))
        verified = uid(getattr(error, 'verified_experiment_id', None))
        if verified and summary.get('reason_code') == 'task_not_experiment':
            summary['experiment_id'] = verified
            summary['expected'] = summary['reason'] = summary['detail'] = '请使用对应的 experiment_id，不能用任务编号代替实验编号。'
        # Keep the catalog explanation out of embedded JSON. Quoted enum examples
        # otherwise introduce backslash escapes into the surrounding prose.
        reason = summary.pop('reason', '')
        for key in ('detail', 'expected'):
            if summary.get(key) == reason:
                summary.pop(key)
        guidance = ('上一组工具参数未通过校验，业务操作未执行。请按字段修正后重试。'
                    if summary.get('retryable') else '本次调用被拒绝，未执行。请先核对对象、权限和来源。')
        return guidance + reason + '\n' + _json(summary)

    def rejected_group(self, names, rejected, retryable, invalid, turn, check):
        """Return a presentation or a parameter error, never issue a replacement call."""
        if retryable and retryable.code == 'STUDY_PREPARE_INVALID':
            return self.receipts.study_rejected(retryable.payload.detail), None
        invalid = invalid or next((error for _, _, error, _ in rejected
                                   if error.code == 'INFERENCE_DRAFT_READ_ONLY'), None)
        if invalid and invalid.code == 'INFERENCE_DRAFT_READ_ONLY':
            return self.receipts.restart(turn, check), None
        return None, invalid

    def after_tool(self, call, result, error, **context):
        if experiment_tool(call['name']):
            yield from self.receipts.after_tool(call, result, error, **context)
