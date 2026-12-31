"""Version checks and project-local record of workbench data use."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from .inputs import file_snapshot, sha256
from . import source_use
from .workspace_audit import members, refresh

CHANGED = '来源、标注版本或区域副本已变化，请从已保存标注重新建立工作台方案。'


def initialize(db):
    source_use.initialize(db)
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
    reserve = document.get('inference_reserve')
    if reserve:
        active = document['workspace_selection']
        graph = source_use.Graph(db, active + reserve)
        goal = document.get('isolation_goal', 'object')
        protected = set().union(*(graph.group(r, goal) for r in reserve))
        if any(protected.intersection(graph.group(r, goal)) for r in active):
            raise DataError('INVALID_SPLIT', '仅推理图片与训练或测试图片属于同一来源或关联组，请整组留出。',
                            reason_code='inference_reserve_source_overlap')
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


def check_files(record, *, training_only=False, check=None, trust_unchanged_stamps=False):
    try:
        return _check_files(record, training_only, check, trust_unchanged_stamps)
    except (KeyError, OSError, ValueError) as error:
        raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED) from error


def _check_files(record, training_only, check, trust_unchanged_stamps):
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
            if trust_unchanged_stamps:
                # Only draft interactions can reuse a digest pinned at intake. Require every binding,
                # including repeated references to the same path, to agree with the current identity.
                if not row.get(field) or not isinstance(row.get('stamps'), dict) or not row['stamps'].get(key):
                    raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
                if path not in cache:
                    cache[path] = file_snapshot(path, check), row[field]
            elif path not in cache:
                cache[path] = pin(path, check)
            stamp, digest = cache[path]
            if ((row.get(field) and row[field] != digest) or
                    (row.get('stamps') and stamp != row['stamps'][key])):
                raise DataError('EXPERIMENT_INPUT_CHANGED', CHANGED)
    return cache


def legacy_sources(document, sources, files=None, *, training_only=False):
    # Legacy S aliases have no physical semantics. A digest can identify duplicate input only.
    from copy import deepcopy
    if all(r.get('source_hash') for r in document['workspace_selection']):
        return document
    if training_only:
        # A shared image is a training source too. Never read a test-only file to infer its digest.
        train = {m['roi_ref'] for m in document['train']['members']}
        if any(r['roi_ref'] not in train and not r.get('source_hash') for r in document['workspace_selection']):
            raise DataError('INVALID_SPLIT', '旧版方案缺少留出图片的来源摘要，无法核对训练和测试是否同源。'
                            '请重新核对并保存整图划分，再进行训练侧体检或寻优。', reason_code='reserve_missing_provenance')
    copy = deepcopy(document)
    by_ref = members(copy)
    for row in copy['workspace_selection']:
        if not row.get('source_hash'):
            path = sources[by_ref[row['roi_ref']]['data_ref']]
            row['source_hash'] = files[path][1] if files is not None else sha256(path)
    return copy


_tokens = source_use.tokens


class History(list):
    """Sequence compatibility with 2B, plus scoped evidence for preview and review."""
    def __init__(self, graph, rows, goal):
        super().__init__()
        self.tuned, self.conflicts, self.groups = [], [], {}
        self.sealed = set()
        relevant = set()
        for row in rows:
            group = graph.group(row, goal)
            relevant.update(group)
            number = row['number']
            if group & graph.sealed:
                self.sealed.add(number)
            if group & graph.used:
                self.append(number)
            if group & graph.developed:
                self.tuned.append(number)
            if group & graph.conflicts:
                self.conflicts.append(number)
            self.groups.setdefault(min(group), []).append(number)
        self.binding = graph.binding(relevant)
        self.holds = source_use.digest(sorted(relevant & graph.held))


def history(db, document):
    rows = document['workspace_selection']
    return History(source_use.Graph(db, rows), rows, document.get('isolation_goal', 'object'))


def history_for_goal(database, document, goal):
    with connect_database(database) as db:
        return history(db, {**document, 'isolation_goal': goal or document.get('isolation_goal', 'object')})


def recheck(db, document):
    check_versions(db, document)
    independent = document.get('test_usage') == 'independent_test'
    report = refresh(document, exposed=history(db, document))
    if independent and not report['eligible']:
        raise DataError('INVALID_SPLIT', report['summary'] + '原独立用途未改变，请重新预览并确认。', reason_code='downgrade')
    if report['blocked']:
        raise DataError('INVALID_SPLIT', report['summary'], reason_code='not_independent')
    return report


def evidence(document):
    report = document['workspace_audit']
    by_ref = members(document)
    rows = document['workspace_selection']
    sides = {role: [m['roi_ref'] for m in (document.get(role) or {}).get('members', [])]
             for role in ('train', 'test')}
    # A model may reuse the registered originals, never the reserved masks or draft source aliases.
    reserve = [{k: r[k] for k in ('number', 'cube_id', 'name', 'counts', 'source_hash', 'header_hash', 'registry_version')}
               for r in document.get('inference_reserve', [])]
    return dict(version=1, selection=rows, audit=report, sides=sides,
                **({'inference_reserve': reserve} if reserve else {}),
                seed=document.get('split_seed'), mapping=document.get('mapping_receipt'),
                development_only=document.get('development_only', False),
                bindings={ref: [m['header_ref'], m['data_ref']] for ref, m in by_ref.items()})


def restore(document, sources):
    """Translate archived immutable ROI refs to the new draft's S aliases."""
    saved = document.pop('workspace_evidence', None)
    if not saved:
        return
    if saved.get('inference_reserve'):
        document['inference_reserve'] = saved['inference_reserve']
    refs = {Path(sources[ref]).stem: ref for ref in members(document)}
    document.update(workspace_selection=[{**row, 'roi_ref': refs[row['cube_id']]} for row in saved['selection']],
                    mapping_version=saved['audit']['mapping_version'], mapping_receipt=saved.get('mapping'),
                    isolation_goal=saved['audit']['goal'], split_seed=saved.get('seed'),
                    development_only=saved.get('development_only', False), workspace_audit=saved['audit'])


