"""Session-owned scope, signed preview and expected-only folder batches."""
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import hmac
import json
from pathlib import Path
import re
from uuid import uuid4
from threading import RLock
from time import monotonic

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.storage.guard import for_database
from . import folders, mapping_tables
from .folders import digest, stamp, stale
from .labels import LABEL_COLORS, LabelStore, now
from .mapping import Item, MappingPlan, compile_rows, recommend


# UI and dialogue have different LabelStore instances. Serialize publication
# and consumption of the one live plan across both entry points.
preview_lock = RLock()
_latest_preview = OrderedDict()


@dataclass(frozen=True)
class _Preview:
    token: str
    basis: str
    custom: bool
    review: bool
    plan: dict
    expires: float
    selection: str | None


def current_preview(database, project, session, intake):
    with preview_lock:
        item = _latest_preview.get((str(database), project, session, intake))
        return item if item and item.expires > monotonic() else None


def discard_previews(database, session):
    with preview_lock:
        for key in list(_latest_preview):
            if key[0] == str(database) and key[2] == session:
                del _latest_preview[key]


def _safe(path):
    return (path.is_absolute() and path.is_file() and path.resolve(strict=True) == path
            and not any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)))


def _sources(payload, root):
    paths = [Path(payload[k]) for k in ('header_path', 'data_path')]
    if not paths[0].is_relative_to(root) or not all(_safe(p) for p in paths):
        raise stale()
    return digest([(str(p), stamp(p)) for p in paths])


def _state(db, project, session, intake):
    LabelStore.require_project(db, project)
    row = db.execute("""SELECT d.document_json FROM dataset_intake d
        JOIN agent_session s ON s.id=d.session_id
        JOIN agent_session_scope a ON a.session_id=s.id AND a.scope_kind='global'
        LEFT JOIN agent_session_archive x ON x.session_id=s.id
        WHERE s.id=? AND s.project_id=? AND x.session_id IS NULL""", (session, project)).fetchone()
    state = json.loads(row[0]) if row else {}
    if (state.get('id') != intake or state.get('stage') != 'imported'
            or state.get('mode') != 'unlabeled' or not state.get('imported_ids')):
        raise stale()
    return state


