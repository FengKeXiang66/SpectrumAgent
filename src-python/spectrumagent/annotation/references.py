"""Project references. A selection is frozen only by explicit user action."""
from hashlib import sha256
import json
from typing import Annotated, Literal

import numpy as np
from pydantic import Field, StrictBool

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.data.readers.header import key_name
from spectrumagent.exports import snapshots
from spectrumagent.exports.common import digest as file_digest
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from spectrumagent.extraction import kernel
from .draft import Input
from .spectral_units import bandwidths, length_unit
from .labels import now
from .engines.sam import packed, unpacked

Token = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
Name = Annotated[str, Field(max_length=80)]
ALGORITHM = 'region-median-angle-v4'
LEGACY_ALGORITHM = 'region-median-angle-v3'
STALE = '参考来源、用途或已保存内容已变化，请用已保存核查结果更新推荐'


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
    standard_id: Token | None = None
    preview: Token | None = None


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode()).hexdigest()


def fail(reason=STALE):
    raise DataError('REFERENCE_INVALID', reason)


def bind(db, cube, operation, source, directory):
    # Called only in the transaction publishing this exact snapshot.
    parts = {'annotation/'+p: file_digest(directory/p) for p in snapshots.PARTS}
    db.execute('INSERT OR REPLACE INTO annotation_reference_proof VALUES (?,?,?,?)',
               (cube, operation, source, digest(parts)))


def axis(ds):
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
    if ds.metadata.get('value_mode') != 'reflectance' or not ds.metadata.get('scale_applied'):
        fail('需要已按比例读取的反射率，不能与原始 DN 混用')
    return dict(wavelengths=w.tolist(), unit=unit, scale=ds.metadata['scale_factor'],
                mode='reflectance', processing='as_imported', fwhm=widths)


def valid_pixels(ds, values):
    good = np.isfinite(values).all(axis=-1)
    # Both ENVI readers preserve the original spelling for optional metadata.
    # Apply the header vocabulary here too, including pre-existing datasets.
    fields = [v for k, v in ds.metadata.items() if key_name(k) == 'dataignorevalue']
    if len(fields) > 1:
        fail('重复的无效像素声明，请检查头文件')
    if fields:
        declared = fields[0]
        if isinstance(declared, list) and len(declared) == 1:
            declared = declared[0]
        # A header names a raw DN. Round once to the on-disk precision
        # before applying the same float64 conversion as read_region.
        try:
            raw = float(str(declared))
            if not np.isfinite(raw):
                fail('源文件无效值声明必须是有限数值')
            dtype = np.dtype(ds.dtype)
            if dtype.kind in 'iu':
                bounds = np.iinfo(dtype)
                if not raw.is_integer() or not bounds.min <= raw <= bounds.max:
                    fail('无效像素声明与原始数据类型不匹配')
            with np.errstate(over='raise', invalid='raise'):
                sentinel = float(dtype.type(raw))
            if ds.metadata.get('scale_applied'):
                sentinel /= ds.metadata['scale_factor']
            if not np.isfinite(sentinel):
                fail('无效像素声明超出数据范围')
        except (TypeError, ValueError, ArithmeticError, KeyError):
            fail('无法解析源文件无效值声明')
        good &= ~(values == sentinel).any(axis=-1)
    mean = values.mean(axis=-1)
    return (good & (values.max(axis=-1) <= 1.000001) & (values.min(axis=-1) >= 0)
            & (mean > 1e-5) & (mean < .99999))


