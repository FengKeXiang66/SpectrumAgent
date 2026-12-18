"""Live class overlays. Only the final save transaction commits human review."""
from copy import deepcopy
from dataclasses import replace
import json

import numpy as np

from spectrumagent.data import DataError
from . import folders, references
from .automatic import UNRESOLVED, provenance
from .auto_model import batch_safe, guard_suggestion, matches_source, verify_joint
from .draft import conflict
from .labels import now
from .raster import decode_rle, rasterize
from .review import latest, update


def label(job, candidate, folder):
    if (candidate['status'] != 'pending' or job.get('needs_refresh') or job.get('reference_issue')
            or candidate.get('parent_ref') or candidate.get('overlap') or not candidate['pixel_count']
            or job.get('statistics', {}).get('at_limit')):
        return None
    if job.get('mode') == folders.SPECTRAL or job.get('folder_check'):
        expected = job.get('folder_check')
        if (not expected or not folder or folder.get('reason') or not folder.get('token')
                or folder.get('batch_id') != expected['batch_id'] or folder.get('label_id') != expected['label_id']
                or folders.spectral_reason(job, candidate)):
            return None
    if folder:
        return folder['label_id'] if folder.get('token') and not folder.get('reason') else None
    if batch_safe(candidate) and matches_source(job, candidate):
        return candidate['recommendation']['label_id']
    return None


def skip_distant(job, candidate):
    """Only an untouched project-sample prediction can be left blank on save."""
    rec = candidate['recommendation']
    evidence = rec.get('reference') or {}
    params = evidence.get('params', {})
    return (candidate['status'] == 'pending' and not job.get('model') and not job.get('folder_check')
            and job.get('mode') != folders.SPECTRAL
            and not job.get('needs_refresh') and not job.get('reference_issue')
            and not job.get('statistics', {}).get('at_limit')
            and not candidate.get('overlap') and not rec.get('label_id')
            and params.get('rule') == 'nearest_angle' and bool(evidence.get('nearest'))
            and evidence['nearest'][0]['angle'] > params['max_angle']
            and matches_source(job, candidate))


def project(db, service, cube, state, timestamp, *, preview_cache=None):
    """Construct a private copy. Bind its inputs, including the actual persisted draft."""
    from .confirmation import inspect, digest
    original = latest(db, cube)
    if (not original or original['status'] != 'ready' or not original['candidates']
            or original.get('image_review') or original.get('needs_refresh')
            or original.get('statistics', {}).get('at_limit')):
        return None
    stored = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
    if (stored[0] if stored else 0) != state.revision:
        raise conflict()
    job = deepcopy(original)
    document = json.loads(state.document_json)
    info = folders.check_foreground(db, cube, folders.hint(db, cube, job),
                                    document['classes'], state.label_map)
    occupied = state.label_map != -1
    token = job['request'].get('reference_id')
    pending = [c for c in job['candidates'] if c['status'] in UNRESOLVED]
    if pending and token and not job.get('folder_check'):
        references.verify(service, db, cube, token, preview_cache=preview_cache)
        verify_joint(service.archive, db, job)
    if pending and job.get('model') and not token:
        model = service.archive.model_metadata(job['request']['model_id'])
        if model['sha256'] != job['model']['sha256']:
            raise DataError('AUTO_MODEL_CHANGED', '模型已变化，请更新推荐')
    decisions = []
    identifiers = {r['region_id'] for r in document['regions']}
    number = state.revision + 1
    for c in pending:
        guard_suggestion(job, c)
        proposal = folders.suggestion(job, c, info, occupied)
        if job.get('folder_check') and not (proposal or {}).get('token'):
            raise DataError('AUTO_PENDING', (proposal or {}).get('reason') or '仍有待核查或待修边区域，请先处理')
        if not proposal and skip_distant(job, c):
            c.update(status='rejected', reviewed_at=timestamp, reason='光谱角超过上限，未标注')
            continue
        key = label(job, c, proposal)
        if not key or key not in state.label_ids or (token and not job.get('folder_check') and references.foreground(
                db, cube, document['classes'], state.label_map, key)):
            raise DataError('AUTO_PENDING', '仍有未分类、冲突或需修边的区域，请先处理')
        mask = decode_rle(c['rows'], occupied.shape)
        if not mask.any() or np.any(occupied[mask]):
            raise DataError('AUTO_OVERLAP', '区域重叠或已被手工编辑，请先处理')
        occupied |= mask
        if proposal:
            c['folder_decision'] = {k:v for k,v in proposal.items() if k != 'token'}
        choice = 'folder' if proposal else 'recommendation'
        decisions.append((c['candidate_ref'], key, choice, proposal))
        c.update(status='accepted', choice=choice, reviewed_label_id=key, reviewed_at=timestamp)
        while f'r-{number:04d}' in identifiers:
            number += 1
        document['regions'].append(dict(region_id=f'r-{number:04d}', op='add',
            source='folder' if proposal else 'model', class_index=state.label_ids.index(key),
            confidence='medium', created_at=timestamp,
            geometry=dict(type='pixel_set', rows=c['rows'], segments_fingerprint=None),
            provenance=provenance(job, c, key)))
        number += 1
    if not any(c['status']=='accepted' for c in job['candidates']) and not np.any(state.label_map >= 0):
        return None
    document = service.sessions.drafts.validate(cube, document)
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    projected = replace(state, document_json=text, revision=state.revision+1,
                        label_map=rasterize(document, state.label_map.shape))
    job['image_review'] = dict(status='checked', revision=projected.revision, at=timestamp)
    # Only the review timestamp varies between preview and the user's final click.
    inputs = [stored, state.document_json, original, decisions]
    binding = {}
    item, signature = inspect(db, service.sessions, cube, projected, binding,
                              projection=(job, digest(inputs)), preview_cache=preview_cache)
    item.update(revision=state.revision, prefilled=len(decisions))
    return item, 'direct-'+signature, projected, job, binding['source']


def resolve(db, service, cube, base, ticket, timestamp, *, commit=False):
    """Recheck after staging, then persist region, decision and version atomically."""
    operation, expected = ticket
    stored = db.execute('SELECT signature,result FROM annotation_save_item WHERE operation=? AND cube_id=?',
                        (operation, cube)).fetchone()
    result = project(db, service, cube, base, timestamp)
    if not result or not stored or stored[1] or stored[0] != expected or result[1] != expected or result[0]['issues']:
        raise DataError('SAVE_CHANGED', '标注、类别或目录来源已变化，请重新核对保存范围')
    _, _, state, job, source = result
    if commit:
        original = latest(db, cube)
        if base.revision == 0 and not db.execute('SELECT 1 FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone():
            db.execute('INSERT INTO annotation_draft (cube_id,revision,document_json,schema_version,raster_rule_version,updated_at) '
                       'VALUES (?,?,?,1,1,?)', (cube, state.revision, state.document_json, timestamp))
        elif db.execute('UPDATE annotation_draft SET revision=?,document_json=?,updated_at=? WHERE cube_id=? AND revision=?',
                        (state.revision, state.document_json, timestamp, cube, base.revision)).rowcount != 1:
            raise conflict()
        update(db, cube, original, job)
    return state, job, source
