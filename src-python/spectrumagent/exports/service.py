import json
import os
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage
from . import metadata, region_map, snapshots, writers
from .common import Instance, content_fingerprint, digest, safe_path, source_dtype, source_parts, storage_dtype, tile_width
from .statistics import MissingScan


def annotation(sessions, cube_id, fmt, annotation_version_id=None, precision='preserve', *, _run=None):
    if fmt not in ('csv', 'npz', 'mat'):
        raise DataError('INVALID_EXPORT_FORMAT', '请选择 CSV、NPZ 或 MAT')
    cube_id = str(cube_id)
    stored, _ = sessions.registry.get(cube_id)
    original = source_dtype(stored)  # Refuse complex before any cast or writer.
    dtype = storage_dtype(stored, precision, computed=_run is not None)
    snap = _run['snapshot'] if _run else snapshots.capture(sessions, cube_id, annotation_version_id)
    labels = snap.label_map
    if labels.shape != tuple(stored.shape[:2]) or labels.dtype != np.int32 or np.any(labels < -2):
        raise DataError('INVALID_SNAPSHOT_REF', 'label_map 形状或编码无效')
    row, col = np.nonzero(labels >= 0)
    if not len(row):
        raise DataError('ANNOTATION_EMPTY', '已保存标注中没有已确认像素')
    classes = {str(c['index']): c['name'] for c in snap.document['classes']}
    if any(str(i) not in classes for i in np.unique(labels[row, col])):
        raise DataError('INVALID_SNAPSHOT_REF', '标注类别映射不完整')
    regions, index = region_map.replay(snap.document, cube_id, stored.shape)
    region_ids = [index[v]['region_id'] if v >= 0 else -1 for v in regions[row, col]]
    row_ids = [f'px-{r:06d}-{c:06d}' for r, c in zip(row, col)]
    identifiers = dict(row_id=row_ids, source_id=[cube_id]*len(row),
                       region_id=[v if v != -1 else '' for v in region_ids],
                       sample_id=['']*len(row), group_id=['']*len(row))
    rows = dict(row_ids=row_ids, source_ids=identifiers['source_id'], region_ids=region_ids,
                sample_ids=[None]*len(row), group_ids=[None]*len(row), grouping_scope_id=None,
                grouping_basis='unknown', sample_mapping_status='unknown')
    spatial = dict(coordinate_base=0, rows=row.tolist(), cols=col.tolist(), source_shapes={cube_id:list(stored.shape[:2])})
    from spectrumagent.preprocess.export import raw_dataset
    dataset = raw_dataset(stored) if _run else sessions.registry.readable(cube_id, raw=True)[0]
    sources = _run['sources'] if _run else source_parts(stored)
    parts = {**sources, **snap.parts}
    bands = _run['bands'] if _run else stored.shape[2]
    if _run:
        parts['run/report.json'] = _run['report_hash']
    instance = Instance(sessions.paths, sessions.database)
    with instance.staging():
        descriptor = region_map.write(instance, regions, index, stored.shape)
        scan = MissingScan(bands, table=True)
        processing = fitting = output_values = None
        options = {}
        if _run:
            from spectrumagent.preprocess.export import mismatch
            try:
                processing, fitting = metadata.processing_report(instance, _run['report'])
            except (ValueError, TypeError, KeyError, ValidationError):
                raise mismatch() from None
            output_values = metadata.report_values(_run['report'])
            options = dict(replay=_run['replay'], bands=bands, peak_bands=_run['peak_bands'])
        writers.table(instance, dataset, labels, identifiers, row, col, fmt, dtype, scan, **options)
        meta = metadata.build(instance, shape=[len(row), bands], source_dtype=original.name, dtype=dtype.name,
            precision=precision, data_fingerprint=content_fingerprint(parts), axis=metadata.axis(bands, _run['report'].get('wavelengths'), _run['report']) if _run else metadata.axis(bands, dataset.wavelengths or None),
            missing=scan.metadata(), container=fmt, filename='data.'+fmt, rows=rows, spatial=spatial,
            processing=processing, fitting=fitting, output_values=output_values, value_origin='computed' if _run else 'source',
            targets=dict(kind='classification', array_name='y', dtype='integer', unit=None, classes=classes, missing_count=0))
        missing_regions = sum(value == -1 for value in region_ids)
        if missing_regions:
            meta['values']['warnings'].append(f'{missing_regions} 个已确认像素无法从冻结文档确认区域归属')
        manifest = instance.manifest(meta, dict(annotation_version_id=snap.version_id, snapshot_ref=snap.snapshot_ref,
            input_fingerprint_profile='SA-EXPORT-INPUT-1', input_parts=parts,
            class_catalogue=snap.document['classes'], region_unassigned_rows=missing_regions,
            **(dict(run_id=_run['run_id']) if _run else dict(warning='数值含义未声明'))), descriptor)
        # Keep final comparison and publication in the save critical section.
        with sessions._lock, snapshots.publication_lock():
            snapshots.check(sessions, snap)
            if _run:
                from .run_table import check
                check(_run)
            if source_parts(stored) != sources or sessions.paths.product_root.resolve() != instance.root or instance.project != projects_current(sessions.database):
                raise snapshots.changed()
            result = instance.publish(manifest)
    return {**result, **(dict(run_id=_run['run_id']) if _run else {}), 'annotation_version_id': snap.version_id, 'n_spectra': len(row), 'warnings':meta['values']['warnings']}


def projects_current(database):
    with connect_database(database) as db:
        return projects.current(db)


