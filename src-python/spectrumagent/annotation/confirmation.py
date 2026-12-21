"""Server-issued, scope-bound save summaries and durable per-image receipts."""
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import numpy as np
from pydantic import Field, StrictBool

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.exports.snapshots import publication_lock
from . import contours
from .draft import Input, conflict, folder_suffix
from .raster import decode_rle, polygon_mask, rasterize_with_conflicts_v1
from .review import latest, update
from .publication import fingerprint
from .projection_io import project_config_path


class Selection(Input):
    include_suggestions: StrictBool = False
    directory_confirmation: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    batch_ref: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    cube_ids: Annotated[list[Annotated[str, Field(pattern=r'^[a-f0-9-]{36}$')]], Field(min_length=1, max_length=1000)]
    note: Annotated[str, Field(max_length=2000)] | None = None


class CancelSummary(Input):
    cancel_operation: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]


class Submit(Input):
    operation: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
    revisions: Annotated[dict[str, Annotated[int, Field(ge=0)]], Field(min_length=1, max_length=1000)]


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _automatic(document):
    return [r for r in document['regions'] if (r.get('provenance') or {}).get('method') == 'automatic_l2']


def _labels(db):
    return db.execute('SELECT id,code,name,color_hex FROM label WHERE project_id=? AND deleted_at IS NULL '
                      'ORDER BY sort_order,code', (projects.current(db),)).fetchall()


def publication_state(db, cube, state):
    """Publish the exact draft, never the working palette projected over it."""
    row = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
    if not row:  # An empty working image still needs its normal summary issues.
        return state
    if row[0] != state.revision:
        raise conflict()
    stored = json.loads(row[1])
    view = json.loads(state.document_json)
    if stored == view:
        if len(state.label_ids) != len(_labels(db)):
            raise conflict()
        return state
    n = len(stored['classes'])
    labels = _labels(db)
    if (n >= len(labels) or tuple(r[0] for r in labels) != state.label_ids
            or dict(view, classes=view['classes'][:n]) != stored
            or view['classes'] != [dict(index=i, code=c, name=name, color=color)
                                   for i, (_, c, name, color) in enumerate(labels)]
            or any(r.get('class_index', -1) >= n for r in stored['regions'] if r.get('op','add') == 'add')
            or np.any(state.label_map >= n)):
        raise conflict()
    if not folder_suffix(db, state.label_ids[n:]):
        raise conflict()
    return replace(state, document_json=row[1], label_ids=state.label_ids[:n])


def validate_write(db, sessions, cube, state, ticket, binding=None):
    projects.require(db, 'cube', cube)
    row = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
    if not row or row[0] != state.revision or json.loads(row[1]) != json.loads(state.document_json):
        raise conflict()
    job = latest(db, cube)
    if ticket is None:
        if job or _automatic(json.loads(state.document_json)):
            raise DataError('CONFIRM_REQUIRED', '请回到标注工作台核查并点击确认保存')
    else:
        operation, expected = ticket
        stored = db.execute('SELECT signature,result FROM annotation_save_item WHERE operation=? AND cube_id=?',
                            (operation, cube)).fetchone()
        item, signature = inspect(db, sessions, cube, state, binding)
        if not stored or stored[1] or item['issues'] or stored[0] != expected or signature != expected:
            raise DataError('SAVE_CHANGED', '草稿、核查状态或文件发生变化，请重新核对保存范围')
    return job


def _counts(document, shape):
    remaining = np.ones(shape, bool)
    counts = Counter()
    for region in reversed(document['regions']):
        g = region['geometry']
        mask = polygon_mask(shape, g['points']) if g['type'] == 'polygon' else decode_rle(g['rows'], shape)
        if region['op'] == 'add' and np.any(mask & remaining):
            counts[document['classes'][region['class_index']]['name']] += 1
        remaining[mask] = False
    return dict(counts)


def targets(paths, project, cube, saved):
    """Bind the previous files and export settings, including orphaned results."""
    snapshot = paths.snapshots / (saved[1] if saved else f'{cube}/current')
    if not snapshot.resolve().is_relative_to((paths.snapshots / cube).resolve()):
        raise DataError('INVALID_SNAPSHOT_REF', '标注快照目录与图片不一致')
    folder = paths.exports / cube
    outputs = [(str(p), fingerprint(p)) for p in sorted(folder.glob('*.json'))]
    if snapshot.exists():
        outputs.append((str(snapshot), fingerprint(snapshot)))
    config = project_config_path(paths, project)
    return outputs, (str(config), fingerprint(config))


