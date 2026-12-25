"""Experiment adapter for one conversational request. No registration or execution."""
from spectrumagent.data import DataError
from spectrumagent.data.validation import parameter_answer
from .experiment_arguments import IMAGE_READS, MODEL_HINT, RESULT_TOPIC_HINT, TABLE_HINT, validate_arguments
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

    def prepare(self, name, arguments, content, offer):
        if self.context.image_read_only and (name not in IMAGE_READS or arguments.get('mode') == 'discard'):
            raise DataError('TOOL_ARGS_INVALID', '本轮只允许查询草稿或预检工作台训练方案。')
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
                raise DataError('TOOL_ARGS_INVALID', hint)

    @staticmethod
    def correction_error(rejected):
        if any(experiment_tool(name) and error.code=='TOOL_NOT_FOUND' for name, _, error, _ in rejected):
            raise DataError('EXPERIMENT_TOOL_PROTOCOL', '该实验工具不可用，请使用已展开的工具。')
        return next((error for name, _, error, _ in rejected
                     if error.code == 'TOOL_ARGS_INVALID'
                     or error.code == 'STUDY_PREPARE_INVALID' and _draft_write(name)), None)

    @staticmethod
    def correction_hint(error):
        detail = parameter_answer(error)
        if (error.payload.detail in (RESULT_TOPIC_HINT, MODEL_HINT, TABLE_HINT, '续改请引用当前候选。') or
                error.payload.detail.startswith(('请勿将 experiment_task_id 当作实验编号。', '输入引用不属于当前来源', '当前草稿已有 '))):
            detail = error.payload.detail
        declared = error.payload.context.get('declared_fields')
        extra = f' 本工具允许的顶层字段为：{"、".join(declared)}。' if isinstance(declared, list) and declared else ''
        return '上一组工具参数未通过校验，业务操作未执行。仅重试一次，请按字段修正：' + detail + extra

    def rejected_group(self, names, rejected, retryable, invalid, turn, check):
        """Return a presentation or a parameter error, never issue a replacement call."""
        if retryable and retryable.code == 'STUDY_PREPARE_INVALID':
            return self.receipts.study_rejected(retryable.payload.detail), None
        if rejected and any(_draft_write(name) for name in names):
            invalid = invalid or next((error for _, _, error, _ in rejected
                                       if error.code == 'INFERENCE_DRAFT_READ_ONLY'), None)
            invalid = invalid or DataError('EXPERIMENT_TOOL_PROTOCOL', '方案未修改，请先完成工具启用和输入核对。')
        if invalid and invalid.code == 'INFERENCE_DRAFT_READ_ONLY':
            return self.receipts.restart(turn, check), None
        return None, invalid

    def after_tool(self, call, result, error, **context):
        if experiment_tool(call['name']):
            yield from self.receipts.after_tool(call, result, error, **context)
