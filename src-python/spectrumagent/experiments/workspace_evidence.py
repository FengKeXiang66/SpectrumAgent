"""Version checks and project-local record of workbench data use."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from .inputs import file_snapshot, sha256
from .workspace_audit import identities, members, refresh

CHANGED = '来源、标注版本或区域副本已变化，请从已保存标注重新建立工作台方案。'


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_data_use (
        project_id TEXT NOT NULL, run_id TEXT NOT NULL, purpose TEXT NOT NULL,
        accessed_at TEXT NOT NULL, tokens_json TEXT NOT NULL,
        PRIMARY KEY(project_id, run_id, purpose))""")


def now():
    return datetime.now(timezone.utc).isoformat()


def pin(path, check=None):
    stamp = file_snapshot(path, check)
    digest = sha256(path, check)
    if stamp != file_snapshot(path, check):
        raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
    return stamp, digest


def registry_version(db, cube):
    row = db.execute('''SELECT d.payload,d.raw,m.revision,m.header_key,m.payload,s.signature,b.revision
                        FROM dataset_registry d LEFT JOIN dataset_measurement m ON m.cube_id=d.id
                        LEFT JOIN dataset_source_signature s ON s.cube_id=d.id
                        LEFT JOIN dataset_band_selection b ON b.cube_id=d.id
                        WHERE d.id=? AND d.project_id=?''', (cube, projects.current(db))).fetchone()
    if not row:
        raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
    return hashlib.sha256(json.dumps(list(row), ensure_ascii=False).encode()).hexdigest()


def check_versions(db, document):
    result = []
    for row in document['workspace_selection']:
        cube = row['cube_id']
        projects.require(db, 'cube', cube)
        if row.get('registry_version') and row['registry_version'] != registry_version(db, cube):
            raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
        saved = db.execute("""SELECT c.annotation_version_id,c.document_sha256,c.draft_revision
            FROM annotation_confirmation_state c JOIN annotation_draft d
            ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
            WHERE c.cube_id=? AND NOT EXISTS
            (SELECT 1 FROM annotation_review_open WHERE cube_id=c.cube_id)""", (cube,)).fetchone()
        if row.get('annotation_version') and (not saved or tuple(saved[:2]) != (
                row['annotation_version'], row['annotation_sha256'])):
            raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
        result.append(tuple(saved) if saved else None)
    return result


def check_stamps(record):
    doc = record['document']
    bound = members(doc)
    for row in doc['workspace_selection']:
        member = bound[row['roi_ref']]
        for kind, stamp in row.get('stamps', {}).items():
            if file_snapshot(record['sources'][member[kind + '_ref']]) != stamp:
                raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)


def check_files(record, *, training_only=False, check=None):
    try:
        return _check_files(record, training_only, check)
    except (KeyError, OSError, ValueError) as error:
        raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED) from error


def _check_files(record, training_only, check):
    document = record['document']
    by_ref = members(document)
    train = {m['roi_ref'] for m in document['train']['members']}
    cache = {}
    for row in document['workspace_selection']:
        member = by_ref[row['roi_ref']]
        for key, field in [('header', 'header_hash'), ('data', 'source_hash'), ('roi', 'roi_sha256')]:
            path = record['sources'][member[key + '_ref']]
            # Study can stat a sealed file but never opens its labels or spectra for scoring.
            if training_only and row['roi_ref'] not in train:
                if row.get('stamps') and file_snapshot(path, check) != row['stamps'][key]:
                    raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
                continue
            if path not in cache:
                cache[path] = pin(path, check)
            stamp, digest = cache[path]
            if ((row.get(field) and row[field] != digest) or
                    (row.get('stamps') and stamp != row['stamps'][key])):
                raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
    return cache


def legacy_sources(document, sources, files=None):
    # Legacy S aliases have no physical semantics. A digest can identify duplicate input only.
    from copy import deepcopy
    if all(r.get('source_hash') for r in document['workspace_selection']):
        return document
    copy = deepcopy(document)
    by_ref = members(copy)
    for row in copy['workspace_selection']:
        if not row.get('source_hash'):
            path = sources[by_ref[row['roi_ref']]['data_ref']]
            row['source_hash'] = files[path][1] if files is not None else sha256(path)
    return copy