class Scope:
    def __init__(self, db, store, project, session, intake, check=lambda: None):
        self.state = _state(db, project, session, intake)
        self.check, self.project, self.intake = check, project, intake
        ids = self.state['imported_ids']
        self.index = {cube:json.loads(raw) for cube,raw in db.execute(
            """SELECT id,payload FROM dataset_registry WHERE project_id=?
            AND id IN (SELECT value FROM json_each(?))""", (project,json.dumps(ids)))}
        if len(self.index) != len(ids):
            raise stale()
        # A selected file does not grant permission to inspect siblings.
        roots = {store._import_root(p) for p in self.state['images'] if Path(p).is_dir()}
        files = {Path(p) for p in self.state['images'] if Path(p).is_file()}
        self.items, self.roots, self.tables, self.stamps = [], {}, {}, {}
        sources = for_database(store.database).sources
        directories = set()
        for cube in ids:
            check()
            payload = self.index[cube]
            header = Path(payload['header_path'])
            root = next((p for p in reversed(header.parents) if p in roots), None)
            if root:
                directories.add(root)
                directories.update(p for p in header.parents if p.is_relative_to(root))
            elif header in files or Path(payload['data_path']) in files:
                root = store._import_root(str(header.parent))
            else:
                raise stale()
            self.roots[cube] = root
            self.stamps[cube] = _sources(payload, root)
            parts = header.parent.relative_to(root).parts or (root.name,)
            group, directory = folders.directory_identity(project, header, sources)
            self.items.append(Item(cube,directory,parts,header.stem,group,'F'+digest(cube)[:16]))
        self.scope_hash = digest([project, intake, [
            (i.cube,i.group,i.parts,self.stamps[i.cube]) for i in self.items]])
        for directory in sorted(directories, key=lambda p:(len(p.parts),str(p))):
            check()
            for n,path in enumerate(directory.iterdir()):
                if n % 256 == 0:
                    check()
                if (path.name.startswith(('~$', '.', '~')) or path.suffix.lower() not in ('.xlsx','.csv')
                        or not _safe(path)):
                    continue
                self.tables[digest(str(path))[:24]] = path
                if len(self.tables) >= 128:
                    break
            if len(self.tables) >= 128:
                break
        self.tables = dict(sorted(self.tables.items(), key=lambda pair:(
            len(pair[1].parts), not re.search(r'映射|对应|mapping|lookup|class|类别|标签',pair[1].stem,re.I),
            str(pair[1]))))
        self.labels = folders.catalog(db, project)
        self.associations = db.execute("""SELECT cube_id,label_id,source,created_at FROM sample_label
            WHERE project_id=? AND cube_id IN (SELECT value FROM json_each(?))
            ORDER BY cube_id,label_id""",(project,json.dumps(ids))).fetchall()
        self.last_batch = db.execute("""SELECT id,undone FROM folder_batch WHERE project_id=?
            ORDER BY rowid DESC LIMIT 1""",(project,)).fetchone()
        self.prior, self.protected, self.saved = {}, {}, {}
        for cube, batch, undone, detail, live in db.execute("""SELECT e.cube_id,e.batch_id,b.undone,e.detail,i.live
                FROM folder_expectation e JOIN folder_batch b ON b.id=e.batch_id
                LEFT JOIN folder_item i ON i.batch_id=e.batch_id AND i.cube_id=e.cube_id
                WHERE b.project_id=? AND e.cube_id IN (SELECT value FROM json_each(?))
                AND e.rowid=(SELECT max(rowid) FROM folder_expectation WHERE cube_id=e.cube_id)""",
                (project,json.dumps(ids))):
            self.prior[cube] = [batch, undone]
            if not undone:
                record = json.loads(detail)
                self.saved[cube] = record, live
                if record['manual']:
                    self.protected[cube] = record
        self.latest = db.execute("""SELECT b.id,b.undone,b.receipt,m.config FROM folder_batch b
            JOIN folder_mapping m ON m.batch_id=b.id WHERE m.intake_id=? AND b.project_id=?
            ORDER BY b.rowid DESC LIMIT 1""", (intake,project)).fetchone()
        self.cache = {}

    def current(self, config):
        active = {v['id']:(v['name'],v['code']) for v in self.labels if not v['deleted'] and not v['is_background']}
        for cube,(row,live) in self.saved.items():
            if self.stamps[cube] != row['source_stamp']:
                return False
            if row['status']=='mapped' and (not live or active.get(row['label_id']) != (row['name'],row['label_code'])):
                return False
        if not config['source']:
            return True
        path = self.tables.get(config['plan']['table'])
        return bool(path and str(path)==config['source'] and mapping_tables.read_bytes(path)[1]==config['fingerprint'])

    def table(self, ref, sheet=''):
        if not ref:
            return None
        if ref not in self.tables or not _safe(self.tables[ref]):
            raise stale()
        key = (ref, sheet)
        if key not in self.cache:
            if len(self.cache) >= 2:
                self.cache.clear()
            table = mapping_tables.read(self.tables[ref], sheet, self.check)
            self.cache[key] = self.cache[ref,table.sheet] = table
        return self.cache[key]

    def suggest(self, ref=None, sheet='', goal=''):
        if ref and ref not in self.tables:
            raise stale()
        if ref == '' or goal == 'directory' or not self.tables:
            return MappingPlan()
        selected, score = None, -1
        for key in ([ref] if ref else list(self.tables)[:5]):
            try:
                table = self.table(key, sheet)
                for name in ([sheet] if sheet else table.sheets[:5]):
                    try:
                        plan, hits = recommend(self.items, key, self.table(key,name), goal, self.check)
                    except DataError:
                        continue
                    if hits > score:
                        selected, score = plan, hits
                    if hits == len(self.items):
                        return selected
            except DataError:
                continue
        if not selected:
            raise mapping_tables.invalid()
        return selected

    def basis(self, plan):
        table = self.table(plan.table, plan.sheet)
        fields = table.columns(plan.header,plan.height) if table else []
        return digest([self.scope_hash, plan.model_dump(include={
            'version','table','sheet','header','height','key','target','rule','normalize'}),
            fields, table.version if table else ''])

    def run(self, plan):
        table = self.table(plan.table, plan.sheet)
        basis = self.basis(plan)
        changed = bool(plan.basis and plan.basis != basis)
        valid = [o for o in plan.overrides if not changed and o.basis == basis]
        detached = len(plan.overrides) - len(valid)
        plan = plan.model_copy(update=dict(basis=basis, overrides=valid, **(
            dict(merge=[], keep=[], unresolved='review') if changed or detached else {})))
        rows, stats, fields = compile_rows(self.items, plan, table, self.labels, self.protected,
                                         self.check, basis=basis)
        if plan.keep:
            kept = {folders.norm(name) for name in plan.keep}
            if any(row['manual'] and row['name'] and folders.norm(row['name']) not in kept for row in rows):
                raise DataError('MAPPING_REVIEW','类别限制与人工指定的类别冲突。请先核对人工改类，或恢复全部类别。')
        stats['detached'] = detached
        stats['basis_changed'] = changed
        for row in rows:
            previous = self.saved.get(row['cube'])
            if not previous:
                continue
            old = previous[0]
            displaced = old['manual'] and (old.get('basis') != basis or not row['manual'])
            if displaced or (old['name'],old['status'],old['handling']) != (row['name'],row['status'],row['handling']):
                row['previous'] = old['name'] or old['status']
                row['corrected'] = old['manual'] or old['handling']=='skip'
        stats['changes'] = sum('previous' in r for r in rows)
        stats['affected'] = stats['changes'] + sum(r['cube'] not in self.saved for r in rows)
        stats['corrections'] = sum(bool(r.get('corrected')) for r in rows)
        config = dict(version=1, intake=self.intake, scope=self.scope_hash, plan=plan.model_dump(), fields=fields,
                      source=str(self.tables[plan.table]) if table else '', fingerprint=table.version if table else '',
                      proposal=self.state.get('mapping_revision'), origin=self.state.get('mapping_origin','local') if
                      self.state.get('mapping_plan') == plan.model_dump() else 'local')
        identity = digest([config,self.labels,self.prior,self.last_batch,self.associations,self.index,self.stamps,
                           self.saved,rows])
        return config,rows,stats,identity


