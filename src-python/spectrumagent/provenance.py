"""Project-scoped evidence. A product uses its inputs, in member order.

No paths, capabilities or availability decisions. Callers retain their domain
authorization and transaction. Only the live binding of a save can move.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import NamedTuple

from . import projects


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


class Ref(NamedTuple):
    kind: str
    object_id: str
    version: str


def ref(kind, identifier, version=None):
    if identifier is None:
        raise ValueError('Missing provenance object')
    return Ref(kind, str(identifier), str(identifier if version is None else version))


class Use(NamedTuple):
    role: str
    source: Ref
    member: int = 0


@dataclass(frozen=True)
class Identity:
    reference: Ref
    evidence: dict
    coverage: str
    # Digest evidence does not imply that the original bytes are available.
    availability: str = 'unknown'
    status: str | None = None


@dataclass(frozen=True)
class Page:
    items: tuple
    coverage: str
    more: bool = False


def initialize(db):
    # Never executescript here. This can be the first write on an older DB.
    db.execute("""CREATE TABLE IF NOT EXISTS source_identity(
        project_id TEXT NOT NULL, kind TEXT NOT NULL, object_id TEXT NOT NULL,
        version TEXT NOT NULL, owner TEXT, evidence TEXT NOT NULL, coverage TEXT NOT NULL,
        live INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project_id,kind,object_id,version))""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS source_live
        ON source_identity(project_id,kind,object_id) WHERE live=1""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_use(
        project_id TEXT NOT NULL, product TEXT NOT NULL, position INTEGER NOT NULL,
        role TEXT NOT NULL, member INTEGER NOT NULL, input TEXT NOT NULL,
        PRIMARY KEY(project_id,product,position))""")
    db.execute("""CREATE INDEX IF NOT EXISTS source_consumers
        ON source_use(project_id,input,product,position)""")


def _bounds(limit, offset):
    if not 1 <= limit <= 500 or offset < 0:
        raise ValueError('Invalid evidence page')


class Sources:
    """Refs are local to this authorized project. Private records also need owner."""

    def __init__(self, db, project_id=None, *, owner=None):
        self.db = db
        self.project = projects.current(db)
        if project_id is not None and self.project != project_id:
            raise projects.denied()
        self.owner = owner
        if owner is not None:
            projects.require(db, 'session', owner)
        self.ready = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='source_identity'").fetchone())

    def record(self, product, evidence, inputs=(), *, coverage='complete', live=False, private=False):
        if self.project is None:  # Standalone stores before project migration.
            return product
        if private and not self.owner:
            raise projects.denied()
        if not self.ready:
            initialize(self.db)
            self.ready = True
        key = (self.project, *product)
        owner = self.owner if private else None
        values = (owner, encode(evidence), coverage)
        existing = self.db.execute("""SELECT owner,evidence,coverage FROM source_identity
            WHERE project_id=? AND kind=? AND object_id=? AND version=?""", key).fetchone()
        edges = [(i, use.role, use.member, encode(use.source)) for i, use in enumerate(inputs)]
        if existing:
            saved = self.db.execute("""SELECT position,role,member,input FROM source_use
                WHERE project_id=? AND product=? ORDER BY position""", (self.project, encode(product)))
            if tuple(existing) != values or list(map(tuple, saved)) != edges:
                raise ValueError('Conflicting immutable provenance')
            return product  # A receipt replay cannot rebind a previous save.
        if live:
            self.db.execute("""UPDATE source_identity SET live=0 WHERE project_id=?
                AND kind=? AND object_id=? AND live=1""", key[:3])
        self.db.execute("INSERT INTO source_identity VALUES (?,?,?,?,?,?,?,?)", (*key, *values, int(live)))
        self.db.executemany("INSERT INTO source_use VALUES (?,?,?,?,?,?)",
                            [(self.project, encode(product), *edge) for edge in edges])
        return product

    def head(self, kind, identifier):
        if self.ready:
            row = self.db.execute("""SELECT version FROM source_identity WHERE project_id=?
                AND kind=? AND object_id=? AND live=1 AND (owner IS NULL OR owner=?)""",
                (self.project, kind, str(identifier), self.owner)).fetchone()
            if row:
                return ref(kind, identifier, row[0])

    def versions(self, kind, identifier, *, limit=50, offset=0):
        _bounds(limit, offset)
        if not self.ready:
            return Page((), 'unknown')
        rows = self.db.execute("""SELECT version FROM source_identity WHERE project_id=?
            AND kind=? AND object_id=? AND (owner IS NULL OR owner=?)
            ORDER BY rowid DESC LIMIT ? OFFSET ?""",
            (self.project, kind, str(identifier), self.owner, limit+1, offset)).fetchall()
        return Page(tuple(ref(kind, identifier, r[0]) for r in rows[:limit]), 'partial', len(rows)>limit)

    def _stored(self, key):
        if self.ready:
            row = self.db.execute("""SELECT evidence,coverage,owner FROM source_identity
                WHERE project_id=? AND kind=? AND object_id=? AND version=?""", (self.project, *key)).fetchone()
            if row:
                if row[2] and row[2] != self.owner:
                    return Identity(key, {}, 'unknown')
                try:
                    evidence = json.loads(row[0])
                except (ValueError, TypeError):
                    evidence = None
                if not isinstance(evidence, dict) or row[1] not in ('complete','partial'):
                    return Identity(key, {}, 'unknown')
                return Identity(key, evidence, row[1])

    def identity(self, key):
        saved = self._stored(key)
        if saved:
            if saved.coverage != 'unknown' and key.kind in ('training', 'preprocess', 'inference'):
                row = self.db.execute(f"SELECT status FROM {key.kind}_run WHERE id=?", (key.object_id,)).fetchone()
                return Identity(key, saved.evidence, saved.coverage, status=row[0] if row else 'unknown')
            return saved
        from .source_records import original
        return original(self, key)[0]

    def upstream(self, key, *, limit=50, offset=0):
        _bounds(limit, offset)
        saved = self._stored(key)
        if not saved:
            from .source_records import original
            if key.kind == 'training':
                from .source_records import training_page
                return training_page(self,key,limit,offset)
            identity, uses = original(self, key)
            return Page(tuple(uses[offset:offset+limit]), identity.coverage, len(uses)>offset+limit)
        if saved.coverage == 'unknown':
            return Page((), 'unknown')
        rows = self.db.execute("""SELECT role,input,member FROM source_use
            WHERE project_id=? AND product=? ORDER BY position LIMIT ? OFFSET ?""",
            (self.project, encode(key), limit+1, offset)).fetchall()
        return self._page(rows, saved.coverage, limit)

    def downstream(self, key, *, limit=50, offset=0):
        """Returned Use.source is the consuming object. Reverse coverage is a
        lower bound: unindexed legacy receipts may exist even on an empty page.
        """
        _bounds(limit, offset)
        if self.identity(key).coverage == 'unknown':
            return Page((), 'unknown')
        from .source_records import products
        return products(self, key, limit, offset)

    def _page(self, rows, coverage, limit):
        items = []
        for role, raw, member in rows[:limit]:
            try:
                parts = json.loads(raw)
                if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
                    raise ValueError
                other = Ref(*parts)
            except (ValueError, TypeError):
                coverage = 'partial'
                continue
            if self.identity(other).coverage == 'unknown':
                coverage = 'partial'
                continue
            items.append(Use(role, other, member))
        return Page(tuple(items), coverage, len(rows)>limit)


def cube_source(book, cube_id, hashes):
    return book.record(ref('cube', cube_id, digest(hashes)), {'files_sha256': hashes})


def observed(book, saved, kind, identifier, observation, evidence):
    """Bind only to the save captured at read time with matching evidence."""
    if kind == 'recipe' and not saved and book.db.execute("""SELECT 1 FROM preprocess_recipe_version v
            JOIN preprocess_recipe r ON r.id=v.recipe_id WHERE v.id=? AND r.builtin=1""",
            (str(identifier),)).fetchone():
        return book.record(ref('recipe', identifier, 'builtin:' + evidence['pipeline_sha256']), evidence)
    if saved and saved[:2] == (kind, str(identifier)):
        identity = book.identity(saved)
        if identity.coverage != 'unknown' and all(identity.evidence.get(k) == v for k, v in evidence.items()):
            return saved
    return book.record(ref(kind + '_read', identifier, observation), evidence, coverage='partial')