def pixels(ds, coords, check, result=None):
    # Bound peak memory even on a single high-band-count object.
    if len(coords)*ds.shape[2] > 4_000_000:
        fail('区域光谱过大，请拆分后再试')
    values = np.empty((len(coords), ds.shape[2]), float)
    for y, start, size in zip(*np.unique(coords[:, 0], return_index=True, return_counts=True)):
        check()
        positions = slice(start, start+size)
        x = coords[positions, 1]
        values[positions] = ds.read_region(int(y), int(y)+1, int(x.min()), int(x.max())+1)[0, x-x.min()]
    values = values[valid_pixels(ds, values)]
    if result is not None:
        result.update(valid_pixels=len(values), valid_fraction=len(values)/max(len(coords),1))
    if len(values) < 4 or len(values) < .8*len(coords):
        fail('有效光谱不足 4 像素或低于 80%，请检查过暗、饱和与异常值')
    center = np.median(values, axis=0)
    norm = np.linalg.norm(center)
    if norm <= 1e-8:
        fail('区域中位光谱为零')
    # Chord distance between unit spectra ignores multiplicative illumination.
    # At least 80% must be compact, even when the majority is identical.
    residual = np.linalg.norm(unit(values) - center/norm, axis=1)
    rank = int(np.ceil(.8 * len(values))) - 1
    spread = float(np.partition(residual, rank)[rank])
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
    from spectrumagent.exports.region_map import replay
    if digest({'annotation/'+p:file_digest(directory/p) for p in snapshots.PARTS}) != parts:
        return
    doc = json.loads((directory/'annotation.json').read_text('utf8'))
    labels = json.loads((directory/'label_index.json').read_text('utf8'))
    owner, index = replay(doc, cube, shape)
    regions = {r['region_id']:r for r in doc['regions']}
    for i, item in enumerate(index):
        rid = item['region_id']
        region = regions[rid]
        label = labels[str(region['class_index'])]
        key = digest([cube, operation, parts, rid, label])
        if db.execute('SELECT 1 FROM annotation_reference_usage WHERE identity=?',(key,)).fetchone():
            fp = identity(source, region, label, np.argwhere(owner == i))
            db.execute('INSERT OR IGNORE INTO annotation_reference_identity VALUES (?,?,?,?)',
                       (key, fp, rid, cube))


def permissions(db, project):
    return {key:dict(key=key, object_id=obj, batch=batch, purpose=purpose, allowed=bool(allowed),
                     revision=rev, cube_id=cube, binary=binary, fingerprint=fp,
                     region_id=region or '旧区域', image=image or cube)
            for key,obj,batch,purpose,allowed,rev,cube,binary,fp,region,image in db.execute(
                'SELECT identity,object_id,batch,purpose,allowed,revision,cube_id,binary_hash,'
                'fingerprint,region_id,image FROM annotation_reference_usage LEFT JOIN '
                'annotation_reference_identity USING(identity) WHERE project_id=?', (project,))}


def replace_usage(db, project, old, successor):
    db.execute('INSERT INTO annotation_reference_audit VALUES (?,?,?,?,?)',
               (project, old['key'], json.dumps(old, ensure_ascii=False), successor, now()))
    db.execute('DELETE FROM annotation_reference_usage WHERE identity=? AND project_id=?',
               (old['key'], project))


