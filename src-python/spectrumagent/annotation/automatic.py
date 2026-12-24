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
from . import image_class
from . import contours, schemes
from .draft import Input, conflict
from .edge_trim import trim_mask, trim_summary
from .engines.sam import SamView, packed, unpacked
from .review_overlay import review_overlay, split_parts
from .raster import encode_rle, decode_rle, rle_window
from .labels import now

MAX_AUTO_PIXELS = 2_000_000
UNRESOLVED = ('pending', 'trim', 'later')
GENERATOR_VERSION = 'sam2.1-amg-annotation-v5-raw'
SearchDensity = Literal[8, 16, 24, 48, 64]


def _abort_refresh(job):
    refresh = job.pop('refresh', None)
    if refresh and any((item.get('folder_check') or {}).get('binding_version') for item in (refresh, job)):
        job['refresh_invalid'] = True
    return refresh


def erase_key(job, displayed):
    """Bind the editable preview to the exact pending masks and image class."""
    pending = []
    for c in job['candidates']:
        if c['status'] in UNRESOLVED:
            item = displayed[c['candidate_ref']]
            pending.append([c['candidate_ref'], c['status'], c['rows'], item.get('draft_label_id')])
    return schemes.digest([job['job_ref'], job.get('configuration_id'), job.get('cache_key'),
                           job.get('image_label_id'), job.get('folder_check'), pending])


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
    image_label_id: str | None = None
    edge_trim_radius: Annotated[int, Field(ge=0, le=10)] = 1
    points_per_side: SearchDensity = 8
    resegment: bool = False
    min_pixels: Annotated[int, Field(ge=4, le=10000)] = 16


class StoredAutoStart(AutoStart):
    """Allow old review jobs to reuse their contours without enabling a new search."""
    points_per_side: Literal[SearchDensity, 32] = 8


