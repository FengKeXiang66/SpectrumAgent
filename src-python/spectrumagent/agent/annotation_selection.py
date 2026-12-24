"""Session-owned image snapshots. Resolution conveys no operation permission."""
from collections import OrderedDict
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
import json
from threading import RLock
from uuid import uuid4

from spectrumagent import projects
from spectrumagent.annotation import overview
from spectrumagent.annotation.preparation import Preparation
from spectrumagent.annotation.folders import digest
from spectrumagent.data import DataError


@dataclass(frozen=True)
class Origin:
    project: str
    session: str
    kind: str
    source: str
    revision: str
    description: str


@dataclass(frozen=True)
class Selection:
    ref: str
    boot_id: str
    origin: Origin
    members: tuple[tuple[str, str], ...]  # ordered cube, live projection digest
    filters: tuple
    parent: str | None
    choice: str | None
    page: int
    page_size: int
    created: float
    expires: float

    @property
    def page_members(self):
        start = (self.page - 1) * self.page_size
        return self.members[start:start + self.page_size]


def invalid(reason='范围已过期、被清理或不属于当前会话，请重新查询'):
    return DataError('SESSION_REFERENCE_INVALID', reason)


class SelectionStore:
    """Per SessionService, including in open-access mode. No persisted capability."""
    TTL = 1800
    MAX_MEMBERS = 25000
    MAX_TOTAL = 100000

    def __init__(self, boot_id, clock):
        self.boot_id, self.clock = boot_id, clock
        self._lock = RLock()
        self._entries = OrderedDict()
        self._chosen = {}
        self._protected = {}

    def staged(self):
        """Immutable Selection values may be shared. Eviction and pins may not."""
        with self._lock:
            result = copy(self)
            result._lock = RLock()
            result._entries = self._entries.copy()
            result._chosen = self._chosen.copy()
            result._protected = {k: v.copy() for k, v in self._protected.items()}
            return result

    @contextmanager
    def publish_plan(self, root, actual):
        """Prepare a bounded cache image, swap only after the caller commits."""
        with self._lock:
            next_store = self.staged()
            next_store._entries.update({root.ref: root, actual.ref: actual})
            next_store.pin(actual)
            next_store.protect(root, 'plan')
            next_store._trim(actual)
            yield
            self._entries = next_store._entries
            self._chosen = next_store._chosen
            self._protected = next_store._protected

    def restore_scope(self, item):
        """Reattach a detached clarification to a staged store without renewing it."""
        with self._lock:
            if item.boot_id != self.boot_id or item.expires <= self.clock():
                raise invalid()
            self._entries[item.ref] = item
            self._trim(item)

    def _prune(self, now):
        for key, item in list(self._entries.items()):
            if item.expires <= now:
                del self._entries[key]

    def discard_session(self, sid):
        with self._lock:
            self._chosen.pop(sid,None)
            self._protected.pop(sid,None)
            for key, item in list(self._entries.items()):
                if item.origin.session == sid:
                    del self._entries[key]

    def invalidate(self, item):
        with self._lock:
            self._entries.pop(item.ref, None)

    def pin(self, item):
        """Browsing can evict pages but never renew or evict the operation range."""
        with self._lock:
            self.get(item.ref,item.origin.session,item.origin.project)
            if item.choice and item.members:
                self._chosen[item.origin.session] = item.ref

    def protect(self,item,purpose):
        """Retain the pending root and the chosen round only until their original expiry."""
        with self._lock:
            self.get(item.ref,item.origin.session,item.origin.project)
            self._protected.setdefault(item.origin.session,{})[purpose] = item.ref

    def _pinned(self,item):
        sid = item.origin.session
        return item.ref==self._chosen.get(sid) or item.ref in self._protected.get(sid,{}).values()

    def peek(self, ref, session, project):
        """Observation must not prune, pin or invalidate even an expired choice."""
        with self._lock:
            item = self._entries.get(ref)
            if (not item or item.expires <= self.clock() or item.boot_id != self.boot_id
                    or item.origin.project != project or item.origin.session != session):
                raise invalid()
            return item

    def get(self, ref, session, project):
        with self._lock:
            self._prune(self.clock())
            item = self._entries.get(ref)
            if (not item or item.boot_id != self.boot_id or item.origin.project != project
                    or item.origin.session != session):
                raise invalid()
            return item

    def freeze(self, origin, rows, *, filters, parent, choice, page, page_size):
        members = tuple((r['cube_id'], r['member_stamp']) for r in rows)
        if (page < 1 or not 1 <= page_size <= 10 or len(dict(members)) != len(members)
                or choice and not members):
            raise invalid('请核对页码及所选图片')
        if parent and (origin != parent.origin or not set(members).issubset(parent.members)):
            raise invalid('成员或来源与原范围不一致，请重新查询')
        if len(members) > self.MAX_MEMBERS:
            raise DataError('SELECTION_LIMIT', '匹配超过 25000 张，请缩小筛选范围')
        if (page - 1) * page_size >= max(1, len(members)):
            raise invalid('页码超出当前范围，请根据总页数选择')
        with self._lock:
            now = self.clock()
            self._prune(now)
            if parent and self.get(parent.ref, origin.session, origin.project) is not parent:
                raise invalid()
            item = Selection('sel-' + uuid4().hex, self.boot_id, origin, members, filters,
                             parent.ref if parent else None, choice, page, page_size,
                             now, parent.expires if parent else now + self.TTL)
            self._entries[item.ref] = item
            self._trim(item)
            return item

    def _trim(self, item):
        owned = [k for k, v in self._entries.items() if v.origin.session == item.origin.session
                 and not self._pinned(v)]
        for key in owned[:-16]:
            del self._entries[key]
        while len(self._entries) > 128 or sum(len(v.members) for v in self._entries.values()) > self.MAX_TOTAL:
            victim = next((k for k,v in self._entries.items() if not self._pinned(v)
                           and k != item.ref),None)
            if not victim:
                self._entries.pop(item.ref,None)
                raise invalid('范围缓存已满，请缩小选择范围')
            self._entries.pop(victim)


