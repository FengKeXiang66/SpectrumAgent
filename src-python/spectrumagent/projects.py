"""Trusted project identity and resource ownership, independent of model context.

HTTP requests and conversation generators bind identity for their lifetime. Worker
threads capture that binding at submission, never the mutable desktop selection.
"""
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import wraps
import json
import logging
from pathlib import Path
from uuid import UUID, uuid4
from threading import RLock

from backend.database import connect_database
from spectrumagent.data import DataError


log = logging.getLogger(__name__)


_identity = ContextVar('spectrum_project_identity', default=None)
_maintenance = ContextVar('spectrum_project_maintenance', default=False)
_activity_lock = RLock()
_activities = {}
_changing = set()


def project_busy():
    error = DataError('PROJECT_BUSY', '项目仍有操作或任务在执行，请结束后重试')
    error.status_code = 409
    return error


def has_running_stage_work(db, *, project_id=None, session_id=None):
    """Unfinished receipts are not live writers or a requirement to finish a workflow.

    Moving output folders still requires settling those receipts. Archiving a
    chat or deleting its project only needs to exclude a running executor.
    """
    from spectrumagent.actions.service import process_alive

    column, owner = ('project_id', project_id) if project_id is not None else ('session_id', session_id)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'business_operation_intent' in tables:
        executors = db.execute(f'''SELECT o.executor_id FROM business_operation_intent i
            JOIN business_operation o USING(operation_id) WHERE i.{column}=? AND o.status='running' ''', (owner,))
        if any(process_alive(row[0]) for row in executors):
            return True
    if 'operator_action' in tables:
        executors = db.execute(f"SELECT executor FROM operator_action WHERE {column}=? AND status='running'", (owner,))
        if any(process_alive(row[0]) for row in executors):
            return True
    return False


def has_active_work(db, identifier, *, include_unfinished=True):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if include_unfinished and 'business_operation_intent' in tables and db.execute('''SELECT 1 FROM business_operation_intent i
        JOIN business_operation o USING(operation_id) WHERE i.project_id=?
        AND o.status IN ('registered','running','needs_reconciliation') LIMIT 1''', (identifier,)).fetchone():
        return True
    if include_unfinished and 'operator_action' in tables and db.execute("SELECT 1 FROM operator_action WHERE project_id=? AND status IN ('accepted','running','needs_reconciliation') LIMIT 1", (identifier,)).fetchone():
        return True
    if not include_unfinished and has_running_stage_work(db, project_id=identifier):
        return True
    for table in ('agent_session_request', 'experiment_task'):
        if table in tables and db.execute(f'''SELECT 1 FROM {table} r JOIN agent_session s ON s.id=r.session_id
            WHERE s.project_id=? AND r.status IN ('queued','running') LIMIT 1''', (identifier,)).fetchone():
            return True
    for table in ('preprocess_run', 'inference_run'):
        if table in tables and db.execute(f'''SELECT 1 FROM {table} r JOIN dataset_registry d ON d.id=r.cube_id
            WHERE d.project_id=? AND r.status IN ('pending','running') LIMIT 1''', (identifier,)).fetchone():
            return True
    if 'training_run' in tables and db.execute('''SELECT 1 FROM training_run r, json_each(r.cube_ids) c
        JOIN dataset_registry d ON d.id=c.value WHERE d.project_id=? AND r.status IN ('pending','running') LIMIT 1''', (identifier,)).fetchone():
        return True
    if 'training_job' in tables and db.execute('''SELECT 1 FROM training_job j, json_each(j.body,'$.cube_ids') c
        JOIN dataset_registry d ON d.id=c.value WHERE d.project_id=? AND json_extract(j.snapshot,'$.status') IN ('queued','running') LIMIT 1''', (identifier,)).fetchone():
        return True
    if 'study_draft' in tables:
        for (raw,) in db.execute('SELECT document FROM study_draft d JOIN agent_session s ON s.id=d.session_id WHERE s.project_id=?', (identifier,)):
            if json.loads(raw).get('status') in ('queued', 'running'):
                return True
    return False


