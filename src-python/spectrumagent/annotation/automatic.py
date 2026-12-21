"""L2 candidate generation and explicit human review, isolated from L1 SAM state."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import RLock
from uuid import uuid4
from typing import Annotated, Literal

import numpy as np
from pydantic import Field, PrivateAttr

from backend.database import connect_database
from spectrumagent.data import DataError
from .auto_model import AnnotationModel, assess, guard_suggestion, joint_signature, verify_joint, ARCHIVE_STALE
from . import contours, schemes
from .draft import Input, conflict
from .edge_trim import trim_mask, trim_summary
from .engines.sam import SamView, packed, unpacked
from .review_overlay import review_overlay, split_parts
from .raster import encode_rle, decode_rle, rle_window
from .labels import now

UNRESOLVED = ('pending', 'trim', 'later')
GENERATOR_VERSION = 'sam2.1-amg-annotation-v5-raw'


def _abort_refresh(job):
    refresh = job.pop('refresh', None)
    if refresh and any((item.get('folder_check') or {}).get('material_version') for item in (refresh, job)):
        job['refresh_invalid'] = True
    return refresh


def erase_key(job, displayed):
    """Bind the editable preview to the exact pending masks and their live classes."""
    pending = []
    for c in job['candidates']:
        if c['status'] in UNRESOLVED:
            item = displayed[c['candidate_ref']]
            pending.append([c['candidate_ref'], c['status'], c['rows'], item.get('draft_label_id'),
                            item.get('angle_skipped'), (item.get('folder') or {}).get('token')])
    return schemes.digest([job['job_ref'], job.get('configuration_id'), job.get('cache_key'), pending])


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
    mask = contours.decode(item, shape)
    return None if contours.invalid_shape(mask, shape) else mask


class SearchPreview:
    """Transient display only. Never feed preliminary masks back into SAM or drafts."""
    def __init__(self, shape):
        self.shape = shape
        self.stride = max(1, (max(shape) + 511) // 512)
        self.found = np.zeros(tuple((n+self.stride-1)//self.stride for n in shape), dtype=bool)
        self.points = []

    def update(self, points, masks):
        from base64 import b64encode
        from io import BytesIO
        from PIL import Image, ImageDraw
        from scipy.ndimage import binary_erosion

        for item in masks:
            mask = object_mask({'segmentation': item}, self.shape)
            if mask is not None:
                self.found |= mask[::self.stride, ::self.stride]
        rgba = np.zeros((*self.found.shape, 4), np.uint8)
        rgba[self.found] = (255, 194, 64, 48)
        rgba[self.found & ~binary_erosion(self.found)] = (255, 194, 64, 240)
        image = Image.fromarray(rgba)
        pen = ImageDraw.Draw(image)
        self.points.extend((x/self.stride, y/self.stride) for x, y in points)
        for x, y in self.points:
            pen.ellipse((x-1, y-1, x+1, y+1), fill=(255, 255, 255, 125))
        for x, y in self.points[-len(points):]:
            pen.ellipse((x-3, y-3, x+3, y+3), outline=(70, 224, 255, 255))
        stream = BytesIO()
        image.save(stream, format='PNG', compress_level=1)
        return b64encode(stream.getvalue()).decode('ascii')


class AutoStart(Input):
    _scheme: dict | None = PrivateAttr(default=None)
    reference_id: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    revision: Annotated[int, Field(ge=0)]
    view: SamView
    model_id: Annotated[str, Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')] | None = None
    class_mapping: dict[str, str] = Field(default_factory=dict)
    edge_trim_radius: Annotated[int, Field(ge=0, le=10)] = 1
    points_per_side: Literal[8, 16] = 8
    resegment: bool = False
    min_pixels: Annotated[int, Field(ge=4, le=10000)] = 16


class AutoRead(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')] | None = None


class AutoReview(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')]
    candidate_ref: Annotated[str, Field(pattern=r'^ac-[a-f0-9]{32}$')]
    revision: Annotated[int, Field(ge=0)]
    action: Literal['accept', 'reject', 'non_target', 'exclude', 'trim', 'later', 'split']
    choice: Literal['manual', 'recommendation', 'folder'] = 'manual'
    reference_id: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    folder_token: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    axis: Literal['x', 'y'] = 'x'
    position: Annotated[int, Field(ge=1, le=99)] = 50
    reason: Annotated[str, Field(max_length=300)] | None = None
    label_id: str | None = None


class AutoPreview(Input):
    revision: Annotated[int, Field(ge=0)] | None = None
    axis: Literal['x','y'] | None = None
    position: Annotated[int,Field(ge=1,le=99)] = 50
    mode: Literal['overlay', 'spectra', 'thumbnails'] = 'overlay'
    candidates: Annotated[list[str], Field(max_length=8)] = Field(default_factory=list)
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
        self.search_previews = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='annotation-auto')
        with connect_database(self.paths.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS annotation_auto_job (
                ref TEXT PRIMARY KEY, cube_id TEXT NOT NULL REFERENCES dataset_registry(id) ON DELETE CASCADE,
                status TEXT NOT NULL, payload BLOB NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS annotation_auto_by_cube ON annotation_auto_job(cube_id)')
            contours.initialize(db)
            for ref, payload in db.execute("SELECT ref,payload FROM annotation_auto_job WHERE status IN ('queued','running','canceling')").fetchall():
                job = unpacked(payload)
                if _abort_refresh(job):
                    job.update(status='ready', phase='刷新中断，已保留原核查', error=None)
                else:
                    job.update(status='interrupted')
                from .references import seal_retry
                seal_retry(job)
                db.execute('UPDATE annotation_auto_job SET status=?,payload=? WHERE ref=?',
                           (job['status'],packed(job),ref))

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
            return self._describe(cube, self._load(cube, reference), include_legend=True)

    def _describe(self, cube, job, *, include_legend=False, verified=None):
        """Project a freshly decoded, private job under self.lock. Never store this copy."""
        if job is None:
            return {'status': 'empty', 'candidates': [], 'job_ref': None}
        from . import folders
        from . import references
        ref_id = job['request'].get('reference_id')
        info = occupied = pixels = None
        stale = False
        draft = self.sessions.drafts.get(cube)
        if job['status'] == 'ready':
            with connect_database(self.paths.database) as db:
                issue = contours.cache_issue(db, cube, job)
                if not issue and not ref_id and schemes.purification(job.get('scheme')):
                    from spectrumagent.agent.authorization import source_baseline
                    try:
                        stamp = [list(s) for s in source_baseline(self.registry, cube)]
                        if stamp != job['scheme_input']['source_stamp']:
                            issue = '源文件已变化，请重新准备光谱提纯'
                    except (DataError, OSError):
                        issue = '无法核对源文件，请重新准备光谱提纯'
                from . import material_check
                info = folders.hint(db, cube, job)
                problem = material_check.evidence_issue(job)
                if problem:
                    job['reference_issue'] = problem
                    stale = True
                if job.get('folder_check') and info['reason']:
                    job['folder_issue'] = info['reason']
                if (info and info == job.get('folder_check') and not issue and not ref_id
                        and not (draft or {}).get('revision') and not job.get('history') and job['candidates']):
                    if (all(c['status']=='pending' and material_check.directory_candidate(job,c) for c in job['candidates'])
                            and not material_check.has_reference_history(db)):
                        job['directory_suggestion'] = info['name']
                if ref_id:
                    job['reference_id'] = ref_id
                    try:
                        verified = (verified[1] if verified and verified[0]==ref_id else
                                    references.verify(self, db, str(cube), ref_id))
                        if verified.get('skipped'):
                            job['reference_skipped'] = verified['skipped']
                        if 'external' in verified:
                            job['standard'] = verified['external']['source']
                    except (DataError, OSError, ValueError) as exc:
                        stale = True
                        changed = isinstance(exc, DataError) and exc.payload.detail in (
                            references.MEASUREMENT_CHANGED, references.quality.CHANGED)
                        job['reference_issue'] = exc.payload.detail if changed else references.STALE
                        for item in job['candidates']:
                            source = item['recommendation'].get('standard')
                            if source and item.get('origin', {}).get('reference_id') == ref_id:
                                job['standard'] = source
                                if not changed:
                                    job['reference_issue'] = '外部标准或依赖已变化，请重新核对库版本、本机样品和目标范围'
                                break
                    if not stale:
                        try:
                            verify_joint(self.archive, db, job)
                        except DataError:
                            stale = True
                            job['reference_issue'] = ARCHIVE_STALE
                if (info or ref_id) and draft and draft['document']['regions']:
                    from .raster import rasterize
                    doc = draft['document']
                    pixels = rasterize(doc, self.registry.get(cube)[0].shape[:2])
                    info = folders.check_foreground(db, cube, info, doc['classes'], pixels)
                    if (job.get('folder_check') and info.get('conflict')
                            and not any(c.get('material', {}).get('review_required') for c in job['candidates'])):
                        job['folder_issue'] = info['reason']
                    occupied = pixels != -1
                    if ref_id and not job.get('folder_check'):
                        conflicts = {}
                        for c in job['candidates']:
                            label = c['recommendation'].get('label_id')
                            if not label or c['status'] not in UNRESOLVED:
                                continue
                            if label not in conflicts:
                                conflicts[label] = references.foreground(db, str(cube), doc['classes'], pixels, label)
                            if conflicts[label]:
                                c.update(batch_allowed=False, risk='conflict')
                                c['recommendation']['reason'] = '图中已有其他前景类别，请逐项判断'
            if info:
                job['folder'] = info
            if issue:
                job['needs_refresh'] = issue
        from . import prefill
        for candidate in job['candidates']:
            # Return half-open bounds with the candidate so adjustment can focus
            # immediately, even before the overlay arrives or after acceptance.
            rows = candidate.get('check_rows') or (candidate.get('rows') if candidate.get('purification')
                                                    else candidate.get('original_rows'))
            if job['status'] == 'ready' and rows and (candidate['status'] in UNRESOLVED or candidate['status'] == 'accepted'):
                candidate['focus_bounds'] = [min(r[0] for r in rows), min(r[1] for r in rows),
                                             max(r[0] for r in rows)+1, max(r[1]+r[2] for r in rows)]
            guard_suggestion(job, candidate)
            if stale and candidate['status'] in UNRESOLVED and not job.get('folder_check'):
                candidate.update(risk='unknown', batch_allowed=False)
                candidate['recommendation'].update(label_id=None, reason=job['reference_issue'])
            suggestion = folders.suggestion(job, candidate, info, occupied)
            if suggestion:
                candidate['folder'] = suggestion
                if suggestion['reason']:
                    candidate['batch_allowed'] = False
            if job.get('folder_check') and candidate['status'] in UNRESOLVED:
                if not suggestion or not suggestion.get('token'):
                    candidate['batch_allowed'] = False
                    rec = candidate['recommendation']
                    rec['label_id'] = None
                    rec['reason'] = (suggestion or {}).get('reason') or '已暂缓或待修边，请手动指定'
                    if candidate.get('risk') == 'normal':
                        candidate['risk'] = 'conflict' if (suggestion or {}).get('conflict') else 'unknown'
            if job['status']=='ready' and not stale:
                assigned = prefill.label(job, candidate, suggestion)
                if assigned:
                    candidate['draft_label_id'] = assigned
                elif not suggestion and prefill.skip_distant(job, candidate):
                    candidate['angle_skipped'] = True
            if candidate.get('material') and not candidate.get('draft_label_id'):
                # The frozen verdict remains auditable. These public flags
                # describe current permissions, including revoked references.
                candidate['material'] = dict(candidate['material'], prefill_allowed=False, batch_allowed=False)
        if (job.get('statistics', {}).get('material') or {}).get('primary_status'):
            from . import material_check
            by_ref = {c['candidate_ref']:c for c in job['candidates']}
            for c in by_ref.values():
                if c.get('material'):
                    c['manual_resolved'] = material_check.resolved(c, by_ref)
            pending = [c for c in by_ref.values() if c['status'] in UNRESOLVED]
            allowed = [c for c in pending if c.get('draft_label_id')]
            summary = job['statistics']['material'] = material_check.summary(job['candidates'])
            summary.update(prefill_allowed=bool(allowed), batch_allowed=any(c.get('batch_allowed') for c in allowed),
                fast_save_allowed=bool(job['status']=='ready' and not summary['automatic_blocked']
                    and not job.get('history') and len(pending)==len(by_ref)
                    and not job.get('needs_refresh') and not job.get('image_review')
                    and not job.get('folder_issue') and not job.get('reference_issue')
                    and not job['statistics']['at_limit'] and len(allowed)==len(pending)
                    and (allowed or any(c['status']=='accepted' for c in by_ref.values()))))
        if include_legend and job.get('folder_check') and job['status'] == 'ready':
            from .overview import region_legend
            labels = {key: (name, color) for key, code, name, color in self.sessions.drafts.labels(cube)}
            document = draft['document'] if draft else dict(regions=[], classes=[])
            shape = self.registry.get(cube)[0].shape[:2]
            _, job['region_legend'] = region_legend(shape, document, job, job, labels)
        if 'statistics' in job:
            job['statistics'].pop('background_indices', None)
        return {k: v for k, v in job.items() if k not in ('baseline', 'request', 'baseline_doc', 'history', 'restore_labels', 'restore_ref', 'prior_open', 'refresh', 'search_key', 'cache_key', 'reuse_raw', 'mask_refs', 'configuration_id', 'reference_attempt', 'retry_digest')} | {
            'current_revision': (draft or {}).get('revision', 0),
            'candidates': [{k: v for k, v in c.items() if k not in ('rows', 'original_rows', 'check_rows',
                            'spectral_excluded', 'material_masks', 'proposed_rows', 'origin', 'mask_index', 'spectral_key')}
                           for c in job['candidates']]}

    def _weights(self):
        from hashlib import sha256
        # Loading SAM previously exposed the in-progress hashlib object
        # to another image's preparation. Only accept a finalized digest.
        digest = self.sam.weight_hash
        if isinstance(digest, str) and digest:
            return digest
        path = self.sam.checkpoint()
        if path.is_file():
            digest = sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024*1024), b''):
                    digest.update(chunk)
            return digest.hexdigest()

    def check_size(self, cube):
        dataset, _ = self.registry.get(cube)
        h, w = dataset.shape[:2]
        if h*w > 1_000_000 or max(h,w) > 4096:
            raise DataError('AUTO_IMAGE_TOO_LARGE', f'{w} × {h} 超出限制，最长边 4096、最多 100 万像素，请裁剪或使用手绘工具')

    def _search_identity(self, baseline, request, plan, binding):
        if schemes.uses_index(plan):
            return schemes.digest([baseline, schemes.geometry(plan), binding]), None
        weights = self._weights()
        # The v1 SAM pipeline is the original implementation. Preserve those
        # cache keys, but namespace any changed step or parameter explicitly.
        version = GENERATOR_VERSION
        # Purification runs on decoded masks. Share the raw SAM cache, not the result.
        if not schemes.purification(plan) and plan['steps'][:3] != schemes.template('manual')['steps'][:3]:
            version = schemes.digest([version, plan['version'], plan['steps'][:3]])
        return contours.key(baseline, request, weights, version), weights

    def start(self, cube, request, *, enqueue=True, retry_empty=False, preparation=None, retry_of=None,
              expected_joint=None, folder_check=None, single_object=False, inner_dark=False,
              scheme=None, scheme_input=None, directory=False, admission=None):
        cube = str(cube)
        if inner_dark and not (single_object and preparation):
            raise DataError('INVALID_REQUEST', '亮环内暗区识别需要启用单目标目录赋类')
        source = schemes.source_for(request, folder=directory or single_object, combined=bool(folder_check))
        plan = (schemes.freeze(scheme, source) if scheme is not None else
                schemes.preset(source) if inner_dark else schemes.template(source))
        indexed = schemes.uses_index(plan)
        purify = schemes.purification(plan)
        if purify and (not preparation or not folder_check or request.model_id
                       or purify['source'] == 'samples' and not request.reference_id
                       or purify['source'] != 'samples' and request.reference_id and not folder_check.get('material_version')):
            raise DataError('SCHEME_INVALID', '光谱提纯需要匹配的目录批次与取样方式')
        if indexed and not preparation:
            raise DataError('SCHEME_INVALID', '请在自动标注的准备流程中选择光谱轮廓方案')
        self.check_size(cube)
        with self.sam._lease(cube), self.sessions._lock, self.lock:
            state = self.sessions._state(cube)
            if state.revision != request.revision:
                raise conflict()
            if state.label_map.size > 1_000_000 or max(state.label_map.shape) > 4096:
                raise DataError('AUTO_IMAGE_TOO_LARGE', '自动标注支持最长边 4096、最多 100 万像素，请先裁剪')
            previous = self._load(cube)
            if previous and previous['status'] in ('queued', 'running', 'canceling'):
                raise DataError('AUTO_BUSY', '本图正在生成候选，请等待或取消')
            with connect_database(self.paths.database) as db:
                if db.execute("SELECT COUNT(*) FROM annotation_auto_job WHERE status IN ('queued','running','canceling')").fetchone()[0] >= 4:
                    raise DataError('AUTO_BUSY', '自动标注队列已满，请稍后重试')
            ready = previous and previous['status'] == 'ready'
            from . import material_check
            with connect_database(self.paths.database) as db:
                mapped = material_check.mapping(db, cube)
                if mapped and not material_check.available(mapped):
                    raise DataError('FOLDER_STALE', '已跳过或失效的映射不能用于自动标注')
            if ready and (any(c.get('material', {}).get('status') == 'conflict' and c['status'] in UNRESOLVED
                              for c in previous['candidates']) or material_check.blocked(previous)
                          and any(c['status'] in UNRESOLVED for c in previous['candidates'])):
                raise DataError('AUTO_RISK', '存在待处理的材质风险，请先逐区核查或放弃本轮')
            switching = bool(ready and preparation and not enqueue and not retry_empty and (
                schemes.geometry(previous.get('scheme')) != schemes.geometry(plan)
                or previous.get('scheme_input') != scheme_input
                or bool(previous.get('inner_dark')) != inner_dark))
            if switching:
                from .references import quick_target
                with connect_database(self.paths.database) as db:
                    if not quick_target(self, db, cube):
                        raise DataError('AUTO_RISK', '本图已有核查进度，不能切换轮廓提取方式')
            if request.reference_id:
                from . import references
                with connect_database(self.paths.database) as db:
                    reference_data = references.verify(self,db,cube,request.reference_id,starting=True,retry_of=retry_of)
                if (reference_data.get('refinement') == references.PURIFICATION) != bool(purify):
                    raise DataError('REFERENCE_SCOPE', '参考轮次与光谱提纯方案不一致，请重新准备')
                if request.resegment:
                    raise DataError('REFERENCE_SCOPE','请先单独完成重新分割，再更新推荐')
                if ready and not switching and not indexed and not admission:
                    # A recommendation update cannot silently start another segmentation round.
                    request = AutoStart.model_validate(dict(previous['request'], revision=state.revision,
                        model_id=request.model_id, class_mapping=request.class_mapping,
                        reference_id=request.reference_id, resegment=False))
            labels = self.labels(cube)
            metadata = None
            if request.model_id:
                adapter = AnnotationModel(self.archive, request.model_id, labels, request.class_mapping)
                dataset, _ = self.registry.readable(cube, raw=False)
                adapter.prepare(dataset)
                metadata = {k: adapter.metadata[k] for k in ('sha256', 'name', 'score_definition', 'neighborhood')}
                if request.reference_id:
                    with connect_database(self.paths.database) as db:
                        signature = joint_signature(db, request.model_id, request.class_mapping, adapter.metadata)
                    if (preparation and expected_joint != signature
                            and (expected_joint is not None or 'external' in reference_data)):
                        raise DataError('AUTO_MODEL_CHANGED', ARCHIVE_STALE)
                    metadata['joint_signature'] = signature
            baseline = self.sam.superpixels.source_identity(cube, full=True)[0]
            if admission and admission['hash']!=baseline:
                raise DataError('SOURCE_CHANGED','预览后图片来源已变化')
            reference = 'a-' + uuid4().hex
            binding = None
            if indexed or purify:
                with connect_database(self.paths.database) as db:
                    ds, _ = self.registry.readable(cube, raw=False, db=db)
                    binding = schemes.bind(db, cube, ds, baseline, plan, bool(request.reference_id))
                if scheme_input is not None and binding != scheme_input:
                    raise DataError('SCHEME_CHANGED', '测量信息或有效波段已变化，请重新预览方案')
            version = schemes.generator(plan, GENERATOR_VERSION, inner_dark)
            job = {'job_ref': reference, 'cube_id': cube, 'status': 'queued', 'phase': '等待生成',
                   'baseline': baseline, 'source_hash': baseline, 'base_revision': state.revision,
                   'request': request.model_dump(), 'model': metadata, 'generator_version': version, 'candidates': [],
                   'completed': 0, 'total': request.points_per_side**2, 'error': None}
            job['scheme'] = plan
            if binding:
                job['scheme_input'] = binding
            fingerprint, _ = self._search_identity(baseline, request, plan, binding)
            if folder_check:
                job.update(mode=folder_check.get('mode', 'folder_spectral'), folder_batch=folder_check['batch_id'], folder_check=folder_check)
            if single_object:
                job['single_object'] = True
            if inner_dark:
                job['inner_dark'] = True
            cache_ref = contours.bound_key(previous) if ready else None
            with connect_database(self.paths.database) as db:
                cache_present = cache_ref and db.execute('''SELECT 1 FROM annotation_contour_cache
                    WHERE cube_id=? AND (fingerprint=? OR prior_key=?)''', (cube, cache_ref, cache_ref)).fetchone()
            changed_model = ready and (previous.get('folder_check') != folder_check or previous.get('model') != metadata or any(
                previous['request'].get(field) != job['request'][field] for field in ('model_id', 'class_mapping', 'reference_id')))
            compatible = (ready and cache_present and fingerprint and not request.resegment
                          and previous.get('search_key') == fingerprint
                          and (previous.get('generator_version') == version
                               or (purify or schemes.purification(previous.get('scheme')))
                               and not indexed and not schemes.uses_index(previous.get('scheme'))))
            same_filters = ready and all(previous['request'].get(k) == job['request'][k]
                                         for k in ('edge_trim_radius', 'min_pixels'))
            same_search = ready and all(previous['request'].get(k) == job['request'][k]
                                        for k in ('view', 'points_per_side'))
            # Changing a classifier is never implicit consent to replace review history.
            if (same_search and not compatible and not request.resegment and not switching
                    and (changed_model or (not enqueue and not retry_empty and
                         (not cache_ref or previous.get('search_key') == fingerprint)))):
                raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
            if ready and request.reference_id:
                retry_empty = bool(retry_empty and retry_of and not previous['candidates']
                                   and not previous.get('covered_count') and not previous.get('image_review')
                                   and not previous.get('history'))
                if not compatible and not retry_empty and not switching:
                    raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
            refresh = switching or (compatible and not retry_empty and (not enqueue or changed_model) and same_filters)
            if admission and admission.get('cache'):
                if not compatible or retry_empty or cache_ref!=admission['cache'] or not preparation or enqueue:
                    raise DataError('AUTO_CACHE_MISSING',contours.CACHE_MISSING)
                refresh = True
                # The worker must fail closed even if the cache vanishes after admission.
                job['required_cache'] = cache_ref
            # A material refresh changes the evidence behind every candidate.
            # Never mix a previous review log (including split children) with it.
            if refresh and (any((j.get('folder_check') or {}).get('material_version')
                                for j in (previous, job))) and (
                    previous.get('history') or previous.get('image_review') or
                    any(c['status'] != 'pending' or c.get('parent_ref') for c in previous['candidates'])):
                raise DataError('AUTO_RISK', '本图已有人工决定，请先完成核查或撤销后再更新材质依据')
            if (refresh and previous.get('folder_check') and not folder_check
                    and any(c['status'] == 'accepted' and c.get('choice') in ('folder', 'batch')
                            for c in previous['candidates'])):
                raise DataError('AUTO_RISK', '本图已采纳组合建议，无法覆盖原核验依据。请先完成核查或撤销采纳')
            job['reuse_raw'] = bool(compatible and not retry_empty and (not enqueue or changed_model or not same_filters))
            if job['reuse_raw']:
                # A new round with different filtering still uses the exact
                # ordered mask set captured at admission, never the latest slot.
                job.update(search_key=fingerprint, cache_key=cache_ref)
            # A retry at the same revision belongs to the original round.
            retry = (previous and previous['status'] in ('failed', 'interrupted', 'canceled')
                     and previous['request'] == job['request'] and previous['baseline'] == baseline
                     and previous.get('scheme') == plan and previous.get('scheme_input') == binding
                     and 'prior_open' in previous)
            job['baseline_doc'] = previous['baseline_doc'] if retry else json.loads(state.document_json)
            job['restore_ref'] = previous.get('restore_ref') if retry else (previous or {}).get('job_ref')
            with connect_database(self.paths.database) as db:
                db.execute('BEGIN IMMEDIATE')
                revision = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
                if (revision[0] if revision else 0) != state.revision:
                    raise conflict()
                if revision and not retry:
                    # Persist the exact round boundary, not the in-memory view
                    # which may already show unused newly appended labels.
                    job['baseline_doc'] = json.loads(revision[1])
                from .review import latest
                if latest(db, cube) != previous:
                    raise conflict()
                if admission:
                    from .automatic_preflight import fingerprint as admission_fingerprint
                    if admission_fingerprint(db,cube)!=admission['proof']:
                        raise DataError('AUTO_RISK','预览后候选、映射或人工进度发生变化')
                job['prior_open'] = previous['prior_open'] if retry else bool(db.execute(
                    'SELECT 1 FROM annotation_review_open WHERE cube_id=?', (cube,)).fetchone())
                if request.reference_id:
                    attempt = previous if refresh else job
                    attempt.pop('retry_digest', None)
                    attempt['reference_attempt'] = [preparation, request.reference_id]
                elif refresh:
                    previous.pop('reference_attempt', None)
                    previous.pop('retry_digest', None)
                if refresh:
                    # Preserve the original ref, review log and draft. Only an
                    # atomic successful refresh can swap pending suggestions.
                    reference = previous['job_ref']
                    previous.update(status='queued', phase='等待更新推荐', error=None,
                                    refresh=dict(request=job['request'], model=metadata, fingerprint=fingerprint,
                                                 folder_check=folder_check, single_object=single_object,
                                                 inner_dark=inner_dark, switching=switching, reuse_raw=bool(compatible),
                                                 scheme=plan, scheme_input=binding,
                                                 required_cache=job.get('required_cache')))
                    db.execute("UPDATE annotation_auto_job SET status='queued',payload=? WHERE ref=?",
                               (packed(previous), reference))
                else:
                    db.execute('INSERT OR IGNORE INTO annotation_review_open VALUES (?)', (cube,))
                    db.execute('INSERT INTO annotation_auto_job VALUES (?,?,?,?)', (reference, cube, 'queued', packed(job)))
                    db.execute("DELETE FROM annotation_auto_job WHERE cube_id=? AND status NOT IN ('queued','running','canceling') AND ref NOT IN (SELECT ref FROM annotation_auto_job WHERE cube_id=? ORDER BY rowid DESC LIMIT 8) AND ref<>?", (cube, cube, job['restore_ref'] or ''))
            from spectrumagent.projects import worker
            if enqueue:
                def execute():
                    tasks = getattr(self.sam.superpixels, 'preparation_tasks', None)
                    return tasks.run_sync(lambda: self._run(cube, reference)) if tasks else self._run(cube, reference)
                self.executor.submit(worker(execute))
            return {'job_ref': reference, 'status': 'queued'}

    def cancel(self, cube, reference):
        with self.sessions._lock, self.lock:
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
        finally:
            with self.lock:
                self.search_previews.pop(reference, None)

    def _failed(self, cube, reference, error):
        # The dataset may have been recycled while queued. Do not require it to
        # remain readable just to terminate its own internal worker receipt.
        with self.sessions._lock, self.lock, connect_database(self.paths.database) as db:
            row = db.execute('SELECT payload FROM annotation_auto_job WHERE ref=? AND cube_id=?',
                             (reference, str(cube))).fetchone()
            if row is None:
                return
            job = unpacked(row[0])
            job.update(status='canceled' if getattr(error, 'code', '') == 'AUTO_CANCELED' else 'failed',
                       error={'code': getattr(error, 'code', 'AUTO_FAILED'),
                              'detail': error.as_dict()['detail'] if isinstance(error, DataError) else '自动标注生成失败，请检查本地模型与输入'})
            if isinstance(error, ImportError) or getattr(error, 'code', '') == 'SAM_NOT_INSTALLED':
                job['error'] = dict(code='SAM_NOT_INSTALLED', detail='缺少 SAM 权重或运行库，可使用手绘或在更多工具中选择超像素')
            if _abort_refresh(job):
                job.update(status='ready', phase='推荐更新未完成，已保留原核查')
            from .references import seal_retry
            seal_retry(job)
            db.execute('UPDATE annotation_auto_job SET status=?,payload=? WHERE ref=?',
                       (job['status'], packed(job), reference))

    def _generate(self, cube, reference):
        reservation = None
        def check():
            # Cancellation checks run between classifier blocks. Never inflate
            # the entire previous batch of masks just to read a status word.
            with connect_database(self.paths.database) as db:
                row = db.execute('SELECT status FROM annotation_auto_job WHERE cube_id=? AND ref=?',
                                 (str(cube),reference)).fetchone()
            if not row or row[0] not in ('queued','running'):
                raise DataError('AUTO_CANCELED', '已取消生成，已有标注保持不变')
        def progress(completed, phase='自动分割', total=None, preview=None):
            # Canvas leases already own the session when they take the job lock.
            # Match that order even when the worker is processing another cube.
            with self.sessions._lock, self.lock:
                check()
                current = self._load(cube, reference)
                current.update(status='running', phase=phase, completed=completed)
                if total is not None: current['total'] = total
                self._store(current)
                if preview:
                    self.search_previews[reference] = (completed, preview)
                else:
                    self.search_previews.pop(reference, None)
        try:
            job = self._load(cube, reference)
            refresh = job.get('refresh')
            settings = refresh or job
            expected = settings.get('folder_check')
            material = bool(expected and expected.get('material_version'))
            from . import folders, material_check, references
            single_object = settings.get('single_object', False)
            inner_dark = settings.get('inner_dark', False)
            switching = bool(refresh and refresh.get('switching'))
            request = AutoStart.model_validate(settings['request'])
            plan = settings['scheme']
            request._scheme = plan
            binding = settings.get('scheme_input')
            indexed = schemes.uses_index(plan)
            purify = schemes.purification(plan)
            check(); progress(0)
            with self.sam._lease(cube):
                with self.sessions._lock:
                    state = self.sessions._state(cube)
                    if state.revision != request.revision:
                        raise conflict()
                    blank = state.label_map == -1
            dataset, _ = self.registry.readable(cube, raw=False)
            if indexed or purify:
                with connect_database(self.paths.database) as db:
                    actual = schemes.bind(db, cube, dataset, job['baseline'], plan, bool(request.reference_id))
                if actual != binding:
                    raise DataError('SCHEME_CHANGED', '方案的输入条件已变化，请重新准备')
            adapter = AnnotationModel(self.archive, request.model_id, self.labels(cube), request.class_mapping) if request.model_id else None
            if adapter:
                adapter.prepare(dataset)
                if adapter.metadata['sha256'] != settings['model']['sha256']:
                    raise DataError('AUTO_MODEL_CHANGED', '归档模型已变化，请重新生成')
            library = None
            refine = False
            if purify:
                from . import purification
            withheld = False
            if expected:
                with connect_database(self.paths.database) as db:
                    withheld = material and not request.reference_id and material_check.has_reference_history(db)
                    active = dict(job, scheme=plan, scheme_input=binding, folder_check=expected,
                                  mode=expected.get('mode', folders.SPECTRAL))
                    if folders.hint(db, cube, active) != expected:
                        raise folders.stale()
            if request.reference_id:
                from . import references
                with connect_database(self.paths.database) as db:
                    library = references.verify(self,db,cube,request.reference_id)
                    if expected:
                        from . import folders
                        if (library.get('refinement') != (references.PURIFICATION if purify else 'sam')
                                or 'external' in library):
                            raise folders.stale()
                        if not purify:
                            has_reference = any(r['label_id'] == expected['label_id'] for r in library['examples'])
                # RGB and model inputs stay scaled. Only same-mode local DN
                # comparisons may use a separately bound raw reader.
                spectral, raw_input = self.registry.readable(cube)
                legacy_raw = raw_input and 'measurement' not in library['axis']
                if library.get('refinement') == 'slic-ring-v1' and not legacy_raw:
                    try:
                        references.check_axis(spectral, library['axis'])
                        edge_input = references.quality.selected(spectral, library['axis'])
                        refine = True
                    except DataError:
                        pass  # The matcher reports incompatible inputs without changing the mask.
            resources = self.sessions.resources
            if resources:
                target_bands = len(adapter.metadata['wavelengths_nm']) if adapter else 0
                amount = contours.CACHE_LIMIT*2 + blank.size*32 + 64*blank.shape[1]*(dataset.shape[2]+target_bands)*8
                if indexed:
                    amount += blank.size * (80 if plan['steps'][1]['params']['components'] == 'largest'
                                             else 80 + contours.LIMIT)
                if purify:
                    amount += purification.memory_budget(blank.size)
                if material and (library or expected['policy']=='check'):
                    amount += 112 * 1024**2 + blank.size * 48
                if refine:
                    amount += min(blank.size, 100_000) * 1024
                with self.sam._lease(cube):
                    # Mask serialization, spectral blocks and SLIC buffers live only
                    # for this generation. Only session state counts against the LRU.
                    resources.ensure(cube=cube)
                    temporary = resources.temporary(amount)
                    temporary.__enter__()
                    reservation = temporary
            fingerprint, _ = self._search_identity(job['baseline'], request, plan, binding)
            raw = payload = cache_ref = None
            if settings.get('required_cache') and (not refresh or not refresh.get('reuse_raw')
                    or contours.bound_key(job)!=settings['required_cache']):
                raise DataError('AUTO_CACHE_MISSING',contours.CACHE_MISSING)
            if (refresh and (not switching or refresh.get('reuse_raw'))) or (not refresh and job.get('reuse_raw')):
                if fingerprint != job.get('search_key'):
                    raise DataError('AUTO_CACHE_CHANGED', '分割依据已变化，请重新生成')
                with connect_database(self.paths.database) as db:
                    raw = contours.load_bound(db, cube, job, blank.shape)
                masks, density = raw['items'], raw['density']
                cache_ref = job['cache_key']
            else:
                if settings.get('required_cache'):
                    raise DataError('AUTO_CACHE_MISSING',contours.CACHE_MISSING)
                if indexed:
                    masks, density = schemes.generate(plan, dataset, binding['indices'], check), 0
                else:
                    masks = schemes.capability(plan, 1).run(self._masks, cube, request, check, progress)
                    density = 16 if self._load(cube, reference)['total'] >= 256 else request.points_per_side
                    fingerprint, _ = self._search_identity(job['baseline'], request, plan, binding)
                if fingerprint:
                    payload = contours.serialize(masks, blank.shape, density, check, fingerprint)
                    if payload is not None:
                        cache_ref = contours.result_key(payload)
            refs = job.get('mask_refs', {}) if refresh and not switching else {}
            previous = job['candidates'] if refresh and not switching else ()
            new_round = refresh and job['request'].get('reference_id') != request.reference_id
            if new_round:
                # Deferred candidates keep their review status. Rebuild their
                # geometry from the SAM mask without the prior round's cut.
                for candidate in previous:
                    if candidate['status'] in UNRESOLVED and not candidate.get('parent_ref'):
                        candidate.pop('spectral_excluded', None)
                        candidate.pop('spectral_removed', None)
            background_view = None
            subject = None
            if indexed:
                subject = schemes.subject(masks, single_object, inner_dark)
            elif masks or previous:
                rgb = dataset.read_subimage(list(range(blank.shape[0])), list(range(blank.shape[1])), request.view.bands)
                edge = np.concatenate((rgb[0],rgb[-1],rgb[:,0],rgb[:,-1]))
                border = np.median(edge.astype(float),axis=0)
                if expected or single_object:
                    background_view = (rgb, border)
            apply_masks = contours.filter_masks if indexed else schemes.capability(plan, 2).run
            # A single-subject pass can discard a separate conflicting candidate.
            # Inspect the bounded foreground set first and keep it when uncertain.
            target = schemes.target_mask(plan, blank.shape)
            from . import material_regions
            independent = material and expected['policy'] == 'independent' and bool(library)
            inspect_all = independent and single_object
            directory_check = (material and expected['policy']=='check' and expected.get('material_basis')
                               and expected.get('status')=='mapped' and not expected.get('manual')
                               and expected.get('label_id') and not library and not withheld and not indexed
                               and not purify and not single_object and bool(cache_ref))

            def filtered(single):
                return apply_masks(masks, blank, request, check, previous, refs,
                                   background_view=background_view, single_object=single,
                                   subject=subject if single else None, target=target, inspect_raw=independent or directory_check)

            data = references.material_library(library) if material and library else None
            if data and data['examples']:
                # In-memory only. Never attach a matrix to a job or receipt.
                data['_vectors'] = references.unit(np.asarray([r['curve'] for r in data['examples']]))
            from time import monotonic
            last_poll = monotonic()

            def poll():
                # The lazy reader checks every row of every band slab.
                nonlocal last_poll
                if monotonic() - last_poll >= .05:
                    check()
                    last_poll = monotonic()

            if purify:
                samples = purify['source'] == 'samples'
                examples = purification.foreground(library, binding['indices']) if samples else ()

            def apply_purification(c):
                purification.apply(c, spectral if samples else dataset, binding['indices'], purify,
                                   request.min_pixels, check, examples=examples,
                                   reflectance=bool(samples and references.is_reflectance(library, spectral)))

            def inspect_regions(items, statistics):
                decisions = {}
                budget = [material_regions.PARAMS['image_runs']]
                for item in items:
                    check()
                    if item['status'] in UNRESOLVED and not item.get('parent_ref') and item['pixel_count']:
                        decisions[item['candidate_ref']] = material_check.evaluate(
                            item, blank, expected, data, spectral if library else None, request.reference_id, poll,
                            view=background_view, budget=budget, purify=apply_purification if purify else None,
                            withheld=withheld)
                if independent:
                    if indexed and (plan['steps'][1]['params']['components']=='largest'
                                    or any(c.get('segmentation_evidence', {}).get('retained', 1) < 1 for c in items)):
                        statistics['partial_index'] = True
                    material_regions.protect(items, statistics, blank.shape, poll)
                return decisions

            candidates, stats = filtered(single_object and not inspect_all)
            decisions = inspect_regions(candidates, stats) if material else {}
            if inspect_all:
                if stats['at_limit'] or any(c.get('material', {}).get('status') != 'verified'
                                            or c['material'].get('review_required') for c in candidates):
                    stats['subject_missing'] = True
                else:
                    selected, selection = filtered(True)
                    if selection.get('subject') and selected:
                        # Rank by silhouette, but keep the actual checked SAM
                        # contour. A filled or opened silhouette can lose parts.
                        chosen = selected[0]
                        same = next((c for c in candidates if c['candidate_ref']==chosen['candidate_ref']), None)
                        if same:
                            same['subject'] = selection['subject'] = dict(chosen['subject'], checked_raw=True)
                            candidates, stats = [same], selection
                        elif not candidates:
                            # The filled/opened silhouette may be just one
                            # component or a hole in an excluded background.
                            selection.update(partial_index=True, subject_missing=True,
                                             raw_scope_incomplete=True)
                            candidates, stats = selected, selection
                            decisions = inspect_regions(candidates, stats)
                        else:
                            stats['subject_missing'] = True
                    else:
                        stats['subject_missing'] = True
            if indexed and (not candidates or single_object and not subject):
                stats['subject_missing'] = True
            stats['density'] = density
            if refresh and fingerprint != refresh['fingerprint']:
                raise DataError('AUTO_CACHE_CHANGED', '分割依据已变化，请重新生成')
            origin = dict(model=settings['model'], model_id=request.model_id, mapping=request.class_mapping)
            if library:
                origin['reference_id'] = request.reference_id
            if purify:
                from .auto_model import purification_origin
                origin = purification_origin(plan, binding, job['baseline'], request.reference_id)
                for c in candidates:
                    if (c['status'] == 'pending' or new_round and c['status'] in UNRESOLVED) and not c.get('parent_ref'):
                        check()
                        if material and c.get('material', {}).get('reason_code') not in (
                                'disabled', 'no_reference', 'no_object', 'independence'):
                            continue
                        apply_purification(c)
                purification.overlaps(candidates, blank.shape, stats)
            if (directory_check and candidates and not stats['at_limit'] and not stats['overlap']
                    and all(c['status']=='pending' and c.get('check_rows')==c['original_rows'] for c in candidates)):
                with connect_database(self.paths.database) as db:
                    ds, _ = self.registry.readable(cube, db=db)
                    material_check.directory_quality(db, cube, candidates, ds, job['baseline'], poll)
                for item in candidates:
                    decisions[item['candidate_ref']]['reason'] = '未核验 · '+item['material']['reason']
            prior = {c['candidate_ref']:c for c in job['candidates']} if refresh else {}
            for index, c in enumerate(candidates):
                if c['status'] not in UNRESOLVED or c.get('parent_ref') or not c['pixel_count']:
                    continue
                check()
                old = prior.get(c['candidate_ref'])
                if refine and (c['status'] == 'pending' or new_round):
                    from . import spectral_edges
                    spectral_edges.apply(c, edge_input, blank, library['examples'], request.min_pixels, check,
                                         reflectance=references.is_reflectance(library, spectral))
                if (not material and old and old.get('purification') == c.get('purification')
                        and old.get('subject') == c.get('subject')
                        and old.get('segmentation_evidence') == c.get('segmentation_evidence')
                        and 'clear_foreground' in old and old.get('origin') == origin and old['rows'] == c['rows']
                        and job.get('folder_check') == expected
                        and (not expected or old.get('spectral_key') == folders.evidence_key(expected, old))
                        and old.get('overlap') == c['overlap']
                        and job.get('statistics',{}).get('at_limit') == stats['at_limit']):
                    candidates[index] = old
                    continue
                core = decode_rle(c['rows'], blank.shape)
                c['clear_foreground'] = (indexed or background_view is not None and c['status'] == 'pending'
                                         or contours.clear_foreground(rgb, border, core))
                if adapter or library:
                    c['like_border'] = not c['clear_foreground']
                assign = schemes.capability(plan, 3)
                if material:
                    rec = assign.run(decision=lambda: decisions[c['candidate_ref']])
                elif purify:
                    # Only historical receipts retain geometry-only directory assignment.
                    rec = assign.run(decision=lambda: dict(label_id=expected['label_id'], risk='normal',
                                                           reason='按文件夹名称赋类，光谱仅用于确定轮廓'))
                else:
                    rec = assign.run(
                        adapter=adapter, dataset=dataset, mask=core, check=check, library=library,
                        spectral=spectral if library else None, legacy_raw=legacy_raw if library else False)
                c['origin'] = origin
                assess(c, rec, stats['at_limit'])
                if expected:
                    if material:
                        material_check.finish(c, stats, single_object, cache_ref)
                    elif not purify:
                        c['expected_reference'] = has_reference
                    c['spectral_key'] = folders.evidence_key(expected, c)
                if index % 8 == 0:
                    progress(index+1, '核对候选与推荐', len(candidates))
            if material:
                stats['material'] = material_check.summary(candidates)
            if purify:
                stats['purification'] = purification.summary(candidates)
            check()
            if self.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '生成期间源数据变化，请重新生成')
            if adapter and not library and self.archive.model_metadata(request.model_id)['sha256'] != settings['model']['sha256']:
                raise DataError('AUTO_MODEL_CHANGED', '归档模型已变化，请重试')
            with self.sam._lease(cube), self.sessions._lock, self.lock:
                check()
                state = self.sessions._state(cube)
                if state.revision != request.revision or self._load(cube)['job_ref'] != reference:
                    raise conflict()
                current_key, weights = self._search_identity(job['baseline'], request, plan, binding)
                if current_key != fingerprint:
                    raise DataError('AUTO_CACHE_CHANGED', '分割权重已变化，请重新生成')
                version = schemes.generator(plan, GENERATOR_VERSION, inner_dark)
                if indexed:
                    segmentation = dict(name=version, **binding, geometry_hash=schemes.geometry(plan))
                else:
                    segmentation = dict(name='sam2.1_hiera_tiny', weight_hash=weights)
                    if purify:
                        segmentation.update(refinement=purification.VERSION, geometry_hash=schemes.geometry(plan),
                                            **binding)
                current = self._load(cube, reference)
                changed = bool(refresh and (candidates != current['candidates'] or current.get('needs_refresh')))
                config_changed = bool(refresh and (switching or current.get('scheme') != plan
                    or refresh.get('required_cache') and current['request']!=settings['request']
                    or current.get('single_object', False) != single_object
                    or current.get('folder_check') != expected
                    or current.get('model') != settings['model'] or any(
                    current['request'].get(k) != settings['request'][k] for k in ('model_id', 'class_mapping', 'reference_id'))))
                result = dict(current, status='ready', phase='等待人工核对', candidates=candidates,
                              covered_count=stats['covered'], statistics=stats, mask_refs=refs, completed=current['total'],
                              search_key=fingerprint, cache_key=cache_ref, reused_contours=bool(raw),
                              generator_version=version, scheme=plan,
                              segmentation_model=segmentation)
                result.pop('scheme_input', None)
                if binding:
                    result['scheme_input'] = binding
                result.pop('refresh', None)
                result.pop('refresh_invalid', None)
                result.pop('folder_check', None)
                result.pop('mode', None)
                result.pop('folder_batch', None)
                result.pop('single_object', None)
                result.pop('inner_dark', None)
                if inner_dark:
                    result['inner_dark'] = True
                if single_object:
                    result['single_object'] = True
                if expected:
                    result.update(mode=expected.get('mode', folders.SPECTRAL), folder_batch=expected['batch_id'], folder_check=expected)
                result.pop('needs_refresh', None)
                if raw:
                    result.pop('cache_notice', None)
                if refresh:
                    result.update(refresh_action='refreshed' if changed or config_changed else 'reused')
                    if config_changed:
                        # Invalidate outstanding summaries without dirtying a saved annotation.
                        result.update(request=refresh['request'], model=refresh['model'], configuration_id=uuid4().hex)
                    if changed:
                        result.pop('image_review',None)
                if not result['cache_key']:
                    result['cache_notice'] = '原始轮廓超出缓存预算或权重未知，下次需要重新分割'
                if not candidates and not result.get('covered_count'):
                    from .references import seal_retry
                    seal_retry(result)
                def commit(db, *_):
                    from .review import latest
                    if latest(db, cube) != current:
                        raise conflict()
                    if binding and schemes.revisions(db, cube) != binding['revisions']:
                        raise DataError('SCHEME_CHANGED', '生成期间有效波段或测量声明发生变化，请重新准备')
                    if library:
                        references.verify(self, db, cube, request.reference_id)
                        verify_joint(self.archive, db, settings)
                    if expected and folders.hint(db, cube, result) != expected:
                        raise folders.stale()
                    if payload:
                        contours.store(db, cube, cache_ref, payload)
                    elif raw and contours.cache_issue(db, cube, result):
                        raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
                    db.execute("UPDATE annotation_auto_job SET status='ready',payload=? WHERE ref=?",
                               (packed(result), reference))
                # An untouched combination refresh has no draft edit. Keep it
                # eligible for later rounds, even after a restart.
                leaving_folder = current.get('folder_check') or current.get('single_object')
                if changed and not expected and not single_object and not (
                        leaving_folder and not state.revision and not current.get('history')):
                    self.sessions.drafts._change_checked(cube, state.revision,
                        lambda doc, rev: (doc, {}), on_write=commit)
                else:
                    with connect_database(self.paths.database) as db:
                        db.execute('BEGIN IMMEDIATE')
                        commit(db)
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
                completed += len(points)
                try:
                    frame = preview.update(points, result['rles'])
                except (KeyError, TypeError, ValueError, IndexError, OSError, AttributeError):
                    # Optional feedback must not invalidate a usable SAM result.
                    frame = None
                progress(completed, phase, total, frame)
                return result
        # A separate predictor prevents automatic generation consuming L1 prompts/embeddings.
        with self.sam.lock:
            self.sam._load()
            rgb = self.sam._render(cube, request.view)
            # Evaluation also calls this method independently of active jobs.
            grid = schemes.capability(getattr(request, '_scheme', None) or schemes.template('manual'), 0)
            seeds = foreground_points(rgb)
            preview = None
            def search(density):
                nonlocal total, preview
                preview = SearchPreview(rgb.shape[:2])
                points = grid.run(rgb, density, seeds)
                total = completed + len(points)
                progress(completed, phase, total)
                generator = Generator(self.sam.predictor.model, points_per_side=None, point_grids=[points],
                    points_per_batch=8, crop_n_layers=0, output_mode='uncompressed_rle',
                    pred_iou_thresh=.8, stability_score_thresh=.85, min_mask_region_area=0)
                return generator.generate(rgb)
            phase, total = '自动搜索物体', request.points_per_side**2
            masks = search(request.points_per_side)
            usable = (object_mask(item, rgb.shape[:2]) for item in masks)
            if request.points_per_side == 8 and not any(m is not None and trim_mask(m, request.edge_trim_radius).sum() >= request.min_pixels for m in usable):
                phase, total = '未检出目标，自动细搜', 64+256
                progress(completed, phase, total)
                masks = search(16)
            return masks

    def pick(self, cube, request):
        with self.sam._lease(cube), self.sessions._lock, self.lock:
            job = self._load(cube, request.job_ref)
            if job['status'] != 'ready': raise DataError('AUTO_NOT_READY', '候选尚未就绪')
            if self.sam.superpixels.source_identity(cube)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化')
            shape = self.sessions._state(cube).label_map.shape
            y, x = request.point
            if y >= shape[0] or x >= shape[1]: raise DataError('INVALID_POINT', '点击超出图像范围')
            matches = [c for c in job['candidates'] if c['status'] in UNRESOLVED and
                decode_rle(c['original_rows'], shape)[y, x]]
            candidate = min(matches, key=lambda c: c['pixel_count']) if matches else None
            return {'candidate_ref': candidate['candidate_ref'] if candidate else None}

    def preview(self, cube, request):
        with self.sam._lease(cube), self.sessions._lock, self.lock:
            job = self._load(cube, request.job_ref)
            if self.sam.superpixels.source_identity(cube)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化，请重新生成')
            state = self.sessions._state(cube)
            shape = state.label_map.shape
            if request.mode != 'overlay':
                from .evidence import detail
                return detail(self, cube, job, request, shape)
            mask = np.zeros(shape, bool)
            original = selected = None
            classes = json.loads(state.document_json)['classes']
            colors = {key: tuple(bytes.fromhex(c['color'].lstrip('#'))) for key,c in zip(state.label_ids, classes)}
            counts = {}
            projection = self._describe(cube, job)
            displayed = {c['candidate_ref']: c for c in projection['candidates']}
            painted = np.zeros((*shape, 4), dtype=np.uint8)
            # Use the live label map, never an accepted candidate's original mask.
            # Erased pixels must stay transparent at native image resolution.
            if (state.label_map != -1).any():
                from scipy.ndimage import binary_erosion
                labeled = state.label_map >= 0
                palette = np.asarray([colors[key] for key in state.label_ids], dtype=np.uint8).reshape(-1, 3)
                painted[labeled, :3] = palette[state.label_map[labeled]]
                painted[labeled, 3] = 126
                painted[labeled & ~binary_erosion(labeled, iterations=2), 3] = 255
                painted[state.label_map == -2] = (128, 128, 128, 150)
            for c in job['candidates']:
                if c['status'] not in UNRESOLVED:
                    continue
                item = displayed.get(c['candidate_ref'], {})
                if item.get('angle_skipped') and request.candidate_ref != c['candidate_ref']:
                    continue
                window, pixels = rle_window(c['rows'], shape)
                # A later manual stroke is authoritative over a pending preview.
                pixels &= state.label_map[window] == -1
                label = item.get('draft_label_id')
                color = colors.get(label)
                counts[label] = counts.get(label, 0) + 1
                if projection.get('directory_suggestion') and not request.axis:
                    from scipy.ndimage import binary_erosion
                    tile = painted[window]
                    y,x = np.ogrid[:pixels.shape[0],:pixels.shape[1]]
                    tile[pixels & ~binary_erosion(pixels, iterations=2) & ((x+y)%10<6)] = (255,193,70,255)
                elif color and not request.axis:
                    from scipy.ndimage import binary_erosion
                    tile = painted[window]
                    tile[pixels] = (*color, 126)
                    if pixels.size:
                        tile[pixels & ~binary_erosion(pixels, iterations=2)] = (*color, 255)
                else:
                    mask[window] |= pixels
                if request.candidate_ref == c['candidate_ref']:
                    selected = np.zeros(shape, dtype=bool)
                    selected[window] = pixels
                    original = (decode_rle(c['check_rows'], shape) & (state.label_map == -1)
                                if c.get('check_rows') else selected if c.get('purification')
                                else decode_rle(c['original_rows'], shape))
            guide = None
            if request.axis:
                if (selected is None or job['status'] != 'ready' or self._load(cube)['job_ref'] != request.job_ref
                        or request.revision is not None and request.revision != state.revision):
                    raise conflict()
                selected &= state.label_map == -1
                _, _, guide = split_parts(selected, request.axis, request.position)
            marks = None
            if (job.get('statistics', {}).get('material') or {}).get('mixed'):
                from .review_overlay import material_overlay
                marks = material_overlay(job['candidates'], request.candidate_ref, state.label_map == -1)
            overlay = review_overlay(mask, selected, original, guide, painted=painted, marks=marks)
            if not request.axis and not projection.get('needs_refresh') and projection['current_revision'] == state.revision:
                overlay.update(erase_key=erase_key(job, displayed), revision=state.revision)
            overlay['legend'] = [dict(id=key, name=c['name'], color=c['color'], count=counts[key])
                                 for key, c in zip(state.label_ids, classes) if key in counts]
            overlay['unassigned'] = sum(n for key, n in counts.items() if key not in colors)
            return overlay

    def review(self, cube, request):
        from .review import decide
        return decide(self, str(cube), request)


def provenance(job, candidate, label_id):
    origin = candidate.get('origin', dict(model=job['model'], model_id=job['request']['model_id'],
                                         mapping=job['request']['class_mapping']))
    if candidate['choice'] in ('folder','directory_confirmed') or (job.get('folder_check') and candidate['choice'] == 'batch'):
        source = 'folder'
    elif candidate['recommendation'].get('standard'):
        source = 'external_standard'
    elif origin.get('reference_id'):
        source = 'project_reference'
    else:
        source = 'archive' if origin['model_id'] else 'none'
    return {'method': 'automatic_l2', 'choice':candidate['choice'], 'risk':candidate.get('risk'),
                        **({'scheme': job['scheme']} if job.get('scheme') else {}),
                        **({'segmentation_evidence': candidate['segmentation_evidence']}
                           if candidate.get('segmentation_evidence') else {}),
                        **({'single_object': True} if job.get('single_object') else {}),
                        **({'subject': candidate['subject']} if candidate.get('subject') else {}),
                        **({'material': candidate['material']} if candidate.get('material') else {}),
                        **({'mode': job['mode'], 'expected_folder': job['folder_check']}
                           if job.get('folder_check') else {}),
                        'segmentation_source': ('manual_split' if candidate.get('parent_ref') else
                                                'inner_dark' if job.get('inner_dark') else
                                                'sam_purify' if candidate.get('purification') else
                                                'spectral_index' if schemes.uses_index(job.get('scheme')) else 'sam'),
                        **({'purification': candidate['purification']} if candidate.get('purification') else {}),
                        **({'spectral_removed': candidate['spectral_removed']} if candidate.get('spectral_removed') else {}),
                        'parent_ref':candidate.get('parent_ref'), 'generator_version':job.get('generator_version'),
                        'folder': candidate.get('folder_decision'),
                        'reference_id': origin.get('reference_id'),
                        'recommendation_source': source, 'auto_job_ref': job['job_ref'],
                        'auto_candidate_ref': candidate['candidate_ref'], 'source_hash': job['source_hash'],
                        'segmentation_model': job['segmentation_model'], 'classification_model': origin['model'],
                        'classification_model_id': origin['model_id'],
                        'class_mapping': origin['mapping'], 'view': job['request']['view'],
                        'predicted_iou': candidate['predicted_iou'], 'recommendation': candidate['recommendation'],
                        'edge_trim': candidate['edge_trim'], 'original_rows': candidate['original_rows'],
                        'review_status': 'human_accepted', 'reviewed_label_id': label_id,
                        'reviewed_at': candidate['reviewed_at'], 'review_origin': 'annotation_workbench'}
