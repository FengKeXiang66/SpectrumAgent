"""Authoritative drafts in the existing guarded, persist_committed project database.

No second file journal, fallback directory, task submission or confirmation token.
"""
from contextlib import contextmanager
import json
import sqlite3
from uuid import uuid4

from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.projects import current, require_project
from .engine import Registry, evaluate, fail, transition, view
from .schema import Draft, Scope


def storage_failure():
    return DataError('DRAFT_STORAGE_UNAVAILABLE',
                     '指定项目数据库保存或持久化失败；请修复原位置并重新读取原草稿核对修订，不回退目录、不自动重复更新。')


class DraftService:
    def __init__(self, database, registry=None):
        self.database, self.registry = database, registry if registry is not None else Registry()
        with self.connection() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS configuration_draft (
                id TEXT PRIMARY KEY NOT NULL, project_id TEXT NOT NULL,
                session_id TEXT NOT NULL REFERENCES agent_session(id),
                revision INTEGER NOT NULL CHECK(revision>0), document_json TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS configuration_draft_active (
                project_id TEXT NOT NULL, session_id TEXT NOT NULL REFERENCES agent_session(id),
                draft_id TEXT NOT NULL REFERENCES configuration_draft(id),
                PRIMARY KEY(project_id,session_id))''')

    @contextmanager
    def connection(self):
        try:
            with connect_database(self.database) as db:
                yield db
        except (OSError, sqlite3.Error) as error:
            raise storage_failure() from error

    @staticmethod
    def _owner(db, project, session):
        if require_project(db, current(db)) != project:
            fail('DRAFT_SCOPE_MISMATCH', '草稿项目与当前可信项目作用域不符。')
        row = db.execute('SELECT project_id FROM agent_session WHERE id=?', (session,)).fetchone()
        if row is None or row[0] != project:
            fail('DRAFT_SCOPE_MISMATCH', '会话不属于当前项目。')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_session_archive'").fetchone() and db.execute(
                'SELECT 1 FROM agent_session_archive WHERE session_id=?', (session,)).fetchone():
            fail('DRAFT_SCOPE_MISMATCH', '归档会话不能修改草稿。')

    @staticmethod
    def _read(db, scope):
        row = db.execute('SELECT document_json,revision FROM configuration_draft WHERE id=? AND project_id=? AND session_id=?',
                         (scope.draft_id, scope.project_id, scope.session_id)).fetchone()
        if not row:
            fail('DRAFT_SCOPE_MISMATCH', '当前作用域没有此草稿。')
        try:
            document = Draft.model_validate_json(row[0], strict=True)
            if document.scope != scope or document.revision != row[1]:
                raise ValueError('draft identity/revision mismatch')
        except (ValidationError, ValueError) as error:
            raise DataError('DRAFT_RECORD_INVALID', '持久草稿记录不一致；保留原记录并检查，不能清空重建。') from error
        return document

    @staticmethod
    def _raw(document):
        raw = json.dumps(document.model_dump(mode='json'), ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        return raw

    @classmethod
    def read_active_in(cls, db, project_id, session_id):
        row = db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',
                         (project_id, session_id)).fetchone()
        if not row:
            return None
        return cls._read(db, Scope(project_id=project_id, session_id=session_id, draft_id=row[0]))

    def active_slot(self, db, project_id, session_id, *, replacing=False):
        draft = self.read_active_in(db, project_id, session_id)
        if not draft:
            return None
        if (draft.provider_id not in ('csv.preprocessing', 'csv.modeling', 'model.prediction')
                or self.registry.supports(draft.provider_id, draft.field_version)):
            return draft
        # Only a new explicit operation can reuse the slot. Preserve the draft and audit history.
        if replacing:
            db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=? AND draft_id=?',
                       (project_id, session_id, draft.scope.draft_id))
        return None

    def create(self, project_id, session_id, *, provider_id, field_version, operation, inputs):
        scope = Scope(project_id=project_id, session_id=session_id, draft_id=str(uuid4()))
        draft = evaluate(Draft(scope=scope, provider_id=provider_id, field_version=field_version,
                               operation=operation, inputs=inputs), self.registry)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._owner(db, project_id, session_id)
            if self.active_slot(db, project_id, session_id, replacing=True):
                fail('DRAFT_ACTIVE_EXISTS', '当前会话已有统一草稿；请先明确取消原草稿。')
            db.execute('INSERT INTO configuration_draft(id,project_id,session_id,revision,document_json) VALUES (?,?,?,?,?)',
                       (scope.draft_id, project_id, session_id, draft.revision, self._raw(draft)))
            db.execute('INSERT INTO configuration_draft_active(project_id,session_id,draft_id) VALUES (?,?,?)',
                       (project_id, session_id, scope.draft_id))
        return draft

    def load(self, scope):
        scope = Scope.model_validate(scope.model_dump())
        with self.connection() as db:
            self._owner(db, scope.project_id, scope.session_id)
            return self._read(db, scope)  # Exact persisted revision/issues; no implicit mutation on restart.

    def active(self, project_id, session_id):
        with self.connection() as db:
            self._owner(db, project_id, session_id)
            return self.active_slot(db, project_id, session_id)

    def update(self, scope, expected_revision, **kwargs):
        scope = Scope.model_validate(scope.model_dump())
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._owner(db, scope.project_id, scope.session_id)
            row = db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',
                             (scope.project_id, scope.session_id)).fetchone()
            if not row or row[0] != scope.draft_id:
                fail('DRAFT_NOT_ACTIVE', '该草稿已取消或已由另一草稿替代；迟到回答不能改写当前草稿。')
            previous = self._read(db, scope)
            draft = transition(previous, self.registry, scope=scope, expected_revision=expected_revision, **kwargs)
            changed = db.execute('UPDATE configuration_draft SET revision=?,document_json=? WHERE id=? AND project_id=? AND session_id=? AND revision=?',
                (draft.revision, self._raw(draft), scope.draft_id, scope.project_id, scope.session_id, expected_revision))
            if changed.rowcount != 1:
                fail('DRAFT_REVISION_STALE', '草稿修订已变化，请重新读取。')
            if draft.status == 'cancelled':
                db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=? AND draft_id=?',
                           (scope.project_id, scope.session_id, scope.draft_id))
        return draft

    def present(self, document):
        return view(document, self.registry)
