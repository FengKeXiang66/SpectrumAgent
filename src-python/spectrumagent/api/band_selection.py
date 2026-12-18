"""Read-only previews and revision-bound application of single-band masks."""
from collections import OrderedDict
from contextlib import nullcontext
from hashlib import sha256
import json
import secrets
from threading import Lock
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StrictInt

from backend.database import connect_database
from spectrumagent.annotation import band_recommendation, band_selection as bands, spectral_quality
from spectrumagent.annotation.raster import rasterize
from spectrumagent.data import DataError
from spectrumagent.data.readers.measurement import LABELS as MEASUREMENT_FIELDS, norm
from .band_quality import snapshot, stamp
from .measurements import digest
from .relink import source_signature
from .schemas import Envelope


Token = Annotated[str, Field(pattern='^[0-9a-f]{64}$')]


class Info(Envelope):
    action: Literal['info']
    project_id: UUID


class Origin(Envelope):
    cube_id: UUID
    configuration: Token


class Representative(Origin):
    token: Token


class Recommend(Envelope):
    action: Literal['recommend']
    project_id: UUID
    configuration: Token
    runs: list[tuple[StrictInt, StrictInt, StrictInt]] = Field(min_length=1, max_length=2000)
    retained: list[Token] = Field(default_factory=list, max_length=5)


class Compare(Envelope):
    action: Literal['compare']
    project_id: UUID
    configuration: Token
    representatives: list[Representative] = Field(min_length=2, max_length=5)


class Reuse(Envelope):
    action: Literal['reuse']
    project_id: UUID
    configuration: Token
    origins: list[Origin] = Field(min_length=1, max_length=6)
    band: StrictInt


class Selection(Envelope):
    project_id: UUID
    configuration: Token
    revision: Annotated[StrictInt, Field(ge=0)]
    params: bands.Parameters
    origins: list[Origin] = Field(default_factory=list, max_length=6)


class Preview(Selection):
    action: Literal['preview']


class Apply(Selection):
    action: Literal['apply']
    token: Token
    label_id: UUID


def stale():
    return DataError('BAND_STALE', '图片、读数、波段配置、标签或草稿已变化，请取消选区并刷新后重新预览')


def compatible(ds, info, other, prior):
    w = ds.wavelengths
    if (not info['unit'] or not w or w[0] <= 0 or any(a >= b for a, b in zip(w, w[1:]))
            or info['axis_hash'] != prior['axis_hash']):
        raise DataError('BAND_AXIS', '代表图与本图原始波长轴、单位或带宽缺失或不一致')
    if (ds.dtype, info['mode'], info['scale']) != (other.dtype, prior['mode'], prior['scale']):
        raise DataError('BAND_SELECTION', '数据类型、读取模式或缩放系数不同，请在本图重新选波段')
    left, right = ds.metadata['measurement'], other.metadata['measurement']
    if left['conflicts'] or right['conflicts']:
        raise DataError('BAND_SELECTION', '测量声明有冲突，请先在数据集核对')
    for key, label in MEASUREMENT_FIELDS.items():
        if norm(left['values'][key]) != norm(right['values'][key]):
            raise DataError('BAND_SELECTION', f'代表图与当前图片的{label}不同，请核对测量信息')
    if bands.reading_limits(ds) != bands.reading_limits(other):
        raise DataError('BAND_SELECTION', '图片的无效值或饱和阈值声明不同，请分开选波段')