@contextmanager
def activity(database, identifier, *, enabled=True):
    """Keep native requests/SSE alive through their complete response lifetime."""
    if not enabled:
        yield
        return
    key = (str(database), identifier)
    with _activity_lock:
        if key in _changing:
            raise project_busy()
        with connect_database(database) as db:
            require_project(db, identifier)
        _activities[key] = _activities.get(key, 0) + 1
    try:
        yield
    finally:
        with _activity_lock:
            remaining = _activities[key] - 1
            if remaining:
                _activities[key] = remaining
            else:
                _activities.pop(key)


@contextmanager
def project_change(database, identifier):
    key = (str(database), identifier)
    with _activity_lock:
        if key in _changing or _activities.get(key):
            raise project_busy()
        _changing.add(key)
    try:
        yield
    finally:
        with _activity_lock:
            _changing.discard(key)


def denied():
    error = DataError('RESOURCE_NOT_FOUND', '资源不存在或不属于当前项目')
    error.status_code = 404
    return error


def current(db):
    identity = _identity.get()
    if identity is not None:
        return require_project(db, identity)
    # Maintenance/tests before the project migration still use the default.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_project'").fetchone():
        row = db.execute('SELECT project_id FROM desktop_project WHERE singleton=1').fetchone()
        return row[0] if row else None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project'").fetchone():
        return None
    row = db.execute("SELECT id FROM project WHERE name='默认项目' ORDER BY created_at,id LIMIT 1").fetchone()
    return row[0] if row else None


def require_project(db, identifier):
    if identifier is None:
        error = DataError('PROJECT_REQUIRED', '请先新建项目并选择保存位置')
        error.status_code = 409
        raise error
    if not db.execute('SELECT 1 FROM project WHERE id=?', (identifier,)).fetchone():
        raise denied()
    return identifier


@contextmanager
def bind(identifier):
    token = _identity.set(identifier)
    try:
        yield
    finally:
        _identity.reset(token)


@contextmanager
def maintenance(*, enabled=True):
    """Startup recovery only; never exposed as an HTTP or model argument."""
    token = _maintenance.set(enabled)
    try:
        yield
    finally:
        _maintenance.reset(token)


def worker(target):
    """Capture separately for every submitted operation (a Context is not shared)."""
    context = copy_context()
    return lambda *args, **kwargs: context.run(target, *args, **kwargs)


def session_project(database, sid):
    with connect_database(database) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(agent_session)')}
        if 'project_id' not in columns:
            return current(db)
        row = db.execute('SELECT project_id FROM agent_session WHERE id=?', (sid,)).fetchone()
        if not row:
            error = DataError('SESSION_NOT_FOUND', '会话不存在')
            error.status_code = 404
            raise error
        return require_project(db, row[0])


