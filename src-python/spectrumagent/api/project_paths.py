"""Persist and immediately activate each project's product directory."""
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictStr
from fastapi import Request

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage


class ProjectPathRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    source_path: StrictStr
    output_root: StrictStr


class ProjectPathResponse(ProjectPathRequest):
    data_root: str
    output_enabled: bool
    save_error: str | None = None


def normalize_path(value):
    """String conversion only; do not stat, resolve, open or create this path."""
    if not value.lower().startswith("smb://"):
        return value
    try:
        parsed = urlsplit(value)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.port is not None or parsed.query or parsed.fragment):
            raise ValueError
        parts = unquote(parsed.path).strip("/").split("/")
        if "\\" in parsed.hostname or any(not part or part in (".", "..") or "\\" in part for part in parts):
            raise ValueError
        return "\\\\" + parsed.hostname + "\\" + "\\".join(parts)
    except ValueError:
        raise DataError("INVALID_REQUEST", "SMB 路径须包含服务器与共享目录，且不得包含凭据") from None


def validate_output_root(paths, value, source_path=''):
    if not value or not Path(value).is_absolute():
        raise DataError('INVALID_REQUEST', '请选择绝对路径作为项目保存位置')
    candidate = Path(value).resolve()
    guard = storage.for_database(paths.database)
    sources = set(guard.sources)
    if source_path:
        sources.add(Path(source_path).resolve())
    if any(candidate.is_relative_to(source) or source.is_relative_to(candidate) for source in sources):
        raise DataError('WRITE_TO_SOURCE_DENIED', '输出根不得与数据源目录重叠')
    if candidate in paths.root.resolve().parents:
        raise DataError('INVALID_REQUEST', '项目保存位置不得包含应用运行目录')
    return candidate


def set_project_paths(paths, project_id, source_path, output_root, *, is_busy=None):
    source_path, output_root = normalize_path(source_path), normalize_path(output_root)
    if not output_root:
        raise DataError('INVALID_REQUEST', '项目保存位置不能为空')
    from spectrumagent.projects import project_change, bind, require_project, has_active_work
    from spectrumagent.storage.workspaces import migrate_products, persist
    guard = storage.for_database(paths.database)
    with connect_database(paths.database) as db:
        require_project(db, str(project_id))
    candidate = validate_output_root(paths, output_root, source_path)
    with project_change(paths.database, str(project_id)), bind(str(project_id)):
        if is_busy is not None:
            with connect_database(paths.database) as db:
                owners = [row[0] for row in db.execute('SELECT id FROM agent_session WHERE project_id=?', (str(project_id),))]
            if is_busy(owners):
                from spectrumagent.projects import project_busy
                raise project_busy()
        with connect_database(paths.database) as db:
            if has_active_work(db, str(project_id)):
                from spectrumagent.projects import project_busy
                raise project_busy()
        old = guard.project_outputs.get(str(project_id))
        try:
            target = storage.bind_project_output(paths, str(project_id), candidate)
            migrate_products(paths, str(project_id), old, target)
            persist(paths.database, projects={str(project_id)})
            with connect_database(paths.database) as db:
                db.execute('''INSERT INTO project_path_settings (project_id,source_path,output_root,updated_at)
                    VALUES (?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET
                    source_path=excluded.source_path,output_root=excluded.output_root,updated_at=excluded.updated_at''',
                    (str(project_id),source_path,str(candidate),datetime.now(timezone.utc).isoformat()))
        except BaseException:
            if old is None:
                guard.project_outputs.pop(str(project_id), None)
            else:
                guard.project_outputs[str(project_id)] = old
            raise
    error = guard.project_save_errors.get(str(project_id))
    return dict(source_path=source_path, output_root=str(candidate), data_root=str(target), output_enabled=not bool(error), save_error=error)


def initialize_settings(paths):
    with connect_database(paths.database) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS project_path_settings (
            project_id TEXT PRIMARY KEY REFERENCES project(id),
            source_path TEXT NOT NULL, output_root TEXT NOT NULL, updated_at TEXT NOT NULL)""")


def install_project_paths(router, paths):
    initialize_settings(paths)
    storage.bootstrap_output_root(paths)

    def require_project(db, identifier):
        if db.execute("SELECT 1 FROM project WHERE id=?", (identifier,)).fetchone() is None:
            error = DataError("PROJECT_NOT_FOUND", "项目不存在")
            error.status_code = 404
            raise error

    def response(project_id, source_path, output_root):
        guard = storage.for_database(paths.database)
        target = guard.project_outputs.get(str(project_id)) if output_root else None
        save_error = guard.project_save_errors.get(str(project_id))
        enabled = bool(target and guard.ready and target.is_dir() and not save_error)
        return ProjectPathResponse(source_path=source_path, output_root=output_root,
                                   data_root=str(target or paths.root), output_enabled=enabled, save_error=save_error)

    @router.get("/projects/{project_id}/paths", response_model=ProjectPathResponse)
    def get_project_paths(project_id: UUID):
        with connect_database(paths.database) as db:
            identifier = str(project_id)
            require_project(db, identifier)
            row = db.execute("SELECT source_path,output_root FROM project_path_settings WHERE project_id=?",
                             (identifier,)).fetchone()
        return response(project_id, *(row or ("", "")))

    @router.put("/projects/{project_id}/paths", response_model=ProjectPathResponse)
    def put_project_paths(project_id: UUID, request: ProjectPathRequest, http_request: Request):
        from spectrumagent.api.projects import queued_work
        return set_project_paths(paths,str(project_id),request.source_path,request.output_root,
                                 is_busy=lambda owners: queued_work(http_request.app.state, owners))
