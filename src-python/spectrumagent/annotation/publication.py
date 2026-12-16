"""Crash-recoverable publication. Only the SQLite commit switches recovery to cleanup."""
import json
import logging
from hashlib import sha256
from spectrumagent.data import DataError
from uuid import uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.storage import guard as storage
from spectrumagent.exports.snapshots import publication_lock


def initialize(sessions):
    with publication_lock():
        with connect_database(sessions.database) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS annotation_publication (
                cube_id TEXT PRIMARY KEY, token TEXT NOT NULL, plan TEXT NOT NULL, committed INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS annotation_save_request (
                operation TEXT PRIMARY KEY, project TEXT NOT NULL, scope TEXT NOT NULL, note TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS annotation_save_item (
                operation TEXT REFERENCES annotation_save_request ON DELETE CASCADE,
                cube_id TEXT REFERENCES dataset_registry ON DELETE CASCADE,
                signature TEXT NOT NULL, result TEXT, PRIMARY KEY(operation,cube_id))""")
            cubes = db.execute("SELECT cube_id,project_id FROM annotation_publication "
                               "JOIN dataset_registry ON id=cube_id").fetchall()
        for cube, project in cubes:
            with projects.bind(project):
                recover(sessions, cube, startup=True)


def _paths(target, token):
    return (target.with_name(f".{target.name}.{token}.tmp"),
            target.with_name(f".{target.name}.{token}.backup.tmp"))


def _remove(path):
    if path.is_dir():
        storage.rmtree(path)
    elif path.exists():
        storage.unlink(path)


def fingerprint(path):
    """Stable across a rename. Include file identity AND streamed contents."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
        raise DataError('OUTPUT_LINK', '标注路径包含链接，请重新核对')
    if path.is_dir():
        contents = {p.name: fingerprint(p) for p in sorted(path.iterdir())}
    else:
        digest = sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        contents = digest.hexdigest()
    after = path.stat()
    if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise DataError('OUTPUT_CHANGED', '文件正在变化，请重新核对保存范围')
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, contents]


def _move(source, dest):
    storage.replace(source, dest, exclusive=True)


def recover(sessions, cube, *, startup=False):
    conflicts = []
    with connect_database(sessions.database) as db:
        row = db.execute("SELECT token,plan,committed FROM annotation_publication WHERE cube_id=?", (cube,)).fetchone()
        if not row:
            return
        token, raw, committed = row
        plan = json.loads(raw)
        legacy = isinstance(plan, list)
        entries = plan if legacy else plan['entries']
        for i, (relative, existed, publish) in reversed(list(enumerate(entries))):
            root = sessions.paths.snapshots if i == 0 else sessions.paths.exports / cube
            target = root / relative
            if not target.resolve().is_relative_to(root.resolve()) or target.resolve() == root.resolve():
                raise ValueError("标注恢复路径无效")
            temporary, backup = _paths(target, token)
            conflict = target.with_name(f".{target.name}.{token}.conflict")
            if committed:
                _remove(backup)
            elif legacy or 'staged' in plan:
                # A prepared journal alone proves no move. The staged identity
                # must have disappeared from its temp name and arrived here.
                if backup.exists() or (not existed and publish and not temporary.exists()):
                    if target.exists():
                        owned = (not legacy and publish and not temporary.exists()
                                 and fingerprint(target) == plan['staged'][i])
                        if owned:
                            _move(target, temporary)
                            if fingerprint(temporary) != plan['staged'][i]:
                                _move(temporary, conflict if existed else target)
                                conflicts.append(conflict if existed else target)
                        elif backup.exists():
                            _move(target, conflict)
                        else:
                            conflicts.append(target)
                    if backup.exists():
                        _move(backup, target)
                if conflict.exists():
                    conflicts.append(conflict)
            _remove(temporary)
        db.execute("DELETE FROM annotation_publication WHERE cube_id=? AND token=?", (cube, token))
        if conflicts:
            detail = '发布回滚发现外部文件冲突，已保留，请重新核对 ' + '、'.join(map(str, conflicts))
            logging.error(detail)
        if startup and not committed and not legacy and plan.get('operation'):
            result = dict(cube_id=cube, error=detail if conflicts else '上次保存中断，已回滚，请重新核对')
            db.execute('UPDATE annotation_save_item SET result=? WHERE operation=? AND cube_id=? AND result IS NULL',
                       (json.dumps(result), plan['operation'], cube))
    if conflicts and not startup:
        raise DataError('OUTPUT_CONFLICT', detail)


class Publication:
    def __init__(self, sessions, cube, directory, values, obsolete):
        self.sessions, self.cube = sessions, cube
        self.directory, self.values = directory, values
        self.token = uuid4().hex
        self.operation = None
        self.entries = [(directory, directory.exists(), True)]
        self.entries.extend((path, path.exists(), path in values) for path in [*values, *obsolete])

    def stage(self, state, aggregates):
        plan = [(str(path.relative_to(self.sessions.paths.snapshots if i == 0 else self.sessions.paths.exports / self.cube)),
                 existed, publish) for i, (path, existed, publish) in enumerate(self.entries)]
        with connect_database(self.sessions.database) as db:
            db.execute("INSERT INTO annotation_publication VALUES (?,?,?,0)",
                       (self.cube, self.token, json.dumps(dict(entries=plan, operation=self.operation))))
        temp, _ = _paths(self.directory, self.token)
        storage.mkdir(temp, parents=True)
        self.sessions._write_snapshot(temp, state, aggregates)
        if (temp / 'annotation.json').read_text('utf-8') != state.document_json:
            raise OSError("标注快照校验失败")
        if json.loads((temp / 'label_index.json').read_text('utf-8')) != {str(i): key for i, key in enumerate(state.label_ids)}:
            raise OSError("标签索引校验失败")
        with np.load(temp / 'label_map.npz', allow_pickle=False) as data:
            if not np.array_equal(state.label_map, data['label_map']):
                raise OSError("标签图校验失败")
        with np.load(temp / 'spectra.npz', allow_pickle=False) as data:
            for index, moments in aggregates.labels.items():
                for key in ('mean', 'std'):
                    if not np.array_equal(data[f'{key}_{index}'], getattr(moments, key)):
                        raise OSError("聚合光谱校验失败")
        for path, value in self.values.items():
            temp, _ = _paths(path, self.token)
            storage.resolve_write(temp, kind='WRITE_TEXT').write_text(value, encoding='utf-8')
            if temp.read_text('utf-8') != value:
                raise OSError("标注投影校验失败")
            json.loads(value)

        # Persist intended identities outside the transaction that may roll back.
        self.staged = [fingerprint(_paths(path, self.token)[0]) if publish else None
                       for path, _, publish in self.entries]
        self.original = [fingerprint(path) for path, _, _ in self.entries]
        with connect_database(self.sessions.database) as db:
            data = dict(entries=plan, staged=self.staged, operation=self.operation)
            db.execute("UPDATE annotation_publication SET plan=? WHERE cube_id=? AND token=?",
                       (json.dumps(data), self.cube, self.token))

    def publish(self, db):
        for i, (target, existed, publish) in enumerate(self.entries):
            temporary, backup = _paths(target, self.token)
            if (fingerprint(target) != self.original[i] or existed != (self.original[i] is not None)
                    or (publish and fingerprint(temporary) != self.staged[i])):
                raise DataError('OUTPUT_CHANGED', '文件已变化，请重新核对保存范围')
            if existed:
                _move(target, backup)
                if fingerprint(backup) != self.original[i]:
                    raise DataError('OUTPUT_CHANGED', '原文件已变化，请重新核对')
            if publish:
                _move(temporary, target)
        for i, (target, _, _) in enumerate(self.entries):
            if fingerprint(target) != self.staged[i]:
                raise DataError('OUTPUT_CHANGED', '发布期间文件已变化，请重新核对')
        db.execute("UPDATE annotation_publication SET committed=1 WHERE cube_id=? AND token=?",
                   (self.cube, self.token))

    def cleanup(self):
        try:
            recover(self.sessions, self.cube)
        except Exception:
            logging.exception("已提交的标注备份将在下一次启动时清理")