def _detail(rows, page, status, by_file):
    groups = {}
    for row in rows:
        if status and status != row['status'] and not (status == 'duplicate' and row['match_count']>1
                or status=='changed' and 'previous' in row or status=='corrected' and row.get('corrected')):
            continue
        key = row['ref'] if by_file else row['group']
        if key not in groups:
            groups[key] = {**row, 'count':0, 'records':[
                dict(row=v['row'],value=v['value'][:100]) for v in row['records']]}
        groups[key]['count'] += 1
    return list(groups.values())[page*20:page*20+20], len(groups)


def _commit(db, scope, batch, request_hash, config, rows, stats):
    project = scope.project
    roots = sorted(set(map(str,scope.roots.values())))
    db.execute('INSERT INTO folder_batch VALUES (?,?,?,?,?,?,?,?,NULL)',
               (batch,project,request_hash,roots[0],1,'expected',now(),'{}'))
    db.execute('INSERT INTO folder_mapping VALUES (?,?,?)', (batch,scope.intake,json.dumps(config,ensure_ascii=False)))
    planned, codes = {}, {}
    used = {folders.norm(v[k]) for v in scope.labels for k in ('code','name')}
    used.update(folders.norm(r['name']) for r in rows)
    serial = 0
    for row in rows:
        cube = row['cube']
        header = scope.index[cube]['header_path']
        row.update(header=header, root=str(scope.roots[cube]), source_stamp=scope.stamps[cube])
        if row['status'] == 'mapped':
            name = row['name']
            if name not in codes:
                serial += 1
                while folders.norm(f'L{serial:03d}') in used:
                    serial += 1
                codes[name] = f'L{serial:03d}'
            label = folders.resolve_label(db, project, dict(label_id=row['label_id'],name=name,
                code=codes[name],color_hex=LABEL_COLORS[len(planned)%len(LABEL_COLORS)]), planned)
            row['label_id'] = label
            row['label_code'] = db.execute('SELECT code FROM label WHERE id=?',(label,)).fetchone()[0]
            # No sample_label, prefill authorization, or region. Missing rows
            # remain explicit members in folder_expectation without a fake ID.
            db.execute("""INSERT INTO folder_item
                (batch_id,cube_id,label_id,directory,header,source_hash,same_class,inserted)
                VALUES (?,?,?,?,?,?,0,0)""",(batch,cube,label,row['directory'],header,scope.stamps[cube]))
        db.execute('INSERT INTO folder_expectation VALUES (?,?,?)',(batch,cube,json.dumps(row,ensure_ascii=False)))
    for cube, payload in scope.index.items():
        if _sources(payload,scope.roots[cube]) != scope.stamps[cube]:
            raise stale()
    if config['source']:
        path = Path(config['source'])
        if not _safe(path) or mapping_tables.read_bytes(path)[1] != config['fingerprint']:
            raise stale()
    receipt = dict(batch_id=batch,created_labels=len(planned),created_samples=0,authorized=0,
                   expected=stats['matched'],skipped=stats['pending'],total=stats['total'])
    db.execute('UPDATE folder_batch SET receipt=? WHERE id=?',(json.dumps(receipt),batch))
    return receipt


def _install_preview(cache, slot, preview):
    cache[slot] = preview
    cache.move_to_end(slot)
    if len(cache) > 256:
        cache.popitem(last=False)


