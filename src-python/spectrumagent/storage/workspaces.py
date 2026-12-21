"""Project directories and portable, credential-free conversation snapshots.

The local SQLite index remains the application's transactional working index.
Numerical products live directly in the chosen project directory; committed
conversation and annotation state is also published there as readable JSON.
"""
from contextlib import closing
import base64
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import sqlite3
import shutil
from threading import RLock
from uuid import UUID, uuid4

from spectrumagent.data import DataError

_locks = tuple(RLock() for _ in range(16))


def project_directory(output, project):
    return Path(output).resolve() / str(UUID(str(project)))


def product_root(paths):
    # No guarded DB channel here: path resolution is also used inside DB writes.
    from spectrumagent.storage.guard import _guards
    from spectrumagent.projects import _identity
    guard = _guards.get(Path(paths.root).resolve())
    if guard is None or not guard.project_outputs:
        return paths.root
    project = _identity.get()
    if project is None and paths.database.is_file():
        with closing(sqlite3.connect(paths.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_project'").fetchone():
                row = db.execute('SELECT project_id FROM desktop_project WHERE singleton=1').fetchone()
                project = row[0] if row else None
    return guard.project_outputs.get(project, paths.root)


class ProjectionError(ValueError):
    """A projection failure without logging the contents of the user's state."""

    def __init__(self, path, field, value_type, reason):
        self.path, self.field, self.value_type = path, field, value_type
        super().__init__(f'{path}；字段 {field}；类型 {value_type}；{reason}')


def projection_value(value, path, field='$'):
    # SQLite BLOBs (notably compressed SAM masks) are legitimate state, not
    # strings. Preserve their exact bytes with an explicit, verifiable encoding.
    if isinstance(value, bytes):
        return dict(kind='sqlite_blob', encoding='base64',
                    data=base64.b64encode(value).decode('ascii'),
                    size_bytes=len(value), sha256=sha256(value).hexdigest())
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ProjectionError(path, field, 'float', '非有限数不能写入 JSON')
        return value
    if type(value) is list:
        return [projection_value(item, path, f'{field}[{i}]') for i, item in enumerate(value)]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: projection_value(item, path, f'{field}.{key}') for key, item in value.items()}
    raise ProjectionError(path, field, type(value).__name__, '不支持的 JSON 字段类型')


def atomic_json(path, value):
    from spectrumagent.storage import guard as storage
    text = json.dumps(projection_value(value, path), ensure_ascii=False, allow_nan=False, indent=2)
    storage.mkdir(path.parent, parents=True, exist_ok=True)
    if path.is_file() and path.read_text(encoding='utf-8') == text:
        return
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    try:
        storage.resolve_write(temporary, kind='PROJECT_STATE').write_text(
            text, encoding='utf-8')
        storage.replace(temporary, path)
    finally:
        if temporary.exists():
            storage.unlink(temporary)


def record_projection_error(guard, project, root, error):
    target = getattr(error, 'path', None) or getattr(error, 'filename', None) or root
    detail = str(error) if isinstance(error, ProjectionError) else f'{target}（{type(error).__name__}）'
    if isinstance(error, OSError):
        detail += f'；系统错误 {error.winerror if hasattr(error, "winerror") else error.errno}'
    guard.project_save_errors[project] = (
        '上下文同步失败，本机 SQLite 记录已保留；项目目录 JSON 投影未完成：' + detail +
        '。请检查错误字段或指定目录后重试；未切换保存位置。')
    logging.getLogger(__name__).error('PROJECT_STATE_SYNC_FAILED project=%s target=%s field=%s value_type=%s error_type=%s',
        project, target, getattr(error, 'field', None), getattr(error, 'value_type', None), type(error).__name__)


def migrate_products(paths, project, old, target, *, legacy_output=None):
    """Copy only this project's owned products; retain the old location as backup."""
    from spectrumagent.storage import guard as storage
    sources = []
    if old is not None:
        if old == target:
            return
        if not old.is_dir():
            raise DataError('OUTPUT_ROOT_UNAVAILABLE', '原项目目录不可用，无法复制已有产物；请恢复目录连接后修改保存位置')
        if old.is_relative_to(target) or target.is_relative_to(old):
            raise DataError('INVALID_REQUEST', '新旧项目目录不能相互包含')
        sources.append((old, target))
    else:
        with closing(sqlite3.connect(paths.database)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cubes = [r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=?', (project,))] if 'dataset_registry' in tables else []
            for cube in cubes:
                for category in ('annotations', 'preprocessed', 'exports', 'cache/segmentations/v1'):
                    sources.append((paths.root/category/cube, target/category/cube))
                if legacy_output is not None:
                    sources.append((Path(legacy_output)/project/cube, target/'preprocessed'/project/cube))
            if 'project_resource' in tables:
                for kind, identifier in db.execute('SELECT kind,resource_id FROM project_resource WHERE project_id=?', (project,)):
                    if kind in ('experiment', 'study'):
                        suffix = Path('studies')/identifier if kind == 'study' else Path(identifier)
                        sources.append((paths.credential_root/'experiments'/suffix, target/'experiments'/suffix))
            default = db.execute("SELECT id FROM project WHERE name='默认项目' ORDER BY created_at,id LIMIT 1").fetchone()
            if default and default[0] == project:
                foreign = {r[0] for r in db.execute("SELECT resource_id FROM project_resource WHERE kind='experiment' AND project_id<>?", (project,))} if 'project_resource' in tables else set()
                for folder in (paths.credential_root/'experiments').glob('*'):
                    if folder.name != 'studies' and folder.is_dir() and folder.name not in foreign:
                        sources.append((folder, target/'experiments'/folder.name))
            if 'experiment_group_split' in tables:
                for (raw,) in db.execute('SELECT document FROM experiment_group_split d JOIN agent_session s ON s.id=d.session_id WHERE s.project_id=?', (project,)):
                    document = json.loads(raw)
                    for key in ('id','saved_id'):
                        if document.get(key):
                            identifier = str(UUID(document[key]))
                            sources.append((paths.root/'exports'/'split-plans'/(identifier+'.json'), target/'exports'/'split-plans'/(identifier+'.json')))
            # Spectral tables created before a project output was configured
            # remain NPZ/JSON byte-for-byte. This is location migration only,
            # never a startup/first-read format conversion or record backfill.
            from spectrumagent.exports.common import safe_path
            for table, prefix in (('spectral_table','spectra'),('spectral_table_run','spectra/runs')):
                if table not in tables:
                    continue
                for identifier, raw in db.execute(f'SELECT id,document FROM "{table}" WHERE project_id=?',(project,)):
                    relative=prefix+'/'+str(UUID(identifier))
                    sources.append((safe_path(paths.root,relative),safe_path(target,relative)))
            # Generated training inputs and replay products referenced by a
            # project's durable drafts belong to that project too.
            def referenced(value):
                if isinstance(value, dict):
                    for item in value.values():
                        yield from referenced(item)
                elif isinstance(value, list):
                    for item in value:
                        yield from referenced(item)
                elif isinstance(value, str):
                    try:
                        suffix = Path(value).relative_to(paths.root/'exports')
                        if len(suffix.parts) >= 2 and suffix.parts[0] in ('workspace-training','center-replays'):
                            yield Path(*suffix.parts[:2])
                    except ValueError:
                        pass
            if 'agent_session' in tables:
                for table in tables:
                    columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
                    owner = 'session_id' if 'session_id' in columns else None
                    if owner:
                        for row in db.execute(f'SELECT d.* FROM "{table}" d JOIN agent_session s ON s.id=d.session_id WHERE s.project_id=?', (project,)):
                            for raw in row:
                                if not isinstance(raw, str):
                                    continue
                                try:
                                    for suffix in referenced(json.loads(raw)):
                                        sources.append((paths.root/'exports'/suffix, target/'exports'/suffix))
                                except (ValueError, TypeError):
                                    continue
            # Startup also preserves trashed projects. Use persisted ownership
            # directly; public-resource access correctly rejects those projects.
            if 'training_run' in tables:
                for identifier, raw in db.execute('SELECT id,cube_ids FROM training_run'):
                    members = json.loads(raw)
                    if members and all(cube in cubes for cube in members):
                        sources.append((paths.root/'models'/identifier, target/'models'/identifier))
            if 'inference_run' in tables:
                for (identifier,) in db.execute('''SELECT r.id FROM inference_run r JOIN dataset_registry d ON d.id=r.cube_id
                    WHERE d.project_id=?''', (project,)):
                    sources.append((paths.root/'inferences'/identifier, target/'inferences'/identifier))
            sources.append((paths.root/'projects'/project/'projection.json', target/'projection.json'))
    for source, destination in sources:
        if not source.exists():
            continue
        files = source.rglob('*') if source.is_dir() else [source]
        for item in files:
            if item.is_symlink() or item.is_junction():
                raise DataError('INVALID_REQUEST', '项目迁移不支持符号链接，请使用实际保存目录')
            if not item.is_file():
                continue
            dest = destination/item.relative_to(source) if source.is_dir() else destination
            storage.mkdir(dest.parent, parents=True, exist_ok=True)
            if dest.exists():
                from spectrumagent.preprocess.run import file_sha256
                if file_sha256(item) != file_sha256(dest):
                    raise DataError('PROJECT_PATH_NOT_EMPTY', '目标项目目录包含不同内容，请选择其他位置')
                continue
            temporary = dest.with_name('.' + dest.name + '.' + uuid4().hex + '.tmp')
            try:
                shutil.copyfile(item, storage.resolve_write(temporary, kind='PROJECT_MIGRATE'))
                storage.replace(temporary, dest)
            finally:
                if temporary.exists():
                    storage.unlink(temporary)


def persist(database, *, projects=None, strict=True):
    """Publish committed project metadata and complete per-chat execution context."""
    from spectrumagent.storage.guard import for_database
    guard = for_database(database)
    if not guard.project_outputs:
        return
    with _locks[hash(str(database)) % len(_locks)], closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0]: {col[1] for col in db.execute('PRAGMA table_info("' + row[0] + '")')}
                  for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if 'agent_session' not in tables:
            return
        db.execute('BEGIN')
        for project, root in tuple(guard.project_outputs.items()):
            if projects is not None and project not in projects:
                continue
            try:
                _persist_project(db, project, root, tables)
                guard.project_save_errors.pop(project, None)
            except (OSError, ValueError, TypeError, sqlite3.Error, DataError) as error:
                record_projection_error(guard, project, root, error)
                if strict:
                    raise


def _persist_project(db, project, root, tables):
    info = db.execute('SELECT * FROM project WHERE id=?', (project,)).fetchone()
    if info is None:
        return
    metadata = {}
    action_tables = {'operator_action_card','operator_action','operator_action_member','operator_action_event',
                     'business_operation_intent','business_operation_event'}
    for table, columns in tables.items():
        # Candidate masks, mutable documents and commit journals stay in SQLite.
        if table in action_tables or table in {'annotation_auto_job', 'annotation_contour_cache', 'folder_batch', 'folder_item', 'annotation_draft',
                'folder_mapping', 'folder_expectation',
                'annotation_standard_version', 'annotation_reference_round', 'annotation_reference_proof', 'annotation_reference_usage',
                'annotation_reference_identity', 'annotation_reference_audit',
                'annotation_publication', 'annotation_save_item', 'annotation_review_open'}:
            continue  # Full intents/events belong in actions/<UUID>, not chats.
        if 'project_id' in columns and table != 'agent_session':
            metadata[table] = [dict(row) for row in db.execute(f'SELECT * FROM "{table}" WHERE project_id=?', (project,))]
        elif 'cube_id' in columns and 'dataset_registry' in tables:
            metadata[table] = [dict(row) for row in db.execute(f'SELECT * FROM "{table}" WHERE cube_id IN (SELECT id FROM dataset_registry WHERE project_id=?)', (project,))]
    atomic_json(root / 'project.json', {'schema_version': 1, 'project': dict(info), 'state': metadata,
                'layout': {'shared_products': '.', 'conversations': 'conversations/<session_id>/context.json'}})
    for session in db.execute('SELECT * FROM agent_session WHERE project_id=?', (project,)):
        state = {}
        for table, columns in tables.items():
            if table in action_tables:
                continue
            if table in {'csv_publication','csv_intake_source','csv_user_operation'}:
                continue  # CSV authority/authorization stays out of chats.
            owner = 'session_id' if 'session_id' in columns else 'owner_session_id' if 'owner_session_id' in columns else None
            if owner:
                state[table] = [dict(row) for row in db.execute(f'SELECT * FROM "{table}" WHERE "{owner}"=?', (session['id'],))]
                if table == 'business_operation' and 'operator_action' in tables:
                    action_ids={r[0] for r in db.execute('SELECT action_id FROM operator_action WHERE session_id=?',(session['id'],))}
                    state[table]=[r for r in state[table] if r['submission_ref'] not in action_ids]
                if table == 'business_operation' and 'business_operation_intent' in tables:
                    task_ids={r[0] for r in db.execute('SELECT operation_id FROM business_operation_intent WHERE session_id=?',(session['id'],))}
                    state[table]=[r for r in state[table] if r['operation_id'] not in task_ids]
                if table in ('recipe_draft','recipe_execution_confirmation') and 'operator_action_member' in tables:
                    private=[tuple(r) for r in db.execute('''SELECT c.draft_id,c.confirmation_id FROM recipe_execution_confirmation c
                        JOIN operator_action_member m ON m.confirmation_id=c.confirmation_id WHERE c.owner_session_id=?''',(session['id'],))]
                    index,key=(0,'draft_id') if table=='recipe_draft' else (1,'confirmation_id')
                    hidden={r[index] for r in private}
                    state[table]=[r for r in state[table] if r[key] not in hidden]
        if 'operator_action' in tables:
            state['operator_action_refs'] = [dict(receipt_id=r[0],task_id=r[1] if r[2]!='operator_add_to_plan' else None,
                status=r[3],evidence_directory='actions/'+r[0]) for r in db.execute(
                    'SELECT action_id,operation_id,kind,status FROM operator_action WHERE project_id=? AND session_id=? ORDER BY rowid',
                    (project,session['id']))]
        if 'business_operation_intent' in tables:
            state['business_task_refs'] = [dict(task_id=r[0],status=r[1],evidence_directory='actions/'+r[0]) for r in db.execute(
                '''SELECT i.operation_id,o.status FROM business_operation_intent i JOIN business_operation o USING(operation_id)
                   WHERE i.project_id=? AND i.session_id=? ORDER BY i.rowid''',(project,session['id']))]
        atomic_json(root / 'conversations' / session['id'] / 'context.json',
                    {'schema_version': 1, 'session': dict(session), 'state': state})


def persist_committed(database):
    from spectrumagent.storage.guard import _guards
    root = Path(database).resolve().parent.parent
    guard = _guards.get(root)
    if guard is not None and guard.project_outputs:
        try:
            persist(database, strict=False)
        except (OSError, ValueError, TypeError, sqlite3.Error, DataError) as error:
            # Do not turn a post-commit publication failure into a rollback of
            # already committed artifact files. Retry on the next commit.
            for project, root in guard.project_outputs.items():
                record_projection_error(guard, project, root, error)