def _check_folder_decisions(db, sessions, cube, state, document, job, auto, preview_cache):
    """Revalidate automatic choices, including ones carried into a later SAM round."""
    from . import folders, references
    from .engines.sam import unpacked
    jobs = {job['job_ref']: job}
    verified = {}
    for region in auto:
        proof = region['provenance']
        if proof.get('choice') in ('manual', 'reclassified'):
            continue
        ref = proof.get('auto_job_ref')
        if proof.get('mode') not in (folders.SPECTRAL, 'expected') and not (ref == job['job_ref'] and job.get('folder_check')):
            # An older automatic draft cannot silently bypass a subsequently
            # confirmed mapping, including exclusions and unresolved rows.
            if folders.has_expectations(db, projects.current(db), [str(cube)]):
                raise DataError('FOLDER_STALE', '已设置新的预期映射，请撤销旧建议或人工核实类别')
            continue
        if ref not in jobs:
            row = db.execute('SELECT payload FROM annotation_auto_job WHERE ref=? AND cube_id=?',
                             (ref, cube)).fetchone()
            if not row:
                raise folders.stale()
            jobs[ref] = unpacked(row[0])
        origin = jobs[ref]
        if ref not in verified:
            expected = origin.get('folder_check')
            if not expected or origin['status'] != 'ready' or contours.cache_issue(db, cube, origin):
                raise folders.stale()
            info = folders.check_foreground(db, cube, folders.hint(db, cube, origin),
                                            document['classes'], state.label_map)
            if info != expected:
                raise DataError('FOLDER_STALE', info['reason'] or folders.MAPPING_CHANGED)
            if origin['request'].get('reference_id'):
                references.verify(sessions, db, cube, origin['request']['reference_id'], preview_cache=preview_cache)
            verified[ref] = info, {c['candidate_ref']: c for c in origin['candidates']}
        info, candidates = verified[ref]
        candidate = candidates.get(proof['auto_candidate_ref'])
        if (not candidate or candidate['status'] != 'accepted' or candidate.get('choice') not in ('folder', 'batch', 'directory_confirmed')
                or candidate['choice'] != proof['choice'] or proof.get('expected_folder') != info
                or proof.get('single_object', False) != origin.get('single_object', False)
                or proof.get('subject') != candidate.get('subject')
                or proof.get('scheme') != origin.get('scheme')
                or proof.get('segmentation_evidence') != candidate.get('segmentation_evidence')
                or proof.get('reference_id') != origin['request']['reference_id']
                or proof.get('purification') != candidate.get('purification')
                or proof.get('material') != candidate.get('material')
                or proof.get('recommendation') != candidate['recommendation']
                or region['geometry'].get('rows') != candidate['rows']
                or proof['reviewed_label_id'] != info['label_id']):
            raise folders.stale()
        if candidate['choice'] == 'directory_confirmed':
            from .material_check import directory_candidate
            if (not directory_candidate(origin, candidate)
                    or proof.get('folder') != dict(info, confirmation='directory_confirmed')):
                raise folders.stale()
            continue
        # Its own accepted pixels now occupy the draft. Reapply the original
        # pending gate without counting those pixels as an external overlap.
        proposal = folders.suggestion(origin, dict(candidate, status='pending'), info, None)
        if not proposal or not proposal.get('token'):
            raise DataError('AUTO_RISK', (proposal or {}).get('reason') or '已采纳的目录建议失效，请撤销或人工改类')


