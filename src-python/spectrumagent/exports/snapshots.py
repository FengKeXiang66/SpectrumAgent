"""Single-backend-process ABA protection, not a cross-process revision ledger."""
from dataclasses import dataclass
from contextlib import contextmanager
import json
from threading import RLock
from uuid import UUID

import numpy as np

from backend.database import connect_database
from spectrumagent.data import DataError
from .common import safe_path


_generations = {}
_lock = RLock()
PARTS = ('annotation.json', 'label_map.npz', 'label_index.json', 'spectra.npz')


@contextmanager
def publication_lock():
    # Shared by every SessionStore in this backend, not only one store object.
    with _lock:
        yield


def key(database, cube):
    return (str(database.resolve()), str(cube))


def generation(database, cube):
    with _lock:
        return _generations.get(key(database, cube), 0)


def saved(database, cube):
    # Caller holds the same SessionStore lock used by capture/check until the
    # save transaction and this increment have both completed.
    with _lock:
        k = key(database, cube)
        _generations[k] = _generations.get(k, 0) + 1


def changed():
    error = DataError('EXPORT_SNAPSHOT_CHANGED', '导出期间已保存快照发生变化，请重新导出')
    error.status_code = 409
    return error


@dataclass
class AnnotationSnapshot:
    cube_id: str
    version_id: str
    snapshot_ref: str
    generation: int
    parts: dict
    document: dict
    label_map: np.ndarray | None
    label_index: dict
    explicit: bool


def capture(sessions, cube, version_id=None, *, label_map=None,load_label_map=True):
    cube = str(UUID(str(cube)))
    if version_id is not None:
        version_id = str(UUID(str(version_id)))
    sessions.registry.get(cube)
    with sessions._lock, publication_lock():
        with connect_database(sessions.database) as db:
            if version_id is None:
                row = db.execute('SELECT id,snapshot_ref FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1', (cube,)).fetchone()
            else:
                row = db.execute('SELECT id,snapshot_ref FROM annotation_version WHERE cube_id=? AND id=?', (cube, version_id)).fetchone()
        if row is None:
            raise DataError('VERSION_NOT_FOUND' if version_id else 'ANNOTATION_NOT_SAVED', '请先保存有效标注，再导出数据')
        directory = safe_path(sessions.paths.snapshots, row[1])
        try:
            from .common import digest
            parts={'annotation/'+name:digest(directory/name) for name in PARTS}
            labels=label_map
            if load_label_map and labels is None:
                with np.load(directory/'label_map.npz',allow_pickle=False) as arrays:labels=arrays['label_map']
            with (directory/'annotation.json').open('r',encoding='utf-8') as stream:document=json.load(stream)
            with (directory/'label_index.json').open('r',encoding='utf-8') as stream:index=json.load(stream)
        except (OSError, ValueError, KeyError) as error:
            raise DataError('INVALID_SNAPSHOT_REF', '无法读取完整已保存快照') from error
        return AnnotationSnapshot(cube, row[0], row[1], generation(sessions.database, cube),
                                  parts,
                                  document, labels, index, version_id is not None)


def check(sessions, snapshot):
    try:
        current = capture(sessions, snapshot.cube_id, snapshot.version_id if snapshot.explicit else None,load_label_map=False)
    except (DataError, OSError):
        raise changed() from None
    if (current.version_id, current.snapshot_ref, current.generation, current.parts) != (
            snapshot.version_id, snapshot.snapshot_ref, snapshot.generation, snapshot.parts):
        raise changed()
