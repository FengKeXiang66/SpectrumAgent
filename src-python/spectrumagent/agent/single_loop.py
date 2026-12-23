"""Experiment adapter for one conversational request. No registration or execution."""
from spectrumagent.data import DataError
from spectrumagent.data.validation import parameter_answer
from .experiment_arguments import RESULT_TOPIC_HINT, validate_arguments
from .experiment_context import ExperimentContext
from .experiment_receipts import ExperimentReceipts
from .tool_catalog import ANALYSIS_KITS
from .tool_policy import ENABLE_KIT, V2_POLICIES


def experiment_tool(name):
    policy = V2_POLICIES.get(name)
    return bool(policy and policy.experiment)


def _draft_write(name):
    policy = V2_POLICIES.get(name)
    return bool(policy and policy.experiment and policy.count_as == 'write')


class SingleLoop:
    def __init__(self, machine, tools, content=None):
        self.context = ExperimentContext(machine, tools, content)
        self.receipts = ExperimentReceipts(self.context)

    def enable_missing(self, kit, content, enabled):
        if kit not in ANALYSIS_KITS:
            return False
        enabled.add(kit)
        self.context.bind(content, enabled)
        return True

    def prepare(self, name, arguments, content, unavailable):
        if name == 'preprocess.operators' and not arguments.get('adapter') and 'experiment' not in unavailable:
            arguments['adapter'] = 'experiments.pipeline'
        if name == ENABLE_KIT and arguments['kit'] in unavailable:
            raise DataError('SESSION_SCOPE_MISMATCH', '当前工作会话不提供该套件，请进入全局会话。')
        if experiment_tool(name):
            validate_arguments(self.context, name, arguments, content)

    @staticmethod
    def correction_error(rejected):
        if any(experiment_tool(name) and error.code=='TOOL_NOT_FOUND' for name, _, error, _ in rejected):
            raise DataError('EXPERIMENT_TOOL_PROTOCOL', '该实验工具不可用，请使用已展开的工具。')
        return next((error for name, _, error, _ in rejected
                     if error.code in ('TOOL_ARGS_INVALID', 'TOOL_KIT_NOT_ENABLED')
                     or error.code == 'STUDY_PREPARE_INVALID' and _draft_write(name)), None)

    @staticmethod
    def correction_hint(error):
        detail = parameter_answer(error)
        if error.payload.detail == RESULT_TOPIC_HINT or error.payload.detail.startswith('请勿将 experiment_task_id 当作实验编号。'):
            detail = error.payload.detail
        return '上一组工具参数未通过校验，业务操作未执行。仅重试一次，请按字段修正：' + detail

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
