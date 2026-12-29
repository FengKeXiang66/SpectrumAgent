"""Read-only evaluation scope, confirmed instance ownership and held-out groups."""
import json
from typing import Annotated, Literal

import numpy as np
from pydantic import Field, StrictBool

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.exports import snapshots
from . import references as refs, standards
from .automatic import AutoStart, GENERATOR_VERSION
from .draft import Input
from .preparation import UUIDText
from .review import latest
from .evaluation_metrics import IOU, RELATED, HIGH


class Target(Input):
    cube: UUIDText
    complete: StrictBool
    # Opt in by region. Unchecked boundaries remain unscored, not background.
    instances: list[str] = Field(max_length=512)
    unknown: list[str] = Field(default_factory=list, max_length=512)
    objects: dict[str, refs.Name] = Field(default_factory=dict, max_length=512)
    batches: dict[str, refs.Name] = Field(default_factory=dict, max_length=512)
    seconds: float | None = Field(default=None, gt=0, le=86400, allow_inf_nan=False)


class Scope(Input):
    targets: list[Target] = Field(min_length=1, max_length=1000)
    grouping: Literal['object', 'batch'] = 'object'
    purpose: Literal['validation', 'test'] = 'validation'
    selected: list[refs.Token] = Field(default_factory=list, max_length=256)
    cross_acquisition: StrictBool = False
    standard_id: refs.Token | None = None
    search: AutoStart


def fail(message):
    raise DataError('EVALUATION_INVALID', message)


def reason(error):
    if isinstance(error, DataError):
        return error.as_dict()['detail']
    if isinstance(error, (ImportError, FileNotFoundError)):
        return '缺少运行库、模型产物或原始文件，请检查路径'
    return '当前图片或依赖无法核验，请检查格式与有效版本'


def effort(decisions, additions):
    return dict(reclassified=sum(c.get('choice') == 'reclassified' or (
        c['status'] == 'accepted' and bool((c.get('recommendation') or {}).get('label_id'))
        and c['recommendation']['label_id'] != c.get('reviewed_label_id')) for c in decisions),
        rejected=sum(c['status'] in ('rejected', 'non_target', 'exclude') for c in decisions),
        splits=sum(c['status'] == 'split' for c in decisions), additions=additions)


def review_effort(auto, cube, op, doc):
    # Only reference the matching confirmed export. The live job may have changed.
    for file in (auto.paths.exports/cube).glob('*.meta.json'):
        try:
            audit = json.loads(file.read_text('utf8')).get('review_audit')
            if audit and audit['operation'] == op:
                additions = sum(r['op'] == 'add' and not (r.get('provenance') or {}).get('auto_candidate_ref')
                                for r in doc['regions'])
                return effort(audit['decisions'], additions)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return None


