"""Live class overlays. Only the final save transaction commits human review."""
from copy import deepcopy
from dataclasses import replace
import json

import numpy as np

from spectrumagent.data import DataError
from . import image_class
from .automatic import UNRESOLVED, provenance
from .draft import conflict
from .labels import now
from .raster import decode_rle, rasterize
from .review import latest, update


def append_prefill(job, c, state, document, identifiers, number, timestamp):
    """Use identical provenance for a confirmed prefill and one brought into a draft for editing."""
    key = job['image_label_id']
    proposal = job.get('folder_check')
    if proposal:
        c['folder_decision'] = {k:v for k,v in proposal.items() if k != 'token'}
    c.update(status='accepted', choice='image',
             reviewed_label_id=key, reviewed_at=timestamp)
    while f'r-{number:04d}' in identifiers:
        number += 1
    region_id = f'r-{number:04d}'
    identifiers.add(region_id)
    document['regions'].append(dict(region_id=region_id, op='add', source='folder' if proposal else 'manual',
        class_index=state.label_ids.index(key), confidence='medium', created_at=timestamp,
        geometry=dict(type='pixel_set', rows=c['rows'], segments_fingerprint=None),
        provenance=provenance(job, c, key)))
    return number + 1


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
    image_class.verify_job(db, cube, job, service, preview_cache=preview_cache)
    occupied = state.label_map != -1
    pending = [c for c in job['candidates'] if c['status'] in UNRESOLVED]
    if not pending or job.get('history') or any(c['status'] != 'pending' or not c.get('batch_allowed')
                                                or c.get('risk')!='normal' or c.get('overlap') or not c['pixel_count'] for c in pending):
        return None
    proposal = job.get('folder_check')
    key = job['image_label_id']
    if key not in state.label_ids:
        raise conflict()
    decisions = []
    identifiers = {r['region_id'] for r in document['regions']}
    number = state.revision + 1
    for c in pending:
        mask = decode_rle(c['rows'], occupied.shape)
        if not mask.any() or np.any(occupied[mask]):
            raise DataError('AUTO_OVERLAP', '区域重叠或已被手工编辑，请先处理')
        occupied |= mask
        number = append_prefill(job, c, state, document, identifiers, number, timestamp)
        decisions.append((c['candidate_ref'], key, c['choice'], proposal))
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
