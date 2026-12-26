"""Pure interpretation of the one released instruction. No plan reads or mutations."""
from dataclasses import dataclass
import re


UNBOUND = object()  # None pins the absence of a plan.

# Only an affirmative instruction in the released step permits submission.
# A mention of training (e.g. in a plan title, question or later step) is insufficient.
_TRAIN = re.compile(
    r'(?:请)?(?:现在|立即|本步)?(?:明确)?(?:按(?:当前|已审阅的?)?(?:回归)?方案)?'
    r'(?:(?:确认|允许|同意|批准)(?:并)?)?(?:开始|执行|启动|进行|运行|提交|开展|发起)?'
    r'(?:当前|本次|该)?(?:已审阅的?)?(?:正式)?(?:回归(?:模型)?)?训练(?:任务|方案)?'
    r'(?:并(?:测试|评估|报告结果))?[！!]*')
_TRAIN_ACTION = re.compile(r'确认|允许|同意|批准|开始|执行|启动|进行|运行|提交|开展|发起|正式训练|训练并测试')
_RESTRICTED = re.compile(
    r'不|禁止|别|勿|暂停|暂缓|取消|仅|只|查询|查看|询问|是否|如何|[?？]|如果|假如|能否|'
    r'下一步|下步|后续|以后|之后再|稍后|等.*确认|第.+步')


def kind(record):
    if record and 'kinds' in record['document']:
        return record['document']['kinds'][record['step']]


def requires_training(record):
    if scope := kind(record):
        return scope == 'regression'
    text = re.sub(r'\s+', '', record['document']['steps'][record['step']])
    return not _RESTRICTED.search(text) and any(
        _TRAIN.fullmatch(part) and _TRAIN_ACTION.search(part) for part in re.split(r'[，,；;。]', text))


# Match a complete directive, never a keyword embedded in a question, a
# hypothetical clause, a review title or a quoted instruction.
_SUBMIT = (r'(?:请)?(?:现在|立即|本步)?(?:明确)?(?:按(?:当前|已审阅的?)?(?:实验|寻优|训练)?方案)?'
           r'(?:(?:确认|允许|同意|批准)(?:并)?)?(?:开始|执行|启动|进行|运行|提交|开展|发起)?'
           r'(?:当前|本次|该)?(?:已审阅的?)?')
_EXPERIMENT = re.compile(_SUBMIT + r'(?:(?:实验|分类|模型)?(?:正式)?|正式(?:实验|分类|模型))训练(?:任务)?(?:并(?:测试|评估|报告结果))?')
_STUDY = re.compile(_SUBMIT + r'(?:探索性)?(?:模型|参数|超参数)?(?:寻优|Study)(?:任务)?', re.I)
_INFERENCE = re.compile(
    r'(?:请)?(?:现在|立即|本步)?(?:明确)?(?:按(?:当前|已审阅的?)?(?:推理|预测)?方案)?'
    r'(?:(?:确认|允许|同意|批准)(?:并)?)?(?:开始|执行|启动|进行|运行|提交|开展|发起)?'
    r'(?:当前|本次|该)?(?:已审阅的?)?(?:正式)?(?:模型)?(?:推理|预测)(?:任务)?'
    r'(?:并(?:报告|汇报|展示)(?:推理|预测)?结果)?')
_INFERENCE_REPORT = re.compile(r'(?:并)?(?:报告|汇报|展示)(?:实际|任务|推理|预测)?(?:进度|状态|结果)')
_OPTIONS = re.compile(r'(?:实物评分|一图一物|(?:折数|潜变量|种子)[:：]?\d+(?:[-至]\d+)?|\d+折)')
_REPORT = re.compile(r'(?:并)?(?:报告|汇报|展示)(?:实际|任务|训练|寻优)?(?:进度|状态|结果)')


def execution_step(record):
    if scope := kind(record):
        return scope if scope in ('study', 'experiment', 'inference') else None
    if not record:
        return None
    text = re.sub(r'\s+', '', record['document']['steps'][record['step']])
    command, *details = re.split(r'[，,；;。]', text.rstrip('。！!'))
    if not _TRAIN_ACTION.search(command):
        return None
    if _EXPERIMENT.fullmatch(command) and all(_REPORT.fullmatch(d) for d in details):
        return 'experiment'
    if _STUDY.fullmatch(command) and all(_OPTIONS.fullmatch(d) or _REPORT.fullmatch(d) for d in details):
        return 'study'
    if _INFERENCE.fullmatch(command) and all(_INFERENCE_REPORT.fullmatch(d) for d in details):
        return 'inference'


def step_state(record):
    if not record:
        return 'no_plan'
    if not record['waiting']:
        return 'current'
    return 'waiting' if record['step'] + 1 < len(record['document']['steps']) else 'last'


def plan_key(record):
    """Keep confirmation evidence on the original release, including legacy plans."""
    if not record:
        return ()
    doc = record['document']
    identity = doc.get('plan_id') or (doc.get('preamble'), tuple(doc['steps']), doc.get('no_defaults'))
    return identity, record['revision'], record['step'], record['waiting']


@dataclass(frozen=True)
class StepPermission:
    state: str
    flow: str

    @property
    def allowed(self):
        return self.state in ('no_plan', 'released')


def permission(record, flow, *, expected=UNBOUND, admitted=UNBOUND):
    """Check both the original request and any preflight snapshot, including plan identity."""
    if any(bound is not UNBOUND and bound != record for bound in (expected, admitted)):
        return StepPermission('replaced', flow)
    if flow not in ('experiment', 'regression', 'study', 'inference'):
        return StepPermission('other_flow', flow)
    if record is None:
        return StepPermission('no_plan', flow)
    # A typed board is a progress view. Formal execution still consumes a
    # revision-bound confirmation outside the board. Preserve legacy reviews.
    if kind(record):
        return StepPermission('released' if step_state(record) == 'current' and kind(record) == flow else 'no_plan', flow)
    if step_state(record) != 'current':
        return StepPermission('waiting', flow)
    released = execution_step(record)
    regression = requires_training(record)
    # Regression accepts its own affirmative clause grammar. A generic training
    # directive can match both grammars, but an experiment-only directive cannot.
    if (regression if flow == 'regression' else released == flow):
        return StepPermission('released', flow)
    text = record['document']['steps'][record['step']]
    if re.search(r'禁止|不要|不得|不许|别|勿|暂停|暂缓|取消|不(?:执行|训练|启动|提交|推理|寻优)', text):
        return StepPermission('prohibited', flow)
    if released or regression:
        return StepPermission('other_flow', flow)
    return StepPermission('review_only', flow)


def reply_can_finish(record, *, completed_run, receipt_only, rejected, needs_input, step_answer, saved=False):
    """Workers release their own steps. A replayed result cannot substitute for a new claim."""
    if not record or record['waiting'] or rejected or needs_input:
        return False
    if kind(record) in ('answer', 'query'):
        return step_answer
    if receipt_only and not saved:
        return False
    if completed_run:
        return kind(record) == 'regression' if kind(record) else permission(record, 'regression').allowed
    if kind(record):
        return saved and kind(record) == 'draft'
    return step_answer and not execution_step(record) and not requires_training(record)
