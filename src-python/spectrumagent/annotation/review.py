"""A review action and its edits share one draft CAS transaction."""
from copy import deepcopy
from hashlib import sha256
import json
from typing import Annotated, Literal

import numpy as np
from pydantic import Field

from backend.database import connect_database
from spectrumagent.data import DataError
from .automatic import AutoReview, StoredAutoStart, UNRESOLVED, erase_key, provenance
from . import contours
from .review_overlay import split_parts
from .draft import EraseRuns, Input, conflict, remap_document
from .engines.sam import packed, unpacked
from .labels import now
from .raster import decode_rle, encode_rle, erase_mask, rasterize, polygon_mask, rle_window
from . import image_class
from uuid import uuid4


class Decision(Input):
    job_ref: str
    revision: Annotated[int, Field(ge=0)]
    action: Literal['adopt', 'merge', 'checked', 'no_target', 'discard', 'erase', 'expand_limit', 'finalize', 'remove_region', 'fill_region']
    candidates: Annotated[list[str], Field(max_length=128)] = Field(default_factory=list)
    point: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=2, max_length=2)] | None = None
    sam_ref: Annotated[str, Field(pattern=r'^c-[a-f0-9]{32}$')] | None = None
    erase_box: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=4, max_length=4)] | None = None
    erase_key: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    erase_runs: EraseRuns | None = None


def latest(db, cube):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_auto_job'").fetchone():
        return None
    row = db.execute('SELECT ref,status,payload FROM annotation_auto_job WHERE cube_id=? ORDER BY rowid DESC LIMIT 1',
                     (str(cube),)).fetchone()
    if row:
        return unpacked(row[2]) | dict(job_ref=row[0], status=row[1])


def update(db, cube, original, job):
    if latest(db, cube) != original:
        raise conflict()
    db.execute('UPDATE annotation_auto_job SET payload=? WHERE ref=?', (packed(job), job['job_ref']))


def _restore(db, cube, original, doc, revision):
    if latest(db, cube) != original:
        raise conflict()
    ref = original.get('restore_ref')
    if 'prior_open' not in original and ref != original['job_ref']:
        # Older generations inherited the last saved baseline. It cannot
        # prove which intervening manual edits belonged to this round.
        raise DataError('NO_CONTEXT', '旧任务缺少可靠的本轮起点，已保留草稿，请核查或重新生成')
    if ref:
        row = db.execute('SELECT rowid,payload FROM annotation_auto_job WHERE cube_id=? AND ref=?',
                         (cube, ref)).fetchone()
        if not row:
            raise DataError('NO_CONTEXT', '找不到本轮之前的核查记录，已保留草稿')
        prior = unpacked(row[1])
        if prior.get('status') == 'ready':
            issue = contours.cache_issue(db, cube, prior)
            if issue:
                prior['needs_refresh'] = issue
            else:
                contours.restore_cache(db, cube, contours.bound_key(prior))
        db.execute('DELETE FROM annotation_auto_job WHERE cube_id=? AND rowid>?', (cube, row[0]))
    else:
        db.execute('DELETE FROM annotation_auto_job WHERE cube_id=?', (cube,))
    # Only rebind a confirmed result if this round began outside an open
    # review and the actual restored document exactly matches that result.
    restored = False
    if not original.get('prior_open'):
        text = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        restored = db.execute('UPDATE annotation_confirmation_state SET draft_revision=? WHERE cube_id=? AND document_sha256=?',
                              (revision, cube, sha256(text.encode()).hexdigest())).rowcount
        db.execute('DELETE FROM annotation_review_open WHERE cube_id=?', (cube,))
    if ref:
        if 'prior_open' not in original:
            # Discard edits made in the saved job itself.
            prior.update(prior.get('restore_binding', {}))
            if prior.get('image_label_id'):
                prior['request']['image_label_id'] = prior['image_label_id']
            for candidate in prior['candidates']:
                previous = prior.get('restore_labels', {}).get(candidate['candidate_ref'])
                if previous:
                    candidate.update(reviewed_label_id=previous[0], reviewed_at=previous[1])
                    if len(previous)>2:
                        candidate['choice'] = previous[2]
            prior.update(history=[], baseline_doc=doc, image_review=dict(status='checked', revision=revision, at=now()))
        elif prior.get('image_review', {}).get('revision') == original['base_revision']:
            prior['image_review']['revision'] = revision
        else:
            prior.pop('image_review', None)
        if restored:
            prior.update(saved_revision=revision, image_review=dict(status='checked', revision=revision, at=now()))
        if prior.get('needs_refresh') and not restored:
            prior.pop('image_review', None)
        db.execute('UPDATE annotation_auto_job SET payload=? WHERE ref=?', (packed(prior), ref))