def capture(service, db, cube, proof, labels, usage, extract=False, *, instances=False):
    operation, source, parts = proof
    snap = snapshots.capture(service.sessions, cube)
    doc = snap.document
    row = db.execute("""SELECT c.annotation_version_id,c.document_sha256,d.document_json,i.result
        FROM annotation_confirmation_state c JOIN annotation_draft d USING(cube_id)
        JOIN annotation_save_item i USING(cube_id) WHERE i.operation=? AND c.cube_id=?
        AND d.revision=c.draft_revision""", (operation,cube)).fetchone()
    if (not row or row[0] != snap.version_id or row[1] != digest(doc) or doc != json.loads(row[2])
            or (json.loads(row[3] or '{}').get('saved') or {}).get('id') != row[0]
            or digest(snap.parts) != parts or doc['cube_id'] != cube):
        fail('正式快照、保存回执与确认草稿不一致')
    ds, _ = service.registry.readable(cube)
    if service.sam.superpixels.source_identity(cube, full=True)[0] != source:
        fail('确认后原始文件已改变')
    # Geometry evaluation does not require a calibrated wavelength axis.
    spec = None if instances else axis(ds)
    binary = file_digest(ds.data_path)
    groups = kernel.selections([kernel.Raster(cube, ds, snap, {}, {})], kernel.declaration('region_median', {}))
    regions = {r['region_id']:r for r in doc['regions']}
    document_hash = digest(doc)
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
        prior = next((u for u in usage.values() if u['cube_id']==cube
                      and u['fingerprint']==fingerprint and u['key']!=key), None)
        meta = usage.get(key, {})
        grouping = meta or prior or {}
        provenance = region.get('provenance') or {}
        choice = provenance.get('choice')
        source_kind = region['source']
        if choice == 'manual':
            choice = 'manual_l2'
        reason = ''
        if not current or current != (definition['code'], definition['name'], 0):
            reason = '背景、标签已删除或类别身份变化'
        elif provenance.get('method') == 'automatic_l2':
            if (provenance.get('review_status') != 'human_accepted' or provenance.get('source_hash') != source
                    or provenance.get('reviewed_label_id') != label):
                reason = '人工核查来源无法核实'
            elif choice not in ('manual_l2','reclassified'):
                reason = '直接采纳的目录或模型建议不参与学习'
        elif source_kind not in ('manual','algorithm'):
            reason = '无法核实人工来源'
        if group.original < 4:
            reason = '最终有效区域不足 4 像素'
        row = dict(key=key, cube_id=cube, region_id=group.region_id, label_id=label,
                   name=definition['name'], code=definition['code'], document_hash=document_hash, image=ds.name, binary=binary, source_hash=source,
                   operation=operation, version=snap.version_id, parts=parts, pixels=group.original,
                   origin=choice or source_kind, reason=reason, fingerprint=fingerprint,
                   inherited=prior['key'] if prior else None, object_id=grouping.get('object_id',''),
                   batch=grouping.get('batch',''), purpose=meta.get('purpose','exclude'),
                   allowed=meta.get('allowed',False), revision=meta.get('revision',0))
        if extract and key in extract and not reason:
            _, stats = pixels(ds, np.asarray(group.pixels), lambda: None)
            if stats['spread'] > .25:
                fail(ds.name+' 的参考区域光谱离散过大，请核实是否混合')
            row.update(stats)
        result.append(row)
    snapshots.check(service.sessions, snap)
    if service.sam.superpixels.source_identity(cube, full=True)[0] != source:
        fail()
    if instances:
        return result, groups, snap
    return result, spec


def catalog(service, db, project, selected=None):
    usage = permissions(db, project)
    labels = {key:(code, name, bg) for key,code,name,bg in db.execute(
        'SELECT id,code,name,is_background FROM label WHERE project_id=? AND deleted_at IS NULL',(project,))}
    confirmed = set(confirmed_cube_ids(db))
    rows, skipped, axes = [], [], {}
    names = service.registry.display_names()
    wanted = {usage[k]['cube_id'] for k in selected if k in usage} if selected else None
    for cube, op, source, parts in db.execute("""SELECT d.id,p.operation,p.source_hash,p.parts
        FROM dataset_registry d LEFT JOIN annotation_reference_proof p ON p.cube_id=d.id
        WHERE d.project_id=? ORDER BY d.rowid""", (project,)):
        if wanted is not None and cube not in wanted:
            continue
        try:
            if cube not in confirmed:
                fail('未确认保存、有未保存修改或核查尚未完成')
            if not op:
                fail('旧记录缺少确认时的源文件凭据')
            groups, spec = capture(service, db, cube, (op, source, parts), labels, usage, selected)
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
    for test in usage.values():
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
    objects = [group_id(r['object_id']) for r in rows]
    groups = objects if grouping == 'object' else [group_id(r['batch']) for r in rows]
    vectors = unit(np.asarray([r['curve'] for r in rows]))
    distances = angle(vectors,vectors)
    intra, inter, margins = [], [], []
    for i,r in enumerate(rows):
        if not groups[i] or not objects[i]:
            continue
        other = [j for j,t in enumerate(rows) if groups[j] and groups[j] != groups[i]
                 and objects[j] and objects[j] != objects[i] and t['binary'] != r['binary']]
        same = [distances[i,j] for j in other if rows[j]['label_id']==r['label_id']]
        diff = [distances[i,j] for j in other if rows[j]['label_id']!=r['label_id']]
        if same and diff:
            intra.append(min(same))
            inter.append(min(diff))
            margins.append(min(diff)-min(same))
    ok = len(margins)==len(rows) and min(margins)>1e-5 and max(intra)<min(inter)
    return dict(algorithm=ALGORITHM, grouping=grouping, comparisons=len(margins),
                max_angle=float(min(max(intra)*1.5+min(inter)*.05, min(inter)*.45)) if ok else None,
                min_gap=float(min(margins)*.25) if ok else None,
                reason='' if ok else '缺少独立同类和异类对照，或组间距离重叠，仅展示曲线')


