"""Resolve, authorize and audit filesystem mutations before performing them.

Audit SQLite is deliberately independent of the business writer. Its fixed
location is root/db/write-audit.sqlite3; audit INSERT never calls this guard.
"""
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import RLock
from time import sleep
from uuid import uuid4
import warnings

from spectrumagent.data import DataError


BUFFER_LIMIT = 1024
_guards = {}
_current = None
_registration_lock = RLock()

DDL = """
CREATE TABLE IF NOT EXISTS write_audit (
 id TEXT PRIMARY KEY NOT NULL, ts TEXT NOT NULL, action TEXT NOT NULL,
 target_path TEXT NOT NULL, decision TEXT NOT NULL CHECK(decision IN ('ALLOW','DENY')),
 reason TEXT NOT NULL, deletion_id TEXT NOT NULL, actor TEXT NOT NULL,
 flushed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deletion_audit (
 deletion_id TEXT NOT NULL, action TEXT NOT NULL, cube_id TEXT NOT NULL,
 summary_json TEXT NOT NULL, confirmed_by TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS storage_source (path TEXT PRIMARY KEY NOT NULL);
CREATE TRIGGER IF NOT EXISTS write_audit_no_update BEFORE UPDATE ON write_audit
 BEGIN SELECT RAISE(ABORT,'APPEND_ONLY_AUDIT'); END;
CREATE TRIGGER IF NOT EXISTS write_audit_no_delete BEFORE DELETE ON write_audit
 BEGIN SELECT RAISE(ABORT,'APPEND_ONLY_AUDIT'); END;
CREATE TRIGGER IF NOT EXISTS write_audit_no_replace BEFORE INSERT ON write_audit
 WHEN EXISTS(SELECT 1 FROM write_audit WHERE id=NEW.id)
 BEGIN SELECT RAISE(ABORT,'APPEND_ONLY_AUDIT'); END;
CREATE TRIGGER IF NOT EXISTS deletion_audit_no_update BEFORE UPDATE ON deletion_audit
 BEGIN SELECT RAISE(ABORT,'APPEND_ONLY_AUDIT'); END;
CREATE TRIGGER IF NOT EXISTS deletion_audit_no_delete BEFORE DELETE ON deletion_audit
 BEGIN SELECT RAISE(ABORT,'APPEND_ONLY_AUDIT'); END;
"""


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def io_path(path):
    """Adapt an ordinary absolute path only at a filesystem call, never for policy or storage."""
    path = Path(path)
    if os.name != 'nt' or not path.is_absolute():
        return path
    drive = path.drive
    if drive.startswith(('\\\\?\\', '\\\\.\\')):
        return path
    # Extended syntax bypasses Win32 component normalization. Do not give
    # special names, ADS or non-normalized paths a different interpretation.
    reserved = getattr(os.path, 'isreserved', None)
    if any(part.endswith((' ', '.')) or ':' in part or
           (reserved(part) if reserved else Path(part).is_reserved()) for part in path.parts[1:]):
        return path
    if len(drive) == 2 and drive[0].isascii() and drive[0].isalpha() and drive[1] == ':':
        return Path('\\\\?\\' + str(path))
    if drive.startswith('\\\\') and len(drive.split('\\')) == 4:
        return Path('\\\\?\\UNC\\' + str(path)[2:])
    return path


def _ordinary_name(value):
    if value[:8].upper() == '\\\\?\\UNC\\':
        return '\\\\' + value[8:]
    if value.startswith('\\\\?\\') and value[5:7] == ':\\':
        return value[4:]
    return value


def resolved_path(path):
    """Resolve links even below a deep parent, then compare ordinary DOS/UNC paths."""
    path = Path(path)
    if os.name != 'nt':
        return path.resolve()
    absolute = Path(os.path.abspath(path))
    physical = io_path(absolute)
    if physical == absolute:
        return path.resolve()
    return Path(_ordinary_name(str(physical.resolve())))


@contextmanager
def logical_errors():
    try:
        yield
    except OSError as error:
        if os.name == 'nt':
            for key in ('filename', 'filename2'):
                value = getattr(error, key, None)
                if isinstance(value, str):
                    setattr(error, key, _ordinary_name(value))
        raise


