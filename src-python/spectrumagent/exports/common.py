from contextlib import ExitStack, contextmanager
from threading import local
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import UUID, uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.contracts import fingerprint
from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage


FILES = frozenset({'data.csv', 'data.npz', 'data.mat', 'processed_cube.img',
                   'processed_cube.hdr', 'meta.json', 'manifest.json', 'region_map.npz',
                   'row_missing.npz', 'fitted_states.json'})
EXPORT_BLOCK_BYTES = 16 * 1024 * 1024


def tile_width(width, *bands):
    # Leave space for raw, converted and replay intermediates, all float64.
    return max(1, min(width, EXPORT_BLOCK_BYTES // max(1, max(bands) * 8 * 8)))


_pinned = local()


@contextmanager
def pinned_source_digests():
    """One synchronous verification window. Never share handles with another worker."""
    previous = getattr(_pinned, 'window', None)
    with ExitStack() as stack:
        _pinned.window = stack, {}
        try:
            yield
        finally:
            _pinned.window = previous


def digest(path, *, pin=None):
    window = getattr(_pinned, 'window', None)
    if window is None:
        return _file_digest(path)
    stack, verified = window
    path = Path(path)
    if path not in verified:
        if pin is None:
            return _file_digest(path)
        # Only the raw raster is enrolled, under continuous Windows write exclusion.
        stack.enter_context(pin(path))
        identity = path.stat()
        if not identity.st_ino:
            return _file_digest(path)
        verified[path] = identity, _file_digest(path)
    original, value = verified[path]
    current = path.stat()
    if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
            original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns):
        raise DataError('EXTRACTION_SOURCE_CHANGED', '核验期间原图已变化，请重新核对。')
    return value


def _file_digest(path):
    value = sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def _containment_path(path):
    """Compare resolved DOS/UNC aliases; leave other device namespaces distinct."""
    if isinstance(path, PureWindowsPath):
        drive = path.drive
        if drive.upper().startswith('\\\\?\\UNC\\'):
            drive = '\\\\' + drive[8:]
        elif (len(drive) == 6 and drive.startswith('\\\\?\\')
              and drive[4].isascii() and drive[4].isalpha() and drive[5] == ':'):
            drive = drive[4:]
        else:
            return path
        return PureWindowsPath(drive + path.root, *path.parts[1:])
    return path


def safe_path(root, relative):
    part = PurePosixPath(relative)
    if (not relative or part.is_absolute() or '..' in part.parts or '\\' in relative
            or ':' in relative or any(ord(c) < 32 for c in relative)):
        raise DataError('INVALID_EXPORT_REF', '导出引用必须为项目内相对路径')
    root = Path(root).resolve()
    target = root.joinpath(*part.parts).resolve()
    # Windows non-strict realpath may retain \\?\ when a concurrent mkdir
    # changes ERROR_PATH_NOT_FOUND to ERROR_FILE_NOT_FOUND during resolution.
    # Resolve links first, then compare equivalent DOS/UNC namespace spellings.
    checked_root, checked_target = _containment_path(root), _containment_path(target)
    if not checked_target.is_relative_to(checked_root):
        raise DataError('INVALID_EXPORT_REF', '导出引用越出项目目录')
    # Preserve the root's namespace for guarded I/O, including explicit prefixes.
    return root.joinpath(*checked_target.relative_to(checked_root).parts)


def write_json(path, value):
    storage.resolve_write(path, kind='EXPORT_CREATE').write_text(
        json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2), encoding='utf-8')


def source_dtype(stored):
    dtype = np.dtype(stored.dtype)
    if dtype.kind not in 'iuf' or dtype.name not in {
            'uint8', 'uint16', 'uint32', 'uint64', 'int8', 'int16', 'int32', 'int64',
            'float16', 'float32', 'float64'}:
        raise DataError('EXPORT_DTYPE_UNSUPPORTED', '导出仅支持实数数值源，复数源不受支持', dtype=dtype.name)
    return dtype


def storage_dtype(stored, precision, computed=False):
    original = source_dtype(stored)
    allowed = ('float64', 'float32_lossy') if computed else ('preserve', 'float32_lossy')
    if precision not in allowed:
        raise DataError('INVALID_EXPORT_PRECISION', '导出精度选项无效')
    return np.dtype('float32' if precision == 'float32_lossy' else 'float64') if computed or precision == 'float32_lossy' else original