def _scope(db, session, kind, preparation_ref, fixed=None):
    """A frozen scope checks membership, never reruns the original search."""
    project = projects.current(db)
    row = db.execute("""SELECT a.scope_kind,a.dataset_version_ref,a.version_content_hash
        FROM agent_session_scope a JOIN agent_session s ON s.id=a.session_id
        LEFT JOIN agent_session_archive x ON x.session_id=s.id
        WHERE s.id=? AND s.project_id=? AND x.session_id IS NULL""", (session,project)).fetchone()
    if not row or row[0] not in ('global','dataset_version'):
        raise projects.denied()
    tasks, bindings = {}, {}
    if row[0] == 'dataset_version':
        if kind != 'session':
            raise DataError('SESSION_SCOPE_MISMATCH','绑定版本的会话只能查询当前会话成员')
        bindings = dict(db.execute("""SELECT cube_id,content_hash FROM agent_session_member
            WHERE session_id=? ORDER BY ordinal""", (session,)))
        ids = list(bindings)
        source, revision, description = row[1], row[2], '当前绑定版本'
    elif kind == 'intake':
        record = db.execute('SELECT document_json FROM dataset_intake WHERE session_id=?', (session,)).fetchone()
        intake = json.loads(record[0]) if record else {}
        if intake.get('stage') != 'imported' or not intake.get('imported_ids'):
            raise invalid('当前会话没有有效的已导入批次')
        ids = intake['imported_ids']
        source, revision, description = intake['id'], intake.get('mapping_revision',''), '当前会话导入批次'
    elif kind == 'preparation':
        record = db.execute("""SELECT ref,status,payload FROM annotation_preparation WHERE project_id=?
            AND (? IS NULL OR ref=?) ORDER BY rowid DESC LIMIT 1""",
            (project,preparation_ref,preparation_ref)).fetchone()
        if not record:
            raise invalid('准备任务不存在或不属于当前项目')
        tasks = {r['cube_id']: r['status'] for r in Preparation.decode(record[1], record[2])['items']}
        ids = list(tasks)
        source, revision = record[0], record[1] + sha256(record[2]).hexdigest()
        description = '准备任务 ' + source
    elif kind in ('session','project'):
        ids = fixed if fixed is not None else [r[0] for r in db.execute(
            'SELECT id FROM dataset_registry WHERE project_id=? ORDER BY rowid', (project,))]
        source, revision, description = project, '', '当前项目'
    else:
        raise invalid()
    if fixed is not None:
        if not set(fixed).issubset(ids):
            raise invalid('成员已离开原批次或授权范围，请重新查询')
        ids = fixed
    return Origin(project,session,kind,source,revision,description), list(dict.fromkeys(ids)), bindings, tasks