def quick_state(service, db, cube):
    """Separate a previously generated proposal from an actual human edit."""
    if db.execute('SELECT 1 FROM annotation_version WHERE cube_id=?', (cube,)).fetchone() or (
            service.paths.exports / cube / 'manifest.json').exists():
        return 'saved'
    if db.execute('SELECT 1 FROM annotation_draft WHERE cube_id=? AND revision>0', (cube,)).fetchone():
        return 'draft'
    if db.execute('SELECT 1 FROM annotation_reference_usage WHERE cube_id=?', (cube,)).fetchone():
        return 'protected'
    from . import contours, review
    job = review.latest(db, cube)
    if not job:
        return 'review' if db.execute('SELECT 1 FROM annotation_review_open WHERE cube_id=?',
                                      (cube,)).fetchone() else 'new'
    if job['status'] in ('queued', 'running', 'canceling'):
        return 'busy'
    if (job.get('history') or job.get('image_review') or job.get('covered_count')
            or any(c['status'] != 'pending' or c.get('parent_ref') for c in job['candidates'])):
        return 'review'
    if (not job['candidates'] and job['status'] in ('ready','failed','interrupted','canceled')
            and not job.get('model') and not job['request'].get('reference_id')):
        return 'retry'
    if job['status'] == 'ready' and job['candidates'] and contours.bound_key(job) and not contours.cache_issue(db, cube, job):
        return 'pending'
    return 'unavailable'


def quick_target(service, db, cube):
    return quick_state(service, db, cube) in ('new', 'pending')


def plan(service, db, project, req, rows, axes):
    selected = set(req.selected)
    examples = [r for r in rows if r['key'] in selected]
    if (not req.targets or not examples or len(set(req.targets)) != len(req.targets)
            or len(selected) != len(req.selected) or len(examples) != len(selected)
            or {r['key'] for r in examples} != selected):
        fail('请选择有效的参考区域和目标图片，排除重复或过期项')
    usage = permissions(db, project)
    spec = axes[examples[0]['cube_id']]
    seen = {}
    objects, batches = {}, {}
    for r in examples:
        if (r['reason'] or not r['allowed'] or r['purpose']!='reference' or reserved(usage,r,req.grouping)):
            fail('选择包含禁用项、测试数据或同实物重叠')
        if axes[r['cube_id']] != spec:
            fail(r['image']+' 与 '+examples[0]['image']+' 的参考光谱波长轴、单位、FWHM 带宽或读入条件不同')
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
        ds, _ = service.registry.readable(cube)
        if file_digest(ds.data_path) in seen or overlaps_target(usage, cube, examples, req.grouping):
            fail('目标与参考为同一图片、相同文件内容或同一留出组')
        targets[cube] = dict(name=ds.name, source=service.sam.superpixels.source_identity(cube,full=True)[0],
                             state=target_state(db,cube))
    if len(examples)*len(spec['wavelengths']) > 1_000_000:
        fail('本轮参考谱数据过大，请减少选入的区域')
    return dict(project=project, examples=examples, axis=spec, targets=targets,
                params=calibrate(examples,req.grouping),
                **({'remaining_only': True} if req.remaining_only else {}))


