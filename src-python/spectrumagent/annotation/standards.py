"""Immutable, project-local external spectra. No training or publication side effects."""
import csv
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Annotated, Literal
from unicodedata import normalize

import numpy as np
from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.data.readers.header import key_name
from spectrumagent.storage import guard
from . import references as refs
from .draft import Input
from .engines.sam import packed, unpacked
from .labels import now

LIMIT = 4 * 1024 * 1024
METHOD = 'external-angle-v2'
STALE = '外部标准库或标签已变化，请重新核对映射、本机样品及目标范围'


class Metadata(Input):
    source: refs.Name
    version: refs.Name
    instrument: refs.Name
    conditions: refs.Name
    unit: Literal['nm', 'um', 'μm', 'µm']
    quantity: Literal['reflectance', 'percent', 'absorbance', 'dn', 'unknown']
    processing: Literal['none', 'processed', 'unknown']
    sampling: Literal['centers', 'dense']


class StandardRequest(Input):
    action: Literal['current', 'inspect', 'preview', 'apply', 'revoke']
    path: Annotated[str, Field(max_length=2048)] = ''
    metadata: Metadata | None = None
    mapping: list[refs.Name | None] = Field(default_factory=list, max_length=128)
    sha256: refs.Token | None = None
    preview: refs.Token | None = None
    revision: refs.Token | None = None


def norm(value):
    return normalize('NFKC', value).strip().casefold()


def raw_file(name):
    path = Path(name)
    if (not path.is_absolute() or path.drive.startswith(chr(92)) or name.startswith(('\\\\', '//')) or '..' in path.parts
            or ':' in name[len(path.drive):] or path.suffix.lower() != '.csv' or '\0' in name):
        refs.fail('请选择本机 CSV 文件的绝对路径')
    try:
        if path.is_reserved() or path.resolve(strict=True) != path or not path.is_file():
            refs.fail('请选择普通 CSV 文件，请勿使用链接或已移动的文件')
        with path.open('rb') as stream:
            raw = stream.read(LIMIT + 1)
    except (OSError, RuntimeError, ValueError):
        refs.fail('无法读取原 CSV，请检查路径或重新选择')
    if len(raw) > LIMIT:
        refs.fail('CSV 超过 4 MiB，请拆分曲线')
    return raw


