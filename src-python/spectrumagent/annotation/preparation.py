"""One durable preparation receipt and one serial worker for L1/L2 batches.

Preparation never accepts candidates or publishes an annotation version.
The legacy preparation worker remains the sole execution lane, including
single-image endpoints and conversation-triggered superpixel preparation.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import RLock
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.agent.authorization import source_baseline
from .automatic import AutoStart
from .draft import Input
from .engines.sam import packed, unpacked
from .engines.superpixels import algorithm_version
from .labels import now

ACTIVE = ('queued', 'running', 'canceling')
UUIDText = Annotated[str, Field(pattern=r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')]


class PrepareStart(Input):
    request_id: UUIDText
    cube_ids: Annotated[list[UUIDText], Field(min_length=1, max_length=1000)]
    method: Literal['superpixels', 'sam']
    sam: AutoStart | None = None
    folder_batch: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')] | None = None


class PrepareRead(Input):
    job_ref: Annotated[str, Field(pattern=r'^p-[a-f0-9]{32}$')] | None = None


class Preparation:
    def __init__(self, batch, automatic):
        self.batch, self.automatic = batch, automatic
        self.registry, self.paths = batch.registry, automatic.paths
        self.lock = RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='annotation-preparation-receipt')
        with connect_database(self.paths.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS annotation_preparation (
                ref TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                request_id TEXT NOT NULL, status TEXT NOT NULL, payload BLOB NOT NULL,
                UNIQUE(project_id, request_id))''')
            db.execute("UPDATE annotation_preparation SET status='interrupted' WHERE status IN ('queued','running','canceling')")

    def _project(self, cube):
        self.registry.get(cube)
        with connect_database(self.paths.database) as db:
            return projects.current(db)

    def _load(self, project, reference=None):
        with connect_database(self.paths.database) as db:
            row = db.execute('SELECT status,payload FROM annotation_preparation WHERE project_id=?' +
                (' AND ref=?' if reference else ' ORDER BY rowid DESC LIMIT 1'),
                (project, reference) if reference else (project,)).fetchone()
        if not row:
            if reference:
                raise DataError('PREPARATION_NOT_FOUND', '准备任务不存在或不属于当前项目')
            return None
        job = unpacked(row[1]); job['status'] = row[0]
        if job['method'] == 'sam':
            for item in job['items']:
                if item['status'] == 'ready' and item.get('candidate_count') == 0 and not item.get('covered_count'):
                    item['status'] = 'no_candidates'
        return job

    def _store(self, job):
        job['updated_at'] = now()
        with connect_database(self.paths.database) as db:
            db.execute('UPDATE annotation_preparation SET status=?,payload=? WHERE ref=?',
                       (job['status'], packed(job), job['job_ref']))

    @staticmethod
    def _public(job):
        if not job:
            return {'job_ref': None, 'status': 'empty', 'items': []}
        result = {k: deepcopy(v) for k, v in job.items() if k not in ('project_id', 'request', 'request_id', 'joint_signature')}
        private = ('source_hash', 'source_stamp', 'attempt_ref', 'ready_binding')
        result['items'] = [{k: v for k, v in row.items() if k not in private} for row in result['items']]
        result['ready_count'] = sum(r['status'] == 'ready' for r in job['items'])
        result['failed_count'] = sum(r['status'] == 'failed' for r in job['items'])
        result['empty_count'] = sum(r['status'] == 'no_candidates' for r in job['items'])
        result['processed_count'] = result['ready_count'] + result['failed_count'] + result['empty_count']
        result['total'] = len(job['items'])
        return result

    def read(self, cube, reference=None):
        with self.lock:
            job = self._load(self._project(cube), reference)
            result = self._public(job)
        # Search-point detail belongs to the same progress area, never a second bar.
        if job and job['status'] in ACTIVE and job.get('current_auto_ref'):
            # Only read the worker's latest frame. Do not re-run segmentation or classification.
            child = self.automatic._load(job['current_cube_id'], job['current_auto_ref'])
            result['detail'] = {'phase': child.get('phase'), 'completed': child.get('completed'), 'total': child.get('total')}
            frame = self.automatic.search_previews.get(job['current_auto_ref'])
            if frame and child['status'] == 'running' and frame[0] == child['completed']:
                result['detail']['search_png'] = frame[1]
        return result

    def start(self, cube, request):
        project = self._project(cube)
        ids = list(map(str, request.cube_ids))
        if len(set(ids)) != len(ids):
            raise DataError('INVALID_REQUEST', '准备范围不能包含重复图片')
        if (request.method == 'sam') != (request.sam is not None):
            raise DataError('INVALID_REQUEST', 'SAM 准备需要生成设置，超像素准备无需 SAM 设置')
        for identifier in ids:
            self.registry.get(identifier)  # All members must belong to the bound project.
        if request.folder_batch and (not request.sam or request.sam.reference_id or request.sam.model_id
                                     or request.sam.resegment):
            raise DataError('INVALID_REQUEST', '目录预填只能生成或复用普通候选')
        body = request.model_dump(mode='json')
        if not request.folder_batch:
            body.pop('folder_batch')
        with self.lock, connect_database(self.paths.database) as db:
            prior = db.execute('SELECT payload FROM annotation_preparation WHERE project_id=? AND request_id=?',
                               (project, str(request.request_id))).fetchone()
            if prior:
                old = unpacked(prior[0])
                if old['request'] != body:
                    raise DataError('IDEMPOTENCY_CONFLICT', '请求编号已用于另一准备范围或方法')
                return self._public(self._load(project, old['job_ref']))
            if db.execute("SELECT 1 FROM annotation_preparation WHERE status IN ('queued','running','canceling') LIMIT 1").fetchone():
                raise DataError('PREPARATION_BUSY', '已有准备任务，请等待完成或停止后再开始')
            if request.sam and request.sam.reference_id:
                from .references import load
                if list(load(db, request.sam.reference_id)['targets']) != ids:
                    raise DataError('REFERENCE_SCOPE','目标范围已变化，请重新预览')
            if request.folder_batch:
                members = {row[0] for row in db.execute('''SELECT i.cube_id FROM folder_item i
                    JOIN folder_batch b ON i.batch_id=b.id WHERE b.id=? AND b.project_id=?
                    AND b.undone IS NULL AND b.mode='prefill' AND i.same_class=1 AND i.live=1''',
                    (request.folder_batch, project))}
                if members != set(ids):
                    raise DataError('FOLDER_STALE', '目录批次或图片范围已变化，请重新核对')
            names = self.registry.display_names()
            items = [{'cube_id': identifier, 'display_name': names.get(identifier, '样品'), 'status': 'pending',
                      'source_stamp': [list(s) for s in source_baseline(self.registry, identifier)],
                      'source_hash': None, 'error': None}
                     for identifier in ids]
            job = {'job_ref': 'p-'+uuid4().hex, 'project_id': project, 'request_id': str(request.request_id),
                   'request': body, 'method': request.method, 'status': 'queued', 'items': items,
                   'current_cube_id': None, 'current_auto_ref': None, 'created_at': now(), 'error': None}
            job['model_hash'] = None
            if request.sam and request.sam.model_id:
                meta = self.automatic.archive.model_metadata(request.sam.model_id)
                job['model_hash'] = meta['sha256']
                if request.sam.reference_id:
                    from .auto_model import joint_signature
                    job['joint_signature'] = joint_signature(db, request.sam.model_id, request.sam.class_mapping, meta)
            db.execute('INSERT INTO annotation_preparation VALUES (?,?,?,?,?)',
                       (job['job_ref'], project, str(request.request_id), 'queued', packed(job)))
        self._submit(project, job['job_ref'])
        return self._public(job)

    def _submit(self, project, ref):
        def execute():
            try:
                tasks = getattr(self.batch.engine, 'preparation_tasks', None)
                operation = lambda: self._execute(project, ref)
                return tasks.run_sync(operation) if tasks else operation()
            except Exception as error:
                self._fail(project, ref, error)
        self.executor.submit(projects.worker(execute))

    def cancel(self, cube, reference):
        with self.lock:
            project = self._project(cube); job = self._load(project, reference)
            if job['status'] in ACTIVE:
                job['status'] = 'canceling'; self._store(job)
                if job.get('current_auto_ref'):
                    self.automatic.cancel(job['current_cube_id'], job['current_auto_ref'])
            return self._public(job)

    @staticmethod
    def _has_result(row):
        # A validation failure changes status, not the successful attempt.
        # An empty search also has an auto_job_ref but must remain retryable.
        return bool(row.get('auto_job_ref') and (row.get('candidate_count') or row.get('covered_count')))

    @classmethod
    def _check_attempts(cls, db, job):
        """Follow this project's consecutive receipts back to the original request."""
        def invalid():
            raise DataError('REFERENCE_INVALID', '逐图重试记录不连续，请重新核对范围')

        project = projects.current(db)
        request = job['request']
        ids = request['cube_ids']
        # Reference retries must extend the latest batch. Iterating in database
        # order also prevents cycles, jumping over an attempt or grafting a branch.
        records = db.execute('''SELECT ref,request_id,payload FROM annotation_preparation
                                WHERE project_id=? ORDER BY rowid DESC''', (project,))
        expected = job['job_ref']
        newer = None
        for ref, request_id, payload in records:
            batch = unpacked(payload)
            if (ref != expected or batch.get('job_ref') != ref or batch.get('project_id') != project
                    or batch.get('request_id') != request_id or batch.get('method') != 'sam'
                    or batch.get('request') != request or batch.get('model_hash') != job.get('model_hash')
                    or batch.get('joint_signature') != job.get('joint_signature')
                    or [r.get('cube_id') for r in batch['items']] != ids):
                invalid()
            expected = batch.get('retry_of')
            for i, row in enumerate(batch['items']):
                attempt = row.get('attempt_ref')
                success = cls._has_result(row)
                if ('ready_binding' in row and not success) or (
                        row['status'] == 'ready' and (not row.get('auto_job_ref') or not attempt)):
                    invalid()
                if success and (not attempt or not row.get('source_hash')
                                or attempt == ref and row['status'] != 'ready'):
                    invalid()
                if not expected and attempt and attempt != ref:
                    invalid()
                if newer is None:
                    continue
                child = newer['items'][i]
                if (child.get('source_stamp') != row.get('source_stamp')
                        or (row.get('source_hash') and child.get('source_hash') != row['source_hash'])):
                    invalid()
                # Only actual execution can advance an attempt. Success is
                # read-only for every subsequent retry, including skipped rows.
                if not success and child.get('attempt_ref') == newer['job_ref']:
                    continue
                if (success != cls._has_result(child) or any(child.get(k) != row.get(k)
                        for k in ('attempt_ref', 'auto_job_ref', 'ready_binding'))):
                    invalid()
            if not expected:
                if request_id != request['request_id']:
                    invalid()
                return
            newer = batch
        invalid()

    @staticmethod
    def _binding(batch, row, child):
        """Bind the effective search (possibly inherited on refresh), never mutable review data."""
        from .references import digest
        return digest([batch['project_id'], batch['request']['request_id'], batch['request']['sam'],
                       row['cube_id'], row['source_stamp'], row['source_hash'],
                       child['job_ref'], child.get('reference_attempt'), child['request'], child.get('model'),
                       child.get('configuration_id'), child.get('search_key'), child.get('cache_key')])

    def _retained(self, batch, row):
        cube = row['cube_id']
        config = batch['request']['sam']
        token = config.get('reference_id')
        with self.automatic.lock:
            current = self.automatic._load(cube)
            if (not current or current['status'] != 'ready' or current['job_ref'] != row['auto_job_ref']):
                raise DataError('READY_INVALIDATED', '原候选已失效，请重新核对范围')
            if token:
                model = current.get('model') or {}
                actual = current['request']
                # Older receipts have no binding. Only accept them when the
                # original configuration can be reconstructed without guessing.
                if 'ready_binding' in row:
                    matches = row['ready_binding'] == self._binding(batch, row, current)
                else:
                    matches = dict(actual, revision=config['revision']) == config
                if (current['cube_id'] != cube or current.get('error') or current.get('retry_digest')
                        or not matches
                        or current.get('reference_attempt') != [row.get('attempt_ref'), token]
                        or current.get('baseline') != row['source_hash'] or current.get('source_hash') != row['source_hash']
                        or any(actual.get(k) != config.get(k) for k in ('reference_id', 'model_id', 'class_mapping'))
                        or model.get('sha256') != batch.get('model_hash')
                        or model.get('joint_signature') != batch.get('joint_signature')):
                    raise DataError('REFERENCE_INVALID', '原任务与准备记录不一致，请重新核对范围')
            # The normal review read checks the frozen round, source, permissions,
            # confirmed examples, library and live archive, without writing a draft.
            child = self.automatic.read(cube)
            if not token:
                return {'action': 'retained'}
            issue = child.get('reference_issue') or child.get('needs_refresh')
            if issue or not (child['candidates'] or child.get('covered_count')):
                raise DataError('READY_INVALIDATED', issue or '原候选已失效，请重新核对范围')
            return dict(action='retained', candidate_count=len(child['candidates']),
                        covered_count=child.get('covered_count', 0), statistics=child.get('statistics'))

    def retry(self, cube, reference):
        with self.lock, connect_database(self.paths.database) as db:
            project = self._project(cube); job = self._load(project, reference)
            if db.execute("SELECT 1 FROM annotation_preparation WHERE status IN ('queued','running','canceling') LIMIT 1").fetchone():
                raise DataError('PREPARATION_BUSY', '已有准备任务，请等待完成或停止后再重试')
            token = (job['request'].get('sam') or {}).get('reference_id')
            if not token and (job.get('joint_signature') or any(
                    r.get('attempt_ref') or 'ready_binding' in r for r in job['items'])):
                raise DataError('REFERENCE_INVALID', '准备记录缺少参考轮次，请重新核对范围')
            if token:
                if self._load(project)['job_ref'] != reference or job['job_ref'] != reference:
                    raise DataError('REFERENCE_INVALID', '已有更新的准备任务，请重新核对范围')
                self._check_attempts(db, job)
            # Retain successful images and the exact original source/configuration snapshot.
            targets = [r for r in job['items'] if r['status'] != 'ready']
            if not targets:
                return self._public(job)
            for row in targets:
                # A stop before this image runs must not consume its pending search.
                row.update(retry_empty=row['status']=='no_candidates' or row.get('retry_empty', False),
                           status='pending', error=None)
            job.update(job_ref='p-'+uuid4().hex, request_id=str(uuid4()), retry_of=reference,
                       status='queued', error=None, current_cube_id=None, current_auto_ref=None, created_at=now())
            db.execute('INSERT INTO annotation_preparation VALUES (?,?,?,?,?)',
                       (job['job_ref'], project, job['request_id'], job['status'], packed(job)))
        self._submit(project, job['job_ref'])
        return self._public(job)

    def _sam(self, row, configuration, project, reference, model_hash=None, retry_of=None, expected_joint=None,
             folder_batch=None):
        cube = row['cube_id']; auto = self.automatic
        auto.check_size(cube)
        request = AutoStart.model_validate(configuration)
        if request.model_id and auto.archive.model_metadata(request.model_id)['sha256'] != model_hash:
            raise DataError('AUTO_MODEL_CHANGED', '模型与本次准备快照不一致，请核查后重新开始')
        with auto.sam._lease(cube), auto.sessions._lock, auto.lock:
            if folder_batch:
                from . import folders, references, review
                with connect_database(self.paths.database) as db:
                    info = folders.hint(db, cube, {'baseline': row['source_hash']})
                    state = references.quick_state(auto, db, cube)
                    if (not info or info['batch_id'] != folder_batch or info['reason']
                            or state not in ('new', 'pending', 'retry')):
                        raise folders.stale()
                    if state == 'pending':
                        # Folder suggestions are computed at read time. Do not replace
                        # previous contours, configuration, evidence or review history.
                        previous = review.latest(db, cube)
                        if previous['baseline'] != row['source_hash']:
                            raise folders.stale()
                        return dict(auto_job_ref=previous['job_ref'], action='retained',
                                    candidate_count=len(previous['candidates']), reused_contours=True)
            request.revision = auto.sessions._state(cube).revision
            child = auto.start(cube, request, enqueue=False, retry_empty=row.get('retry_empty', False) or bool(folder_batch),
                               preparation=reference, retry_of=row.get('attempt_ref', retry_of),
                               expected_joint=expected_joint)['job_ref']
        with self.lock:
            job = self._load(project, reference)
            # Only advance after the automatic job has actually been admitted.
            # This survives cancellation, restart and any number of skipped retries.
            item = next(r for r in job['items'] if r['cube_id']==cube)
            if request.reference_id:
                item['attempt_ref'] = reference
            item.pop('retry_empty', None)
            job['current_auto_ref'] = child
            self._store(job)
            canceled = job['status'] == 'canceling'
        if canceled:
            auto.cancel(cube, child)
        auto._run(cube, child)  # Already on the sole preparation worker; never enqueue recursively.
        result = auto.read(cube, child)
        if result['status'] != 'ready' or result.get('error'):
            error = result.get('error') or {'code': 'AUTO_FAILED', 'detail': 'SAM 准备未完成'}
            raise DataError(error['code'], error['detail'])
        receipt = dict(auto_job_ref=child, candidate_count=len(result['candidates']),
                       covered_count=result.get('covered_count', 0), action=result.get('refresh_action', 'generated'),
                       statistics=result.get('statistics'), reused_contours=result.get('reused_contours', False),
                       cache_notice=result.get('cache_notice'))
        if request.reference_id and self._has_result(receipt):
            current = auto._load(cube)
            if (not current or current['job_ref'] != child or current['status'] != 'ready'
                    or current.get('reference_attempt') != [reference, request.reference_id]):
                raise DataError('REFERENCE_INVALID', '候选已更新，请重新核对范围')
            receipt['ready_binding'] = self._binding(job, row, current)
        return receipt

    def _execute(self, project, reference):
        try:
            with projects.activity(self.paths.database, project), self.registry.recycle.coordinator.job():
                with self.lock:
                    job = self._load(project, reference)
                    if job['status'] != 'canceling': job['status'] = 'running'
                    self._store(job)
                for index in range(len(job['items'])):
                    with self.lock:
                        job = self._load(project, reference)
                        if job['status'] == 'canceling': break
                        row = job['items'][index]
                        token = (job['request'].get('sam') or {}).get('reference_id')
                        retained = row['status'] == 'ready' or bool(token and self._has_result(row))
                        if not retained: row['status'] = 'processing'
                        job.update(current_cube_id=row['cube_id'], current_auto_ref=None); self._store(job)
                    try:
                        # Capture cheap file identities at admission; stream full hashes
                        # on the worker so a large batch does not time out its start call.
                        if [list(s) for s in source_baseline(self.registry, row['cube_id'])] != row.get('source_stamp'):
                            raise DataError('SOURCE_CHANGED', '源数据与准备范围快照不一致，请核查后重新开始')
                        digest, signature = self.batch.engine.source_identity(row['cube_id'], full=True)
                        if ([list(s) for s in signature] != row['source_stamp']
                                or row['source_hash'] is not None and digest != row['source_hash']):
                            raise DataError('SOURCE_CHANGED', '源数据与准备范围快照不一致，请核查后重新开始')
                        row['source_hash'] = digest
                        with self.lock:
                            current = self._load(project, reference)
                            current['items'][index]['source_hash'] = digest; self._store(current)
                        if job['method'] == 'sam':
                            if retained:
                                result = self._retained(job, row)
                            else:
                                result = self._sam(row, job['request']['sam'], project, reference, job.get('model_hash'), job.get('retry_of'), job.get('joint_signature'),
                                                   job['request'].get('folder_batch'))
                        else:
                            member = {'cube_id': row['cube_id'], 'content_hash': row['source_hash']}
                            result = self.batch._prepare_item(member, row['display_name'], retained=retained)
                            if result['status'] != 'ready' or result.get('error'):
                                raise DataError(result.get('error_code') or 'PREPARE_FAILED', result.get('detail') or '超像素准备失败')
                            result = {'action': result['action'], 'superpixel_count': result['superpixel_count'], 'algorithm_version': algorithm_version()}
                        update = {'status': 'ready', 'error': None, **result}
                        if job['method'] == 'sam' and result.get('candidate_count') == 0 and not result.get('covered_count'):
                            update['status'] = 'no_candidates'
                    except Exception as error:
                        update = {'status': 'failed', 'error': {'code': getattr(error, 'code', 'PREPARE_FAILED'),
                            'detail': error.as_dict()['detail'] if isinstance(error, DataError) else '本图准备失败，可单独重试'}}
                        if getattr(error, 'code', '') == 'AUTO_CANCELED': update = {'status': 'not_attempted', 'error': None}
                    with self.lock:
                        job = self._load(project, reference)
                        job['items'][index].update(update); self._store(job)
                with self.lock:
                    job = self._load(project, reference)
                    canceled = job['status'] == 'canceling'
                    for row in job['items']:
                        if row['status'] in ('pending', 'processing'): row['status'] = 'not_attempted'
                    job.update(status='canceled' if canceled else 'completed', current_cube_id=None, current_auto_ref=None)
                    self._store(job)
        except Exception as error:
            self._fail(project, reference, error)

    def _fail(self, project, reference, error):
        with self.lock:
            job = self._load(project, reference)
            job.update(status='failed', current_cube_id=None, current_auto_ref=None,
                       error={'code': getattr(error, 'code', 'PREPARE_FAILED'), 'detail': '准备任务中断，已完成结果保留，可重试未就绪项'})
            self._store(job)