def target_state(db,cube):
    row = db.execute('SELECT revision FROM annotation_draft WHERE cube_id=?',(cube,)).fetchone()
    job = db.execute('SELECT ref,payload FROM annotation_auto_job WHERE cube_id=? ORDER BY rowid DESC LIMIT 1',
                     (cube,)).fetchone()
    return [row[0] if row else 0, job[0] if job else None, sha256(job[1]).hexdigest() if job else None]


def request(service, cube, req):
    with service.sessions._lock, snapshots.publication_lock(), connect_database(service.paths.database) as db:
        if req.action in ('configure','freeze'):
            db.execute('BEGIN IMMEDIATE')
        projects.require(db,'cube',str(cube))
        project = projects.current(db)
        if req.action in ('preview','freeze'):
            if not req.selected or req.changes:
                fail('请先保存参考用途并勾选有效区域')
            # Confirm permissions before extracting any spectral values.
            usage = permissions(db, project)
            for k in req.selected:
                r = usage.get(k)
                if not r or not r['allowed'] or r['purpose']!='reference' or reserved(usage,r,req.grouping):
                    fail('样例未授权或与独立测试数据重叠')
            rows, skipped, axes = catalog(service, db, project, req.selected)
            if skipped:
                fail(skipped[0]['reason'])
            data = plan(service,db,project,req,rows,axes)
            if req.remaining_only and data['params']['reason']:
                fail('样本之间的光谱区分不够明确，请调整参考样本或改用手动指定类别')
            extra = {}
            if req.standard_id:
                from . import standards
                data['external'] = standards.validate(service, db, data, req.standard_id)
                if req.action=='freeze' and data['external']['reason']:
                    fail(data['external']['reason'])
                extra['external'] = standards.report(data)
            token = digest(data)
            if req.action=='freeze':
                if token!=req.preview:
                    fail('预览范围或参考内容已变化，请重新核对')
                db.execute('INSERT OR IGNORE INTO annotation_reference_round VALUES (?,?,?,?)',
                           (token, project, packed(data), now()))
            return dict(**extra, preview=token, params=data['params'], targets=data['targets'],
                        examples=[{k:v for k,v in r.items() if k!='curve'} for r in data['examples']])
        rows, skipped, _ = catalog(service,db,project)
        if req.action == 'configure':
            index = {r['key']:r for r in rows}
            usage = permissions(db, project)
            if len({c.key for c in req.changes}) != len(req.changes):
                fail('用途修改重复，请刷新')
            for change in req.changes:
                r = index.get(change.key)
                old = usage.get(change.key)
                if req.remaining_only and (not r or old or r['inherited'] or r['reason']
                                           or reserved(usage, r, req.grouping)
                                           or not change.allowed or not change.object_id.strip()):
                    fail('样本登记已变化，请重新核对本轮授权')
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
                old = old or usage.get(r['inherited'])
                if old:
                    # Partial updates (e.g. revoking permission) must not clear grouping.
                    if 'object_id' not in change.model_fields_set or change.purpose!='reference' and not obj:
                        obj = old['object_id']
                    if 'batch' not in change.model_fields_set or change.purpose!='reference' and not batch:
                        batch = old['batch']
                    if old['key']!=r['key'] and old['purpose']=='test' and change.purpose!='test':
                        # Legacy direct clients can explicitly reassign a known
                        # object. A bare opt-in must never retire a test hold.
                        if not (change.allowed and (obj or batch)
                                and {'object_id','batch'} <= change.model_fields_set
                                and obj==old['object_id'] and batch==old['batch']):
                            fail('请先明确解除对应的历史独立测试声明')
                    if change.purpose=='reference' and (old['object_id'] and not obj or old['batch'] and not batch):
                        fail('已登记的实物或批次不能直接清空，请核对后纠正')
                    replace_usage(db, project, old, r['key'])
                db.execute("""INSERT INTO annotation_reference_usage VALUES (?,?,?,?,?,?,?,?,?)""",
                           (change.key,project,r['cube_id'],r['binary'],obj,batch,
                            change.purpose,change.allowed,r['revision']+1))
                db.execute('INSERT INTO annotation_reference_identity VALUES (?,?,?,?)',
                           (change.key,r['fingerprint'],r['region_id'],r['image']))
            rows, skipped, _ = catalog(service,db,project)
        usage = permissions(db, project)
        for r in rows:
            r['restrictions'] = list(restrictions(usage,r,req.grouping))
            r['reserved'] = bool(r['restrictions'])
            r['object_group'] = group_id(r['object_id'])
            r['batch_group'] = group_id(r['batch'])
            if req.remaining_only:
                r['unregistered'] = r['key'] not in usage and not r['inherited']
            r.pop('fingerprint')
            r.pop('inherited')
            for key in ('parts','source_hash','document_hash','binary','operation','version'):
                r.pop(key,None)
        current = {r['key'] for r in rows}
        history = [{field:u[field] for field in ('key','revision','image','region_id','object_id','batch')}
                   for k,u in usage.items() if k not in current and u['purpose']=='test']
        result = dict(rows=rows, skipped=skipped, history=history)
        if req.remaining_only:
            available = {row[0] for row in db.execute(
                'SELECT id FROM dataset_registry WHERE project_id=?', (project,))}
            status = {key: quick_state(service, db, key) for key in req.targets if key in available}
            result['remaining'] = [key for key, state in status.items() if state == 'new']
            result['quick_status'] = status
            if req.action == 'catalog':
                from .folders import quick_scope
                result['folder_scope'] = quick_scope(db, project, status)
        return result