class WriteGuard:
    def __init__(self, root, *, output_root=None, source_roots=(), temp_root=None, archive_root=None,
                 buffer_limit=BUFFER_LIMIT):
        if type(buffer_limit) is not int or buffer_limit < 1:
            raise ValueError('audit buffer must have a positive bound')
        self.root = Path(root).resolve()
        self.archive_root = Path(archive_root).resolve() if archive_root is not None else None
        self.output_root = Path(output_root).resolve() if output_root is not None else None
        self.output_root_available = False
        self.output_projects = ()
        self.project_outputs = {}
        self.project_save_errors = {}
        self.output_settings_loaded = False
        self._output_root_failed = False  # Latch failure until a new process binds its settings.
        self.temp_root = Path(temp_root or tempfile.gettempdir()).resolve()
        self._source_inventory = (frozenset(), frozenset())
        self._remember_sources(Path(path).resolve() for path in source_roots)
        self.audit_database = self.root / 'db' / 'write-audit.sqlite3'
        self.buffer = deque(maxlen=buffer_limit)
        self.overflow_count = 0
        self._reported_overflow = 0
        self.database_ready = False
        self.ready = False
        self.lock = RLock()
        self.events = []
        self._audit_connection = None
        self.inventory_ready = False

    @property
    def roots(self):
        return tuple(dict.fromkeys(path for path in (self.root, self.output_root, self.temp_root, self.archive_root,
                                                     *self.project_outputs.values()) if path is not None))

    @property
    def sources(self):
        return self._source_inventory[0]

    def _remember_sources(self, paths):
        sources, ancestors = self._source_inventory
        new = frozenset(paths) - sources
        if new:
            # Publish both indexes together for readers checking a resolved target.
            self._source_inventory = (sources | new, ancestors.union(parent for path in new for parent in path.parents))

    def _overlaps_source(self, target, *, deleting=False):
        sources, ancestors = self._source_inventory
        return (target in sources or any(parent in sources for parent in target.parents)
                or deleting and target in ancestors)

    @contextmanager
    def _audit_connect(self):
        # Private fixed-path channel. Never connect_database/resolve_write:
        # business transactions must not lock their own audit INSERT out.
        with self.lock:
            target = self.audit_database.resolve()
            if not target.is_relative_to(self.root) or self._overlaps_source(target):
                self.database_ready = self.ready = False
                raise DataError('WRITE_TO_SOURCE_DENIED', '审计固定路径越界，已拒绝写任务')
            if self._audit_connection is None:
                self._audit_connection = sqlite3.connect(target, timeout=5, check_same_thread=False)
            with self._audit_connection as db:
                yield db

    def close(self):
        with self.lock:
            if self._audit_connection is not None:
                self._audit_connection.close()
                self._audit_connection = None
            self.database_ready = self.ready = False

    def _insert(self, rows, *, flushed=False):
        with self._audit_connect() as db:
            db.executemany('INSERT INTO write_audit '
                           '(id,ts,action,target_path,decision,reason,deletion_id,actor,flushed_at) '
                           'VALUES (?,?,?,?,?,?,?,?,?)',
                           [(*row, utc_now() if flushed else '') for row in rows])

    def _audit(self, action, target, decision, reason='', deletion_id=''):
        # Every NOT NULL value is supplied explicitly: uuid, server UTC, caller
        # action/path, ALLOW/DENY, error-or-empty, batch-or-empty, fixed actor.
        row = (str(uuid4()), utc_now(), str(action), str(target), decision,
               str(reason), str(deletion_id), 'local')
        with self.lock:
            if self.database_ready:
                try:
                    self._insert([row])
                    return
                except (sqlite3.Error, DataError):
                    self.database_ready = self.ready = False
                    row = (*row[:4], 'DENY', 'WRITE_AUDIT_UNAVAILABLE', *row[6:])
            if len(self.buffer) == self.buffer.maxlen:
                self.overflow_count += 1
                # No paths/filenames are sent to application logs. The warning
                # is independent of the guarded daily-file handler.
                warnings.warn('AUDIT_BUFFER_OVERFLOW', RuntimeWarning, stacklevel=2)
            self.buffer.append(row)

    def attach_database(self):
        with self.lock:
            with self._audit_connect() as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.executescript(DDL)
            pending = list(self.buffer)
            if pending:
                self._insert(pending, flushed=True)
                self.buffer.clear()
            self.database_ready = True
            if self.overflow_count > self._reported_overflow:
                self._audit('AUDIT_BUFFER_OVERFLOW', self.audit_database, 'DENY',
                            f'EVICTED_RECORDS:{self.overflow_count - self._reported_overflow}')
                if self.database_ready:
                    self._reported_overflow = self.overflow_count

    def _check_source_overlap(self):
        if any(self._overlaps_source(root, deleting=True) for root in self.roots):
            raise DataError('STORAGE_SELF_CHECK_FAILED', '数据源目录与可写根重叠')

    def self_check(self):
        self.ready = False
        self.events.append('self_check')
        try:
            self._check_source_overlap()
            if not io_path(self.root / 'trash').is_dir():
                raise OSError('trash missing')
            for root in self.roots:
                if root in self.project_outputs.values():
                    continue  # A disconnected project must not disable other projects.
                if root == self.output_root and self._output_root_failed:
                    continue
                try:
                    if not io_path(root).is_dir():
                        raise OSError('writable root missing')
                    probe = root / ('.write-guard-' + uuid4().hex)
                    # Only these internal probes use startup; source checks still apply.
                    approved = self._resolve(probe, 'SELF_CHECK_WRITE', startup=True)
                    stream = io_path(approved).open('xb')
                    try:
                        with stream:
                            stream.write(b'write-guard')
                    except BaseException:
                        try:
                            io_path(self._resolve(probe, 'SELF_CHECK_DELETE', startup=True, deleting=True)).unlink(missing_ok=True)
                        except Exception:
                            logging.getLogger(__name__).warning('ARTIFACT_CLEANUP_FAILED')
                        raise
                    io_path(self._resolve(probe, 'SELF_CHECK_DELETE', startup=True, deleting=True)).unlink(missing_ok=True)
                except OSError:
                    if root != self.output_root:
                        raise
                    self.output_root_available = False
                    self._output_root_failed = True
                    self._audit('OUTPUT_ROOT_UNAVAILABLE', root, 'DENY', 'OUTPUT_ROOT_UNAVAILABLE')
                    continue
                if root == self.output_root:
                    self.output_root_available = True
            self.attach_database()
            self._audit('SELF_CHECK', self.audit_database, 'ALLOW')
            if not self.database_ready or self.buffer:
                raise OSError('audit unavailable')
        except Exception as error:
            self.ready = False
            logging.getLogger(__name__).error('STORAGE_SELF_CHECK_FAILED')
            if isinstance(error, DataError):
                raise
            raise DataError('STORAGE_SELF_CHECK_FAILED', '存储自检失败，已拒绝写任务') from error
        self.ready = True
        self.events.append('business_ready')

    def _resolve(self, path, action, *, startup=False, deleting=False):
        try:
            target = resolved_path(path)
            reason = ''
            if not any(target.is_relative_to(root) for root in self.roots):
                reason = 'WRITE_TO_SOURCE_DENIED'
            if self._overlaps_source(target, deleting=deleting):
                reason = 'WRITE_TO_SOURCE_DENIED'
            if deleting and target in self.roots:
                reason = 'WRITE_TO_SOURCE_DENIED'
            if not startup and self.output_root is not None and target.is_relative_to(self.output_root) and not self.output_root_available:
                reason = reason or 'OUTPUT_ROOT_UNAVAILABLE'
            if not startup and any(target.is_relative_to(root) and not io_path(root).is_dir() for root in self.project_outputs.values()):
                reason = reason or 'OUTPUT_ROOT_UNAVAILABLE'
            if not startup and not self.ready:
                reason = reason or 'STORAGE_SELF_CHECK_FAILED'
        except (OSError, ValueError, RuntimeError) as error:
            self._audit(action, str(path), 'DENY', 'WRITE_TO_SOURCE_DENIED')
            raise DataError('WRITE_TO_SOURCE_DENIED', '目标路径不允许写入') from error
        self._audit(action, target, 'DENY' if reason else 'ALLOW', reason)
        if reason:
            if reason == 'OUTPUT_ROOT_UNAVAILABLE':
                raise DataError(reason, '输出根不可用，写入已暂停')
            raise DataError(reason, '目标路径不允许写入' if reason == 'WRITE_TO_SOURCE_DENIED' else '存储未通过自检，已拒绝写任务')
        if not self.ready and not startup:
            raise DataError('STORAGE_SELF_CHECK_FAILED', '审计不可用，已拒绝写任务')
        return target

    def resolve_write(self, path, *, kind):
        return self._resolve(path, kind)

    def resolve_delete(self, path):
        return self._resolve(path, 'DELETE', deleting=True)

    def add_sources(self, paths):
        candidates = {Path(path).resolve() for path in paths}
        with self.lock:
            previous = self._source_inventory
            self._remember_sources(candidates)
            try:
                self._check_source_overlap()
            except DataError:
                self._source_inventory = previous
                self._audit('REGISTER_SOURCE', self.root, 'DENY', 'STORAGE_SELF_CHECK_FAILED')
                raise
            self.resolve_write(self.audit_database, kind='SOURCE_REGISTER')
            with self._audit_connect() as db:
                db.executemany('INSERT OR IGNORE INTO storage_source(path) VALUES (?)',
                               [(str(path),) for path in candidates])

    def deletion_event(self, deletion_id, action, cube_id, summary, *, confirmed_by='local'):
        with self.lock, self._audit_connect() as db:
            db.execute('INSERT INTO deletion_audit '
                       '(deletion_id,action,cube_id,summary_json,confirmed_by,created_at) VALUES (?,?,?,?,?,?)',
                       (str(deletion_id), str(action), str(cube_id),
                        json.dumps(summary, ensure_ascii=False, allow_nan=False), str(confirmed_by), utc_now()))


