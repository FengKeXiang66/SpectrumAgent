"""Project-scoped folder plans. Only sample metadata is written at apply time."""
from collections import defaultdict, OrderedDict
from threading import Lock
from time import monotonic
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
_live_tickets = {}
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


def kind(value, *, label_names=()):
    value = norm(value)
    if re.search(r'混合|混装|混放|多类|多种|mixed|mixture|^mix$|[+、&]', value):
        return '混合目录'
    if re.fullmatch(r'(train(ing)?|test(ing)?|val(idation)?|训练|测试|验证)(集|数据|[ _-]?set)?', value):
        return '数据用途'
    if re.match(r'^(批次|批号|batch|lot)', value):
        return '批次'
    if re.fullmatch(r'(19|20)\d\d([-_.年]?\d{1,2}[-_.月]?\d{1,2}日?)?', value):
        return '日期'
    # A named project class takes precedence over the bare sample-number heuristic.
    # Do not infer a class from a numeric code alone or coerce "01" to "1".
    if (re.match(r'^(实物|编号|样本号|样品号|sample[_ -]?\d|id[_ -]?\d|样品\d|扫描\d)', value)
            or (value.isdecimal() and value not in label_names)):
        return '实物编号'
    if re.match(r'^(背景|参考板|黑板|白板|background|bg$|dark$|white$)', value):
        return '背景或参考板'
    return ''