def inspect(db, sessions, cube, state, binding=None, *, projection=None, preview_cache=None):
    projects.require(db, 'cube', cube)
    job = projection[0] if projection else latest(db, cube)
    confirmed = db.execute('SELECT * FROM annotation_confirmation_state WHERE cube_id=?', (cube,)).fetchone()
    saved = db.execute('SELECT id,snapshot_ref,note FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1',
                       (cube,)).fetchone()
    document = json.loads(state.document_json)
    # Bind the entire project palette in the signature, including entries
    # omitted from this image's immutable class index.
    labels = _labels(db)
    n = len(state.label_ids)
    if len(labels) > n:
        if not folder_suffix(db, [row[0] for row in labels[n:]]):
            raise conflict()
    if len(document['classes']) != n or labels[:n] != [
            (key, c['code'], c['name'], c['color']) for key, c in zip(state.label_ids, document['classes'])]:
        raise conflict()
    dataset, _ = sessions.registry.get(cube)
    source = sessions.sam_engine.superpixels.source_identity(cube, full=True)[0]
    if binding is not None:
        binding['source'] = source
    outputs, config = targets(sessions.paths, projects.current(db), cube, saved)
    issues, ignored = [], []
    if not np.any(state.label_map >= 0):
        issues.append('无有效标注，不能保存空结果')
    auto = _automatic(document)
    if any(r['provenance'].get('source_hash') != source or
           r['provenance'].get('review_status') != 'human_accepted' for r in auto):
        issues.append('已有自动区域来源或核查记录失效')
    refs = set()
    for region in auto:
        info = region['provenance']
        key = (info.get('auto_job_ref'), info.get('auto_candidate_ref'))
        index = region.get('class_index')
        if (not all(key) or key in refs or not isinstance(index, int) or not 0 <= index < len(state.label_ids)
                or state.label_ids[index] != info.get('reviewed_label_id')):
            issues.append('自动区域的实际类别或来源与核查记录不一致，请重新核查')
        refs.add(key)
    if auto and not job:
        issues.append('缺少有效任务，请重新生成并核查')
    if job:
        from . import material_check
        if material_check.blocked(job):
            risk = material_check.summary(job['candidates'])
            if risk['review_required']:
                issues.append('疑似多材质，请逐区人工核查' if risk['mixed'] else '多材质核查不完整，请逐区人工核查')
            if projection:
                issues.append('请先完成整图核查，再确认保存')
        _check_folder_decisions(db, sessions, cube, state, document, job, auto, preview_cache)
        if confirmed and confirmed[3] == digest(document) and job.get('saved_revision') != state.revision:
            issues.append('标注内容与上次保存相同，无需覆盖，可放弃本轮')
        if job['status'] == 'ready':
            problem = contours.cache_issue(db, cube, job)
            if problem:
                issues.append(problem)
        if job['status'] != 'ready':
            issues.append('候选任务未就绪，请重试或放弃本轮')
        if source != job['baseline']:
            issues.append('源文件已变化，请重新核查')
        review = job.get('image_review', {})
        if review.get('status') != 'checked' or review.get('revision') != state.revision:
            issues.append('核查无目标，不写文件' if review.get('status') == 'no_target' else '请先完成整图核查')
        accepted = {r['provenance']['auto_candidate_ref']: r for r in auto if r['provenance']['auto_job_ref'] == job['job_ref']}
        for c in job['candidates']:
            if c['status'] == 'accepted':
                region = accepted.pop(c['candidate_ref'], None)
                if (not region or not c.get('reviewed_at') or c.get('reviewed_label_id') not in state.label_ids
                        or job.get('scheme_input') and (
                            region['provenance'].get('scheme') != job['scheme']
                            or region['provenance'].get('segmentation_evidence') != c.get('segmentation_evidence')
                            or region['provenance'].get('purification') != c.get('purification'))
                        or job.get('folder_check') and region['provenance'].get('choice') != c.get('choice')
                        or region['provenance'].get('reviewed_label_id') != c['reviewed_label_id']):
                    issues.append('已采纳的区域或标签失效，请撤销后重新核查')
            elif c['status'] in ('rejected', 'non_target', 'exclude', 'split') and c.get('reviewed_at'):
                ignored.append('已拆分' if c['status']=='split' else c.get('reason') or ('非目标' if c['status'] == 'non_target' else '拒绝'))
            else:
                issues.append('有待核查、稍后处理或待修边区域')
        if accepted:
            issues.append('候选与核查记录不一致')
        if rasterize_with_conflicts_v1(document, state.label_map.shape)[1].any():
            issues.append('不同类别存在覆盖冲突，请擦除后修正')
        if job.get('saved_revision') == state.revision:
            issues.append('当前结果已保存')
    counts = _counts(document, state.label_map.shape)
    item = dict(cube_id=cube, filename=Path(dataset.header_path).name, revision=state.revision,
                overwrite=bool(saved or outputs), classes=counts, regions=sum(counts.values()), ignored=ignored,
                uncertain=int(np.count_nonzero(state.label_map == -2)), issues=list(dict.fromkeys(issues)))
    warnings = [warning for region in auto if region['provenance'].get('choice') in ('folder', 'batch')
                and (warning := (region['provenance'].get('folder') or {}).get('spectral_warning'))]
    if warnings:
        item['spectral_warning'] = '；'.join(dict.fromkeys(warnings))
    signature = digest([item, projects.current(db), source, projection[1] if projection else document,
                        labels, confirmed, saved, None if projection else job, outputs, config])
    return item, signature