class AutoRead(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')] | None = None


class AutoReview(Input):
    job_ref: Annotated[str, Field(pattern=r'^a-[a-f0-9]{32}$')]
    candidate_ref: Annotated[str, Field(pattern=r'^ac-[a-f0-9]{32}$')]
    revision: Annotated[int, Field(ge=0)]
    action: Literal['accept', 'reject', 'non_target', 'exclude', 'trim', 'later', 'split']
    axis: Literal['x', 'y'] = 'x'
    position: Annotated[int, Field(ge=1, le=99)] = 50
    reason: Annotated[str, Field(max_length=300)] | None = None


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


def sam_search_key(baseline, request, plan, weights):
    # The v1 SAM pipeline is the original implementation. Preserve those
    # cache keys, but namespace any changed step or parameter explicitly.
    version = GENERATOR_VERSION
    # Purification runs on decoded masks. Share the raw SAM cache, not the result.
    if not schemes.purification(plan) and plan['steps'][:3] != schemes.template('manual')['steps'][:3]:
        version = schemes.digest([version, plan['version'], plan['steps'][:3]])
    return contours.key(baseline, request, weights, version)


class AutomaticAnnotation:
    def __init__(self, sam, *, recover=True):
        self.sam, self.sessions, self.registry = sam, sam.sessions, sam.registry
        self.paths = sam.paths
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
            if not recover:
                return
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
                and job['request']['view'].get('stretch', 'auto') in ('auto', 'none')
                and not job.get('image_review') and job.get('saved_revision') is None
                and not job.get('needs_refresh') and not job.get('single_object')
                and job.get('image_label_id') and job.get('scheme')
                and not schemes.uses_index(job['scheme']) and not schemes.purification(job['scheme'])
                and not job.get('cache_notice'))

    def _describe(self, cube, job, *, include_legend=False, verified=None):
        """Project a freshly decoded, private job under self.lock. Never store this copy."""
        if job is None:
            return {'status': 'empty', 'candidates': [], 'job_ref': None}
        job['can_prefill'] = not job.get('history') and not job.get('image_review')
        draft = self.sessions.drafts.get(cube)
        if job.get('request', {}).get('reference_id'):
            job['reference_id'] = job['request']['reference_id']
        if job['status'] == 'ready':
            with connect_database(self.paths.database) as db:
                issue = contours.cache_issue(db, cube, job)
                try:
                    image_class.verify_job(db, cube, job, self)
                except (DataError, ValueError, OSError) as exc:
                    issue = exc.payload.detail if isinstance(exc, DataError) else '图片来源或类别已变化'
                    field = 'reference_issue' if job['request'].get('reference_id') else 'folder_issue'
                    job[field] = issue
            if issue:
                job['needs_refresh'] = issue
            if self.can_expand(job) and contours.bound_key(job):
                job['expand_limit'] = contours.EXPANDED_LIMIT
                job['has_review_edits'] = bool(job.get('history') or any(
                    c['status'] != 'pending' for c in job['candidates']))
        for candidate in job['candidates']:
            # Return half-open bounds with the candidate so adjustment can focus
            # immediately, even before the overlay arrives or after acceptance.
            rows = candidate.get('check_rows') or (candidate.get('rows') if candidate.get('purification')
                                                    else candidate.get('original_rows'))
            if job['status'] == 'ready' and rows and (candidate['status'] in UNRESOLVED or candidate['status'] == 'accepted'):
                candidate['focus_bounds'] = [min(r[0] for r in rows), min(r[1] for r in rows),
                                             max(r[0] for r in rows)+1, max(r[1]+r[2] for r in rows)]
            if job.get('needs_refresh') or not candidate.get('pixel_count'):
                candidate['batch_allowed'] = False
                candidate.pop('draft_label_id', None)
            elif job.get('image_label_id') and candidate['status'] in UNRESOLVED:
                candidate['draft_label_id'] = job['image_label_id']
        if include_legend and job['status'] == 'ready':
            from .overview import region_legend
            labels = {key: (name, color) for key, code, name, color in self.sessions.drafts.labels(cube)}
            document = draft['document'] if draft else dict(regions=[], classes=[])
            shape = self.registry.get(cube)[0].shape[:2]
            _, job['region_legend'] = region_legend(shape, document, job, job, labels)
        if 'statistics' in job:
            job['statistics'].pop('background_indices', None)
        return {k: v for k, v in job.items() if k not in ('baseline', 'request', 'model', 'material_check', 'sample_binding', 'mapping_binding', 'baseline_doc', 'history', 'restore_labels', 'restore_binding', 'restore_ref', 'prior_open', 'refresh', 'search_key', 'cache_key', 'reuse_raw', 'mask_refs', 'configuration_id', 'reference_attempt', 'retry_digest', 'isolation_guard')} | {
            'current_revision': (draft or {}).get('revision', 0),
            'candidates': [{k: v for k, v in c.items() if k not in ('rows', 'original_rows', 'check_rows',
                            'spectral_excluded', 'recommendation', 'material_masks', 'proposed_rows', 'origin', 'mask_index', 'spectral_key')}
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
            raise DataError('AUTO_IMAGE_TOO_LARGE', f'{w} × {h} 超出限制，最长边 4096、最多 200 万像素，请裁剪或使用手绘工具')
        return dataset

    def _search_identity(self, baseline, request, plan, binding):
        if schemes.uses_index(plan):
            return schemes.digest([baseline, schemes.geometry(plan), binding]), None
        weights = self._weights()
        return sam_search_key(baseline, request, plan, weights), weights

    def start(self, cube, request, *, enqueue=True, retry_empty=False, preparation=None, retry_of=None,
              folder_check=None, single_object=False, inner_dark=False,
              scheme=None, scheme_input=None, directory=False, admission=None, expand_from=None, rescan=None):
        cube = str(cube)
        if inner_dark and not (single_object and preparation):
            raise DataError('INVALID_REQUEST', '亮环内暗区识别需要启用单目标目录赋类')
        source = schemes.source_for(request, folder=directory or single_object, combined=bool(folder_check and folder_check.get('mode') != 'prefill'))
        plan = (schemes.freeze(scheme, source) if scheme is not None else
                schemes.preset(source) if inner_dark else schemes.template(source))
        indexed = schemes.uses_index(plan)
        purify = schemes.purification(plan)
        if request.reference_id and not purify:
            raise DataError('REFERENCE_SCOPE', '新标注只在光谱提纯时使用参考样本')
        if purify and (not preparation or not folder_check
                       or purify['source'] == 'samples' and not request.reference_id
                       or purify['source'] != 'samples' and request.reference_id):
            raise DataError('SCHEME_INVALID', '光谱提纯需要匹配的目录批次与取样方式')
        if indexed and not preparation:
            raise DataError('SCHEME_INVALID', '请在自动标注的准备流程中选择光谱轮廓方案')
        self.check_size(cube)
        with self.sam._lease(cube), self.sessions._lock, self.lock:
            # Validate before loading/remapping an open draft when the palette changed.
            with connect_database(self.paths.database) as db:
                image_class.target_for_start(db, cube, request.image_label_id, folder_check,
                                             resegment=request.resegment)
            state = self.sessions._state(cube)
            if state.revision != request.revision:
                raise conflict()
            if state.label_map.size > MAX_AUTO_PIXELS or max(state.label_map.shape) > 4096:
                raise DataError('AUTO_IMAGE_TOO_LARGE', '自动标注支持最长边 4096、最多 200 万像素，请先裁剪')
            previous = self._load(cube)
            expanding = expand_from is not None
            if expanding and (expand_from != previous or not self.can_expand(previous)):
                raise conflict()
            if previous and previous['status'] in ('queued', 'running', 'canceling'):
                raise DataError('AUTO_BUSY', '本图正在生成候选，请等待或取消')
            with connect_database(self.paths.database) as db:
                if db.execute("SELECT COUNT(*) FROM annotation_auto_job WHERE status IN ('queued','running','canceling')").fetchone()[0] >= 4:
                    raise DataError('AUTO_BUSY', '自动标注队列已满，请稍后重试')
            ready = previous and previous['status'] == 'ready'
            from . import class_binding
            with connect_database(self.paths.database) as db:
                mapped = class_binding.mapping(db, cube)
                if mapped and not class_binding.available(mapped):
                    raise DataError('FOLDER_STALE', '已跳过或失效的映射不能用于自动标注')
                target = image_class.target_for_start(db, cube, request.image_label_id, folder_check, resegment=request.resegment)
                if previous and not previous.get('image_label_id'):
                    raise DataError('LEGACY_AUTO_JOB', '请先放弃旧轮次，已有标注保留')
                if previous and previous.get('image_label_id') != target:
                    raise DataError('IMAGE_CLASS_CONFLICT', '已有候选，请先整图改类或放弃本轮')
            switching = bool(ready and preparation and not enqueue and not retry_empty and (
                admission and admission.get('operation')=='resegment' and request.resegment
                or schemes.geometry(previous.get('scheme')) != schemes.geometry(plan)
                or previous.get('scheme_input') != scheme_input
                or (directory and not indexed and not purify and
                    previous['request']['points_per_side'] != request.points_per_side)
                or bool(previous.get('inner_dark')) != inner_dark))
            replacing = False
            if rescan:
                from .references import require_rescan
                with connect_database(self.paths.database) as db:
                    replacing = bool(require_rescan(self, db, cube, rescan,
                        (folder_check or {}).get('batch_id'), target).get('saved'))
                # Saved images need a new review with its own undo baseline.
                # Untouched proposals keep the existing atomic refresh path.
                if not ((ready or replacing) and preparation and not enqueue and request.resegment):
                    raise conflict()
                switching = not replacing
            elif switching:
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
                    raise DataError('REFERENCE_SCOPE','请先单独完成重新分割，再更新轮廓')
                if ready and not switching and not indexed and not admission:
                    # A contour update cannot silently start another segmentation round.
                    request = StoredAutoStart.model_validate(dict(previous['request'], revision=state.revision,
                        image_label_id=target,
                        reference_id=request.reference_id, resegment=False))
            request.image_label_id = target
            baseline = self.sam.superpixels.source_identity(cube, full=True)[0]
            if rescan and previous and previous['baseline'] != baseline:
                raise DataError('SOURCE_CHANGED', '源文件已变化，请重新核对图片')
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
                   'request': request.model_dump(), 'image_label_id': target, 'generator_version': version, 'candidates': [],
                   'completed': 0, 'total': request.points_per_side**2, 'error': None}
            if replacing:
                job['replace_saved'] = True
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
            changed_config = ready and (previous.get('folder_check') != folder_check or
                previous['request'].get('reference_id') != request.reference_id)
            compatible = (ready and cache_present and fingerprint and not request.resegment
                          and previous.get('search_key') == fingerprint
                          and (previous.get('generator_version') == version
                               or (purify or schemes.purification(previous.get('scheme')))
                               and not indexed and not schemes.uses_index(previous.get('scheme'))))
            same_filters = ready and all(previous['request'].get(k) == job['request'][k]
                                         for k in ('edge_trim_radius', 'min_pixels'))
            if indexed:
                # A spectral search is defined by the source, scheme and bound bands.
                # A retry of an empty result generates new masks, even when the
                # directory assignment was renewed and the SAM settings are identical.
                same_search = ready and not retry_empty and previous.get('search_key') == fingerprint
            else:
                same_search = ready and all(previous['request'].get(k) == job['request'][k]
                                            for k in ('view', 'points_per_side'))
            if (same_search and not compatible and not request.resegment and not switching
                    and (changed_config or (not enqueue and not retry_empty and
                         (not cache_ref or previous.get('search_key') == fingerprint)))):
                raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
            if ready and request.reference_id:
                retry_empty = bool(retry_empty and retry_of and not previous['candidates']
                                   and not previous.get('covered_count') and not previous.get('image_review')
                                   and not previous.get('history'))
                if not compatible and not retry_empty and not switching:
                    raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
            if expanding:
                if (not compatible or not same_filters or not same_search or changed_config
                        or previous.get('scheme') != plan or previous.get('scheme_input') != binding):
                    raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
                job['required_cache'] = cache_ref
            refresh = expanding or switching or (compatible and not retry_empty and (not enqueue or changed_config) and same_filters)
            if admission and admission.get('cache'):
                if not compatible or retry_empty or cache_ref!=admission['cache'] or not preparation or enqueue:
                    raise DataError('AUTO_CACHE_MISSING',contours.CACHE_MISSING)
                refresh = True
                # The worker must fail closed even if the cache vanishes after admission.
                job['required_cache'] = cache_ref
            if refresh and (changed_config or switching or admission) and (previous.get('history') or previous.get('image_review')):
                raise DataError('AUTO_RISK', '本图已有人工决定，请先完成核查或撤销')
            job['reuse_raw'] = bool(compatible and not retry_empty and (not enqueue or changed_config or not same_filters))
            if job['reuse_raw']:
                # A new round with different filtering still uses the exact
                # ordered mask set captured at admission, never the latest slot.
                job.update(search_key=fingerprint, cache_key=cache_ref)
            # A retry at the same revision belongs to the original round.
            retry = (previous and previous['status'] in ('failed', 'interrupted', 'canceled')
                     and previous['request'] == job['request'] and previous['baseline'] == baseline
                     and previous.get('scheme') == plan and previous.get('scheme_input') == binding)
            if retry and ('prior_open' not in previous or not isinstance(previous.get('baseline_doc'), dict)):
                if retry_of or request.reference_id:
                    raise DataError('NO_BASELINE', '原任务缺少可验证的起始草稿或核查状态，已保留原记录，请重新核对')
                retry = False
            job['baseline_doc'] = previous['baseline_doc'] if retry else json.loads(state.document_json)
            job['restore_ref'] = previous.get('restore_ref') if retry else (previous or {}).get('job_ref')
            if replacing and previous and previous.get('replace_saved') and previous['status'] in ('failed','interrupted','canceled'):
                job['restore_ref'] = previous.get('restore_ref')
            with connect_database(self.paths.database) as db:
                db.execute('BEGIN IMMEDIATE')
                image_class.target_for_start(db, cube, target, folder_check)
                if expanding:
                    image_class.verify_job(db, cube, previous, self)
                job['sample_binding'] = image_class.samples(db, cube)
                job['mapping_binding'] = image_class.mapping_binding(db, cube)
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
                if indexed and ready and retry_empty:
                    from .references import quick_state
                    if quick_state(self, db, cube) != 'retry':
                        raise DataError('AUTO_RISK', '上轮结果或核查进度已变化，请重新核对本图。')
                if rescan:
                    require_rescan(self, db, cube, rescan, (folder_check or {}).get('batch_id'), target)
                if admission:
                    from .automatic_preflight import fingerprint as admission_fingerprint, check_isolation
                    check_isolation(db,cube,admission)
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
                if admission and 'isolation' in admission:
                    job['isolation_guard'] = {k: admission[k] for k in ('binary','isolation')}
                if refresh:
                    # Preserve the original ref, review log and draft. Only an
                    # atomic successful refresh can replace pending contours.
                    reference = previous['job_ref']
                    previous.update(status='queued', phase='等待更新轮廓', error=None,
                                    refresh=dict(request=job['request'], fingerprint=fingerprint, expanding=expanding,
                                                 rescan=bool(rescan),
                                                 sample_binding=job['sample_binding'],mapping_binding=job['mapping_binding'],
                                                 folder_check=folder_check, single_object=single_object,
                                                 inner_dark=inner_dark, switching=switching, reuse_raw=bool(compatible),
                                                 scheme=plan, scheme_input=binding,
                                                 isolation_guard=job.get('isolation_guard'),
                                                 required_cache=job.get('required_cache')))
                    db.execute("UPDATE annotation_auto_job SET status='queued',payload=? WHERE ref=?",
                               (packed(previous), reference))
                else:
                    if not replacing:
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
                job.update(status='ready', phase='轮廓更新未完成，已保留原核查')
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
            isolation_guard = settings.get('isolation_guard')
            if isolation_guard:
                from .automatic_preflight import check_isolation
                with connect_database(self.paths.database) as db:
                    check_isolation(db, cube, isolation_guard)
            expected = settings.get('folder_check')
            from . import folders, references
            single_object = settings.get('single_object', False)
            inner_dark = settings.get('inner_dark', False)
            switching = bool(refresh and refresh.get('switching'))
            request = StoredAutoStart.model_validate(settings['request'])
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
                    replacing = bool(not refresh and job.get('replace_saved'))
                    blank = np.ones_like(state.label_map, dtype=bool) if replacing else state.label_map == -1
            dataset, _ = self.registry.readable(cube, raw=False)
            if indexed or purify:
                with connect_database(self.paths.database) as db:
                    actual = schemes.bind(db, cube, dataset, job['baseline'], plan, bool(request.reference_id))
                if actual != binding:
                    raise DataError('SCHEME_CHANGED', '方案的输入条件已变化，请重新准备')
            library = None
            if purify:
                from . import purification
            if expected:
                with connect_database(self.paths.database) as db:
                    active = dict(job, scheme=plan, scheme_input=binding, folder_check=expected,
                                  mode=expected.get('mode', folders.SPECTRAL))
                    if image_class.live_folder(db, cube, active) != expected:
                        raise folders.stale()
            if request.reference_id:
                from . import references
                with connect_database(self.paths.database) as db:
                    db.execute('BEGIN')
                    library, spectral = references.verify(self, db, cube, request.reference_id, with_reader=True)
                    if expected:
                        from . import folders
                        if (library.get('refinement') != (references.PURIFICATION if purify else 'sam')
                                or 'external' in library):
                            raise folders.stale()
            resources = self.sessions.resources
            if resources:
                amount = contours.CACHE_LIMIT*2 + blank.size*32 + 64*blank.shape[1]*dataset.shape[2]*8
                if indexed:
                    amount += blank.size * (80 if plan['steps'][1]['params']['components'] == 'largest'
                                             else 80 + contours.candidate_limit(request.points_per_side))
                if purify:
                    amount += purification.memory_budget(blank.size)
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
            target = schemes.target_mask(plan, blank.shape)
            expanded = bool(refresh and not switching and (
                refresh.get('expanding') or job.get('statistics', {}).get('expanded')))
            candidates, stats = apply_masks(masks, blank, request, check, previous, refs,
                max_mask_fraction=schemes.mask_limit(plan),
                background_view=background_view, single_object=single_object, subject=subject, target=target, expanded=expanded)
            if purify:
                samples = purify['source'] == 'samples'
                examples = purification.foreground(library, binding['indices']) if samples else ()

            def apply_purification(c):
                purification.apply(c, spectral if samples else dataset, binding['indices'], purify,
                                   request.min_pixels, check, examples=examples,
                                   reflectance=bool(samples and references.is_reflectance(library, spectral)))

            if indexed and (not candidates or single_object and not subject):
                stats['subject_missing'] = True
            stats['density'] = density
            if refresh and fingerprint != refresh['fingerprint']:
                raise DataError('AUTO_CACHE_CHANGED', '分割依据已变化，请重新生成')
            if purify:
                for c in candidates:
                    if (c['status'] == 'pending' or new_round and c['status'] in UNRESOLVED) and not c.get('parent_ref'):
                        check()
                        apply_purification(c)
                purification.overlaps(candidates, blank.shape, stats)
            for index, c in enumerate(candidates):
                if c['status'] not in UNRESOLVED or c.get('parent_ref') or not c['pixel_count']:
                    continue
                check()
                core = decode_rle(c['rows'], blank.shape)
                c['clear_foreground'] = (indexed or background_view is not None and c['status'] == 'pending'
                                         or contours.clear_foreground(rgb, border, core))
                image_class.geometry_quality(c, stats['at_limit'])
                if index % 8 == 0:
                    progress(index+1, '核对候选轮廓', len(candidates))
            if purify:
                stats['purification'] = purification.summary(candidates)
            check()
            if (settings.get('rescan') or replacing) and not candidates:
                raise DataError('AUTO_NO_CANDIDATES', '重新分割未检出可用轮廓，已保留原候选，请调整搜索设置')
            if self.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '生成期间源数据变化，请重新生成')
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
                # Expanding filters the exact same masks. Keep the original search
                # request and configuration ID bound to the batch receipt. Save
                # tickets independently cover the full job, including new masks.
                config_changed = bool(refresh and not refresh.get('expanding') and (
                    switching or current.get('scheme') != plan
                    or refresh.get('required_cache') and current['request']!=settings['request']
                    or current.get('single_object', False) != single_object
                    or current.get('folder_check') != expected
                    or current['request'].get('reference_id') != request.reference_id))
                result = dict(current, status='ready', phase='等待人工核对', candidates=candidates,
                              covered_count=stats['covered'], statistics=stats, mask_refs=refs, completed=current['total'],
                              search_key=fingerprint, cache_key=cache_ref, reused_contours=bool(raw),
                              generator_version=version, scheme=plan,
                              segmentation_model=segmentation)
                result.pop('scheme_input', None)
                if binding:
                    result['scheme_input'] = binding
                result.pop('refresh', None)
                result.pop('isolation_guard', None)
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
                if raw or cache_ref:
                    result.pop('cache_notice', None)
                if refresh:
                    result.update(sample_binding=refresh['sample_binding'],mapping_binding=refresh['mapping_binding'])
                    result.update(refresh_action='refreshed' if changed or config_changed or refresh.get('expanding') else 'reused')
                    if config_changed:
                        # Invalidate outstanding summaries without dirtying a saved annotation.
                        result.update(request=refresh['request'], configuration_id=uuid4().hex)
                    if changed:
                        result.pop('image_review',None)
                if not result['cache_key']:
                    result['cache_notice'] = '原始轮廓超出缓存预算或权重未知，下次需要重新分割'
                if not candidates and not result.get('covered_count'):
                    from .references import seal_retry
                    seal_retry(result)
                def commit(db, *_):
                    from .review import latest
                    if isolation_guard:
                        check_isolation(db, cube, isolation_guard)
                    if latest(db, cube) != current:
                        raise conflict()
                    if binding and schemes.revisions(db, cube) != binding['revisions']:
                        raise DataError('SCHEME_CHANGED', '生成期间有效波段或测量声明发生变化，请重新准备')
                    image_class.verify_job(db, cube, result, self)
                    if payload:
                        contours.store(db, cube, cache_ref, payload)
                    elif raw and contours.cache_issue(db, cube, result):
                        raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)
                    db.execute("UPDATE annotation_auto_job SET status='ready',payload=? WHERE ref=?",
                               (packed(result), reference))
                # An untouched combination refresh has no draft edit. Keep it
                # eligible for later rounds, even after a restart.
                leaving_folder = current.get('folder_check') or current.get('single_object')
                if replacing:
                    # Only switch the editable draft once segmentation succeeds. The
                    # saved snapshot and baseline_doc remain intact for discard.
                    def open_review(db, doc, revision):
                        db.execute('INSERT OR IGNORE INTO annotation_review_open VALUES (?)', (cube,))
                        commit(db)
                    self.sessions.drafts._change_checked(cube, state.revision,
                        lambda doc, rev: (dict(doc, regions=[]), {}), on_write=open_review, whole=True)
                elif changed and not refresh.get('rescan') and not expected and not single_object and not (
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
            rgb = self.sam._render(cube, request.view, for_segmentation=True)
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
                window, pixels = rle_window(c['rows'], shape)
                # A later manual stroke is authoritative over a pending preview.
                pixels &= state.label_map[window] == -1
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
            overlay = review_overlay(mask, selected, original, guide, painted=painted)
            if not request.axis and not projection.get('needs_refresh') and projection['current_revision'] == state.revision:
                overlay.update(erase_key=erase_key(job, displayed), revision=state.revision)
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
    return {'method': 'automatic_l2', 'choice':candidate['choice'], 'risk':candidate.get('risk'),
                        **({'scheme': job['scheme']} if job.get('scheme') else {}),
                        **({'segmentation_evidence': candidate['segmentation_evidence']}
                           if candidate.get('segmentation_evidence') else {}),
                        **({'single_object': True} if job.get('single_object') else {}),
                        **({'subject': candidate['subject']} if candidate.get('subject') else {}),
                        **({'mode': job['mode'], 'expected_folder': job['folder_check']}
                           if job.get('folder_check') else {}),
                        **({'merged_from': candidate['merged_from']} if candidate.get('merged_from') else {}),
                        'segmentation_source': ('manual_merge' if candidate.get('merged_from') else
                                                'manual_split' if candidate.get('parent_ref') else
                                                'inner_dark' if job.get('inner_dark') else
                                                'sam_purify' if candidate.get('purification') else
                                                'spectral_index' if schemes.uses_index(job.get('scheme')) else 'sam'),
                        **({'purification': candidate['purification']} if candidate.get('purification') else {}),
                        **({'spectral_removed': candidate['spectral_removed']} if candidate.get('spectral_removed') else {}),
                        'parent_ref':candidate.get('parent_ref'), 'generator_version':job.get('generator_version'),
                        'folder': candidate.get('folder_decision'),
                        'reference_id': job['request'].get('reference_id'),
                        'auto_job_ref': job['job_ref'], 'auto_candidate_ref': candidate['candidate_ref'],
                        'source_hash': job['source_hash'], 'segmentation_model': job['segmentation_model'],
                        'view': job['request']['view'], 'predicted_iou': candidate['predicted_iou'],
                        'edge_trim': candidate['edge_trim'], 'original_rows': candidate['original_rows'],
                        'review_status': 'human_accepted', 'reviewed_label_id': label_id,
                        'reviewed_at': candidate['reviewed_at'], 'review_origin': 'annotation_workbench'}