def cube(runner, run_id, *, precision='float64', missing_storage='summary_only', format='envi'):
    from spectrumagent.preprocess.export import ReportReplay, raw_dataset, envi_header, mismatch
    if format == 'csv':
        raise DataError('CSV_CUBE_UNAVAILABLE', 'CSV 仅支持二维表，完整立方体请选择 ENVI')
    if format != 'envi':
        raise DataError('INVALID_EXPORT_FORMAT', '完整立方体本批仅支持 ENVI')
    if missing_storage not in ('summary_only', 'sidecar'):
        raise DataError('INVALID_EXPORT_MISSING_STORAGE', '立方体逐像素统计只允许摘要或外置')
    with connect_database(runner.database) as db:
        projects.require(db, 'preprocess', run_id)
        row = db.execute('SELECT cube_id,status,annotation_version_id FROM preprocess_run WHERE id=?', (str(run_id),)).fetchone()
        if row is None or row[1] != 'succeeded':
            raise DataError('EXPORT_RUN_NOT_READY', '仅可导出已成功的 run')
        entry = db.execute("SELECT relative_path FROM preprocess_artifact WHERE run_id=? AND kind='report'", (str(run_id),)).fetchone()
    if entry is None:
        raise mismatch()
    stored, _ = runner.registry.get(row[0])
    original = source_dtype(stored)
    dtype = storage_dtype(stored, precision, computed=True).newbyteorder('<')
    instance = Instance(runner.paths, runner.database)
    report_path = safe_path(runner.paths.artifact_root, entry[0])
    report_hash = digest(report_path)
    report = json.loads(report_path.read_text('utf-8'))
    if report['run_id'] != str(run_id) or report['cube_id'] != row[0] or report['annotation_version_id'] != row[2]:
        raise mismatch()
    sources = source_parts(stored)
    # RunEngine records both physical source files. Never replay against a
    # different source merely because the dimensions still happen to match.
    recorded = report['source_hashes']
    base = Path(os.path.commonpath([str(Path(stored.header_path).parent), str(Path(stored.data_path).parent)]))
    if (recorded.get(Path(stored.header_path).relative_to(base).as_posix()) != sources['source/header']
            or recorded.get(Path(stored.data_path).relative_to(base).as_posix()) != sources['source/data']):
        raise mismatch()
    replay = ReportReplay(report)
    bands, peak_bands = replay.dimensions(stored.shape[2])
    height, width, _ = stored.shape
    shape = [height, width, bands]
    parts = {**sources, 'run/report.json': report_hash}
    with instance.staging():
        try:
            processing, fitting = metadata.processing_report(instance, report)
        except (ValueError, TypeError, KeyError, ValidationError):
            raise mismatch() from None
        missing_map = None
        try:
            if missing_storage == 'sidecar':
                missing_map = np.lib.format.open_memmap(storage.resolve_write(instance.folder / '.row_counts.npy', kind='EXPORT_CREATE'),
                    mode='w+', dtype=np.uint64, shape=(height*width,))
            scan = MissingScan(bands, row_counts=missing_map)
            image = storage.resolve_write(instance.folder / 'processed_cube.img', kind='EXPORT_CREATE')
            with image.open('w+b') as stream:
                stream.truncate(height * width * bands * dtype.itemsize)
                block_width = tile_width(width, stored.shape[2], bands, peak_bands)
                dataset = raw_dataset(stored)
                for row_index in range(height):
                    for start in range(0, width, block_width):
                        block = dataset.read_region(row_index, row_index+1, start, min(start+block_width,width))[0]
                        with np.errstate(over='ignore', invalid='ignore'):
                            converted = replay.apply(block).astype(dtype,copy=False)
                        scan.update(converted)
                        for band in range(bands):
                            stream.seek(((band*height+row_index)*width+start)*dtype.itemsize)
                            stream.write(np.ascontiguousarray(converted[:,band]).tobytes())
            missing_ref = missing_sha = None
            if missing_map is not None:
                missing_map.flush()
                path = storage.resolve_write(instance.folder / 'row_missing.npz', kind='EXPORT_CREATE')
                np.savez_compressed(path, row_missing_counts=missing_map)
                missing_ref, missing_sha = instance.ref(path.name), digest(path)
        finally:
            if missing_map is not None:
                missing_map._mmap.close()
                storage.unlink(instance.folder / '.row_counts.npy', missing_ok=True)
        ax = metadata.axis(bands, report.get('wavelengths'), report)
        wavelengths = ax['wavelengths'] if ax['axis_kind'] == 'wavelength' else None
        storage.resolve_write(instance.folder / 'processed_cube.hdr', kind='EXPORT_CREATE').write_text(
            envi_header(shape, wavelengths, precision=precision), encoding='utf-8')
        meta = metadata.build(instance, shape=shape, source_dtype=original.name, dtype=dtype.name, precision=precision,
            data_fingerprint=content_fingerprint(parts), axis=ax, missing=scan.metadata(missing_storage, missing_ref, missing_sha),
            container='envi', filename='processed_cube.img', processing=processing, fitting=fitting, output_values=metadata.report_values(report))
        manifest = instance.manifest(meta, dict(run_id=str(run_id), annotation_version_id=row[2],
            input_fingerprint_profile='SA-EXPORT-INPUT-1', input_parts=parts,
            legacy_input_fingerprint=report.get('input_fingerprint'), code_version=report.get('code_version'), env=report.get('env')))
        if (digest(report_path) != report_hash or source_parts(stored) != sources
                or runner.paths.product_root.resolve() != instance.root or instance.project != projects_current(runner.database)):
            raise snapshots.changed()
        result = instance.publish(manifest)
    return {**result, 'run_id': str(run_id)}