def summary(service, anchor, request):
    if isinstance(request, CancelSummary):
        # A closed or superseded preview grants no authority. Never discard receipts.
        with publication_lock(), connect_database(service.paths.database) as db:
            projects.require(db, 'cube', anchor)
            db.execute('DELETE FROM annotation_save_request WHERE operation=? AND project=? '
                       "AND json_extract(scope,'$[0]')=? AND NOT EXISTS (SELECT 1 FROM annotation_save_item "
                       'WHERE operation=? AND result IS NOT NULL)',
                       (request.cancel_operation, projects.current(db), str(anchor), request.cancel_operation))
        return dict(operation=None, items=[])
    ids = request.cube_ids
    if len(set(ids)) != len(ids):
        raise conflict()
    operation, items, signatures = uuid4().hex, [], []
    with connect_database(service.paths.database) as db:
        project = projects.current(db)
        projects.require(db, 'cube', anchor)
        for cube in ids:
            projects.require(db, 'cube', cube)
        expected = None
        if request.batch_ref:
            from .engines.sam import unpacked
            row = db.execute('SELECT payload FROM annotation_preparation WHERE project_id=? AND ref=?',
                             (project, request.batch_ref)).fetchone()
            if not row:
                raise DataError('SAVE_CHANGED', '找不到本批次，请重新核对图片')
            batch = unpacked(row[0])
            expected = {r['cube_id']: r for r in batch['items']
                        if r['status'] == 'ready' and r.get('auto_job_ref')}
    # Local to this preview. Submit still rechecks every source in full.
    preview_cache = {}
    for cube in ids:
        try:
            with service.sam._lease(cube), service.sessions._lock, publication_lock(), connect_database(service.paths.database) as db:
                state = service.sessions._state(cube)
                if expected is not None:
                    current = latest(db, cube)
                    member = expected.get(cube)
                    if not current or not member or member['auto_job_ref'] != current['job_ref']:
                        raise DataError('SAVE_CHANGED', '图片任务已变化或不属于本批次，请重新核对')
                    if batch.get('mode') or current.get('folder_check'):
                        from .preparation import Preparation
                        if (not batch.get('mode') or not current.get('folder_check')
                                or member.get('ready_binding') != Preparation._binding(batch, member, current)):
                            raise DataError('SAVE_CHANGED', '目录批次或光谱轮次已变化，请重新核对保存范围')
                proposal = None
                if request.include_suggestions:
                    from . import prefill
                    from .labels import now
                    proposal = prefill.project(db, service, cube, state, now(), preview_cache=preview_cache)
                if proposal:
                    item, signature = proposal[:2]
                else:
                    item, signature = inspect(db, service.sessions, cube, publication_state(db, cube, state),
                                              preview_cache=preview_cache)
        except (DataError, OSError, ValueError) as error:
            item = dict(cube_id=cube, filename=cube, issues=[str(error)])
            signature = ''
        items.append(item)
        signatures.append((operation, cube, signature))
    offers = [(i, sig) for i, (_, _, sig) in enumerate(signatures)
              if sig.startswith('direct-directory-') and not items[i]['issues']]
    token = digest([project, str(anchor), ids, request.batch_ref, request.note, offers]) if offers else None
    if request.directory_confirmation and request.directory_confirmation != token:
        raise DataError('SAVE_CHANGED', '目录建议或范围已变化，请重新核对')
    for i, _ in offers:
        items[i]['directory_offer'] = True
    if token and not request.directory_confirmation:
        for i, _ in offers:
            items[i]['issues'].append('仅缺独立参考，需单独人工确认目录建议')
    if not any(item['issues'] for item in items):
        with connect_database(service.paths.database) as db:
            db.execute('INSERT INTO annotation_save_request VALUES (?,?,?,?)',
                       (operation, project, json.dumps([str(anchor), {i['cube_id']: i['revision'] for i in items}]), request.note))
            db.executemany('INSERT INTO annotation_save_item VALUES (?,?,?,NULL)', signatures)
    else:
        operation = None
    return dict(operation=operation, items=items, directory_token=token)


