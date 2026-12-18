"""Move references only. Verify against the ledger again on confirmation."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import UUID

from pydantic import Field, StrictBool, TypeAdapter

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError, SpectrumDataSet
from spectrumagent.dataset_version.store import cube_content_hash
from .schemas import Envelope


class RelinkRequest(Envelope):
    project_id: UUID
    cube_ids: list[UUID] = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1)
    directory: StrictBool
    preview_token: str | None = Field(default=None, pattern='^[0-9a-f]{64}$')
    accept_partial: StrictBool = False


def _stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _hash(path, *, sample=False):
    before = _stamp(path)
    digest = sha256()
    with path.open('rb') as stream:
        if sample:
            size = before[2]
            digest.update(str(size).encode())
            for start in (0, size // 2, size - 65536):
                stream.seek(start)
                digest.update(stream.read(65536))
        else:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
    if before != _stamp(path):
        raise DataError('SOURCE_CHANGED', '读取期间文件发生变化，请重新核对')
    return digest.hexdigest()


def source_signature(dataset, *, full=False):
    """Bound the extra I/O on import for multi-gigabyte images."""
    try:
        header, data = Path(dataset.header_path), Path(dataset.data_path)
        sample = not full and data.stat().st_size > 8 * 1024 * 1024
        digest = cube_content_hash(_hash(header), _hash(data, sample=sample))
        return ('sample:' if sample else 'full:') + digest
    except OSError as exc:
        raise DataError('SOURCE_UNREADABLE', '无法读取头文件或配套数据文件，请检查权限和磁盘连接') from exc


def _report_signature(registry, cube, stored, report):
    from spectrumagent.exports.common import safe_path
    run, relative, expected = report
    try:
        path = safe_path(registry.recycle.paths.artifact_root, relative)
        content = path.read_bytes()
        if sha256(content).hexdigest() != expected:
            raise ValueError()
        record = json.loads(content)
        if record['cube_id'] != cube or record['run_id'] != run:
            raise ValueError()
        files = [Path(stored.header_path), Path(stored.data_path)]
        base = os.path.commonpath([file.parent for file in files])
        return 'full:' + cube_content_hash(*(record['source_hashes'][file.relative_to(base).as_posix()]
                                            for file in files))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise DataError('RELINK_REPORT', '无法核对已有预处理报告，请检查项目产物目录') from exc


def _snapshot(registry, db, project, ids):
    if projects.current(db) != project or db.execute(
            'SELECT project_id FROM desktop_project WHERE singleton=1').fetchone() != (project,):
        raise projects.denied()
    rows = {}
    for cube in ids:
        registry.recycle.coordinator.check(cube)
        row = db.execute("""SELECT d.payload,d.raw,s.signature,e.header_sha256 FROM dataset_registry d
            LEFT JOIN dataset_source_signature s ON s.cube_id=d.id
            LEFT JOIN dataset_external_annotation e ON e.cube_id=d.id
            WHERE d.id=? AND d.project_id=?""", (cube, project)).fetchone()
        if not row:
            raise projects.denied()
        report = db.execute("""SELECT p.id,a.relative_path,a.sha256 FROM preprocess_run p
            JOIN preprocess_artifact a ON a.run_id=p.id AND a.kind='report'
            WHERE p.cube_id=? AND p.status='succeeded' ORDER BY p.created_at DESC,p.id DESC LIMIT 1""",
            (cube,)).fetchone()
        rows[cube] = (*row, report)
    return rows


def _check(registry, cube, stored, raw, signature, annotated_header, report, candidate, batch):
    try:
        registry._read_stored(stored, bool(raw))
    except DataError:
        pass
    else:
        raise DataError('RELINK_ONLINE', '原位置已可用，请重新扫描')
    if candidate.header_path == stored.header_path and candidate.data_path == stored.data_path:
        raise DataError('RELINK_SAME', '请选择移动后的新位置')
    current = registry._read_stored(candidate, bool(raw))
    from spectrumagent.data.readers.measurement import legacy_metadata
    expected = legacy_metadata(stored.metadata)
    if expected.get('scale_source') == 'unknown' and 'scale_source' not in stored.metadata:
        expected['scale_source'] = current.metadata['scale_source']
    if current.metadata != expected:
        raise DataError('RELINK_METADATA', '头文件内容与登记记录不一致')
    if annotated_header and _hash(Path(current.header_path)) != annotated_header:
        raise DataError('RELINK_CONFLICT', '头文件与接入已有标注时的记录不一致')
    actual = source_signature(current)
    if signature and signature != actual:
        raise DataError('RELINK_CONFLICT', '文件内容与导入记录不一致')
    if report:
        expected = _report_signature(registry, cube, stored, report)
        if (actual if actual.startswith('full:') else source_signature(current, full=True)) != expected:
            raise DataError('RELINK_CONFLICT', '源文件与预处理报告中的内容不一致')
        level = 'full'
    elif signature:
        level = signature.split(':')[0]
    elif batch:
        raise DataError('RELINK_LEGACY', '旧记录缺少内容指纹，请单独定位并核对')
    else:
        level = 'metadata'
    return level, actual


def relink_sources(registry, request):
    from .registry import absolute
    ids = [str(item) for item in request.cube_ids]
    project = str(request.project_id)
    if len(ids) != len(set(ids)) or (not request.directory and len(ids) != 1):
        raise DataError('INVALID_RELINK', '批量重连需选择新目录，且样品不可重复')
    with connect_database(registry.database) as db:
        db.execute('BEGIN')
        snapshot = _snapshot(registry, db, project, ids)
    adapter = TypeAdapter(SpectrumDataSet)
    datasets = {cube: adapter.validate_json(row[0]) for cube, row in snapshot.items()}
    try:
        base = Path(os.path.commonpath([Path(path).parent for ds in datasets.values()
                                       for path in (ds.header_path, ds.data_path)]))
    except ValueError as exc:
        raise DataError('RELINK_ROOT', '原路径跨盘，请按磁盘分批选择') from exc
    target = absolute(request.path)
    if request.directory:
        if not target.is_dir():
            raise DataError('RELINK_ROOT', '新目录不可用，请检查路径')
        root = target
    else:
        ds = datasets[ids[0]]
        if target.name != Path(ds.header_path).name or Path(ds.header_path).parent != base:
            raise DataError('RELINK_NAME', '请选同名头文件。头文件和数据在不同子目录时请使用目录重连')
        root = target.parent
    items, changes, stamps = [], {}, {}
    claimed = set()
    for cube, stored in datasets.items():
        _, raw, signature, annotated_header, report = snapshot[cube]
        old = Path(stored.header_path)
        item = dict(cube_id=cube, source=str(old), target=str(root / old.relative_to(base)), level='blocked')
        items.append(item)
        try:
            header = Path(item['target']).resolve()
            data = (root / Path(stored.data_path).relative_to(base)).resolve()
            if not all(p.is_relative_to(root) and p.is_file() for p in (header, data)):
                raise DataError('RELINK_MISSING', '缺少同名头文件或配套数据文件，或路径超出新目录')
            key = os.path.normcase(str(header))
            registry.recycle.coordinator.check(key=(key, raw))
            with connect_database(registry.database) as db:
                exists = db.execute('SELECT 1 FROM dataset_registry WHERE header_key=? AND raw=?', (key, raw)).fetchone()
            if exists or (key, raw) in claimed:
                raise DataError('RELINK_DUPLICATE', '新路径在此读取模式下已有登记')
            candidate = replace(stored, header_path=str(header), data_path=str(data))
            before = (_stamp(header), _stamp(data))
            level, actual = _check(registry, cube, stored, raw, signature, annotated_header, report, candidate, len(ids) > 1)
            if before != (_stamp(header), _stamp(data)):
                raise DataError('SOURCE_CHANGED', '核对期间文件发生变化')
            claimed.add((key, raw))
            item.update(level=level, target=str(header), data_path=str(data))
            changes[cube] = (key, json.dumps(candidate.as_dict(), ensure_ascii=False), actual)
            stamps[cube] = before
        except DataError as exc:
            item['reason'] = exc.payload.detail
        except (OSError, RuntimeError):
            item['reason'] = '文件或目录不可读，请检查磁盘连接和访问权限'
    token = sha256(json.dumps([project, snapshot, items, changes, stamps], sort_keys=True).encode()).hexdigest()
    result = dict(old_root=str(base), items=items, preview_token=token, applied=[])
    if request.preview_token is None:
        return result
    stale = registry._import_conflict('RELINK_STALE', '文件或项目记录已改变，请重新预览')
    if token != request.preview_token or not changes:
        raise stale
    if not request.accept_partial and any(i['level'] in ('metadata', 'sample') for i in items):
        raise DataError('RELINK_CONFIRM', '缺少完整内容校验，请先人工核对文件')
    with registry.recycle.coordinator.job(), registry.lock:
        paths = {i['cube_id']: (Path(i['target']), Path(i['data_path'])) for i in items if i['cube_id'] in changes}
        with connect_database(registry.database) as db:
            if _snapshot(registry, db, project, ids) != snapshot:
                raise stale
            if projects.has_active_work(db, project, include_unfinished=False):
                raise projects.project_busy()
        registry.storage_guard.add_sources({p.parent for pair in paths.values() for p in pair})
        with connect_database(registry.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if _snapshot(registry, db, project, ids) != snapshot:
                raise stale
            if projects.has_active_work(db, project, include_unfinished=False):
                raise projects.project_busy()
            for cube, (key, payload, signature) in changes.items():
                raw = snapshot[cube][1]
                registry.recycle.coordinator.check(key=(key, raw))
                if db.execute('SELECT 1 FROM dataset_registry WHERE header_key=? AND raw=?', (key, raw)).fetchone():
                    raise stale
                try:
                    if tuple(_stamp(p) for p in paths[cube]) != stamps[cube]:
                        raise stale
                except OSError as exc:
                    raise stale from exc
                db.execute('UPDATE dataset_registry SET header_key=?,payload=? WHERE id=? AND project_id=?',
                           (key, payload, cube, project))
                db.execute('INSERT OR IGNORE INTO dataset_source_signature VALUES (?,?)', (cube, signature))
    result['applied'] = list(changes)
    return result
