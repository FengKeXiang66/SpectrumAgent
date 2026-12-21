"""Persist explicitly numbered user instructions; release one step at a time."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from .execution import RequestControl


MARKER = re.compile(r'【第\s*([0-9一二三四五六七八九十]+)\s*步】')
NEXT = re.compile(r'(?:请)?(?:确认(?:第[0-9一二三四五六七八九十]+步)?[，,、\s]*(?:继续(?:下一步)?)?|继续(?:下一步)?|下一步|进入第[0-9一二三四五六七八九十]+步)[。！!\s]*')


@dataclass
class StepRequest:
    session_id: str
    record: dict | None  # None binds absence of a plan, not an unrestricted lookup.
    completed_run: str | None = None
    check_id: str | None = None
    control: RequestControl | None = None
    project: str | None = None
    desktop: str | None = None
    scope: tuple | None = None

    @contextmanager
    def bind(self):
        # Bind only while advancing the generator, never across a yield.
        token = _request.set(self)
        try:
            yield
        finally:
            _request.reset(token)


_request = ContextVar('step_request', default=None)


def current_request(sid):
    request = _request.get()
    if request is not None and request.session_id != sid:
        raise DataError('PLAN_STEP_BOUNDARY', '逐步计划不属于当前会话。')
    return request


def number(text):
    return int(text) if text.isdigit() else {'一':1,'二':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}.get(text)


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS agent_step_plan (
        session_id TEXT PRIMARY KEY REFERENCES agent_session(id), document_json TEXT NOT NULL,
        current_step INTEGER NOT NULL DEFAULT 0, waiting INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 1)''')


def read(database, sid):
    with connect_database(database) as db:
        return read_in(db, sid)


def read_in(db, sid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_step_plan'").fetchone():
        return None
    row = db.execute('SELECT document_json,current_step,waiting,revision FROM agent_step_plan WHERE session_id=?', (sid,)).fetchone()
    return dict(document=json.loads(row[0]), step=row[1], waiting=bool(row[2]), revision=row[3]) if row else None


def prepare(database, sid, content, busy=False):
    if content is None:
        return content, read(database, sid)
    markers = list(MARKER.finditer(content))
    if len(markers) >= 2 and re.search(r'每.*步.*(?:确认|停)|不要跳步|逐步.*确认', content):
        if busy:
            raise DataError('PLAN_BUSY', '当前任务尚未完成，请先核对任务状态')
        if [number(m[1]) for m in markers] != list(range(1,len(markers)+1)):
            raise DataError('INVALID_STEP_PLAN', '步骤编号须从第1步开始连续且唯一；未执行')
        # A cancelled plan can be recreated verbatim at revision one.
        document = dict(plan_id=uuid4().hex, preamble=content[:markers[0].start()], steps=[
            content[m.end():markers[i+1].start() if i+1 < len(markers) else len(content)].strip()
            for i,m in enumerate(markers)], no_defaults=bool(re.search(r'不要.*默认|不用默认|不使用默认', content)))
        with connect_database(database) as db:
            db.execute('INSERT INTO agent_step_plan(session_id,document_json) VALUES(?,?) '
                       'ON CONFLICT(session_id) DO UPDATE SET document_json=excluded.document_json,current_step=0,waiting=0,revision=revision+1',
                       (sid, json.dumps(document, ensure_ascii=False)))
            record = read_in(db, sid)
        return document['steps'][0], record
    record = read(database, sid)
    if not record:
        return content, None
    if content.strip().rstrip('。！!') in {'取消逐步计划', '取消分步计划'}:
        with connect_database(database) as db:
            db.execute('DELETE FROM agent_step_plan WHERE session_id=?', (sid,))
        return '逐步计划已取消。', None
    if record['waiting'] and NEXT.fullmatch(content.strip()):
        if busy:
            raise DataError('PLAN_BUSY', '本步后台任务尚未结束，请先核对任务状态；没有进入下一步')
        next_step = record['step']+1
        requested = re.search(r'进入第([0-9一二三四五六七八九十]+)步', content)
        if requested and number(requested[1]) != next_step+1:
            raise DataError('PLAN_STEP_BOUNDARY', '请先确认并完成当前步骤，不能跳步')
        steps = record['document']['steps']
        if next_step >= len(steps):
            raise DataError('PLAN_FINISHED', '已到最后一步，没有后续步骤')
        with connect_database(database) as db:
            db.execute('BEGIN IMMEDIATE')
            if read_in(db, sid) != record:
                raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤')
            db.execute('UPDATE agent_step_plan SET current_step=?,waiting=0,revision=revision+1 WHERE session_id=? AND revision=?',
                       (next_step, sid, record['revision']))
            record = read_in(db, sid)
        return steps[next_step], record
    # Further details/questions refine the current step. They never release a
    # later numbered instruction merely because a future keyword appears.
    return content, record


def wait(database, sid, record):
    if record:
        with connect_database(database) as db:
            db.execute('BEGIN IMMEDIATE')
            return wait_in(db, sid, record)


def wait_in(db, sid, record):
    if read_in(db, sid) != record:
        return False
    db.execute('UPDATE agent_step_plan SET waiting=1 WHERE session_id=? AND revision=?', (sid, record['revision']))
    return True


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


def requires_training(record):
    text = re.sub(r'\s+', '', record['document']['steps'][record['step']])
    return not _RESTRICTED.search(text) and any(
        _TRAIN.fullmatch(part) and _TRAIN_ACTION.search(part) for part in re.split(r'[，,；;。]', text))


def validate_regression(record):
    if record and not requires_training(record):
        raise DataError('PLAN_STEP_BOUNDARY', '当前步骤未明确允许回归训练，请核对逐步计划后再确认。')


# Match a complete directive, never a keyword embedded in a question, a
# hypothetical clause, a review title or a quoted instruction.
_SUBMIT = (r'(?:请)?(?:现在|立即|本步)?(?:明确)?(?:按(?:当前|已审阅的?)?(?:实验|寻优|训练)?方案)?'
           r'(?:(?:确认|允许|同意|批准)(?:并)?)?(?:开始|执行|启动|进行|运行|提交|开展|发起)?'
           r'(?:当前|本次|该)?(?:已审阅的?)?')
_EXPERIMENT = re.compile(_SUBMIT + r'(?:(?:实验|分类|模型)?(?:正式)?|正式(?:实验|分类|模型))训练(?:任务)?(?:并(?:测试|评估|报告结果))?')
_STUDY = re.compile(_SUBMIT + r'(?:探索性)?(?:模型|参数|超参数)?(?:寻优|Study)(?:任务)?', re.I)
_OPTIONS = re.compile(r'(?:实物评分|一图一物|(?:折数|潜变量|种子)[:：]?\d+(?:[-至]\d+)?|\d+折)')
_REPORT = re.compile(r'(?:并)?(?:报告|汇报|展示)(?:实际|任务|训练|寻优)?(?:进度|状态|结果)')


def execution_step(record):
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


def validate_execution(record, flow):
    if record and (record['waiting'] or execution_step(record) != flow):
        raise DataError('PLAN_STEP_BOUNDARY', '数值任务超出当前获准步骤；没有提交')


def validate_tool(database, sid, name):
    record = read(database, sid)
    if name in {'modeling.regression_plan_execute', 'modeling.regress'}:
        return validate_regression(record)
    if not record:
        return
    text = record['document']['steps'][record['step']]
    if name in {'experiments.study_execute', 'experiments.study_submit'}:
        return validate_execution(record, 'study')
    training_write = name == 'workspace.preprocess'
    if training_write and re.search(r'不(?:执行|训练)|只.*(?:保存|草稿)|新建.*方案', text):
        raise DataError('PLAN_STEP_BOUNDARY', '该操作超出当前获准步骤；没有执行')


def validate_operation(database, sid, flow):
    """Native numerical submission paths obey the gate too, not just tools."""
    record = read(database, sid)
    if flow in {'experiment', 'study'}:
        return validate_execution(record, flow)
    if not record:
        return
    text = record['document']['steps'][record['step']]
    if flow != 'inference' or not re.search(r'(?:推理|预测)', text) or re.search(r'不(?:执行|训练|推理)|只.*(?:保存|草稿)', text):
        raise DataError('PLAN_STEP_BOUNDARY', '数值任务超出当前获准步骤；没有提交')