def audit(job, operation, revision, timestamp):
    if not job:
        return None
    keep = ('candidate_ref','parent_ref','split_at','status','reason','risk','choice','reviewed_label_id',
            'reviewed_at','origin','folder_decision','recommendation','predicted_iou','stability_score','edge_trim',
            'segmentation_evidence','purification','spectral_removed','material')
    return dict(operation=operation, job_ref=job['job_ref'], revision=revision, saved_at=timestamp,
                **({'scheme': job['scheme']} if job.get('scheme') else {}),
                **({'single_object': True} if job.get('single_object') else {}),
                **(dict(mode=job['mode'], expected_folder=job['folder_check'],
                        reference_id=job['request']['reference_id']) if job.get('folder_check') else {}),
                segmentation=job.get('segmentation_model'), generator=job.get('generator_version'),
                contour_result=contours.bound_key(job),
                image_review=job.get('image_review'), statistics=job.get('statistics'),
                decisions=[{k:c[k] for k in keep if k in c} for c in job['candidates']])


def finish(db, cube, state, job, ticket, result):
    if job:
        updated = dict(job, history=[], baseline_doc=json.loads(state.document_json), restore_ref=job["job_ref"],
                       restore_labels={c['candidate_ref']: [c['reviewed_label_id'], c['reviewed_at'], c.get('choice')]
                                       for c in job['candidates'] if c['status'] == 'accepted'},
                       saved_revision=state.revision)
        updated.pop('prior_open', None)
        update(db, cube, job, updated)
        db.execute('DELETE FROM annotation_review_open WHERE cube_id=?', (cube,))
    if ticket:
        db.execute('UPDATE annotation_save_item SET result=? WHERE operation=? AND cube_id=?',
                   (json.dumps(result), ticket[0], cube))


def submit(service, anchor, request):
    operation = request.operation
    sessions = service.sessions
    with connect_database(sessions.database) as db:
        projects.require(db, 'cube', anchor)
        row = db.execute('SELECT scope,note FROM annotation_save_request WHERE operation=? AND project=?',
                         (operation, projects.current(db))).fetchone()
        if not row or json.loads(row[0]) != [str(anchor), request.revisions]:
            raise conflict()
        for cube in request.revisions:
            projects.require(db, 'cube', cube)
    results = []
    for cube in request.revisions:
        with service.sam._lease(cube), sessions._lock, publication_lock():
            with connect_database(sessions.database) as db:
                record = db.execute('SELECT signature,result FROM annotation_save_item WHERE operation=? AND cube_id=?',
                                    (operation, cube)).fetchone()
            if not record:
                raise conflict()
            if record[1]:
                results.append(json.loads(record[1]))
                continue
            try:
                direct = {'auto_service':service} if record[0].startswith('direct-') else {}
                saved = sessions._save(cube, note=row[1], ticket=(operation, record[0]), **direct)
                results.append(dict(cube_id=cube, saved=saved))
            except Exception as error:
                detail = error.as_dict()['detail'] if isinstance(error, DataError) else '保存失败，请检查磁盘空间、文件权限和标注投影'
                result = dict(cube_id=cube, error=detail)
                with connect_database(sessions.database) as db:
                    db.execute('UPDATE annotation_save_item SET result=? WHERE operation=? AND cube_id=? AND result IS NULL',
                               (json.dumps(result), operation, cube))
                results.append(result)
    return dict(operation=operation, results=results)
