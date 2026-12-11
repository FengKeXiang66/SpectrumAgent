"""One durable preparation receipt and one serial worker for L1/L2 batches.

Preparation never accepts candidates or publishes an annotation version.
The legacy preparation worker remains the sole execution lane, including
single-image endpoints and conversation-triggered superpixel preparation.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from threading import RLock
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.agent.authorization import source_baseline
from .automatic import AutoStart, GENERATOR_VERSION
from .auto_model import AnnotationModel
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
        result = {k: deepcopy(v) for k, v in job.items() if k not in ('project_id', 'request', 'request_id')}
        result['items'] = [{k: v for k, v in row.items() if k not in ('source_hash', 'source_stamp')} for row in result['items']]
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
            child = self.automatic.read(job['current_cube_id'], job['current_auto_ref'])
            result['detail'] = {'phase': child.get('phase'), 'completed': child.get('completed'), 'total': child.get('total')}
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
        body = request.model_dump(mode='json')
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
            names = self.registry.display_names()
            items = [{'cube_id': identifier, 'display_name': names.get(identifier, '样品'), 'status': 'pending',
                      'source_stamp': [list(s) for s in source_baseline(self.registry, identifier)],
                      'source_hash': None, 'error': None}
                     for identifier in ids]
            job = {'job_ref': 'p-'+uuid4().hex, 'project_id': project, 'request_id': str(request.request_id),
                   'request': body, 'method': request.method, 'status': 'queued', 'items': items,
                   'current_cube_id': None, 'current_auto_ref': None, 'created_at': now(), 'error': None}
            job['model_hash'] = (self.automatic.archive.model_metadata(request.sam.model_id)['sha256']
                                 if request.sam and request.sam.model_id else None)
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

    def retry(self, cube, reference):
        with self.lock, connect_database(self.paths.database) as db:
            project = self._project(cube); job = self._load(project, reference)
            if db.execute("SELECT 1 FROM annotation_preparation WHERE status IN ('queued','running','canceling') LIMIT 1").fetchone():
                raise DataError('PREPARATION_BUSY', '已有准备任务，请等待完成或停止后再重试')
            # Retain successful images and the exact original source/configuration snapshot.
            targets = [r for r in job['items'] if r['status'] != 'ready']
            if not targets:
                return self._public(job)
            for row in targets:
                row.update(status='pending', error=None)
            job.update(job_ref='p-'+uuid4().hex, request_id=str(uuid4()), retry_of=reference,
                       status='queued', error=None, current_cube_id=None, current_auto_ref=None, created_at=now())
            db.execute('INSERT INTO annotation_preparation VALUES (?,?,?,?,?)',
                       (job['job_ref'], project, job['request_id'], job['status'], packed(job)))
        self._submit(project, job['job_ref'])
        return self._public(job)

    def _sam(self, row, configuration, project, reference, model_hash=None):
        cube = row['cube_id']; auto = self.automatic
        request = AutoStart.model_validate(configuration)
        if request.model_id and auto.archive.model_metadata(request.model_id)['sha256'] != model_hash:
            raise DataError('AUTO_MODEL_CHANGED', '模型与本次准备快照不一致，请核查后重新开始')
        # Reuse only a matching source, generation configuration and model version.
        # Accepted/rejected candidates remain consumed; do not regenerate them on reopening.
        with auto.sam._lease(cube), auto.lock:
            old = auto._load(cube)
            config = request.model_dump(exclude={'revision'})
            if old and old['status'] == 'ready' and old['candidates'] and old.get('generator_version') == GENERATOR_VERSION and old['baseline'] == row['source_hash'] and (
                    {k: v for k, v in old['request'].items() if k != 'revision'} == config):
                model_ok = not request.model_id or AnnotationModel(auto.archive, request.model_id,
                    auto.labels(cube), request.class_mapping).metadata['sha256'] == old['model']['sha256']
                weight_hash = auto.sam.weight_hash
                if weight_hash is None and auto.sam.checkpoint().is_file():
                    digest = sha256()
                    with auto.sam.checkpoint().open('rb') as stream:
                        for chunk in iter(lambda: stream.read(1024*1024), b''): digest.update(chunk)
                    weight_hash = digest.hexdigest()
                weights_ok = weight_hash is not None and old.get('segmentation_model', {}).get('weight_hash') == weight_hash
                if model_ok and weights_ok:
                    return {'auto_job_ref': old['job_ref'], 'candidate_count': len(old['candidates']), 'covered_count': old.get('covered_count',0), 'action': 'reused'}
            request.revision = auto.sessions._state(cube).revision
            child = auto.start(cube, request, enqueue=False)['job_ref']
        with self.lock:
            job = self._load(project, reference)
            job['current_auto_ref'] = child; self._store(job)
            canceled = job['status'] == 'canceling'
        if canceled:
            auto.cancel(cube, child)
        auto._run(cube, child)  # Already on the sole preparation worker; never enqueue recursively.
        result = auto.read(cube, child)
        if result['status'] != 'ready':
            error = result.get('error') or {'code': 'AUTO_FAILED', 'detail': 'SAM 准备未完成'}
            raise DataError(error['code'], error['detail'])
        return {'auto_job_ref': child, 'candidate_count': len(result['candidates']), 'covered_count': result.get('covered_count',0), 'action': 'generated'}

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
                        retained = row['status'] == 'ready'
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
                                child = self.automatic.read(row['cube_id'], row['auto_job_ref'])
                                if child['status'] != 'ready': raise DataError('READY_INVALIDATED', '原候选已失效，请重新开始准备')
                                result = {'action': 'retained'}
                            else:
                                result = self._sam(row, job['request']['sam'], project, reference, job.get('model_hash'))
                        else:
                            member = {'cube_id': row['cube_id'], 'content_hash': row['source_hash']}
                            result = self.batch._prepare_item(member, row['display_name'], retained=retained)
                            if result['status'] != 'ready':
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