def read_rows(db, session, *, kind=None, preparation_ref=None, parent=None, requested=None, check=lambda: None):
    """Bounded I/O pages in one caller-owned read transaction. Keep no job or geometry."""
    fixed = None
    if parent:
        kind = parent.origin.kind
        preparation_ref = parent.origin.source if kind == 'preparation' else None
        fixed = [cube for cube, _ in parent.members]
    origin, ids, bindings, tasks = _scope(db,session,kind,preparation_ref,fixed)
    if parent and parent.origin != origin:
        raise invalid('项目、导入批次、映射方案或准备任务已变化，请重新查询')
    if requested is not None:
        if not set(requested).issubset(ids):
            raise DataError('SESSION_SCOPE_MISMATCH','所选图片不属于当前范围')
        ids = list(dict.fromkeys(requested))
    previous = dict(parent.members) if parent else {}
    rows, cache = [], {}
    for offset in range(0,len(ids),200):
        check()
        page = ids[offset:offset+200]
        found = {}
        for summary, job in overview._rows(db,page,cache=cache):
            check()
            cube = summary['cube_id']
            summary.pop('material',None)
            summary.pop('error',None)
            summary['candidate_count'] = len(job.get('candidates',[])) if job else 0
            summary['preparation_status'] = tasks.get(cube)
            summary['member_stamp'] = digest([summary['stamp'],summary['status'],summary['risk'],
                                               summary['available'],bindings.get(cube)])
            if parent and previous.get(cube) != summary['member_stamp']:
                raise invalid('图片来源、可用性、映射、任务或草稿已变化，请重新查询并预览')
            found[cube] = summary
        if len(found) != len(page):
            raise invalid('范围内有图片已移除或不再属于当前项目，请重新查询')
        rows.extend(found[cube] for cube in page)
    return origin, rows


def resolve_selection(db, store, session, selection_ref, *, require_choice=True, check=lambda: None):
    """Revalidate exact members in a project-bound transaction before a read or preview.

    Even a chosen snapshot is not evidence of consent. Callers must independently
    check permissions, live sources, revisions and action-specific confirmation.
    """
    project = projects.current(db)
    item = store.get(selection_ref, session, project)
    if require_choice and not item.members:
        raise invalid('范围为空，不能继续操作')
    if require_choice and not item.choice:
        raise invalid('请明确选择当前页、全部匹配结果、当前图片或指定成员')
    try:
        _, rows = read_rows(db, session, parent=item, check=check)
    except DataError as error:
        if error.code == 'SESSION_REFERENCE_INVALID':
            store.invalidate(item)
        raise
    store.get(selection_ref, session, project)
    return item, rows


def selected_range(db, service, sid, memory, scope, check=lambda:None, *, store=None):
    """Resolve a named scope from the actual displayed page or pinned choice."""
    chosen = scope == 'chosen'
    summary = memory.get('annotation_chosen' if chosen else 'annotation_selection')
    if not summary or chosen and memory.get('annotation_scope_expired'):
        raise invalid('原图片范围已失效或尚未选择，请重新查询并指定范围')
    item, rows = resolve_selection(db,store or service.selections,sid,summary['selection_ref'],
                                   require_choice=chosen,check=check)
    if scope == 'page':
        ids = {cube for cube,_ in item.page_members}
        rows = [r for r in rows if r['cube_id'] in ids]
    if not rows:
        raise invalid('当前范围为空，请重新选择图片')
    return item,rows


def same_selection(db, store, sid, original, current, check=lambda:None):
    """Both leases must still be live. Compare ordered IDs AND member stamps."""
    first,_ = resolve_selection(db,store,sid,original,check=check)
    if original==current:
        return True
    other,_ = resolve_selection(db,store,sid,current,check=check)
    return first.members == other.members