def load(db, token):
    row = db.execute('SELECT payload FROM annotation_reference_round WHERE id=? AND project_id=?',
                     (token, projects.current(db))).fetchone()
    if not row:
        fail()
    data = unpacked(row[0])
    params = data['params']
    if digest(data) != token or params['algorithm'] not in (ALGORITHM, LEGACY_ALGORITHM):
        fail()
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


def seal_retry(job):
    # The server alone issues a retry receipt, at the terminal write. Any
    # subsequent review or job replacement changes the sealed content.
    if job.get('reference_attempt'):
        job['retry_digest'] = digest(job)


def check_start(db, cube, data, token, retry_of):
    expected = data['targets'][str(cube)]['state']
    current = target_state(db,cube)
    if expected == current:
        return
    if retry_of and expected[0]==current[0] and current[1]:
        row = db.execute('SELECT status,payload FROM annotation_auto_job WHERE ref=? AND cube_id=?',
                         (current[1],cube)).fetchone()
        job = unpacked(row[1])
        seal = job.pop('retry_digest', None)
        if (job.get('reference_attempt') == [retry_of,token] and row[0]==job['status']
                and seal and seal==digest(job)):
            return
    fail('目标范围或核查状态变化，请重新核对')


def verify(service, db, cube, token, *, starting=False, retry_of=None):
    try:
        return _verify(service, db, cube, token, starting=starting, retry_of=retry_of)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise DataError('REFERENCE_INVALID', STALE) from exc


def _verify(service, db, cube, token, *, starting=False, retry_of=None):
    """Recheck every dependency, including in the final review transaction."""
    data = load(db,token)
    return verify_inputs(service, db, cube, data, starting=starting, token=token, retry_of=retry_of)


