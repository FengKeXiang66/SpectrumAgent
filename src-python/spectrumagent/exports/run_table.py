"""Bind a table export to a successful run's verified, explicit inputs."""
import json
import os
from pathlib import Path

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import snapshots
from .common import digest, safe_path, source_dtype, source_parts


def sessions_for(runner):
    if not hasattr(runner, 'export_sessions'):
        from spectrumagent.annotation.session import SessionStore
        runner.export_sessions = SessionStore(runner.registry, runner.paths)
    return runner.export_sessions


def export(runner, run_id, fmt, precision):
    from spectrumagent.preprocess.export import ReportReplay, mismatch
    from .service import annotation
    if fmt not in ('csv', 'npz', 'mat'):
        raise DataError('INVALID_EXPORT_FORMAT', '样本表请选择 CSV、NPZ 或 MAT')
    with connect_database(runner.database) as db:
        projects.require(db, 'preprocess', run_id)
        row = db.execute('SELECT cube_id,status,annotation_version_id,input_fingerprint,recipe_version_id FROM preprocess_run WHERE id=?', (run_id,)).fetchone()
        if row is None or row[1] != 'succeeded':
            raise DataError('EXPORT_RUN_NOT_READY', '仅可导出已成功的 run')
        entry = db.execute("SELECT relative_path,sha256 FROM preprocess_artifact WHERE run_id=? AND kind='report'", (run_id,)).fetchone()
    if entry is None:
        raise mismatch()
    path = safe_path(runner.paths.artifact_root, entry[0])
    try:
        report_hash = digest(path)
        report = json.loads(path.read_text('utf-8'))
        if (report_hash != entry[1] or report['run_id'] != run_id or report['cube_id'] != row[0]
                or report['annotation_version_id'] != row[2] or report['input_fingerprint'] != row[3]
                or report['recipe_version_id'] != row[4]):
            raise mismatch()
        if 'annotation_input' not in report:
            raise DataError('EXPORT_CALIBRATION_MISMATCH', 'run 缺少 annotation_input 标注内容证据；请基于已保存标注创建新 run，旧报告保持只读', missing_fields=['annotation_input'])
        sessions = sessions_for(runner)
        snap = snapshots.capture(sessions, row[0], row[2])
        if not snap.explicit or snap.version_id != row[2]:
            raise mismatch()
        evidence = report['annotation_input']
        if evidence != dict(version_id=snap.version_id, snapshot_ref=snap.snapshot_ref, parts=snap.parts):
            raise mismatch()
        stored, _ = runner.registry.get(row[0])
        source_dtype(stored)
        runner.registry._read_stored(stored, True)  # Retain registered physical-layout checks.
        sources = source_parts(stored)
        base = Path(os.path.commonpath([str(Path(stored.header_path).parent), str(Path(stored.data_path).parent)]))
        for name, file in [('header', stored.header_path), ('data', stored.data_path)]:
            if report['source_hashes'][Path(file).relative_to(base).as_posix()] != sources['source/'+name]:
                raise mismatch()
        replay = ReportReplay(report)
        bands, peak = replay.dimensions(stored.shape[2])
    except (OSError, KeyError, ValueError, TypeError, IndexError):
        raise mismatch() from None
    context = dict(run_id=run_id, snapshot=snap, report=report, replay=replay, bands=bands,
                   peak_bands=peak, report_path=path, report_hash=report_hash, sources=sources,
                   runner=runner, stored=stored, record=row, entry=entry,
                   artifact_root=runner.paths.artifact_root.resolve())
    return annotation(sessions, row[0], fmt, row[2], precision, _run=context)


def check(context):
    """Recheck the business binding immediately before publishing the instance."""
    runner = context['runner']
    try:
        with connect_database(runner.database) as db:
            row = db.execute('SELECT cube_id,status,annotation_version_id,input_fingerprint,recipe_version_id FROM preprocess_run WHERE id=?', (context['run_id'],)).fetchone()
            entry = db.execute("SELECT relative_path,sha256 FROM preprocess_artifact WHERE run_id=? AND kind='report'", (context['run_id'],)).fetchone()
        if (row != context['record'] or entry != context['entry']
                or runner.registry.get(context['snapshot'].cube_id)[0] != context['stored']
                or runner.paths.artifact_root.resolve() != context['artifact_root']
                or digest(context['report_path']) != context['report_hash']):
            raise snapshots.changed()
    except (DataError, OSError):
        raise snapshots.changed() from None
