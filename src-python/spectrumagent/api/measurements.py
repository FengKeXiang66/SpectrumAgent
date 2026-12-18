"""Project-local declarations, kept outside immutable source metadata and annotations."""
from hashlib import sha256
import json
from uuid import UUID

from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.data.readers.measurement import Declaration, LABELS, norm
from .schemas import Envelope


class MeasurementRequest(Envelope):
    project_id: UUID
    cube_ids: list[UUID] = Field(min_length=1, max_length=200)
    preview: str | None = Field(default=None, pattern='^[a-f0-9]{64}$')
    declaration: Declaration | None = None


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def header_key(ds):
    # A declaration follows a relocation but never silently follows a change
    # of sensor, axis, raw layout, scale or other header conditions.
    metadata = {k: v for k, v in ds.metadata.items()
                if k not in ('scale_applied', 'scale_source', 'value_mode', 'value_description', 'measurement')}
    return digest([ds.shape, ds.dtype, ds.interleave, ds.wavelengths, ds.fwhm, metadata])


def declaration_conflicts(header, values):
    conflicts = list(header['conflicts'])
    for field, value in header['values'].items():
        if value not in ('', 'unknown') and norm(value) != norm(values[field]):
            conflicts.append(LABELS[field])
    return conflicts


def apply_declaration(ds, row):
    if not row:
        return
    revision, key, payload = row
    header = ds.metadata['measurement']
    values = json.loads(payload)
    conflicts = declaration_conflicts(header, values)
    if header_key(ds) != key:
        conflicts.append('源文件元数据已变化，请重新确认')
    ds.metadata['measurement'] = dict(source='manual', revision=revision, values=values,
                                      conflicts=conflicts, header=header)


def measurements(registry, request):
    ids = list(map(str, request.cube_ids))
    project = str(request.project_id)
    saving = request.declaration is not None
    if len(set(ids)) != len(ids) or saving != bool(request.preview):
        raise DataError('INVALID_REQUEST', '请核对测量声明及所选数据集')
    with registry.recycle.coordinator.job(), registry.lock, connect_database(registry.database) as db:
        db.execute('BEGIN IMMEDIATE' if saving else 'BEGIN')
        if projects.current(db) != project:
            raise projects.denied()
        items = []
        for cube in ids:
            ds, raw = registry.readable(cube, db=db)
            meta = ds.metadata
            info = meta['measurement']
            items.append(dict(cube_id=cube, raw=raw, scale_factor=meta['scale_factor'],
                              scale_source=meta['scale_source'], measurement=info,
                              key=header_key(ds)))
        token = digest([project, items])
        if saving:
            if request.preview != token:
                raise DataError('MEASUREMENT_STALE', '所选图片或声明已变化，请重新打开测量信息')
            values = request.declaration.model_dump()
            payload = json.dumps(values, ensure_ascii=False)
            conflicts = 0
            for item in items:
                prior = item['measurement']
                header = prior.get('header', prior)
                if declaration_conflicts(header, values):
                    conflicts += 1
                if prior['source'] == 'manual' and prior['values'] == values and not prior['conflicts']:
                    continue
                db.execute("""INSERT INTO dataset_measurement(cube_id,revision,header_key,payload)
                    VALUES (?,?,?,?) ON CONFLICT(cube_id) DO UPDATE SET revision=excluded.revision,
                    header_key=excluded.header_key,payload=excluded.payload""",
                    (item['cube_id'], prior['revision']+1, item['key'], payload))
            return dict(saved=len(ids), conflicts=conflicts)
        return dict(preview=token, items=items)