def _record(sessions, cube, state, original, job, document, check_folder=None):

    def commit(db, doc, revision):
        if check_folder:
            check_folder(db)
        if job and job.get('image_label_id') != original.get('image_label_id'):
            image_class.restore_change(db, cube, job['image_label_id'])
        if job is None:
            _restore(db, cube, original, doc, revision)
            db.execute('DELETE FROM annotation_class_change WHERE cube_id=?', (cube,))
        else:
            update(db, cube, original, job)
    return sessions.drafts._change_checked(cube, state.revision, lambda *_: (document, {}), on_write=commit,
                                           whole=True, discard=job is None)['revision']


def reclassify(sessions, cube, state, label, previous):
    document = json.loads(state.document_json)
    with connect_database(sessions.database) as db:
        current = image_class.require_editable(db, cube)
        image_class.check_target(db, cube, label)
        original = latest(db, cube)
        links = image_class.samples(db, cube)
    old_label = (original or {}).get('image_label_id') or current['label_id']
    if old_label != previous or label not in state.label_ids:
        raise conflict()
    if original and (original['status'] != 'ready' or not original.get('image_label_id')):
        raise DataError('AUTO_NOT_READY', '请先完成当前任务或放弃旧轮次')
    if not original and not current['region_count'] and not links:
        raise DataError('EMPTY_ANNOTATION', '请先选择目标并标注区域')
    at = now()
    for region in document['regions']:
        if region.get('op', 'add') != 'add':
            continue
        region['class_index'] = state.label_ids.index(label)
        proof = region['provenance'] = region.get('provenance') or {}
        proof['image_class_change'] = dict(previous=old_label, label_id=label, at=at)
        if proof.get('method') == 'automatic_l2':
            proof.update(choice='reclassified', reviewed_label_id=label, reviewed_at=at)
    job = deepcopy(original)
    if job:
        undo = dict(edit=[0, len(document['regions']), json.loads(state.document_json)['regions']], changes={},
                    binding={k:job.get(k) for k in ('image_label_id','folder_check','mapping_binding','mode')})
        job.pop('image_review', None)
        job.pop('folder_check', None)
        job.pop('mode', None)
        job['image_label_id'] = label
        job['request']['image_label_id'] = label
        for c in job['candidates']:
            if c['status'] == 'accepted':
                undo['changes'][c['candidate_ref']] = {k:c[k] for k in
                    ('status','reviewed_at','reviewed_label_id','choice','folder_decision','reason','split_at') if k in c}
                c.update(reviewed_label_id=label, reviewed_at=at, choice='reclassified')
        _push(job, undo, document)

    def commit(db, *_):
        if image_class.samples(db, cube) != links or latest(db, cube) != original:
            raise conflict()
        if job:
            image_class.verify_job(db, cube, original, sessions)
            job['mapping_binding'] = image_class.mapping_binding(db, cube)
            update(db, cube, original, job)
        db.execute('INSERT OR REPLACE INTO annotation_class_change VALUES (?,?,?)',
                   (cube, label, json.dumps(links)))

    sessions.drafts._change_checked(cube, state.revision, lambda *_: (document, {}), on_write=commit, whole=True)
    state.remember_edit((state.document_json, state.label_map.copy()))
    state.candidates.clear()
    state.gestures.clear()


def region_digest(document):
    return sha256(json.dumps(document['regions'], sort_keys=True).encode()).hexdigest()


def _push(job, step, document):
    step['after'] = region_digest(document)
    step['job_ref'] = job['job_ref']
    step['classes'] = [c['code'] for c in document['classes']]
    job['history'] = [*job.get('history', [])[-29:], step]