def verify_inputs(service, db, cube, data, *, starting=False, token=None, retry_of=None):
    """Verify already loaded inputs, including ephemeral evaluation references."""
    if 'external' in data:
        from . import standards
        standards.verify(db, data)
    target = data['targets'].get(str(cube))
    if not target:
        fail('目标不在本轮范围内')
    if starting:
        check_start(db, cube, data, token, retry_of)
        if data.get('remaining_only') and not retry_of and not quick_target(service, db, str(cube)):
            fail('目标图片已有标注或核查进度，已停止自动处理')
    if service.sam.superpixels.source_identity(str(cube),full=True)[0]!=target['source']:
        fail('目标源文件已变化')
    usage = permissions(db,data['project'])
    if overlaps_target(usage, cube, data['examples'], data['params']['grouping']):
        fail()
    for r in data['examples']:
        u = usage.get(r['key'])
        if (not u or u['revision']!=r['revision'] or not u['allowed'] or u['purpose']!='reference'
                or reserved(usage,r,data['params']['grouping'])
                or any(group_id(u[k]) != group_id(r[k]) for k in ('object_id','batch'))):
            fail()
    # Do not acquire SessionStore._lock here. A panel can be reading under
    # the automatic-job lock while another request holds a canvas lease.
    # The frozen spectra were captured and checked under the publication lock.
    # Revalidate their inputs, never extract fresh spectra into a frozen round.
    confirmed = set(confirmed_cube_ids(db))
    checked = set()
    for example in data['examples']:
        member = example['cube_id']
        label = db.execute("""SELECT name,code,is_background FROM label
            WHERE id=? AND project_id=? AND deleted_at IS NULL""",
            (example['label_id'],data['project'])).fetchone()
        if label != (example['name'],example['code'],0):
            fail()
        if member in checked:
            continue
        checked.add(member)
        if member not in confirmed:
            fail()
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
        if (digest({'annotation/'+p:file_digest(directory/p) for p in snapshots.PARTS})!=proof[2]
                or service.sam.superpixels.source_identity(member,full=True)[0]!=proof[1]):
            fail()
        ds,_ = service.registry.readable(member)
        if digest(axis(ds))!=digest(data['axis']):
            fail()
    return data


def match(data, ds, mask, check):
    result = dict(label_id=None, risk='unknown', reason='', reference=dict(
        params=data['params'], nearest=[], count=len(data['examples'])))
    evidence = result['reference']
    try:
        if digest(axis(ds))!=digest(data['axis']):
            fail('波长轴、单位、读入模式或处理条件不兼容')
        values, stats = pixels(ds, np.argwhere(mask), check, result)
    except DataError as exc:
        if exc.code!='REFERENCE_INVALID':
            raise
        return dict(result, reason=exc.as_dict()['detail'])
    refs = data['examples']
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
    if len(nearest)<2:
        return dict(result, reason='仅有一个类别可比，需补充异类实物')
    first, second = nearest
    gap = second['angle']-first['angle']
    evidence.update(gap=gap)
    params = data['params']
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


def combine(data, ds, mask, check, archive):
    rec = match(data,ds,mask,check)
    if 'external' in data:
        from . import standards
        rec = standards.combine(data, ds, mask, check, rec)
    if archive:
        rec['archive'] = archive
        if archive.get('label_id') and rec['label_id'] and archive['label_id']!=rec['label_id']:
            rec.update(label_id=None, risk='conflict', reason='归档模型与项目参考谱结论不同，请逐项判断')
        elif archive.get('risk') not in ('normal',None):
            rec.update(label_id=None,risk='conflict',reason='归档模型提示风险，请逐项判断')
    return rec


def foreground(db, cube, classes, pixels, label_id):
    from .folders import check_foreground
    return check_foreground(db,cube,dict(label_id=label_id),classes,pixels).get('conflict',False)
