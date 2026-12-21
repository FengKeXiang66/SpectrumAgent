"""Project-scoped folder plans. Only sample metadata is written at apply time."""
from collections import defaultdict, OrderedDict
from threading import Lock
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import unicodedata
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.storage.guard import for_database
from .labels import CustomRequest, ImportTreeScope, LabelStore, insert_label, invalid, now, LABEL_COLORS

# Previews have no durable side effects. A restart requires a fresh preview,
# while already committed receipts can still be replayed.
_SECRET = secrets.token_bytes(32)
# A small diagnostic cache contains only hashes. It never authorizes a write.
_previews = OrderedDict()
_preview_lock = Lock()
SPECTRAL = 'folder_spectral'
MAPPING_CHANGED = '目录关联、标签或来源已变化，请重新准备文件夹＋光谱辅助'


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def directory_identity(project, header, sources):
    """Only label a registered header. Never resolve a caller-supplied directory."""
    parent = Path(header).parent
    # The guard also registers individual file parents. Prefer the outer
    # registered root for display, without deriving a common ancestor.
    root = next((p for p in (*reversed(parent.parents), parent)
                 if p != p.parent and p in sources), parent)
    parts = (root.name or '根目录', *parent.relative_to(root).parts)
    identity = [project, os.path.normcase(str(root)), os.path.normcase(str(parent))]
    return 'D' + digest(identity)[:24], '/'.join(parts)


def norm(value):
    return ' '.join(unicodedata.normalize('NFKC', value).split()).casefold()


def kind(value):
    value = norm(value)
    if re.search(r'混合|混装|混放|多类|多种|mixed|mixture|^mix$|[+、&]', value):
        return '混合目录'
    if re.fullmatch(r'(train(ing)?|test(ing)?|val(idation)?|训练|测试|验证)(集|数据|[ _-]?set)?', value):
        return '数据用途'
    if re.match(r'^(批次|批号|batch|lot)', value):
        return '批次'
    if re.fullmatch(r'(19|20)\d\d([-_.年]?\d{1,2}[-_.月]?\d{1,2}日?)?', value):
        return '日期'
    if re.match(r'^(实物|编号|样本号|样品号|sample[_ -]?\d|id[_ -]?\d|样品\d|扫描\d)', value) or value.isdecimal():
        return '实物编号'
    if re.match(r'^(背景|参考板|黑板|白板|background|bg$|dark$|white$)', value):
        return '背景或参考板'
    return ''


def stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def source(dataset, root):
    from spectrumagent.preprocess.run import file_sha256
    paths = [Path(dataset[k]) for k in ('header_path', 'data_path')]
    for path in paths:
        if (not path.is_file() or path.resolve(strict=True) != path or path.is_symlink()
                or any(p.is_symlink() or p.is_junction() for p in path.parents)):
            raise OSError('source missing or linked')
    if not paths[0].is_relative_to(root):
        raise OSError('outside root')
    before = [stamp(p) for p in paths]
    content = cube_content_hash(*(file_sha256(p) for p in paths))
    if before != [stamp(p) for p in paths]:
        raise stale()
    return content, dict(zip(paths, before))


def stale():
    return DataError('FOLDER_STALE', '项目、范围、目录映射、源文件或标签发生变化，请重新预览并核对差异')


def catalog(db, project):
    return [dict(id=i, name=n, code=c, color_hex=color, is_background=bool(bg), deleted=deleted)
            for i,n,c,color,bg,deleted in db.execute(
                'SELECT id,name,code,color_hex,is_background,deleted_at FROM label WHERE project_id=? ORDER BY id',
                (project,))]


def context(store, project):
    with connect_database(store.database) as db:
        store.require_project(db, project)
        roots = for_database(store.database).sources
        relevant = set()
        for (header,) in db.execute("SELECT json_extract(payload,'$.header_path') FROM dataset_registry WHERE project_id=?", (project,)):
            relevant.update(p for p in Path(header).parents if p in roots)
        labels = [v for v in catalog(db, project) if v['deleted'] is None and not v['is_background']]
        batches = [dict(json.loads(receipt), created_at=t, root=root, undone=bool(done), mode=mode)
                   for receipt,t,root,done,mode in db.execute(
                       'SELECT receipt,created_at,root,undone,mode FROM folder_batch WHERE project_id=? ORDER BY rowid DESC',
                       (project,))]
        return dict(roots=sorted(map(str, relevant), key=lambda p: (len(Path(p).parts), p)),
                    batches=batches, labels=labels,
                    project_name=db.execute('SELECT name FROM project WHERE id=?', (project,)).fetchone()[0])


def history(db, project):
    last = {}
    for cube,header,label,folder,live,content in db.execute("""
            SELECT i.cube_id,i.header,i.label_id,i.directory,i.live,i.source_hash FROM folder_item i
            JOIN folder_batch b ON b.id=i.batch_id WHERE b.project_id=? AND b.undone IS NULL ORDER BY i.rowid""",
            (project,)):
        last[cube] = (header,label,folder,live,content)
    return last