def reconcile(db, cube, job, document, shape):
    """Re-filter restored pixels locally. Never infer a class for changed geometry."""
    if job['status'] != 'ready' and not job.get('refresh'):
        return
    from . import schemes
    try:
        raw = contours.load_bound(db, cube, job, shape)
        request = StoredAutoStart.model_validate(job['request'])
        previous = job['candidates']
        candidates, stats = contours.filter_masks(raw['items'], rasterize(document, shape) == -1,
            request, lambda: None, previous, job.setdefault('mask_refs', {}),
            max_mask_fraction=schemes.mask_limit(job.get('scheme')),
            background_indices=job.get('statistics', {}).get('background_indices', ()),
            expanded=job.get('statistics', {}).get('expanded', False),
            subject=job.get('statistics', {}).get('subject'), target=schemes.target_mask(job.get('scheme'), shape))
        if job.get('statistics', {}).get('subject_missing'):
            stats['subject_missing'] = True
    except (DataError, ValueError, KeyError, TypeError, MemoryError):
        job['needs_refresh'] = '草稿已恢复，无法安全同步候选。请刷新或在生成设置中重新分割本图'
        job.pop('image_review', None)
        return
    old = {c['candidate_ref']: c for c in previous}
    purifying = schemes.purification(job.get('scheme'))
    for c in candidates:
        prior = old.get(c['candidate_ref'])
        if c['status'] == 'pending' and not c.get('parent_ref') and prior and prior.get('spectral_excluded'):
            from .spectral_edges import restore
            restore(c, prior, shape)
    if purifying:
        from . import purification
        purification.overlaps(candidates, shape, stats)
    for i, c in enumerate(candidates):
        if c['status'] not in UNRESOLVED or c.get('parent_ref') or not c['pixel_count']:
            continue
        prior = old.get(c['candidate_ref'])
        if (prior and prior['rows'] == c['rows'] and prior.get('overlap') == c['overlap']
                and job.get('statistics', {}).get('at_limit') == stats['at_limit']):
            candidates[i] = prior
        else:
            image_class.geometry_quality(c, stats['at_limit'])
            # A local raster replay has no new spectra to clear a prior warning.
            if prior and prior.get('risk') in ('mixed', 'conflict', 'unknown'):
                if c['risk'] == 'normal':
                    c['risk'] = prior['risk']
                warning = prior.get('reason') or '原光谱匹配结果需人工核对'
                c.update(batch_allowed=False, reason='；'.join(filter(None, (c['reason'], warning))))
    if purifying:
        stats['purification'] = purification.summary(candidates)
    stats['density'] = raw['density']
    job.update(candidates=candidates, statistics=stats, covered_count=stats['covered'])
    job.pop('needs_refresh', None)


def record_edit(db, cube, revision, before, document, shape, *, protected_add=False):
    """Manual/assisted edits join the same ordered log as review actions."""
    job = latest(db, cube)
    if not job:
        return
    previous = json.loads(before) if before else dict(regions=[], classes=document['classes'])
    old, new = previous['regions'], document['regions']
    if previous['classes'] != document['classes'][:len(previous['classes'])]:
        return  # Label remapping is not a drawing action.
    # Persist only the changed slice, even for a large manual draft.
    start = 0
    while start < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    tail = 0
    while tail < min(len(old), len(new)) - start and old[-1-tail] == new[-1-tail]:
        tail += 1
    step = dict(changes={}, edit=[start, len(new)-tail, old[start:len(old)-tail]])
    # The protected addition never filtered, accepted or split any auto contour.
    if protected_add and not step['edit'][2] and start == len(old) and len(new) == start + 1:
        origin = new[-1].get('provenance') or {}
        if origin.get('method') == 'band_threshold' and origin.get('choice') == 'band_trial':
            step['protected_band_add'] = True
    review = job.pop('image_review', None)
    if review and review['revision'] == revision:
        step['review'] = review
    _push(job, step, document)
    # Deletions and erasures can expose a previously filtered object.
    if step['edit'][2] or any(r['op'] == 'erase' for r in new[start:len(new)-tail]):
        reconcile(db, cube, job, document, shape)
    db.execute('UPDATE annotation_auto_job SET payload=? WHERE ref=?', (packed(job), job['job_ref']))