def foreground_names(labels):
    return {norm(label['name']) for label in labels if not label['deleted'] and not label['is_background']}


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
        batches = [dict(_public_receipt(json.loads(receipt)), created_at=t, root=root, undone=bool(done), mode=mode)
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
    label_names = foreground_names(labels)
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
        markers = [kind(p, label_names=label_names) for p in segments]
        part_kind = markers[depth-1] if len(markers) >= depth else ''
        blocked = any(m in ('混合目录','背景或参考板') for m in [*markers, *map(kind, prefix)])
        reason = problem = ''
        matches = lookup.get(norm(name), {})
        label = None
        if not members:
            reason = '无匹配的已登记图片'
        elif rule and rule.exclude:
            reason = '已排除'
        elif blocked:
            reason = '目录类别不明确或属于背景，请跳过并单独指定目标图片类别'
        elif rule and rule.label_id:
            label = active.get(rule.label_id)
            if not label or label['is_background']:
                raise stale()
        elif not manual and (not name or part_kind):
            reason = part_kind or '层级不足'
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
            same = False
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


def quick_scope(db, project, status, directories=None, skipped=None):
    """Keep ambiguous paths out of the preview without losing eligible siblings."""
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
    for cube, path in list(parents.items()):
        reason = next((marker for part in path.parts
                       if (marker := kind(part)) in ('混合目录', '背景或参考板')), None)
        if reason:
            if skipped is not None:
                skipped[cube] = reason
            del parents[cube]
            del index[cube]
    ids = set(parents)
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
    label_names = foreground_names(labels)
    rules = []
    for path in sorted(paths):
        if kind(path.name, label_names=label_names) or len(path.name) > 128:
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
    with store.lock, connect_database(store.database) as db:
        db.execute('BEGIN')
        result, identity, *_ = scan(store, db, req)
        token = signature(uuid4().hex, identity)
        scope = (str(store.database),identity['项目或所选图片'])
        plan = digest(identity)
        with _preview_lock:
            issued = monotonic()
            for ref,(slot,previous,expires) in list(_live_tickets.items()):
                if expires<=issued or slot==scope and previous!=plan:
                    del _live_tickets[ref]
            _live_tickets[token] = (scope,plan,issued+1800)
            _previews[token] = identity
            if len(_previews) > 128:
                _previews.popitem(last=False)
    return dict(result, preview_token=token)


def _commit_preview(db, store, token, identity):
    # The signed scan is already checked. A replacement or expiry during a
    # large import must roll back the entire transaction, including new labels.
    with _preview_lock:
        ticket = _live_tickets.get(token)
        scope = (str(store.database),identity['项目或所选图片'])
        if not ticket or ticket[:2]!=(scope,digest(identity)) or ticket[2]<=monotonic():
            raise stale()
        db.commit()
        del _live_tickets[token]


def _public_receipt(receipt):
    return {k: v for k, v in receipt.items() if k not in ('spectral_scope', 'spectral_replays')}


def _check_stamps(stamps):
    try:
        if any(stamp(path) != expected for path, expected in stamps.items()):
            raise stale()
    except OSError as exc:
        raise stale() from exc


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
    from .image_class import verify_association

    req = ImportTreeScope(**request.model_dump(exclude={'preview_token'}))
    batch = request.preview_token.split('.')[0]
    key = digest(request.model_dump())
    with store.lock, connect_database(store.database, timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        store.require_project(db, req.project_id)
        receipt = db.execute('SELECT request_hash,receipt,undone FROM folder_batch WHERE id=? AND project_id=?',
                             (batch, req.project_id)).fetchone()
        if not receipt and req.mode == SPECTRAL:
            # A freshly confirmed preview may have reused a live batch. Its
            # exact request must still replay after the preview secret rotates.
            path = f'$.spectral_replays."{batch}"'
            receipt = db.execute("""SELECT json_extract(receipt,?),receipt,undone FROM folder_batch
                WHERE project_id=? AND mode=? AND json_extract(receipt,?) IS NOT NULL""",
                (path, req.project_id, SPECTRAL, path)).fetchone()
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
            existing = db.execute("""SELECT b.receipt,b.depth,b.mode,b.undone FROM folder_item i
                JOIN folder_batch b ON b.id=i.batch_id WHERE i.cube_id=? AND b.project_id=?
                ORDER BY i.rowid DESC LIMIT 1""",
                (req.cube_ids[0], req.project_id)).fetchone()
            if existing and existing[1:] == (result['depth'], SPECTRAL, None):
                prior = json.loads(existing[0])
                if prior.get('spectral_scope') == digest(req.cube_ids) and all(
                        (info := _hint(db, cube, hashes[cube], SPECTRAL)) and not info['reason']
                        and info['batch_id'] == prior['batch_id'] and info['label_id'] == r['label_id']
                        and info['directory'] == r['directory'] and info['root'] == result['root']
                        for r in rows for cube in r['cube_ids']):
                    for row in rows:
                        for cube in row['cube_ids']:
                            verify_association(db, cube, row['label_id'])
                    _check_stamps(stamps)
                    prior.setdefault('spectral_replays', {})[batch] = key
                    db.execute("""UPDATE folder_batch SET receipt=?
                        WHERE id=? AND project_id=? AND undone IS NULL""",
                        (json.dumps(prior), prior['batch_id'], req.project_id))
                    _commit_preview(db,store,request.preview_token,identity)
                    return _public_receipt(prior)
        db.execute('INSERT INTO folder_batch VALUES (?,?,?,?,?,?,?,?,NULL)',
                   (batch,req.project_id,key,result['root'],result['depth'],req.mode,now(),'{}'))
        planned = {}
        added = authorized = 0
        for row in rows:
            label = resolve_label(db, req.project_id, row, planned)
            for cube in row['cube_ids']:
                verify_association(db, cube, label)
                inserted = db.execute("""INSERT OR IGNORE INTO sample_label
                    (project_id,cube_id,label_id,source,created_at) VALUES (?,?,?,'folder',?)""",
                    (req.project_id,cube,label,now())).rowcount
                added += inserted
                authorized += int(row['same_class'])
                db.execute("""INSERT INTO folder_item
                    (batch_id,cube_id,label_id,directory,header,source_hash,same_class,inserted)
                    VALUES (?,?,?,?,?,?,?,?)""", (batch,cube,label,row['directory'],index[cube]['header_path'],
                                                  hashes[cube],row['same_class'],inserted))
        _check_stamps(stamps)
        receipt = dict(batch_id=batch, created_labels=len(planned), created_samples=added,
                       skipped=result['matched']-added, authorized=authorized)
        if req.mode == SPECTRAL:
            receipt['spectral_scope'] = digest(req.cube_ids)
        db.execute('UPDATE folder_batch SET receipt=? WHERE id=?', (json.dumps(receipt),batch))
        _commit_preview(db,store,request.preview_token,identity)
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
            if db.execute('SELECT 1 FROM annotation_version WHERE cube_id=?', (cube,)).fetchone():
                reason = '已保存标注，保留图片类别'
            elif not live:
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
        return None
    batch,label,directory,header,content,same,live,_,name,code,bg,payload,_,root,attached,other = row
    if not live or not name or bg or not attached:
        return None
    moved = header != json.loads(payload)['header_path'] or content != baseline
    reason = ('源文件或路径已变，请重新预览' if moved else '仅作目录提示，未确认同类' if not same
              else '图片已有其他样品类别，请核对整图类别' if other else '')
    return dict(batch_id=batch, label_id=label, name=name, code=code, directory=directory,
                root=root, source_hash=content, reason=reason)


def spectral_scope(db, project, batch, ids, library, *, purify=None, mapped=False):
    from . import references
    sample_edges = bool(purify and purify['source'] == 'samples')
    if bool(library) != sample_edges:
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
    if expected and expected.get('binding_version'):
        from .class_binding import live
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