def recommended(groups, names):
    scores = defaultdict(int)
    for parts, members in groups.items():
        for level, part in enumerate(parts[:10], 1):
            weight = 5 if names.get(norm(part)) else -2 if kind(part) else 1
            scores[level] += len(members)*weight
    return max(scores, key=lambda i: (scores[i], -i), default=1)


def _scan_root(store, db, project, req, index):
    """Return (root, registry_only). A common parent never grants directory access."""
    try:
        return store._import_root(req.root), False
    except DataError as error:
        # Only this specific failure follows all the strict path and link checks.
        if (error.code != 'INVALID_LABEL' or req.depth != 1 or
                error.payload.context.get('fields') != [{'field': 'root', 'message': '根目录超出已登记数据根'}]):
            raise
        store.require_project(db, project)
        path = Path(req.root)
        children = {Path(dataset['header_path']).parent for dataset in index.values()}
        sources = for_database(store.database).sources
        if (path.parent == path or not path.is_dir() or len(children) < 2
                or any(child.parent != path or not child.is_dir() or child.is_symlink() or child.is_junction()
                       or not any(child.is_relative_to(src) for src in sources) for child in children)):
            raise
        return path, True


def scan(store, db, req):
    project = req.project_id
    store.require_project(db, project)
    labels = catalog(db, project)
    lookup = defaultdict(dict)
    active = {}
    for label in labels:
        if label['deleted'] is None:
            active[label['id']] = label
            for field in ('code', 'name'):
                lookup[norm(label[field])][label['id']] = label
    rules = {r.directory:r for r in req.rules}
    ids = set(req.cube_ids)
    # Exactly one project registry pass, independent of the directory count.
    index = {cube:json.loads(payload) for cube,payload in db.execute(
        'SELECT id,payload FROM dataset_registry WHERE project_id=? ORDER BY id', (project,)) if cube in ids}
    if index.keys() != ids:
        raise DataError('FOLDER_STALE', f'所选图片中有 {len(ids-index.keys())} 张已移除或不属于当前项目，请重新预览')
    root, registry_only = _scan_root(store, db, project, req, index)
    groups, skipped, hashes, stamps = defaultdict(list), [], {}, {}
    for cube, dataset in index.items():
        path = Path(dataset['header_path'])
        if not path.is_relative_to(root):
            skipped.append(dict(cube_id=cube, name=path.name, reason='不在所选根目录'))
            continue
        try:
            hashes[cube], check = source(dataset, root)
            stamps.update(check)
        except (OSError, RuntimeError):
            skipped.append(dict(cube_id=cube, name=path.name, reason='源文件不可读或含链接'))
            continue
        groups[path.parent.relative_to(root).parts].append(cube)
    depth = req.depth or recommended(groups, lookup)
    try:
        folders = () if registry_only else store._tree_directories(root, depth)
    except (OSError, RuntimeError) as exc:
        raise invalid('root', '无法扫描目录，请检查源文件') from exc
    names = {Path(*p).as_posix():p for p in groups}
    covered = {p[:depth] for p in groups}
    for f in folders:
        parts = f.relative_to(root).parts
        if parts not in covered:
            names[f.relative_to(root).as_posix()] = parts
    if len(names) > 1000:
        raise invalid('root', '目录超过 1000 个，请缩小范围')
    if not rules.keys() <= names.keys():
        raise stale()
    prior = history(db, project)
    existing = defaultdict(list)
    for cube,label,origin,at in db.execute(
            'SELECT cube_id,label_id,source,created_at FROM sample_label WHERE project_id=? ORDER BY label_id', (project,)):
        if cube in ids:
            existing[cube].append((label,origin,at))
    used = {norm(v[k]) for v in labels for k in ('name','code')} | {'bg'}
    # Internal codes must not shadow another incoming name, including an
    # explicit name entered for a different directory in this same plan.
    used.update(norm(r.name) for r in req.rules if r.name)
    used.update(norm(p) for parts in names.values() for p in parts)
    used.add(norm(root.name))
    planned, rows, changes = {}, [], []
    serial = 0
    sources = for_database(store.database).sources
    base = next((p for p in reversed(root.parents) if p in sources),root)
    prefix = (base.name,*root.relative_to(base).parts)
    for directory,parts in sorted(names.items()):
        members = groups[parts]
        segments = parts or (root.name,)
        part = segments[depth-1] if len(segments) >= depth else ''
        rule = rules.get(directory)
        name = (rule.name if rule and rule.name else part).strip()
        manual = rule and (rule.name or rule.label_id)
        markers = [kind(p) for p in segments]
        blocked = any(m in ('混合目录','背景或参考板') for m in [*markers, *map(kind, prefix)])
        reason = problem = ''
        matches = lookup.get(norm(name), {})
        label = None
        if not members:
            reason = '无匹配的已登记图片'
        elif rule and rule.exclude:
            reason = '已排除'
        elif rule and rule.label_id:
            label = active.get(rule.label_id)
            if not label or label['is_background']:
                raise stale()
        elif not manual and (not name or kind(part)):
            reason = kind(part) or '层级不足'
        elif len(matches) > 1:
            problem = '名称或编码对应多个标签，请选定已有类别'
        elif matches:
            label = next(iter(matches.values()))
            if label['is_background']:
                problem = '匹配背景标签，请重新选择'
        if label:
            name, code, color = label['name'], label['code'], label['color_hex']
        elif not reason and not problem:
            key = norm(name)
            if key not in planned:
                serial += 1
                while norm(f'L{serial:03d}') in used:
                    serial += 1
                code = f'L{serial:03d}'
                used.add(norm(code))
                planned[key] = name,code,LABEL_COLORS[len(planned)%len(LABEL_COLORS)]
            name,code,color = planned[key]
        else:
            code = color = ''
        target = label['id'] if label else None
        same = bool(rule and rule.same_class)
        if same and (blocked or reason or problem):
            raise DataError('FOLDER_RULE', '混合、背景或未映射目录不能统一预填，请重新预览')
        other = 0
        for cube in members:
            header = index[cube]['header_path']
            if any(i != target for i,_,_ in existing[cube]):
                other += 1
            if cube in prior:
                old, old_label, old_dir, live, old_hash = prior[cube]
                if old != header or hashes[cube] != old_hash or old_label != target or not live:
                    changes.append(dict(cube_id=cube, before=old, after=header,
                        previous_label=active.get(old_label, {}).get('name','已失效'),
                        next_label=name, source_changed=hashes[cube] != old_hash))
        rows.append(dict(directory=directory, sample_count=len(members), cube_ids=members, name=name,
            code=code, color_hex=color, label_id=target, reuse=bool(target), reason=reason, conflict=problem,
            metadata=[f'{p} · {m}' for p,m in zip(segments,markers) if m], other_labels=other,
            prefill_allowed=not (blocked or reason or problem), same_class=same))
    result = dict(root=str(root), depth=depth, candidates=rows, skipped=skipped, changes=changes,
                  matched=sum(len(r['cube_ids']) for r in rows if not r['reason'] and not r['conflict']))
    latest = db.execute('SELECT id,undone FROM folder_batch WHERE project_id=? ORDER BY rowid DESC LIMIT 1',
                        (project,)).fetchone()
    identity = {'项目或所选图片':digest([project,sorted(ids)]), '根目录或映射规则':digest(req.model_dump()),
                '登记路径或样品':digest(index), '源文件':digest([hashes,sorted((str(p),s) for p,s in stamps.items())]),
                '项目标签':digest(labels), '已有图片关联或批次':digest([existing,latest]), '目录预览':digest(result)}
    return result, identity, index, hashes, stamps