def undo_review(sessions, cube, state):
    with connect_database(sessions.database) as db:
        original = latest(db, cube)
    if not original:
        return False
    from .session import AnnotationConflict
    if not original.get('history'):
        raise AnnotationConflict('本轮没有可撤销的操作')
    job = deepcopy(original)
    step = job['history'].pop()
    document = json.loads(state.document_json)
    if (step.get('job_ref', job['job_ref']) != job['job_ref'] or step['after'] != region_digest(document)
            or ('classes' in step and step['classes'] != [c['code'] for c in document['classes'][:len(step['classes'])]])):
        raise AnnotationConflict('草稿已变化，无法安全撤销，请重新核对')
    old_count = len(document['regions'])
    if 'edit' in step:
        start, end, previous = step['edit']
        document['regions'][start:end] = previous
    else:
        document['regions'] = document['regions'][:step['count']]
    if 'prior_region' in step:
        index, region = step['prior_region']
        document['regions'][index] = region
    if step.get('children'):
        job['candidates'] = [c for c in job['candidates'] if c['candidate_ref'] not in step['children']]
    for candidate in job['candidates']:
        prior = step['changes'].get(candidate['candidate_ref'])
        if prior is not None:
            for key in ('status', 'reviewed_at', 'reviewed_label_id', 'reason', 'choice', 'split_at', 'folder_decision'):
                candidate.pop(key, None)
            candidate.update(prior)
    if 'binding' in step:
        job.update(step['binding'])
        job['request']['image_label_id'] = job['image_label_id']
    elif not step.get('protected_band_add') and ('edit' in step or (
            not step.get('erase') and job.get('reused_contours') and len(document['regions']) < old_count)):
        with connect_database(sessions.database) as db:
            reconcile(db, cube, job, document, state.label_map.shape)
    job.pop('image_review', None)
    if 'review' in step and not job.get('needs_refresh'):
        job['image_review'] = dict(step['review'], revision=state.revision+1)
    _record(sessions, str(cube), state, original, job, document)
    return True


def _merge(job, selected, step, occupied):
    """Build one reviewable ROI from the exact union, without filling gaps."""
    if len(selected) < 2 or any(c['status'] not in UNRESOLVED for c in selected):
        raise DataError('AUTO_MERGE_INVALID', '请至少选择两个待核查轮廓')
    if len(job['candidates']) >= contours.candidate_limit(
            job['request'].get('points_per_side'), job.get('statistics', {}).get('expanded', False)):
        raise DataError('AUTO_LIMIT', '候选已达上限，无法新增合并区域')
    mask = np.zeros_like(occupied)
    for c in selected:
        part = decode_rle(c['rows'], occupied.shape)
        if not part.any() or np.any(occupied[part]):
            raise DataError('AUTO_OVERLAP', '区域为空或已被标注覆盖，请刷新后核对')
        mask |= part
    rows, ref = encode_rle(mask), 'ac-'+uuid4().hex
    parents = [c['candidate_ref'] for c in selected]
    job['candidates'].append(dict(candidate_ref=ref, parent_ref=parents[0], merged_from=parents,
        rows=rows, original_rows=rows, pixel_count=int(mask.sum()), status='pending',
        predicted_iou=None, stability_score=None, edge_trim=dict(radius=0),
        risk='segmentation', batch_allowed=False, reason='请核对合并轮廓'))
    step['children'] = [ref]


def _split(candidate, job, request, step, occupied):
    if len(job['candidates']) + 2 > contours.candidate_limit(
            job['request'].get('points_per_side'), job.get('statistics', {}).get('expanded', False)):
        raise DataError('AUTO_LIMIT', '候选已达上限，请排除原区域并用多边形或手绘工具分别补画')
    mask = decode_rle(candidate['rows'], occupied.shape) & ~occupied
    first, second, _ = split_parts(mask, request.axis, request.position)
    children = []
    for part in (first, second):
        rows = encode_rle(part)
        child = dict(candidate_ref='ac-'+uuid4().hex, parent_ref=candidate['candidate_ref'],
                     rows=rows, original_rows=rows, status='pending', pixel_count=int(part.sum()),
                     predicted_iou=None, stability_score=None, edge_trim=dict(radius=0),
                     risk='segmentation', batch_allowed=False, reason='请核对拆分轮廓')
        job['candidates'].append(child)
        children.append(child['candidate_ref'])
    candidate.update(split_at=dict(axis=request.axis,position=request.position,children=children))
    step['children'] = children


def _claim_visible(candidate, occupied, prior):
    """Allocate only visible pixels. Keep the original runs for undo and save provenance."""
    window, pixels = rle_window(candidate['rows'], occupied.shape)
    taken = occupied[window]
    if not pixels.any():
        return False
    if np.any(taken & pixels):
        pixels &= ~taken
        if not pixels.any():
            return False
        prior.update(rows=candidate['rows'], pixel_count=candidate['pixel_count'])
        top, left = (axis.start for axis in window)
        candidate.update(rows=[[r + top, a + left, n] for r, a, n in encode_rle(pixels)],
                         pixel_count=int(pixels.sum()))
    taken |= pixels
    return True