def inspect(auto, db, cube, usage):
    projects.require(db, 'cube', cube)
    auto.check_size(cube)
    ds, _ = auto.registry.readable(cube, db=db)
    if cube not in refs.confirmed_cube_ids(db):
        # A no-target review is deliberately never an empty published annotation.
        job = latest(db, cube)
        draft = auto.sessions.drafts.get(cube)
        image = (job or {}).get('image_review', {})
        if (not job or job['status'] != 'ready' or image.get('status') != 'no_target'
                or not draft or draft['revision'] != image.get('revision')
                or draft['document']['regions']
                or any(c['status'] not in ('rejected', 'non_target', 'exclude', 'split') for c in job['candidates'])
                or db.execute('SELECT 1 FROM annotation_version WHERE cube_id=?', (cube,)).fetchone()
                or auto.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']):
            fail('未确认保存、有未保存修改或没有有效的无目标核查')
        return dict(cube=cube, name=ds.name, source=job['baseline'], binary=refs.file_digest(ds.data_path),
                    negative=True, regions=[], review=refs.digest([job, draft]),
                    effort=effort(job['candidates'], 0)), [], None
    proof = db.execute('SELECT operation,source_hash,parts FROM annotation_reference_proof WHERE cube_id=?',
                       (cube,)).fetchone()
    if not proof:
        fail('旧标注缺少可复核的确认凭据')
    labels = {k: (code, name, bg) for k, code, name, bg in db.execute(
        'SELECT id,code,name,is_background FROM label WHERE project_id=? AND deleted_at IS NULL',
        (projects.current(db),))}
    rows, groups, snap = refs.capture(auto, db, cube, proof, labels, usage, instances=True)
    instances = []
    for r in rows:
        if labels[r['label_id']][2]:
            continue
        instances.append({k: r[k] for k in ('key', 'region_id', 'label_id', 'name', 'object_id', 'batch',
                                              'pixels', 'origin', 'purpose', 'allowed', 'revision')})
    if not instances:
        fail('无有效前景实例。纯背景请使用明确核查无目标的图片')
    if len(instances) > 512:
        fail('单图物体超过 512 个，请缩小评估范围')
    return dict(cube=cube, name=ds.name, source=proof[1], binary=rows[0]['binary'], operation=proof[0],
                parts=proof[2], version=snap.version_id, negative=False, regions=instances,
                effort=review_effort(auto, cube, proof[0], snap.document)), groups, snap


def truth(groups, snap, target, shape, foreground):
    owner = np.zeros(shape, np.int32)
    objects = []
    ignored = np.zeros(shape, bool) if snap is None else snap.label_map < -1
    for group in groups:
        y, x = np.asarray(group.pixels).T
        if group.region_id not in target.instances:
            if group.region_id in foreground:
                ignored[y, x] = True
            continue
        objects.append(dict(region=group.region_id, label=snap.label_index[str(group.class_index)],
                            unknown=group.region_id in target.unknown,
                            box=[int(x.min()), int(y.min()), int(x.max()+1), int(y.max()+1)]))
        owner[y, x] = len(objects)
    return owner, objects, ignored


def catalog(auto, ids):
    if not ids or len(ids) != len(set(ids)):
        fail('请选择不重复的图片')
    with auto.sessions._lock, snapshots.publication_lock(), connect_database(auto.paths.database) as db:
        usage = refs.permissions(db, projects.current(db))
        result = []
        for cube in ids:
            projects.require(db, 'cube', cube)
            try:
                info, _, _ = inspect(auto, db, cube, usage)
                result.append(info)
            except (DataError, ValueError, OSError, TypeError, IndexError, KeyError) as exc:
                result.append(dict(cube=cube, issue=reason(exc), regions=[]))
        return dict(images=result)


def group_keys(row, grouping):
    keys = {('cube', row['cube_id']), ('source', row['binary'])}
    for key in ('object_id', 'batch'):
        value = refs.group_id(row.get(key))
        if value and (key != 'batch' or grouping == 'batch'):
            keys.add((key, value))
    return keys


def partition(scope, images, usage):
    """Hold out connected identities including prior saves and repeated acquisitions."""
    held = set()
    missing = False
    for target, info in zip(scope.targets, images):
        ids = {r['region_id'] for r in info['regions']}
        if (len(set(target.instances)) != len(target.instances) or not set(target.instances) <= ids
                or not set(target.unknown) <= set(target.instances)
                or not (target.objects.keys() | target.batches.keys()) <= ids
                or (info['negative'] and not target.complete)
                or (not info['negative'] and not target.instances)):
            fail('请确认标注完整性并逐图选择可核验的单物体区域')
        if info['negative'] and (scope.purpose == 'test' or scope.grouping == 'batch'):
            missing_basis = []
            if scope.purpose == 'test':
                missing_basis.append('独立测试用途')
            if scope.grouping == 'batch':
                missing_basis.append('批次')
            fail(f"{info['name']} 为无目标图，缺少可核实的{'和'.join(missing_basis)}。"
                 '请改用验证、按实物留出进行背景诊断，或取消选择该图')
        held.update({('cube', target.cube), ('source', info['binary'])})
        for r in info['regions']:
            for field, values in (('object_id', target.objects), ('batch', target.batches)):
                value = values.get(r['region_id'], '').strip()
                if value and refs.group_id(r[field]) and refs.group_id(r[field]) != refs.group_id(value):
                    fail('评估不能改写已登记的实物或批次')
                if not refs.group_id(r[field]):
                    r[field] = value
            if not refs.group_id(r['object_id']) or scope.grouping == 'batch' and not refs.group_id(r['batch']):
                missing = True
            held |= group_keys(dict(r, cube_id=target.cube, binary=info['binary']), scope.grouping)
    # A common object may link several batches. Never let a held-out component
    # also contribute reference pixels or threshold calibration.
    graph = {}
    reserved = set()
    for row in usage.values():
        keys = group_keys(row, scope.grouping)
        for k in keys:
            graph.setdefault(k, set()).update(keys)
        if row['purpose'] == 'test':
            reserved |= keys
    def expand(keys):
        todo = list(keys)
        while todo:
            for k in graph.get(todo.pop(), ()):
                if k not in keys:
                    keys.add(k)
                    todo.append(k)
    expand(held)
    expand(reserved)
    if scope.purpose == 'validation' and held & reserved:
        fail('包含独立测试实物、批次或历史关联，请单独选择最终测试范围')
    if scope.purpose == 'test' and any(
            any(r['purpose'] != 'test' for r in info['regions']) for info in images):
        fail('最终独立测试只接受已登记为测试用途的全部目标区域')
    if scope.selected:
        if missing:
            fail('参考谱对照需要核对全部目标实物编号，按批次留出时还需填写批次')
        for key in scope.selected:
            r = usage.get(key)
            if (not r or not r['allowed'] or r['purpose'] != 'reference' or not refs.group_id(r['object_id'])
                    or scope.grouping == 'batch' and not refs.group_id(r['batch'])
                    or group_keys(r, scope.grouping) & (held | reserved)):
                fail('参考项已排除、缺少分组，或与目标及独立测试组重叠，请核对范围')
    return refs.digest(sorted(held)), missing


def check_use(db, scope, images, *, expected=None, run=None):
    from spectrumagent.experiments import source_use
    rows = []
    usage = refs.permissions(db, projects.current(db))
    for item in images:
        identity = {r['region_id']: r for r in item['regions']}
        row = source_use.image(item['cube'], item['binary'], dict(regions=identity))
        row['regions'] = [dict(region_id=key) for key in identity]
        rows.append(row)
        if scope.purpose == 'test' and any(
                usage.get(r['key'], {}).get('purpose') != 'test' or
                usage[r['key']]['revision'] != r['revision'] for r in item['regions']):
            fail('独立测试登记已变化，请重新核对。')
    graph = source_use.Graph(db, rows)
    relevant = set()
    for row in rows:
        group = graph.group(row, scope.grouping)
        relevant.update(group)
        if scope.purpose == 'test':
            if group & graph.developed:
                fail(source_use.TUNED)
            if group & graph.conflicts:
                fail('分组或来源冲突，请重新核对。')
        elif group & graph.held:
            fail(source_use.RESERVED)
    binding = graph.binding(relevant)
    if expected is not None and binding != expected:
        fail('来源用途或分组已变化，请重新预览。')
    if run and scope.purpose == 'test':
        for row in rows:
            source_use.insert(db, graph.project, run, row, 'independent_test',
                              binding, source_use.tokens(row))
    return binding


def historical_limitations(basis):
    """Read historical evidence as recorded. Never re-score against live permissions."""
    if basis['rules'].get('scope_version') == 2:
        return []
    scope = basis['scope']
    warnings = []
    if 'project' in basis['methods']:
        warnings.append('旧报告未核验编号大小写及实际参考清单，请重新评估项目参考及外部库的独立性、类别范围和未知统计。')
    if scope['purpose'] == 'test' or scope['grouping'] == 'batch':
        names = [i['name'] for i in basis['images'] if i['negative']]
        if names:
            warnings.append('无目标图（' + '、'.join(names) + '）的独立用途或批次无凭据，请改用普通验证重新诊断。')
    return warnings


def plan(auto, scope):
    ids = [t.cube for t in scope.targets]
    search = scope.search
    if len(set(ids)) != len(ids) or search.reference_id or search.resegment or search.revision or search.image_label_id:
        fail('评估需要独立的图片范围及分割设置')
    methods = {}
    with auto.sessions._lock, snapshots.publication_lock(), connect_database(auto.paths.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        usage = refs.permissions(db, project)
        images = [inspect(auto, db, c, usage)[0] for c in ids]
        held, missing = partition(scope, images, usage)
        use_binding = check_use(db, scope, images)
        if sum(len(r['regions']) for r in images) > 10000:
            fail('总区域超过 10000 个，请缩小范围')
        weights = auto._weights()
        if not weights:
            fail('未找到 SAM 权重，请先配置。仍可继续手工标注')
        labels = {k: v for k, v in db.execute(
            'SELECT id,name FROM label WHERE project_id=? AND deleted_at IS NULL AND is_background=0', (project,))}
        library = None
        if scope.selected:
            rows, skipped, axes = refs.catalog(auto, db, project, scope.selected, grouping=scope.grouping)
            if skipped:
                fail(skipped[0]['reason'])
            req = refs.ReferenceRequest(action='preview', targets=ids, selected=scope.selected, grouping=scope.grouping,
                                        cross_acquisition=scope.cross_acquisition, standard_id=scope.standard_id)
            library = refs.plan(auto, db, project, req, rows, axes)
            if library['skipped']:
                item = library['skipped'][0]
                fail(f"{item['image']} / {item['region_id']}：{item['reason']}。请取消勾选不合格样本后重新评估")
            if library['params']['reason']:
                if library['params']['comparisons'] < len(library['examples']):
                    needed = '其他批次的不同实物' if scope.grouping == 'batch' else '不同实物'
                    fail(f'缺少独立的同类或异类对照。请补充来自不同图片、{needed}的参考谱，'
                         '编号忽略大小写和首尾空白。也可取消参考方法，仅评估分割')
                fail('参考组的同类与异类光谱距离重叠，请核对样品或取消参考方法，仅评估分割')
            if scope.standard_id:
                ext = standards.validate(auto, db, library, scope.standard_id)
                if ext['reason']:
                    fail(ext['reason'])
                methods['external'] = dict(source=ext['source'], transform=ext['transform'],
                                           labels=sorted({e['label_id'] for e in ext['examples']}))
                library['external'] = ext
            # Catalog also contains unselected regions on the same source images.
            # This is the exact validated set passed to refs.match.
            examples = library['examples']
            fields = ('key', 'cube_id', 'image', 'version', 'region_id', 'label_id', 'object_id', 'batch', 'revision')
            methods['project'] = dict(params=library['params'], labels=sorted({r['label_id'] for r in examples}),
                                      band_indices=library['axis']['indices'], band_settings=library['band_settings'],
                                      examples=[{k: r[k] for k in fields} for r in examples],
                                      groups=refs.group_counts(examples), digest=refs.digest(library))
        elif scope.standard_id:
            fail('外部库需要从评估范围外选择可用的本机参考样品')
        for info in images:
            ds, _ = auto.registry.readable(info['cube'], db=db) if library else auto.registry.get(info['cube'])
            if max(search.view.bands) >= ds.shape[2]:
                fail(ds.name+' 的 RGB 波段超出范围')
            if library:
                refs.check_axis(ds, library['axis'])
        record = dict(project=project, scope=scope.model_dump(mode='json'), images=images,
                      groups=refs.group_counts([r for im in images for r in im['regions']]),
                      labels=labels, methods=methods, grouping_digest=held, group_missing=missing, use_binding=use_binding,
                      segmentation=dict(generator=GENERATOR_VERSION, weights=weights),
                      rules=dict(iou=IOU, related=RELATED, high=HIGH, scope_version=2))
        return record, library