def quick_scope(db, project, status, directories=None):
    """Offer direct material folders, leaving nested or ambiguous layouts to the data page."""
    ids = {cube for cube, state in status.items() if state in ('new', 'pending', 'retry')}
    if not ids or len(ids) > 1000:
        return None
    if has_expectations(db, project, ids):
        return None
    index = {cube: {'header_path': header} for cube, header in db.execute(
        "SELECT id,json_extract(payload,'$.header_path') FROM dataset_registry WHERE project_id=?",
        (project,)) if cube in ids}
    if index.keys() != ids:
        return None
    parents = {cube: Path(dataset['header_path']).parent for cube, dataset in index.items()}
    paths = set(parents.values())
    if not paths or len({path.parent for path in paths}) != 1:
        return None
    root = next(iter(paths)).parent if len(paths) > 1 else next(iter(paths))
    database = db.execute('PRAGMA database_list').fetchone()[2]
    if not database or root.parent == root:
        return None
    try:
        req = ImportTreeScope(project_id=project, root=str(root), depth=1, cube_ids=list(ids))
        _scan_root(LabelStore(database), db, project, req, index)
    except (DataError, OSError, RuntimeError):
        return None
    labels = [r for r in catalog(db, project) if r['deleted'] is None]
    rules = []
    for path in sorted(paths):
        if kind(path.name) or len(path.name) > 128:
            return None
        matches = [r for r in labels if norm(path.name) in (norm(r['name']), norm(r['code']))]
        if len(matches) > 1 or matches and matches[0]['is_background']:
            return None
        if not matches and len(paths) == 1:
            return None
        mapping = {'label_id': matches[0]['id']} if matches else {
            'name': path.name.upper() if re.fullmatch('[a-zA-Z]{2,5}', path.name) else path.name}
        rules.append(dict(directory=path.relative_to(root).as_posix(), same_class=True, **mapping))
    if directories is not None:
        directories.update({cube: path.relative_to(root).as_posix() for cube, path in parents.items()})
    return dict(project_id=project, root=str(root), depth=1, mode='prefill', rules=rules,
                cube_ids=[key for key in status if key in parents])