def _erase(service, cube, request, original, state, document):
    """One gesture, one draft revision and one undo step, even on first contact."""
    from . import prefill, references
    if (original['status'] != 'ready' or request.revision != state.revision or request.candidates
            or not request.erase_key or (request.erase_box is None) == (request.erase_runs is None)):
        raise conflict()
    if request.erase_runs is not None:
        cut = erase_mask(request.erase_runs, state.label_map.shape)
        geometry = dict(type='pixel_set', rows=request.erase_runs, segments_fingerprint=None)
    else:
        # Older desktop clients send a half-open rectangle.
        top, left, bottom, right = request.erase_box
        height, width = state.label_map.shape
        if not (0 <= top < bottom <= height and 0 <= left < right <= width):
            raise DataError('INVALID_REGION', '擦除范围超出图像')
        cut = np.zeros(state.label_map.shape, dtype=bool)
        cut[top:bottom, left:right] = True
        geometry = dict(type='polygon', points=[[top,left],[top,right],[bottom,right],[bottom,left]])
    job = deepcopy(original)
    # Later strokes on a materialized draft need no reference lookup or adoption.
    has_pending = any(c['status'] in UNRESOLVED for c in original['candidates'])
    projection = service._describe(cube, deepcopy(original)) if has_pending else None
    displayed = {c['candidate_ref']: c for c in projection['candidates']} if projection else {}
    if (request.erase_key != erase_key(job, displayed) or original.get('needs_refresh')
            or projection and (projection.get('needs_refresh') or projection['current_revision'] != state.revision)):
        raise DataError('AUTO_REFRESH_REQUIRED', '标注或轮廓已变化，请刷新后重新擦除')
    occupied = state.label_map != -1
    hit = occupied[cut].any()
    step = dict(count=len(document['regions']), changes={}, erase=True)
    review = job.pop('image_review', None)
    if review and review['revision'] == state.revision:
        step['review'] = review
    identifiers = {r['region_id'] for r in document['regions']}
    number, timestamp = state.revision + 1, now()
    for candidate in job['candidates']:
        if candidate['status'] not in UNRESOLVED:
            continue
        ref = candidate['candidate_ref']
        if not any(cut[y, x:x+n].any() for y, x, n in candidate['rows']):
            continue
        label = job['image_label_id']
        if not label or label not in state.label_ids:
            raise conflict()
        prior = {k:candidate[k] for k in ('status','reason','reviewed_at','choice') if k in candidate}
        if not _claim_visible(candidate, occupied, prior):
            continue
        step['changes'][ref] = prior
        number = prefill.append_prefill(job, candidate, state, document, identifiers, number, timestamp)
    if not hit and not step['changes']:
        raise DataError('AUTO_EMPTY', '选区没有可擦除的标注')
    if step['changes'] and service.sam.superpixels.source_identity(cube, full=True)[0] != original['baseline']:
        raise DataError('SOURCE_CHANGED', '源文件已变化，请重新核对标注')
    while f'r-{number:04d}' in identifiers:
        number += 1
    document['regions'].append(dict(region_id=f'r-{number:04d}', op='erase', source='manual', created_at=timestamp,
        geometry=geometry))
    _push(job, step, document)

    def verify(db):
        if not step['changes']:
            return
        image_class.verify_job(db, cube, original, service)

    revision = _record(service.sessions, cube, state, original, job, document, verify)
    return dict(revision=revision, status='erased')


def _visible_region(document, shape, point):
    """Find the last writer at the click and erase only pixels it still owns."""
    covered = np.zeros(shape, dtype=bool)
    for region in reversed(document['regions']):
        geometry = region['geometry']
        if geometry['type'] == 'polygon':
            window = np.s_[:, :]
            pixels = polygon_mask(shape, geometry['points'])
        else:
            window, pixels = rle_window(geometry['rows'], shape)
        y, x = (v - (axis.start or 0) for v, axis in zip(point, window))
        if 0 <= y < pixels.shape[0] and 0 <= x < pixels.shape[1] and pixels[y, x]:
            if region.get('op', 'add') != 'add':
                break
            result = np.zeros(shape, dtype=bool)
            result[window] = pixels & ~covered[window]
            return result
        covered[window] |= pixels
    raise DataError('AUTO_EMPTY', '此处没有可删除的标注')