def owned(db, kind, identifier):
    """Return ownership without exposing whether a foreign identifier exists."""
    if not identifier:
        return False
    if _maintenance.get():
        return True
    project = current(db)
    if project is not None:
        require_project(db, project)
    if kind == 'model_ref':
        for table, domain in [('model_registry', 'model'), ('classification_model', 'classification_model')]:
            if db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone() and db.execute(f'SELECT 1 FROM {table} WHERE id=?', (str(identifier),)).fetchone():
                return owned(db, domain, identifier)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='spectral_table_run'").fetchone():
            row = db.execute('SELECT project_id,document FROM spectral_table_run WHERE id=?', (str(identifier),)).fetchone()
            if row:
                try:
                    document = json.loads(row[1])
                except (ValueError, TypeError):
                    return False
                # Ownership only: the prediction adapter still verifies the
                # original task, all artifact hashes and the frozen estimator.
                return bool(row[0] == project and isinstance(document, dict) and
                            document.get('protocol') in {'csv-model/1', 'csv-model/2', 'csv-model/3'})
        return owned(db, 'experiment', identifier)
    direct = {'cube': 'dataset_registry', 'label': 'label', 'schema': 'label_schema',
              'classification_model': 'classification_model', 'target': 'sample_target',
              'session': 'agent_session'}
    if kind in direct:
        return bool(db.execute(f'SELECT 1 FROM {direct[kind]} WHERE id=? AND project_id=?',
                               (str(identifier), project)).fetchone())
    if kind == 'recipe':
        return bool(db.execute('SELECT 1 FROM preprocess_recipe r WHERE r.id=? AND '
            '(r.builtin=1 OR EXISTS(SELECT 1 FROM project_recipe p WHERE p.recipe_id=r.id AND p.project_id=?))',
            (str(identifier), project)).fetchone())
    if kind == 'recipe_version':
        row = db.execute('SELECT recipe_id FROM preprocess_recipe_version WHERE id=?', (str(identifier),)).fetchone()
        return bool(row and owned(db, 'recipe', row[0]))
    parents = {'annotation': ('annotation_version', 'cube_id', 'cube'),
               'preprocess': ('preprocess_run', 'cube_id', 'cube'),
               'model': ('model_registry', 'run_id', 'training'),
               'inference': ('inference_run', 'cube_id', 'cube')}
    if kind in parents:
        table, field, parent = parents[kind]
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone():
            return False
        row = db.execute(f'SELECT {field} FROM {table} WHERE id=?', (str(identifier),)).fetchone()
        if kind == 'model' and not row:
            return owned(db, 'classification_model', identifier)
        return bool(row and owned(db, parent, row[0]))
    if kind == 'training':
        row = db.execute('SELECT cube_ids FROM training_run WHERE id=?', (str(identifier),)).fetchone()
        cubes = json.loads(row[0]) if row else []
        return bool(cubes and all(owned(db, 'cube', cube) for cube in cubes))
    if kind == 'evaluation':
        row = db.execute('SELECT run_id FROM classification_evaluation WHERE id=?', (str(identifier),)).fetchone()
        return bool(row and owned(db, 'training', row[0]))
    if kind == 'classification_export':
        row = db.execute('SELECT evaluation_id FROM classification_export WHERE id=?', (str(identifier),)).fetchone()
        return bool(row and owned(db, 'evaluation', row[0]))
    if kind == 'training_job':
        row = db.execute('SELECT body FROM training_job WHERE id=?', (str(identifier),)).fetchone()
        if not row:
            return False
        try:
            check_document(db, json.loads(row[0]))
            return True
        except DataError:
            return False
    if kind in {'experiment', 'study'}:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_resource'").fetchone():
            return project is None
        row = db.execute('SELECT project_id FROM project_resource WHERE kind=? AND resource_id=?',
                         (kind, str(identifier))).fetchone()
        if kind == 'study':
            # Legacy drafts/archives are indexed from their session at startup.
            # An unknown ID must not become accessible just in the default project.
            return bool(row and row[0] == project)
        # A training task UUID is never a legacy filesystem archive.
        if not row and db.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_task'").fetchone() and db.execute(
                'SELECT 1 FROM experiment_task WHERE task_id=?', (identifier,)).fetchone():
            return False
        # Old filesystem archives stay with the legacy default project. They
        # are not assigned to whichever project first happens to open them.
        default = db.execute("SELECT id FROM project WHERE name='默认项目' ORDER BY created_at,id LIMIT 1").fetchone()
        return bool((row and row[0] == project) or (not row and default and default[0] == project))
    raise ValueError('Unknown project resource: '+kind)


def require(db, kind, identifier):
    if not owned(db, kind, identifier):
        raise denied()