def parse(raw):
    try:
        reader = csv.reader(StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    except UnicodeError:
        refs.fail('请另存为 UTF-8 逗号分隔 CSV')
    try:
        header = next(reader, [])
        if not 2 <= len(header) <= 129 or norm(header[0]) not in ('wavelength', '波长'):
            refs.fail('第 1 行首列应为 wavelength，其后应有 1–128 条曲线')
        names, seen = [], {norm(header[0])}
        for i, name in enumerate(header[1:], 2):
            if not name.strip() or len(name) > 80 or not name.isprintable() or norm(name) in seen:
                refs.fail(f'第 1 行第 {i} 列名称为空、过长、含控制字符或重名')
            names.append(name.strip())
            seen.add(norm(name))
        rows = []
        for row in reader:
            if len(rows) >= 8192 or (len(rows)+1)*len(names) > 256000:
                refs.fail('最多 8192 个波长、256000 个光谱值，请拆分文件')
            if len(row) != len(header):
                refs.fail(f'第 {reader.line_num} 行列数不匹配，应为 {len(header)} 列')
            values = []
            for i, cell in enumerate(row, 1):
                try:
                    if '_' in cell or len(cell) > 64 or not np.isfinite(v := float(cell)):
                        raise ValueError
                except ValueError:
                    refs.fail(f'第 {reader.line_num} 行第 {i} 列为空或不是有限数值')
                values.append(v)
            if values[0] <= 0 or (rows and values[0] <= rows[-1][0]):
                refs.fail(f'第 {reader.line_num} 行第 1 列波长须为正数且严格递增，不能重复')
            rows.append(values)
    except csv.Error:
        refs.fail(f'第 {reader.line_num} 行 CSV 格式错误，请检查引号及字段长度')
    if len(rows) < 3:
        refs.fail('至少需要 3 个有效波长')
    return names, np.asarray(rows).T


def labels(db, project):
    return {k: dict(name=n, code=c) for k,n,c in db.execute(
        'SELECT id,name,code FROM label WHERE project_id=? AND deleted_at IS NULL AND is_background=0',
        (project,))}


def chart(axis, series):
    indices = np.linspace(0, len(axis)-1, min(160, len(axis)), dtype=int)
    return dict(axis=np.asarray(axis)[indices].tolist(),
                series=[dict(name=name, values=np.asarray(v)[indices].tolist()) for name,v in series])


def latest(db, project):
    row = db.execute('SELECT id,previous,payload FROM annotation_standard_version '
                     'WHERE project_id=? ORDER BY rowid DESC LIMIT 1', (project,)).fetchone()
    if not row:
        return None, None
    token, previous, blob = row
    data = unpacked(blob) if blob else None
    if refs.digest([project, previous, data]) != token:
        refs.fail(STALE)
    return token, data


def check(db, project, data):
    if sha256(raw_file(data['path'])).hexdigest() != data['sha256']:
        refs.fail('原 CSV 内容已被替换，请重新导入并核对本机样品及目标范围')
    active = labels(db, project)
    if any(active.get(k) != v for k,v in data['labels'].items()):
        refs.fail(STALE)


def active_version(db, project, token):
    current, data = latest(db, project)
    if not data or current != token:
        refs.fail(STALE)
    check(db, project, data)
    return data


def request(service, cube, req):
    with connect_database(service.paths.database) as db:
        if req.action in ('apply', 'revoke'):
            db.execute('BEGIN IMMEDIATE')
        projects.require(db, 'cube', cube)
        project = projects.current(db)
        revision, old = latest(db, project)
        if req.action == 'current':
            issue = ''
            if old:
                try:
                    check(db, project, old)
                except DataError as exc:
                    issue = exc.as_dict()['detail']
            return dict(revision=revision, active=old and old['summary'], issue=issue)
        if req.revision != revision:
            refs.fail(STALE)
        if req.action == 'revoke':
            if not old:
                refs.fail(STALE)
            data = None
        else:
            storage = guard.for_database(service.paths.database)
            path = Path(req.path)
            if any(path.is_relative_to(p) for p in (storage.root, *storage.project_outputs.values())):
                refs.fail('请选择项目输出和应用数据目录之外的原始标准 CSV')
            raw = raw_file(req.path)
            sha = sha256(raw).hexdigest()
            names, table = parse(raw)
            summary = dict(path=req.path, sha256=sha, names=names, bands=len(table[0]),
                           plot=chart(table[0], zip(names, table[1:])))
            if req.action == 'inspect':
                return summary
            if not req.metadata or req.sha256 != sha or len(req.mapping) != len(names) or not any(req.mapping):
                refs.fail('请重新预览原文件，补齐测量信息并至少选择一条曲线')
            meta = req.metadata.model_dump()
            if any(norm(v) in ('', 'unknown', '未知', 'n/a', 'none', 'na', '-', 'unspecified')
                   for k,v in meta.items() if k in ('source','version','instrument','conditions')):
                refs.fail('请补充来源、版本、仪器和测量条件')
            if meta['quantity'] not in ('percent','reflectance') or meta['processing'] != 'none':
                refs.fail('仅支持未经额外预处理的反射率或百分反射率，吸光度、DN 或未知条件仅可查看原曲线')
            known = labels(db, project)
            curves = []
            for i, label in enumerate(req.mapping, 1):
                if label is None:
                    continue
                if label not in known:
                    refs.fail(f'第 {i+1} 列对应背景、已删除或非本项目标签')
                values = table[i] / (100 if meta['quantity']=='percent' else 1)
                bad = np.flatnonzero((values < 0) | (values > 1))
                if len(bad):
                    refs.fail(f'第 {bad[0]+2} 行第 {i+1} 列超出反射率范围')
                if not 1e-5 < values.mean() < .99999:
                    refs.fail(f'第 {i+1} 列为零向量、过暗或饱和')
                curves.append(dict(label_id=label, column=i+1, title=names[i-1], curve=values.tolist()))
            axis = table[0] * (1 if meta['unit']=='nm' else 1000)
            if not np.isfinite(axis).all() or np.any(np.diff(axis)<=0):
                refs.fail('单位转换后波长超出范围或重复')
            selected = {c['label_id']:known[c['label_id']] for c in curves}
            summary.update(metadata=meta, mapping=req.mapping, labels=selected)
            data = dict(summary=summary, labels=selected, path=req.path, sha256=sha, axis=axis.tolist(), curves=curves)
            token = refs.digest([project, revision, data])
            if req.action == 'preview':
                return dict(summary, preview=token)
            if req.preview != token:
                refs.fail('内容、版本或映射已变化，请重新预览')
            check(db, project, data)
            storage.add_sources([path])
        token = refs.digest([project, revision, data])
        db.execute('INSERT INTO annotation_standard_version VALUES (?,?,?,?,?)',
                   (token, project, revision, packed(data) if data else None, now()))
        return dict(revision=token, active=data and data['summary'], issue='')


def compatible(ds, meta, spec):
    actual = refs.axis(ds, indices=spec.get('indices'))
    if actual['unit'] == spec['unit'] and actual['fwhm'] != spec['fwhm']:
        if actual['fwhm'] is None or spec['fwhm'] is None:
            refs.fail(ds.name+' 与本机样品的 FWHM 带宽声明不完整，请核对头文件')
        for i, (width, expected) in enumerate(zip(actual['fwhm'], spec['fwhm']), 1):
            if width != expected:
                unit = actual['unit']
                channel = spec['indices'][i-1]+1 if 'indices' in spec else i
                refs.fail(f'{ds.name} 第 {channel} 通道 FWHM 带宽换算为 {width:g} {unit}，'
                          f'本机样品为 {expected:g} {unit}，请核对带宽及单位')
    refs.compatible(actual, spec, ds.name)
    declaration = actual['measurement']
    refs.require_reflectance(declaration, ds.name, external=True)
    for field, label in [('instrument', '仪器'), ('conditions', '测量条件')]:
        if declaration[field] != norm(meta[field]):
            refs.fail(ds.name+' 的'+label+'与标准库不同，请核对数据集测量信息')
    fields = {}
    for name, value in ds.metadata.items():
        key = key_name(name)
        if key in fields:
            refs.fail(ds.name+' 的头字段重复，请核对 '+name)
        fields[key] = value
    if 'bbl' in fields and 'badbandslist' in fields:
        refs.fail(ds.name+' 的坏波段声明重复')
    if 'bbl' in fields or 'badbandslist' in fields:
        bbl = fields.get('bbl', fields.get('badbandslist'))
        if (not isinstance(bbl, list) or len(bbl)!=ds.shape[2]
                or any(str(v).strip() not in ('0','1') for v in bbl)
                or any(str(bbl[i]).strip()!='1' for i in spec.get('indices', range(ds.shape[2])))):
            refs.fail(ds.name+' 的 BBL 格式错误或选中通道含坏波段，请核对并排除')
    if any(k in fields for k in ('spectralresponse','responsefunction','spectralresponsefunction','srf')):
        refs.fail('首版不支持外部响应函数，请先核实仪器响应')


def alignment(source, spec, sampling):
    """Plan the band integral using declared widths, never a spacing proxy."""
    scale = 1000 if spec['unit']=='um' else 1
    centers = np.asarray(spec['wavelengths'], float)*scale
    original = np.asarray(spec.get('source_axis', spec)['wavelengths'], float)*scale
    indices = spec.get('indices', list(range(len(original))))
    excluded = sorted(set(range(len(original))) - set(indices))
    x = np.asarray(source, float)
    # Even one missing sample on an otherwise regular grid doubles a step.
    # Compare with a relative tolerance for axes converted from micrometers.
    def gap(steps):
        return steps.max() >= (2-1e-8)*np.median(steps)

    if len(original)>8192 or not np.isfinite(original).all() or gap(np.diff(original)):
        refs.fail('本机原始波长轴有缺口或超过 8192 个波段')
    widths = None if spec['fwhm'] is None else np.asarray(spec['fwhm'],float)*scale
    if widths is not None and (widths.shape!=centers.shape or not np.isfinite(widths).all() or np.any(widths<=0)):
        refs.fail('FWHM 带宽声明无效')
    if widths is not None and np.any(centers <= widths/2):
        refs.fail('FWHM 带宽超出有效波长范围，请核对带宽及单位')
    identical = x.shape == centers.shape and np.allclose(x, centers, atol=1e-8, rtol=0)
    if sampling == 'centers':
        if x.shape == original.shape and np.allclose(x, original, atol=1e-8, rtol=0):
            return dict(method='同轴直读', nm=centers.tolist(), excluded=excluded), lambda v: np.asarray(v)[indices]
        if not identical:
            refs.fail('请提供与原始轴或有效波段逐一相同的波长。重采样需提供高分辨率标准及本机 FWHM')
        return dict(method='同轴直读', nm=centers.tolist(), excluded=excluded), lambda v: np.asarray(v)
    if widths is None:
        refs.fail('重采样缺少本机 FWHM，不能使用通道间隔代替带宽')
    left, right = centers-widths/2, centers+widths/2
    if not np.isfinite(right).all() or np.any(left>=right):
        refs.fail('波段中心与 FWHM 无法构成有效带宽')
    # Conversion and center +/- half-width can round in opposite directions.
    # Only absorb binary64 noise (four representable steps at the endpoints).
    # Never evaluate a partial trapezoid outside the measured support.
    lo, hi = left.min(), right.max()
    if (x[0]-lo > 4*np.spacing(abs(lo)) or hi-x[-1] > 4*np.spacing(abs(hi))):
        refs.fail('标准谱未覆盖全部带宽，禁止外推')
    left, right = np.maximum(left, x[0]), np.minimum(right, x[-1])
    if np.any(left >= right):
        refs.fail('标准谱没有覆盖有效带宽')
    steps = np.diff(x)
    used = (x[1:]>left.min()) & (x[:-1]<right.max())
    if gap(steps[used]) or steps[used].max() > widths.min()/2+1e-9:
        refs.fail('标准谱存在波段缺口或采样不足，每个带宽至少需两个间隔')
    # Integrate the piecewise linear spectrum using its cumulative trapezoids
    # and exact partial intervals at both edges of each rectangular band.
    span = slice(int(np.flatnonzero(used)[0]), int(np.flatnonzero(used)[-1])+2)
    x = x[span]
    steps = np.diff(x)

    def transform(v):
        y = np.asarray(v)[span]
        slopes = np.diff(y)/steps
        sums = np.r_[0., np.cumsum((y[1:]+y[:-1])*steps/2)]
        def integral(z):
            i = np.clip(np.searchsorted(x,z)-1,0,len(x)-2)
            delta = z-x[i]
            return sums[i]+delta*(y[i]+slopes[i]*delta/2)
        return (integral(right)-integral(left))/(right-left)
    return dict(method='FWHM 矩形带宽积分（非实测响应函数）', nm=centers.tolist(),
                widths=widths.tolist(), excluded=excluded, window=[float(left.min()),float(right.max())],
                trim_reason='仅积分各通道带宽内的分段线性曲线，窗口外不参与'), transform


def validate(service, db, data, token):
    project = data['project']
    lib = active_version(db, project, token)
    meta = lib['summary']['metadata']
    local, spec, params = data['examples'], data['axis'], data['params']
    for cube in {r['cube_id'] for r in local} | set(data['targets']):
        ds, _ = service.registry.readable(cube)
        compatible(ds, meta, spec)
    if len(lib['curves'])*len(spec['wavelengths']) > 1_000_000:
        refs.fail('对齐后曲线过多，请减少选入曲线')
    try:
        info, transform = alignment(lib['axis'], spec, meta['sampling'])
    except DataError as exc:
        refs.fail(local[0]['image']+' 与所选目标的共同波段条件不满足要求，'+exc.as_dict()['detail'])
    rows = []
    for c in lib['curves']:
        v = transform(c['curve'])
        if not np.isfinite(v).all() or not 1e-5 < v.mean() < .99999 or np.min(v)<-1e-9 or np.max(v)>1.000000001:
            refs.fail(c['title']+' 对齐后无有效反射率')
        rows.append(dict(key=refs.digest([token,c['column']]), name=lib['labels'][c['label_id']]['name'],
                         label_id=c['label_id'], image=c['title'], region_id='列 '+str(c['column']),
                         object_id='', batch='', curve=v.tolist()))
    reason = params['reason']
    if set(lib['labels']) != {r['label_id'] for r in local}:
        reason = '请为每个映射类别选择本机实物，仅选入库内类别'
    comparisons = []
    distances = refs.angle(refs.unit(np.array([r['curve'] for r in local])),
                           refs.unit(np.array([r['curve'] for r in rows])))
    for r, angles in zip(local,distances):
        i = int(np.argmin(angles))
        other = [a for t,a in zip(rows,angles) if t['label_id']!=rows[i]['label_id']]
        gap = float(min(other)-angles[i]) if other else None
        ok = (not params['reason'] and rows[i]['label_id']==r['label_id'] and gap is not None
              and gap >= params['min_gap'] and angles[i]<=params['max_angle'])
        comparisons.append(dict(key=r['key'], closest=rows[i]['image'], label=rows[i]['name'],
                                angle=float(angles[i]), gap=gap, passed=bool(ok)))
        if not ok and not reason:
            reason = '已知样品与标准谱不符、距离过远或异类过近，请检查映射与测量条件'
    # A second, unrelated curve must not silently extend a validated class.
    for c, angles in zip(rows, distances.T):
        if reason:
            break
        same = min(a for r,a in zip(local,angles) if r['label_id']==c['label_id'])
        diff = min(a for r,a in zip(local,angles) if r['label_id']!=c['label_id'])
        if same>params['max_angle'] or diff-same<params['min_gap']:
            reason = c['image']+' 缺少相符的本机样品，请补充或排除此曲线'
    counts = [dict(name=v['name'], objects=refs.group_counts(
        [r for r in local if r['label_id'] == label])['object_id']) for label,v in lib['labels'].items()]
    source = dict(id=token, sha256=lib['sha256'], metadata=meta, algorithm=METHOD,
                  alignment=info['method'])
    return dict(source=source, transform=info, examples=rows, checks=comparisons, counts=counts, reason=reason)


def report(data):
    ext = data['external']
    series = [('标准 · '+r['image'],r['curve']) for r in ext['examples']]
    series.extend(('本机 · '+r['name']+' '+r['image']+'/'+r['region_id'],r['curve']) for r in data['examples'])
    return dict(plot=chart(ext['transform']['nm'], series),
                **{k:ext[k] for k in ('source','checks','counts','reason')})


def verify(db, data):
    ext = data['external']
    source = ext['source']
    if ext['reason'] or source['algorithm'] != METHOD or data['params']['reason']:
        refs.fail(STALE)
    lib = active_version(db, data['project'], source['id'])
    if lib['sha256'] != source['sha256']:
        refs.fail(STALE)


def combine(data, ds, mask, check, local):
    ext = data['external']
    rec = refs.match(dict(data, examples=ext['examples']), ds, mask, check)
    rec.update(standard=ext['source'], project=local)
    if rec['label_id']:
        if not local['label_id'] or rec['label_id'] != local['label_id']:
            rec.update(label_id=None, risk='conflict', reason='外部标准与项目参考谱未达成一致，请逐项判断')
            if local['reference'].get('passed') is False:
                rec['reason'] += '；' + local['reason']
        else:
            rec['reason'] = '外部标准与项目参考谱一致，仍需人工核查'
    return rec
