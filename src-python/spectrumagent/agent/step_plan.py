"""Persist ordered excerpts of the user's instructions and release one at a time."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import re
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from .execution import RequestControl
from .plan_rules import UNBOUND, execution_step, kind, permission, reply_can_finish, requires_training, step_state


MARKER = re.compile(r'【第\s*([0-9一二三四五六七八九十]+)\s*步】')
LIST_ITEM = re.compile(r'(?<![\w.])([0-9]+)[.、．](?![0-9])')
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
    inference_review: tuple | None = field(default=None, repr=False)
    released_input: str | None = field(default=None, repr=False)
    online: bool = False
    answered: bool = False
    draft_revision: int | None = None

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


TOOL = 'steps.change'
ORDINAL = re.compile(r'第\s*([0-9一二三四五六七八九十]+)\s*步')
KINDS = ('answer', 'query', 'draft', 'experiment', 'regression', 'study', 'inference')


def numbered(content, *, offline=False):
    """Identify paragraphs, never interpret the user's purpose."""
    markers = list(MARKER.finditer(content or ''))
    if len(markers) < 2 and not offline:
        markers = list(LIST_ITEM.finditer(content or ''))
    if len(markers) < 2:
        return None
    return dict(preamble=content[:markers[0].start()],
                numbers=[number(m[1]) for m in markers],
                steps=[content[m.end():n.start() if n else None].strip()
                       for m, n in zip(markers, markers[1:] + [None])])


def editable(record):
    if record and kind(record):
        return list(range(record['step'] + 2, len(record['document']['steps']) + 1))
    return []


def references(content):
    return {number(n) for n in ORDINAL.findall(content)}


def definition(record, paragraphs, *, expanded=False, content='', previewed=None):
    actions = []
    props = {}
    required = ['action']
    if not previewed and (paragraphs or expanded):
        actions.append('replace' if record else 'create')
        if paragraphs:
            count = len(paragraphs['steps'])
            bounds = dict(minItems=count, maxItems=count)
            actions.append('together')
        else:
            bounds = dict(minItems=2)
            required.extend(['first', 'later', 'kinds'])
            props['first'] = dict(type='string', description='只摘录现在要做的第一件事，逐字原文')
            props['later'] = dict(type='array', minItems=1, items=dict(type='string'),
                                  description='等用户同意再做的各项，按顺序逐字摘录，不能与 first 重叠')
        props.update(kinds=dict(type='array', **bounds,
                               items=dict(type='string', enum=list(KINDS)),
                               description='按编号逐项对应。answer 纯讲解，query 查实际结果并回答，draft 保存，experiment 实验训练，regression 旧回归训练，study 寻优，inference 推理。'),
                     no_defaults=dict(type='boolean', description='要求不填默认值'))
    if record and not previewed:
        actions.append('cancel')
        if step_state(record) != 'last':
            actions.append('advance' if record['waiting'] else 'resume')
            props['step'] = dict(type='integer', description='本轮操作目标的原编号，排除回顾、否定和引文。多个编号时必填。')
            if not paragraphs and len(refs := references(content)) > 1:
                required.append('step')
                props['step']['enum'] = sorted(refs - {None})
            elif not paragraphs and not refs:
                # No explicit target: only resume/current and not-yet-entered steps are addressable.
                start = record['step'] + 1 + int(record['waiting'])
                props['step']['enum'] = list(range(start, len(record['document']['steps']) + 1))
    if targets := editable(record):
        actions.extend(['edit', 'preview'])
        props.update(text=dict(type='string', description='edit 的新正文，逐字摘自本轮请求'),
                     kind=dict(type='string', enum=list(KINDS), description='仅改变类别时传。讲解 answer，查实 query，训练方案改参 draft，正式提交训练才用 experiment'),
                     revision=dict(type='integer', const=record['revision']))
    if previewed:
        props.update(action=dict(type='string', enum=['edit']), step=dict(type='integer', enum=[previewed]))
        return dict(type='function', function=dict(
            name=TOOL, description='已查看旧正文。只读则结束。修改时 text 只复制本轮用户给的新内容，不沿用旧文标点。',
            parameters=dict(type='object', properties=props, additionalProperties=False,
                            required=['action', 'step', 'text'])))
    props['action'] = dict(type='string', enum=actions)
    purpose = ''
    if paragraphs or expanded:
        purpose += ('讨论示例直接简答。明确整体换计划才用 replace，传 kinds。' if record
                    else 'create 按顺序传 kinds。')
        purpose += ('列表要求立即写入业务对象才单传 together。' if paragraphs else 'kinds 包含 first 和所有 later。')
    if 'resume' in actions:
        purpose += '继续未完本步用 resume。'
    if targets:
        scopes = '、'.join(f"{i}={record['document']['kinds'][i-1]}" for i in targets)
        purpose += f'改计划用 edit 传 step 和 text 直接保存，不执行。仅查看用 preview。目标 {scopes}。'
    return dict(type='function', function=dict(
        name=TOOL, description=purpose + '此操作不会批准运行。',
        parameters=dict(type='object', properties=props, additionalProperties=False, required=required)))


