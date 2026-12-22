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
from spectrumagent.display.falsecolor import select_feature_bands
from spectrumagent.agent.authorization import source_baseline
from .automatic import AutoStart, StoredAutoStart
from . import schemes
from .draft import Input
from .engines.sam import packed, unpacked
from .engines.superpixels import algorithm_version
from .labels import now

ACTIVE = ('queued', 'running', 'canceling')
UUIDText = Annotated[str, Field(pattern=r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')]


class PrepareStart(Input):
    mode: Literal['folder_spectral'] | None = None
    request_id: UUIDText
    cube_ids: Annotated[list[UUIDText], Field(min_length=1, max_length=1000)]
    method: Literal['superpixels', 'sam']
    sam: AutoStart | None = None
    auto_bands: bool = False
    folder_batch: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')] | None = None
    single_object: bool = False
    inner_dark: bool = False
    scheme: dict | None = None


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
        if job['request'].get('inner_dark'):
            result['inner_dark'] = True
        private = ('source_hash', 'source_stamp', 'attempt_ref', 'ready_binding', 'scheme_input')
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
        if request.auto_bands and not request.sam:
            raise DataError('INVALID_REQUEST', '仅 SAM 自动标注支持自动伪彩')
        if request.inner_dark and not request.single_object:
            raise DataError('INVALID_REQUEST', '亮环内暗区识别需要启用单目标目录赋类')
        if request.scheme is not None and (request.inner_dark or not request.sam or request.sam.resegment):
            raise DataError('SCHEME_INVALID', '请在自动标注中选用一种方案，不能与旧选区开关或重新分割同时使用')
        if request.single_object and not request.folder_batch:
            raise DataError('INVALID_REQUEST', '单目标目录赋类需要已确认的目录关联')
        if request.mode:
            if (not request.folder_batch or not request.sam or not request.sam.reference_id
                    or request.sam.model_id or request.sam.class_mapping or request.sam.resegment):
                raise DataError('INVALID_REQUEST', '文件夹＋光谱辅助需要目录批次和项目参考轮次，不支持联合模型或重新分割')
        elif request.folder_batch and (not request.sam or request.sam.reference_id or request.sam.model_id
                                     or request.sam.resegment):
            raise DataError('INVALID_REQUEST', '目录预填只能生成或复用普通候选')
        body = request.model_dump(mode='json')
        plan = None
        if request.sam:
            source = schemes.source_for(request.sam, folder=bool(request.folder_batch), combined=bool(request.mode))
            plan = (schemes.freeze(request.scheme, source) if request.scheme is not None else
                    schemes.preset(source) if request.inner_dark else schemes.template(source))
        for identifier in ids:
            dataset, _ = self.registry.get(identifier)  # All members must belong to the bound project.
            if request.sam and not request.auto_bands and not schemes.uses_index(plan):
                if max(request.sam.view.bands) >= dataset.shape[2]:
                    raise DataError('INVALID_BANDS', f'{dataset.name} 只有 {dataset.shape[2]} 个波段，请切换自动伪彩或调整手动波段')
        if not request.auto_bands:
            body.pop('auto_bands')
        # Preserve idempotency of pre-scheme clients and receipts. Even implicit
        # defaults have their resolved snapshot on the preparation itself.
        if request.scheme is None:
            body.pop('scheme')
        else:
            body['scheme'] = plan
        if not request.inner_dark:
            body.pop('inner_dark')
        if not request.single_object:
            body.pop('single_object')
        if not request.mode:
            body.pop('mode')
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
            library = None
            if request.sam and request.sam.reference_id:
                from .references import check_band_versions, load
                library = load(db, request.sam.reference_id)
                check_band_versions(db, library)
                if list(library['targets']) != ids:
                    raise DataError('REFERENCE_SCOPE','目标范围已变化，请重新预览')
            if request.mode:
                from . import folders, references
                folders.spectral_scope(db, project, request.folder_batch, ids, library)
                for identifier in ids:
                    references.check_start(db, identifier, library, request.sam.reference_id, None)
                    if not references.quick_target(self.automatic, db, identifier):
                        raise DataError('REFERENCE_SCOPE', '范围内已有草稿、核查记录或不可复用的轮廓，请重新选择剩余图片')
            elif request.folder_batch:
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
            if plan:
                job['scheme'] = plan
                if schemes.uses_index(plan):
                    if library and library.get('refinement') == 'slic-ring-v1':
                        raise DataError('SCHEME_INVALID', '请关闭 SAM 边缘修整，使用方案自己的提纯步骤')
                    for row in items:
                        member = row['cube_id']
                        ds, _ = self.registry.readable(member, raw=False, db=db)
                        row['scheme_input'] = schemes.bind(db, member, ds, None, plan, bool(library))
            if request.mode:
                job.update(mode=request.mode, folder_batch=request.folder_batch)
            # Quick preparation freezes directly. Keep the same warnings visible
            # in its receipt, including after a restart or a retry.
            if library and 'skipped' in library and (library['skipped'] or library['params']['reason']):
                job['reference_summary'] = dict(count=len(library['examples']), skipped=library['skipped'],
                                                reason=('光谱对照不足，单目标按目录赋类，光谱仅辅助核对。'
                                                        if request.single_object and library['params']['reason']
                                                        else library['params']['reason']))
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
                    or batch.get('request') != request or batch.get('scheme') != job.get('scheme')
                    or batch.get('model_hash') != job.get('model_hash')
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
                        or child.get('scheme_input') != row.get('scheme_input')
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
        extra = [batch['request']['mode'], batch['request']['folder_batch'], child.get('folder_check')] if batch['request'].get('mode') else []
        if batch['request'].get('single_object') or child.get('single_object'):
            extra.extend([batch['request'].get('single_object'), child.get('single_object')])
        if batch['request'].get('inner_dark') or child.get('inner_dark'):
            extra.extend([batch['request'].get('inner_dark'), child.get('inner_dark')])
        if batch.get('scheme'):
            extra.extend([batch['scheme'], child.get('scheme'), row.get('scheme_input'), child.get('scheme_input')])
        if batch['request'].get('auto_bands'):
            extra.append('auto_bands')
        return digest([*extra, batch['project_id'], batch['request']['request_id'], batch['request']['sam'],
                       row['cube_id'], row['source_stamp'], row['source_hash'],
                       child['job_ref'], child.get('reference_attempt'), child['request'], child.get('model'),
                       child.get('configuration_id'), child.get('search_key'), child.get('cache_key')])

    def _retained(self, batch, row):
        cube = row['cube_id']
        config = batch['request']['sam']
        token = config.get('reference_id')
        with self.automatic.lock:
            current = self.automatic._load(cube)
            # Switching contour methods can refresh a pending job in place.
            if (not current or current['status'] != 'ready' or current['job_ref'] != row['auto_job_ref']
                    or row.get('scheme_input') and current.get('scheme') != batch.get('scheme')
                    or batch.get('scheme') and row.get('scheme_input') != current.get('scheme_input')
                    or current.get('inner_dark', False) != batch['request'].get('inner_dark', False)):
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
                if current.get('scheme_input') and child.get('needs_refresh'):
                    raise DataError('READY_INVALIDATED', child['needs_refresh'])
                return {'action': 'retained'}
            issue = child.get('reference_issue') or child.get('folder_issue') or child.get('needs_refresh')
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
                from .references import check_band_versions, load
                library = load(db, token)
                check_band_versions(db, library)
                if job['request'].get('mode'):
                    from . import folders
                    folders.spectral_scope(db, project, job['request']['folder_batch'], job['request']['cube_ids'], library)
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
             folder_batch=None, mode=None, single_object=False, inner_dark=False, scheme=None, auto_bands=False):
        cube = row['cube_id']; auto = self.automatic
        dataset = auto.check_size(cube)
        request = AutoStart.model_validate(configuration)
        if auto_bands and not schemes.uses_index(scheme):
            request.view.bands = list(select_feature_bands(dataset, dataset.shape, dataset.wavelengths)[:3])
        if request.model_id and auto.archive.model_metadata(request.model_id)['sha256'] != model_hash:
            raise DataError('AUTO_MODEL_CHANGED', '模型与本次准备快照不一致，请核查后重新开始')
        with auto.sam._lease(cube), auto.sessions._lock, auto.lock:
            folder_check = None
            retry_empty = row.get('retry_empty', False)
            if not folder_batch and schemes.uses_index(scheme) and not row.get('attempt_ref'):
                from . import references
                with connect_database(self.paths.database) as db:
                    state = references.quick_state(auto, db, cube)
                    if state not in ('new', 'pending', 'retry'):
                        raise DataError('AUTO_RISK', '本图已有保存、核查记录或不可复用的候选，请选择剩余图片')
                    retry_empty = retry_empty or state == 'retry'
            if mode:
                from . import folders, references
                with connect_database(self.paths.database) as db:
                    folder_check = folders.spectral_hint(db, cube, folder_batch, row['source_hash'])
                    if not row.get('attempt_ref') and not references.quick_target(auto, db, cube):
                        raise DataError('REFERENCE_SCOPE', '已有核查进度或原始轮廓不可用，已保留原任务，请重新核对范围')
            elif folder_batch:
                from . import folders, references, review
                with connect_database(self.paths.database) as db:
                    info = folders.hint(db, cube, {'baseline': row['source_hash']})
                    state = references.quick_state(auto, db, cube)
                    retry_empty = state != 'pending'
                    if (not info or info['batch_id'] != folder_batch or info['reason']
                            or state not in ('new', 'pending', 'retry')):
                        raise folders.stale()
                    if state == 'pending':
                        # Folder suggestions are computed at read time. Do not replace
                        # previous contours, configuration, evidence or review history.
                        previous = review.latest(db, cube)
                        if previous['baseline'] != row['source_hash']:
                            raise folders.stale()
                        spectral_change = (schemes.uses_index(scheme) or schemes.uses_index(previous.get('scheme'))
                                           or inner_dark or previous.get('inner_dark'))
                        if (not spectral_change and not previous.get('folder_check') and not single_object
                                and not previous.get('single_object')):
                            return dict(auto_job_ref=previous['job_ref'], action='retained',
                                        candidate_count=len(previous['candidates']), reused_contours=True)
                        # Preserve a prior SAM search only for another SAM pass.
                        # Dark-region extraction uses the current trim and size settings.
                        if not spectral_change:
                            request = StoredAutoStart.model_validate(dict(previous['request'], reference_id=None, resegment=False,
                                                                    model_id=None, class_mapping={}))
            request.revision = auto.sessions._state(cube).revision
            child = auto.start(cube, request, enqueue=False, retry_empty=retry_empty,
                               preparation=reference, retry_of=row.get('attempt_ref', retry_of),
                               expected_joint=expected_joint, folder_check=folder_check, single_object=single_object,
                               inner_dark=inner_dark, scheme=scheme, scheme_input=row.get('scheme_input'),
                               directory=bool(folder_batch))['job_ref']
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
        if mode and (result.get('folder_issue') or result.get('reference_issue')):
            raise DataError('READY_INVALIDATED', result.get('folder_issue') or result['reference_issue'])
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
                                                   job['request'].get('folder_batch'), job['request'].get('mode'),
                                                   single_object=job['request'].get('single_object', False),
                                                   inner_dark=job['request'].get('inner_dark', False),
                                                   scheme=job.get('scheme'), auto_bands=job['request'].get('auto_bands', False))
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
