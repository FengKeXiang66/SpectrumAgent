"""Read-only S05 projections. Never materialize a working session or a save ticket."""
import base64
from collections import Counter
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from typing import Annotated

import numpy as np
from PIL import Image
from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import folders, class_binding, image_class, references
from .automatic import UNRESOLVED
from .draft import Input
from .engines.sam import unpacked
from .preparation import ACTIVE, Preparation, UUIDText
from .raster import polygon_mask, rle_window


class OverviewRead(Input):
    cube_ids: Annotated[list[UUIDText], Field(min_length=1, max_length=200)]
    for_training: bool = False


def _status(job, revision, saved, dirty):
    if job:
        if job['status'] in ACTIVE:
            return 'processing', 0
        if job['status'] in ('failed', 'interrupted') or job.get('needs_refresh'):
            return 'failed', 0
        if job['status'] == 'ready':
            if saved and job.get('saved_revision') == revision:
                return 'saved', 0
            review = job.get('image_review') or {}
            if review.get('revision') == revision and review.get('status') == 'no_target':
                return 'no_target', 0
            pending = sum(c['status'] in UNRESOLVED for c in job['candidates'])
            if pending:
                return 'pending', pending
            if review.get('revision') == revision and review.get('status') == 'checked':
                return 'checked', 0
            if job['candidates'] or job.get('covered_count') or dirty:
                return 'pending', 0  # Whole-image review still required.
            return 'empty', 0
        if job['status'] == 'canceled':
            return 'canceled', 0
    return ('draft' if dirty else 'saved' if saved else 'new'), 0