def summary(record):
    if not record:
        return None
    current = record['step'] + 1
    total = len(record['document']['steps'])
    next_step = current + 1 if record['waiting'] and current < total else None
    result = dict(current=current, total=total, completed=record['waiting'], revision=record['revision'],
                  next_step=next_step)
    if next_step and kind(record):
        result['next_kind'] = record['document']['kinds'][current]
    return result


def matches_target(references, selected):
    return type(selected) is int and (not references or selected in references)


def progress(record, action, draft_revision, *, read_only):
    """Display snapshot of the committed position and this request's receipts."""
    step = record['step'] + 1
    total = len(record['document']['steps'])
    completed = record['waiting']
    advanced = action == 'advance'
    position = f'本轮进入第{step}步 · ' if advanced else f'第{step}步'
    note = position + ('已完成' if completed else '未完成')
    if draft_revision:
        note += f' · 已保存方案第{draft_revision}版'
    elif completed and step < total and not action:
        note += f' · 第{step + 1}步未执行'
        if read_only:
            note += ' · 本轮未改方案' if record['document']['kinds'][step] == 'draft' else ' · 计划未改'
    elif not completed and kind(record) == 'draft' and action:
        note += ' · 尚未保存本步修改'
    return dict(step=step, total=total, revision=record['revision'], waiting=completed,
                advanced=advanced, draft_revision=draft_revision, note=note)


def transition(record, content, args, request_id, *, expanded=False):
    """Bind indices to source paragraphs. No generated text enters the plan."""
    action = args.get('action')
    paragraphs = numbered(content)
    refs = references(content)
    if 'revision' in args:
        if not record or type(args['revision']) is not int or args['revision'] != record['revision']:
            raise DataError('PLAN_STEP_BOUNDARY', '逐步计划版本不符，未执行。')
        args = {k: v for k, v in args.items() if k != 'revision'}
    if action in ('edit', 'preview'):
        if 'step' not in args and editable(record):
            raise DataError('PLAN_TARGET_REQUIRED', '缺少目标 step，未执行。请按用户要求指定未来步骤编号。')
        selected = args.get('step')
        if selected not in editable(record) or not matches_target(refs, selected):
            raise DataError('PLAN_STEP_BOUNDARY', '请指定尚未进入的一步，计划未变。')
        if action == 'preview' and args.keys() == {'action', 'step'}:
            return record
        doc = record['document']
        index = selected - 1
        text, scope = args.get('text'), args.get('kind', doc['kinds'][index])
        if (action != 'edit' or args.keys() - {'action', 'step', 'text', 'kind'}
                or not isinstance(text, str) or not text.strip() or text not in content or scope not in KINDS):
            raise DataError('INVALID_STEP_PLAN', '请按本轮原文指定单步正文和范围。计划未变。')
        text = text.strip()
        if (doc['steps'][index], doc['kinds'][index]) == (text, scope):
            return record
        changed = dict(doc, steps=doc['steps'].copy(), kinds=doc['kinds'].copy(),
                       sources={**doc.get('sources', {}), str(selected): request_id})
        changed['steps'][index], changed['kinds'][index] = text, scope
        return dict(record, document=changed, revision=record['revision'] + 1)
    if action in ('create', 'replace') and expanded and not paragraphs:
        later = args.get('later')
        if not isinstance(later, list) or not later:
            raise DataError('INVALID_STEP_PLAN', '请提供至少两段本轮原文。')
        parts = [args.get('first'), *later]
        cursor = 0
        for part in parts:
            start = content.find(part, cursor) if isinstance(part, str) and part.strip() else -1
            if start < 0:
                raise DataError('INVALID_STEP_PLAN', '各步须摘自原文且不能重叠，请重新切分。计划未变。')
            cursor = start + len(part)
        paragraphs = dict(preamble=content[:content.index(parts[0])], steps=parts,
                          numbers=list(range(1, len(parts) + 1)))
        args = {k: v for k, v in args.items() if k not in ('first', 'later')}
    if action in ('create', 'replace') and paragraphs and bool(record) == (action == 'replace'):
        kinds = args.get('kinds')
        steps = paragraphs['steps']
        if (args.keys() - {'action', 'kinds', 'no_defaults'} or type(args.get('no_defaults', False)) is not bool
                or not isinstance(kinds, list) or len(kinds) != len(steps) or any(k not in KINDS for k in kinds)
                or paragraphs.pop('numbers') != list(range(1, len(steps) + 1)) or not all(steps)):
            raise DataError('INVALID_STEP_PLAN', '请核对编号和每一步的范围。计划未变。')
        document = dict(paragraphs, plan_id=uuid4().hex, source_request=request_id,
                        kinds=kinds, no_defaults=args.get('no_defaults', False))
        return dict(document=document, step=0, waiting=False, revision=record['revision'] + 1 if record else 1)
    if record and action == 'cancel' and len(args) == 1:
        return None
    if (record and args.keys() <= {'action', 'step', 'kind'}
            and action == ('advance' if record['waiting'] else 'resume')):
        target = record['step'] + int(record['waiting'])
        if target >= len(record['document']['steps']):
            raise DataError('PLAN_FINISHED', '已到最后一步，没有后续步骤。')
        if 'step' not in args and len(refs) > 1:
            raise DataError('PLAN_TARGET_REQUIRED', '请用 step 指明用户本轮选定的编号。无法确定时只问清目标。')
        selected = args.get('step', target + 1)
        if selected == target + 1 and matches_target(refs, selected):
            released = dict(record, step=target, waiting=False, revision=record['revision'] + int(record['waiting']))
            if 'kind' in args and (not kind(released) or args['kind'] != kind(released)):
                raise DataError('PLAN_STEP_BOUNDARY', '步骤类别与已保存的计划不符，未执行。')
            return released
    raise DataError('PLAN_STEP_BOUNDARY', '指定步骤与当前进度不符，不能跳步。计划未变。')