def signature(nonce, identity):
    return nonce+'.'+hmac.digest(_SECRET, (nonce+digest(identity)).encode(), 'sha256').hex()


def preview(store, req):
    with connect_database(store.database) as db:
        db.execute('BEGIN')
        result, identity, *_ = scan(store, db, req)
    token = signature(uuid4().hex, identity)
    with _preview_lock:
        _previews[token] = identity
        if len(_previews) > 128:
            _previews.popitem(last=False)
    return dict(result, preview_token=token)


def _public_receipt(receipt):
    return {k: v for k, v in receipt.items() if k != 'spectral_scope'}


def has_expectations(db, project, ids):
    return bool(db.execute("""SELECT 1 FROM folder_expectation e JOIN folder_batch b ON b.id=e.batch_id
        WHERE b.project_id=? AND b.undone IS NULL AND e.cube_id IN (SELECT value FROM json_each(?))
        AND e.rowid=(SELECT max(rowid) FROM folder_expectation WHERE cube_id=e.cube_id)
        LIMIT 1""", (project, json.dumps(list(ids)))).fetchone())


def resolve_label(db, project, row, planned):
    if row['label_id']:
        return row['label_id']
    if row['code'] not in planned:
        planned[row['code']] = insert_label(db, CustomRequest(project_id=project,
            code=row['code'], name=row['name'], color_hex=row['color_hex'], tree_path='材料'),
            origin='custom')['id']
    return planned[row['code']]