def source_parts(stored):
    return {'source/header': digest(stored.header_path), 'source/data': digest(stored.data_path)}


def content_fingerprint(parts):
    return fingerprint({'profile': 'SA-EXPORT-INPUT-1',
                        'parts': [{'name': key, 'sha256': parts[key]} for key in sorted(parts)]})


def project_id(database):
    with connect_database(database) as db:
        return projects.require_project(db, projects.current(db))


class Instance:
    def __init__(self, paths, database):
        self.root = paths.product_root.resolve()
        self.project = project_id(database)
        self.export_id = str(uuid4())
        self.snapshot_id = 'snap-' + str(uuid4())
        self.relative = 'exports/instances/' + self.export_id
        self.target = safe_path(self.root, self.relative)
        self.created_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')

    def ref(self, filename):
        return self.relative + '/' + filename

    @contextmanager
    def staging(self):
        storage.mkdir(self.target.parent, parents=True, exist_ok=True)
        self.folder = safe_path(self.root, 'exports/instances/.export-' + self.export_id)
        storage.mkdir(self.folder, exist_ok=False)
        try:
            yield self
        finally:
            if self.folder.exists():
                storage.rmtree(self.folder)

    def manifest(self, metadata, provenance, region_map=None):
        write_json(self.folder / 'meta.json', metadata)
        files = [{'filename': p.name, 'relative_path': self.ref(p.name),
                  'sha256': digest(p), 'bytes': p.stat().st_size}
                 for p in sorted(self.folder.iterdir()) if p.name in FILES and p.name != 'manifest.json']
        value = {'schema_version': 2, 'export_id': self.export_id, 'snapshot_id': self.snapshot_id,
                 'project_id': self.project, 'scope': metadata['export']['scope'],
                 'format': metadata['export']['container'], 'provenance': provenance,
                 'region_map': region_map, 'files': files}
        write_json(self.folder / 'manifest.json', value)
        return value

    def publish(self, manifest):
        # UUID directories never replace a previous export. The manifest is
        # visible only after the entire sibling directory has been published.
        if self.target.exists():
            raise DataError('EXPORT_INSTANCE_EXISTS', '导出实例已存在')
        storage.replace(self.folder, self.target)
        data = next(p for p in manifest['files'] if p['filename'] in {'data.csv', 'data.npz', 'data.mat', 'processed_cube.img'})
        return {'export_id': self.export_id, 'snapshot_id': self.snapshot_id, 'status': 'succeeded',
                'scope': manifest['scope'], 'format': manifest['format'], 'files': manifest['files'],
                'path': str(self.target / data['filename']), 'directory': str(self.target),
                'sha256': data['sha256'], 'manifest_relative_path': self.ref('manifest.json')}


def read_manifest(paths, database, export_id):
    try:
        identifier = str(UUID(str(export_id)))
    except ValueError:
        raise DataError('INVALID_EXPORT_ID', '导出实例 ID 无效') from None
    root = paths.product_root.resolve()
    path = safe_path(root, 'exports/instances/' + identifier + '/manifest.json')
    if not path.is_file():
        raise DataError('EXPORT_NOT_FOUND', '导出实例不存在')
    value = json.loads(path.read_text('utf-8'))
    if value.get('export_id') != identifier or value.get('project_id') != project_id(database):
        raise DataError('EXPORT_NOT_FOUND', '导出实例不属于当前项目')
    return value


def export_file(paths, database, export_id, filename):
    if filename not in FILES:
        raise DataError('INVALID_EXPORT_REF', '导出文件名不在白名单内')
    manifest = read_manifest(paths, database, export_id)
    relative = 'exports/instances/' + manifest['export_id'] + '/' + filename
    entry = next((f for f in manifest['files'] if f['filename'] == filename and f['relative_path'] == relative), None)
    if filename != 'manifest.json' and entry is None:
        raise DataError('EXPORT_NOT_FOUND', '此实例没有该文件')
    path = safe_path(paths.product_root, relative)
    if not path.is_file() or (entry and (path.stat().st_size != entry['bytes'] or digest(path) != entry['sha256'])):
        raise DataError('EXPORT_FILE_CHANGED', '导出文件缺失或内容发生变化')
    return path