def edit_note(result):
    verb = '已修改计划' if result['changed'] else '计划内容未变'
    return f"{verb}，第{result['step']}步，计划版本 {result['plan']['revision']}。进度不变，未执行该步骤。"


def commit(machine, content, call, *, expanded=False, previewed=None):
    from .task_control_service import check_input
    from .session_facts import read_session_in
    from .workflow_rules import _busy
    sid, tools = machine.session_id, machine.tools
    request = current_request(sid)
    try:
        args = json.loads(call.arguments_json)
    except (ValueError, TypeError):
        raise DataError('INVALID_STEP_PLAN', '请核对分步操作参数。') from None
    if not request or not request.control or not isinstance(args, dict) or request.released_input:
        raise DataError('INVALID_REQUEST', '分步操作需要独立的会话请求。')
    action = args.get('action')
    if previewed and (action != 'edit' or args.get('step') != previewed):
        raise DataError('PLAN_STEP_BOUNDARY', '读取后只能修改同一步，未执行。')
    if not action:
        raise DataError('PLAN_SCOPE_REQUIRED', '操作缺少 action，未执行。讨论或引用可以直接回答。')
    if action == 'together' and numbered(content):
        if len(args) != 1:
            raise DataError('PLAN_SCOPE_REQUIRED', '未执行。若是讨论，请直接给出问题的答案。只有整份列表立即写入才单传 together。')
        record = request.record
    else:
        record = transition(request.record, content, args, tools.request_id, expanded=expanded)
    result = dict(action=action, plan=summary(record))
    with connect_database(machine.store.database) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            check_input(db, tools, content)
        except ValueError:
            raise DataError('SESSION_SCOPE_MISMATCH', '项目、会话或请求已变化。') from None
        facts = read_session_in(db, machine.store, sid)
        if facts.plan != request.record:
            raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤。')
        if action == 'preview':
            return record, dict(result, step=args['step'])
        if facts.approvals or any(_busy(facts, d) for d in ('training', 'inference', 'regression')):
            raise DataError('PLAN_BUSY', '还有待核对的操作或运行中的任务，分步计划未变。')
        if action == 'together':
            return record, result
        if record != request.record:
            persist(db, sid, record, request.record)
        if action == 'edit':
            result.update(step=args['step'], changed=record != request.record)
            # Keep the original receipt even if the stream breaks before its first event.
            db.execute("""UPDATE agent_request_progress SET phase='plan_edit',stamp=?
                          WHERE session_id=? AND request_id=?""", (json.dumps(result), sid, tools.request_id))
    request.record = record
    request.released_input = content
    return record, result


