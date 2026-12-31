"""Project-local source graph. Only per-image assertions form edges."""
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from .workspace_audit import identities


RESERVED = '图片、重复原始数据、实物或关联批次已封存为独立测试，请改用开发图。'
TUNED = '图片、重复原始数据或关联组已用于推理前景、预处理、SAM 或波段调参、开发验证或可能已读取，仅可作开发数据。请另选未使用的测试组。'
FOREGROUND_PREVIEW = 'inference_foreground_preview'
IMAGE_PREVIEWS = {'sam_preview', 'preprocess_preview', FOREGROUND_PREVIEW}
CHANGED = '来源、分组或用途证据已变化，请重新核对。'
UNRECORDED = '无法核实开发使用记录，未发布结果。请检查存储后重试。'


def initialize(db):
    from .csv_usage import initialize as initialize_csv
    initialize_csv(db)
    db.execute("""CREATE TABLE IF NOT EXISTS band_validation_identity (
        project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        operation TEXT NOT NULL, access_cube TEXT NOT NULL, cube_id TEXT NOT NULL,
        evidence TEXT NOT NULL, PRIMARY KEY(project_id, operation, cube_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS image_source_use (
        project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        operation TEXT NOT NULL, cube_id TEXT NOT NULL, purpose TEXT NOT NULL,
        accessed_at TEXT NOT NULL, binary_hash TEXT NOT NULL, version_digest TEXT NOT NULL,
        tokens_json TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(project_id, operation, cube_id, purpose))""")
    db.execute("""CREATE TABLE IF NOT EXISTS band_validation_report (
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL, request_id TEXT NOT NULL, group_id TEXT NOT NULL,
        created_at TEXT NOT NULL, evidence TEXT NOT NULL, report TEXT NOT NULL,
        UNIQUE(session_id, request_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS band_validation_feedback (
        report_id TEXT NOT NULL REFERENCES band_validation_report(id) ON DELETE CASCADE,
        parent_group TEXT NOT NULL, parent_letter TEXT NOT NULL, operation TEXT NOT NULL, lineage TEXT NOT NULL,
        PRIMARY KEY(report_id,parent_group,parent_letter,operation,lineage))""")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def tokens(row):
    cube = row['cube_id']
    source = row.get('source_hash') or row.get('binary')
    keys = {'cube:' + cube, 'source:' + (source or cube)}
    values = identities(row)
    for field in ('object_id', 'batch'):
        for value in values[field]:
            for name in (value, value.strip().casefold()):
                if name:
                    keys.add(field + ':' + sha256(name.encode()).hexdigest())
    return keys


def image(cube, binary, identity=None):
    return dict(cube_id=cube, source_hash=binary, identity=identity or {})