@contextmanager
def publish_plan(staged):
    """Build the replacement before commit, including any eviction. No live mutation on failure."""
    global _latest_preview
    with preview_lock:
        replacement = _latest_preview.copy()
        (slot, previous, candidate, _), = staged
        if current_preview(*slot) is not previous:
            raise stale()
        _install_preview(replacement, slot, candidate)
        yield
        _latest_preview = replacement


def request_mapping(store, request, *, guard=None, check=lambda: None, renew=False, staged=None):
    try:
        with preview_lock:
            return _request(store, request, guard, check, renew, staged)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        raise DataError('MAPPING_INVALID','来源不可用或规则无效，请刷新或调整分类方式') from error


def _request(store, request, guard, check, renew, staged):
    project, session, intake = request.project_id, request.session_id, request.intake_id
    applying = request.action == 'apply'
    slot = (str(store.database), project, session, intake)
    with store.lock, connect_database(store.database,timeout=10) as db:
        db.execute('BEGIN IMMEDIATE' if applying else 'BEGIN')
        previous = current_preview(*slot)
        if applying:
            _state(db,project,session,intake)
            token = request.preview_token
            if not re.fullmatch(r'[a-f0-9]{32}\.[a-f0-9]{64}', token):
                raise stale()
            batch = token.split('.')[0]
            key = digest(request.model_dump())
            prior = db.execute('SELECT request_hash,receipt,undone FROM folder_batch WHERE id=? AND project_id=?',
                               (batch,project)).fetchone()
            if prior:
                if prior[0]!=key or prior[2]:
                    raise stale()
                return json.loads(prior[1])
            if not previous or previous.token != token:
                raise stale()
        elif request.preview_token and (not previous or previous.token != request.preview_token):
            raise stale()
        scope = Scope(db,store,project,session,intake,check)
        latest = scope.latest
        active = bool(latest and not latest[1] and all(
            scope.prior.get(i.cube)==[latest[0],None] for i in scope.items))
        config = json.loads(latest[3]) if latest else {}
        recent = active and scope.state.get('mapping_revision') == config.get('proposal')
        sources = [dict(ref=k,name=p.name) for k,p in scope.tables.items()]
        if request.action == 'discover':
            changed = recent and not scope.current(config)
            return dict(tables=sources, suggested=bool(previous or scope.state.get('mapping_plan')),
                        receipt=json.loads(latest[2]) if recent and not changed and not previous else None, active=active, changed=changed)
        selection = guard(db, scope.state) if guard else None
        if applying and selection != previous.selection:
            raise stale()
        if request.action == 'suggest':
            plan = scope.suggest(request.table, request.sheet)
        elif request.plan is not None:
            plan = MappingPlan.model_validate(request.plan)
        elif previous:
            plan = MappingPlan.model_validate(previous.plan)
        elif recent:
            plan = MappingPlan.model_validate(config['plan'])
        elif scope.state.get('mapping_plan') and not (latest and latest[1] and
                scope.state.get('mapping_revision') == config.get('proposal')):
            plan = MappingPlan.model_validate(scope.state['mapping_plan'])
        else:
            plan = scope.suggest()
        config,rows,stats,identity = scope.run(plan)
        identity = digest([identity, session, selection])
        check()
        if applying:
            if (previous.expires <= monotonic() or not request.plan or plan.model_dump() != config['plan']
                    or not hmac.compare_digest(token, folders.signature(batch,identity))):
                raise stale()
            if (stats['corrections'] or previous.review) and not request.confirm_changes:
                raise DataError('MAPPING_REVIEW','请先确认对已有人工设置的更改')
            if guard and guard(db,scope.state)!=previous.selection:
                raise stale()
            if current_preview(*slot) is not previous:
                raise stale()
            if not stats['matched'] and plan.unresolved!='skip' and not stats['counts'].get('excluded'):
                raise DataError('MAPPING_REVIEW','没有匹配的标签，请调整分类方式。')
            receipt = _commit(db,scope,batch,key,config,rows,stats)
            _latest_preview.pop(slot, None)
            return receipt
        plan = MappingPlan.model_validate(config['plan'])
        table = scope.table(plan.table,plan.sheet)
        by_file = plan.rule.source=='file' or any(o.ref.startswith('F') for o in plan.overrides)
        by_file |= len({(r['group'],r['name'],r['status'],r.get('previous')) for r in rows})>stats['directories']
        detail, total = _detail(rows,request.page,request.status,by_file)
        counts = Counter(r['name'] for r in rows if r['name'])
        reused = {r['name'] for r in rows if r['label_id']}
        stats['review_required'] = bool(stats['detached'] or stats['basis_changed']
            or scope.state.get('mapping_review') and not recent
            or previous and any(v not in config['plan']['overrides'] for v in previous.plan['overrides'])
            or previous and (previous.review or previous.custom and previous.basis != plan.basis))
        same = not renew and previous and hmac.compare_digest(previous.token, folders.signature(previous.token.split('.')[0],identity))
        token = previous.token if same else folders.signature(uuid4().hex,identity)
        custom = bool(plan.overrides or plan.keep or plan.merge or plan.unresolved=='skip')
        candidate = _Preview(token, plan.basis, custom, stats['review_required'], config['plan'],
                             previous.expires if same else monotonic()+1800, selection)
        result = dict(plan=config['plan'], stats=stats, tables=sources, origin=config['origin'],
                    inspection=table.inspect(plan.header,plan.height) if table else None,
                    categories=[dict(name=n,count=v,reuse=n in reused) for n,v in counts.most_common()],
                    rows=detail, row_count=total, by_file=by_file, active=active,
                    preview_token=token)
        check()
        if staged is not None:
            staged.append((slot, previous, candidate, identity))
        else:
            _install_preview(_latest_preview, slot, candidate)
        return result