def _existing_sources(guard, database):
    sources = set()
    for path in (guard.audit_database, Path(database)):
        target = path.resolve()
        if not target.is_relative_to(guard.root) or guard._overlaps_source(target):
            guard._audit('SOURCE_INVENTORY', target, 'DENY', 'WRITE_TO_SOURCE_DENIED')
            raise DataError('WRITE_TO_SOURCE_DENIED', '存储数据库路径越界，已拒绝写任务')
    if guard.audit_database.is_file():
        with closing(sqlite3.connect(guard.audit_database.as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_source'").fetchone():
                sources.update(Path(row[0]).resolve() for row in db.execute('SELECT path FROM storage_source'))
    if Path(database).is_file():
        with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='dataset_registry'").fetchone():
                for (payload,) in db.execute('SELECT payload FROM dataset_registry'):
                    dataset = json.loads(payload)
                    sources.update(Path(dataset[name]).resolve().parent for name in ('header_path', 'data_path'))
    return sources


def _prepare(paths, *, output_root=None, source_roots=(), temp_root=None):
    global _current
    key = Path(paths.root).resolve()
    with _registration_lock:
        guard = _guards.get(key)
        if guard is None:
            archive = (paths.credential_root / 'experiments').resolve()
            guard = WriteGuard(key, output_root=output_root, source_roots=source_roots, temp_root=temp_root,
                               archive_root=archive if not archive.is_relative_to(key) else None)
            _guards[key] = guard
        else:
            with guard.lock:
                if output_root is not None and guard.output_root != Path(output_root).resolve():
                    guard.ready = False
                    guard.output_root = Path(output_root).resolve()
                    guard.output_root_available = False
                if temp_root is not None and guard.temp_root != Path(temp_root).resolve():
                    guard.ready = False
                    guard.temp_root = Path(temp_root).resolve()
                if source_roots:
                    guard.ready = False
                    guard._remember_sources(Path(path).resolve() for path in source_roots)
        _current = guard
        if not guard.inventory_ready:
            with guard.lock:
                guard._remember_sources(_existing_sources(guard, paths.database))
            guard.inventory_ready = True
    return guard


def validate_bootstrap(paths):
    # Read-only preflight prevents even bootstrap mkdir into a known source.
    guard = _prepare(paths)
    try:
        guard._check_source_overlap()
    except DataError:
        guard.ready = False
        guard._audit('BOOTSTRAP', guard.root, 'DENY', 'STORAGE_SELF_CHECK_FAILED')
        raise


def initialize(paths, *, output_root=None, source_roots=(), temp_root=None):
    """Called by create_directories after its explicit bootstrap mkdir phase."""
    guard = _prepare(paths, output_root=output_root, source_roots=source_roots, temp_root=temp_root)
    guard.events.append('directories_created')
    guard.self_check()
    return guard


def bootstrap_output_root(paths):
    """Bind persisted settings once per process, using the existing guarded DB channel."""
    from backend.database import connect_database
    from spectrumagent.api.project_paths import normalize_path, validate_output_root
    guard = for_database(paths.database)
    with guard.lock:
        if guard.output_settings_loaded:
            return None
        with connect_database(paths.database) as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='project_path_settings'").fetchone()
            rows = db.execute("SELECT project_id,output_root FROM project_path_settings WHERE output_root<>'' ORDER BY project_id").fetchall() if exists else []
        normalized = [(project, validate_output_root(paths, normalize_path(value))) for project, value in rows]
        for project, output in normalized:
            from spectrumagent.storage.workspaces import migrate_products, project_directory
            from spectrumagent.projects import bind
            target = project_directory(output, project)
            try:
                bind_project_output(paths, project, output)
                if not io_path(target / 'project.json').is_file():
                    with bind(project):
                        migrate_products(paths, project, None, target, legacy_output=output)
            except OSError:
                guard.project_outputs[project] = target
                guard.project_save_errors[project] = '项目目录不可用，请恢复连接后重新保存位置'
        guard.output_settings_loaded = True
        return None


@logical_errors()
def bind_project_output(paths, project, output):
    """Validate and probe one project's new directory without restarting workers."""
    from spectrumagent.storage.workspaces import project_directory
    guard = for_database(paths.database)
    target = project_directory(output, project)
    with guard.lock:
        if any(owner != project and (target.is_relative_to(root) or root.is_relative_to(target))
               for owner, root in guard.project_outputs.items()):
            raise DataError('OUTPUT_ROOT_CONFLICT', '项目文件夹不能与其他项目文件夹相互包含')
        if any(target.is_relative_to(source) or source.is_relative_to(target) for source in guard.sources):
            raise DataError('WRITE_TO_SOURCE_DENIED', '项目目录不得与数据源目录重叠')
        previous = guard.project_outputs.get(project)
        guard.project_outputs[project] = target
        try:
            guard._check_source_overlap()
            # Explicit settings bootstrap: authorize this root before creating it.
            approved = guard._resolve(target, 'PROJECT_ROOT_CREATE', startup=True)
            io_path(approved).mkdir(parents=True, exist_ok=True)
            probe = target / ('.write-guard-' + uuid4().hex)
            stream = io_path(guard.resolve_write(probe, kind='PROJECT_ROOT_PROBE')).open('xb')
            try:
                with stream:
                    stream.write(b'project')
            except BaseException:
                discard_uncommitted(probe)
                raise
            io_path(guard.resolve_delete(probe)).unlink(missing_ok=True)
        except BaseException:
            if previous is None:
                guard.project_outputs.pop(project, None)
            else:
                guard.project_outputs[project] = previous
            raise
    return target


def for_database(database):
    from backend.paths import AppPaths
    database = Path(database).resolve()
    root = database.parent.parent if database.parent.name == 'db' else database.parent
    key = root.resolve()
    guard = _guards.get(key)
    if guard is None:
        AppPaths(root).create_directories()
        guard = _guards[key]
    return guard


def _guard_for(path):
    try:
        target = resolved_path(path)
    except (OSError, ValueError, RuntimeError):
        if _current is not None:
            return _current  # Let _resolve record the invalid-path DENY.
        raise DataError('STORAGE_SELF_CHECK_FAILED', '存储未初始化，已拒绝写任务')
    with _registration_lock:
        matches = [(len(root.parts), guard) for guard in _guards.values()
                   for root in (guard.root, guard.output_root, guard.archive_root, *guard.project_outputs.values()) if root is not None and target.is_relative_to(root)]
        guard = max(matches, key=lambda item: item[0])[1] if matches else _current
    if guard is None:
        raise DataError('STORAGE_SELF_CHECK_FAILED', '存储未初始化，已拒绝写任务')
    return guard


def resolve_write(path, *, kind):
    return _guard_for(path).resolve_write(path, kind=kind)


def resolve_delete(path):
    return _guard_for(path).resolve_delete(path)


def mkdir(path, *, parents=False, exist_ok=False):
    with logical_errors():
        return io_path(resolve_write(path, kind='MKDIR')).mkdir(parents=parents, exist_ok=exist_ok)


def unlink(path, *, missing_ok=False):
    with logical_errors():
        return io_path(resolve_delete(path)).unlink(missing_ok=missing_ok)


def rmtree(path):
    return shutil.rmtree(resolve_delete(path))


def replace(source, destination, *, exclusive=False):
    # Windows may briefly deny a freshly written snapshot's directory rename,
    # even after all its files are closed. Keep the move atomic: one short retry,
    # no copy/delete fallback, permission changes or garbage-collection workaround.
    for attempt in range(2):
        source_path = io_path(resolve_delete(source))
        destination_path = io_path(resolve_write(destination, kind='RENAME_DESTINATION'))
        try:
            if exclusive:
                # Windows rename fails atomically if the destination already exists.
                if os.name != 'nt':
                    if source_path.is_file():
                        os.link(source_path, destination_path)
                        return source_path.unlink()
                    if destination_path.exists():
                        raise FileExistsError(destination_path)
                with logical_errors():
                    return os.rename(source_path, destination_path)
            with logical_errors():
                return os.replace(source_path, destination_path)
        except OSError as error:
            if attempt or os.name != 'nt' or getattr(error, 'winerror', None) not in {5, 32, 33}:
                raise
            sleep(.1)


def discard_uncommitted(path):
    """Best effort only during rollback. Never replace the primary failure."""
    try:
        unlink(path, missing_ok=True)
    except Exception:
        logging.getLogger(__name__).warning('ARTIFACT_CLEANUP_FAILED')


@contextmanager
def atomic_output(path, *, kind, encoding=None, newline=None, exclusive=False, attempts=1):
    """Stage in the authorized destination directory. Own a name only after open('x')."""
    if attempts < 1:
        raise ValueError('at least one publication attempt is required')
    target = resolve_write(path, kind=kind)
    if exclusive and target != resolved_path(Path(path).parent) / Path(path).name:
        raise FileExistsError(path)
    with logical_errors():
        for _ in range(16):
            temporary = target.with_name('.' + uuid4().hex[:12] + '.tmp')
            if temporary == target or resolve_write(temporary, kind=kind) != temporary:
                continue
            try:
                stream = io_path(temporary).open('x' if encoding else 'xb', encoding=encoding, newline=newline)
            except FileExistsError:
                continue
            break
        else:
            raise FileExistsError('无法创建独占临时文件')
        try:
            try:
                yield stream
            except BaseException:
                try:
                    stream.close()
                except Exception:
                    pass
                raise
            stream.close()
            for attempt in range(attempts):
                try:
                    if exclusive:
                        replace(temporary, target, exclusive=True)
                    else:
                        replace(temporary, target)
                    return
                except PermissionError as error:
                    if getattr(error, 'winerror', None) not in (5, 32, 33) or attempt + 1 == attempts:
                        raise
                    sleep(.01 * (attempt + 1))
        except BaseException:
            discard_uncommitted(temporary)
            raise


@contextmanager
def temporary_directory(*, prefix='', dir=None):
    parent = Path(dir or tempfile.gettempdir())
    path = parent / (prefix + uuid4().hex)
    mkdir(path)
    try:
        yield str(path)
    finally:
        rmtree(path)
