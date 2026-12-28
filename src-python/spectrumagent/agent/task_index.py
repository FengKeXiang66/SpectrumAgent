"""Bounded indexes of existing receipts. No initialization, claims, recovery or directory scans."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import sqlite3
import zlib

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments.session_state import TaskFact
from .observations import ANNOTATION, INFERENCE, SUMMARY, TASKS, CHANGED, digest

LIMIT = 32
INVALID = (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError,
           OSError, sqlite3.Error, DataError, zlib.error)
LIVE = {'accepted', 'registered', 'queued', 'running', 'canceling', 'cancel_requested',
        'needs_reconciliation'}
LABEL = dict(training='训练', classification='分类训练', study='寻优', inference='推理',
             annotation='自动标注', operator='算子批处理', preprocess='光谱预处理',
             operation='业务操作', foreground='前景采用', adoption='预处理采用',
             batch='批量超像素准备', prediction='独立预测')


def stamp(value):
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if not parsed.tzinfo:
                return 0
            value = parsed.timestamp()
        if type(value) in (float, int) and 0 < value < 253402214400:
            return value
    except INVALID:
        pass
    return 0


def date(value):
    return datetime.fromtimestamp(value).strftime('%Y-%m-%d %H:%M:%S') if value else ''


@dataclass(frozen=True)
class Record:
    fact: TaskFact
    kind: str
    start: float
    source: str
    label: str
    parent: str = ''
    request: str = ''
    extra: str = ''
    interrupted: bool = False

    @property
    def key(self):
        f = self.fact
        return digest([self.kind, f.reference, f.revision, self.source, self.start, self.request])[:32]

    @property
    def title(self):
        rev = self.fact.revision
        return self.label + (f'第 {rev} 版' if type(rev) is int else '') + self.extra


def record(kind, ref, status, start, source, *, revision=None, cancel=False, label=None,
           parent='', request='', extra='', interrupted=False):
    domain = {'classification':'training', 'foreground':'adoption', 'batch':'annotation',
              'prediction':'operation'}.get(kind, kind)
    return Record(TaskFact(domain, ref, status, revision, cancel), kind, stamp(start),
                  digest(source), label or LABEL[kind], parent, request, extra, interrupted)


def reading(tools):
    tools.service.require_active(tools.session_id, tools.annotation_epoch)
    return session_reading(tools)


@contextmanager
def session_reading(tools):
    """Persisted project/session facts do not depend on the foreground canvas lease."""
    from spectrumagent.experiments.admission import desktop
    sid = tools.session_id
    with connect_database(tools.service.database) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        project = projects.current(db)
        projects.require(db, 'session', sid)
        if (project != desktop(db) or tools.service._scope_in(db, sid) != tools.binding
                or db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (sid,)).fetchone()):
            raise DataError('SESSION_SCOPE_MISMATCH', CHANGED)
        yield db, project


def _experiments(db, tools, project, kind):
    sid = tools.session_id
    if kind == 'training':
        for ref, rev, status, raw in db.execute("""SELECT task_id,revision,status,snapshot
                FROM experiment_task WHERE session_id=? ORDER BY rowid DESC LIMIT ?""", (sid, LIMIT)):
            state = json.loads(raw)
            if (state.get('_project', project) != project or state['session_id'] != sid
                    or state['task_id'] != ref or state['revision'] != rev):
                continue
            yield record(kind, ref, status, state.get('started_at'), state.get('_review_turn'),
                         revision=rev, cancel=state.get('cancel_requested') is True,
                         request=state.get('_request_id'))
    elif kind == 'classification':
        for ref, boot, created, raw, binding in db.execute("""SELECT id,boot_id,created_at,snapshot,binding
                FROM training_job WHERE owner=? ORDER BY rowid DESC LIMIT ?""", (sid, LIMIT)):
            state = json.loads(raw)
            if (state['job_id'] != ref or state['engine_boot_id'] != boot
                    or not projects.owned(db, 'training_job', ref)):
                continue
            if tools.work and (not state.get('cube_ids') or any(not db.execute(
                    'SELECT 1 FROM agent_session_member WHERE session_id=? AND cube_id=?',
                    (sid, cube)).fetchone() for cube in state['cube_ids'])):
                continue
            yield record(kind, ref, state['status'], created, [boot, binding, state.get('retry_of')],
                         parent=state.get('retry_of'), cancel=state.get('cancel_requested') is True,
                         extra='（重试）' if state.get('retry_of') else '',
                         interrupted=state.get('phase')=='interrupted')
    elif kind == 'study':
        fields = {c[1] for c in db.execute('PRAGMA table_info(study_task)')}
        requested = 'cancel_requested' if 'cancel_requested' in fields else '0'
        for ref, status, created, total, rev, cancel in db.execute(f"""SELECT study_id,status,started_at,
                candidate_count,revision,{requested} FROM study_task WHERE session_id=? ORDER BY rowid DESC LIMIT ?""",
                (sid, LIMIT)):
            if projects.owned(db, 'study', ref):
                yield record(kind, ref, status, created, total, revision=rev, cancel=bool(cancel),
                             extra=f'（{total} 个候选）' if type(total) is int else '')
    else:
        columns = {c[1] for c in db.execute('PRAGMA table_info(experiment_inference_task)')}
        fields = ','.join(c if c in columns else 'NULL' for c in
                          ('started_at','revision','review_turn','request_id','state_json'))
        for ref, model, status, started, rev, review, request, raw in db.execute(f"""SELECT
                run_id,model_id,status,{fields} FROM experiment_inference_task
                WHERE session_id=? AND project_id=? ORDER BY started_at DESC,rowid DESC LIMIT ?""",
                (sid, project, LIMIT)):
            if not projects.owned(db, 'experiment', model):
                continue
            if request and {'review_turn','state_json','confirm_turn','revision'} <= columns:
                from spectrumagent.experiments.session_state import inference_receipt
                proof = inference_receipt(db, sid, request=request)
                if not proof or proof['inference_run_id'] != ref:
                    continue
            try:
                state = json.loads(raw or '{}')
                total = state.get('total_files') if state.get('run_id') == ref else None
            except INVALID:
                state, total = {}, None
            cancel = (isinstance(state,dict) and state.get('cancel_requested') is True
                      and state.get('run_id')==ref and state.get('model_id')==model and state.get('started_at')==started)
            yield record(kind, ref, status, started, [model, review], revision=rev, request=request, cancel=cancel,
                         extra=f'（{total} 个文件）' if type(total) is int and total > 0 else '')


def _annotations(db, tools, project):
    from spectrumagent.annotation.progress import owned_batch_in
    from .annotation_observation import _members
    members, hashes = _members(tools, db)
    sid = tools.session_id
    for ref, request in db.execute("""SELECT ref,source_request FROM annotation_preparation
            WHERE owner_session=? AND project_id=? ORDER BY rowid DESC LIMIT ?""", (sid, project, LIMIT)):
        try:
            job, counts = owned_batch_in(db, sid, tools.service.preparation, members, ref)
            source = [job['request_id'], job['request'], job.get('execute_ids'), job.get('retry_of'),
                      [(i['cube_id'], i['source_stamp'], hashes.get(i['cube_id'])) for i in job['items']]]
            yield record('annotation', ref, job['status'], job['created_at'], source,
                         label='SAM 自动标注' if job['method']=='sam' else '超像素准备',
                         parent=job.get('retry_of'), request=request,
                         extra=f"（{counts['attempt']} 张{ '，重试' if job.get('retry_of') else ''}）")
        except INVALID:
            continue


def _adoptions(db, tools, project, kind):
    table, column = ('foreground_adoption','model_id') if kind=='foreground' else ('preprocess_adoption','source')
    for request, created, rev, letter, signature, source in db.execute(f"""SELECT a.request_id,r.created_at,
            a.revision,a.plan,a.configuration,a.{column} FROM {table} a JOIN agent_session_request r
            USING(session_id,request_id) WHERE a.session_id=? AND a.project_id=?
            ORDER BY a.rowid DESC LIMIT ?""", (tools.session_id, project, LIMIT)):
        if kind=='foreground' and not projects.owned(db,'experiment',source):
            continue
        if tools.work and source != 'image':
            continue
        if letter in ('A','B','C'):
            yield record(kind, request, 'adopted', created, [letter, signature, source],
                         revision=rev, request=request, extra=f'（{letter}）')


def _batches(db, tools):
    tasks = tools.tasks
    with tasks.lock:
        for task in reversed(list(tasks.receipts.values())):
            if task['owner_session_id'] != tools.session_id or task['owner_boot_id']!=tools.service.boot_id:
                continue
            grant = task['grant']
            ids = [m['cube_id'] for m in task['members']]
            if (grant.get('session_id')!=tools.session_id or grant.get('boot_id')!=tasks.boot_id
                    or grant.get('authorization_id')!=task['authorization_id']
                    or not set(ids)<=set(grant.get('cube_ids',()))):
                continue
            from .operation_observation import _cube
            for cube in ids:
                _cube(db,tools,cube)
            yield record('batch',task['task_id'],task['task_status'],task.get('accepted_at'),
                         [tasks.boot_id,task['authorization_id'],ids,task.get('retry_of'),task['started']],
                         cancel=task['cancel_requested'],parent=task.get('retry_of'),
                         request=task.get('source_request'),extra=f'（{len(ids)} 张）')


def inventory(tools, names, domain=''):
    from .operation_observation import operations
    with reading(tools) as (db, project):
        members = db.execute("""SELECT ordinal,cube_id,content_hash FROM agent_session_member
            WHERE session_id=? ORDER BY ordinal""", (tools.session_id,)).fetchall() if tools.work else []
        scope = digest([project, tools.session_id, tools.service.boot_id, tools.annotation_epoch,
                        tools.binding, members, sorted(names)])
        streams = []
        if SUMMARY in names and not tools.work:
            streams.extend(_experiments(db, tools, project, k) for k in ('training','study')
                           if not domain or domain == k)
        if INFERENCE in names and not tools.work and domain in ('','inference'):
            streams.append(_experiments(db, tools, project, 'inference'))
        if ANNOTATION in names and domain in ('','annotation'):
            streams.append(_annotations(db, tools, project))
        if TASKS in names and getattr(tools,'tasks',None) and domain in ('','annotation'):
            streams.append(_batches(db, tools))
        if TASKS in names:
            if 'modeling.training_task' in names and domain in ('','training'):
                streams.append(_experiments(db, tools, project, 'classification'))
            if domain in ('','operator','preprocess','operation'):
                streams.append(operations(db, tools, project))
            if 'preprocess.preview' in names and domain in ('','adoption'):
                streams.append(_adoptions(db, tools, project, 'adoption'))
            if INFERENCE in names and domain in ('','adoption'):
                streams.append(_adoptions(db, tools, project, 'foreground'))
        records = []
        for stream in streams:
            try:
                records.extend(stream)
            except INVALID:
                # A missing legacy projection cannot grant access or trigger a migration.
                continue
    return scope, sorted(records, key=lambda item: item.start, reverse=True)