def _saved_expectation(db, cube, job, batch, label):
    """Recover only the original saved job's own expectation, never a new assignment."""
    if not job or job.get('expectation_kept') or job.get('mode') != 'expected' or job.get('saved_revision') is None:
        return False
    check = job.get('folder_check') or {}
    if (check.get('batch_id') != batch or check.get('label_id') != label
            or job.get('image_label_id') != label or job.get('restore_ref') != job.get('job_ref')
            or (job.get('restore_binding') or {}).get('folder_check') != check):
        return False
    # Older saves inserted a manual sample and the ownership trigger also
    # retired the expected-only row. Require the exact post-save association.
    from .image_class import samples
    links = samples(db, cube)
    return (len(links) == 1 and links[0][:2] == [label, 'manual'] and links == job.get('sample_binding')
            and db.execute("""SELECT 1 FROM annotation_confirmation_state c
                JOIN folder_item i ON i.cube_id=c.cube_id
                WHERE c.cube_id=? AND c.draft_revision=? AND i.batch_id=? AND i.label_id=?
                    AND i.inserted=0 AND i.same_class=0""",
                (cube, job['saved_revision'], batch, label)).fetchone() is not None)


def expectation(db, cube, checked=None, *, saved_job=None):
    """Read the newest expected value, including unresolved and stale states.

    'checked' may be shared within one read transaction to hash each table once.
    A tombstone never restores an earlier assignment. No result grants prefill.
    """
    project = projects.current(db)
    row = db.execute("""SELECT e.detail,m.config,b.undone,b.id,d.payload,i.live,l.name,l.code
        FROM folder_expectation e JOIN folder_mapping m ON m.batch_id=e.batch_id
        JOIN folder_batch b ON b.id=e.batch_id JOIN dataset_registry d ON d.id=e.cube_id AND d.project_id=b.project_id
        LEFT JOIN folder_item i ON i.batch_id=b.id AND i.cube_id=e.cube_id
        LEFT JOIN label l ON l.id=i.label_id AND l.project_id=b.project_id AND l.deleted_at IS NULL AND l.is_background=0
        WHERE e.cube_id=? AND b.project_id=? ORDER BY e.rowid DESC LIMIT 1""",(str(cube),project)).fetchone()
    if not row or row[2]:
        return None
    cache = checked if checked is not None else {}
    config_key = ('mapping_config', row[3])
    if config_key not in cache:
        cache[config_key] = json.loads(row[1])
    detail, config = json.loads(row[0]),cache[config_key]
    result = dict(detail,batch_id=row[3],mapping=config)
    try:
        if detail['status']=='mapped' and (
                (row[6],row[7])!=(detail['name'],detail['label_code'])
                or not row[5] and not _saved_expectation(db,cube,saved_job,row[3],detail['label_id'])):
            raise stale()
        root = Path(detail['root'])
        store = LabelStore(db.execute('PRAGMA database_list').fetchone()[2])
        if store._import_root(str(root))!=root or _sources(json.loads(row[4]),root)!=detail['source_stamp']:
            raise stale()
        if config['source']:
            path = Path(config['source'])
            if path not in cache:
                store._import_root(str(path.parent))
                cache[path] = mapping_tables.read_bytes(path)[1] if _safe(path) else None
            if cache[path]!=config['fingerprint']:
                raise stale()
    except (DataError,OSError,RuntimeError,ValueError,KeyError):
        return dict(result,status='stale',label_id=None,name='')
    return result