def _tokens(row):
    values = identities(row)
    keys = {'source:' + (row.get('source_hash') or row['cube_id']), 'cube:' + row['cube_id']}
    for field in ('object_id', 'batch'):
        for value in values[field]:
            keys.add(field + ':' + hashlib.sha256(value.encode()).hexdigest())
    return keys


def history(db, document):
    used = set()
    for (raw,) in db.execute('SELECT tokens_json FROM workspace_data_use WHERE project_id=?',
                             (projects.current(db),)):
        used.update(json.loads(raw))
    if document.get('isolation_goal') != 'batch':
        used = {key for key in used if not key.startswith('batch:')}
    return [r['number'] for r in document['workspace_selection'] if _tokens(r) & used]


def history_for_goal(database, document, goal):
    with connect_database(database) as db:
        return history(db, {**document, 'isolation_goal': goal or document.get('isolation_goal', 'object')})


def recheck(db, document):
    check_versions(db, document)
    report = refresh(document, exposed=history(db, document))
    if report['blocked']:
        raise DataError('INVALID_SPLIT', report['summary'])
    return report


def evidence(document):
    report = document['workspace_audit']
    by_ref = members(document)
    rows = document['workspace_selection']
    sides = {role: [m['roi_ref'] for m in (document.get(role) or {}).get('members', [])]
             for role in ('train', 'test')}
    return dict(version=1, selection=rows, audit=report, sides=sides,
                seed=document.get('split_seed'), mapping=document.get('mapping_receipt'),
                development_only=document.get('development_only', False),
                bindings={ref: [m['header_ref'], m['data_ref']] for ref, m in by_ref.items()})


def restore(document, sources):
    """Translate archived immutable ROI refs to the new draft's S aliases."""
    saved = document.pop('workspace_evidence', None)
    if not saved:
        return
    refs = {Path(sources[ref]).stem: ref for ref in members(document)}
    document.update(workspace_selection=[{**row, 'roi_ref': refs[row['cube_id']]} for row in saved['selection']],
                    mapping_version=saved['audit']['mapping_version'], mapping_receipt=saved.get('mapping'),
                    isolation_goal=saved['audit']['goal'], split_seed=saved.get('seed'),
                    development_only=saved.get('development_only', False), workspace_audit=saved['audit'])


def record_profile(database, identifier, cubes, hashes):
    with connect_database(database) as db:
        db.execute('INSERT INTO workspace_data_use VALUES (?,?,?,?,?)',
                   (projects.current(db), identifier, 'profile', now(), json.dumps(['cube:' + cube for cube in cubes] + ['source:' + value for value in hashes])))


def record_access(database, evidence, identifier, purpose):
    if not evidence:
        return
    rows = evidence['selection']
    refs = set(evidence['sides']['train' if purpose in ('study', 'fit', 'profile') else 'test'])
    touched = [row for row in rows if row['roi_ref'] in refs]
    tokens = set().union(*(_tokens(row) for row in touched))
    stamp = now()
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        doc = dict(workspace_selection=rows, isolation_goal=evidence['audit']['goal'])
        check_versions(db, doc)
        if purpose == 'independent_test' and (not evidence['audit']['eligible'] or
                set(history(db, doc)).intersection(r['number'] for r in touched)):
            raise DataError('INVALID_SPLIT', '该测试组已使用或独立性未验证，请重新审阅并另留测试组。')
        db.execute('INSERT INTO workspace_data_use VALUES (?,?,?,?,?)',
                   (projects.current(db), identifier, purpose, stamp, json.dumps(sorted(tokens))))
    return dict(purpose=purpose, accessed_at=stamp, numbers=[r['number'] for r in touched])


def validate_config(config, *, training_only=False, hashes=None):
    saved = config.workspace_evidence
    if not saved:
        return
    by_ref = {row['roi_ref']: row for row in saved['selection']}
    for role in (('train',) if training_only or config.test is None else ('train', 'test')):
        spec = getattr(config, role)
        for ref, member in zip(saved['sides'][role], spec.members, strict=True):
            row = by_ref[ref]
            if Path(member.roi_path).stem != row['cube_id']:
                raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
            for key, field in [('header', 'header_hash'), ('data', 'source_hash'), ('roi', 'roi_sha256')]:
                path = getattr(member, key + '_path')
                if row.get(field) and (hashes.get(path) if hashes is not None else sha256(path)) != row[field]:
                    raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
