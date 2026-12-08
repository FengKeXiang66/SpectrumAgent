"""Read-only compatibility for existing v1 MAT records and files."""
from pathlib import PurePosixPath
import sqlite3
from uuid import UUID

from backend.database import connect_database
from spectrumagent.data import DataError


def missing(code, detail):
    error = DataError(code, detail)
    error.status_code = 404
    return error


class MatStore:
    def __init__(self, registry, paths):
        self.registry, self.paths = registry, paths
        self.database = registry.database

    def discard_invalidated(self, cube_id, version_id):
        """Retain legacy bytes even when a normal save invalidates its index."""
        return None

    def _snapshot(self, cube_id, version_id):
        # IDs are path components only after DB ownership and UUID validation.
        cube_id, version_id = str(UUID(str(cube_id))), str(UUID(str(version_id)))
        self.registry.get(cube_id)
        with connect_database(self.database) as db:
            row = db.execute("SELECT snapshot_ref FROM annotation_version WHERE id=? AND cube_id=?",
                             (version_id, cube_id)).fetchone()
        if row is None:
            raise missing("VERSION_NOT_FOUND", "标注版本不存在")
        relative = PurePosixPath(row[0])
        if relative.is_absolute() or ".." in relative.parts or "\\" in row[0] or ":" in row[0]:
            raise DataError("INVALID_SNAPSHOT_REF", "快照须为 POSIX 相对路径")
        return self.paths.snapshots.joinpath(*relative.parts)

    def get(self, cube_id, version_id):
        self._snapshot(cube_id, version_id)
        with connect_database(self.database) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM training_mat WHERE cube_id=? AND annotation_version_id=?",
                             (str(cube_id), str(version_id))).fetchone()
        if row is None:
            raise missing("MAT_NOT_FOUND", "训练 MAT 不存在")
        result = dict(row)
        self.file(result)
        return result

    def file(self, row):
        relative = PurePosixPath(row["relative_path"])
        path = self.paths.product_root.joinpath(*relative.parts)
        if relative.is_absolute() or ".." in relative.parts or "\\" in row["relative_path"] or ":" in row["relative_path"] or not path.resolve().is_relative_to(self.paths.exports.resolve()):
            raise DataError("INVALID_EXPORT_REF", "导出物须位于 exports 内")
        if not path.is_file():
            raise missing("MAT_NOT_FOUND", "训练 MAT 不存在")
        return path

    def rebuild(self, cube_id, version_id):
        raise DataError("LEGACY_EXPORT_READONLY", "旧 MAT 仅供读取，请使用 v2 标注导出")

    def generate(self, cube_id, version_id, label_map):
        raise DataError("LEGACY_EXPORT_READONLY", "禁止新写 v1 MAT，请使用 v2 标注导出")

    def _generate(self, *args, **kwargs):
        raise DataError("LEGACY_EXPORT_READONLY", "禁止新写 v1 MAT，请使用 v2 标注导出")
