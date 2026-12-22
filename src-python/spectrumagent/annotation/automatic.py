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
MAX_AUTO_PIXELS = 1_500_000
GENERATOR_VERSION = 'sam2.1-amg-annotation-v5-raw'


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
    points_per_side: Literal[8, 16, 24] = 8
    resegment: bool = False
    min_pixels: Annotated[int, Field(ge=4, le=10000)] = 16


class StoredAutoStart(AutoStart):
    """Allow old review jobs to reuse their contours without enabling a new search."""
    points_per_side: Literal[8, 16, 24, 32] = 8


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
        self.catalog_previews = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='annotation-auto')
        with connect_database(self.paths.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS annotation_auto_job (
                ref TEXT PRIMARY KEY, cube_id TEXT NOT NULL REFERENCES dataset_registry(id) ON DELETE CASCADE,
                status TEXT NOT NULL, payload BLOB NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS annotation_auto_by_cube ON annotation_auto_job(cube_id)')
            contours.initialize(db)
            for ref, payload in db.execute("SELECT ref,payload FROM annotation_auto_job WHERE status IN ('queued','running','canceling')").fetchall():
                job = unpacked(payload)
                if job.pop('refresh', None):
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

    @staticmethod
    def can_expand(job):
        stats = job.get('statistics', {})
        return (job['status'] == 'ready' and stats.get('at_limit') and not stats.get('expanded')
                and job['request'].get('points_per_side') in (8, 16)
                and not job.get('image_review') and job.get('saved_revision') is None
                and not job.get('needs_refresh') and not job.get('single_object')
                and job.get('scheme') and not schemes.uses_index(job['scheme']))

    def _describe(self, cube, job, *, include_legend=False):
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
                info = folders.hint(db, cube, job)
                if job.get('folder_check') and info['reason']:
                    job['folder_issue'] = info['reason']
                if ref_id:
                    job['reference_id'] = ref_id
                    try:
                        verified = references.verify(self, db, str(cube), ref_id)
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
                    if job.get('folder_check') and info.get('conflict'):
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
            if self.can_expand(job) and contours.bound_key(job):
                job['expand_limit'] = contours.EXPANDED_LIMIT
                job['has_review_edits'] = bool(job.get('history') or any(
                    c['status'] != 'pending' for c in job['candidates']))
        from . import prefill
        for candidate in job['candidates']:
            # Return half-open bounds with the candidate so adjustment can focus
            # immediately, even before the overlay arrives or after acceptance.
            rows = candidate.get('original_rows')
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
            'candidates': [{k: v for k, v in c.items() if k not in ('rows', 'original_rows', 'spectral_excluded', 'origin', 'mask_index', 'spectral_key')}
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
        if h*w > MAX_AUTO_PIXELS or max(h,w) > 4096:
            raise DataError('AUTO_IMAGE_TOO_LARGE', f'{w} × {h} 超出限制，最长边 4096、最多 150 万像素，请裁剪或使用手绘工具')
        return dataset

    def _search_identity(self, baseline, request, plan, binding):
        if schemes.uses_index(plan):
            return schemes.digest([baseline, schemes.geometry(plan), binding]), None
        weights = self._weights()
        # The v1 SAM pipeline is the original implementation. Preserve those
        # cache keys, but namespace any changed step or parameter explicitly.
        version = GENERATOR_VERSION
        if plan['steps'][:3] != schemes.template('manual')['steps'][:3]:
            version = schemes.digest([version, plan['version'], plan['steps'][:3]])
        return contours.key(baseline, request, weights, version), weights

    def start(self, cube, request, *, enqueue=True, retry_empty=False, preparation=None, retry_of=None,
              expected_joint=None, folder_check=None, single_object=False, inner_dark=False,
              scheme=None, scheme_input=None, directory=False, expand_from=None):
        cube = str(cube)
        if inner_dark and not (single_object and preparation):
            raise DataError('INVALID_REQUEST', '亮环内暗区识别需要启用单目标目录赋类')
        source = schemes.source_for(request, folder=directory or single_object, combined=bool(folder_check))
        plan = (schemes.freeze(scheme, source) if scheme is not None else
                schemes.preset(source) if inner_dark else schemes.template(source))
        indexed = schemes.uses_index(plan)
        if indexed and not preparation:
            raise DataError('SCHEME_INVALID', '请在自动标注的准备流程中选择光谱轮廓方案')
        self.check_size(cube)
        with self.sam._lease(cube), self.sessions._lock, self.lock:
            state = self.sessions._state(cube)
            if state.revision != request.revision:
                raise conflict()
            if state.label_map.size > MAX_AUTO_PIXELS or max(state.label_map.shape) > 4096:
                raise DataError('AUTO_IMAGE_TOO_LARGE', '自动标注支持最长边 4096、最多 150 万像素，请先裁剪')
            previous = self._load(cube)
            if expand_from is not None and previous != expand_from:
                raise conflict()
            if previous and previous['status'] in ('queued', 'running', 'canceling'):
                raise DataError('AUTO_BUSY', '本图正在生成候选，请等待或取消')
            with connect_database(self.paths.database) as db:
                if db.execute("SELECT COUNT(*) FROM annotation_auto_job WHERE status IN ('queued','running','canceling')").fetchone()[0] >= 4:
                    raise DataError('AUTO_BUSY', '自动标注队列已满，请稍后重试')
            ready = previous and previous['status'] == 'ready'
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
                if request.resegment:
                    raise DataError('REFERENCE_SCOPE','请先单独完成重新分割，再更新推荐')
                if ready and not switching and not indexed:
                    # A recommendation update cannot silently start another segmentation round.
                    request = StoredAutoStart.model_validate(dict(previous['request'], revision=state.revision,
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
            reference = 'a-' + uuid4().hex
            binding = None
            if indexed:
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
                job.update(mode='folder_spectral', folder_batch=folder_check['batch_id'], folder_check=folder_check)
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
                          and previous.get('generator_version') == version)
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
            expanding = expand_from is not None
            if expanding and (not compatible or not same_filters or changed_model or not same_search):
                raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
            refresh = expanding or switching or (compatible and not retry_empty and (not enqueue or changed_model) and same_filters)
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
                                                 expanding=expanding,
                                                 folder_check=folder_check, single_object=single_object,
                                                 inner_dark=inner_dark, switching=switching,
                                                 scheme=plan, scheme_input=binding))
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
            if job.pop('refresh', None):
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
            single_object = settings.get('single_object', False)
            inner_dark = settings.get('inner_dark', False)
            switching = bool(refresh and refresh.get('switching'))
            request = StoredAutoStart.model_validate(settings['request'])
            plan = settings['scheme']
            request._scheme = plan
            binding = settings.get('scheme_input')
            indexed = schemes.uses_index(plan)
            check(); progress(0)
            with self.sam._lease(cube):
                with self.sessions._lock:
                    state = self.sessions._state(cube)
                    if state.revision != request.revision:
                        raise conflict()
                    blank = state.label_map == -1
            dataset, _ = self.registry.readable(cube, raw=False)
            if indexed:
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
            if request.reference_id:
                from . import references
                with connect_database(self.paths.database) as db:
                    library = references.verify(self,db,cube,request.reference_id)
                    if expected:
                        from . import folders
                        if (folders.spectral_hint(db, cube, expected['batch_id'], job['baseline']) != expected
                                or library.get('refinement') != 'sam' or 'external' in library):
                            raise folders.stale()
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
            if not switching and (refresh or job.get('reuse_raw')):
                if fingerprint != job.get('search_key'):
                    raise DataError('AUTO_CACHE_CHANGED', '分割依据已变化，请重新生成')
                with connect_database(self.paths.database) as db:
                    raw = contours.load_bound(db, cube, job, blank.shape)
                masks, density = raw['items'], raw['density']
                cache_ref = job['cache_key']
            else:
                if indexed:
                    masks, density = schemes.generate(plan, dataset, binding['indices'], check), 0
                else:
                    masks = schemes.capability(plan, 1).run(self._masks, cube, request, check, progress)
                    density = request.points_per_side
                    if density == 8 and self._load(cube, reference)['total'] >= 256:
                        density = 16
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
            expanded = bool(refresh and not switching and (
                refresh.get('expanding') or job.get('statistics', {}).get('expanded')))
            candidates, stats = apply_masks(masks, blank, request, check, previous, refs,
                                                       background_view=background_view, single_object=single_object,
                                                       subject=subject, expanded=expanded)
            if indexed and (not candidates or single_object and not subject):
                stats['subject_missing'] = True
            stats['density'] = density
            if refresh and fingerprint != refresh['fingerprint']:
                raise DataError('AUTO_CACHE_CHANGED', '分割依据已变化，请重新生成')
            origin = dict(model=settings['model'], model_id=request.model_id, mapping=request.class_mapping)
            if library:
                origin['reference_id'] = request.reference_id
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
                if (old and old.get('subject') == c.get('subject')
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
                rec = schemes.capability(plan, 3).run(
                    adapter=adapter, dataset=dataset, mask=core, check=check, library=library,
                    spectral=spectral if library else None, legacy_raw=legacy_raw if library else False)
                c['origin'] = origin
                assess(c, rec, stats['at_limit'])
                if expected:
                    c['expected_reference'] = has_reference
                    c['spectral_key'] = folders.evidence_key(expected, c)
                if index % 8 == 0:
                    progress(index+1, '核对候选与推荐', len(candidates))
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
                current = self._load(cube, reference)
                changed = bool(refresh and (candidates != current['candidates'] or current.get('needs_refresh')))
                config_changed = bool(refresh and (refresh.get('expanding') or switching or current.get('scheme') != plan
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
                    result.update(mode='folder_spectral', folder_batch=expected['batch_id'], folder_check=expected)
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
        if request.points_per_side == 32:
            raise DataError('AUTO_CACHE_MISSING', '旧版搜索无法重跑，请选择当前搜索密度重新分割')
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
            displayed = {c['candidate_ref']: c for c in self._describe(cube, job)['candidates']}
            painted = np.zeros((*shape, 4), dtype=np.uint8)
            for c in job['candidates']:
                if c['status'] not in UNRESOLVED:
                    continue
                item = displayed.get(c['candidate_ref'], {})
                if item.get('angle_skipped') and request.candidate_ref != c['candidate_ref']:
                    continue
                window, pixels = rle_window(c['rows'], shape)
                label = item.get('draft_label_id')
                color = colors.get(label)
                counts[label] = counts.get(label, 0) + 1
                if color and not request.axis:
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
                    original = decode_rle(c['original_rows'], shape)
            guide = None
            if request.axis:
                if (selected is None or job['status'] != 'ready' or self._load(cube)['job_ref'] != request.job_ref
                        or request.revision is not None and request.revision != state.revision):
                    raise conflict()
                selected &= state.label_map == -1
                _, _, guide = split_parts(selected, request.axis, request.position)
            overlay = review_overlay(mask, selected, original, guide, painted=painted)
            overlay['legend'] = [dict(id=key, name=c['name'], color=c['color'], count=counts[key])
                                 for key, c in zip(state.label_ids, classes) if key in counts]
            overlay['unassigned'] = sum(n for key, n in counts.items() if key not in colors)
            if request.candidates:
                # Render this page under the same source check as its overlay.
                from .evidence import detail
                try:
                    overlay.update(detail(self, cube, job, request.model_copy(update={'mode': 'thumbnails'}), shape))
                except DataError as error:
                    if error.code != 'CACHE_MEMORY_BUDGET':
                        raise
                    # Keep the checked overlay and the per-region pixel counts.
                    overlay['images'] = {}
            return overlay

    def review(self, cube, request):
        from .review import decide
        return decide(self, str(cube), request)


def provenance(job, candidate, label_id):
    origin = candidate.get('origin', dict(model=job['model'], model_id=job['request']['model_id'],
                                         mapping=job['request']['class_mapping']))
    if candidate['choice'] == 'folder' or (job.get('folder_check') and candidate['choice'] == 'batch'):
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
                        **({'mode': 'folder_spectral', 'expected_folder': job['folder_check']}
                           if job.get('folder_check') else {}),
                        'segmentation_source': ('manual_split' if candidate.get('parent_ref') else
                                                'inner_dark' if job.get('inner_dark') else
                                                'spectral_index' if job.get('scheme_input') else 'sam'),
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
