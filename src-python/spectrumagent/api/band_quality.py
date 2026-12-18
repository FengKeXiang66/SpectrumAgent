"""Project-scoped quality previews. Only an explicit save updates the ledger."""
from collections import OrderedDict
import json
from pathlib import Path
from threading import Lock
from uuid import UUID

from pydantic import Field, StrictInt

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import spectral_quality as quality
from spectrumagent.data import DataError
from .measurements import digest, header_key
from .relink import source_signature
from .schemas import Envelope


class BandRequest(Envelope):
    project_id: UUID
    cube_ids: list[UUID] = Field(min_length=1, max_length=200)
    preview: str | None = Field(default=None, pattern='^[a-f0-9]{64}$')
    diagnose: UUID | None = None
    indices: list[StrictInt] | None = Field(default=None, max_length=8192)


def stamp(ds):
    try:
        files = [Path(p).stat() for p in (ds.header_path, ds.data_path)]
    except OSError as exc:
        raise DataError('SOURCE_CHANGED', '源文件不可用，请重新核对') from exc
    return digest([header_key(ds), ds.metadata['measurement'], ds.metadata['scale_applied'],
                   [(s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for s in files]])


def snapshot(registry, db, project, ids):
    if projects.current(db) != project:
        raise projects.denied()
    items = []
    for cube in ids:
        ds, _ = registry.readable(cube, db=db)
        count = ds.shape[2]
        if count > 8192:
            raise DataError('BAND_QUALITY', '单张图片超过 8192 个波段，超出诊断资源限制')
        try:
            axis_hash, unit = quality.axis_identity(ds)
            axis_issue = None
        except DataError as exc:
            if len(ids) > 1:
                raise
            # Keep a single image diagnosable even with an uninterpretable
            # wavelength or bandwidth unit. Never share such a selection.
            axis_hash, unit = header_key(ds), None
            axis_issue = exc.payload.detail
        if len(ids) > 1 and (not unit or not ds.wavelengths or ds.wavelengths[0] <= 0
                             or any(a >= b for a, b in zip(ds.wavelengths, ds.wavelengths[1:]))
                             or axis_hash != items[0]['axis_hash']):
            raise DataError('BAND_AXIS', '所选图片波长轴、单位或 FWHM 缺失或不一致，请分开配置')
        row = quality.selection(db, cube)
        indices = json.loads(row[3]) if row else list(range(count))
        items.append(dict(cube_id=cube, revision=row[0] if row else 0, axis_hash=axis_hash,
                          stamp=stamp(ds), indices=indices))
    token = digest([project, items])
    return dict(preview=token, unit=unit, count=count, wavelengths=ds.wavelengths, items=items,
                axis_issue=axis_issue)


class BandQuality:
    def __init__(self, registry):
        self.registry = registry
        self.lock = Lock()
        self.cache = OrderedDict()

    def request(self, request):
        ids = list(map(str, request.cube_ids))
        project = str(request.project_id)
        scan = str(request.diagnose) if request.diagnose else None
        saving = request.indices is not None
        if (len(ids) != len(set(ids)) or (scan and (scan not in ids or saving))
                or bool(scan or saving) != bool(request.preview)):
            raise DataError('INVALID_REQUEST', '请重新核对所选图片及波段配置')
        registry = self.registry

        def read(db):
            state = snapshot(registry, db, project, ids)
            if request.preview and request.preview != state['preview']:
                raise DataError('BAND_STALE', '源数据、测量信息或配置已变化，请重新打开波段质量')
            return state

        with registry.recycle.coordinator.job():
            with connect_database(registry.database) as db:
                db.execute('BEGIN')
                state = read(db)
            if not saving and not scan:
                return state
            if scan:
                item = state['items'][ids.index(scan)]
                key = (project, scan, item['stamp'], item['revision'])
                with self.lock:
                    if key not in self.cache:
                        ds, _ = registry.readable(scan)
                        if stamp(ds) != item['stamp']:
                            raise DataError('BAND_STALE', '源数据已变化，请重新打开波段质量')
                        result = quality.diagnose(ds)
                        if stamp(ds) != item['stamp']:
                            raise DataError('SOURCE_CHANGED', '诊断期间源文件变化，请重新打开波段质量')
                        self.cache[key] = result
                        if len(self.cache) > 4:
                            self.cache.popitem(last=False)
                    self.cache.move_to_end(key)
                    result = self.cache[key]
                with connect_database(registry.database) as db:
                    db.execute('BEGIN')
                    read(db)
                return result

            indices = request.indices
            quality.validate(indices, state['count'])
            # Use the same complete header+binary identity as frozen references.
            # Do the streaming I/O outside the SQLite write transaction.
            with connect_database(registry.database) as db:
                registered = dict(db.execute('SELECT cube_id,signature FROM dataset_source_signature '
                                             'WHERE cube_id IN (SELECT value FROM json_each(?))', (json.dumps(ids),)))
            hashes = {}
            for cube in ids:
                ds, _ = registry.readable(cube)
                expected = registered.get(cube)
                actual = source_signature(ds, full=not expected or expected.startswith('full:'))
                if expected and expected != actual:
                    raise DataError('SOURCE_CHANGED', ds.name+' 与登记时的源文件不一致，请核对后再配置波段')
                full = actual if actual.startswith('full:') else source_signature(ds, full=True)
                hashes[cube] = full.removeprefix('full:')
            with registry.lock, connect_database(registry.database) as db:
                db.execute('BEGIN IMMEDIATE')
                read(db)
                changed = 0
                for item in state['items']:
                    cube = item['cube_id']
                    row = quality.selection(db, cube)
                    if (item['indices'] == indices and
                            (not row or row[1:3] == (hashes[cube], item['axis_hash']))):
                        continue
                    db.execute("""INSERT INTO dataset_band_selection
                        (cube_id,revision,source_hash,axis_hash,indices) VALUES (?,?,?,?,?)
                        ON CONFLICT(cube_id) DO UPDATE SET revision=excluded.revision,
                        source_hash=excluded.source_hash,axis_hash=excluded.axis_hash,indices=excluded.indices""",
                        (cube, item['revision']+1, hashes[cube], item['axis_hash'], json.dumps(indices)))
                    changed += 1
                return dict(changed=changed)
