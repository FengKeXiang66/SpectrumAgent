"""One durable preparation receipt and one serial worker for L1/L2 batches.

Preparation never accepts candidates or publishes an annotation version.
The legacy preparation worker remains the sole execution lane, including
single-image endpoints and conversation-triggered superpixel preparation.
"""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import json
from copy import deepcopy
from threading import RLock
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StrictBool

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.agent.authorization import source_baseline
from spectrumagent.display.falsecolor import select_feature_bands
from .automatic import AutoStart, StoredAutoStart
from . import schemes
from .draft import Input
from .engines.sam import packed, unpacked
from .engines.superpixels import algorithm_version
from .labels import now

ACTIVE = ('queued', 'running', 'canceling')
UUIDText = Annotated[str, Field(pattern=r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')]


class PrepareStart(Input):
    mode: Literal['folder_spectral', 'expected'] | None = None
    request_id: UUIDText
    cube_ids: Annotated[list[UUIDText], Field(min_length=1, max_length=1000)]
    method: Literal['superpixels', 'sam']
    sam: AutoStart | None = None
    auto_bands: StrictBool = False
    resegment_from: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    folder_batch: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')] | None = None
    single_object: bool = False
    inner_dark: bool = False
    scheme: dict | None = None


class PrepareRead(Input):
    job_ref: Annotated[str, Field(pattern=r'^p-[a-f0-9]{32}$')] | None = None


class PrepareOne(PrepareRead):
    target_id: UUIDText


class Preparation:
    def __init__(self, batch, automatic, *, recover=True):
        self.batch, self.automatic = batch, automatic
        self.registry, self.paths = batch.registry, automatic.paths
        self.lock = RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='annotation-preparation-receipt')
        with connect_database(self.paths.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS annotation_preparation (
                ref TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                request_id TEXT NOT NULL, status TEXT NOT NULL, payload BLOB NOT NULL,
                UNIQUE(project_id, request_id))''')
            fields = {row[1] for row in db.execute('PRAGMA table_info(annotation_preparation)')}
            for field in ('owner_session','source_request','progress'):
                if field not in fields:
                    db.execute('ALTER TABLE annotation_preparation ADD COLUMN '+field+' TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS preparation_owner ON annotation_preparation(project_id,owner_session)')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS preparation_message
                          ON annotation_preparation(owner_session,source_request)
                          WHERE owner_session IS NOT NULL AND source_request IS NOT NULL''')
            if recover:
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
        return self.decode(row[0], row[1])

    @staticmethod
    def decode(status, payload):
        """Use the same item states for a receipt and its read-only projections."""
        job = unpacked(payload)
        job['status'] = status
        if job['method'] == 'sam':
            for item in job['items']:
                if item['status'] == 'ready' and item.get('candidate_count') == 0 and not item.get('covered_count'):
                    item['status'] = 'no_candidates'
        return job

    def _store(self, job):
        job['updated_at'] = now()
        with connect_database(self.paths.database) as db:
            db.execute('UPDATE annotation_preparation SET status=?,payload=?,progress=? WHERE ref=?',
                       (job['status'], packed(job), self._progress(job), job['job_ref']))

    @staticmethod
    def _progress(job):
        scope = set(job.get('execute_ids', job['request']['cube_ids']))
        processed = [r for r in job['items'] if r['cube_id'] in scope
                     and r['status'] in ('ready','no_candidates') and 'reused_contours' in r]
        counts = Counter(r['status'] for r in job['items'])
        done = sum(r['cube_id'] in scope and r['status'] in ('ready','failed','no_candidates') for r in job['items'])
        phase = '准备图片' if not job.get('current_auto_ref') else '生成候选及核对证据'
        errors = Counter((r.get('error') or {}).get('code','PREPARE_FAILED') for r in job['items'] if r['status']=='failed')
        if job.get('error'):
            errors[job['error']['code']] += 1
        return json.dumps(dict(job_ref=job['job_ref'],scheme=(job.get('scheme') or {}).get('name','超像素'),
            total=len(job['items']),attempt=len(scope),done=done,ready=counts['ready'],failed=counts['failed'],
            empty=counts['no_candidates'],pending=counts['pending']+counts['processing']+counts['not_attempted'],
            untouched=counts['not_attempted'],canceled=counts['canceled'],phase=phase,
            reused=sum(r['reused_contours'] is True for r in processed),
            computed=sum(r['reused_contours'] is False for r in processed),
            protected=job.get('protected_count',0),description=job.get('description',''),errors=dict(errors.most_common(4)),
            operation=job.get('operation','start'),updated=job.get('updated_at',job['created_at'])),ensure_ascii=False)

    def _insert(self, db, job, owner, source_request):
        from spectrumagent.execution_owner import EXECUTOR
        from spectrumagent.agent.goals import enqueue
        enqueue(db, job['job_ref'], 'preparation')
        job['_executor'] = EXECUTOR
        db.execute('''INSERT INTO annotation_preparation
            (ref,project_id,request_id,status,payload,owner_session,source_request,progress) VALUES (?,?,?,?,?,?,?,?)''',
            (job['job_ref'],job['project_id'],job['request_id'],job['status'],packed(job),owner,source_request,self._progress(job)))

    def _owned(self, db, owner, reference=None, request_id=None, source_request=None):
        from .progress import owned_progress_in
        return owned_progress_in(db, owner, reference, request_id, source_request)

    @staticmethod
    def _public(job):
        if not job:
            return {'job_ref': None, 'status': 'empty', 'items': []}
        result = {k: deepcopy(v) for k, v in job.items() if k not in (
              'project_id', 'request', 'request_id', 'joint_signature','declaration','execute_ids','_executor')}
        if job['request'].get('inner_dark'):
            result['inner_dark'] = True
        private = ('source_hash', 'source_stamp', 'attempt_ref', 'ready_binding', 'scheme_input', 'binding_input',
                   'workbench_proof','workbench_retry','admission','attempt_guard','attempt_job_ref','attempt_state','view','retry_empty','resegment_from')
        result['items'] = [{k: v for k, v in row.items() if k not in private} for row in result['items']]
        if job.get('execute_ids') and job.get('retry_of'):
            result['attempt_count'] = len(job['execute_ids'])
        if job['request'].get('folder_batch'):
            result['by_folder'] = True
        result['dialogue_owned'] = any(r.get('admission') for r in job['items'])
        for public, row in zip(result['items'], job['items']):
            if row.get('workbench_proof') and not Preparation._has_result(row):
                public['retry_single'] = True
        result['ready_count'] = sum(r['status'] == 'ready' for r in job['items'])
        result['failed_count'] = sum(r['status'] == 'failed' for r in job['items'])
        result['empty_count'] = sum(r['status'] == 'no_candidates' for r in job['items'])
        result['processed_count'] = result['ready_count'] + result['failed_count'] + result['empty_count']
        result['total'] = len(job['items'])
        return result

    def read(self, cube, reference=None, *, owner=None, request_id=None, source_request=None):
        if owner:
            # Summary and receipt commit together. No worker lock, payload
            # decompression, model I/O, reference verification or search frame.
            with connect_database(self.paths.database) as db:
                return self._owned(db,owner,reference,request_id,source_request)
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

    def start(self, cube, request, *, admission=None, guard=None):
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
        if request.scheme is not None and (request.inner_dark or not request.sam or (request.sam.resegment and not request.resegment_from)):
            raise DataError('SCHEME_INVALID', '请在自动标注中选用一种方案，不能与旧选区开关或重新分割同时使用')
        mapped = request.mode == 'expected'
        transfer = bool(admission and all('isolation' in m and m['mode']==request.mode
                        for m in admission['members'].values()))
        if request.resegment_from and (ids != [str(cube)] or not request.sam or not request.sam.resegment
                                       or request.mode or request.sam.reference_id or admission):
            raise DataError('INVALID_REQUEST', '确认重新分割仅适用于当前单张图片的 SAM 搜索')
        if request.single_object and not (mapped or request.folder_batch):
            raise DataError('INVALID_REQUEST', '单目标目录赋类需要已确认的目录关联')
        if request.mode:
            if (mapped == bool(request.folder_batch) or not request.sam
                    or request.sam.image_label_id or request.sam.resegment and not (transfer and mapped)):
                raise DataError('INVALID_REQUEST', '文件夹光谱模式需要目录批次，请使用已确认的目录关联')
        elif request.folder_batch and (not request.sam or request.sam.reference_id or request.sam.image_label_id
                                     or (request.sam.resegment and not request.resegment_from)):
            raise DataError('INVALID_REQUEST', '目录预填只能生成或复用普通候选')
        body = request.model_dump(mode='json')
        if not request.resegment_from:
            body.pop('resegment_from')
        if not request.auto_bands:
            body.pop('auto_bands')
        plan = None
        if request.sam:
            source = schemes.source_for(request.sam, folder=bool(request.folder_batch), combined=bool(request.mode))
            plan = (schemes.freeze(request.scheme, source) if request.scheme is not None else
                    schemes.preset(source) if request.inner_dark else schemes.template(source))
        purify = schemes.purification(plan)
        for identifier in ids:
            dataset, _ = self.registry.get(identifier)  # All members must belong to the bound project.
            if request.sam and not request.auto_bands and not admission and not schemes.uses_index(plan):
                if max(request.sam.view.bands) >= dataset.shape[2]:
                    raise DataError('INVALID_BANDS', f'{dataset.name} 只有 {dataset.shape[2]} 个波段，请切换自动伪彩或调整手动波段')
        if request.sam and request.sam.reference_id and not purify:
            raise DataError('REFERENCE_SCOPE', '仅光谱提纯可使用项目参考样本')
        if purify and purify['source'] == 'brush' and ids != [purify['cube_id']]:
            raise DataError('SCHEME_INVALID', '目标笔画仅适用于绘制笔画的当前图片')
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
            prior = db.execute('SELECT payload,owner_session FROM annotation_preparation WHERE project_id=? AND request_id=?',
                               (project, str(request.request_id))).fetchone()
            if prior:
                old = unpacked(prior[0])
                if (old['request'] != body or old.get('retry_of') or prior[1] != (admission or {}).get('owner')
                        or admission and (old.get('declaration') != admission.get('declaration')
                            or old.get('operation') != admission['operation']
                            or {r['cube_id']:r.get('admission') for r in old['items']} != admission['members'])):
                    raise DataError('IDEMPOTENCY_CONFLICT', '请求编号已用于另一准备范围或方法')
                return self._public(self._load(project, old['job_ref']))
            if db.execute("SELECT 1 FROM annotation_preparation WHERE status IN ('queued','running','canceling') LIMIT 1").fetchone():
                raise DataError('PREPARATION_BUSY', '已有准备任务，请等待完成或停止后再开始')
            db.execute('BEGIN')
            library = None
            binding_inputs = {}
            retry_targets = set()
            if request.resegment_from:
                from .references import require_rescan
                rescan = require_rescan(self.automatic, db, ids[0], request.resegment_from,
                                         request.folder_batch, request.sam.image_label_id)
                if request.scheme is not None or rescan.get('index_scheme'):
                    if not schemes.uses_index(plan) or rescan.get('index_scheme') != plan:
                        raise DataError('AUTO_RISK', '请使用原光谱方案恢复本图')
            if request.sam and request.sam.reference_id:
                from .references import check_band_versions, load
                library = load(db, request.sam.reference_id)
                check_band_versions(db, library)
                if list(library['targets']) != ids:
                    raise DataError('REFERENCE_SCOPE','目标范围已变化，请重新预览')
            if request.mode:
                from . import folders, references
                from . import class_binding
                binding_inputs = class_binding.scope(db, ids, request.mode, request.folder_batch,
                                                       library, purify)
                # An empty search has no contours to reuse. Only a new, explicitly
                # selected folder run without a reference round can search again.
                allow_empty = request.mode == folders.SPECTRAL and not admission and not library
                for identifier in ids:
                    if library:
                        references.check_start(db, identifier, library, request.sam.reference_id, None)
                    state = references.quick_state(self.automatic, db, identifier)
                    if allow_empty and state == 'retry':
                        retry_targets.add(identifier)
                    elif state not in ('new', 'pending'):
                        raise DataError('REFERENCE_SCOPE', '范围内已有草稿、核查记录或不可复用的轮廓，请重新选择剩余图片')
            elif request.folder_batch:
                members = {row[0] for row in db.execute('''SELECT i.cube_id FROM folder_item i
                    JOIN folder_batch b ON i.batch_id=b.id WHERE b.id=? AND b.project_id=?
                    AND b.undone IS NULL AND b.mode='prefill' AND i.same_class=1 AND i.live=1''',
                    (request.folder_batch, project))}
                if not set(ids) <= members or (not request.resegment_from and members != set(ids)):
                    raise DataError('FOLDER_STALE', '目录批次或图片范围已变化，请重新核对')
            if request.method == 'sam' and not mapped:
                from . import class_binding
                checked = {}
                for identifier in ids:
                    item = class_binding.mapping(db, identifier, checked)
                    if item and not class_binding.available(item):
                        raise DataError('FOLDER_STALE', '范围内有已跳过或失效的映射，请刷新处理范围')
            targets = {}
            if request.sam:
                from . import image_class
                for identifier in ids:
                    expected = (binding_inputs.get(identifier, {}).get('mapping') or {}) if mapped else None
                    if mapped and not expected.get('label_id'):
                        raise DataError('IMAGE_CLASS_REQUIRED', '范围内存在没有唯一类别的图片，请先排除或补充指定')
                    if request.folder_batch:
                        linked = db.execute('SELECT label_id FROM folder_item WHERE cube_id=? AND batch_id=? AND live=1',
                                            (identifier, request.folder_batch)).fetchone()
                        if not linked:
                            raise DataError('FOLDER_STALE', '图片目录关联已失效')
                        expected = {'label_id': linked[0]}
                    selected = admission['members'][identifier]['label'] if transfer else request.sam.image_label_id
                    targets[identifier] = image_class.target_for_start(
                        db, identifier, selected, expected, resegment=request.sam.resegment)
            names = self.registry.display_names()
            items = [{'cube_id': identifier, 'display_name': names.get(identifier, '样品'), 'status': 'pending',
                      **({'resegment_from': request.resegment_from} if request.resegment_from else {}),
                      'source_stamp': [list(s) for s in source_baseline(self.registry, identifier)],
                      'source_hash': None, 'error': None,
                      **({'image_label_id': targets[identifier]} if targets else {}),
                      **({'retry_empty': True} if identifier in retry_targets else {}),
                      **({'binding_input':binding_inputs[identifier]} if binding_inputs else {})}
                     for identifier in ids]
            job = {'job_ref': 'p-'+uuid4().hex, 'project_id': project, 'request_id': str(request.request_id),
                   'request': body, 'method': request.method, 'status': 'queued', 'items': items,
                   'current_cube_id': None, 'current_auto_ref': None, 'created_at': now(), 'error': None}
            if plan:
                job['scheme'] = plan
                if schemes.uses_index(plan) or purify:
                    if library and not purify and library.get('refinement') == 'slic-ring-v1':
                        raise DataError('SCHEME_INVALID', '请关闭 SAM 边缘修整，使用方案自己的提纯步骤')
                    for row in items:
                        member = row['cube_id']
                        ds, _ = self.registry.readable(member, raw=False, db=db)
                        schemes.check_brush_context(db, self.automatic.sessions, project, member, purify)
                        row['scheme_input'] = schemes.bind(db, member, ds, None, plan, bool(library))
            if request.mode:
                job.update(mode=request.mode, folder_batch=request.folder_batch)
                job['binding_version'] = class_binding.VERSION
            # Quick preparation freezes directly. Keep the same warnings visible
            # in its receipt, including after a restart or a retry.
            if library and 'skipped' in library and (library['skipped'] or library['params']['reason']):
                job['reference_summary'] = dict(count=len(library['examples']), skipped=library['skipped'],
                                                reason=('光谱对照不足，单目标按目录赋类，光谱仅辅助核对。'
                                                        if request.single_object and library['params']['reason']
                                                        else library['params']['reason']))
            if admission:
                from .automatic_preflight import fingerprint
                if not guard or not admission.get('owner') or list(admission['members'])!=ids:
                    raise DataError('INVALID_REQUEST','实际执行成员与预览不一致')
                if request.sam.reference_id and not admission.get('declaration'):
                    raise DataError('REFERENCE_INVALID','请先确认实物独立性')
                guard(db)
                checked = {}
                job.update(operation=admission['operation'],protected_count=admission['protected'],description=admission['description'],
                           declaration=admission.get('declaration'),execute_ids=ids)
                for row in items:
                    snapshot = admission['members'][row['cube_id']]
                    if snapshot['stamp']!=row['source_stamp']:
                        raise DataError('SOURCE_CHANGED','来源在提交前发生变化，请重新预览')
                    if fingerprint(db,row['cube_id'],checked)!=snapshot['proof']:
                        raise DataError('AUTO_RISK','标注、映射或参考信息已更改，请重新预览')
                    row.update(admission=snapshot,source_hash=snapshot['hash'],view=snapshot['view'])
                guard(db)
            elif request.sam and not request.resegment_from:
                from .automatic_preflight import fingerprint
                checked = {}
                for row in items:
                    row['workbench_proof'] = fingerprint(db, row['cube_id'], checked)
            self._insert(db,job,(admission or {}).get('owner'),(admission or {}).get('source_request'))
        self._submit(project, job['job_ref'])
        return self._public(job)

    def _submit(self, project, ref):
        from backend.database import write_guard, guarded_by
        from spectrumagent.agent.goals import start_task
        binding = write_guard.get()

        def cancelled():
            return self._load(project,ref)['status']=='canceling'

        def operation():
            start_task(binding, ref, cancelled=cancelled)
            return self._execute(project, ref)

        def execute():
            with guarded_by(None):
                try:
                    start_task(binding, ref, claim=True, cancelled=cancelled)
                    tasks = getattr(self.batch.engine, 'preparation_tasks', None)
                    return tasks.run_sync(operation) if tasks else operation()
                except Exception as error:
                    self._fail(project, ref, error)
        try:
            self.executor.submit(projects.worker(execute))
        except Exception as error:
            self._fail(project,ref,error)

    def cancel(self, cube, reference, *, owner=None, guard=None):
        with self.lock:
            if owner:
                with connect_database(self.paths.database) as db:
                    current = self._owned(db,owner)
                    if not current or current['job_ref']!=reference or current['status'] not in ACTIVE or not guard:
                        raise DataError('PREPARATION_NOT_FOUND','本会话没有可停止的指定任务')
                    guard()
                    project = projects.current(db)
            else:
                project = self._project(cube)
            job = self._load(project, reference)
            if job['status'] in ACTIVE and job['status'] != 'canceling':
                from spectrumagent.execution_owner import EXECUTOR
                if job.get('_executor') != EXECUTOR:
                    raise DataError('PREPARATION_NOT_FOUND','当前引擎未持有这次准备任务，请核实原任务。')
                job['status'] = 'canceling'; self._store(job)
                child = job.get('current_auto_ref')
            else:
                child = None
        if child:
            try:
                self.automatic.cancel(job['current_cube_id'], child)
            except DataError:
                # The child may have finished between recording the stop and dispatch.
                if self.automatic._load(job['current_cube_id'],child)['status'] in ACTIVE:
                    raise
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
                    or [r.get('cube_id') for r in batch['items']] != ids):
                invalid()
            expected = batch.get('retry_of')
            execution = batch.get('execute_ids')
            if execution is not None:
                selected = set(execution)
                if (not execution or execution!=[c for c in ids if c in selected]
                        or not expected and execution!=ids):
                    invalid()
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
                if (child.get('image_label_id') != row.get('image_label_id')
                        or child.get('admission') != row.get('admission') or child.get('view')!=row.get('view')
                        or child.get('binding_input') != row.get('binding_input')
                        or child.get('source_stamp') != row.get('source_stamp')
                        or child.get('scheme_input') != row.get('scheme_input')
                        or (row.get('source_hash') and child.get('source_hash') != row['source_hash'])):
                    invalid()
                # Only actual execution can advance an attempt. Success is
                # read-only for every subsequent retry, including skipped rows.
                if 'execute_ids' in newer and row['cube_id'] not in newer['execute_ids'] and row!=child:
                    invalid()
                if success and 'execute_ids' in newer and row['cube_id'] in newer['execute_ids']:
                    invalid()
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
        extra = [batch['request']['mode'], batch['request'].get('folder_batch'), child.get('folder_check')] if batch['request'].get('mode') else []
        if batch['request'].get('auto_bands'):
            extra.append('auto_bands')
        if row.get('binding_input'):
            extra.append(row['binding_input'])
        if batch['request'].get('single_object') or child.get('single_object'):
            extra.extend([batch['request'].get('single_object'), child.get('single_object')])
        if batch['request'].get('inner_dark') or child.get('inner_dark'):
            extra.extend([batch['request'].get('inner_dark'), child.get('inner_dark')])
        if batch.get('scheme'):
            extra.extend([batch['scheme'], child.get('scheme'), row.get('scheme_input'), child.get('scheme_input')])
        return digest([*extra, batch['project_id'], batch['request']['request_id'], batch['request']['sam'],
                       row['cube_id'], row['source_stamp'], row['source_hash'],
                       child['job_ref'], child.get('reference_attempt'), child['request'], child.get('model'),
                       child.get('configuration_id'), child.get('search_key'), child.get('cache_key')])

    def _retained(self, batch, row, *, verified=None):
        cube = row['cube_id']
        config = batch['request']['sam']
        token = config.get('reference_id')
        with self.automatic.lock:
            current = self.automatic._load(cube)
            # Switching contour methods can refresh a pending job in place.
            if (not current or current['status'] != 'ready' or current['job_ref'] != row['auto_job_ref']
                    or current.get('image_label_id') != row.get('image_label_id')
                    or row.get('scheme_input') and current.get('scheme') != batch.get('scheme')
                    or batch.get('scheme') and row.get('scheme_input') != current.get('scheme_input')
                    or current.get('inner_dark', False) != batch['request'].get('inner_dark', False)):
                raise DataError('READY_INVALIDATED', '原候选已失效，请重新核对范围')
            if 'ready_binding' in row or token or row.get('binding_input') or schemes.purification(batch.get('scheme')) or row.get('admission'):
                actual = current['request']
                # Older receipts have no binding. Only accept them when the
                # original configuration can be reconstructed without guessing.
                if 'ready_binding' in row:
                    matches = row['ready_binding'] == self._binding(batch, row, current)
                else:
                    # A folder request freezes its class on each item. The
                    # individual SAM request includes that resolved class.
                    expected = dict(config)
                    if not expected.get('image_label_id') and row.get('image_label_id'):
                        expected['image_label_id'] = row['image_label_id']
                    matches = dict(actual, revision=config['revision']) == expected
                if (current['cube_id'] != cube or current.get('error') or current.get('retry_digest')
                        or not matches
                        or token and current.get('reference_attempt') != [row.get('attempt_ref'), token]
                        or current.get('baseline') != row['source_hash'] or current.get('source_hash') != row['source_hash']
                        or actual.get('reference_id') != config.get('reference_id')):
                    raise DataError('REFERENCE_INVALID', '原任务与准备记录不一致，请重新核对范围')
            # The normal review read checks the frozen round, source, permissions,
            # confirmed examples and reference library, without writing a draft.
            if verified is not None:
                # Only an exact local dialogue round verified for this target
                # in the caller's current read transaction can be shared.
                if not row.get('admission') or not token or verified['targets'][cube]['source']!=current['baseline']:
                    raise DataError('REFERENCE_INVALID','重试参考凭据不一致')
                child = self.automatic._describe(cube,current,verified=(token,verified))
            else:
                child = self.automatic.read(cube)
            if not token and not row.get('binding_input') and not schemes.purification(batch.get('scheme')) and not row.get('admission'):
                issue = child.get('needs_refresh') or child.get('folder_issue')
                if issue:
                    raise DataError('READY_INVALIDATED', issue)
                return {'action': 'retained'}
            issue = child.get('reference_issue') or child.get('folder_issue') or child.get('needs_refresh')
            if issue or not (child['candidates'] or child.get('covered_count')):
                raise DataError('READY_INVALIDATED', issue or '原候选已失效，请重新核对范围')
            return dict(action='retained', candidate_count=len(child['candidates']),
                        covered_count=child.get('covered_count', 0), statistics=child.get('statistics'))

    def retry(self, cube, reference, *, member_ids=None, request_id=None, owner=None, guard=None,
              declaration=None, source_request=None, target_id=None):
        with self.lock, connect_database(self.paths.database) as db:
            project = self._project(cube); job = self._load(project, reference)
            if target_id is not None:
                if (owner or member_ids is not None or target_id != str(cube) or job['method'] != 'sam'
                        or job['job_ref'] != reference or self._load(project)['job_ref'] != reference
                        or job.get('status') not in ('completed','failed','canceled','interrupted')
                        or any(r.get('admission') for r in job['items'])
                        or db.execute('SELECT owner_session FROM annotation_preparation WHERE ref=?',
                                      (reference,)).fetchone()[0] is not None):
                    raise DataError('REFERENCE_INVALID', '请从最新工作台批次选择本图。对话任务请回原会话重试。')
                if [r['cube_id'] for r in job['items']] != job['request']['cube_ids']:
                    raise DataError('REFERENCE_INVALID', '原批范围已变化，请重新核对')
                member_ids = [target_id]
                db.execute('BEGIN')
            if owner:
                if not request_id or not guard or not member_ids or not self._owned(db,owner,reference):
                    raise DataError('INVALID_REQUEST','没有有效的重试预览')
                replay = self._owned(db,owner,request_id=request_id)
                if replay:
                    old = self._load(project,replay['job_ref'])
                    if (old.get('retry_of')!=reference or old.get('execute_ids')!=member_ids
                            or old.get('declaration')!=declaration):
                        raise DataError('IDEMPOTENCY_CONFLICT','该重试编号已被使用')
                    return self._public(old)
                if self._load(project)['job_ref']!=reference:
                    raise DataError('REFERENCE_INVALID','已有更新的准备任务，请重新核对')
            if db.execute("SELECT 1 FROM annotation_preparation WHERE status IN ('queued','running','canceling') LIMIT 1").fetchone():
                raise DataError('PREPARATION_BUSY', '已有准备任务，请等待完成或停止后再重试')
            token = (job['request'].get('sam') or {}).get('reference_id')
            has_binding = job.get('binding_version')
            guarded = any(r.get('admission') for r in job['items'])
            if owner and token and not declaration:
                raise DataError('REFERENCE_INVALID','请先确认实物独立性')
            if not guarded and not token and not job['request'].get('folder_batch') and not has_binding and not schemes.purification(job.get('scheme')) and (job.get('joint_signature') or any(
                    r.get('attempt_ref') or 'ready_binding' in r for r in job['items'])):
                raise DataError('REFERENCE_INVALID', '准备记录缺少参考轮次，请重新核对范围')
            if owner:
                db.execute('BEGIN')
            if guarded or token or has_binding or schemes.purification(job.get('scheme')):
                if self._load(project)['job_ref'] != reference or job['job_ref'] != reference:
                    raise DataError('REFERENCE_INVALID', '已有更新的准备任务，请重新核对范围')
                self._check_attempts(db, job)
            if token:
                from .references import PURIFICATION, check_band_versions, load
                library = load(db, token)
                check_band_versions(db, library)
                # A retired matching job cannot be replayed as a new SAM search
                # or silently lose its original reference when reusing a contour.
                purify = schemes.purification(job.get('scheme'))
                if (not purify or purify['source'] != 'samples'
                        or library.get('refinement') != PURIFICATION
                        or 'external' in library):
                    raise DataError('REFERENCE_INVALID', '原参考轮次与当前提纯方案不兼容，已保留原任务，请重新核对方案和样本')
                if list(library['targets']) != job['request']['cube_ids']:
                    raise DataError('REFERENCE_INVALID', '原任务与冻结轮次的目标范围或顺序不一致，请重新核对')
                if job['request'].get('mode') and not has_binding:
                    from . import folders
                    folders.spectral_scope(db, project, job['request']['folder_batch'], job['request']['cube_ids'],
                                           library, purify=schemes.purification(job.get('scheme')))
            elif not has_binding and schemes.purification(job.get('scheme')):
                from . import folders
                folders.spectral_scope(db, project, job['request']['folder_batch'], job['request']['cube_ids'],
                                       None, purify=schemes.purification(job['scheme']))
            if has_binding:
                from . import class_binding
                if not db.in_transaction:
                    db.execute('BEGIN')
                req = job['request']
                inputs = class_binding.scope(db, req['cube_ids'], req['mode'], req.get('folder_batch'),
                    library if token else None, schemes.purification(job.get('scheme')))
                if any(inputs[r['cube_id']] != r.get('binding_input') for r in job['items']):
                    raise DataError('FOLDER_STALE', class_binding.STALE)
            # Retain successful images and the exact original source/configuration snapshot.
            wanted = set(member_ids) if member_ids is not None else None
            targets = [r for r in job['items'] if r['status'] != 'ready'
                       and (wanted is None or r['cube_id'] in wanted)]
            actual = [r['cube_id'] for r in targets]
            if wanted is not None and (not actual or actual!=member_ids or not (owner or target_id)):
                raise DataError('INVALID_REQUEST','重试成员为空或已变化')
            if not targets:
                return self._public(job)
            if guard:
                guard(db,job)
                job['declaration'] = declaration
            checked = {}
            for row in targets:
                if target_id:
                    if (row['status'] not in ('failed','not_attempted','no_candidates')
                            or self._has_result(row) or not row.get('workbench_proof')):
                        raise DataError('AUTO_RISK', '本图缺少可重试的状态记录，请打开核对或重新选择范围')
                    if [list(s) for s in source_baseline(self.registry, target_id)] != row['source_stamp']:
                        raise DataError('SOURCE_CHANGED', '本图来源有变，请重新核对')
                    self._check_workbench(db, row, token)
                    row['workbench_retry'] = True
                else:
                    row.pop('workbench_retry', None)
                if token and row['status']=='no_candidates':
                    current = db.execute('SELECT ref FROM annotation_auto_job WHERE cube_id=? '
                                         'ORDER BY rowid DESC LIMIT 1', (row['cube_id'],)).fetchone()
                    if not current or current[0] != row.get('auto_job_ref'):
                        raise DataError('REFERENCE_INVALID', '空结果已被新任务替换，请重新核对范围')
                if row.get('admission'):
                    from .automatic_preflight import fingerprint
                    row['attempt_guard'] = fingerprint(db,row['cube_id'],checked)
                    if row['attempt_guard']!=row.get('attempt_state',row['admission']['proof']):
                        raise DataError('AUTO_RISK','重试图片记录已变化，请重新核对')
                # A stop before this image runs must not consume its pending search.
                row.update(retry_empty=row['status']=='no_candidates' or row.get('retry_empty', False),
                           status='pending', error=None)
            # Legacy full retries still revalidate retained successes.
            if member_ids is not None:
                job['execute_ids'] = actual
            else:
                job.pop('execute_ids',None)
            job.update(job_ref='p-'+uuid4().hex, request_id=request_id or str(uuid4()), retry_of=reference,
                       operation='retry',
                       status='queued', error=None, current_cube_id=None, current_auto_ref=None, created_at=now())
            self._insert(db,job,owner,source_request)
        self._submit(project, job['job_ref'])
        return self._public(job)

    def _check_workbench(self, db, row, token):
        from .automatic_preflight import fingerprint, eligible
        cube = row['cube_id']
        if fingerprint(db, cube) != row['workbench_proof']:
            raise DataError('AUTO_RISK', '图片、草稿或核查记录已变化，请打开本图核对')
        eligible(self.automatic, db, cube, retry=True, token=token, attempt=row.get('attempt_ref'))

    def _sam(self, row, configuration, project, reference, retry_of=None,
             folder_batch=None, mode=None, single_object=False, inner_dark=False, scheme=None, auto_bands=False):
        cube = row['cube_id']; auto = self.automatic
        dataset = auto.check_size(cube)
        schema = StoredAutoStart if row.get('admission') else AutoStart
        request = schema.model_validate(configuration)
        if auto_bands and not row.get('view') and not schemes.uses_index(scheme):
            request.view.bands = list(select_feature_bands(dataset, dataset.shape, dataset.wavelengths)[:3])
        if row.get('view'):
            from .engines.sam import SamView
            frozen = row['admission']
            schema = StoredAutoStart if frozen['cache'] else AutoStart
            single_object = frozen.get('single', single_object)
            request = schema.model_validate(dict(configuration,view=SamView.model_validate(row['view']),
                points_per_side=frozen['density'],edge_trim_radius=frozen['radius'],min_pixels=frozen['minimum']))
        if not row.get('image_label_id'):
            raise DataError('LEGACY_AUTO_JOB', '旧版任务需要重新核对图片类别')
        with auto.sam._lease(cube), auto.sessions._lock, auto.lock:
            folder_check = None
            retry_empty = row.get('retry_empty', False)
            rescan = row.get('resegment_from')
            admission = row.get('admission')
            if rescan and schemes.uses_index(scheme):
                previous = auto._load(cube)
                if (not previous or previous.get('scheme') != scheme
                        or previous.get('scheme_input') != row.get('scheme_input')):
                    raise DataError('SCHEME_CHANGED', '原光谱方案或测量信息已变化，请核对本图')
                request = StoredAutoStart.model_validate(dict(previous['request'], resegment=True))
                single_object = previous.get('single_object', False)
            if row.get('workbench_retry'):
                with connect_database(self.paths.database) as db:
                    db.execute('BEGIN')
                    self._check_workbench(db, row, request.reference_id)
            if admission:
                from .automatic_preflight import check_worker
                with connect_database(self.paths.database) as db:
                    db.execute('BEGIN')
                    state = check_worker(db,auto,row,request,scheme)
                retry_empty = retry_empty or state=='retry'
                admission = dict(admission,proof=row.get('attempt_guard',admission['proof']))
            if not mode and not folder_batch and schemes.uses_index(scheme) and not row.get('attempt_ref'):
                from . import references
                with connect_database(self.paths.database) as db:
                    state = references.quick_state(auto, db, cube)
                    if state not in ('new', 'pending', 'retry'):
                        raise DataError('AUTO_RISK', '本图已有保存、核查记录或不可复用的候选，请选择剩余图片')
                    retry_empty = retry_empty or state == 'retry'
            if mode:
                from . import folders, references
                with connect_database(self.paths.database) as db:
                    from . import class_binding
                    folder_check = (class_binding.bind(db, cube, folder_batch, row['source_hash'], row['binding_input'])
                                    if row.get('binding_input') else
                                    folders.spectral_hint(db, cube, folder_batch, row['source_hash']))
                    if not request.reference_id and (row.get('attempt_ref') or retry_empty):
                        retry_empty = references.quick_state(auto, db, cube) == 'retry'
                    retry_reference = request.reference_id and row.get('attempt_ref')
                    if not (retry_reference or (not request.reference_id and retry_empty)
                            or references.quick_target(auto, db, cube)):
                        raise DataError('REFERENCE_SCOPE', '已有核查进度或原始轮廓不可用，已保留原任务，请重新核对范围')
            elif folder_batch:
                from . import folders, references, review
                with connect_database(self.paths.database) as db:
                    info = folders.hint(db, cube, {'baseline': row['source_hash']})
                    state = references.quick_state(auto, db, cube)
                    retry_empty = not rescan and state != 'pending'
                    if (not info or info['batch_id'] != folder_batch or info['reason']
                            or (not rescan and state not in ('new', 'pending', 'retry'))):
                        raise folders.stale()
                    folder_check = dict(info, mode='prefill')
                    if state == 'pending' and not rescan:
                        # Folder suggestions are computed at read time. Do not replace
                        # previous contours, configuration, evidence or review history.
                        previous = review.latest(db, cube)
                        if previous['baseline'] != row['source_hash']:
                            raise folders.stale()
                        spectral_change = (schemes.uses_index(scheme) or schemes.uses_index(previous.get('scheme'))
                                           or inner_dark or previous.get('inner_dark'))
                        density_changed = previous['request']['points_per_side'] != request.points_per_side
                        if (not spectral_change and not density_changed and previous.get('image_label_id') == row['image_label_id']
                                and previous.get('folder_check') == folder_check and not single_object
                                and not previous.get('single_object')):
                            return dict(auto_job_ref=previous['job_ref'], action='retained',
                                        ready_binding=self._binding(self._load(project, reference), row, previous),
                                        candidate_count=len(previous['candidates']), reused_contours=True)
                        # Preserve a prior SAM search only for another SAM pass.
                        # Dark-region extraction uses the current trim and size settings.
                        if not spectral_change and not density_changed:
                            request = StoredAutoStart.model_validate(dict(previous['request'], reference_id=None, resegment=False))
            from . import image_class
            with connect_database(self.paths.database) as db:
                image_class.target_for_start(db, cube, row['image_label_id'], folder_check)
            request.image_label_id = row['image_label_id']
            request.revision = auto.sessions._state(cube).revision
            child = auto.start(cube, request, enqueue=False, retry_empty=retry_empty,
                               preparation=reference, retry_of=row.get('attempt_ref', retry_of),
                               folder_check=folder_check, single_object=single_object,
                               inner_dark=inner_dark, scheme=scheme, scheme_input=row.get('scheme_input'),
                               directory=bool(folder_batch),admission=admission, rescan=rescan)['job_ref']
        with self.lock:
            job = self._load(project, reference)
            # Only advance after the automatic job has actually been admitted.
            # This survives cancellation, restart and any number of skipped retries.
            item = next(r for r in job['items'] if r['cube_id']==cube)
            if request.reference_id or mode or schemes.purification(scheme) or row.get('admission'):
                item['attempt_ref'] = reference
            if row.get('admission') or row.get('workbench_proof'):
                item['attempt_job_ref'] = child
                item.pop('attempt_state',None)
            item.pop('retry_empty', None)
            job['current_auto_ref'] = child
            self._store(job)
            canceled = job['status'] == 'canceling'
        if canceled:
            auto.cancel(cube, child)
        auto._run(cube, child)  # Already on the sole preparation worker; never enqueue recursively.
        result = auto.read(cube, child)
        if (mode or folder_batch) and (result.get('folder_issue') or result.get('reference_issue')):
            raise DataError('READY_INVALIDATED', result.get('folder_issue') or result['reference_issue'])
        if result['status'] != 'ready' or result.get('error'):
            error = result.get('error') or {'code': 'AUTO_FAILED', 'detail': 'SAM 准备未完成'}
            raise DataError(error['code'], error['detail'])
        receipt = dict(auto_job_ref=child, candidate_count=len(result['candidates']),
                       covered_count=result.get('covered_count', 0), action=result.get('refresh_action', 'generated'),
                       statistics=result.get('statistics'), reused_contours=result.get('reused_contours', False),
                       cache_notice=result.get('cache_notice'))
        if (request.reference_id or mode or folder_batch or schemes.purification(scheme) or row.get('admission')) and self._has_result(receipt):
            current = auto._load(cube)
            if (not current or current['job_ref'] != child or current['status'] != 'ready'
                    or request.reference_id and current.get('reference_attempt') != [reference, request.reference_id]):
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
                execute = set(job.get('execute_ids',job['request']['cube_ids']))
                stopped_at_checkpoint = False
                for index,member in enumerate(job['items']):
                    if member['cube_id'] not in execute:
                        continue
                    with self.lock:
                        job = self._load(project, reference)
                        if job['status'] == 'canceling':
                            stopped_at_checkpoint = True
                            break
                        row = job['items'][index]
                        token = (job['request'].get('sam') or {}).get('reference_id')
                        retained = row['status'] == 'ready' or bool(
                            (token or row.get('binding_input') or row.get('admission') or schemes.purification(job.get('scheme'))) and self._has_result(row))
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
                                result = self._sam(row, job['request']['sam'], project, reference, job.get('retry_of'),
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
                        attempt = job['items'][index]
                        if (update['status']!='ready' and (
                                attempt.get('admission') and attempt.get('attempt_ref')==reference
                                or attempt.get('workbench_proof') and attempt.get('attempt_job_ref')
                                and attempt.get('attempt_job_ref') != row.get('attempt_job_ref'))):
                            from .automatic_preflight import fingerprint
                            from . import review
                            with connect_database(self.paths.database) as db:
                                db.execute('BEGIN')
                                latest = review.latest(db,attempt['cube_id'])
                                if latest and latest['job_ref']==attempt.get('attempt_job_ref'):
                                    try:
                                        update['attempt_state' if attempt.get('admission') else 'workbench_proof'] = fingerprint(db,attempt['cube_id'])
                                    except DataError:
                                        # A stale mapping can never provide a new retry credential.
                                        pass
                        job['items'][index].update(update); self._store(job)
                with self.lock:
                    job = self._load(project, reference)
                    if job['status'] not in ACTIVE:
                        return
                    canceled = job['status'] == 'canceling' and (stopped_at_checkpoint or any(
                        row['cube_id'] in execute and row['status'] in ('pending','processing','not_attempted')
                        for row in job['items']))
                    for row in job['items']:
                        if row['cube_id'] in execute and row['status'] in ('pending', 'processing'):
                            row['status'] = 'not_attempted'
                    job.update(status='canceled' if canceled else 'completed', current_cube_id=None, current_auto_ref=None)
                    self._store(job)
        except Exception as error:
            self._fail(project, reference, error)

    def _fail(self, project, reference, error):
        with self.lock:
            job = self._load(project, reference)
            if job['status'] not in ACTIVE:
                return
            job.update(status='failed', current_cube_id=None, current_auto_ref=None,
                       error={'code': getattr(error, 'code', 'PREPARE_FAILED'), 'detail': '准备任务中断，已完成结果保留，可重试未就绪项'})
            self._store(job)