def read_graph(db, rows):
    """Include reserve aliases removed from workspace_selection when a split was saved."""
    extra = list(rows)
    for raw, in db.execute("""SELECT json_extract(d.document_json,'$.inference_reserve')
            FROM experiment_dialogue d JOIN agent_session s ON s.id=d.session_id
            WHERE s.project_id=? AND json_type(d.document_json,'$.inference_reserve')='array'
            AND (d.active=1 OR d.run_status IN ('running','succeeded') OR EXISTS (
                SELECT 1 FROM study_task t WHERE t.session_id=d.session_id AND t.revision=d.revision
                AND t.status IN ('queued','running')))""", (projects.current(db),)):
        extra.extend(json.loads(raw))
    return source_use.Graph(db, extra)


def profile_holdout_reason(db, cubes):
    """Whole-workspace diagnostics cannot exclude held regions within an image."""
    selected = set(cubes)
    for raw, in db.execute("""SELECT d.document_json FROM experiment_dialogue d
            JOIN agent_session s ON s.id=d.session_id WHERE s.project_id=?
            AND json_type(d.document_json,'$.workspace_selection')='array'
            AND (d.active=1 OR d.run_status IN ('running','succeeded') OR EXISTS (
                SELECT 1 FROM study_task t WHERE t.session_id=d.session_id AND t.revision=d.revision
                AND t.status IN ('queued','running')))""", (projects.current(db),)):
        document = json.loads(raw)
        refs = {r['roi_ref'] for r in document['workspace_selection'] if r['cube_id'] in selected}
        if any(m['roi_ref'] in refs and (m.get('region_split') or {}).get('test_ids')
               for m in (document.get('train') or {}).get('members', [])):
            return 'profile_includes_holdout_regions'
        if (any(m['roi_ref'] in refs for m in (document.get('test') or {}).get('members', []))
                or any(r['cube_id'] in selected for r in document.get('inference_reserve', []))):
            return 'profile_includes_holdout_images'


def check_profile_holdouts(db, cubes):
    reason = profile_holdout_reason(db, cubes)
    if reason:
        detail = ('全部标注会包含本项目训练方案的图内留出区域，请在对应方案中体检训练侧数据。'
                  if reason == 'profile_includes_holdout_regions' else
                  '全部标注包含本项目训练方案留出的测试或仅推理图片，请在对应方案中体检训练侧数据。')
        raise DataError('DATA_PROFILE_INPUT_INVALID', detail, reason_code=reason)


def record_profile(database, identifier, cubes, hashes):
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        # Another session may have changed its split while large files were being hashed.
        check_profile_holdouts(db, cubes)
        rows = [source_use.image(c, h) for c, h in zip(cubes, hashes, strict=True)]
        graph = source_use.Graph(db, rows)
        for row in rows:
            graph.protect(row)
            source_use.insert(db, graph.project, identifier, row, 'profile', source_use.digest(row), _tokens(row))
        db.execute('INSERT INTO workspace_data_use VALUES (?,?,?,?,?)',
                   (projects.current(db), identifier, 'profile', now(), json.dumps(['cube:' + cube for cube in cubes] + ['source:' + value for value in hashes])))


def record_access(database, evidence, identifier, purpose):
    if not evidence:
        return
    if purpose not in ('study', 'fit', 'profile', 'independent_test', 'development_regression'):
        raise DataError('INVALID_SPLIT', '用途未识别，请重新审阅。', reason_code='test_eligibility_changed')
    rows = evidence['selection']
    refs = set(evidence['sides']['train' if purpose in ('study', 'fit', 'profile') else 'test'])
    touched = [row for row in rows if row['roi_ref'] in refs]
    tokens = set().union(*(_tokens(row) for row in touched))
    stamp = now()
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        doc = dict(workspace_selection=rows, isolation_goal=evidence['audit']['goal'])
        check_versions(db, doc)
        graph = source_use.Graph(db, rows)
        current = History(graph, rows, doc['isolation_goal'])
        if current.binding != evidence['audit'].get('use_binding'):
            raise DataError('INVALID_SPLIT', source_use.CHANGED, reason_code='test_eligibility_changed')
        if purpose == 'independent_test' and (not evidence['audit']['eligible'] or
                set(current).intersection(r['number'] for r in touched)):
            raise DataError('INVALID_SPLIT', '该测试组已使用或独立性未验证，请重新审阅并另留测试组。', reason_code='not_independent')
        for row in touched:
            if purpose in ('fit', 'study', 'profile', 'development_regression'):
                # A sealed group cannot be used for development in another session.
                if graph.group(row, doc['isolation_goal']) & graph.held:
                    raise DataError('INVALID_SPLIT', source_use.RESERVED, reason_code='sealed')
            if row.get('source_hash'):
                source_use.insert(db, graph.project, identifier, row, purpose, source_use.digest(row), _tokens(row))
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
