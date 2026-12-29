"""Project references. A selection is frozen only by explicit user action."""
from hashlib import sha256
from collections import Counter
import json
import zlib
from typing import Annotated, Literal

import numpy as np
from pydantic import Field, StrictBool

from contextlib import ExitStack
from pathlib import Path
import os
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.data.readers.measurement import LABELS, header_declaration, norm
from spectrumagent.exports import snapshots, region_map
from spectrumagent.exports.common import digest as file_digest
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from spectrumagent.extraction import kernel
from .purification import VERSION as PURIFICATION
from . import spectral_quality as quality
from .draft import Input
from .spectral_units import bandwidths, length_unit
from .labels import now
from .engines.sam import packed, unpacked

Token = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
Name = Annotated[str, Field(max_length=80)]
ALGORITHM = 'region-median-angle-v5'
V4_ALGORITHM = 'region-median-angle-v4'
LEGACY_ALGORITHM = 'region-median-angle-v3'
MAX_SPREAD = .25
MIN_SUPPORT = .8
ANGLE_TIE = 1e-8
STALE = '参考来源、用途或已保存内容已变化，请重新核对参考样本'
MEASUREMENT_CHANGED = '测量声明已变化，请重新预览并冻结参考谱'
MEASUREMENT_HINT = '，请在数据集列表的“测量信息”中核实'
UNKNOWN = ('unknown', '')


class Permission(Input):
    revision: int = 0
    key: Token
    object_id: Name = ''
    batch: Name = ''
    purpose: Literal['reference', 'test', 'exclude']
    allowed: StrictBool


class ReferenceRequest(Input):
    action: Literal['catalog', 'configure', 'preview', 'freeze']
    changes: list[Permission] = Field(default_factory=list, max_length=256)
    selected: list[Token] = Field(default_factory=list, max_length=256)
    targets: list[Annotated[str, Field(pattern=r'^[a-f0-9-]{36}$')]] = Field(default_factory=list, max_length=1000)
    grouping: Literal['object', 'batch'] = 'object'
    remaining_only: StrictBool = False
    cross_acquisition: StrictBool = False
    # Geometry only. Use the same reference quality and permission checks.
    edge_mode: Literal['spectral', 'sam', 'purify'] | None = None
    angle_limit: float | None = Field(default=None, strict=True, gt=0, le=90)
    standard_id: Token | None = None
    preview: Token | None = None


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode()).hexdigest()


def fail(reason=STALE):
    raise DataError('REFERENCE_INVALID', reason)


def bind(db, cube, operation, source, directory):
    # Called only in the transaction publishing this exact snapshot.
    parts = digest({'annotation/'+p: file_digest(directory/p) for p in snapshots.PARTS})
    db.execute('INSERT OR REPLACE INTO annotation_reference_proof VALUES (?,?,?,?)',
               (cube, operation, source, parts))
    return parts


def declaration(ds):
    return ds.metadata.get('measurement') or header_declaration(ds.metadata)


def measurement(ds):
    """Reject contradictory readings here. Completeness depends on the whole selection."""
    info = declaration(ds)
    if np.dtype(getattr(ds, 'dtype', None)).kind == 'c':
        fail(ds.name+' 为复数读数，不能直接比较实数光谱')
    if info['conflicts']:
        fail(ds.name+' 的头文件声明有冲突或无法识别：'+'、'.join(info['conflicts'])+MEASUREMENT_HINT)
    values = {k: norm(v) for k, v in info['values'].items()}
    if values['processing'] == 'processed':
        fail(ds.name+' 已额外预处理，不能与原始参考谱比较')
    check_quantity(values, getattr(ds, 'name', '当前图片'), ds.metadata['scale_applied'])
    return values


def check_quantity(values, name, scaled):
    quantity = values['quantity']
    if quantity == 'reflectance':
        if (values['imaging'] not in ('unknown', 'reflection')
                or values['calibration'] not in ('unknown', 'white_dark', 'calibrated')):
            fail(name+' 的成像方式或校正状态与反射率不符'+MEASUREMENT_HINT)
        if not scaled:
            fail(name+' 为原始 DN 读取模式，不能作为反射率比较')
    elif quantity in ('dn', 'intensity'):
        if values['calibration'] not in ('unknown', 'uncorrected', 'dark_only'):
            fail(name+' 的 DN 或强度仅支持同批次未校正或仅暗校正读数')
    elif quantity != 'unknown':
        fail(name+' 的物理量暂不支持参考谱匹配')


def require_reflectance(values, name, *, external=False):
    purpose = '外部标准谱' if external else '跨批次或采集条件'
    if values['quantity'] in ('dn', 'intensity'):
        fail(name+' 的 DN 或强度仅限同批次、同条件比较，不能用于'+purpose+'匹配')
    missing = [label for k, label in LABELS.items()
               if not (external and k == 'acquisition_batch') and values[k] in UNKNOWN]
    if missing:
        fail(f'{purpose}匹配需要完整测量信息，{name} 缺少'+'、'.join(missing)+MEASUREMENT_HINT)
    # check_quantity and measurement have already rejected inconsistent values.
    if values['quantity'] != 'reflectance':
        fail(name+' 必须明确为已校正的 0–1 反射率'+MEASUREMENT_HINT)


def axis(ds, *, legacy=False, indices=None):
    w = np.asarray(ds.wavelengths, float)
    name = getattr(ds, 'name', '当前图片')
    try:
        unit = length_unit(ds.metadata)
        widths = bandwidths(ds, unit)
    except ValueError as exc:
        fail(f'{name} 的{exc}')
    if (unit not in ('um', 'nm') or w.shape != (ds.shape[2],) or len(w) < 3
            or not np.isfinite(w).all() or np.any(np.diff(w) <= 0) or np.min(w) <= 0):
        fail(name+' 缺少可核实的波长轴或单位')
    spec = dict(wavelengths=w.tolist(), unit=unit, scale=ds.metadata['scale_factor'],
                processing='as_imported', fwhm=widths)
    if indices is not None:
        quality.validate(indices, ds.shape[2])
        spec.update(indices=indices, source_axis=dict(wavelengths=spec['wavelengths'], fwhm=widths, unit=unit),
                    wavelengths=w[indices].tolist(),
                    fwhm=None if widths is None else [widths[i] for i in indices])
    if legacy:
        # v3, v4 and early v5 hashed this literal for every scaled read.
        # Reconstruct it only for verification of a pre-declaration snapshot.
        if not ds.metadata.get('scale_applied'):
            fail('历史反射率轮次不能与原始 DN 混用')
        return dict(spec, mode='reflectance')
    return dict(spec, mode='scaled' if ds.metadata['scale_applied'] else 'raw_dn',
                measurement=measurement(ds))


def _compare_axis(actual, expected, name):
    if actual['unit'] != expected['unit']:
        fail(f"{name} 的波长单位为 {actual['unit']}，参考为 {expected['unit']}，请核对单位")
    if actual['wavelengths'] != expected['wavelengths']:
        fail(name+' 的波长轴与参考不同，请核对通道数和中心波长')
    if actual['fwhm'] != expected['fwhm']:
        if actual['fwhm'] is None or expected['fwhm'] is None:
            fail(name+' 与参考的 FWHM 带宽声明不完整，请核对头文件')
        for i, (width, other) in enumerate(zip(actual['fwhm'], expected['fwhm'])):
            if width != other:
                channel = actual['indices'][i]+1 if 'indices' in actual else i+1
                unit = actual['unit']
                fail(f'{name} 第 {channel} 通道 FWHM 带宽换算为 {width:g} {unit}，'
                     f'参考为 {other:g} {unit}，请核对带宽及单位')
        fail(name+' 的 FWHM 带宽数量与参考不同')


def compatible(actual, expected, name):
    if actual.get('source_axis') != expected.get('source_axis'):
        if actual.get('source_axis') and expected.get('source_axis'):
            _compare_axis(actual['source_axis'], expected['source_axis'], name)
        fail(name+' 的原始波长轴记录与参考不同，请重新核对')
    if actual.get('indices') != expected.get('indices'):
        fail(name+' 的有效波段与参考不同，请在数据集“波段质量”中统一配置')
    _compare_axis(actual, expected, name)
    if actual['mode'] != expected['mode'] or actual['scale'] != expected['scale']:
        fail(name+' 的读取模式或数值缩放系数与参考不同')
    # All non-measurement fields must still match exactly, including legacy axes.
    left, right = actual.copy(), expected.copy()
    values, common = left.pop('measurement', None), right.pop('measurement', None)
    if digest(left) != digest(right) or (values is None) != (common is None):
        fail(name+' 的光谱处理条件与参考不同')
    if common is None:
        return
    if 'acquisition_batch' not in common:
        # Only fully verified reflectance rounds (including historical v5)
        # omit the batch constraint. Never use partial matching for those.
        require_reflectance(values, name, external=True)
    # Accumulate known constraints across *all* references and targets. Missing
    # fields cannot hide a conflict between two later members of the round.
    common = common.copy()
    for key in common:
        value = values[key]
        if value in UNKNOWN:
            continue
        if common[key] not in UNKNOWN and value != common[key]:
            if key == 'acquisition_batch':
                require_reflectance(values, name)
                require_reflectance(expected['measurement'], '已选图片')
                continue
            fail(name+' 的'+LABELS[key]+'与参考不同，请核对“测量信息”或分开处理')
        common[key] = value
    check_quantity(common, name, actual['mode'] == 'scaled')
    return common


def check_axis(ds, spec):
    compatible(axis(ds, legacy='measurement' not in spec, indices=spec.get('indices')), spec, ds.name)


def is_reflectance(data, ds):
    spec = data['axis']
    return 'measurement' not in spec or declaration(ds)['values']['quantity'] == 'reflectance'


