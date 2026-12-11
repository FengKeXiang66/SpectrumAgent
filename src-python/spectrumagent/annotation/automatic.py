"""L2 candidate generation and explicit human review, isolated from L1 SAM state."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import RLock
from uuid import uuid4
from typing import Annotated, Literal

import numpy as np
from pydantic import Field

from backend.database import connect_database
from spectrumagent.data import DataError
from .auto_model import AnnotationModel
from .draft import Input, conflict
from .edge_trim import trim_mask, trim_summary
from .engines.sam import SamView, packed, unpacked
from .review_overlay import review_overlay
from .raster import encode_rle, decode_rle
from .labels import now

GENERATOR_VERSION = 'sam2.1-amg-annotation-v4-object-seeds-dedup'


def foreground_points(rgb):
    """Additional SAM prompts for small bright objects missed by a sparse grid.

    These are prompts only: no thresholded pixels become annotation candidates.
    SAM still supplies and scores every final contour.
    """
    from scipy import ndimage
    from skimage.filters import threshold_otsu
    gray = np.median(rgb, axis=2)
    if gray.max() == gray.min(): return np.empty((0, 2))
    components, count = ndimage.label(gray > threshold_otsu(gray))
    sizes = np.bincount(components.ravel()); points = []
    for label in np.argsort(sizes[1:])[::-1][:32] + 1:
        if sizes[label] < 16: continue
        mask = components == label
        if object_mask({'segmentation': mask}, gray.shape) is None: continue
        y, x = np.unravel_index(ndimage.distance_transform_edt(mask).argmax(), gray.shape)
        points.append([(x+.5)/gray.shape[1], (y+.5)/gray.shape[0]])
    return np.asarray(points).reshape(-1, 2)


def object_mask(item, shape):
    mask = item['segmentation']
    if isinstance(mask, dict):
        from sam2.utils.amg import rle_to_mask
        mask = rle_to_mask(mask)
    mask = np.asarray(mask, dtype=bool)
    if mask.shape != shape or not mask.any() or mask.sum() > mask.size*.85:
        return None
    # Reject full-height/full-width scanner edge strips, not objects touching one edge.
    y, x = np.nonzero(mask); h, w = shape
    if (y.max()-y.min()+1 > h*.9 and x.max()-x.min()+1 < w*.12 and (x.max() < w*.12 or x.min() > w*.88)) or (
        x.max()-x.min()+1 > w*.9 and y.max()-y.min()+1 < h*.12 and (y.max() < h*.12 or y.min() > h*.88)):
        return None
    return mask


class AutoStart(Input):
    revision: Annotated[int, Field(ge=0)]
    view: SamView
    model_id: Annotated[str, Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')] | None = None
    class_mapping: dict[str, str] = Field(default_factory=dict)
    edge_trim_radius: Annotated[int, Field(ge=0, le=10)] = 1
    points_per_side: Literal[8, 16] = 8
    min_pixels: Annotated[int, Field(ge=4, le=10000)] = 16


class AutoRead(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')] | None = None


class AutoReview(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')]
    candidate_ref: Annotated[str, Field(pattern=r'^ac-[a-f0-9]{32}$')]
    revision: Annotated[int, Field(ge=0)]
    action: Literal['accept', 'reject']
    label_id: str | None = None


class AutoPreview(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')]
    candidate_ref: Annotated[str, Field(pattern=r'^ac-[a-f0-9]{32}$')] | None = None


class AutoPick(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')]
    point: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=2, max_length=2)]


class AutomaticAnnotation:
    def __init__(self, sam, experiments):
        self.sam, self.sessions, self.registry = sam, sam.sessions, sam.registry
        self.paths, self.archive = sam.paths, experiments.archive
        self.lock = RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='annotation-auto')
        with connect_database(self.paths.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS annotation_auto_job (
                ref TEXT PRIMARY KEY, cube_id TEXT NOT NULL REFERENCES dataset_registry(id) ON DELETE CASCADE,
                status TEXT NOT NULL, payload BLOB NOT NULL)''')
            # A restart never silently starts another model inference.
            db.execute("UPDATE annotation_auto_job SET status='interrupted' WHERE status IN ('queued','running','canceling')")

    def labels(self, cube):
        self.registry.get(cube)  # Current-project ownership and source availability.
        with connect_database(self.paths.database) as db:
            return [dict(zip(('id', 'code', 'name'), row)) for row in db.execute('''SELECT id,code,name FROM label
                WHERE project_id=(SELECT project_id FROM dataset_registry WHERE id=?) AND deleted_at IS NULL
                ORDER BY sort_order,code''', (str(cube),))]

    def models(self, cube):
        labels = self.labels(cube)
        result = []
        # Archive discovery and loading retain their existing project/hash guards.
        for folder in self.archive.folders():
            try:
                meta = self.archive.model_metadata(folder.name)
                classes = []
                for code, name in meta['classes'].items():
                    matching = [item['id'] for item in labels if str(name).casefold() in
                                (item['code'].casefold(), item['name'].casefold())]
                    classes.append({'id': str(code), 'name': name,
                                    'label_id': matching[0] if len(matching) == 1 else None})
                result.append({'id': folder.name, 'name': meta['name'], 'classes': classes,
                               'score_definition': meta['score_definition']})
            except (DataError, OSError, ValueError, KeyError):
                continue
        return {'items': result}

    def _load(self, cube, reference=None):
        self.registry.get(cube)
        with connect_database(self.paths.database) as db:
            row = db.execute('SELECT ref,status,payload FROM annotation_auto_job WHERE cube_id=?' +
                             (' AND ref=?' if reference else ' ORDER BY rowid DESC LIMIT 1'),
                             (str(cube), reference) if reference else (str(cube),)).fetchone()
        if row is None:
            if reference:
                raise DataError('AUTO_JOB_NOT_FOUND', '自动标注任务不存在或不属于当前图片')
            return None
        result = unpacked(row[2]); result.update(job_ref=row[0], status=row[1])
        return result

    def _store(self, job):
        with connect_database(self.paths.database) as db:
            db.execute('UPDATE annotation_auto_job SET status=?,payload=? WHERE ref=?',
                       (job['status'], packed(job), job['job_ref']))

    def read(self, cube, reference=None):
        with self.lock:
            job = self._load(cube, reference)
            if job is None:
                return {'status': 'empty', 'candidates': [], 'job_ref': None}
            return {k: v for k, v in job.items() if k not in ('baseline', 'request')} | {
                'candidates': [{k: v for k, v in c.items() if k not in ('rows', 'original_rows')}
                               for c in job['candidates']]}

    def start(self, cube, request, *, enqueue=True):
        cube = str(cube)
        with self.sam._lease(cube), self.lock, self.sessions._lock:
            state = self.sessions._state(cube)
            if state.revision != request.revision:
                raise conflict()
            if state.label_map.size > 1_000_000 or max(state.label_map.shape) > 4096:
                raise DataError('AUTO_IMAGE_TOO_LARGE', 'L2 当前支持最长边4096、最多100万像素，请先裁剪')
            previous = self._load(cube)
            if previous and previous['status'] in ('queued', 'running', 'canceling'):
                raise DataError('AUTO_BUSY', '本图正在生成候选，请等待或取消')
            with connect_database(self.paths.database) as db:
                if db.execute("SELECT COUNT(*) FROM annotation_auto_job WHERE status IN ('queued','running','canceling')").fetchone()[0] >= 4:
                    raise DataError('AUTO_BUSY', '自动标注队列已满，请稍后重试')
            labels = self.labels(cube)
            metadata = None
            if request.model_id:
                adapter = AnnotationModel(self.archive, request.model_id, labels, request.class_mapping)
                dataset, _ = self.registry.readable(cube, raw=False)
                adapter.prepare(dataset)
                metadata = {k: adapter.metadata[k] for k in ('sha256', 'name', 'score_definition', 'neighborhood')}
            baseline = self.sam.superpixels.source_identity(cube, full=True)[0]
            reference = 'a-' + uuid4().hex
            job = {'job_ref': reference, 'cube_id': cube, 'status': 'queued', 'phase': '等待生成',
                   'baseline': baseline, 'source_hash': baseline, 'base_revision': state.revision,
                   'request': request.model_dump(), 'model': metadata, 'generator_version': GENERATOR_VERSION, 'candidates': [],
                   'completed': 0, 'total': request.points_per_side**2, 'error': None}
            with connect_database(self.paths.database) as db:
                db.execute('INSERT INTO annotation_auto_job VALUES (?,?,?,?)', (reference, cube, 'queued', packed(job)))
                # Bound old payloads per image; human-accepted provenance is in the draft.
                db.execute("DELETE FROM annotation_auto_job WHERE cube_id=? AND status NOT IN ('queued','running','canceling') AND ref NOT IN (SELECT ref FROM annotation_auto_job WHERE cube_id=? ORDER BY rowid DESC LIMIT 8)", (cube, cube))
            from spectrumagent.projects import worker
            if enqueue:
                def execute():
                    tasks = getattr(self.sam.superpixels, 'preparation_tasks', None)
                    return tasks.run_sync(lambda: self._run(cube, reference)) if tasks else self._run(cube, reference)
                self.executor.submit(worker(execute))
            return {'job_ref': reference, 'status': 'queued'}

    def cancel(self, cube, reference):
        with self.lock:
            job = self._load(cube, reference)
            if job['status'] in ('queued', 'running'):
                job['status'] = 'canceling'; self._store(job)
            return self.read(cube, reference)

    def _run(self, cube, reference):
        try:
            with self.registry.recycle.coordinator.job():
                return self._generate(cube, reference)
        except Exception as error:
            self._failed(cube, reference, error)

    def _failed(self, cube, reference, error):
        # The dataset may have been recycled while queued. Do not require it to
        # remain readable just to terminate its own internal worker receipt.
        with self.lock, connect_database(self.paths.database) as db:
            row = db.execute('SELECT payload FROM annotation_auto_job WHERE ref=? AND cube_id=?',
                             (reference, str(cube))).fetchone()
            if row is None:
                return
            job = unpacked(row[0])
            job.update(status='canceled' if getattr(error, 'code', '') == 'AUTO_CANCELED' else 'failed',
                       error={'code': getattr(error, 'code', 'AUTO_FAILED'),
                              'detail': error.as_dict()['detail'] if isinstance(error, DataError) else '自动标注生成失败，请检查本地模型与输入'})
            db.execute('UPDATE annotation_auto_job SET status=?,payload=? WHERE ref=?',
                       (job['status'], packed(job), reference))

    def _generate(self, cube, reference):
        reservation = None
        def check():
            current = self._load(cube, reference)
            if current['status'] == 'canceling':
                raise DataError('AUTO_CANCELED', '已取消生成，已有标注保持不变')
        def progress(completed, phase='自动分割', total=None):
            with self.lock:
                check()
                current = self._load(cube, reference)
                current.update(status='running', phase=phase, completed=completed)
                if total is not None: current['total'] = total
                self._store(current)
        try:
            job = self._load(cube, reference)
            request = AutoStart.model_validate(job['request'])
            check(); progress(0)
            with self.sam._lease(cube):
                with self.sessions._lock:
                    state = self.sessions._state(cube)
                    if state.revision != request.revision:
                        raise conflict()
                    blank = state.label_map == -1
            dataset, _ = self.registry.readable(cube, raw=False)
            adapter = AnnotationModel(self.archive, request.model_id, self.labels(cube), request.class_mapping) if request.model_id else None
            if adapter:
                adapter.prepare(dataset)
                if adapter.metadata['sha256'] != job['model']['sha256']:
                    raise DataError('AUTO_MODEL_CHANGED', '归档模型已变化，请重新生成')
            resources = self.sessions.resources
            if resources:
                target_bands = len(adapter.metadata['wavelengths_nm']) if adapter else 0
                amount = blank.size*24 + 64*blank.shape[1]*(dataset.shape[2]+target_bands)*8
                with self.sam._lease(cube):
                    resources.ensure(amount, cube=cube)
                    temporary = resources.temporary(amount)
                    temporary.__enter__()
                    reservation = temporary
            masks = self._masks(cube, request, check, progress)
            candidates = []; covered_count = 0
            for item in sorted(masks, key=lambda m: float(m['area']) if 'area' in m else np.asarray(m['segmentation']).sum(), reverse=True):
                check()
                if len(candidates) >= 128:
                    break
                mask = object_mask(item, blank.shape)
                if mask is None:
                    continue
                trimmed = trim_mask(mask, request.edge_trim_radius)
                core = trimmed & blank
                if core.sum() < request.min_pixels:
                    if trimmed.sum() >= request.min_pixels: covered_count += 1
                    continue
                rows = encode_rle(core)
                if any(c['rows'] == rows or np.count_nonzero(core & decode_rle(c['rows'], blank.shape)) >= core.sum()*.85 for c in candidates):
                    continue
                recommendation = adapter.classify(dataset, core, check) if adapter else {'label_id': None, 'reason': '未选择光谱模型，请人工选择类别'}
                candidates.append({'candidate_ref': 'ac-'+uuid4().hex, 'status': 'pending', 'rows': rows,
                    'original_rows': encode_rle(mask), 'pixel_count': int(core.sum()),
                    'predicted_iou': float(item['predicted_iou']),
                    'stability_score': float(item.get('stability_score', 0)),
                    'edge_trim': trim_summary(mask, trim_mask(mask, request.edge_trim_radius), request.edge_trim_radius),
                    'recommendation': recommendation})
                progress(self._load(cube, reference)['total'], f'已找到 {len(candidates)} 个区域')
            check()
            if self.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '生成期间源数据变化，请重新生成')
            with self.sam._lease(cube), self.lock, self.sessions._lock:
                check()
                if self.sessions._state(cube).revision != request.revision:
                    raise conflict()
                current = self._load(cube, reference)
                current.update(status='ready', phase='等待人工核对', candidates=candidates, covered_count=covered_count,
                                   completed=current['total'],
                               segmentation_model={'name': 'sam2.1_hiera_tiny', 'weight_hash': self.sam.weight_hash})
                self._store(current)
        except Exception as error:
            self._failed(cube, reference, error)
        finally:
            if reservation:
                with self.sam.superpixels.lock, self.sessions._lock:
                    reservation.__exit__(None, None, None)

    def _masks(self, cube, request, check, progress):
        from sam2.automatic_mask_generator import SAM2AutomaticMaskGenerator
        completed = 0
        class Generator(SAM2AutomaticMaskGenerator):
            def _process_batch(self, points, *args, **kwargs):
                nonlocal completed
                check()
                result = super()._process_batch(points, *args, **kwargs)
                completed += len(points); progress(completed, phase, total)
                return result
        # A separate predictor prevents automatic generation consuming L1 prompts/embeddings.
        with self.sam.lock:
            self.sam._load()
            rgb = self.sam._render(cube, request.view)
            from sam2.utils.amg import build_point_grid
            seeds = foreground_points(rgb)
            def search(density):
                nonlocal total
                points = np.concatenate([build_point_grid(density), seeds])
                total = completed + len(points)
                progress(completed, phase, total)
                generator = Generator(self.sam.predictor.model, points_per_side=None, point_grids=[points],
                    points_per_batch=8, crop_n_layers=0, output_mode='uncompressed_rle',
                    pred_iou_thresh=.8, stability_score_thresh=.85, min_mask_region_area=0)
                return generator.generate(rgb)
            phase, total = '自动搜索物体', request.points_per_side**2
            masks = search(request.points_per_side)
            usable = [object_mask(item, rgb.shape[:2]) for item in masks]
            if request.points_per_side == 8 and not any(m is not None and trim_mask(m, request.edge_trim_radius).sum() >= request.min_pixels for m in usable):
                phase, total = '未检出目标，自动细搜', 64+256
                progress(completed, phase, total)
                masks = search(16)
            return masks

    def pick(self, cube, request):
        with self.sam._lease(cube), self.lock:
            job = self._load(cube, request.job_ref)
            if job['status'] != 'ready': raise DataError('AUTO_NOT_READY', '候选尚未就绪')
            if self.sam.superpixels.source_identity(cube)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化')
            shape = self.sessions._state(cube).label_map.shape
            y, x = request.point
            if y >= shape[0] or x >= shape[1]: raise DataError('INVALID_POINT', '点击超出图像范围')
            matches = [c for c in job['candidates'] if c['status'] == 'pending' and
                decode_rle(c['original_rows'], shape)[y, x]]
            candidate = min(matches, key=lambda c: c['pixel_count']) if matches else None
            return {'candidate_ref': candidate['candidate_ref'] if candidate else None}

    def preview(self, cube, request):
        with self.sam._lease(cube), self.lock:
            job = self._load(cube, request.job_ref)
            if self.sam.superpixels.source_identity(cube)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化，请重新生成')
            shape = self.sessions._state(cube).label_map.shape
            mask = np.zeros(shape, bool)
            original = selected = None
            for c in job['candidates']:
                if c['status'] != 'pending':
                    continue
                mask |= decode_rle(c['rows'], shape)
                if request.candidate_ref == c['candidate_ref']:
                    selected = decode_rle(c['rows'], shape)
                    original = decode_rle(c['original_rows'], shape)
            return review_overlay(mask, selected, original)

    def review(self, cube, request):
        with self.sam._lease(cube), self.lock, self.sessions._lock:
            job = self._load(cube, request.job_ref)
            if job['status'] != 'ready':
                raise DataError('AUTO_NOT_READY', '任务尚未就绪，请重新读取')
            candidate = next((c for c in job['candidates'] if c['candidate_ref'] == request.candidate_ref), None)
            if candidate is None:
                raise DataError('AUTO_CANDIDATE_NOT_FOUND', '候选不存在')
            state = self.sessions._state(cube)
            document = json.loads(state.document_json)
            prior = next((r for r in document['regions'] if (r.get('provenance') or {}).get('auto_candidate_ref') == request.candidate_ref), None)
            if prior:
                code = document['classes'][prior['class_index']]['code']
                label = next((l for l in self.labels(cube) if l['id'] == request.label_id), None)
                if request.action != 'accept' or not label or label['code'] != code:
                    raise DataError('AUTO_ALREADY_REVIEWED', '候选已确认，请通过现有区域工具修改')
                candidate['status'] = 'accepted'; self._store(job)
                return {'revision': state.revision, 'status': 'accepted'}
            if candidate['status'] == 'rejected' and request.action == 'reject':
                return {'revision': state.revision, 'status': 'rejected'}
            if candidate['status'] != 'pending':
                raise DataError('AUTO_ALREADY_REVIEWED', '候选已消费，撤销后请重新生成')
            if state.revision != request.revision:
                raise conflict()
            if self.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化')
            if request.action == 'accept':
                mask = decode_rle(candidate['rows'], state.label_map.shape)
                if np.any(state.label_map[mask] != -1):
                    raise DataError('AUTO_OVERLAP', '候选与已有标注重叠，请先拒绝该候选或修正区域；已有标注受保护')
                self.sessions.edit(cube, mask, action='confirm', label_id=request.label_id, source='model',
                    confidence='medium', provenance={'method': 'automatic_l2', 'auto_job_ref': request.job_ref,
                        'auto_candidate_ref': request.candidate_ref, 'source_hash': job['source_hash'],
                        'segmentation_model': job['segmentation_model'], 'classification_model': job['model'],
                        'classification_model_id': job['request']['model_id'],
                        'class_mapping': job['request']['class_mapping'], 'view': job['request']['view'],
                        'predicted_iou': candidate['predicted_iou'], 'recommendation': candidate['recommendation'],
                        'edge_trim': candidate['edge_trim'], 'original_rows': candidate['original_rows'],
                        'review_status': 'human_accepted', 'reviewed_label_id': request.label_id,
                        'reviewed_at': now(), 'review_origin': 'annotation_workbench'})
                candidate['status'] = 'accepted'
                candidate['reviewed_label_id'] = request.label_id
            else:
                candidate['status'] = 'rejected'
            candidate['reviewed_at'] = now()
            self._store(job)
            return {'revision': self.sessions._state(cube).revision, 'status': candidate['status']}