class Graph:
    """Build both object-only and stricter batch closures, preserving old holds."""
    def __init__(self, db, extra=(), *, own_validation=(), prior_to_preview=None, draft_sessions=None):
        from spectrumagent.annotation.references import permissions
        project = self.project = projects.current(db)
        self.parents = {'object': {}, 'batch': {}}
        self.events = defaultdict(set)
        self.associations = defaultdict(set)
        self.facts = defaultdict(set)
        self.access_facts = defaultdict(set)
        self.incomplete_validation = set()
        self.direct = defaultdict(set)
        self.held = set()
        self.sealed = set()
        self.used = set()
        self.tuned = set()
        preview_access = defaultdict(set)
        self.validated = set()
        self.feedback = set()
        self.uncertain = set()
        self.conflicts = set()
        declarations = defaultdict(set)
        sources = defaultdict(set)
        self.reference_rows = permissions(db, project)
        self.workspace_rows = defaultdict(list)
        self.identity_rows = defaultdict(list)
        for item in self.reference_rows.values():
            keys = self.link(image(item['cube_id'], item['binary'], item))
            self.fact(keys, digest([item['key'], item['revision'], item['purpose'], item['allowed']]))
            if item['purpose'] == 'test':
                self.sealed.update(keys)
            sources[item['cube_id']].add(item['binary'])
            for field in ('object_id', 'batch'):
                if item[field]:
                    declarations[item['cube_id'], item['region_id'], field].add(item[field].strip().casefold())
        has_dialogue = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experiment_dialogue'").fetchone()
        for sid, raw in (db.execute("""SELECT d.session_id,d.document_json FROM experiment_dialogue d
                JOIN agent_session s ON s.id=d.session_id WHERE s.project_id=?
                AND json_type(d.document_json,'$.workspace_selection')='array'""", (project,)) if has_dialogue else ()):
            doc = json.loads(raw)
            test = {m['roi_ref'] for m in (doc.get('test') or {}).get('members', [])}
            for row in doc['workspace_selection']:
                if row.get('identity'):
                    self.workspace_rows[row['cube_id']].append((doc.get('mapping_version'), row))
                keys = self.link(row)
                if row.get('identity'):
                    self.fact(keys, digest([doc.get('mapping_version'), row.get('source_hash'),
                                            row.get('annotation_sha256'), row.get('regions')]))
                if (row['roi_ref'] in test and doc.get('test_usage') == 'independent_test'
                        and (draft_sessions is None or sid in draft_sessions)):
                    self.held.update(keys)
                self.mapping(row, declarations, sources)
        for op, access, cube, raw in db.execute(
                'SELECT operation,access_cube,cube_id,evidence FROM band_validation_identity WHERE project_id=?',
                (project,)):
            if (op, access) in own_validation:
                continue
            record = json.loads(raw)
            self.identity_rows[cube].append(record)
            keys = set(record['keys'])
            self.direct[cube].update(keys)
            self.join(keys)
            self.fact(keys, digest([cube, record['version'], record['assignments']]))
            for key in keys:
                self.access_facts[key].add(digest([op, access, cube, raw]))
        for row in extra:
            self.link(row)
            self.mapping(row, declarations, sources)
        for (cube, _, _), values in declarations.items():
            if len(values) > 1:
                self.conflicts.add('cube:' + cube)
        for cube, values in sources.items():
            if len(values - {None, ''}) > 1:
                self.conflicts.add('cube:' + cube)
        for purpose, raw, run, accessed in db.execute('SELECT purpose,tokens_json,run_id,accessed_at FROM workspace_data_use WHERE project_id=?',
                                       (project,)):
            # Legacy entries aggregate a task. Never union these identifiers.
            keys = json.loads(raw)
            self.used.update(keys)
            for key in keys:
                self.events[key].add(purpose)
                self.access_facts[key].add(digest([purpose,run,accessed]))
            if purpose == 'independent_test':
                self.sealed.update(keys)
        for op, cube, purpose, raw, verified, version, accessed, binary in db.execute(
                'SELECT operation,cube_id,purpose,tokens_json,verified,version_digest,accessed_at,binary_hash FROM image_source_use WHERE project_id=?',
                (project,)):
            # Reproduce a pre-trial candidate receipt only. Current use and
            # eligibility are always checked with an unfiltered graph.
            if purpose == 'preprocess_preview' and op == prior_to_preview:
                continue
            if purpose == 'band_validation' and (op, cube) in own_validation:
                continue
            keys = set(json.loads(raw))
            for key in keys:
                self.access_facts[key].add(digest([op, cube, purpose, verified, version, accessed, binary, raw]))
            self.join(keys)
            self.used.update(keys)
            if purpose == 'independent_test':
                self.sealed.update(keys)
            if purpose.startswith('band_') or purpose in IMAGE_PREVIEWS:
                if purpose == 'band_validation':
                    self.validated.update(keys)
                else:
                    self.tuned.update(keys)
                if purpose == 'band_feedback':
                    self.feedback.update(keys)
                if not verified:
                    (self.incomplete_validation if purpose == 'band_validation' else self.uncertain).update(keys)
                for key in keys:
                    self.events[key].add(purpose)
                    self.facts[key].add(digest([op, purpose, verified]))
                    if purpose in IMAGE_PREVIEWS:
                        preview_access[purpose, key].add(digest([op, cube, verified]))

        self.held.update(self.sealed)
        self.reindex()
        # Image previews check the entire batch closure before reading. Apply that same
        # boundary to subsequent object-only test proposals, including new bridges.
        affected = defaultdict(set)
        for (purpose, key), records in preview_access.items():
            affected[purpose, self.root(key, 'batch')].update(records)
        for (purpose, root), records in affected.items():
            related = self.index['batch'][root]
            self.used.update(related)
            self.tuned.update(related)
            evidence = digest([purpose, sorted(records)])
            for key in related:
                self.facts[key].add(evidence)

    def reindex(self):
        self.index = {}
        for goal, parents in self.parents.items():
            groups = self.index[goal] = defaultdict(set)
            for key in parents:
                groups[self.root(key, goal)].add(key)

    @property
    def developed(self):
        return self.tuned | self.validated

    def mapping(self, row, declarations, sources):
        cube = row['cube_id']
        sources[cube].add(row.get('source_hash'))
        identity = row.get('identity') or {}
        for region in row.get('regions', []):
            rid = region['region_id']
            for field in ('object_id', 'batch'):
                value = identity.get(field) or identity.get('regions', {}).get(rid, {}).get(field)
                if value:
                    declarations[cube, rid, field].add(value.strip().casefold())
        if identity:
            self.fact(tokens(row), digest([cube, identity, row.get('annotation_version')]))

    def fact(self, keys, value):
        for key in keys:
            self.facts[key].add(value)
            self.associations[key].add(value)

    def root(self, key, goal):
        parents = self.parents[goal]
        parents.setdefault(key, key)
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    def join(self, keys):
        for goal in self.parents:
            anchor = None
            for key in keys:
                if goal == 'object' and key.startswith('batch:'):
                    continue
                root = self.root(key, goal)
                if anchor is None:
                    anchor = root
                else:
                    self.parents[goal][root] = anchor

    def link(self, row):
        keys = tokens(row)
        self.direct[row['cube_id']].update(keys)
        self.join(keys)
        return keys

    def group(self, row, goal='batch'):
        result = set()
        for key in tokens(row):
            if goal == 'object' and key.startswith('batch:'):
                continue
            result.update(self.index[goal].get(self.root(key, goal), (key,)))
        return result

    def association_binding(self, group):
        return digest([sorted(group), sorted({v for k in group for v in self.associations[k]})])

    def binding(self, keys):
        return digest([sorted(keys), sorted({f for key in keys for f in self.facts[key]}),
                       sorted(keys & self.conflicts)])

    def validation_binding(self, keys):
        return digest([self.binding(keys), sorted({v for k in keys for v in self.access_facts[k]})])

    def protect(self, row):
        if self.group(row) & self.held:
            raise DataError('BAND_SELECTION', RESERVED)


