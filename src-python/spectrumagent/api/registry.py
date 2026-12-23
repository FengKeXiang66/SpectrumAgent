"""Reference-only SQLite ledger, with atomic batches and persisted default raw."""
from spectrumagent.storage import guard as storage
from collections import Counter
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
from typing import Literal
from uuid import uuid4

from pydantic import TypeAdapter

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.migrations import migrate
from spectrumagent.agent.migrations import migrate as migrate_agent
from spectrumagent.modeling.migrations import migrate as migrate_modeling
from spectrumagent.dataset_version.migrations import migrate as migrate_dataset_versions

from spectrumagent.data import DataError, SpectrumDataSet
from spectrumagent.data.readers import BinaryReader, FallbackEnviReader, open_envi
from spectrumagent.data.readers.header import EXTENSIONS, classic, key_name, read_text
from spectrumagent.data.readers.binary import json_object
from spectrumagent.data.readers.measurement import legacy_metadata
from .measurements import apply_declaration
from .schemas import DatasetRecord, ImportReceipt, ImportResponse, ImportSummary
from .relink import source_signature

_DATASET = TypeAdapter(SpectrumDataSet)


def stored_view(dataset, declaration):
    # Only update the response object, after any ledger writes are complete.
    dataset.metadata.update(legacy_metadata(dataset.metadata))
    apply_declaration(dataset, declaration)
    return dataset


def safe_name(value):
    """A display label may contain a relative filename; never expose directories."""
    value = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    value = re.sub(r"[\x00-\x1f\x7f:]", " ", value).strip()
    value = re.sub(r"\.(?:hdr|img|spe|mat)\b", "", value, flags=re.I)
    return value[:160] or "未命名数据集"


def display_names(rows):
    """Resolve labels in ledger order without changing persisted dataset names."""
    rows = [(identifier, safe_name(name), raw) for identifier, name, raw in rows]
    counts = Counter(name for _, name, _ in rows)
    # Reserve unique base names so a generated suffix cannot steal one.
    used = {name for _, name, _ in rows if counts[name] == 1}
    next_suffix = {}
    result = {}
    for identifier, name, raw in rows:
        if counts[name] == 1:
            result[identifier] = name
            continue
        mode = "原始 DN" if raw else "数值缩放"
        key = (name, mode)
        index = next_suffix.get(key, 1)
        label = f"{name}（{mode}）" if index == 1 else f"{name}（{mode} #{index}）"
        while label in used:
            index += 1
            label = f"{name}（{mode} #{index}）"
        next_suffix[key] = index + 1
        result[identifier] = label
        used.add(label)
    return result


def absolute(value: str) -> Path:
    try:
        path = Path(value)
        if not path.is_absolute() or "\0" in value:
            raise ValueError("absolute path required")
        return path.resolve()
    except (ValueError, OSError) as exc:
        raise DataError("INVALID_PATH", "必须提供有效绝对路径", path=value) from exc


def read_header(path: Path, data_path=None, *, raw=False):
    if path.suffix.lower() == ".hdr":
        return open_envi(path, data_path, raw=raw)
    try:
        return BinaryReader().open(data_path, path, raw=raw)
    except DataError as error:
        if path.suffix.lower() == ".json" and error.code == "HEADER_INVALID":
            return FallbackEnviReader().open(path, data_path, raw=raw)
        raise


def candidates(root: Path):
    if root.is_file():
        if root.suffix.lower() in (".hdr", ".json", ".txt"):
            return [root]
        for ext in (".hdr", ".json", ".txt"):
            for sibling in (root.with_suffix(ext), Path(str(root) + ext)):
                if sibling.is_file():
                    return [sibling]
        raise DataError("FILE_NOT_FOUND", "数据文件没有伴随头", path=str(root))
    if not root.is_dir():
        raise DataError("FILE_NOT_FOUND", "文件或目录不存在", path=str(root))
    paths = []
    # os.walk's onerror is mandatory: inaccessible branches must not disappear.
    def failed(error):
        raise DataError("DIRECTORY_UNREADABLE", "无法遍历目录", path=str(error.filename)) from error
    for directory, _, names in os.walk(root, onerror=failed, followlinks=False):
        for name in sorted(names):
            path = Path(directory) / name
            if path.suffix.lower() == ".hdr":
                paths.append(path)
            elif path.suffix.lower() in (".json", ".txt"):
                # Ignore unrelated README/config text; broken associated headers
                # are still candidates and contribute to the batch error list.
                sibling = any(Path(str(path.with_suffix("")) + ext).is_file() for ext in EXTENSIONS)
                try:
                    text = read_text(path)
                except DataError:
                    if sibling:
                        paths.append(path)
                    continue
                marked = re.search(r"(?i)(samples|lines|bands|data[ _]*type|data[ _]*file)\s*[\"']?\s*[:=]", text)
                if sibling or marked:
                    paths.append(path)
    return sorted({p.resolve() for p in paths})


