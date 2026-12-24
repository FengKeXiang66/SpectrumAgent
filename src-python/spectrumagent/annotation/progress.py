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


def owned_batch_in(db, owner, preparation, allowed, reference=None):
    """Read the preparation receipt (no child masks) and its counters in one snapshot."""
    from spectrumagent.data import DataError
    progress = owned_progress_in(db, owner, reference)
    if not progress:
        return None
    project = projects.current(db)
    record = db.execute("""SELECT status,payload,request_id FROM annotation_preparation
        WHERE project_id=? AND owner_session=? AND ref=?""",
        (project, owner, progress['job_ref'])).fetchone()
    job = preparation.decode(*record[:2])
    ids = job['request']['cube_ids']
    execution = job.get('execute_ids', ids)
    selected = set(execution)
    if (job['project_id'] != project or job['job_ref'] != progress['job_ref']
            or job['request_id'] != record[2] or not 0 < len(ids) <= 1000
            or len(set(ids)) != len(ids) or not set(ids) <= allowed
            or [item['cube_id'] for item in job['items']] != ids
            or not execution or execution != [cube for cube in ids if cube in selected]
            or not job.get('retry_of') and execution != ids):
        raise DataError('SESSION_REFERENCE_INVALID', '任务成员或尝试范围不一致。')
    counters = json.loads(preparation._progress(job))
    if any(progress.get(k) != counters[k] for k in (
            'total', 'attempt', 'done', 'ready', 'failed', 'empty', 'pending', 'canceled')):
        raise DataError('SESSION_REFERENCE_INVALID', '任务统计尚不能核实。')
    return job, counters