def register(db, kind, identifier):
    """Claim once inside the resource's transaction; never transfer ownership.

    Repeated registration in the same project is safe, but a conflicting owner
    must fail rather than being hidden by INSERT OR IGNORE or the legacy lookup.
    The caller commits before exposing the resource to another connection/thread.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_resource'").fetchone():
        if current(db) is None:
            return  # Isolated numerical engine without a workspace database.
        raise RuntimeError('Project migration must precede resource creation')
    project = current(db)
    db.execute('INSERT INTO project_resource(kind,resource_id,project_id) VALUES (?,?,?) '
               'ON CONFLICT(kind,resource_id) DO NOTHING', (kind, str(identifier), project))
    owner = db.execute('SELECT project_id FROM project_resource WHERE kind=? AND resource_id=?',
                       (kind, str(identifier))).fetchone()
    if not owner or owner[0] != project:
        raise denied()


def filter_ids(db, kind, identifiers):
    return [identifier for identifier in identifiers if owned(db, kind, identifier)]


_FIELDS = {'cube_id': 'cube', 'dataset_id': 'cube', 'cube_ids': 'cube',
           'axis_cube_id': 'cube', 'selected_cube_id': 'cube',
           'annotation_version_id': 'annotation', 'annotation_version_ids': 'annotation',
           'annotation_id': 'annotation', 'preprocess_run_id': 'preprocess',
           'preprocess_run_ids': 'preprocess', 'recipe_id': 'recipe',
           'recipe_version_id': 'recipe_version', 'target_schema_id': 'schema',
           'schema_id': 'schema', 'label_id': 'label', 'model_id': 'model_ref',
           'evaluation_id': 'evaluation', 'inference_run_id': 'inference',
           'training_run_id': 'training', 'comparison_run_id': 'training', 'source_recipe_version_id': 'recipe_version',
           'experiment_id': 'experiment', 'base_experiment_id': 'experiment', 'study_id': 'study'}


def check_document(db, value):
    if isinstance(value, list):
        for item in value:
            check_document(db, item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == 'project_id' and item is not None and item != current(db):
                raise denied()
            if key in _FIELDS and item:
                for identifier in item if isinstance(item, list) else [item]:
                    require(db, _FIELDS[key], identifier)
            elif isinstance(item, (dict, list)):
                check_document(db, item)


def checked(kind, argument='identifier'):
    """Guard public domain getters too; HTTP/tool validation is not the boundary."""
    import inspect
    def decorate(function):
        signature = inspect.signature(function)
        @wraps(function)
        def call(self, *args, **kwargs):
            values = signature.bind(self, *args, **kwargs).arguments
            with connect_database(self.database) as db:
                require(db, kind, values[argument])
            return function(self, *args, **kwargs)
        return call
    return decorate


def initialize(db):
    """Add metadata only. Never split existing datasets or rewrite artifacts."""
    from spectrumagent.annotation.labels import now
    from spectrumagent.annotation.migrations import default_project_id, legacy_project
    default = default_project_id(db)
    if not default and not db.execute('SELECT 1 FROM project LIMIT 1').fetchone():
        # Old versions kept numerical archives beside a disposable runtime DB.
        # Existing archives are historical work; an empty archive seeds nothing.
        from pathlib import Path
        from backend.paths import AppPaths
        database = db.execute('PRAGMA database_list').fetchone()[2]
        archive = AppPaths(Path(database).parent.parent).credential_root / 'experiments'
        for folder in archive.glob('*'):
            try:
                if str(UUID(folder.name)) != folder.name:
                    continue
            except ValueError:
                continue
            if (folder/'config.json').is_file() and (folder/'status.json').is_file():
                default = legacy_project(db)
                break
    columns = {row[1] for row in db.execute('PRAGMA table_info(agent_session)')}
    first_migration = not db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_project'").fetchone()
    if 'project_id' not in columns:
        db.execute('ALTER TABLE agent_session ADD COLUMN project_id TEXT REFERENCES project(id)')
    if db.execute('SELECT 1 FROM agent_session WHERE project_id IS NULL LIMIT 1').fetchone():
        default = legacy_project(db)
        db.execute('UPDATE agent_session SET project_id=? WHERE project_id IS NULL', (default,))
    from spectrumagent.agent.step_plan import initialize as initialize_plan
    initialize_plan(db)
    db.execute('CREATE INDEX IF NOT EXISTS session_project_list ON agent_session(project_id,updated_at,id)')
    db.execute('''CREATE TABLE IF NOT EXISTS desktop_project (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), project_id TEXT NOT NULL REFERENCES project(id))''')
    # Project deletion is permanent; the retired recycle bin only survives long
    # enough for purge_trash() to finish the deletions it recorded, because its
    # rows kept those projects' dataset paths reserved forever.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='project_trash'").fetchone():
        if not db.execute('SELECT 1 FROM project_trash LIMIT 1').fetchone():
            db.execute('DROP TABLE IF EXISTS project_trash')
    db.execute('''CREATE TABLE IF NOT EXISTS project_resource (
        kind TEXT NOT NULL CHECK(kind IN ('experiment','study')), resource_id TEXT NOT NULL,
        project_id TEXT NOT NULL REFERENCES project(id), PRIMARY KEY(kind,resource_id))''')
    selected = db.execute('SELECT id FROM project ORDER BY created_at,id LIMIT 1').fetchone()
    if selected:
        db.execute('INSERT OR IGNORE INTO desktop_project VALUES(1,?)', (selected[0],))
    # Existing unassociated custom recipes belong to the legacy project.
    if first_migration and default and db.execute("SELECT 1 FROM sqlite_master WHERE name='project_recipe'").fetchone():
        db.execute('INSERT OR IGNORE INTO project_recipe(project_id,recipe_id,selected_at) '
                   'SELECT ?,id,? FROM preprocess_recipe r WHERE builtin=0 AND NOT EXISTS '
                   '(SELECT 1 FROM project_recipe p WHERE p.recipe_id=r.id)', (default, now()))
    db.execute('''CREATE TRIGGER IF NOT EXISTS session_project_required BEFORE INSERT ON agent_session
        WHEN NEW.project_id IS NULL BEGIN SELECT RAISE(ABORT,'SESSION_PROJECT_REQUIRED'); END''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS session_project_immutable BEFORE UPDATE OF project_id ON agent_session
        WHEN NEW.project_id IS NOT OLD.project_id BEGIN SELECT RAISE(ABORT,'SESSION_PROJECT_IMMUTABLE'); END''')


def backup_before_migration(database):
    """Consistent SQLite backup before the first upgrade of an existing workspace.

    The source connection uses SQLite's backup API, which includes committed WAL
    content. It never copies a live main file independently of its WAL.
    """
    from pathlib import Path
    import sqlite3
    from spectrumagent.storage import guard
    if not Path(database).exists():
        return None
    with connect_database(database) as source:
        columns = {r[1] for r in source.execute('PRAGMA table_info(agent_session)')}
        if not columns or 'project_id' in columns or not source.execute('SELECT 1 FROM agent_session LIMIT 1').fetchone():
            return None
        destination = Path(database).parent / 'backups' / ('before-projects-'+uuid4().hex+'.sqlite3')
        guard.mkdir(destination.parent, parents=True, exist_ok=True)
        with sqlite3.connect(guard.resolve_write(destination, kind='PROJECT_MIGRATION_BACKUP')) as backup:
            source.backup(backup)
        return destination


class Projects:
    def __init__(self, database):
        self.database = database

    def list(self):
        with connect_database(self.database) as db:
            rows = [dict(zip(('id','name','dataset_count','session_count'), r)) for r in db.execute('''SELECT p.id,p.name,
                (SELECT COUNT(*) FROM dataset_registry d WHERE d.project_id=p.id) AS dataset_count,
                (SELECT COUNT(*) FROM agent_session s WHERE s.project_id=p.id) AS session_count
                FROM project p ORDER BY p.created_at,p.id''')]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='spectral_table'").fetchone():
                counts = dict(db.execute('SELECT project_id,COUNT(*) FROM spectral_table GROUP BY project_id'))
                for row in rows:
                    row['table_count'] = counts.get(row['id'],0)
            return {'current_project_id': current(db), 'projects': rows}

    def create(self, name, *, output_root=None):
        from spectrumagent.annotation.labels import now
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100 or any(ord(c) < 32 for c in name):
            raise DataError('INVALID_PROJECT_NAME', '项目名称须为 1 至 100 个可见字符')
        from backend.paths import AppPaths
        from pathlib import Path
        from spectrumagent.api.project_paths import initialize_settings, normalize_path, validate_output_root
        from spectrumagent.storage.guard import bind_project_output
        paths = AppPaths(Path(self.database).parent.parent)
        if output_root is not None:
            output_root = str(validate_output_root(paths, normalize_path(output_root)))
            initialize_settings(paths)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if any(r[0].casefold() == name.strip().casefold() for r in db.execute('SELECT name FROM project')):
                raise DataError('PROJECT_NAME_EXISTS', '已有同名项目，请选择其他名称或切换到该项目')
            identifier = str(uuid4())
            db.execute('INSERT INTO project(id,name,created_at) VALUES(?,?,?)', (identifier, name.strip(), now()))
            db.execute("INSERT INTO label_schema(id,project_id,name,tree_path,field_type,created_at) VALUES(?,?,'材料','材料','enum',?)",
                       (str(uuid4()), identifier, now()))
            if output_root is not None:
                bind_project_output(paths, identifier, output_root)
                db.execute('INSERT INTO project_path_settings VALUES (?,?,?,?)', (identifier, '', output_root, now()))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_project'").fetchone():
                db.execute('INSERT OR IGNORE INTO desktop_project VALUES(1,?)', (identifier,))
        return {'id': identifier, 'name': name.strip()}

    def select(self, identifier):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            require_project(db, identifier)
            db.execute('INSERT INTO desktop_project VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET project_id=excluded.project_id', (identifier,))
        return {'current_project_id': identifier}

    def _preview(self, db, identifier):
        from hashlib import sha256
        require_project(db, identifier)
        row = db.execute('SELECT id,name FROM project WHERE id=?', (identifier,)).fetchone()
        result = dict(id=row[0], name=row[1])
        for key, table in [('dataset_count', 'dataset_registry'), ('session_count', 'agent_session'),
                           ('label_count', 'label'), ('recipe_count', 'project_recipe'),
                           ('experiment_count', 'project_resource')]:
            result[key] = db.execute(f'SELECT COUNT(*) FROM {table} WHERE project_id=?', (identifier,)).fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='spectral_table'").fetchone():
            result['table_count'] = db.execute('SELECT COUNT(*) FROM spectral_table WHERE project_id=?', (identifier,)).fetchone()[0]
            result['table_run_count'] = db.execute('SELECT COUNT(*) FROM spectral_table_run WHERE project_id=?', (identifier,)).fetchone()[0]
        result['confirmation_token'] = sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        return result

    def deletion_preview(self, identifier):
        with connect_database(self.database) as db:
            return self._preview(db, identifier)

    def delete(self, identifier, confirm_name, confirmation_token, *, is_busy=None):
        with project_change(self.database, identifier):
            return self._purge(identifier, confirm_name, confirmation_token, is_busy=is_busy)

    def _purge(self, identifier, confirm_name, confirmation_token, *, is_busy=None):
        """Permanent removal: rows, sessions and owned product folders.

        Original ENVI sources and audit rows are never touched. Dataset rows must
        go as well: a surviving ``dataset_registry`` row keeps its header path
        reserved for the deleted project, so importing the same file into another
        project would be rejected as "resource not found or not in this project".
        """
        def fail(code, message):
            error = DataError(code, message)
            error.status_code = 409
            raise error
        with connect_database(self.database) as db:
            require_project(db, identifier)
            sessions = db.execute('SELECT id,updated_at FROM agent_session WHERE project_id=? ORDER BY id', (identifier,)).fetchall()
        # Check in-memory queues before taking the DB write lock: workers take
        # their service lock before writing SQLite, so reverse order deadlocks.
        if is_busy and is_busy(identifier, [r[0] for r in sessions]):
            fail('PROJECT_BUSY', '项目仍有运行或排队的任务，请先完成或取消任务')
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            preview = self._preview(db, identifier)
            if confirm_name != preview['name'] or confirmation_token != preview['confirmation_token']:
                fail('PROJECT_DELETE_REVIEW_CHANGED', '项目名称或资源数量已变化，请重新查看删除说明并确认')
            if sessions != db.execute('SELECT id,updated_at FROM agent_session WHERE project_id=? ORDER BY id', (identifier,)).fetchall():
                fail('PROJECT_BUSY', '项目刚有新的操作，请核对后重试')
            if has_active_work(db, identifier, include_unfinished=False):
                fail('PROJECT_BUSY', '项目有任务正在执行或排队，请停止或取消后删除；无需完成分析流程')
        return self._purge_committed(identifier)

    def _purge_committed(self, identifier):
        """Remove rows first, then the folders this project owned.

        A crash between the two phases leaves only unreferenced product folders,
        never live rows pointing at missing files. Product folders are derived
        from the guard binding, so a missing folder never blocks the deletion.
        """
        from backend.paths import AppPaths
        from spectrumagent.storage import guard as storage
        paths = AppPaths(Path(self.database).parent.parent)
        guard = storage.for_database(self.database)
        output = guard.project_outputs.get(identifier)
        with connect_database(self.database) as db:
            resources = [r[0] for r in db.execute(
                "SELECT resource_id FROM project_resource WHERE project_id=? AND kind='experiment'",
                (identifier,))] if db.execute("SELECT 1 FROM sqlite_master WHERE name='project_resource'").fetchone() else []
            cubes = [r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=?', (identifier,))]
            if output is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='project_path_settings'").fetchone():
                row = db.execute('SELECT output_root FROM project_path_settings WHERE project_id=?', (identifier,)).fetchone()
                if row and row[0]:
                    # A project that is already gone from the desktop selection is
                    # not bound to the guard; register its recorded folder only long
                    # enough to remove it through the guarded rmtree.
                    candidate = (Path(row[0]) / str(UUID(str(identifier)))).resolve()
                    with guard.lock:
                        if not any(owner != identifier and (candidate.is_relative_to(root) or root.is_relative_to(candidate))
                                   for owner, root in guard.project_outputs.items()):
                            guard.project_outputs[identifier] = candidate
                            output = candidate
        with connect_database(self.database, timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            guards = self._drop_delete_guards(db)
            self._purge_rows(db, identifier)
            remaining = db.execute('SELECT id FROM project WHERE id<>? ORDER BY created_at,id LIMIT 1',
                                   (identifier,)).fetchone()
            if remaining:
                db.execute('UPDATE desktop_project SET project_id=? WHERE singleton=1 AND project_id=?',
                           (remaining[0], identifier))
            else:
                db.execute('DELETE FROM desktop_project WHERE singleton=1 AND project_id=?', (identifier,))
            db.execute('DELETE FROM project WHERE id=?', (identifier,))
            for _, statement in guards:
                db.execute(statement)
            selected = db.execute('SELECT project_id FROM desktop_project WHERE singleton=1').fetchone()
        targets = [output] if output is not None else []
        targets.extend(paths.credential_root / 'experiments' / str(resource) for resource in resources)
        if output is None:
            # Projects without a chosen folder keep products under the shared
            # runtime root; remove the per-cube folders so nothing is orphaned.
            for cube in cubes:
                targets.extend(paths.root / category / str(cube)
                               for category in ('annotations', 'exports', 'cache/segmentations/v1'))
            targets.append(paths.root / 'preprocessed' / str(identifier))
        targets = [target for target in targets if target.is_dir()]
        # The guard only writes inside a known root and refuses to remove a root
        # itself. The project folder stops being one now, so its parent carries
        # the authorization for the duration of this removal only.
        with guard.lock:
            guard.project_outputs.pop(identifier, None)
            restore = (guard.output_root, guard.output_root_available)
            if output is not None:
                guard.output_root = output.parent
                guard.output_root_available = True
        pending = []
        try:
            for target in targets:
                try:
                    if target.is_dir():
                        storage.rmtree(target)
                except (DataError, OSError, ValueError) as error:
                    pending.append(str(target))
                    log.warning('PROJECT_DELETE_PENDING project_id=%s path=%s reason=%s detail=%s',
                                identifier, target, type(error).__name__, error)
        finally:
            with guard.lock:
                guard.output_root, guard.output_root_available = restore
        return {'project_id': identifier, 'deleted': True, 'permanent': True,
                'current_project_id': selected[0] if selected else None, 'pending_directories': pending}

    @staticmethod
    def _drop_delete_guards(db):
        """Remove append-only delete guards for this transaction only.

        Sessions, task evidence and execution intents are append-only during
        normal work; deleting their project is the one sanctioned exception.
        DDL is transactional, so a failure restores every trigger with the
        rollback and no guard is ever missing outside this transaction.
        """
        guards = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                            "AND sql IS NOT NULL AND upper(sql) LIKE '%BEFORE DELETE%'").fetchall()
        for name, _ in guards:
            db.execute(f'DROP TRIGGER IF EXISTS "{name}"')
        return guards

    @staticmethod
    def _purge_rows(db, identifier):
        """Delete every row owned by one project, then any row left orphaned.

        Ownership is spread over direct ``project_id``/``cube_id``/``session_id``
        columns plus child tables that only reference a run, model or evaluation.
        Foreign keys are deferred to COMMIT so the final state is what gets
        validated; a table the sweep misses makes the commit fail instead of
        leaving half-deleted data behind.
        """
        db.execute('PRAGMA defer_foreign_keys=ON')
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        cubes = json.dumps([r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=?', (identifier,))])
        sessions = json.dumps([r[0] for r in db.execute('SELECT id FROM agent_session WHERE project_id=?', (identifier,))])
        for table in tables:
            # ``desktop_project`` is the global selection pointer, not a resource
            # of the project it points at; ``project`` itself goes last.
            if table in ('project', 'desktop_project'):
                continue
            columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if 'project_id' in columns:
                db.execute(f'DELETE FROM "{table}" WHERE project_id=?', (identifier,))
            elif 'cube_id' in columns:
                db.execute(f'DELETE FROM "{table}" WHERE cube_id IN (SELECT value FROM json_each(?))', (cubes,))
            elif 'session_id' in columns:
                db.execute(f'DELETE FROM "{table}" WHERE session_id IN (SELECT value FROM json_each(?))', (sessions,))
            elif 'owner_session_id' in columns:
                db.execute(f'DELETE FROM "{table}" WHERE owner_session_id IN (SELECT value FROM json_each(?))', (sessions,))
        for _ in range(8):
            removed = 0
            for table in tables:
                if table in ('project', 'desktop_project'):
                    continue
                for parent, child, key in ((r[2], r[3], r[4]) for r in db.execute(f'PRAGMA foreign_key_list("{table}")')):
                    if parent == table or not child:
                        continue
                    removed += db.execute(
                        f'DELETE FROM "{table}" WHERE "{child}" IS NOT NULL AND "{child}" NOT IN '
                        f'(SELECT "{key}" FROM "{parent}")').rowcount
            if not removed:
                break
        # Version ledgers carry no project column; keep the ones other projects share.
        for version, member in (('dataset_version', 'dataset_version_item'),
                                ('training_set_version', 'training_set_member')):
            if version in tables and member in tables:
                db.execute(f'DELETE FROM "{version}" WHERE NOT EXISTS '
                           f'(SELECT 1 FROM "{member}" m WHERE m.version_id="{version}".id)')

    def migration_preview(self):
        """Read-only inventory: no guessing a target project from folder names."""
        with connect_database(self.database) as db:
            return {'status': 'preview_only', 'datasets': [dict(id=r[0], project_id=r[1], name=json.loads(r[2]).get('name'))
                for r in db.execute('SELECT id,project_id,payload FROM dataset_registry ORDER BY rowid')],
                'sessions': [dict(id=r[0], project_id=r[1]) for r in db.execute('SELECT id,project_id FROM agent_session')],
                'labels': [dict(id=r[0], project_id=r[1], code=r[2], name=r[3])
                    for r in db.execute('SELECT id,project_id,code,name FROM label WHERE deleted_at IS NULL')]}


def purge_trash(database):
    """Finish deletions recorded by the retired project recycle bin, then drop it.

    Upgrading must not lose work that was only marked deleted: those projects are
    still in ``project`` and their dataset rows still reserve header paths. Each
    one is purged for real here; the table is dropped once nothing is left, so a
    failure is retried on the next start instead of being forgotten.
    """
    with connect_database(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_trash'").fetchone():
            return {'purged': [], 'failed': []}
        pending = [r[0] for r in db.execute('SELECT project_id FROM project_trash ORDER BY deleted_at,project_id')]
    service, purged, failed = Projects(database), [], []
    for identifier in pending:
        try:
            service._purge_committed(identifier)
            purged.append(identifier)
        except (DataError, OSError, ValueError) as error:
            failed.append(identifier)
            log.warning('PROJECT_TRASH_PURGE_FAILED project_id=%s reason=%s', identifier, type(error).__name__)
    with connect_database(database) as db:
        if not failed:
            db.execute('DROP TABLE IF EXISTS project_trash')
    return {'purged': purged, 'failed': failed}