class DatasetRegistry:
    def __init__(self, database: Path):
        self.database = database
        self.lock = RLock()
        self.storage_guard = storage.for_database(database)
        storage.mkdir(database.parent, parents=True, exist_ok=True)
        with connect_database(database) as db:
            db.execute("CREATE TABLE IF NOT EXISTS dataset_registry (id TEXT PRIMARY KEY, header_key TEXT NOT NULL, raw INTEGER NOT NULL, payload TEXT NOT NULL, UNIQUE(header_key,raw))")
            migrate(db)
            migrate_agent(db)
            migrate_modeling(db)
            migrate_dataset_versions(db)
            db.execute("CREATE INDEX IF NOT EXISTS dataset_catalog_by_project ON dataset_registry(project_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_source_signature (
                cube_id TEXT PRIMARY KEY REFERENCES dataset_registry(id) ON DELETE CASCADE,
                signature TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_measurement (
                cube_id TEXT PRIMARY KEY REFERENCES dataset_registry(id) ON DELETE CASCADE,
                revision INTEGER NOT NULL, header_key TEXT NOT NULL, payload TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_band_selection (
                cube_id TEXT PRIMARY KEY REFERENCES dataset_registry(id) ON DELETE CASCADE,
                revision INTEGER NOT NULL, source_hash TEXT NOT NULL, axis_hash TEXT NOT NULL,
                indices TEXT NOT NULL)""")
        from backend.paths import AppPaths
        from spectrumagent.storage.recycle import RecycleStore
        self.recycle = RecycleStore(self, AppPaths(self.storage_guard.root))

    def import_path(self, value: str, *, raw=False, data_path=None, confirm_new=False,
                    result: Literal['full', 'batch', 'receipt'] = 'full'):
        with connect_database(self.database) as db:
            projects.require_project(db, projects.current(db))
        self.recycle.coordinator.check()
        root = absolute(value)
        if data_path is not None:
            data_path = absolute(data_path)
            if root.is_dir():
                raise DataError("INVALID_IMPORT", "目录导入不接受单个data_path覆盖")
        headers = candidates(root)
        if not headers:
            raise DataError("EMPTY_DIRECTORY", "目录中没有可关联的数据头", path=str(root))
        prepared, errors = [], []
        names = Counter(path.stem for path in headers)
        for path in headers:
            try:
                explicit = data_path or (root if root.is_file() and root != path else None)
                ds = read_header(path, explicit, raw=raw)
                if names[path.stem] > 1:
                    name = path.relative_to(root).as_posix() if root.is_dir() else f"{path.parent.name}/{path.name}"
                    ds = replace(ds, name=name)
                # The two metadata-only paths must not hold a Spectral file
                # handle and mapping for every entry until the batch is freed.
                if result != 'full':
                    ds = replace(ds)
                prepared.append((os.path.normcase(str(path.resolve())), ds))
            except DataError as error:
                errors.append({"path": str(path), **error.as_dict()})
        if errors:
            raise DataError("IMPORT_BATCH_INVALID", "整批导入未登记；请修复所有无效项", items=errors)
        source_directories = ({root} if root.is_dir() else set())
        for _, dataset in prepared:
            source_directories.update((Path(dataset.header_path).parent, Path(dataset.data_path).parent))
        self.storage_guard.add_sources(source_directories)
        with self.lock:
            planned = self._import_preflight(prepared, raw, confirm_new)
            signatures = {key: source_signature(dataset) for key, dataset in prepared if not planned[key]}
            return self._import_batch(prepared, raw, confirm_new, planned, signatures, result)

    @staticmethod
    def _import_conflict(code, detail):
        error = DataError(code, detail)
        error.status_code = 409
        return error

    def _import_preflight(self, prepared, raw, confirm_new):
        """Plan every key from one read snapshot before any batch mutation."""
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            return self._import_decisions(db, prepared, raw, confirm_new)

    def _import_decisions(self, db, prepared, raw, confirm_new, planned=None):
        decisions = {}
        for key, _ in prepared:
            self.recycle.coordinator.check(key=(key, int(raw)))
            active = db.execute('SELECT id,payload FROM dataset_registry WHERE header_key=? AND raw=?',
                                (key, int(raw))).fetchone()
            # Permanent deletion leaves no recycle-bin key behind, so an absent
            # active row is always a first import. Only the confirmed-race case
            # still needs a structured 409.
            if active and confirm_new is True and planned is not None and planned[key] is None:
                raise self._import_conflict('REIMPORT_ACTIVE_EXISTS',
                    '确认后该路径已出现活跃数据集，请重新查看已有数据集并决策')
            if active:
                projects.require(db, 'cube', active[0])
            decisions[key] = active
        return decisions

    def _insert_dataset(self, db, key, dataset, raw):
        # Recheck immediately before INSERT, including confirmed imports. A unique
        # conflict must remain a decision error rather than silently reusing an id.
        if db.execute('SELECT 1 FROM dataset_registry WHERE header_key=? AND raw=?', (key, int(raw))).fetchone():
            raise self._import_conflict('REIMPORT_ACTIVE_EXISTS', '该路径已有活跃记录，请重新查看并决策')
        identifier = str(uuid4())
        project_id = projects.require_project(db, projects.current(db))
        try:
            db.execute('INSERT INTO dataset_registry (id,header_key,raw,payload,project_id) VALUES (?,?,?,?,?)',
                       (identifier, key, int(raw), json.dumps(dataset.as_dict(), ensure_ascii=False), project_id))
        except sqlite3.IntegrityError as error:
            code = ('REIMPORT_ACTIVE_EXISTS' if 'UNIQUE constraint failed' in str(error)
                    or getattr(error, 'sqlite_errorname', '') in ('SQLITE_CONSTRAINT_UNIQUE', 'SQLITE_CONSTRAINT_PRIMARYKEY')
                    else 'IMPORT_CONFLICT')
            raise self._import_conflict(code, '导入约束冲突，整批未登记；请重新查看活跃数据集并决策') from error
        return identifier

    def _import_batch(self, prepared, raw, confirm_new, planned, signatures, result):
        records = []
        with connect_database(self.database, timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            decisions = self._import_decisions(db, prepared, raw, confirm_new, planned)
            for key, dataset in prepared:
                row = decisions[key]
                if row:
                    stored = _DATASET.validate_json(row[1])
                    if stored.name != dataset.name:
                        stored = replace(stored, name=dataset.name)
                        db.execute("UPDATE dataset_registry SET payload=? WHERE id=?", (json.dumps(stored.as_dict(), ensure_ascii=False), row[0]))
                    records.append((row[0], stored, True))
                else:
                    if key not in signatures:
                        raise self._import_conflict('IMPORT_CONFLICT', '原记录已变化，请重新导入')
                    identifier = self._insert_dataset(db, key, dataset, raw)
                    db.execute('INSERT INTO dataset_source_signature VALUES (?,?)', (identifier, signatures[key]))
                    records.append((identifier, dataset, False))
            # Desktop imports refresh the paginated catalog once after the last
            # file. No need to validate/serialize every prior cube for each file.
            if result == 'receipt':
                return ImportReceipt(datasets=[{'id': identifier, 'existing': existing}
                                               for identifier, _, existing in records])
            if result == 'batch':
                names = display_names(self._labels(db))
            else:
                rows = db.execute("SELECT id,payload,raw FROM dataset_registry WHERE project_id=? ORDER BY rowid", (projects.current(db),)).fetchall()
                names = display_names((identifier, json.loads(payload).get("name"), mode)
                                      for identifier, payload, mode in rows)
            declarations = {cube: (revision, key, payload) for cube, revision, key, payload in db.execute(
                'SELECT m.cube_id,m.revision,m.header_key,m.payload FROM dataset_measurement m '
                'JOIN dataset_registry d ON d.id=m.cube_id WHERE d.project_id=?', (projects.current(db),))}
            records = [DatasetRecord(id=identifier, dataset=stored_view(dataset, declarations.get(identifier)), existing=existing,
                                     display_name=names[identifier])
                       for identifier, dataset, existing in records]
            if result == 'batch':
                return records
            batch_records = {str(record.id): record for record in records}
            all_records = [batch_records.get(identifier) or DatasetRecord(id=identifier,
                                         dataset=stored_view(_DATASET.validate_json(payload), declarations.get(identifier)),
                                         existing=True, display_name=names[identifier])
                           for identifier, payload, _ in rows]
        existing = sum(r.existing for r in records)
        return ImportResponse(datasets=records, all_datasets=all_records,
                              summary=ImportSummary(total=len(records), imported=len(records)-existing, existing=existing))

    def _lookup(self, identifier, db=None):
        if db is None:
            with connect_database(self.database) as connection:
                connection.execute('BEGIN')
                return self._lookup(identifier, connection)
        cube = str(identifier)
        projects.require(db, 'cube', cube)
        self.recycle.coordinator.check(cube)
        row = db.execute("""SELECT d.payload,d.raw,m.revision,m.header_key,m.payload
            FROM dataset_registry d LEFT JOIN dataset_measurement m ON m.cube_id=d.id
            WHERE d.id=? AND d.project_id=?""", (cube, projects.current(db))).fetchone()
        if row is None:
            raise DataError("DATASET_NOT_FOUND", "数据集不存在", id=str(identifier))
        return _DATASET.validate_json(row[0]), bool(row[1]), row[2:] if row[2] is not None else None

    def get(self, identifier):
        stored, raw, declaration = self._lookup(identifier)
        return stored_view(stored, declaration), raw

    @staticmethod
    def _labels(db):
        return db.execute("SELECT id,CASE WHEN json_valid(payload) THEN json_extract(payload,'$.name') END,raw "
                          "FROM dataset_registry WHERE project_id=? ORDER BY rowid",
                          (projects.current(db),)).fetchall()

    def display_names(self):
        with connect_database(self.database) as db:
            rows = self._labels(db)
        return display_names(rows)

    def open_record(self, identifier):
        """Read one consistent ledger snapshot, then verify only the selected source."""
        cube = str(identifier)
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            dataset, raw, declaration = self._lookup(identifier, db)
            labels = self._labels(db)
        current = self._read_stored(dataset, raw)
        apply_declaration(current, declaration)
        dataset = replace(dataset, metadata=current.metadata)
        return DatasetRecord(id=identifier, dataset=dataset, existing=True, display_name=display_names(labels)[cube])

    def record(self, identifier):
        dataset, _ = self.get(identifier)
        return DatasetRecord(id=identifier, dataset=dataset, existing=True,
                             display_name=self.display_names()[str(identifier)])

    def readable(self, identifier, raw=None, *, db=None):
        stored, default, declaration = self._lookup(identifier, db)
        mode = default if raw is None else raw
        current = self._read_stored(stored, mode)
        apply_declaration(current, declaration)
        return current, mode

    @staticmethod
    def _read_stored(stored, mode):
        """Validate the exact ledger snapshot supplied by the caller."""
        try:
            current = read_header(Path(stored.header_path), Path(stored.data_path), raw=mode)
        except DataError as error:
            context = dict(error.payload.context)
            context.pop("source_error", None)
            context.pop("source_detail", None)
            raise DataError("SOURCE_CHANGED", "已登记数据集的源文件不可用",
                            source_error=error.code, source_detail=error.payload.detail,
                            **context) from error
        for field in ("shape", "dtype", "interleave", "wavelengths", "fwhm"):
            if getattr(current, field) != getattr(stored, field):
                raise DataError("SOURCE_CHANGED", "源元数据与登记记录不一致", field=field)
        return current

    @staticmethod
    def source_status(payload, raw, cache, header_key):
        """One ledger snapshot, no pixel reads beyond the two readability probes.

        The caller owns the cache for one read transaction. The stamp is a
        change detector for read projections, never a publication proof.
        """
        try:
            stored = _DATASET.validate_json(payload)
        except (ValueError, TypeError):
            return False, '登记信息无效', (), None
        if Path(header_key) != Path(stored.header_path):
            return False, '登记路径与头文件不一致', (), stored
        paths = Path(stored.header_path), Path(stored.data_path)
        key = (paths, bool(raw), stored.shape, stored.dtype, stored.interleave,
               tuple(stored.wavelengths), tuple(stored.fwhm or ()))
        if key in cache:
            return (*cache[key], stored)
        try:
            _, before = DatasetRegistry._probe(stored, bool(raw))
            result = True, None, before
        except DataError as error:
            reason = ('源元数据与登记记录不一致' if 'field' in error.payload.context
                      else '头文件或配套数据不可用，请核对路径、读取权限、格式和长度')
            result = False, reason, ()
        cache[key] = result
        return (*result, stored)

    @staticmethod
    def _probe(stored, raw):
        from spectrumagent.annotation.folders import stamp
        paths = Path(stored.header_path), Path(stored.data_path)
        try:
            if any(not p.is_absolute() or '..' in p.parts or not p.is_file()
                   or any(q.is_symlink() or q.is_junction() for q in (p, *p.parents))
                   or p.resolve(strict=True) != p for p in paths):
                raise OSError()
            before = tuple(stamp(p) for p in paths)
            current = DatasetRegistry._read_stored(stored, raw)
            if (Path(current.header_path), Path(current.data_path)) != paths:
                raise OSError()
            with paths[1].open('rb') as stream:
                if not stream.read(1):
                    raise OSError()
                stream.seek(-1, 2)
                if not stream.read(1):
                    raise OSError()
            if before != tuple(stamp(p) for p in paths):
                raise OSError()
            return current, before
        except (OSError, ValueError, RuntimeError, OverflowError) as exc:
            raise DataError('SOURCE_CHANGED','登记源文件不可用或检查期间发生变化') from exc

    def source_baseline(self, identifier, *, raw=None):
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            stored, default, declaration = self._lookup(identifier, db)
            key = db.execute('SELECT header_key FROM dataset_registry WHERE id=?',(str(identifier),)).fetchone()[0]
        if Path(key) != Path(stored.header_path):
            raise DataError('SOURCE_CHANGED', '登记路径与头文件不一致')
        current, before = self._probe(stored, default if raw is None else raw)
        apply_declaration(current, declaration)
        return before

    def catalog(self, *, limit=100, offset=0):
        self.recycle.coordinator.check()
        with connect_database(self.database) as db:
            db.execute('BEGIN')  # Names, count and page share one WAL read snapshot.
            labels = self._labels(db)
            rows = db.execute('SELECT id,payload,raw,header_key FROM dataset_registry WHERE project_id=? ORDER BY rowid LIMIT ? OFFSET ?',
                              (projects.current(db), limit, offset)).fetchall()
            page_ids = [row[0] for row in rows]
            placeholders = ','.join('?' for _ in rows)
            annotation_states = {r[0] for r in db.execute(
                f'SELECT c.cube_id FROM annotation_confirmation_state c JOIN annotation_draft d '
                f'ON c.cube_id=d.cube_id AND d.revision=c.draft_revision WHERE c.cube_id IN ({placeholders}) '
                'AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)', page_ids)}
            ready = set()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='current_run_input'").fetchone():
                from spectrumagent.preprocess.current import changed_runs
                candidates = {row[1]:row[0] for row in db.execute(f'''SELECT p.cube_id,p.id FROM preprocess_run p
                    JOIN current_run_input i ON i.run_id=p.id
                    JOIN annotation_confirmation_state c ON c.annotation_version_id=p.annotation_version_id
                    JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
                    JOIN preprocess_recipe_version v ON v.id=p.recipe_version_id
                    JOIN recipe_pipeline_hash h ON h.recipe_version_id=v.id
                    WHERE p.cube_id IN ({placeholders}) AND p.status='succeeded' AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id) AND i.annotation_digest=c.document_sha256 AND i.recipe_digest=h.sha256
                    AND v.version_no=(SELECT MAX(n.version_no) FROM preprocess_recipe_version n WHERE n.recipe_id=v.recipe_id)
                    AND p.id=(SELECT n.id FROM preprocess_run n WHERE n.cube_id=p.cube_id AND n.status='succeeded' ORDER BY n.created_at DESC,n.id DESC LIMIT 1)''', page_ids)}
                stale = changed_runs(db,candidates)
                ready = {cube for run,cube in candidates.items() if run not in stale}
        names = display_names(labels)
        records, checked = [], {}
        for identifier, payload, raw, key in rows:
            available, reason, _, dataset = self.source_status(payload, raw, checked, key)
            records.append({'id': identifier, 'display_name': names[identifier], 'shape': dataset.shape if dataset else (0,0,0),
                            'wavelength_range': [min(dataset.wavelengths), max(dataset.wavelengths)]
                            if dataset and dataset.wavelengths else None, 'raw': bool(raw),
                            'source_path': dataset.header_path if dataset else '', 'available': available,
                            'availability_reason': reason,
                            'workflow_status': 'ready' if identifier in ready else 'need_preprocess' if identifier in annotation_states else 'need_annotation'})
        return {'datasets': records, 'total': len(labels), 'limit': limit, 'offset': offset}