def _round_targets(db, token):
    data = references.load(db, token)
    references.check_band_versions(db, data)
    references.check_permissions(db, data, data['targets'])
    members = {r['cube_id'] for r in data['examples']}
    proofs = {cube: tuple(fields) for cube, *fields in db.execute("""
        SELECT p.cube_id,p.operation,p.source_hash,p.parts,c.annotation_version_id,c.document_sha256
        FROM annotation_reference_proof p JOIN annotation_confirmation_state c USING(cube_id)
        JOIN annotation_draft d ON d.cube_id=p.cube_id AND d.revision=c.draft_revision
        WHERE p.cube_id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(members)),))}
    if any(proofs.get(r['cube_id']) != (r['operation'],r['source_hash'],r['parts'],r['version'],r['document_hash'])
           for r in data['examples']):
        return {}
    return {key: target['source'] for key, target in data['targets'].items()}


def _progress(db, cube, job, state, pending, current, checked, rounds):
    """Read-only triage. Never grants a prefill or publication ticket."""
    reason = ''
    risk = None
    deferred = False
    if state == 'new' and current and current['status'] in ('skip', 'stale'):
        state = 'skipped' if current['status'] == 'skip' else 'stale'
    if job and state in ('pending', 'empty', 'checked'):
        expected = job.get('folder_check') or {}
        candidates = job['candidates']
        deferred = any(c['status']=='later' for c in candidates)
        if not job.get('image_label_id'):
            state, reason = 'legacy', '旧版轮次，请查看历史标注或重新准备'
        elif expected.get('binding_version') and class_binding.live(
                db, cube, job, expected, checked, current=current) != expected:
            state, reason = 'stale', class_binding.STALE
        elif (job.get('request') or {}).get('reference_id'):
            token = job['request']['reference_id']
            if token not in rounds:
                try:
                    rounds[token] = _round_targets(db, token)
                except (DataError, KeyError, TypeError, ValueError):
                    rounds[token] = {}
            if rounds[token].get(cube) != job['baseline']:
                state, reason = 'stale', references.STALE
        if state == 'pending':
            issue = next((c for c in candidates if c['status'] in UNRESOLVED and not c.get('batch_allowed')), None)
            if issue:
                risk, reason = 'segmentation', issue.get('reason') or '请核查轮廓'
        if state == 'pending' and not pending:
            state = 'whole'
    needs = state in ('pending','whole','empty','legacy','stale','draft')
    priority = 1 if risk else 3 if needs else 9
    return dict(status=state, risk=risk, needs_review=needs, deferred=deferred,
                priority=priority + (10 if deferred else 0), reason=reason)


def _preparing(db, project):
    row = db.execute("""SELECT status,payload FROM annotation_preparation WHERE project_id=?
                        ORDER BY rowid DESC LIMIT 1""", (project,)).fetchone()
    if not row:
        return {}
    job = Preparation.decode(*row)
    result = {}
    executing = set(job.get('execute_ids',job['request']['cube_ids']))
    for item in job['items']:
        status = item['status']
        if status in ('pending','processing') and item['cube_id'] not in executing:
            status = 'not_attempted'
        if status in ('pending', 'processing'):
            status = 'processing' if row[0] in ACTIVE else 'canceled' if row[0]=='canceled' else 'failed'
        if status == 'not_attempted':
            status = 'canceled' if row[0]=='canceled' else 'skipped'
        if status in ('processing','failed','canceled','skipped'):
            result[item['cube_id']] = status
    return result


def _rows(db, ids, *, thumbnail_only=False, cache=None):
    # A directory name alone never establishes the true class. Keep the latest
    # rule even when undone so a superseded mapping cannot become active again.
    project = projects.current(db)
    from spectrumagent.api.registry import DatasetRegistry
    from spectrumagent.storage.guard import for_database
    cache = {} if cache is None else cache
    sources = for_database(db.execute('PRAGMA database_list').fetchone()[2]).sources
    band_stamp = cache.get('bands')
    checked, rounds = cache.setdefault('tables', {}), cache.setdefault('rounds', {})
    if not thumbnail_only and 'preparing' not in cache:
        cache['preparing'] = _preparing(db, project)
    preparing = {} if thumbnail_only else cache['preparing']
    rows = db.execute("""
        SELECT d.id, CASE WHEN json_valid(d.payload) THEN json_extract(d.payload,'$.header_path') END, a.revision,
               v.id, c.draft_revision, c.document_sha256, j.ref, j.status, j.payload,
               i.header, i.live, i.same_class, b.mode, b.undone, l.name, l.color_hex,
               i.batch_id, i.label_id,
               (SELECT count(*) FROM sample_label s WHERE s.project_id=d.project_id AND s.cube_id=d.id),
               EXISTS(SELECT 1 FROM sample_label s WHERE s.project_id=d.project_id
                      AND s.cube_id=d.id AND s.label_id=i.label_id),
               d.payload,d.raw,d.header_key,ss.signature,m.revision,bs.revision,
               (SELECT e.batch_id FROM folder_expectation e WHERE e.cube_id=d.id ORDER BY e.rowid DESC LIMIT 1),
               (SELECT COUNT(DISTINCT an.label_id)>1 OR COUNT(an.label_id)>COUNT(active.id)
                FROM annotation an LEFT JOIN label active ON active.id=an.label_id
                  AND active.project_id=d.project_id AND active.deleted_at IS NULL AND active.is_background=0
                WHERE an.version_id=v.id AND an.pixel_count>0),
               subject.id,subject.name,subject.color_hex
        FROM dataset_registry d
        LEFT JOIN dataset_source_signature ss ON ss.cube_id=d.id
        LEFT JOIN dataset_measurement m ON m.cube_id=d.id
        LEFT JOIN dataset_band_selection bs ON bs.cube_id=d.id
        LEFT JOIN annotation_draft a ON a.cube_id=d.id
        LEFT JOIN annotation_version v ON v.rowid=(SELECT rowid FROM annotation_version
            WHERE cube_id=d.id ORDER BY version_no DESC LIMIT 1)
        LEFT JOIN annotation_confirmation_state c ON c.cube_id=d.id AND c.annotation_version_id=v.id
        LEFT JOIN annotation_auto_job j ON j.rowid=(SELECT max(rowid) FROM annotation_auto_job WHERE cube_id=d.id)
        LEFT JOIN folder_item i ON i.rowid=(SELECT max(old.rowid) FROM folder_item old
            JOIN folder_batch ob ON ob.id=old.batch_id WHERE old.cube_id=d.id AND ob.mode<>'expected'
            AND NOT EXISTS (SELECT 1 FROM folder_expectation e JOIN folder_batch newer ON newer.id=e.batch_id
                            WHERE e.cube_id=d.id AND newer.rowid>ob.rowid))
        LEFT JOIN folder_batch b ON b.id=i.batch_id AND b.project_id=d.project_id
        LEFT JOIN label l ON l.id=i.label_id AND l.project_id=d.project_id
            AND l.deleted_at IS NULL AND l.is_background=0
        LEFT JOIN label subject ON subject.project_id=d.project_id AND subject.deleted_at IS NULL
            AND subject.is_background=0 AND subject.id=(
                SELECT min(s.label_id) FROM sample_label s
                WHERE s.project_id=d.project_id AND s.cube_id=d.id HAVING count(*)=1)
        WHERE d.project_id=? AND d.id IN (SELECT value FROM json_each(?))
        """, (project, json.dumps(ids)))
    for (cube, header, revision, version, confirmed, digest, ref, status, payload,
         mapped, live, same, mode, undone, name, color, batch, label, attached, matches,
         registration, raw, header_key, signature, measurement, bands, expectation, read_only,
         sample_id, sample_name, sample_color) in rows:
        available, availability_reason, source_stamp, _ = DatasetRegistry.source_status(
            registration, raw, cache.setdefault('sources', {}), header_key)
        header = header if isinstance(header, str) else ''
        directory_ref, directory = folders.directory_identity(project, header, sources)
        revision = revision or 0
        saved = bool(version and (not revision or confirmed == revision))
        dirty = revision > 0 and not saved
        job = unpacked(payload) | dict(status=status, job_ref=ref) if ref else None
        state, pending = _status(job, revision, saved, dirty)
        current = class_binding.mapping(db, cube, checked)
        progress = _progress(db, cube, job, state, pending, current, checked, rounds)
        linked = (name and mode and live and not undone and header == mapped and matches)
        mixed = (attached > 1 or any(folders.kind(part) == '混合目录' for part in Path(header).parent.parts)
                 or (mode in ('prefill', folders.SPECTRAL) and not same))
        folder = dict(id=label, name=name, color=color) if linked and not mixed else None
        # Use the actual image class for the gallery and the agent's class
        # filter. A manual save may have superseded an old folder mapping.
        draft = image_class.inspect(db, cube) if dirty and not read_only else None
        target_id = (job or {}).get('image_label_id') or (draft or {}).get('label_id')
        if read_only or (draft and draft['read_only']):
            state, pending, folder = 'read_only', 0, None
            progress.update(status=state, needs_review=False, risk=None, deferred=False,
                            reason=image_class.READ_ONLY, priority=9)
        elif target_id:
            target = db.execute('SELECT id,name,color_hex FROM label WHERE project_id=? AND id=? '
                                'AND deleted_at IS NULL AND is_background=0', (project, target_id)).fetchone()
            if target:
                folder = dict(id=target[0], name=target[1], color=target[2])
        elif sample_id:
            folder = dict(id=sample_id, name=sample_name, color=sample_color)
        elif current and current.get('label_id'):
            folder = dict(id=current['label_id'], name=current['name'], color='#64748b')
        # Refreshes can replace masks without changing the job ref.
        stamp = sha256(payload or b'')
        spectral = bool(pending and (job.get('request', {}).get('reference_id') or job.get('folder_check')))
        if current:
            stamp.update(json.dumps(current, sort_keys=True).encode())
        stamp.update(json.dumps(progress, sort_keys=True).encode())
        if spectral:
            # A changed reference may be outside this page. Invalidate the
            # spectral overlays using ledger revisions only, without image I/O.
            if band_stamp is None:
                versions = db.execute("""SELECT d.id,a.revision,c.document_sha256,p.operation,o.cube_id
                    FROM dataset_registry d
                    JOIN annotation_reference_proof p ON p.cube_id=d.id
                    LEFT JOIN annotation_review_open o ON o.cube_id=d.id
                    LEFT JOIN annotation_draft a ON a.cube_id=d.id
                    LEFT JOIN annotation_confirmation_state c ON c.cube_id=d.id
                    WHERE d.project_id=? ORDER BY d.id""", (project,)).fetchall()
                settings = db.execute("""SELECT d.id,s.revision,m.revision FROM dataset_registry d
                    LEFT JOIN dataset_band_selection s ON s.cube_id=d.id
                    LEFT JOIN dataset_measurement m ON m.cube_id=d.id
                    WHERE d.project_id=? AND (s.revision IS NOT NULL OR m.revision IS NOT NULL)
                    ORDER BY d.id""", (project,)).fetchall()
                usage = db.execute("""SELECT identity,revision FROM annotation_reference_usage
                    WHERE project_id=? ORDER BY identity""", (project,)).fetchall()
                band_stamp = sha256(json.dumps([settings, versions, usage, folders.catalog(db, project)]).encode()).digest()
                cache['bands'] = band_stamp
            stamp.update(band_stamp)
        stamp.update(json.dumps([digest, version, batch, label, folder, status, ref, header, same, live,
                                 mode, undone, attached, matches, revision, directory_ref, source_stamp,
                                 available, raw, header_key, signature, measurement, bands, expectation]).encode())
        stamp.update(registration.encode())
        summary = dict(cube_id=cube, revision=revision, job_ref=ref, status=state, pending=pending,
                       available=available, availability_reason=availability_reason,
                       directory_ref=directory_ref, directory=directory,
                       spectral=spectral, has_saved_version=bool(version),
                       dirty=dirty, folder=folder, mixed=bool(mixed),
                       overlay=bool(revision or version or pending), stamp=stamp.hexdigest(),
                       error=(job.get('needs_refresh') or (job.get('error') or {}).get('detail')) if job else None)
        summary.update(progress)
        # Batch receipts cannot supersede newer manual work or a new completed job.
        # The transient queue state is independent of the thumbnail cache key.
        queued = preparing.get(cube)
        if queued and (state == 'new' or queued=='processing' and state in ('empty','pending','failed','canceled')):
            summary.update(status=queued, risk=None, needs_review=False, priority=9,
                           reason='', deferred=False)
        yield summary, job


def training_rows(db, ids):
    """Apply the same selection checks to the picker and named chat scopes."""
    confirmed = set(image_class.confirmed_cube_ids(db, only=set(ids)))
    cache = {}
    for offset in range(0, len(ids), 200):
        for row, _ in _rows(db, ids[offset:offset+200], cache=cache):
            if not row['available']:
                issue = '来源不可用'
            elif row['status'] == 'read_only':
                issue = '历史标注只读'
            elif row['dirty']:
                issue = '标注未保存'
            elif row['needs_review']:
                issue = '标注待核对'
            elif row['status'] != 'saved':
                issue = '标注未就绪'
            elif not row['folder'] or row['cube_id'] not in confirmed:
                issue = '类别或保存版本需核对'
            else:
                issue = None
            yield dict(row, training_issue=issue)


def overview(service, identifier, request):
    with connect_database(service.paths.database) as db:
        db.execute('BEGIN')
        projects.require(db, 'cube', str(identifier))
        items = list(training_rows(db, request.cube_ids)) if request.for_training else [
            summary for summary, _ in _rows(db, request.cube_ids)]
        if len(items) != len(set(request.cube_ids)):
            raise projects.denied()
        return dict(items=items)


def _document(db, paths, cube):
    row = db.execute('SELECT document_json FROM annotation_draft WHERE cube_id=? AND revision>0',
                     (cube,)).fetchone()
    if row:
        return json.loads(row[0])
    saved = db.execute('SELECT snapshot_ref FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1',
                       (cube,)).fetchone()
    if saved:
        path = (paths.snapshots / saved[0] / 'annotation.json').resolve()
        if not path.is_relative_to((paths.snapshots / cube).resolve()):
            raise DataError('INVALID_SNAPSHOT_REF', '标注快照目录与图片不一致')
        return json.loads(path.read_text('utf-8'))
    return dict(regions=[], classes=[])


def thumbnail(service, identifier):
    cube = str(identifier)
    auto = service.automatic
    with auto.registry.recycle.coordinator.job(), auto.lock:
        with connect_database(service.paths.database) as db:
            db.execute('BEGIN')
            projects.require(db, 'cube', cube)
            row, job = next(_rows(db, [cube], thumbnail_only=True))
            document = _document(db, service.paths, cube)
            labels = {key: (name, color) for key, name, color in db.execute(
                'SELECT id,name,color_hex FROM label WHERE project_id=? AND deleted_at IS NULL',
                (projects.current(db),))}
        shape = auto.registry.get(cube)[0].shape[:2]
        # Read the image class under the same lock as the candidate masks.
        view = auto._describe(cube, job) if row['pending'] else None
    if view and (view['current_revision'] != row['revision']
                 or auto.sam.superpixels.source_identity(cube)[0] != job['baseline']):
        raise DataError('AUTO_CHANGED', '候选或源文件已变化，请重新核对')
    return _render(shape, document, row, job, view, labels)


def region_legend(shape, document, job, view, labels, rgba=None):
    """Count the same visible regions in the workbench and on the overview card."""
    counts = Counter()
    neutral = ('未分配', '#94a3b8')

    def paint(window, mask, entry):
        if mask.any():
            counts[entry] += 1
            if rgba is not None:
                rgba[window][mask] = (*bytes.fromhex(entry[1].lstrip('#')), 158)

    # Reverse paint order matches confirmation._counts, including erased and
    # fully covered regions. Only allocate raster buffers for visible cards.
    remaining = np.ones(shape, dtype=bool)
    for region in reversed(document['regions']):
        geometry = region['geometry']
        if geometry['type'] == 'polygon':
            window, mask = np.s_[:, :], polygon_mask(shape, geometry['points'])
        else:
            window, mask = rle_window(geometry['rows'], shape)
        mask &= remaining[window]
        if region['op'] == 'add':
            label = document['classes'][region['class_index']]
            paint(window, mask, (label['name'], label['color']))
        elif region['op'] == 'uncertain':
            paint(window, mask, ('不确定', '#94a3b8'))
        remaining[window][mask] = False
    pending = 0
    if view:
        displayed = {c['candidate_ref']: c for c in view['candidates']}
        for candidate in job['candidates']:
            item = displayed[candidate['candidate_ref']]
            if item['status'] in UNRESOLVED:
                pending += 1
                entry = labels.get(item.get('draft_label_id'), neutral)
                if rgba is None:
                    if candidate['rows']:
                        counts[entry] += 1
                else:
                    window, mask = rle_window(candidate['rows'], shape)
                    paint(window, mask, entry)
    return pending, [dict(name=name, color=color, count=n) for (name, color), n in counts.items()]


def _render(shape, document, row, job, view, labels):
    rgba = np.zeros((*shape, 4), dtype=np.uint8)
    pending, legend = region_legend(shape, document, job, view, labels, rgba)
    image = Image.fromarray(rgba)
    image.thumbnail((384, 384), Image.Resampling.BOX)
    stream = BytesIO()
    image.save(stream, format='PNG')
    return dict(stamp=row['stamp'], revision=row['revision'], pending=pending,
                issue=(view.get('folder_issue') or view.get('reference_issue')) if view and view.get('folder_check') else None,
                png_base64=base64.b64encode(stream.getvalue()).decode(),
                legend=legend)