def _canvas_edit(service, cube, request, original, state, document):
    adding = request.action == 'fill_region'
    if (original['status'] != 'ready' or request.revision != state.revision or request.candidates
            or not request.point or not request.erase_key or adding != bool(request.sam_ref)
            or request.erase_box is not None or request.erase_runs is not None):
        raise conflict()
    shape = state.label_map.shape
    y, x = request.point
    if y >= shape[0] or x >= shape[1]:
        raise DataError('INVALID_POINT', '点击超出图像范围')
    job = deepcopy(original)
    projection = service._describe(cube, deepcopy(original))
    displayed = {c['candidate_ref']: c for c in projection['candidates']}
    if (projection.get('needs_refresh') or projection['current_revision'] != state.revision
            or request.erase_key != erase_key(job, displayed)):
        raise conflict()
    if service.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
        raise DataError('SOURCE_CHANGED', '源数据已变化，请重新生成标注')
    regions = document['regions']
    step = dict(count=len(regions), changes={}, erase=True)
    review = job.pop('image_review', None)
    if review and review['revision'] == state.revision:
        step['review'] = review
    pending = [c for c in job['candidates'] if c['status'] in UNRESOLVED]
    occupied = state.label_map != -1
    timestamp = now()
    number = state.revision + 1
    identifiers = {r['region_id'] for r in regions}
    while f'r-{number:04d}' in identifiers:
        number += 1
    region_id = f'r-{number:04d}'
    if adding:
        label = job['image_label_id']
        if label not in state.label_ids:
            raise conflict()
        for c in pending:
            for row, start, length in c['rows']:
                occupied[row, start:start+length] = True
        if occupied[y, x]:
            raise DataError('AUTO_OVERLAP', '这里已有标注，右键可删除整块区域')
        row = service.sam.candidate(cube, request.sam_ref)
        if row[1] != state.revision or row[3] != 'pending':
            raise conflict()
        service.sam._view(cube, row[0])
        payload = unpacked(row[2])
        if payload['prompt']['points'] != [request.point] or payload['prompt']['point_labels'] != [1]:
            raise conflict()
        pixels = decode_rle(payload.pop('rows'), shape) & ~occupied
        if not pixels.any():
            raise DataError('SAM_EMPTY_MASK', '没有可补标的像素，请尝试手绘')
        regions.append(dict(region_id=region_id, op='add', source='model', confidence='medium',
            created_at=timestamp, class_index=state.label_ids.index(label),
            geometry=dict(type='pixel_set', rows=encode_rle(pixels), segments_fingerprint=None),
            provenance=dict(payload, candidate_ref=request.sam_ref, pixel_count=int(pixels.sum()))))
    elif occupied[y, x]:
        pixels = _visible_region(document, shape, request.point)
        regions.append(dict(region_id=region_id, op='erase', source='manual', created_at=timestamp,
            geometry=dict(type='pixel_set', rows=encode_rle(pixels), segments_fingerprint=None)))
    else:
        # Priority follows the order used to allocate overlapping pixels on save.
        target = next((c for c in pending if any(r == y and a <= x < a+n for r, a, n in c['rows'])), None)
        if not target:
            raise DataError('AUTO_EMPTY', '此处没有可删除的标注')
        step['changes'][target['candidate_ref']] = {k: target[k] for k in
            ('status', 'reason', 'reviewed_at', 'choice', 'reviewed_label_id') if k in target}
        target.update(status='rejected', choice='rejected', reviewed_at=timestamp, reason='画布删除')
    _push(job, step, document)
    revision = _record(service.sessions, cube, state, original, job, document,
                       lambda db: image_class.verify_job(db, cube, original, service))
    if adding:
        service.sam._consume(request.sam_ref, row[5], region_id)
    return dict(revision=revision, status='added' if adding else 'removed')


