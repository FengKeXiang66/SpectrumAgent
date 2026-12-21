"""A review action and its edits share one draft CAS transaction."""
from copy import deepcopy
from hashlib import sha256
import json
from typing import Annotated, Literal

import numpy as np
from pydantic import Field

from backend.database import connect_database
from spectrumagent.data import DataError
from .automatic import AutoReview, AutoStart, UNRESOLVED, erase_key, provenance
from . import contours, folders, material_check
from .review_overlay import split_parts
from .draft import EraseRuns, Input, conflict, remap_document
from .engines.sam import packed, unpacked
from .labels import now
from .raster import decode_rle, encode_rle, erase_mask, rasterize
from .auto_model import verify_joint, batch_safe, matches_source, guard_suggestion, assess
from uuid import uuid4


class Decision(Input):
    folder_batch: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')] | None = None
    reference_id: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    job_ref: str
    revision: Annotated[int, Field(ge=0)]
    action: Literal['adopt', 'checked', 'no_target', 'discard', 'erase']
    candidates: Annotated[list[str], Field(max_length=128)] = Field(default_factory=list)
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
    if job and (job.get('folder_check') or {}).get('material_version') == material_check.VERSION:
        job['statistics']['material'] = material_check.summary(job['candidates'])

    def commit(db, doc, revision):
        if check_folder:
            check_folder(db)
        if job is None:
            _restore(db, cube, original, doc, revision)
        else:
            update(db, cube, original, job)
    return sessions.drafts._change_checked(cube, state.revision, lambda *_: (document, {}), on_write=commit)['revision']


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
    # Material rounds are admitted only on untouched targets. Preserve their
    # exact masks and verdicts across edits and undo. Live occupancy is checked
    # against check_rows before any assignment, including after an erasure.
    if (job.get('folder_check') or {}).get('material_version'):
        issue = contours.cache_issue(db, cube, job)
        if issue:
            job['needs_refresh'] = issue
            job.pop('image_review', None)
        return
    from . import schemes
    try:
        raw = contours.load_bound(db, cube, job, shape)
        request = AutoStart.model_validate(job['request'])
        previous = job['candidates']
        candidates, stats = contours.filter_masks(raw['items'], rasterize(document, shape) == -1,
            request, lambda: None, previous, job.setdefault('mask_refs', {}),
            background_indices=job.get('statistics', {}).get('background_indices', ()),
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
            guard_suggestion(job, prior)
            candidates[i] = prior
        else:
            c['origin'] = dict(model=None, model_id=None, mapping={}, invalidated=True)
            assess(c, dict(label_id=None, risk='unknown', reason='有效区域已变化，请刷新推荐或手动指定'),
                   stats['at_limit'])
    if purifying:
        stats['purification'] = purification.summary(candidates)
    stats['density'] = raw['density']
    job.update(candidates=candidates, statistics=stats, covered_count=stats['covered'])
    job.pop('needs_refresh', None)


def record_edit(db, cube, revision, before, document, shape):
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
            guard_suggestion(job, candidate)
    if 'edit' in step or (not step.get('erase') and job.get('reused_contours') and len(document['regions']) < old_count):
        with connect_database(sessions.database) as db:
            reconcile(db, cube, job, document, state.label_map.shape)
    job.pop('image_review', None)
    if 'review' in step and not job.get('needs_refresh'):
        job['image_review'] = dict(step['review'], revision=state.revision+1)
    _record(sessions, str(cube), state, original, job, document)
    return True


def _split(candidate, job, request, step, occupied):
    if len(job['candidates']) + 2 > 128:
            raise DataError('AUTO_LIMIT', '候选已达上限，请排除原区域并用多边形或手绘工具分别补画')
    mask = decode_rle(candidate['rows'], occupied.shape) & ~occupied
    first, second, _ = split_parts(mask, request.axis, request.position)
    children = []
    for part in (first, second):
        rows = encode_rle(part)
        child = dict(candidate_ref='ac-'+uuid4().hex, parent_ref=candidate['candidate_ref'],
                     rows=rows, original_rows=rows, status='pending', pixel_count=int(part.sum()),
                     predicted_iou=None, stability_score=None, edge_trim=dict(radius=0),
                     risk='unknown', batch_allowed=False, origin=dict(model=None,model_id=None,mapping={}),
                     recommendation=dict(label_id=None,reason='人工拆分区域，请逐块指定类别'))
        job['candidates'].append(child)
        children.append(child['candidate_ref'])
    candidate.update(split_at=dict(axis=request.axis,position=request.position,children=children))
    step['children'] = children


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
        raise DataError('AUTO_REFRESH_REQUIRED', '标注或推荐已变化，请刷新后重新擦除')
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
        item = displayed[ref]
        if item.get('angle_skipped') or not any(cut[y, x:x+n].any() for y, x, n in candidate['rows']):
            continue
        proposal = item.get('folder')
        label = item.get('draft_label_id')
        if not label or label not in state.label_ids or prefill.label(job, candidate, proposal) != label:
            raise DataError('AUTO_PENDING', '擦除范围包含未赋类候选，请先在「改类别」中指定类别或排除该区域')
        mask = decode_rle(candidate['rows'], state.label_map.shape)
        if occupied[mask].any():
            raise DataError('AUTO_OVERLAP', '候选与已有标注重叠，请先核对区域')
        occupied |= mask
        step['changes'][ref] = {k:candidate[k] for k in ('status','reason','reviewed_at','choice') if k in candidate}
        number = prefill.append_prefill(job, candidate, proposal, label, state, document, identifiers, number, timestamp)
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
        info = folders.check_foreground(db, cube, folders.hint(db, cube, original), document['classes'], state.label_map)
        if info != projection.get('folder'):
            raise folders.stale()
        token = original['request'].get('reference_id')
        if token:
            references.verify(service, db, cube, token)
            verify_joint(service.archive, db, original)
        elif original.get('model'):
            meta = service.archive.model_metadata(original['request']['model_id'])
            if meta['sha256'] != original['model']['sha256']:
                raise DataError('AUTO_MODEL_CHANGED', '模型已变化，请更新推荐')

    revision = _record(service.sessions, cube, state, original, job, document, verify)
    return dict(revision=revision, status='erased')


def decide(service, cube, request):
    sessions = service.sessions
    with service.sam._lease(cube), sessions._lock, service.lock:
        original = service._load(cube)
        if not original or original['job_ref'] != request.job_ref:
            raise conflict()
        state = sessions._state(cube)
        document = json.loads(state.document_json)
        action = request.action
        if action == 'erase':
            return _erase(service, cube, request, original, state, document)
        job = deepcopy(original)
        if isinstance(request, Decision) and any(v is not None for v in (request.erase_box, request.erase_key, request.erase_runs)):
            raise conflict()
        image = job.get('image_review', {})
        # Check the persisted binding even when a client bypasses read(),
        # including idempotent decisions issued before a cache loss.
        if job['status'] == 'ready' and action in ('checked', 'no_target', 'adopt', 'split', 'accept'):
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
        for candidate in job['candidates']:
            guard_suggestion(job, candidate)
        by_ref = {c['candidate_ref']: c for c in job['candidates']}
        single = isinstance(request, AutoReview)
        refs = [request.candidate_ref] if single else request.candidates
        if len(set(refs)) != len(refs) or any(ref not in by_ref for ref in refs):
            raise DataError('AUTO_CANDIDATE_NOT_FOUND', '候选重复或不存在')
        def current_hint(db):
            # The draft revision CAS protects the pre-decision map. Recheck
            # directory ownership and background identities in the write transaction.
            return folders.check_foreground(db, cube, folders.hint(db, cube, original),
                                            document['classes'], state.label_map)

        with connect_database(sessions.database) as db:
            info = current_hint(db)
        occupied = state.label_map != -1
        suggestions = {r:folders.suggestion(job, by_ref[r], info, occupied) for r in refs}
        via_folder = single and request.choice == 'folder'
        ref_id = job['request'].get('reference_id')
        using_suggestion = action=='adopt' or single and action=='accept' and request.choice!='manual'
        if using_suggestion and material_check.evidence_issue(job):
            raise DataError('AUTO_RISK', material_check.evidence_issue(job))
        if using_suggestion and material_check.blocked(job):
            raise DataError('AUTO_RISK', '存在材质风险，请逐区人工指定类别或排除')
        expected = job.get('folder_check')
        if action == 'adopt' and request.folder_batch != (expected or {}).get('batch_id'):
            raise folders.stale()
        if using_suggestion and not expected and info and info.get('reason') and single:
            raise DataError('AUTO_RISK', info['reason'])
        if using_suggestion and expected and single and not via_folder:
            raise DataError('AUTO_RISK', '组合模式只能采纳有效的目录类别，或手动指定')
        original_status = {r:by_ref[r]['status'] for r in refs}

        def verify_references(db):
            if not using_suggestion:
                return
            if request.reference_id != ref_id:
                raise conflict()
            if ref_id:
                from . import references
                references.verify(service, db, str(cube), ref_id)
                verify_joint(service.archive, db, original)
            elif expected and service.sam.superpixels.source_identity(cube, full=True)[0] != original['baseline']:
                raise DataError('SOURCE_CHANGED', '源文件已变化，请重新准备光谱提纯')
            if ref_id or expected:
                if expected:
                    # Recheck the unmodified pending snapshot, including in the
                    # draft transaction after the review copy has been edited.
                    live = current_hint(db)
                    unavailable = state.label_map != -1
                    for c in original['candidates']:
                        key = c['candidate_ref']
                        if key not in suggestions:
                            continue
                        proposal = folders.suggestion(original, c, live, unavailable)
                        if not proposal or not proposal.get('token') or proposal != suggestions[key]:
                            raise DataError('AUTO_RISK', (proposal or {}).get('reason') or '目录或光谱依据已失效')
                for ref in refs:
                    c = by_ref[ref]
                    label = c['recommendation'].get('label_id')
                    by_directory = (expected and original.get('single_object') and via_folder
                                    and (suggestions.get(ref) or {}).get('token'))
                    if not matches_source(original,c) or not (label or by_directory) or original_status[ref] not in UNRESOLVED:
                        raise conflict()
                    if action=='adopt' and not expected and references.foreground(db,cube,document['classes'],state.label_map,label):
                        raise DataError('AUTO_RISK','图中已有其他前景类别，请逐项核查')
        if using_suggestion and (ref_id or request.reference_id or expected):
            with connect_database(sessions.database) as db:
                verify_references(db)
        if via_folder:
            proposal = suggestions[refs[0]]
            if (action != 'accept' or not proposal or not request.folder_token
                    or request.folder_token != proposal.get('token') or request.label_id != proposal['label_id']):
                raise DataError('FOLDER_STALE', '目录建议已失效或存在冲突，请刷新后人工核查')
        if action == 'adopt' and any(p and p['reason'] for p in suggestions.values()):
            raise DataError('AUTO_RISK', '目录提示需逐项核对，不能批量采纳')
        if action == 'adopt' and not refs:
            raise DataError('EMPTY_SELECTION', '请先勾选要采纳的推荐')
        if action == 'adopt' and not all(matches_source(job, by_ref[r]) and batch_safe(by_ref[r]) for r in refs):
            raise DataError('AUTO_RISK', '仅可批量采纳待核查的正常推荐，请逐项检查风险区域')
        if single and request.choice == 'recommendation' and (action != 'accept' or not request.label_id
                or not matches_source(job, by_ref[refs[0]])
                or request.label_id != by_ref[refs[0]]['recommendation'].get('label_id')):
            raise DataError('AUTO_RECOMMENDATION', '推荐已变化，请重新核对')
        status = dict(accept='accepted', adopt='accepted', reject='rejected').get(action, action)
        if single:
            current = by_ref[refs[0]]
            manual_override = (status == 'accepted' and request.choice == 'manual'
                               and current.get('choice') in ('batch', 'folder', 'recommendation', 'directory_confirmed'))
            if not manual_override and current['status'] == status and current.get('reviewed_label_id') == request.label_id:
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
            for ref in refs:
                candidate = by_ref[ref]
                if single and action == 'accept' and candidate['status'] == 'accepted':
                    if request.label_id not in state.label_ids:
                        raise DataError('INVALID_LABEL', '请选择当前项目有效标签')
                    index = next((i for i, r in enumerate(document['regions'])
                                  if (r.get('provenance') or {}).get('auto_candidate_ref') == ref), None)
                    if index is None:
                        raise conflict()
                    region = document['regions'][index]
                    step['prior_region'] = [index, deepcopy(region)]
                    step['changes'][ref] = {k: candidate[k] for k in ('status', 'reviewed_label_id', 'reviewed_at','choice','folder_decision') if k in candidate}
                    region['class_index'] = state.label_ids.index(request.label_id)
                    candidate.update(reviewed_label_id=request.label_id, reviewed_at=now(),choice='reclassified')
                    region['source'] = 'manual'
                    region['provenance']['choice'] = 'reclassified'
                    region['provenance'].update(reviewed_label_id=request.label_id, reviewed_at=candidate['reviewed_at'])
                    continue
                if candidate['status'] not in UNRESOLVED:
                    raise DataError('AUTO_ALREADY_REVIEWED', '候选已核查，可撤销后重新选择')
                step['changes'][ref] = {k: candidate[k] for k in ('status', 'reason', 'reviewed_at', 'choice') if k in candidate}
                if suggestions[ref]:
                    candidate['folder_decision'] = {k:v for k,v in suggestions[ref].items() if k != 'token'}
                candidate['choice'] = 'batch' if action == 'adopt' else request.choice if action == 'accept' else status
                candidate['reviewed_at'] = now()
                if action == 'split':
                    _split(candidate, job, request, step, occupied)
                if status == 'accepted':
                    label = (request.label_id if single else suggestions[ref]['label_id'] if expected
                             else candidate['recommendation'].get('label_id'))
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
                    document['regions'].append(dict(region_id=f'r-{number:04d}', op='add', source='folder' if via_folder or (expected and action == 'adopt') else 'model' if candidate['choice'] in ('batch','recommendation') else 'manual',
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
            if using_suggestion and (ref_id or expected):
                verify_references(db)
            if current_hint(db) != info:
                raise conflict()
        revision = _record(sessions, cube, state, original, job, document, verify_folder)
        return dict(revision=revision, status=status)