def persist(db, sid, record, previous):
    if not record:
        db.execute('DELETE FROM agent_step_plan WHERE session_id=?', (sid,))
    elif not previous:
        db.execute('INSERT INTO agent_step_plan(session_id,document_json) VALUES(?,?)',
                   (sid, json.dumps(record['document'], ensure_ascii=False)))
    else:
        db.execute('UPDATE agent_step_plan SET document_json=?,current_step=?,waiting=?,revision=? WHERE session_id=?',
                   (json.dumps(record['document'], ensure_ascii=False), record['step'], record['waiting'], record['revision'], sid))


def prepare(database, sid, content, busy=False, *, request_id=None):
    if content is None:
        return content, read(database, sid)
    # Offline compatibility only. Online messages never enter this protocol.
    record = read(database, sid)
    paragraphs = numbered(content, offline=True)
    if paragraphs and re.search(r'每.*步.*(?:确认|停)|不要跳步|逐步.*确认', content):
        if paragraphs.pop('numbers') != list(range(1, len(paragraphs['steps']) + 1)):
            raise DataError('INVALID_STEP_PLAN', '步骤编号须从第1步开始连续且唯一；未执行')
        document = dict(paragraphs, plan_id=uuid4().hex, source_request=request_id,
                        no_defaults=bool(re.search(r'不要.*默认|不用默认|不使用默认', content)))
        new = dict(document=document, step=0, waiting=False, revision=record['revision'] + 1 if record else 1)
    elif record and content.strip().rstrip('。！!') in {'取消逐步计划', '取消分步计划'}:
        new = None
    elif record and record['waiting'] and NEXT.fullmatch(content.strip()):
        new = transition(record, content, dict(action='advance', step=record['step'] + 2), request_id)
    else:
        return content, record
    if busy and new:
        raise DataError('PLAN_BUSY', '当前任务尚未完成，请先核对任务状态')
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        if read_in(db, sid) != record:
            raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤')
        persist(db, sid, new, record)
    return (new['document']['steps'][new['step']] if new else '逐步计划已取消。'), new


def wait(database, sid, record, *, tools=None):
    if record:
        with connect_database(database) as db:
            db.execute('BEGIN IMMEDIATE')
            if tools:
                from .task_control_service import check_input
                try:
                    check_input(db, tools, tools.annotation_original)
                except (DataError, ValueError):
                    return False
                if kind(record) == 'draft':
                    # Draft completion is committed by the writer, not the reply.
                    return read_in(db, sid) == dict(record, waiting=True)
            return wait_in(db, sid, record)


def wait_in(db, sid, record):
    if not record or record['waiting'] or read_in(db, sid) != record:
        return False
    db.execute('UPDATE agent_step_plan SET waiting=1 WHERE session_id=? AND revision=?', (sid, record['revision']))
    return True


def validate_release(record, flow, *, expected=UNBOUND, admitted=UNBOUND):
    gate = permission(record, flow, expected=expected, admitted=admitted)
    if gate.allowed:
        return
    if gate.state == 'replaced':
        detail = '逐步计划已变化，请核对当前步骤后再确认。'
    elif flow == 'regression':
        detail = '当前步骤未明确允许回归训练，请核对逐步计划后再确认。'
    else:
        detail = '数值任务超出当前获准步骤；没有提交'
    raise DataError('PLAN_STEP_BOUNDARY', detail)


def validate_regression(record):
    validate_release(record, 'regression')


def validate_execution(record, flow):
    validate_release(record, flow)


def validate_tool_in(db, sid, name):
    if name not in {'modeling.regression_plan_execute', 'modeling.regress', 'experiments.study_execute',
                    'experiments.study_submit', 'workspace.preprocess'}:
        return
    record = read_in(db, sid)
    if name == 'workspace.preprocess':
        if kind(record) or record and re.search(r'不(?:执行|训练)|只.*(?:保存|草稿)|新建.*方案',
                                record['document']['steps'][record['step']]):
            raise DataError('PLAN_STEP_BOUNDARY', '该操作超出当前获准步骤；没有执行')
        return
    request = current_request(sid)
    flow = 'regression' if name.startswith('modeling.') else 'study'
    validate_release(record, flow, admitted=request.record if request else UNBOUND)


def validate_tool(database, sid, name):
    with connect_database(database) as db:
        validate_tool_in(db, sid, name)


def validate_operation(database, sid, flow):
    """Native numerical submission paths obey the gate too, not just tools."""
    request = current_request(sid)
    validate_release(read(database, sid), flow, admitted=request.record if request else UNBOUND)