def insert(db, project, operation, row, purpose, version, keys, verified=True):
    db.execute("""INSERT INTO image_source_use VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(project_id,operation,cube_id,purpose) DO NOTHING""",
        (project, operation, row['cube_id'], purpose, datetime.now(timezone.utc).isoformat(),
         row['source_hash'], version, json.dumps(sorted(keys)), int(verified)))


class Exposure:
    """Commit possible access immediately before reading. Never run a pixel loop under a writer."""
    def __init__(self, database, project, purpose, parameters, rows, verify):
        self.database, self.project, self.verify = database, project, verify
        self.purpose = purpose if purpose in IMAGE_PREVIEWS else 'band_' + purpose
        self.rows = rows
        self.operation = digest([self.purpose, parameters, rows])
        self.started = False
        self.bindings = {}

    def start(self):
        if not self.started:
            self._commit(False)
            self.started = True

    def finish(self):
        if self.started:
            self._commit(True)

    def _commit(self, finish):
        try:
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                if projects.current(db) != self.project:
                    raise DataError('BAND_STALE', CHANGED)
                # The snapshot and permission callbacks must never write through the reservation.
                db.execute('PRAGMA query_only=ON')
                self.verify(db)
                graph = Graph(db, self.rows)
                db.execute('PRAGMA query_only=OFF')
                for row in self.rows:
                    group = graph.group(row)
                    if self.purpose == FOREGROUND_PREVIEW:
                        # verify() already checked the full manifest, exclusions and managed evidence.
                        if not row.get('source_hash') or group & graph.conflicts:
                            raise DataError('BAND_STALE', CHANGED)
                    else:
                        graph.protect(row)
                    binding = graph.association_binding(group)
                    if finish and self.bindings.get(row['cube_id']) != binding:
                        raise DataError('BAND_STALE', CHANGED)
                    self.bindings[row['cube_id']] = binding
                    keys = graph.direct[row['cube_id']]
                    if self.purpose == FOREGROUND_PREVIEW:
                        # An external path has a synthetic cube ID. Capture declarations for
                        # the exact same raster, without merging the whole batch into one item.
                        binary = 'source:' + row['source_hash']
                        keys = {k for direct in graph.direct.values() if binary in direct for k in direct}
                    # Freeze this source's associations, never other images or their binaries.
                    keys = tokens(row) | {k for k in keys if k.startswith(('object_id:', 'batch:'))}
                    if finish:
                        args = self.project, self.operation, row['cube_id'], self.purpose
                        saved = db.execute("""SELECT verified FROM image_source_use
                            WHERE project_id=? AND operation=? AND cube_id=? AND purpose=?""", args).fetchone()
                        if not saved:
                            raise DataError('BAND_STALE', UNRECORDED)
                        if not saved[0]:
                            db.execute("""UPDATE image_source_use SET verified=1
                                WHERE project_id=? AND operation=? AND cube_id=? AND purpose=?""", args)
                    else:
                        insert(db, self.project, self.operation, row, self.purpose,
                               digest(row), keys, verified=False)
        except (sqlite3.Error, OSError) as exc:
            raise DataError('BAND_STALE', UNRECORDED) from exc