class BandSelection:
    def __init__(self, sessions):
        self.sessions = sessions
        self.registry = sessions.registry
        self.lock = Lock()
        # Only the latest preview of the active image may be applied. Keep
        # its binding, never a mutable copy of the browser's candidate mask.
        self.latest = None
        self.identity = self.plane = self.blank = None
        # Only bounded per-band statistics survive the request, never brush coordinates.
        self.statistics = OrderedDict()

    def context(self, db, cube, request):
        state = snapshot(self.registry, db, str(request.project_id), [cube])
        item = state['items'][0]
        ds, raw = self.registry.readable(cube, db=db)
        row = spectral_quality.selection(db, cube)
        indices = item['indices']
        if row:
            spectral_quality.validate(indices, state['count'])
            if row[2] != item['axis_hash']:
                raise stale()
        if not indices or stamp(ds) != item['stamp']:
            raise stale()
        registered = db.execute('SELECT signature FROM dataset_source_signature WHERE cube_id=?', (cube,)).fetchone()
        config = digest([state['preview'], raw, registered, row])
        return ds, dict(configuration=config, indices=indices, unit=state['unit'],
                        revision=item['revision'], axis_hash=item['axis_hash'],
                        reading=ds.metadata['value_description'], mode=ds.metadata['value_mode'],
                        scale=ds.metadata['scale_factor'], stamp=item['stamp'],
                        expected=row[1] if row else None, registered=registered[0] if registered else None)

    def source(self, cube, ds, info, applying):
        key = (cube, info['configuration'])
        if not applying and self.identity and self.identity[0] == key:
            return self.identity[1]
        expected = info['registered']
        if expected and expected.startswith('sample:') and source_signature(ds) != expected:
            raise stale()
        full = source_signature(ds, full=True)
        if expected and expected.startswith('full:') and full != expected:
            raise stale()
        source = full.removeprefix('full:')
        if info['expected'] and source != info['expected']:
            raise stale()
        if stamp(ds) != info['stamp']:
            raise stale()
        self.identity = key, source
        return source

    def origins(self, db, cube, ds, info, request, band=None):
        origins = request.representatives if isinstance(request, Compare) else request.origins
        if len({ref.cube_id for ref in origins}) != len(origins):
            raise DataError('BAND_SELECTION', '同一张代表图只能计入一次')
        if band is not None and band not in info['indices']:
            raise DataError('BAND_SELECTION', '该波段已被当前图片排除，请重新选择')
        for ref in origins:
            key = str(ref.cube_id)
            other, prior = (ds, info) if key == cube else self.context(db, key, request)
            if ref.configuration != prior['configuration']:
                raise DataError('BAND_STALE', '代表图源数据、测量或有效波段已变化，请重新保留参数或统计')
            if key != cube:
                compatible(ds, info, other, prior)
            if band is not None and band not in prior['indices']:
                raise DataError('BAND_SELECTION', '代表图未启用该波段，请重新选择')

    def recommend(self, cube, request, ds, info):
        if isinstance(request, Compare):
            analyses = []
            for ref in request.representatives:
                cached = self.statistics.get(ref.token)
                if not cached or cached[0] != ref.configuration:
                    raise DataError('BAND_STALE', '代表图统计已过期，请清除后重新采样')
                self.statistics.move_to_end(ref.token)
                analyses.append(cached[1])
            flags = spectral_quality.bad_band_list(ds)
            indices = [i for i in info['indices'] if not flags or str(flags[i]).strip() != '0']
            result = band_recommendation.rank(analyses, indices)
        else:
            key = digest([info['configuration'], request.runs])
            if key not in self.statistics:
                self.source(cube, ds, info, False)
                resources = self.sessions.resources
                lease = resources.lease(cube, required=False, restore=False) if resources else nullcontext()
                budget = resources.temporary(32 * 1024**2) if resources else nullcontext()
                with lease, budget:
                    stats = band_recommendation.analyze(ds, info['indices'], request.runs)
                self.statistics[key] = info['configuration'], stats
                if len(self.statistics) > 16:
                    # Keep the explicitly retained representatives during tuning.
                    oldest = next(k for k in self.statistics if k not in request.retained)
                    del self.statistics[oldest]
            self.statistics.move_to_end(key)
            result = band_recommendation.rank([self.statistics[key][1]], info['indices'])
            result['token'] = key
        with connect_database(self.registry.database) as db:
            db.execute('BEGIN')
            if self.context(db, cube, request)[1] != info:
                raise stale()
            if isinstance(request, Compare):
                self.origins(db, cube, ds, info, request)
        return result

    def request(self, identifier, request):
        cube = str(identifier)
        with self.registry.recycle.coordinator.job(), self.lock:
            # Read-only sampling never consults the draft/palette or replaces
            # a valid component selection and its revision-bound preview.
            if isinstance(request, (Recommend, Compare, Reuse)):
                with connect_database(self.registry.database) as db:
                    db.execute('BEGIN')
                    ds, info = self.context(db, cube, request)
                    if request.configuration != info['configuration']:
                        raise stale()
                    if isinstance(request, Reuse):
                        self.origins(db, cube, ds, info, request, request.band)
                        return dict(compatible=True)
                if ds.shape[0] * ds.shape[1] > 16_777_216:
                    raise DataError('BAND_SELECTION', '原图超过单波段选区的 16,777,216 像素上限')
                return self.recommend(cube, request, ds, info)
            applying = isinstance(request, Apply)
            if not applying:
                self.latest = None
            elif not self.latest or self.latest[:2] != (cube, request.token):
                raise stale()
            with connect_database(self.registry.database) as db:
                db.execute('BEGIN')
                ds, info = self.context(db, cube, request)
                if isinstance(request, Info):
                    return {k: info[k] for k in ('configuration', 'indices', 'unit', 'revision', 'reading', 'mode', 'scale')}
                if request.configuration != info['configuration'] or request.params.band not in info['indices']:
                    raise stale()
                self.origins(db, cube, ds, info, request, request.params.band)
                row = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?',
                                 (cube,)).fetchone()
                palette = self.sessions.drafts._labels(db, cube)
                if request.revision != (row[0] if row else 0):
                    raise stale()
            if ds.shape[0] * ds.shape[1] > 16_777_216:
                raise DataError('BAND_SELECTION', '原图超过单波段选区的 16,777,216 像素上限')
            source = self.source(cube, ds, info, applying)
            resources = self.sessions.resources
            lease = resources.lease(cube, required=False, restore=False) if resources else nullcontext()
            with lease, self.sessions._lock:
                return self.process(cube, request, ds, info, source, row, palette, applying)

    def process(self, cube, request, ds, info, source, row, palette, applying):
        params = request.params
        key = (info['configuration'], source, params.band)
        if not applying and self.plane and self.plane[0] == key:
            plane = self.plane[1]
        else:
            self.plane = None
            plane = bands.read_plane(ds, params.band)
            if plane.nbytes <= 32 * 1024**2:
                self.plane = key, plane
        if stamp(ds) != info['stamp']:
            self.plane = None
            raise stale()
        candidates, selected, stats = bands.segment(plane, params)
        # Do not call SessionStore._state on preview: palette reconciliation
        # there may persist a normalized document. Rasterizing a long polygon
        # history for every slider tick is costly. Cache one blank map (at
        # most 16 MiB), and always reconstruct it on application.
        available = selected.copy()
        document_key = None
        if row:
            document_key = (cube, plane.shape, row[0], sha256(row[1].encode()).hexdigest())
            if applying or not self.blank or self.blank[0] != document_key:
                self.blank = document_key, rasterize(json.loads(row[1]), plane.shape) == -1
            available &= self.blank[1]
        stats['available'] = int(available.sum())
        stats['overlap'] = stats['pixels'] - stats['available']
        binding = digest([cube, source, info, request.revision, document_key, palette, params.model_dump(), stats,
                          [ref.model_dump(mode='json') for ref in request.origins],
                          sha256(selected).hexdigest(), sha256(available).hexdigest()])

        def check(db):
            _, current = self.context(db, cube, request)
            if current != info or self.sessions.drafts._labels(db, cube) != palette:
                raise stale()
            self.origins(db, cube, ds, info, request, params.band)

        if not applying:
            image = bands.overlay(candidates, selected, available)
            with connect_database(self.registry.database) as db:
                db.execute('BEGIN')
                check(db)
                revision = db.execute('SELECT revision FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
                if request.revision != (revision[0] if revision else 0):
                    raise stale()
            token = secrets.token_hex(32) if stats['available'] else None
            self.latest = cube, token, binding
            return dict(**stats, overlay=image, token=token)

        if not stats['available'] or self.latest != (cube, request.token, binding):
            raise stale()
        label = str(request.label_id)
        if not any(entry[0] == label for entry in palette):
            raise DataError('INVALID_LABEL', '请选择本项目中的有效类别')
        provenance = dict(method='band_threshold', choice='band_manual', reviewed_label_id=label,
            project_id=str(request.project_id), cube_id=cube, source_hash=source, revision=request.revision,
            **params.model_dump(mode='json', exclude={'threshold'}), connectivity=8, protect_existing=True,
            threshold=stats['threshold'], threshold_method='otsu_256' if params.threshold is None else 'manual',
            threshold_unit=info['mode'], scale_factor=info['scale'], reading=info['reading'],
            wavelength=ds.wavelengths[params.band] if ds.wavelengths else None, wavelength_unit=info['unit'],
            measurement_revision=ds.metadata['measurement']['revision'],
            setting={k: info[k] for k in ('indices', 'revision', 'axis_hash', 'configuration')},
            selected_pixels=stats['pixels'], overlap=stats['overlap'], applied_pixels=stats['available'])
        self.sessions.edit(cube, available, action='confirm', label_id=label, source='algorithm',
                           provenance=provenance, expected_revision=request.revision, before_write=check)
        self.latest = self.blank = None
        return dict(applied=stats['available'])