def decide(service, cube, request):
    if (isinstance(request, Decision) and request.action not in ('remove_region', 'fill_region')
            and (request.point is not None or request.sam_ref is not None)):
        raise conflict()
    if request.action == 'expand_limit':
        job = service._load(cube)
        if (not job or job['job_ref'] != request.job_ref or not service.can_expand(job)
                or request.candidates or any(v is not None for v in (
                    request.erase_box, request.erase_key, request.erase_runs))):
            raise conflict()
        config = StoredAutoStart.model_validate(dict(job['request'], revision=request.revision, resegment=False))
        return service.start(cube, config, expand_from=job, scheme=job['scheme'],
                             directory=job['scheme']['class_source'] == 'folder', folder_check=job.get('folder_check'))
    sessions = service.sessions
    with service.sam._lease(cube), sessions._lock, service.lock:
        original = service._load(cube)
        if not original or original['job_ref'] != request.job_ref:
            raise conflict()
        state = sessions._state(cube)
        document = json.loads(state.document_json)
        action = request.action
        if action != 'discard' and not original.get('image_label_id'):
            raise DataError('LEGACY_AUTO_JOB', '请先放弃旧轮次')
        if action in ('remove_region', 'fill_region'):
            return _canvas_edit(service, cube, request, original, state, document)
        if action == 'erase':
            return _erase(service, cube, request, original, state, document)
        job = deepcopy(original)
        if isinstance(request, Decision) and any(v is not None for v in (request.erase_box, request.erase_key, request.erase_runs)):
            raise conflict()
        image = job.get('image_review', {})
        # Check the persisted binding even when a client bypasses read(),
        # including idempotent decisions issued before a cache loss.
        if job['status'] == 'ready' and action in ('checked', 'no_target', 'adopt', 'merge', 'split', 'accept', 'finalize'):
            with connect_database(sessions.database) as db:
                issue = contours.cache_issue(db, cube, job)
            if issue:
                raise DataError('AUTO_REFRESH_REQUIRED', issue)
        if action in ('checked', 'no_target') and image.get('status') == action and image['revision'] == state.revision:
            return dict(revision=state.revision, status=action)
        if action == 'discard':
            if state.revision != request.revision or job['status'] in ('running', 'queued', 'canceling'):
                raise conflict()
            if 'baseline_doc' not in job:
                raise DataError('NO_BASELINE', '旧任务没有可验证的起始草稿，已保留现有修改')
            base = job['baseline_doc']
            baseline = remap_document(base, sessions.drafts.labels(cube))
            if (baseline['classes'][:len(base['classes'])] == base['classes']
                    and baseline['regions'] == base['regions']):
                # Leave unused palette additions out of the persisted document.
                # _restore still requires an exact match to the confirmed digest.
                baseline = base
            revision = _record(sessions, cube, state, original, None, baseline)
            # Keep the suspended pre-L2 manual stack. The next _state read
            # rasterizes the restored draft and refreshes the active scope.
            state.candidates.clear()
            state.gestures.clear()
            return dict(revision=revision, status='discarded')
        if job['status'] != 'ready':
            raise DataError('AUTO_NOT_READY', '任务尚未就绪，请重新读取')
        job['error'] = None
        by_ref = {c['candidate_ref']: c for c in job['candidates']}
        single = isinstance(request, AutoReview)
        refs = [request.candidate_ref] if single else request.candidates
        occupied = state.label_map != -1
        if action == 'finalize':
            # Save the visible union once, with existing manual edits taking priority.
            if request.candidates:
                raise DataError('INVALID_REQUEST', '自动保存不支持指定候选')
            if state.revision != request.revision:
                raise conflict()
            if service.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
                raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化，请重新生成')
            step = dict(count=len(document['regions']), changes={})
            if image.get('revision') == state.revision:
                step['review'] = image
            job.pop('image_review', None)
            label = job['image_label_id']
            if label not in state.label_ids:
                raise DataError('INVALID_LABEL', '缺少有效的项目类别，无法保存')
            identifiers = {r['region_id'] for r in document['regions']}
            number = state.revision + 1
            accepted_any = False
            for candidate in job['candidates']:
                if candidate['status'] not in UNRESOLVED:
                    continue
                ref = candidate['candidate_ref']
                step['changes'][ref] = {k: candidate[k] for k in
                    ('status', 'reason', 'reviewed_at', 'choice', 'reviewed_label_id') if k in candidate}
                if _claim_visible(candidate, occupied, step['changes'][ref]):
                    candidate.update(status='accepted', choice='image', reviewed_label_id=label, reviewed_at=now())
                    while f'r-{number:04d}' in identifiers:
                        number += 1
                    document['regions'].append(dict(region_id=f'r-{number:04d}', op='add',
                        source='folder' if job.get('folder_check') else 'manual',
                        class_index=state.label_ids.index(label), confidence='medium', created_at=now(),
                        geometry=dict(type='pixel_set', rows=candidate['rows'], segments_fingerprint=None),
                        provenance=provenance(job, candidate, label)))
                    number += 1
                    accepted_any = True
                else:
                    candidate.update(status='rejected', choice='rejected', reviewed_at=now(),
                                     reason='自动保存跳过：轮廓重叠或为空')
            has_regions = accepted_any or any(r.get('op', 'add') == 'add' for r in document['regions'])
            status = 'checked' if has_regions else 'no_target'
            job['image_review'] = dict(status=status, revision=state.revision + 1, at=now())
            _push(job, step, document)
            revision = _record(sessions, cube, state, original, job, document,
                               lambda db: image_class.verify_job(db, cube, original, service))
            return dict(revision=revision, status=status, accepted=accepted_any)
        if len(set(refs)) != len(refs) or any(ref not in by_ref for ref in refs):
            raise DataError('AUTO_CANDIDATE_NOT_FOUND', '候选重复或不存在')
        if action == 'adopt' and (not refs or any(by_ref[r]['status'] != 'pending'
                or by_ref[r].get('risk')!='normal' or not by_ref[r].get('batch_allowed') for r in refs)):
            raise DataError('AUTO_RISK', '请选择可批量保留的轮廓，风险区域请单独核对')
        status = dict(accept='accepted', adopt='accepted', reject='rejected', merge='merged').get(action, action)
        if single:
            current = by_ref[refs[0]]
            if current['status'] == status:
                return dict(revision=state.revision, status=status)
        if state.revision != request.revision:
            raise conflict()
        if service.sam.superpixels.source_identity(cube, full=True)[0] != job['baseline']:
            raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化，请重新生成')
        step = dict(count=len(document['regions']), changes={})
        if image.get('revision') == state.revision:
            step['review'] = image
        if action in ('checked', 'no_target'):
            if refs or any(c['status'] in UNRESOLVED for c in by_ref.values()):
                raise DataError('AUTO_PENDING', '仍有待核查或待修边的区域')
            if action == 'no_target' and any(c['status'] == 'accepted' for c in by_ref.values()):
                raise DataError('AUTO_ACCEPTED', '已有采纳区域，请先撤销')
            job['image_review'] = dict(status=action, revision=state.revision+1, at=now())
        else:
            job.pop('image_review', None)
            if action == 'merge':
                _merge(job, [by_ref[ref] for ref in refs], step, occupied)
            for ref in refs:
                candidate = by_ref[ref]
                if candidate['status'] not in UNRESOLVED:
                    raise DataError('AUTO_ALREADY_REVIEWED', '候选已核查，可撤销后重新选择')
                step['changes'][ref] = {k: candidate[k] for k in ('status', 'reason', 'reviewed_at', 'choice') if k in candidate}
                candidate['choice'] = 'image' if status == 'accepted' else status
                candidate['reviewed_at'] = now()
                if action == 'split':
                    _split(candidate, job, request, step, occupied)
                if status == 'accepted':
                    label = job['image_label_id']
                    if label not in state.label_ids:
                        raise DataError('INVALID_LABEL', '缺少有效的项目类别，无法采纳')
                    mask = decode_rle(candidate['rows'], occupied.shape)
                    if not mask.any() or np.any(occupied[mask]):
                        raise DataError('AUTO_OVERLAP', '候选为空或重叠，请核查后排除或修正')
                    occupied |= mask
                    identifiers = {r['region_id'] for r in document['regions']}
                    number = state.revision + 1
                    while f'r-{number:04d}' in identifiers:
                        number += 1
                    document['regions'].append(dict(region_id=f'r-{number:04d}', op='add',
                        source='folder' if job.get('folder_check') else 'manual',
                        class_index=state.label_ids.index(label), confidence='medium', created_at=now(),
                        geometry=dict(type='pixel_set', rows=candidate['rows'], segments_fingerprint=None),
                        provenance=provenance(job, candidate, label)))
                    candidate['reviewed_label_id'] = label
                if action == 'exclude':
                    if not (request.reason or '').strip():
                        raise DataError('REASON_REQUIRED', '请填写排除原因')
                    candidate['reason'] = request.reason.strip()
                if action in ('reject', 'non_target'):
                    candidate['reason'] = (request.reason or '').strip() or ('非目标' if action=='non_target' else '人工拒绝')
                candidate['status'] = status
        _push(job, step, document)
        def verify_folder(db):
            image_class.verify_job(db, cube, original, service)
        revision = _record(sessions, cube, state, original, job, document, verify_folder)
        return dict(revision=revision, status=status)