def declaration_stamp(ds):
    info = declaration(ds)
    return dict(source=info['source'], revision=info['revision'], values=info['values'],
                scale_source=ds.metadata.get('scale_source', 'unknown'))


def valid_pixels(ds, values, *, reflectance):
    good = np.isfinite(values).all(axis=-1)
    sentinel = quality.ignore_value(ds)
    if sentinel is not None:
        good &= ~(values == sentinel).any(axis=-1)
    if getattr(ds, 'saturation', None) is not None:
        good &= ~(values >= ds.saturation).any(axis=-1)
    if not reflectance:
        # No reflectance thresholds on counts. A direction still needs a
        # finite non-zero norm, and header ignore values apply in either mode.
        with np.errstate(over='ignore', invalid='ignore'):
            lengths = np.linalg.norm(values.astype(float, copy=False), axis=-1)
        return good & np.isfinite(lengths) & (lengths > 0)
    mean = values.mean(axis=-1)
    return (good & (values.max(axis=-1) <= 1.000001) & (values.min(axis=-1) >= 0)
            & (mean > 1e-5) & (mean < .99999))


def _invalid_causes(raw, keep):
    bad = ~keep
    if not bad.any():
        return {}
    finite = np.isfinite(raw).all(axis=-1)
    with np.errstate(invalid='ignore'):
        mx = raw.max(axis=-1); mn = raw.min(axis=-1); mean = raw.mean(axis=-1)
    sat = bad & finite & ((mx > 1.000001) | ((mn >= 0) & (mean >= .99999)))
    dark = bad & finite & ~sat & (mn >= 0) & (mean <= 1e-5)
    neg = bad & finite & ~sat & ~dark & (mn < 0)
    other = bad & finite & ~sat & ~dark & ~neg
    parts = [(int(dark.sum()), '过暗'), (int(sat.sum()), '饱和或超范围'),
             (int(neg.sum()), '负值'), (int((bad & ~finite).sum()), '非有限值'),
             (int(other.sum()), '无效值声明或异常')]
    return {name: count for count, name in parts if count}


# Budgets in float64 elements, not limits on the region being annotated.
_CACHE_VALUES = 6_000_000
_BLOCK_VALUES = 1_000_000


class _RegionSpectra:
    """Read row-major pixel coordinates lazily, including on the strict voting pass."""
    def __init__(self, ds, coords, check):
        self.ds, self.coords, self.check = ds, coords, check

    def __len__(self):
        return len(self.coords)

    def __getitem__(self, rows):
        return self.read(self.coords[rows], 0, self.ds.shape[2])

    def read(self, coords, first, end):
        values = np.empty((len(coords), end-first), float)
        partial = end-first < self.ds.shape[2] and hasattr(self.ds, 'read_subimage')
        bands = range(first, end) if partial else None
        # Coordinates come from row-major masks. Group adjacent rows without
        # sorting the points again on every pass through the bands.
        if not len(coords):
            return values
        ends = np.flatnonzero(coords[1:, 0] != coords[:-1, 0]) + 1
        start = 0
        for stop in (*ends, len(coords)):
            self.check()
            y = int(coords[start, 0])
            positions = slice(start, stop)
            start = stop
            x = coords[positions, 1]
            left, right = int(x.min()), int(x.max())+1
            if partial:
                block = self.ds.read_subimage([y], range(left, right), bands)
            else:
                block = self.ds.read_region(y, y+1, left, right)[:, :, first:end]
            values[positions] = block[0, x-left]
        return values


class _RegionQualityError(DataError):
    """A single unusable region, distinct from an invalid dataset or snapshot."""


