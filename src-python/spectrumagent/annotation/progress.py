"""Session-owned preparation progress without loading workers or mask payloads."""
import json

from spectrumagent import projects


def owned_progress_in(db, owner, reference=None, request_id=None, source_request=None):
    query = """SELECT ref,status,progress FROM annotation_preparation
               WHERE project_id=? AND owner_session=? AND owner_session IS NOT NULL"""
    params = [projects.current(db), owner]
    for column, value in (('ref', reference), ('request_id', request_id), ('source_request', source_request)):
        if value:
            query += f' AND {column}=?'
            params.append(value)
    row = db.execute(query+' ORDER BY rowid DESC LIMIT 1', params).fetchone()
    if not row:
        return None
    progress = json.loads(row[2]) if row[2] else {}
    progress.update(job_ref=row[0], status=row[1])
    if row[1] not in ('queued','running','canceling') and 'pending' in progress:
        progress['untouched'] = progress['pending']
    return progress