def apply(store, request):
    req = ImportTreeScope(**request.model_dump(exclude={'preview_token'}))
    batch = request.preview_token.split('.')[0]
    key = digest(request.model_dump())
    with store.lock, connect_database(store.database, timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        store.require_project(db, req.project_id)
        receipt = db.execute('SELECT request_hash,receipt,undone FROM folder_batch WHERE id=?', (batch,)).fetchone()
        if receipt:
            if receipt[0] != key or receipt[2]:
                raise stale()
            return _public_receipt(json.loads(receipt[1]))
        result, identity, index, hashes, stamps = scan(store, db, req)
        if not hmac.compare_digest(signature(batch, identity), request.preview_token):
            with _preview_lock:
                old = _previews.get(request.preview_token)
            if old:
                diff = '、'.join(k for k,v in identity.items() if old.get(k) != v)
                raise DataError('FOLDER_STALE', f'{diff}已变化，本批未应用，请重新预览')
            raise stale()
        rows = [r for r in result['candidates'] if not r['reason']]
        if has_expectations(db, req.project_id, [c for r in rows for c in r['cube_ids']]):
            raise DataError('FOLDER_STALE', '所选图片已有确认的预期类别，请从接入卡调整或先撤销映射')
        if not rows or any(r['conflict'] for r in rows):
            raise invalid('rules', '请排除冲突或选择有效类别后重新预览')
        if req.mode == 'prefill' and not any(r['same_class'] for r in rows):
            raise invalid('rules', '请先明确确认需要预填的目录内每张图的目标同类')
        if req.mode == SPECTRAL:
            if (result['matched'] != len(req.cube_ids) or result['changes']
                    or any(not r['same_class'] or not r['prefill_allowed'] or r['other_labels'] for r in rows)):
                raise invalid('rules', '组合模式要求每张目标图都有唯一且明确的同类目录关联')
            # A new preview after a lost response or a failed start can reuse
            # the same authorization, even after restarting the application.
            existing = db.execute("""SELECT b.receipt FROM folder_item i JOIN folder_batch b ON b.id=i.batch_id
                WHERE i.cube_id=? AND b.project_id=? ORDER BY i.rowid DESC LIMIT 1""",
                (req.cube_ids[0], req.project_id)).fetchone()
            if existing:
                prior = json.loads(existing[0])
                if prior.get('spectral_scope') == digest(req.cube_ids) and all(
                        (info := _hint(db, cube, hashes[cube], SPECTRAL)) and not info['reason']
                        and info['batch_id'] == prior['batch_id'] and info['label_id'] == r['label_id']
                        and info['directory'] == r['directory'] and info['root'] == result['root']
                        for r in rows for cube in r['cube_ids']):
                    return _public_receipt(prior)
        db.execute('INSERT INTO folder_batch VALUES (?,?,?,?,?,?,?,?,NULL)',
                   (batch,req.project_id,key,result['root'],result['depth'],req.mode,now(),'{}'))
        planned = {}
        added = authorized = 0
        for row in rows:
            label = resolve_label(db, req.project_id, row, planned)
            for cube in row['cube_ids']:
                inserted = db.execute("""INSERT OR IGNORE INTO sample_label
                    (project_id,cube_id,label_id,source,created_at) VALUES (?,?,?,'folder',?)""",
                    (req.project_id,cube,label,now())).rowcount
                added += inserted
                authorized += int(row['same_class'])
                db.execute("""INSERT INTO folder_item
                    (batch_id,cube_id,label_id,directory,header,source_hash,same_class,inserted)
                    VALUES (?,?,?,?,?,?,?,?)""", (batch,cube,label,row['directory'],index[cube]['header_path'],
                                                  hashes[cube],row['same_class'],inserted))
        try:
            if any(stamp(p) != s for p,s in stamps.items()):
                raise stale()
        except OSError as exc:
            raise stale() from exc
        receipt = dict(batch_id=batch, created_labels=len(planned), created_samples=added,
                       skipped=result['matched']-added, authorized=authorized)
        if req.mode == SPECTRAL:
            receipt['spectral_scope'] = digest(req.cube_ids)
        db.execute('UPDATE folder_batch SET receipt=? WHERE id=?', (json.dumps(receipt),batch))
        return _public_receipt(receipt)


def undo(store, req):
    with store.lock, connect_database(store.database) as db:
        db.execute('BEGIN IMMEDIATE')
        store.require_project(db, req.project_id)
        batch = db.execute('SELECT undone,mode FROM folder_batch WHERE id=? AND project_id=?',
                           (req.batch_id,req.project_id)).fetchone()
        if not batch:
            raise stale()
        if batch[0]:
            return json.loads(batch[0])
        if batch[1] == 'expected':
            receipt = dict(removed=db.execute('SELECT count(*) FROM folder_expectation WHERE batch_id=?',
                                             (req.batch_id,)).fetchone()[0], skipped=[])
            db.execute('UPDATE folder_batch SET undone=? WHERE id=?', (json.dumps(receipt),req.batch_id))
            return receipt
        removed, skipped = 0, []
        # live is invalidated on association writes, independently of undo.
        # Keep the creator's evidence while any batch still needs the same link.
        items = db.execute('SELECT cube_id,label_id,live FROM folder_item WHERE batch_id=?',
                           (req.batch_id,)).fetchall()
        for cube, label, live in items:
            owned, shared = db.execute("""
                SELECT max(i.inserted), max(b.undone IS NULL AND i.batch_id<>?)
                FROM folder_item i JOIN folder_batch b ON b.id=i.batch_id
                WHERE b.project_id=? AND i.cube_id=? AND i.label_id=? AND i.live=1 AND b.mode<>'expected'
                """, (req.batch_id, req.project_id, cube, label)).fetchone()
            if not live:
                reason = '已修改、移除或合并'
            elif not owned:
                reason = '原有关联'
            elif shared:
                reason = '其他批次仍在使用，撤销最后一批时再核对移除'
            elif db.execute("""DELETE FROM sample_label WHERE project_id=? AND cube_id=? AND label_id=?
                    AND source='folder'""", (req.project_id,cube,label)).rowcount:
                removed += 1
                continue
            else:
                reason = '关联已变化'
            skipped.append(dict(cube_id=cube,reason=reason))
        receipt = dict(removed=removed, skipped=skipped)
        db.execute('UPDATE folder_batch SET undone=? WHERE id=?', (json.dumps(receipt),req.batch_id))
        return receipt

def _hint(db, cube, baseline, mode):
    """Only the latest applied rule can authorize suggestions. Never revive an
    older authorization after undo, relink, deletion or label merge."""
    row = db.execute("""SELECT i.batch_id,i.label_id,i.directory,i.header,i.source_hash,i.same_class,
            i.live,b.undone,l.name,l.code,l.is_background,d.payload,b.mode,b.root,
            EXISTS(SELECT 1 FROM sample_label s WHERE s.cube_id=i.cube_id AND s.label_id=i.label_id),
            EXISTS(SELECT 1 FROM sample_label s WHERE s.cube_id=i.cube_id AND s.label_id<>i.label_id)
        FROM folder_item i JOIN folder_batch b ON b.id=i.batch_id
        JOIN dataset_registry d ON d.id=i.cube_id AND d.project_id=b.project_id
        LEFT JOIN label l ON l.id=i.label_id AND l.project_id=b.project_id AND l.deleted_at IS NULL
        WHERE i.cube_id=? AND NOT EXISTS (
            SELECT 1 FROM folder_expectation e JOIN folder_batch newer ON newer.id=e.batch_id
            WHERE e.cube_id=i.cube_id AND newer.rowid>b.rowid)
        ORDER BY i.rowid DESC LIMIT 1""", (str(cube),)).fetchone()
    if not row or row[7]:
        return None
    if row[12] != mode:
        if mode != 'prefill' or row[12] != 'image' or not any(
                kind(p) == '混合目录' for p in Path(row[3]).parent.parts):
            return None
    batch,label,directory,header,content,same,live,_,name,code,bg,payload,_,root,attached,other = row
    if not live or not name or bg or not attached:
        return None
    moved = header != json.loads(payload)['header_path'] or content != baseline
    reason = ('源文件或路径已变，请重新预览' if moved else '仅作目录提示，未确认同类' if not same
              else '图片有其他材料标签，请逐项判断' if other else '')
    return dict(batch_id=batch, label_id=label, name=name, code=code, directory=directory,
                root=root, source_hash=content, reason=reason)


def spectral_scope(db, project, batch, ids, library, *, purify=None, material=False, mapped=False):
    from . import references
    if material and library:
        references.material_library(library)
    sample_edges = bool(purify and purify['source'] == 'samples')
    if (sample_edges and not library) or (not material and bool(library) != (not purify or sample_edges)):
        references.fail('参考来源与轮廓方案不一致，请重新准备')
    algorithm = references.PURIFICATION if purify else references.ALGORITHM
    refinement = references.PURIFICATION if purify else 'sam'
    if library and (library['project'] != project or list(library['targets']) != ids
            or library['params']['algorithm'] != algorithm
            or 'external' in library or library.get('refinement') != refinement
            or not library.get('remaining_only') or 'measurement' not in library['axis']
            or 'indices' not in library['axis'] or not library['examples']
            or any(r['cube_id'] in library['targets'] for r in library['examples'])):
        references.fail('目录范围、轮廓方案或项目参考轮次不一致，请重新准备')
    if library:
        references.check_permissions(db, library, ids)
    if mapped:
        # The caller verifies every expectation, including unknowns. This
        # branch never accepts a legacy folder authorization or creates one.
        if batch is not None:
            raise stale()
        return
    row = db.execute("""SELECT receipt FROM folder_batch WHERE id=? AND project_id=?
        AND mode=? AND undone IS NULL""", (batch, project, SPECTRAL)).fetchone()
    if not row or json.loads(row[0]).get('spectral_scope') != digest(ids):
        raise DataError('FOLDER_STALE', '目录批次、图片范围或顺序与参考轮次不一致，请重新准备')
    if library:
        for cube in ids:
            spectral_hint(db, cube, batch, library['targets'][cube]['source'])


def spectral_hint(db, cube, batch, source):
    info = _hint(db, cube, source, SPECTRAL)
    if not info or info['reason'] or info['batch_id'] != batch:
        raise DataError('FOLDER_STALE', MAPPING_CHANGED)
    return info


def hint(db, cube, job):
    from . import schemes
    expected = job.get('folder_check')
    if expected and expected.get('material_version'):
        from .material_check import live
        return live(db, cube, job, expected)
    if not expected and job.get('mode') != SPECTRAL:
        from .mapping_store import expectation
        info = expectation(db, str(cube))
        if info:
            if info['status'] != 'mapped':
                return dict(batch_id=info['batch_id'], label_id=None, name='', directory=info['directory'],
                            reason=MAPPING_CHANGED if info['status']=='stale' else '无有效预期类别，请手动指定')
            return dict(batch_id=info['batch_id'], label_id=info['label_id'], name=info['name'],
                        code=info['label_code'], directory=info['directory'], root=info['root'],
                        source_hash=job['baseline'], reason='仅为预期类别，请人工核对')
    if job.get('scheme_input') and job['scheme']['class_source'] not in ('folder', 'folder_spectral'):
        # A previous directory link cannot override an explicit assignment step.
        return None
    if schemes.stale(db, cube, job):
        prior = expected or _hint(db, cube, job['baseline'], 'prefill')
        return dict(prior, reason=schemes.CHANGED, conflict=True) if prior else None
    if job.get('mode') == SPECTRAL and not expected:
        raise DataError('FOLDER_STALE', MAPPING_CHANGED)
    if expected is None:
        return _hint(db, cube, job['baseline'], 'prefill')
    live = _hint(db, cube, job['baseline'], SPECTRAL)
    return expected if live == expected else dict(expected, reason=MAPPING_CHANGED)


def check_foreground(db, cube, info, classes, label_map):
    """Test the same-class promise against final pixels, not edit history."""
    if not info or label_map is None:
        return info
    import numpy as np
    visible = {classes[int(i)]['code'] for i in np.unique(label_map) if i >= 0}
    if not visible:
        return info
    # Persisted documents identify classes by code, not by current palette order.
    allowed = {code for (code,) in db.execute("""
        SELECT l.code FROM label l JOIN dataset_registry d ON d.project_id=l.project_id
        WHERE d.id=? AND l.deleted_at IS NULL AND (l.id=? OR l.is_background=1)
        """, (str(cube), info['label_id']))}
    if not visible <= allowed:
        return dict(info, conflict=True, reason='图中已有与目录不同的前景类别，仅作提示，请逐项判断')
    return info


def evidence_key(expected, candidate):
    if expected.get('material_version'):
        return digest([expected, {key:candidate.get(key) for key in (
            'origin', 'candidate_ref', 'material', 'expected_reference', 'recommendation',
            'check_rows', 'original_rows', 'rows', 'pixel_count', 'spectral_excluded',
            'material_masks', 'proposed_rows',
            'purification', 'subject', 'edge_trim', 'overlap', 'risk', 'contour_quality',
            'clear_foreground', 'foreground', 'predicted_iou', 'stability_score')}])
    if candidate.get('purification'):
        return digest([expected, candidate['origin'], candidate['candidate_ref'], candidate['purification'],
                       candidate['rows'], candidate['pixel_count'], candidate.get('spectral_excluded'),
                       candidate['recommendation']])
    # Bind a cached spectral verdict to its exact effective SAM pixels.
    return digest([expected, candidate.get('expected_reference'), candidate['origin'], candidate['candidate_ref'], candidate['rows'],
                   candidate['pixel_count'], candidate['recommendation']])


def spectral_warning(candidate, expected):
    """Only the directory determines the class of a selected single subject."""
    from .references import ANGLE_TIE, MAX_SPREAD, MIN_SUPPORT
    evidence = candidate['recommendation']['reference']
    nearest, params = evidence['nearest'], evidence['params']
    warnings = []
    if not candidate.get('expected_reference'):
        warnings.append('目录类别缺少参考谱')
    if not nearest:
        warnings.append('没有可比较的区域中位谱')
    else:
        if len(nearest) > 1 and evidence.get('gap', 0) <= ANGLE_TIE:
            warnings.append('最近光谱类别并列')
        elif nearest[0]['label_id'] != expected['label_id']:
            warnings.append(f"最近光谱为 {nearest[0]['name']}，目录为 {expected['name']}")
        limit = params.get('max_angle')
        if limit is not None and nearest[0]['angle'] > limit:
            warnings.append(f"光谱角 {nearest[0]['angle']:.2f}° 超过 {limit:g}°")
        if evidence.get('spread', 0) > MAX_SPREAD:
            warnings.append('区域光谱较分散')
        if evidence.get('support_fraction', 1) < MIN_SUPPORT:
            warnings.append(f"像素支持率 {evidence['support_fraction']:.1%}")
        if not warnings and not evidence.get('passed'):
            warnings.append('光谱未通过独立校准')
    return '；'.join(warnings)


def spectral_reason(job, candidate):
    from .auto_model import batch_safe, matches_source
    from .references import ALGORITHM, MAX_SPREAD, MIN_SUPPORT, ANGLE_TIE
    expected = job['folder_check']
    rec = candidate['recommendation']
    evidence = rec.get('reference') or {}
    nearest, params = evidence.get('nearest', []), evidence.get('params', {})
    from .material_check import evidence_issue
    problem = job.get('reference_issue') or evidence_issue(job)
    if problem:
        return problem
    material = candidate.get('material')
    if expected.get('material_version'):
        from .material_check import VERSION, blocked
        if blocked(job):
            return (material or {}).get('review_reason') or '存在材质风险，请逐区核查'
        if (not material or expected['material_version'] != VERSION or material['version'] != VERSION
                or expected['mode'] != job.get('mode') or expected['batch_id'] != job.get('folder_batch')
                or candidate.get('spectral_key') != evidence_key(expected, candidate)):
            return '区域或核对依据已变化，请重新准备或手动指定'
        if material['status'] != 'verified':
            return material['reason']
        if (expected['policy'] != 'independent' or not expected['label_id']
                or not material.get('spatial') or material['spatial'].get('incomplete')
                or material['spatial'].get('primary') != material['detected_id']
                or material['expected_id'] != expected['label_id'] or material['detected_id'] != expected['label_id']
                or not material['prefill_allowed'] or not material['batch_allowed']
                or material['reference_id'] != job['request'].get('reference_id')
                or not material['reference_id'] or job.get('model')
                or params.get('algorithm') != ALGORITHM or not batch_safe(candidate)):
            return '缺少独立材质核验依据，请重新准备'
    if candidate.get('parent_ref') or not matches_source(job, candidate):
        return '区域或推荐来源已变化，请重新准备或手动指定'
    from . import schemes
    if not material and schemes.purification(job.get('scheme')):
        if (job.get('mode') != SPECTRAL or job.get('folder_batch') != expected['batch_id']
                or not candidate.get('purification') or job.get('model')
                or candidate.get('spectral_key') != evidence_key(expected, candidate)):
            return '提纯依据或轮廓已变化，请重新准备'
        if not batch_safe(candidate) or rec.get('label_id') != expected['label_id']:
            return rec.get('reason') or '请核对前景和轮廓'
        return ''
    if (job.get('mode') not in (SPECTRAL, 'expected') or job.get('folder_batch') != expected['batch_id']
            or not job['request'].get('reference_id') or job.get('model')
            or params.get('algorithm') != ALGORITHM
            or candidate.get('spectral_key') != evidence_key(expected, candidate)):
        return '缺少本轮 v5 光谱核验依据，请重新准备'
    if not candidate.get('expected_reference'):
        return '目录类别缺少可靠参考样本，请人工判断' + ('；' + rec['reason'] if not evidence.get('passed') else '')
    if job.get('single_object') and not material:
        warning = spectral_warning(candidate, expected)
        if warning:
            return warning
    if evidence.get('passed') is not True:
        return rec.get('reason') or '参考谱质量检查未通过'
    if nearest and nearest[0]['label_id'] != expected['label_id']:
        return '类别冲突，最近光谱类别与目录预期不同，请人工核查'
    valid = rec.get('valid_pixels', 0)
    if not (batch_safe(candidate) and rec['label_id'] == expected['label_id']
            and not params.get('reason') and len(nearest) >= 2
            and params.get('max_angle') is not None and nearest[0]['angle'] <= params['max_angle']
            and params.get('min_gap') is not None and evidence.get('gap', 0) > ANGLE_TIE
            and evidence['gap'] >= params['min_gap']
            and valid >= 4 and rec.get('valid_fraction', 0) >= .8
            and evidence.get('spread', 1) <= MAX_SPREAD
            and evidence.get('support_fraction', 0) >= MIN_SUPPORT):
        return rec['reason'] if candidate.get('risk') != 'normal' else '光谱或前景依据不足，请人工核查'
    return ''


def suggestion(job, candidate, info, occupied):
    plan = job.get('scheme')
    if plan and plan['class_source'] in ('folder', 'folder_spectral'):
        from .schemes import capability
        return capability(plan, 3).run(decision=lambda: _suggestion(job, candidate, info, occupied))
    return _suggestion(job, candidate, info, occupied)


def _suggestion(job, candidate, info, occupied):
    expected = job.get('folder_check')
    if candidate['status'] != 'pending':
        return None
    if expected and info != expected:
        return dict(expected, reason=(info or {}).get('reason') or MAPPING_CHANGED,
                    conflict=bool(info and info.get('conflict')))
    if not info:
        return None
    single = job.get('single_object', False)
    directory_check = single and expected is not None
    if expected and candidate.get('material', {}).get('status') in ('unverified', 'conflict'):
        return dict(info, reason=spectral_reason(job, candidate),
                    conflict=candidate['material']['status']=='conflict')
    if single and job['statistics'].get('subject_missing'):
        return dict(info, reason='没有找到完整的主体轮廓，请检查候选或手动选区', conflict=False)
    if single and (len(job['candidates']) != 1 or job.get('covered_count')):
        return dict(info, reason='未能确定唯一前景，已保留候选供核查', conflict=False)
    from .auto_model import matches_source
    from .contours import bound_key
    rec = candidate['recommendation']
    reason = info['reason']
    conflict = bool(info.get('conflict') or (rec.get('label_id') and rec['label_id'] != info['label_id']))
    if expected:
        reason = spectral_reason(job, candidate)
        if reason:
            return dict(info, reason=reason, conflict=(candidate.get('material', {}).get('status') == 'conflict'
                        or conflict and bool(candidate.get('expected_reference'))))
        if single and job['statistics'].get('subject'):
            if candidate.get('subject') != job['statistics']['subject']:
                return dict(info, reason='主体轮廓已变化，请重新准备', conflict=False)
            conflict = bool(info.get('conflict'))
    if not reason:
        if job['request'].get('reference_id') and (not matches_source(job,candidate)
                or (not rec.get('label_id') and not directory_check)):
            reason = '项目参考谱需重新核对，请逐项判断'
        elif conflict:
            reason = '目录与模型类别冲突，请逐项判断'
        elif (job.get('needs_refresh') or not bound_key(job) or candidate.get('parent_ref')
                or candidate.get('foreground') != 'no_warning' or candidate.get('contour_quality') != 'pass'
                or not candidate.get('clear_foreground') or candidate.get('overlap')
                or candidate.get('pixel_count',0) < 4 or job['statistics']['at_limit']
                or candidate.get('origin',{}).get('invalidated')
                or (not directory_check and candidate.get('risk') not in ('unknown','normal'))
                or job.get('model') and (candidate['risk'] != 'normal' or not matches_source(job,candidate))):
            reason = '前景或推荐依据不足，请人工判断'
    if not reason and occupied is not None:
        if any(occupied[y,x:x+n].any() for y,x,n in candidate.get('check_rows', candidate['rows'])):
            reason = '已有人工标注或不确定像素覆盖，请刷新或手动核对'
    if reason:
        return dict(info, reason=reason, conflict=conflict)
    if single:
        info = dict(info, single_object=True)
    token = digest([info, job['job_ref'], job['cache_key'], job.get('configuration_id'),
                    candidate['candidate_ref'], candidate['rows'], candidate.get('origin'), rec])
    return dict(info, token=token, conflict=False)