def pixels(ds, coords, check, result=None, *, reflectance, positions=None):
    bands = ds.shape[2]
    step = max(1, _BLOCK_VALUES // bands)
    source = _RegionSpectra(ds, coords, check)
    cache = np.empty((len(coords), bands), float) if len(coords)*bands <= _CACHE_VALUES else None
    keep = np.empty(len(coords), bool)
    reasons = Counter()
    valid = 0
    for offset in range(0, len(coords), step):
        block = source[offset:offset+step]
        good = valid_pixels(ds, block, reflectance=reflectance)
        keep[offset:offset+step] = good
        count = int(good.sum())
        if count != len(block):
            if reflectance:
                reasons.update(_invalid_causes(block, good))
            else:
                cause = ('无效值、非有限值、声明饱和或零范数' if getattr(ds, 'saturation', None) is not None
                         else '无效值、非有限值或零范数')
                reasons[cause] += len(block)-count
        if cache is not None:
            cache[valid:valid+count] = block if count == len(block) else block[good]
        valid += count
        del block
    if result is not None:
        result.update(valid_pixels=valid, valid_fraction=valid/max(len(coords),1))
    if valid < 4 or valid < .8*len(coords):
        causes = '、'.join(f'{name} {count}' for name, count in reasons.items())
        raise _RegionQualityError(
            'REFERENCE_INVALID',
            f'有效光谱不足 4 像素或低于 80%：区域共 {len(coords)} 像素，有效 {valid} 像素'
            f'（{100*valid/max(len(coords),1):.0f}%）'
            + (f'；无效原因：{causes}' if causes else '')
            + '。请收缩或重画该区域，避开暗背景、过曝和坏像素；若作为参考样本，请先取消勾选该区域')
    filtered = coords[keep] if cache is None or positions is not None else None
    if positions is not None:
        positions.append(filtered)
    values = cache[:valid] if cache is not None else _RegionSpectra(ds, filtered, check)
    # Each band sees every valid pixel. Combining medians of spatial chunks
    # would change both the reference and the angle of a candidate.
    width = max(1, _BLOCK_VALUES // valid)
    center = np.empty(bands, float)
    for first in range(0, bands, width):
        check()
        end = min(first+width, bands)
        slab = (values[:, first:end].copy() if cache is not None else
                values.read(values.coords, first, end))
        center[first:end] = np.median(slab, axis=0, overwrite_input=True)
        del slab
    norm = np.linalg.norm(center)
    if norm <= 1e-8:
        raise _RegionQualityError('REFERENCE_INVALID', '区域中位光谱为零')
    # Chord distance between unit spectra ignores multiplicative illumination.
    # At least 80% must be compact, even when the majority is identical.
    residual = np.empty(valid, float)
    for offset in range(0, valid, step):
        check()
        delta = unit(values[offset:offset+step])
        delta -= center/norm
        residual[offset:offset+step] = np.linalg.norm(delta, axis=1)
        del delta
    rank = int(np.ceil(.8 * len(values))) - 1
    residual.partition(rank)
    spread = float(residual[rank])
    return values, dict(curve=center.tolist(), valid=len(values), pixels=len(coords),
                        spread=spread, method='region_median')


def identity(source, region, label, coords):
    # Independent of the publication ticket, but sensitive to even one lost pixel.
    support = sha256(np.asarray(coords, dtype='<i4').tobytes()).hexdigest()
    return digest([source, region, label, support])


def index_previous(db, cube, directory, shape):
    """Backfill pre-upgrade assignments while their proven snapshot still exists."""
    if not db.execute("""SELECT 1 FROM annotation_reference_usage LEFT JOIN
            annotation_reference_identity USING(identity) WHERE cube_id=? AND fingerprint IS NULL""",
            (cube,)).fetchone():
        return
    prior = db.execute('SELECT operation, source_hash, parts FROM annotation_reference_proof WHERE cube_id=?',
                       (cube,)).fetchone()
    if not prior or not directory.is_dir():
        return
    operation, source, parts = prior
    if digest({'annotation/'+p:file_digest(directory/p) for p in snapshots.PARTS}) != parts:
        return
    doc = json.loads((directory/'annotation.json').read_text('utf8'))
    labels = json.loads((directory/'label_index.json').read_text('utf8'))
    owner, index = region_map.replay(doc, cube, shape)
    regions = {r['region_id']:r for r in doc['regions']}
    for item, coords in zip(index, region_map.supports(owner, len(index))):
        rid = item['region_id']
        region = regions[rid]
        label = labels[str(region['class_index'])]
        key = digest([cube, operation, parts, rid, label])
        if db.execute('SELECT 1 FROM annotation_reference_usage WHERE identity=?',(key,)).fetchone():
            fp = identity(source, region, label, coords)
            db.execute('INSERT OR IGNORE INTO annotation_reference_identity VALUES (?,?,?,?)',
                       (key, fp, rid, cube))


def saved_regions(doc, cube, shape, labels, source):
    """Prepare final supports outside the publication write transaction."""
    owner, index = region_map.replay(doc, cube, shape)
    regions = {r['region_id']: r for r in doc['regions']}
    result = []
    for item, coords in zip(index, region_map.supports(owner, len(index))):
        region = regions[item['region_id']]
        label = labels[region['class_index']]
        if len(coords) >= 4 and not provenance_status(region, source, label)[1]:
            result.append((region['region_id'], label, identity(source, region, label, coords)))
    return result


def provenance_status(region, source, label):
    provenance = region.get('provenance') or {}
    method = provenance.get('method')
    origin = provenance.get('choice') or region['source']
    if method == 'band_threshold':
        return origin, '波段阈值选区仅用于几何标注，不参与参考谱学习'
    if method == 'automatic_l2':
        if (provenance.get('review_status') != 'human_accepted' or provenance.get('source_hash') != source
                or provenance.get('reviewed_label_id') != label or not provenance.get('auto_job_ref')
                or not provenance.get('auto_candidate_ref')):
            return origin, '人工核查来源无法核实'
        return ('manual_l2' if origin == 'manual' else origin), ''
    if region['source'] == 'model' and not method and provenance.get('candidate_ref'):
        return 'sam_manual', ''
    return origin, '' if region['source'] in ('manual', 'algorithm') else '无法核实人工来源'


def prior_assignments(usage, cube, binary):
    # Exact support is required to inherit grouping. An explicit opt-out also
    # survives relabeling or trimming the same region on the same source.
    previous, excluded = {}, {}
    for u in usage.values():
        if u['cube_id'] != cube or u.get('retired') or not u['fingerprint']:
            continue
        previous[u['fingerprint']] = u
        if u['binary'] == binary:
            if u['purpose'] == 'exclude' or u['purpose'] == 'reference' and not u['allowed']:
                excluded[u['region_id']] = u
            else:
                excluded.pop(u['region_id'], None)
    return previous, excluded


def inherited_usage(prior):
    # Historical tests stay independently releasable. Their scope is enforced
    # by restrictions() even when the new snapshot has different geometry.
    if prior and prior['purpose'] != 'test':
        return prior['purpose'], prior['allowed']
    return 'reference', True


def authorize_saved(db, project, cube, operation, parts, image, binary, regions):
    """Called after finish, in the same transaction as the receipt and proof."""
    if cube not in confirmed_cube_ids(db, only={cube}):
        fail('保存确认状态不一致')
    previous, excluded = prior_assignments(permissions(db, project, cube=cube), cube, binary)
    assignments, identities = [], []
    for rid, label, fp in regions:
        key = digest([cube, operation, parts, rid, label])
        prior = previous.get(fp)
        purpose, allowed = inherited_usage(excluded.get(rid, prior))
        assignments.append((key, project, cube, binary, prior['object_id'] if prior else '',
                            prior['batch'] if prior else '', purpose, allowed, 0))
        identities.append((key, fp, rid, image))
    db.executemany('INSERT INTO annotation_reference_usage VALUES (?,?,?,?,?,?,?,?,?)', assignments)
    db.executemany('INSERT INTO annotation_reference_identity VALUES (?,?,?,?)', identities)


class Usage(dict):
    """Keep test checks proportional to the number of holds, not all saved regions."""
    def __init__(self, entries):
        super().__init__(entries)
        self.tests = [r for r in self.values() if r['purpose'] == 'test']


def permissions(db, project, *, cube=None):
    retired = {k for k, in db.execute('SELECT identity FROM annotation_reference_audit '
                                     'WHERE project_id=? AND successor IS NULL', (project,))}
    return Usage({key:dict(key=key, object_id=obj, batch=batch, purpose=purpose, allowed=bool(allowed),
                     revision=rev, cube_id=cube, binary=binary, fingerprint=fp,
                     region_id=region or '旧区域', image=image or cube, **({'retired': True} if key in retired else {}))
            for key,obj,batch,purpose,allowed,rev,cube,binary,fp,region,image in db.execute(
                'SELECT identity,object_id,batch,purpose,allowed,revision,cube_id,binary_hash,'
                'fingerprint,region_id,image FROM annotation_reference_usage LEFT JOIN '
                'annotation_reference_identity USING(identity) WHERE project_id=? AND (? IS NULL OR cube_id=?) '
                'ORDER BY annotation_reference_usage.rowid', (project, cube, cube))})


def test_binding(db, rows, grouping):
    """Validate all proposed region assignments together, including multi-object bridges."""
    from spectrumagent.experiments import source_use
    images = [source_use.image(r['cube_id'], r.get('binary'), r) for r in rows]
    graph = source_use.Graph(db, images)
    relevant = set()
    for row, image in zip(rows, images):
        group = graph.group(image, grouping)
        if row['purpose'] == 'test' and group & graph.developed:
            fail(source_use.TUNED)
        if row['purpose'] == 'test' and group & graph.conflicts:
            fail('实物编号或来源冲突，请先核对历史映射，再登记独立测试。')
        relevant.update(group)
    return graph.binding(relevant)


def replace_usage(db, project, old, successor):
    db.execute('INSERT INTO annotation_reference_audit VALUES (?,?,?,?,?)',
               (project, old['key'], json.dumps(old, ensure_ascii=False), successor, now()))
    db.execute('DELETE FROM annotation_reference_usage WHERE identity=? AND project_id=?',
               (old['key'], project))


def _file_stamp(dataset):
    def stamp(path):
        st = Path(path).stat()
        return path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    return stamp(dataset.header_path), stamp(dataset.data_path)


def confirmed_snapshot(sessions, db, cube, proof):
    operation, _, parts = proof
    snap = snapshots.capture(sessions, cube)
    doc = snap.document
    row = db.execute("""SELECT c.annotation_version_id,c.document_sha256,d.document_json,i.result
        FROM annotation_confirmation_state c JOIN annotation_draft d USING(cube_id)
        JOIN annotation_save_item i USING(cube_id) WHERE i.operation=? AND c.cube_id=?
        AND d.revision=c.draft_revision""", (operation,cube)).fetchone()
    if (not row or row[0] != snap.version_id or row[1] != digest(doc) or doc != json.loads(row[2])
            or (json.loads(row[3] or '{}').get('saved') or {}).get('id') != row[0]
            or digest(snap.parts) != parts or doc['cube_id'] != cube):
        fail('正式快照、保存回执与确认草稿不一致')
    return snap


def capture(service, db, cube, proof, labels, usage, extract=False, *, instances=False, browse=False, grouping_mode="object"):
    operation, source, parts = proof
    snap = confirmed_snapshot(service.sessions, db, cube, proof)
    doc = snap.document
    ds, _ = service.registry.readable(cube, db=db)
    # Only the read-only listing can reuse display rows. Configure, freeze,
    # extraction and save never consume this cache.
    cacheable = browse and not instances and not extract and os.environ.get('SPECTRUMAGENT_SOURCE_HASH_POLICY') != 'strict'
    if cacheable:
        slot = (projects.current(db), cube)
        stamp = (_file_stamp(ds), proof, snap.generation, ds.name, declaration_stamp(ds),
                 quality.selection(db, cube), digest(labels), digest([u for u in usage.values() if u['cube_id'] == cube]))
        cached = service.catalog_previews.get(slot)
        if cached and cached[0] == stamp:
            snapshots.check(service.sessions, snap)
            return [r.copy() for r in cached[1]], cached[2]
    if service.sam.superpixels.source_identity(cube, full=True)[0] != source:
        fail('确认后原始文件已改变')
    # Geometry evaluation does not require a calibrated wavelength axis.
    if not instances:
        indices, setting = quality.current(db, cube, ds, source)
        spec = dict(axis(ds, indices=indices), declaration=declaration_stamp(ds), setting=setting)
        spectral = quality.selected(ds, spec)
    binary = file_digest(ds.data_path)
    groups = kernel.selections([kernel.Raster(cube, ds, snap, {}, {})], kernel.declaration('region_median', {}))
    regions = {r['region_id']:r for r in doc['regions']}
    document_hash = digest(doc)
    previous, excluded = prior_assignments(usage, cube, binary)
    result = []
    for group in groups:
        region = regions[group.region_id]
        label = snap.label_index[str(group.class_index)]
        definition = doc['classes'][group.class_index]
        current = labels.get(label)
        if instances and (not current or current[:2] != (definition['code'], definition['name'])):
            fail('正式标注类别已删除或身份变化')
        key = digest([cube, operation, parts, group.region_id, label])
        fingerprint = identity(source, region, label, group.pixels)
        meta = usage.get(key)
        prior = previous.get(fingerprint)
        if prior and prior['key'] == key:
            prior = None
        grouping = meta or prior or {}
        purpose, allowed = ((meta['purpose'], meta['allowed']) if meta
                            else inherited_usage(excluded.get(group.region_id, prior)))
        origin, reason = provenance_status(region, source, label)
        if not current or current != (definition['code'], definition['name'], 0):
            reason = '背景、标签已删除或类别身份变化'
        if group.original < 4:
            reason = '最终有效区域不足 4 像素'
        row = dict(key=key, cube_id=cube, region_id=group.region_id, label_id=label,
                   name=definition['name'], code=definition['code'], document_hash=document_hash, image=ds.name, binary=binary, source_hash=source,
                   operation=operation, version=snap.version_id, parts=parts, pixels=group.original,
                   origin=origin, reason=reason, fingerprint=fingerprint,
                   inherited=prior['key'] if prior else None, object_id=grouping.get('object_id',''),
                   batch=grouping.get('batch',''), purpose=purpose,
                   allowed=bool(allowed and not reason), revision=meta['revision'] if meta else 0)
        if not meta and not reason:
            # Old publications may have a partial or empty ledger. Only a verified
            # snapshot can supply a default, never a draft or a missing proof.
            row['derived'] = True
        if extract and key in extract and not reason:
            if not row['allowed'] or purpose != 'reference' or reserved(usage, row, grouping_mode):
                fail('参考区域已排除或与独立测试数据重叠')
            counts = {}
            try:
                _, stats = pixels(spectral, np.asarray(group.pixels), lambda: None, counts,
                                  reflectance=spec['measurement']['quantity'] == 'reflectance')
            except _RegionQualityError as exc:
                row.update(valid=counts['valid_pixels'], quality_issue=exc.payload.detail)
            except DataError as exc:
                owner = f"{definition['name']} · {ds.name}"
                if grouping.get('object_id'):
                    owner += f"（实物 {grouping['object_id']}）"
                raise DataError(exc.code, f'{owner}：{exc.payload.detail}') from None
            else:
                if stats['spread'] > MAX_SPREAD:
                    row.update(valid=stats['valid'], spread=stats['spread'],
                               quality_issue=f"参考区域离散度 {stats['spread']:.4g} 超过 {MAX_SPREAD}，可能混合")
                else:
                    row.update(stats)
        result.append(row)
    snapshots.check(service.sessions, snap)
    if service.sam.superpixels.source_identity(cube, full=True)[0] != source:
        fail()
    if instances:
        return result, groups, snap
    if cacheable and len(result) <= 1000 and _file_stamp(ds) == stamp[0]:
        with service.sessions._lock:
            cache = service.catalog_previews
            if len(cache) >= 32 and slot not in cache:
                cache.pop(next(iter(cache)))
            cache[slot] = stamp, [r.copy() for r in result], spec
    return result, spec


def selected_cubes(db, project, selected, usage, allowed_cubes, check):
    """Locate old keys without reading any raw cube. capture rechecks all evidence."""
    from .image_class import saved_ids
    wanted = {usage[k]['cube_id'] for k in selected if k in usage}
    missing = set(selected).difference(usage)
    if not missing:
        return wanted
    for cube, op, parts, document in db.execute("""
            SELECT p.cube_id,p.operation,p.parts,d.document_json
            FROM annotation_reference_proof p JOIN dataset_registry r ON r.id=p.cube_id
            JOIN annotation_confirmation_state c USING(cube_id)
            JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
            WHERE r.project_id=? AND NOT EXISTS (
                SELECT 1 FROM annotation_review_open o WHERE o.cube_id=p.cube_id)""", (project,)):
        check()
        if allowed_cubes is not None and cube not in allowed_cubes:
            continue
        labels = saved_ids(db, cube)
        if len(labels) != 1:
            continue
        label = labels.pop()
        for region in json.loads(document)['regions']:
            key = digest([cube, op, parts, region['region_id'], label])
            if key in missing:
                wanted.add(cube)
                missing.remove(key)
                if not missing:
                    return wanted
    fail()


def catalog(service, db, project, selected=None, *, allowed_cubes=None, check=lambda: None, browse=False,
            grouping='object'):
    usage = permissions(db, project)
    labels = {key:(code, name, bg) for key,code,name,bg in db.execute(
        'SELECT id,code,name,is_background FROM label WHERE project_id=? AND deleted_at IS NULL',(project,))}
    wanted = selected_cubes(db, project, selected, usage, allowed_cubes, check) if selected else allowed_cubes
    if selected:
        if skipped_members(db, project, wanted):
            fail('参考包含已明确跳过的图片，请重新选择')
        if any(test['cube_id'] in wanted for test in usage.tests):
            fail('参考与独立测试数据重叠')
    confirmed = set(confirmed_cube_ids(db, only=wanted))
    rows, skipped, axes = [], [], {}
    names = service.registry.display_names()
    for cube, op, source, parts in db.execute("""SELECT d.id,p.operation,p.source_hash,p.parts
        FROM dataset_registry d LEFT JOIN annotation_reference_proof p ON p.cube_id=d.id
        WHERE d.project_id=? ORDER BY d.rowid""", (project,)).fetchall():
        check()
        if allowed_cubes is not None and cube not in allowed_cubes or wanted is not None and cube not in wanted:
            continue
        try:
            if cube not in confirmed:
                if db.execute('SELECT 1 FROM annotation_review_open WHERE cube_id=?', (cube,)).fetchone():
                    fail('核查尚未完成')
                if not db.execute('SELECT 1 FROM annotation_version WHERE cube_id=?', (cube,)).fetchone():
                    fail('尚未正式保存')
                fail('存在未保存修改或类别冲突')
            if not op:
                fail('旧记录缺少确认时的源文件凭据')
            groups, spec = capture(service, db, cube, (op, source, parts), labels, usage, selected, browse=browse,
                                   grouping_mode=grouping)
            rows.extend(groups)
            axes[cube] = spec
        except (DataError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            skipped.append(dict(cube_id=cube, image=names.get(cube, cube),
                                reason=exc.as_dict()['detail'] if isinstance(exc,DataError) else '无法验证原图或快照'))
    return rows, skipped, axes


def group_id(value):
    """Compare registered names without rewriting the original declaration."""
    return (value or '').strip().casefold()


def group_counts(rows):
    return {field: len({group_id(r[field]) for r in rows} - {''}) for field in ('object_id', 'batch')}


def overlaps_target(usage, cube, rows, grouping):
    fields = ('object_id', 'batch') if grouping == 'batch' else ('object_id',)
    for field in fields:
        ids = {group_id(r[field]) for r in rows} - {''}
        if any(t['cube_id'] == cube and group_id(t[field]) in ids for t in usage.values()):
            return True
    return False


def restrictions(usage, row, grouping):
    """Also protect historical matches when an edit left the identity ambiguous."""
    for test in getattr(usage, "tests", usage.values()):
        if test['purpose'] != 'test':
            continue
        why = []
        if test['cube_id']==row['cube_id'] or test['binary']==row['binary']:
            why.append('同图或相同原始数据')
        for field, name in (('object_id','实物'), ('batch','批次')):
            key = group_id(test[field])
            if field=='batch' and grouping!='batch' or not key:
                continue
            if key == group_id(row[field]):
                why.append(name+' '+test[field])
            elif not group_id(row[field]) and any(
                    (old['cube_id']==row['cube_id'] or old['binary']==row['binary'])
                    and group_id(old[field]) == key for old in usage.values()):
                why.append('请重新核对'+name+'，历史登记与测试样品重叠')
        if why:
            yield test['image']+' / '+test['region_id']+' · '+'、'.join(why)


def reserved(usage, row, grouping):
    return any(restrictions(usage, row, grouping))


def angle(a,b):
    return np.degrees(np.arccos(np.clip(a @ b.T, -1, 1)))


def unit(values):
    return values / np.linalg.norm(values, axis=-1, keepdims=True)


def calibrate(rows, grouping):
    """Leave a whole object (and, optionally, batch) out. Never use test items."""
    if not rows:
        return dict(algorithm=ALGORITHM, grouping=grouping, comparisons=0, max_angle=None, min_gap=None,
                    reason='没有可靠参考区域，请重新选择样本或仅评估分割')
    objects = [group_id(r['object_id']) for r in rows]
    groups = objects if grouping == 'object' else [group_id(r['batch']) for r in rows]
    vectors = unit(np.asarray([r['curve'] for r in rows]))
    distances = angle(vectors,vectors)
    intra, inter, margins = [], [], []
    missing = Counter()
    for i,r in enumerate(rows):
        if not groups[i] or not objects[i]:
            missing['缺少实物编号' if not objects[i] else '缺少留组批次'] += 1
            continue
        other = [j for j,t in enumerate(rows) if groups[j] and groups[j] != groups[i]
                 and objects[j] and objects[j] != objects[i] and t['binary'] != r['binary']]
        same = [distances[i,j] for j in other if rows[j]['label_id']==r['label_id']]
        diff = [distances[i,j] for j in other if rows[j]['label_id']!=r['label_id']]
        if same and diff:
            intra.append(min(same))
            inter.append(min(diff))
            margins.append(min(diff)-min(same))
        else:
            missing['缺同类和异类对照' if not same and not diff else '缺同类对照' if not same else '缺异类对照'] += 1
    reason = ''
    if len(margins) != len(rows):
        detail = '、'.join(f'{n} 条{why}' for why, n in missing.items())
        reason = f'缺少独立同类或异类对照（{detail}），光谱结果仅供参考'
    elif min(margins) <= 1e-5 or max(intra) >= min(inter):
        reason = '同类与异类光谱距离重叠，无法可靠校准，仅展示证据，不预填或批量采纳'
    return dict(algorithm=ALGORITHM, grouping=grouping, comparisons=len(margins),
                max_angle=float(min(max(intra)*1.5+min(inter)*.05, min(inter)*.45)) if not reason else None,
                min_gap=float(min(margins)*.25) if not reason else None, reason=reason)


def _saved_rescan(db, cube):
    # Only a clean, confirmed version can be the starting point for replacement.
    from . import image_class, review
    row = db.execute("""SELECT c.annotation_version_id,c.draft_revision,c.document_sha256,d.document_json
        FROM annotation_confirmation_state c JOIN annotation_draft d USING(cube_id)
        WHERE c.cube_id=? AND c.draft_revision=d.revision
        AND NOT EXISTS (SELECT 1 FROM annotation_review_open WHERE cube_id=c.cube_id)
        AND c.annotation_version_id=(SELECT id FROM annotation_version WHERE cube_id=c.cube_id
                                    ORDER BY version_no DESC LIMIT 1)""", (cube,)).fetchone()
    if not row or digest(json.loads(row[3])) != row[2] or not image_class.eligible(db, cube):
        return None
    job = review.latest(db, cube) or {}
    if job.get('status') in ('queued', 'running', 'canceling'):
        return None
    label = next(iter(image_class.saved_ids(db, cube)))
    return dict(token=digest(['saved', cube, *row[:3], label, job.get('job_ref')]),
                label_id=label, folder_batch=None, density=job.get('statistics', {}).get('density'),
                cache_missing=False, saved=True)


def quick_state(service, db, cube, *, rescans=None):
    """Separate a previously generated proposal from an actual human edit."""
    if db.execute('SELECT 1 FROM annotation_version WHERE cube_id=?', (cube,)).fetchone() or (
            service.paths.exports / cube / 'manifest.json').exists():
        if rescans is not None and (target := _saved_rescan(db, cube)):
            rescans[cube] = target
        return 'saved'
    if db.execute('SELECT 1 FROM annotation_draft WHERE cube_id=? AND revision>0', (cube,)).fetchone():
        return 'draft'
    if db.execute('SELECT 1 FROM annotation_reference_usage WHERE cube_id=?', (cube,)).fetchone():
        return 'protected'
    from . import contours, review, schemes
    job = review.latest(db, cube)
    if not job:
        return 'review' if db.execute('SELECT 1 FROM annotation_review_open WHERE cube_id=?',
                                      (cube,)).fetchone() else 'new'
    if job['status'] in ('queued', 'running', 'canceling'):
        return 'busy'
    if (job.get('history') or job.get('image_review') or job.get('covered_count')
            or not job.get('image_label_id')
            or any(c['status'] != 'pending' or c.get('parent_ref') for c in job['candidates'])):
        return 'review'
    # A failed first search can leave a review-open marker without any work
    # to review. Keep it eligible for a fresh search with the selected samples.
    if (job['status'] == 'failed' and not job['candidates'] and job.get('retry_digest')
            and not job.get('prior_open') and not job.get('restore_ref')
            and job['request'].get('reference_id')
            and (job.get('error') or {}).get('code') == 'CACHE_MEMORY_BUDGET'):
        return 'new'
    if (not job['candidates'] and job['status'] in ('ready','failed','interrupted','canceled')
            and not job['request'].get('reference_id')):
        return 'retry'
    if job['status'] == 'ready' and job['candidates']:
        issue = contours.cache_issue(db, cube, job, refreshing=True)
        # A lost cache must never make an image eligible for an ordinary batch.
        # Offer a separate, confirmed search only for untouched proposals.
        if (rescans is not None and issue in (None, contours.CACHE_MISSING)
                and job.get('mode') in (None, 'prefill') and not job['request'].get('reference_id')):
            from . import image_class
            try:
                image_class.verify_job(db, cube, job, service)
            except (DataError, ValueError, OSError):
                pass
            else:
                rescans[cube] = dict(
                    token=digest([cube, job['job_ref'], job.get('configuration_id'), job.get('cache_key'),
                                  job['image_label_id'], job.get('folder_check')]),
                    label_id=job['image_label_id'], folder_batch=job.get('folder_batch'),
                    density=job.get('statistics', {}).get('density'), cache_missing=bool(issue))
                if issue and schemes.uses_index(job.get('scheme')):
                    rescans[cube]['index_scheme'] = job['scheme']
        if contours.bound_key(job) and not issue:
            return 'pending'
    return 'unavailable'


def require_rescan(service, db, cube, token, folder_batch, label_id):
    rescans = {}
    quick_state(service, db, cube, rescans=rescans)
    target = rescans.get(cube)
    if (not target or target['token'] != token or target['folder_batch'] != folder_batch
            or (not folder_batch and target['label_id'] != label_id)):
        raise DataError('AUTO_RISK', '原轮廓、图片类别或核查进度已变化，请刷新后重新确认本图')
    return target


def quick_target(service, db, cube):
    return quick_state(service, db, cube) in ('new', 'pending')


def skipped_members(db, project, ids):
    """An independent reference grant cannot undo an explicit scope exclusion."""
    return {cube for (cube,) in db.execute("""
        SELECT e.cube_id FROM folder_expectation e JOIN folder_batch b ON b.id=e.batch_id
        WHERE b.project_id=? AND b.undone IS NULL AND e.cube_id IN (SELECT value FROM json_each(?))
          AND e.rowid=(SELECT max(rowid) FROM folder_expectation WHERE cube_id=e.cube_id)
          AND json_extract(e.detail,'$.handling')='skip'""", (project, json.dumps(list(ids))))}


def manual_source(row):
    return row['origin'] in ('manual', 'manual_l2', 'reclassified', 'sam_manual', 'algorithm')


def independent_sample(row):
    # The old quick form generated a unique placeholder *per region*. It
    # cannot establish leave-object-out independence across acquisitions.
    import re
    return bool(group_id(row['object_id']) and not re.fullmatch(
        r'样本-[0-9a-f]{10}', group_id(row['object_id'])) and
        (manual_source(row) or row['origin'] in ('image', 'batch', 'folder')))


def material_library(data):
    frozen = data.get('material') or {}
    if frozen.get('version') != 1 or frozen['params']['algorithm'] != ALGORITHM:
        fail('旧轮次缺少独立材质校准，请重新冻结参考谱')
    examples = [r for r in data['examples'] if independent_sample(r)]
    if [r['key'] for r in examples] != frozen['keys']:
        fail()
    return dict(data, examples=examples, params=frozen['params'])


def plan(service, db, project, req, rows, axes):
    selected = set(req.selected)
    examples = [r for r in rows if r['key'] in selected]
    if (not req.targets or not examples or len(set(req.targets)) != len(req.targets)
            or len(selected) != len(req.selected) or len(examples) != len(selected)
            or {r['key'] for r in examples} != selected):
        fail('请选择有效的参考区域和目标图片，排除重复或过期项')
    usage = permissions(db, project)
    declarations = {cube: item['declaration'] for cube, item in axes.items()}
    settings = {cube: item['setting'] for cube, item in axes.items()}
    spectra = {cube: {k:v for k,v in item.items() if k not in ('declaration', 'setting')} for cube, item in axes.items()}
    spec = spectra[examples[0]['cube_id']].copy()
    names = {r['cube_id']: r['image'] for r in examples}
    for cube, name in names.items():
        spec['measurement'] = compatible(spectra[cube], spec, name)
    seen = {}
    objects, batches = {}, {}
    for r in examples:
        if (r['reason'] or not r['allowed'] or r['purpose']!='reference' or reserved(usage,r,req.grouping)):
            fail('选择包含禁用项、测试数据或同实物重叠')
        if seen.setdefault(r['binary'],r['cube_id']) != r['cube_id']:
            fail('不同图片的文件内容相同，请只选择一份')
        obj, batch = group_id(r['object_id']), group_id(r['batch'])
        if obj and objects.setdefault(obj, r['label_id']) != r['label_id']:
            fail('同一实物的类别不一致，请核对编号')
        if req.grouping == 'batch' and obj and batches.setdefault(obj, batch) != batch:
            fail('同一实物跨多个批次，不能按批次隔离')
    targets = {}
    for cube in req.targets:
        projects.require(db, 'cube', cube)
        if req.remaining_only and not quick_target(service, db, cube):
            fail('目标图片已有标注或核查进度，请重新打开剩余图片列表')
        ds, _ = service.registry.readable(cube, db=db)
        source = service.sam.superpixels.source_identity(cube,full=True)[0]
        indices, settings[cube] = quality.current(db, cube, ds, source)
        spec['measurement'] = compatible(axis(ds, indices=indices), spec, ds.name)
        names[cube] = ds.name
        declarations[cube] = declaration_stamp(ds)
        if file_digest(ds.data_path) in seen or overlaps_target(usage, cube, examples, req.grouping):
            fail('目标与参考为同一图片、相同文件内容或同一留出组')
        targets[cube] = dict(name=ds.name, source=source,
                             state=target_state(db,cube))
    # Acquisition batches are unrelated to the optional holdout group IDs.
    known_batches = {norm(stamp['values']['acquisition_batch']) for stamp in declarations.values()}
    cross = req.cross_acquisition or len(known_batches.difference(UNKNOWN)) > 1
    if cross or req.standard_id:
        for cube, stamp in declarations.items():
            require_reflectance(stamp['values'], names[cube], external=not cross)
        spec['measurement'].pop('acquisition_batch')
    # Validate the entire selection and target isolation above. Only reliable
    # curves enter calibration, refinement and matching. Bind exclusions to
    # the preview digest without putting rejected spectra in the library.
    skipped = [dict(key=r['key'], image=r['image'], region_id=r['region_id'], name=r['name'],
                    valid=r['valid'], pixels=r['pixels'], spread=r.get('spread'), reason=r['quality_issue'])
               for r in examples if 'quality_issue' in r]
    examples = [r for r in examples if 'quality_issue' not in r]
    if len(examples)*len(spec['wavelengths']) > 1_000_000:
        fail('本轮参考谱数据过大，请减少选入的区域')
    if req.edge_mode == 'purify':
        params = dict(algorithm=PURIFICATION, grouping=req.grouping, comparisons=0,
                      max_angle=None, min_gap=None, reason='' if examples else '没有有效的人工前景参考谱')
    else:
        params = calibrate(examples, req.grouping)
    if req.angle_limit is not None:
        if not req.edge_mode or req.standard_id or req.edge_mode == 'purify':
            fail('光谱角上限仅适用于人工标注样本')
        # The legacy nearest_angle rule also allowed skipping review on save.
        params.update(rule='manual_angle', max_angle=req.angle_limit)
    return dict(project=project, examples=examples, skipped=skipped, axis=spec, targets=targets,
                declarations=declarations, band_settings=settings, cross_acquisition=cross,
                params=params, **({'refinement': {'spectral': 'slic-ring-v1', 'purify': PURIFICATION, 'sam': 'sam'}[req.edge_mode]}
                                  if req.edge_mode else {}),
                **({'remaining_only': True} if req.remaining_only else {}))


def target_state(db,cube):
    row = db.execute('SELECT revision FROM annotation_draft WHERE cube_id=?',(cube,)).fetchone()
    job = db.execute('SELECT ref,payload FROM annotation_auto_job WHERE cube_id=? ORDER BY rowid DESC LIMIT 1',
                     (cube,)).fetchone()
    return [row[0] if row else 0, job[0] if job else None, sha256(job[1]).hexdigest() if job else None]


def qualification(data):
    return dict(refinement=data.get('refinement'), examples=len(data['examples']),
                purification=bool(data['examples'] and data.get('refinement') == PURIFICATION),
                comparisons=data['params'].get('comparisons',0))


def dialogue_mapping(db, data, check=lambda: None, *, targets=None):
    """Bind a dialogue round to current expectations on both sides of the split."""
    from .class_binding import mapping, available
    checked, items = {}, {}
    members = set(data['targets'] if targets is None else targets)
    for member in sorted(members | {r['cube_id'] for r in data['examples']}):
        check()
        info = mapping(db, member, checked)
        if info and not available(info):
            fail('目标或参考包含已跳过或映射已失效的图片，请重新选择')
        items[member] = digest(info)
    return items


def catalog_eligibility(db, project, rows, *, scoped=True):
    """Share the same exclusions for the interactive catalog and pure statistics."""
    excluded = skipped_members(db, project, {r['cube_id'] for r in rows})
    for r in rows:
        if scoped:
            r['mapping_excluded'] = r['cube_id'] in excluded
        r['reference_eligible'] = (r['cube_id'] not in excluded and not r['reserved']
                                   and not r['reason'] and r['allowed']
                                   and r['purpose'] == 'reference')


def request(service, cube, req, *, guard=None, check=lambda: None):
    with ExitStack() as stack:
        # Browsing takes per-snapshot locks in capture/check, leaving the
        # canvas available while hashing sources and evaluating regions.
        if req.action != 'catalog':
            stack.enter_context(service.sessions._lock)
            stack.enter_context(snapshots.publication_lock())
        db = stack.enter_context(connect_database(service.paths.database))
        db.execute('BEGIN IMMEDIATE' if req.action in ('configure','freeze') else 'BEGIN')
        projects.require(db,'cube',str(cube))
        project = projects.current(db)
        allowed_cubes = guard(db) if guard else None
        check()
        if allowed_cubes is not None and not {str(cube), *req.targets} <= allowed_cubes:
            fail('图片不在会话范围内')
        if req.action in ('preview','freeze'):
            if not req.selected or req.changes:
                fail('请选择有效的参考区域')
            # Confirm permissions before extracting any spectral values.
            usage = permissions(db, project)
            for k in req.selected:
                r = usage.get(k)
                if not r:
                    continue  # Resolved against a verified historical publication in catalog.
                if (allowed_cubes is not None and r['cube_id'] not in allowed_cubes
                        or not r['allowed'] or r['purpose']!='reference' or reserved(usage,r,req.grouping)):
                    fail('参考区域已排除或与独立测试数据重叠')
            if req.edge_mode and req.standard_id:
                fail('外部标准库请使用标准光谱核对流程')
            if skipped_members(db, project, req.targets):
                fail('目标包含已明确跳过的图片，请重新选择')
            rows, skipped, axes = catalog(service, db, project, req.selected, allowed_cubes=allowed_cubes,
                                          check=check, grouping=req.grouping)
            if skipped:
                reasons = list(dict.fromkeys(r['reason'] for r in skipped))
                fail(reasons[0] + (f'；另有 {len(skipped)-1} 张图片的参考区域不可用' if len(skipped) > 1 else ''))
            data = plan(service,db,project,req,rows,axes)
            if guard:
                # Canonical JSON sorts dictionary keys. Preserve the exact
                # approved order as part of the digest for dialogue rounds.
                data['target_order'] = list(req.targets)
                data['dialogue_mapping'] = dialogue_mapping(db,data,check)
            if not data['examples'] and req.action == 'freeze':
                fail(data['params']['reason'])
            extra = dict(bands=dict(indices=data['axis']['indices'],
                                    total=len(data['axis']['source_axis']['wavelengths'])))
            if req.standard_id and data['examples']:
                from . import standards
                data['external'] = standards.validate(service, db, data, req.standard_id)
                if req.action=='freeze' and data['external']['reason']:
                    fail(data['external']['reason'])
                extra['external'] = standards.report(data)
            token = digest(data)
            check()
            if req.action=='freeze':
                if token!=req.preview:
                    fail('预览范围或参考内容已变化，请重新核对')
                db.execute('INSERT OR IGNORE INTO annotation_reference_round VALUES (?,?,?,?)',
                           (token, project, packed(data), now()))
            return dict(**extra, preview=token, params=data['params'], qualification=qualification(data),
                        targets=data['targets'], skipped=data['skipped'],
                        examples=[{k:v for k,v in r.items() if k!='curve'} for r in data['examples']])
        rows, skipped, _ = catalog(service,db,project,allowed_cubes=allowed_cubes,check=check,browse=req.action == 'catalog')
        if req.action == 'configure':
            index = {r['key']:r for r in rows}
            usage = permissions(db, project)
            if len({c.key for c in req.changes}) != len(req.changes):
                fail('用途修改重复，请刷新')
            for change in req.changes:
                check()
                r = index.get(change.key)
                old = usage.get(change.key)
                if guard and (not r or (old or usage.get(r['inherited']) or {}).get('purpose') == 'test'
                              and change.purpose != 'test' or change.allowed and reserved(usage,r,req.grouping)):
                    fail('独立测试声明受保护，或区域已变化，请重新核对')
                explicit = old and (old['revision'] or old['purpose'] != 'reference'
                                    or not old['allowed'] or old['object_id'] or old['batch'])
                if req.remaining_only and (not r or explicit or r['inherited'] or r['reason']
                                           or reserved(usage, r, req.grouping)
                                           or not change.allowed or not change.object_id.strip()):
                    fail('样本用途或分组已变化，请重新核对')
                if not r:
                    # An unlinked declaration can be explicitly retired, never
                    # converted into a permission to extract an old snapshot.
                    if (not old or old['purpose']!='test' or old['revision']!=change.revision
                            or change.allowed or change.purpose!='exclude'):
                        fail()
                    db.execute('INSERT INTO annotation_reference_audit VALUES (?,?,?,?,?)',
                               (project, old['key'], json.dumps(old,ensure_ascii=False), None, now()))
                    db.execute("UPDATE annotation_reference_usage SET purpose='exclude',allowed=0,"
                               "revision=revision+1 WHERE identity=? AND project_id=?", (old['key'],project))
                    continue
                if (change.revision!=r['revision'] or (change.allowed and
                        (r['reason'] or change.purpose!='reference'))):
                    fail()
                obj, batch = change.object_id.strip(), change.batch.strip()
                if guard and change.allowed and reserved(usage,dict(r,object_id=obj,batch=batch),req.grouping):
                    fail('新登记的实物或批次与独立测试重叠，请核对')
                if change.allowed and any(t['cube_id'] == r['cube_id'] and t['key'] != r['key']
                                          for t in usage.tests) and (not old or old['purpose'] != 'test'):
                    fail('请先明确解除对应的独立测试声明')
                old = old or usage.get(r['inherited'])
                if old:
                    # Partial updates (e.g. revoking permission) must not clear grouping.
                    if 'object_id' not in change.model_fields_set or change.purpose!='reference' and not obj:
                        obj = old['object_id']
                    if 'batch' not in change.model_fields_set or change.purpose!='reference' and not batch:
                        batch = old['batch']
                    if old['key'] != r['key'] and old['purpose'] == 'test':
                        fail('请先明确解除对应的历史独立测试声明')
                    if old['purpose'] == change.purpose == 'test' and (
                            old['object_id'] and group_id(obj) != group_id(old['object_id'])
                            or old['batch'] and group_id(batch) != group_id(old['batch'])):
                        fail('请先明确解除原独立测试声明，再更改已登记的分组')
                    if (reserved(usage, r, 'batch') and old['purpose'] != 'test'
                            and (group_id(obj), group_id(batch)) != (group_id(r['object_id']), group_id(r['batch']))):
                        fail('不能通过修改分组解除独立测试限制')
                    if change.purpose=='reference' and (old['object_id'] and not obj or old['batch'] and not batch):
                        fail('已登记的实物或批次不能直接清空，请核对后纠正')
                    replace_usage(db, project, old, r['key'])
                db.execute("""INSERT INTO annotation_reference_usage VALUES (?,?,?,?,?,?,?,?,?)""",
                           (change.key,project,r['cube_id'],r['binary'],obj,batch,
                            change.purpose,change.allowed,r['revision']+1))
                db.execute('INSERT INTO annotation_reference_identity VALUES (?,?,?,?)',
                           (change.key,r['fingerprint'],r['region_id'],r['image']))
            updated = permissions(db, project)
            test_binding(db, [updated[c.key] for c in req.changes if c.purpose == 'test'], req.grouping)
            rows, skipped, _ = catalog(service,db,project,allowed_cubes=allowed_cubes,check=check)
            check()
        usage = permissions(db, project)
        for r in rows:
            r['restrictions'] = list(restrictions(usage,r,req.grouping))
            r['reserved'] = bool(r['restrictions'])
            r['object_group'] = group_id(r['object_id'])
            r['batch_group'] = group_id(r['batch'])
            if req.remaining_only:
                r['unregistered'] = r['key'] not in usage and not r.get('derived') and not r['inherited']
            r.pop('fingerprint')
            r.pop('inherited')
            for key in ('parts','source_hash','document_hash','binary','operation','version'):
                r.pop(key,None)
        catalog_eligibility(db, project, rows)
        current = {r['key'] for r in rows}
        history = [{field:u[field] for field in ('key','revision','image','region_id','object_id','batch')}
                   for k,u in usage.items() if k not in current and u['purpose']=='test'
                   and (allowed_cubes is None or u['cube_id'] in allowed_cubes)]
        result = dict(rows=rows, skipped=skipped, history=history)
        if req.remaining_only:
            from spectrumagent.api.registry import DatasetRegistry
            probes = {}
            available = {key:DatasetRegistry.source_status(payload,raw,probes,header_key)[0]
                for key,payload,raw,header_key in db.execute("""SELECT id,payload,raw,header_key
                    FROM dataset_registry WHERE project_id=? AND id IN (SELECT value FROM json_each(?))""",
                    (project,json.dumps(req.targets)))}
            rescans = {} if req.action == 'catalog' else None
            status = {key: quick_state(service, db, key, rescans=rescans) if available[key] else 'source_unavailable'
                      for key in req.targets if key in available}
            result['remaining'] = [key for key, state in status.items() if state == 'new']
            result['quick_status'] = status
            if rescans:
                result['rescans'] = rescans
            if req.action == 'catalog':
                from .folders import quick_scope, has_expectations
                result['expected_only'] = has_expectations(db, project, status)
                if result['expected_only']:
                    from .class_binding import mapping
                    checked = {}
                    result['expectations'] = {
                        cube:dict(status=item['status'],
                                  batch_id=item.get('batch_id'), name=item.get('name',''), label_id=item.get('label_id'))
                        for cube in status if (item := mapping(db, cube, checked))
                    }
                result['folder_directories'] = {}
                result['folder_skipped'] = {}
                result['folder_scope'] = quick_scope(db, project, status, result['folder_directories'],
                                                    result['folder_skipped'])
        return result


def load(db, token):
    project = projects.current(db)
    row = db.execute('SELECT payload FROM annotation_reference_round WHERE id=? AND project_id=?',
                     (token, project)).fetchone()
    if not row:
        fail()
    try:
        data = unpacked(row[0])
        if not isinstance(data, dict) or digest(data) != token or data['project'] != project:
            fail()
        return _frozen_round(data)
    except (zlib.error, ValueError, KeyError, TypeError, IndexError) as exc:
        raise DataError('REFERENCE_INVALID', '冻结轮次记录不完整或无法读取，已保留原记录，请重新核对') from exc


def _frozen_round(data):
    if not isinstance(data['targets'], dict) or not data['targets'] or not isinstance(data['axis'], dict):
        fail('冻结轮次缺少目标范围或光谱轴，请重新核对')
    if 'target_order' in data and list(data['targets']) != data['target_order']:
        fail('参考轮次的目标顺序已改变')
    params = data['params']
    if params['algorithm'] not in (ALGORITHM, V4_ALGORITHM, LEGACY_ALGORITHM, PURIFICATION):
        fail('无法识别冻结轮次的算法版本，请重新核对')
    examples = data['examples']
    if not isinstance(examples, list) or not examples:
        fail('冻结轮次缺少参考样本，请重新核对')
    members = set(data['targets']) | {r['cube_id'] for r in examples}
    if 'measurement' in data['axis']:
        declarations = data.get('declarations')
        if (not isinstance(declarations, dict) or not members <= declarations.keys()
                or any(not isinstance(stamp, dict) or 'revision' not in stamp for stamp in declarations.values())):
            fail('冻结轮次缺少成员测量声明或修订凭据，请重新核对')
    if 'indices' in data['axis']:
        settings = data.get('band_settings')
        if (not isinstance(settings, dict) or not members <= settings.keys()
                or any(not isinstance(setting, dict) or 'revision' not in setting for setting in settings.values())):
            fail('冻结轮次缺少有效波段修订凭据，请重新核对')
    if params['algorithm'] in (ALGORITHM, PURIFICATION) and 'skipped' in data:
        excluded = {r['key'] for r in data['skipped']}
        if any(r['key'] in excluded for r in examples):
            fail('冻结轮次的参考样本与排除记录冲突，请重新核对')
    if params['algorithm'] in (ALGORITHM, PURIFICATION) and any(
            r['valid'] < 4 or r['valid'] < .8*r['pixels'] or r['spread'] > MAX_SPREAD
            for r in examples):
        fail('冻结轮次包含不合格参考区域，请重新预览')
    if params['algorithm'] == LEGACY_ALGORITHM:
        # Preserve old rounds with equivalent groups. A collision can change
        # thresholds even if there are still enough other examples.
        fields = ('object_id', 'batch') if params['grouping'] == 'batch' else ('object_id',)
        for field in fields:
            names = {r[field] for r in data['examples'] if r[field]}
            keys = {group_id(name) for name in names}
            if '' in keys or len(keys) != len(names):
                fail('旧参考轮次的分组依据已变化，请重新核对实物与批次')
    return data


def check_band_versions(db, data):
    """Reject a stale batch before enqueueing work, without opening its images."""
    settings = data.get('band_settings', {})
    members = set(data['targets']) | {r['cube_id'] for r in data['examples']} | set(settings)
    current = dict(db.execute('SELECT cube_id,revision FROM dataset_band_selection '
                              'WHERE cube_id IN (SELECT value FROM json_each(?))', (json.dumps(sorted(members)),)))
    if any(current.get(cube, 0) != settings.get(cube, {}).get('revision', 0) for cube in members):
        fail(quality.CHANGED)
    if 'declarations' in data:
        revisions = dict(db.execute('SELECT cube_id,revision FROM dataset_measurement '
                                    'WHERE cube_id IN (SELECT value FROM json_each(?))', (json.dumps(sorted(members)),)))
        if any(revisions.get(cube, 0) != stamp['revision'] for cube, stamp in data['declarations'].items()):
            fail(MEASUREMENT_CHANGED)


def seal_retry(job):
    # The server alone issues a retry receipt, at the terminal write. Any
    # subsequent review or job replacement changes the sealed content.
    if job.get('reference_attempt'):
        job['retry_digest'] = digest(job)


def check_start(db, cube, data, token, retry_of):
    expected = data['targets'][str(cube)].get('state')
    if not isinstance(expected, list) or len(expected) != 3:
        fail('冻结轮次缺少目标图片的起始状态，已保留原记录，请重新核对')
    current = target_state(db,cube)
    if expected == current:
        return
    if retry_of and expected[0]==current[0] and current[1]:
        row = db.execute('SELECT status,payload FROM annotation_auto_job WHERE ref=? AND cube_id=?',
                         (current[1],cube)).fetchone()
        if not row:
            fail('找不到原任务的重试凭据，请重新核对')
        try:
            job = unpacked(row[1])
        except (zlib.error, ValueError, TypeError) as exc:
            raise DataError('REFERENCE_INVALID', '原任务的重试凭据无法读取，请重新核对') from exc
        if not isinstance(job, dict):
            fail('原任务的重试凭据不完整，请重新核对')
        seal = job.pop('retry_digest', None)
        if (job.get('reference_attempt') == [retry_of,token] and row[0]==job['status']
                and seal and seal==digest(job)):
            return
    fail('目标范围或核查状态变化，请重新核对')


def verify(service, db, cube, token, *, starting=False, retry_of=None, preview_cache=None, with_reader=False):
    try:
        return verify_inputs(service, db, cube, load(db, token), starting=starting,
                             token=token, retry_of=retry_of, preview_cache=preview_cache, with_reader=with_reader)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise DataError('REFERENCE_INVALID', STALE) from exc


def check_permissions(db, data, targets):
    """Recheck the frozen selection without reading spectra or loading target images."""
    members = set(targets)
    if 'dialogue_mapping' in data:
        current = dialogue_mapping(db,data,targets=members)
        if any(data['dialogue_mapping'].get(cube)!=stamp for cube,stamp in current.items()):
            fail('参考图片或目标图片的映射已变化，请重新预览并冻结')
    usage = permissions(db, data['project'])
    grouping = data['params']['grouping']
    if skipped_members(db, data['project'], members | {r['cube_id'] for r in data['examples']}):
        fail('参考范围已被排除，请重新准备')
    if any(overlaps_target(usage, cube, data['examples'], grouping)
           for cube in members.intersection(u['cube_id'] for u in usage.values())):
        fail('参考样本与目标实物或留出组重叠，请重新核对')
    confirmed = set(confirmed_cube_ids(db, only={r['cube_id'] for r in data['examples']}))
    proofs = {}
    for r in data['examples']:
        u = usage.get(r['key'])
        cube = r['cube_id']
        if cube not in proofs:
            proofs[cube] = db.execute("""SELECT p.operation,p.source_hash,p.parts,c.annotation_version_id,
                c.document_sha256 FROM annotation_reference_proof p
                JOIN annotation_confirmation_state c USING(cube_id)
                JOIN annotation_save_item i ON i.operation=p.operation AND i.cube_id=p.cube_id
                WHERE p.cube_id=? AND json_valid(i.result)
                AND json_extract(i.result,'$.saved.id')=c.annotation_version_id""", (cube,)).fetchone()
        if proofs[cube] != (r['operation'], r['source_hash'], r['parts'], r['version'], r['document_hash']):
            fail()
        if not u and r.get('derived') and r['revision'] == 0:
            u = r
        if (r['cube_id'] not in confirmed or not u or u['revision'] != r['revision']
                or not u['allowed'] or u['purpose'] != 'reference' or reserved(usage, r, grouping)
                or any(group_id(u[k]) != group_id(r[k]) for k in ('object_id', 'batch'))):
            fail()
        label = db.execute("""SELECT name,code,is_background FROM label
            WHERE id=? AND project_id=? AND deleted_at IS NULL""",
            (r['label_id'], data['project'])).fetchone()
        if label != (r['name'], r['code'], 0):
            fail()


def verify_inputs(service, db, cube, data, *, starting=False, token=None, retry_of=None, preview_cache=None,
                  verified_examples=None, with_reader=False):
    """Verify already loaded inputs, including ephemeral evaluation references."""
    # The caller of a scoped batch owns a single DB read snapshot. Check
    # EVERY target's permissions together, once in that same transaction.
    batch = verified_examples is not None and token and db.in_transaction and 'external' not in data
    verified = batch and (db,token) in verified_examples
    if not verified:
        if data['project'] != projects.current(db):
            fail()
        check_band_versions(db, data)
    if 'external' in data:
        from . import standards
        standards.verify(db, data)
    target = data['targets'].get(str(cube))
    if not target:
        fail('目标不在本轮范围内')
    spec = data['axis']
    def verify_measurement(member, ds, source):
        if 'indices' in spec:
            indices, setting = quality.current(db, member, ds, source)
            if setting != data['band_settings'][member] or indices != spec['indices']:
                fail(quality.CHANGED)
        elif quality.selection(db, member):
            # No version existed when this all-band snapshot was frozen.
            fail(quality.CHANGED)
        if 'measurement' in spec:
            if data['declarations'][member] != declaration_stamp(ds):
                fail(MEASUREMENT_CHANGED)
            check_axis(ds, spec)
        elif ds.metadata.get('measurement', {}).get('revision'):
            fail(MEASUREMENT_CHANGED)
        elif member != str(cube):
            check_axis(ds, spec)

    # Return the same registered reading that passed the declaration and axis
    # checks. Reopening after verification could pick up a different revision.
    reader, _ = service.registry.readable(cube, db=db)
    verify_measurement(str(cube), reader, target['source'])
    result = (data, reader) if with_reader else data
    if starting:
        check_start(db, cube, data, token, retry_of)
        if data.get('remaining_only') and not retry_of and not quick_target(service, db, str(cube)):
            fail('目标图片已有标注或核查进度，已停止自动处理')
    # Publication runs through SessionStore, including its final transaction.
    engine = (getattr(service, 'sam_engine', None) or service.sam).superpixels
    identity = engine.source_identity(str(cube),full=True)
    if identity[0]!=target['source']:
        fail('目标源文件已变化')
    if batch:
        verified_examples[db,token,str(cube)] = identity
    if verified:
        return result
    check_permissions(db, data, data['targets'] if batch else [str(cube)])
    # Do not acquire SessionStore._lock here. A panel can be reading under
    # the automatic-job lock while another request holds a canvas lease.
    # The frozen spectra were captured and checked under the publication lock.
    # Revalidate their inputs, never extract fresh spectra into a frozen round.
    checked = set()
    for example in data['examples']:
        member = example['cube_id']
        if member in checked:
            continue
        checked.add(member)
        proof = db.execute("""SELECT p.operation,p.source_hash,p.parts,v.id,v.snapshot_ref,
            c.document_sha256,d.document_json,i.result
            FROM annotation_reference_proof p JOIN annotation_confirmation_state c USING(cube_id)
            JOIN annotation_version v ON v.id=c.annotation_version_id AND v.cube_id=p.cube_id
            JOIN annotation_draft d ON d.cube_id=p.cube_id AND d.revision=c.draft_revision
            JOIN annotation_save_item i ON i.operation=p.operation AND i.cube_id=p.cube_id
            WHERE p.cube_id=?""",(member,)).fetchone()
        if not proof or proof[:4] != (example['operation'],example['source_hash'],example['parts'],example['version']):
            fail()
        if (proof[5]!=digest(json.loads(proof[6])) or proof[5]!=example['document_hash']
                or (json.loads(proof[7] or '{}').get('saved') or {}).get('id')!=proof[3]):
            fail()
        directory = snapshots.safe_path(service.paths.snapshots, proof[4])
        if digest({'annotation/'+p:file_digest(directory/p) for p in snapshots.PARTS})!=proof[2]:
            fail()
        identity = (engine.source_identity(member, full=True) if preview_cache is None else
                    engine.source_identity(member, preview_cache=preview_cache))
        if identity[0] != proof[1]:
            fail()
        ds,_ = service.registry.readable(member, db=db)
        verify_measurement(member, ds, example['source_hash'])
    if batch:
        verified_examples[db,token] = True
    return result


def _support(values, vectors, refs, label, limit, check, observer=None):
    """Count only unambiguous votes for the region's class, across all its samples."""
    same = np.asarray([r['label_id'] == label for r in refs])
    other = ~same
    step = min(1024, max(1, _BLOCK_VALUES // vectors.shape[1]))
    supported = 0
    for offset in range(0, len(values), step):
        check()
        block = values[offset:offset+step]
        distances = angle(unit(block), vectors)
        if observer is not None:
            observer(offset, block, distances)
        closest = distances[:, same].min(axis=1)
        votes = closest <= limit
        if other.any():
            votes &= distances[:, other].min(axis=1) - closest > ANGLE_TIE
        supported += int(np.count_nonzero(votes))
    return supported


def _decide_v5(result, values, vectors, refs, check, observer=None):
    evidence = result['reference']
    params, nearest = evidence['params'], evidence['nearest']
    first = nearest[0]
    limit = params['max_angle']
    reasons = []
    risk = 'unknown'
    if params['reason']:
        reasons.append(params['reason'])
    if len(nearest) < 2:
        reasons.append('仅有一个类别可比，需补充异类实物')
    else:
        gap = nearest[1]['angle'] - first['angle']
        evidence['gap'] = gap
        if gap <= ANGLE_TIE:
            risk = 'conflict'
            reasons.append('多个类别的最小光谱角并列')
        elif params['min_gap'] is not None and gap < params['min_gap']:
            risk = 'conflict'
            reasons.append('前两类光谱角差距低于校准下限')
    if limit is not None:
        if first['angle'] > limit:
            reasons.append('最小光谱角超过上限')
        supported = _support(values, vectors, refs, first['label_id'], limit, check, observer)
        evidence.update(supported=supported, support_fraction=supported/len(values))
    if not params['reason'] and (limit is None or params['min_gap'] is None):
        reasons.append('缺少可靠校准参数')
    if evidence['spread'] > MAX_SPREAD:
        risk = 'mixed'
        reasons.append('区域光谱离散度超过 0.25，可能混合')
    if limit is not None and supported < MIN_SUPPORT*len(values):
        if not reasons:
            risk = 'mixed'
        reasons.append('有效像素中支持最近类别且未超出角度上限的比例低于 80%')
    if reasons:
        evidence['failure'] = (
            'calibration' if params['reason'] or limit is None or params['min_gap'] is None else
            'no_contrast' if len(nearest)<2 else
            'tie' if evidence['gap'] <= ANGLE_TIE else
            'gap' if evidence['gap'] < params['min_gap'] else
            'angle' if first['angle'] > limit else
            'spread' if evidence['spread'] > MAX_SPREAD else 'support')
        return dict(result, risk=risk, reason='；'.join(reasons))
    evidence['passed'] = True
    return dict(result, label_id=first['label_id'], risk='normal',
                reason='通过参考谱校准、光谱角、类别差距和区域质量检查，仍需人工核查')


def match(data, ds, mask, check, *, observe=None):
    result = dict(label_id=None, risk='unknown', reason='', reference=dict(
        params=data['params'], nearest=[], count=len(data['examples'])))
    evidence = result['reference']
    params = data['params']
    v5 = params['algorithm'] == ALGORITHM
    if v5:
        evidence['passed'] = False
        if not data['examples']:
            return dict(result, reason='没有可靠参考区域，请人工判断')
    try:
        check_axis(ds, data['axis'])
        positions = [] if observe is not None else None
        values, stats = pixels(quality.selected(ds, data['axis']), np.argwhere(mask), check, result,
                               reflectance=is_reflectance(data, ds), positions=positions)
    except DataError as exc:
        if exc.code!='REFERENCE_INVALID':
            raise
        return dict(result, reason=exc.as_dict()['detail'])
    refs = data['examples']
    vectors = data.get('_vectors')
    if vectors is None:
        vectors = unit(np.array([r['curve'] for r in refs]))
    distances = angle(unit(np.array(stats['curve'])),vectors)
    classes = {}
    for i in np.argsort(distances):
        r = refs[i]
        classes.setdefault(r['label_id'],dict(label_id=r['label_id'], name=r['name'], angle=float(distances[i]),
            key=r['key'], object_id=r['object_id'], batch=r['batch'], image=r['image'], region_id=r['region_id']))
    nearest = list(classes.values())[:2]
    result.update(valid_pixels=len(values), valid_fraction=len(values)/stats['pixels'])
    evidence.update(nearest=nearest, spread=stats['spread'])
    if v5:
        observer = observe(positions[0]) if observe is not None else None
        return _decide_v5(result, values, vectors, refs, check, observer)

    # Frozen v3/v4 rounds keep their original manual and calibrated decisions.
    if params.get('rule') == 'nearest_angle' and nearest:
        first = nearest[0]
        if len(nearest) > 1:
            evidence['gap'] = nearest[1]['angle'] - first['angle']
        if first['angle'] > params['max_angle']:
            return dict(result, reason='最小光谱角超过上限，保留空白')
        if evidence.get('gap', 1) <= 1e-8:
            return dict(result, risk='conflict', reason='多个类别的最小光谱角相同，请手动选择')
        return dict(result, label_id=first['label_id'], risk='normal',
                    reason='按区域中位光谱的最小夹角预填，确认保存前可修改')
    if len(nearest)<2:
        return dict(result, reason='仅有一个类别可比，需补充异类实物')
    first, second = nearest
    gap = second['angle']-first['angle']
    evidence.update(gap=gap)
    if params['reason']:
        return dict(result,reason=params['reason'])
    if stats['spread'] <= .25:
        if gap<params['min_gap']:
            return dict(result,risk='conflict',reason='前两类光谱角过近，请逐项判断')
        if first['angle']>params['max_angle']:
            return dict(result,reason='与所有参考类别距离过远，可能为未知材料')
    # Check within-object disagreement independently of the median.
    agree = 0
    for offset in range(0,len(values),1024):
        check()
        distances = angle(unit(values[offset:offset+1024]), vectors)
        indices = distances.argmin(axis=1)
        agree += sum(refs[i]['label_id']==first['label_id'] and distances[j,i]<=params['max_angle']
                     for j,i in enumerate(indices))
    evidence['supported'] = int(agree)
    if stats['spread']>.25 or agree<.8*len(values):
        return dict(result,risk='mixed',reason='区域内部光谱分歧明显，请检查或拆分')
    return dict(result,label_id=first['label_id'],risk='normal',reason='通过项目参考谱距离与类别差距检查，仍需人工核查')


def foreground(db, cube, classes, pixels, label_id):
    from .folders import check_foreground
    return check_foreground(db,cube,dict(label_id=label_id),classes,pixels).get('conflict',False)
