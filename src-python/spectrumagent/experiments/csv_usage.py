"""Metadata-only CSV scope checks shared by preview and both holdout consumers."""
import json
from pathlib import Path

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.csv_store.store import bounded, safe_path, sha, parse_data_document
from spectrumagent.data import DataError
from spectrumagent.data.validation import CSV_SCOPE_LIMIT as LIMIT
from . import source_use

CHANGED = '项目表发布依据、父表或冻结划分无法核实，请核对原项目表和快照。'
HELD = '该范围包含已留出的观测、重复数据或关联来源。请改用无交叉的冻结训练快照。'
USED = '留出范围与开发读取、预处理或推理前景试算使用的数据交叉或无法证明隔离，请另选未使用的数据。'
# A patch table carries support metadata for every row. Let a single table
# use more of the original aggregate budget (8 levels x 4 MiB).
MAX_SCOPE_BYTES = 32 * 1024**2
MAX_TABLE_BYTES = 16 * 1024**2
MAX_SCOPE_ROWS = 50000


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS csv_preprocess_use (
        project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        operation TEXT NOT NULL, scope_json TEXT NOT NULL, verified INTEGER NOT NULL,
        accessed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(project_id,operation))""")


def require(condition, reason=CHANGED, *, reason_code=None):
    if not condition:
        raise DataError('CSV_PREVIEW_SCOPE', reason, reason_code=reason_code)


def metadata(store, identifier, depth=0, *, pins=None, remaining=MAX_SCOPE_BYTES):
    """Never call Store.read/_parents here. Only immutable metadata is needed for admission."""
    require(depth < 8, LIMIT, reason_code='csv_scope_limit')
    record = store.record(identifier)
    require(record.get('storage_kind') == 'csv_v3', '历史 NPZ 没有可核验的 V3 行范围，仅支持原只读入口。')
    plan = store.plan(identifier)
    require(plan and plan['record'] == record and record['id'] == identifier)
    entry = plan['files']['metadata.json']
    size = entry['bytes']
    require(0 < size <= min(MAX_TABLE_BYTES, remaining)
            and 0 < record['n_samples'] <= MAX_SCOPE_ROWS, LIMIT, reason_code='csv_scope_limit')
    root = store.root()
    path = safe_path(root, record['metadata_relative'])
    if pins is not None:
        from .inputs import file_snapshot
        pins[path] = file_snapshot(path)
    raw = bounded(path, entry['bytes'])
    require(len(raw) == size and sha(raw) == entry['sha256'] == record['metadata_sha256'])
    doc = parse_data_document(raw)
    require(doc.schema_version == 3 and len(doc.rows.row_ids) == record['n_samples']
            and doc.identity.artifact_id == identifier
            and doc.identity.project_id == plan['project_id'] and doc.identity.snapshot_id == record['snapshot_id']
            and doc.identity.data_fingerprint == record['data_fingerprint']
            and doc.csv.sha256 == record['sha256'] == plan['files']['data.csv']['sha256'])
    require(len(doc.parents) <= 1, '多个父表尚不能证明逐行对应，无法隔离留出。')
    roots = {record['sha256']}
    # The raw hash survives re-import under a new table/row namespace.
    if original := plan['files'].get('original.csv'):
        roots.add(original['sha256'])
    for parent in doc.parents:
        require(parent.kind == 'data_model_v3', '旧载体或外部父表无法只读核实行对应，不能直接试算。')
        prior, ancestor, keys, _ = metadata(store, parent.artifact_id, depth+1, pins=pins, remaining=remaining-size)
        require(prior['metadata_sha256'] == parent.content_sha256 and prior['snapshot_id'] == parent.snapshot_id
                and prior['data_fingerprint'] == parent.data_fingerprint and ancestor.rows == doc.rows
                and ancestor.sources == doc.sources and ancestor.fitting.scope == 'none'
                and ancestor.processing.state == 'known')
        roots.update(keys)
    return record, doc, sorted(roots), plan


def partition(document, doc):
    """Recover old complete display lists only with the original partition digest."""
    sel = document['csv_selection']
    expected = sel.get('test_partition_sha256')
    if not expected:
        return None
    n = len(doc.rows.row_ids)
    if encoded := sel.get('test_mask_hex'):
        mask = np.unpackbits(np.frombuffer(bytes.fromhex(encoded), dtype=np.uint8))[:n].astype(bool)
    else:
        preview = document.get('split_preview') or {}
        kind = sel['group_kind']
        for role in ('train', 'test'):
            numbers = {item['number'] for item in preview.get(role+'_items', [])}
            if kind == 'row':
                mask = np.isin(np.arange(1, n+1), list(numbers))
            else:
                from .csv_training import _groups
                groups = [row['id'] for row in sel['groups'] if row['number'] in numbers]
                mask = np.isin(_groups(doc.rows, kind), groups)
            if role == 'train':
                mask = ~mask
            if sha(mask.tobytes()) == expected:
                break
    if len(mask) != n or sha(mask.tobytes()) != expected:
        return None
    return mask


def scope(meta, mask=None, *, side='all', split=None):
    record, doc, roots, _ = meta
    rows = doc.rows
    keys, images = set(), []
    # A row position is meaningful only within the very same immutable carrier.
    positions = range(len(rows.row_ids)) if mask is None else np.flatnonzero(mask)
    sources = set()
    multi = len(set(rows.source_ids)) > 1
    for i in positions:
        sid = rows.source_ids[i]
        sources.add(sid)
        if rows.sample_mapping_status == 'user_confirmed' and rows.sample_ids[i]:
            keys.add(('sample', rows.sample_ids[i].strip().casefold()))
        if multi or rows.grouping_basis == 'source' or doc.sources or not rows.row_ids[i].startswith(sid+':row:'):
            keys.add(('source', sid))
        if rows.batch_ids[i]:
            keys.add(('batch', rows.batch_ids[i].strip().casefold()))
    for src in doc.sources:
        if src.source_id in sources:
            binary = src.source_parts.get('source/data')
            require(binary, '导出光谱缺少原始影像摘要。')
            keys.add(('binary', binary))
            images.append(source_use.image(src.source_id, binary))
    return dict(table=record['id'], roots=roots, side=side, split=split, size=len(rows.row_ids),
                mask=np.packbits(mask).tobytes().hex() if mask is not None else None,
                keys=sorted(source_use.digest(key) for key in keys), images=images)


def overlaps(used, test):
    if used['table'] == test['table'] or set(used['roots']).intersection(test['roots']):
        if used['size'] != test['size']:
            return True
        if used['mask'] and test['mask']:
            if int(used['mask'], 16) & int(test['mask'], 16):
                return True
        elif not (used['side'] == 'train' and used['split'] and used['split'] == test['split']):
            return True
        elif used['table'] == test['table']:
            return False
    return bool(set(used['keys']).intersection(test['keys']))


def manifest(record, paths, *, pins=None):
    from .csv_training import _read_manifest
    doc = record['document']
    info = doc['csv_snapshot']['files']['train']
    path = Path(record['sources'][info['ref']]).resolve()
    require(path.name == 'train.npz' and path.parent.parent == (paths.exports/'csv-training').resolve()
            and path.with_name('manifest.json').stat().st_size <= 4*1024**2)
    if pins is not None:
        from .inputs import file_snapshot
        pins[path.with_name('manifest.json')] = file_snapshot(path.with_name('manifest.json'))
        for item in doc['csv_snapshot']['files'].values():
            pins[Path(record['sources'][item['ref']])] = item['snapshot']
    value = _read_manifest(doc, record['sources'], training_only=True)
    require(value['table_id'] == doc['csv_selection']['table_id'])
    return value, path


def test_scope(store, document, test_id=None):
    selection = document['csv_selection']
    meta = metadata(store, test_id or selection['table_id'])
    return scope(meta, None if test_id else partition(document, meta[1]), side='test',
                 split=None if test_id else selection.get('test_partition_sha256'))


def guard_managed(db, table, *, accessed=None, binding=None, store=None):
    """A full parent may be selected only before a hold. Only its exact train binding survives."""
    from .managed import reservations
    facts = list(reservations(db))
    own = None
    for key, evidence, held in facts:
        if held['table'] == table:
            if evidence and binding == key and accessed == evidence['scope']:
                own = held
                continue
            raise DataError('MANAGED_HOLDOUT', '该来源已有留出或留出证明不完整，请核对原划分，仅使用已授权训练侧。',
                            reason_code='managed_source_reserved')
    for _, _, held in facts:
        if held is own:
            continue
        if accessed is None and store is not None:
            accessed = scope(metadata(store, table))
        if accessed is None:
            # Old large unpartitioned bindings may have only a registered root hash.
            row = db.execute('''SELECT json_extract(document,'$.sha256') FROM spectral_table
                                WHERE project_id=? AND id=?''', (projects.current(db), table)).fetchone()
            require(row and row[0] not in held['roots'], HELD)
        else:
            require(not overlaps(accessed, held), HELD)
            if accessed['images'] and held['images']:
                graph = source_use.Graph(db, accessed['images'] + held['images'])
                protected = set().union(*(graph.group(r) for r in held['images']))
                require(not any(graph.group(r) & protected for r in accessed['images']), HELD)
    return own


def guard_parent(db, store, table):
    # Keep the old same-table and external CSV snapshot protections.
    if db.execute("""SELECT 1 FROM experiment_dialogue d JOIN agent_session s ON s.id=d.session_id
            WHERE s.project_id=? AND json_type(d.document_json,'$.test')='object'
            AND json_extract(d.document_json,'$.test_usage')='independent_test' AND
            (json_extract(d.document_json,'$.csv_selection.test_table_id')=? OR
             (json_extract(d.document_json,'$.csv_selection.table_id')=? AND
              json_extract(d.document_json,'$.csv_selection.test_partition_sha256') IS NOT NULL)) LIMIT 1""",
            (projects.current(db), table, table)).fetchone():
        raise DataError('MANAGED_HOLDOUT', '该来源已有独立留出，请沿用已绑定的训练侧。', reason_code='managed_source_reserved')
    guard_managed(db, table, store=store)


def record_development(db, accessed):
    # Commit before a consumer receives data, including interrupted or failed attempts.
    operation = 'development:' + source_use.digest(accessed)
    register(db, projects.current(db), operation, accessed, False)


def holds(db, store, *, draft_sessions=None):
    from .managed import reservations
    for _, _, held in reservations(db):
        yield held
    project = projects.current(db)
    rows = db.execute("""SELECT d.session_id,d.document_json,d.sources_json FROM experiment_dialogue d JOIN agent_session s
        ON d.session_id=s.id WHERE s.project_id=? AND json_type(d.document_json,'$.csv_selection')='object'
        AND json_extract(d.document_json,'$.test_usage')='independent_test'
        AND json_type(d.document_json,'$.test')='object'""", (project,))
    for sid, raw, refs in rows:
        if draft_sessions is not None and sid not in draft_sessions:
            continue
        doc = json.loads(raw)
        sel = doc['csv_selection']
        if 'binding' in doc.get('csv_snapshot', {}):
            # Managed facts are enumerated once, including overwritten or disabled drafts.
            continue
        test = sel.get('test_table_id')
        if not test and not sel.get('test_partition_sha256'):
            value, _ = manifest(dict(document=doc, sources=json.loads(refs)), store.paths)
            test = value.get('test_table_id')
            require(test)
        yield test_scope(store, doc, test)
    for raw, in db.execute("""SELECT json_extract(document_json,'$.parameters.frozen_split.value')
        FROM configuration_draft WHERE project_id=? AND json_extract(document_json,'$.provider_id')='csv.modeling'
        AND json_extract(document_json,'$.status')!='cancelled'
        AND json_extract(document_json,'$.parameters.frozen_split.verification') NOT IN ('stale','proposed')
        AND json_extract(document_json,'$.parameters.frozen_split.source')='deterministic'
        UNION SELECT json_extract(document_json,'$.intent.parameters.frozen_split')
        FROM business_operation_intent WHERE project_id=? AND
        json_type(document_json,'$.intent.parameters.frozen_split.test_row_ids')='array'""", (project, project)):
        yield native_scope(store, json.loads(raw))


def native_scope(store, plan):
    meta = metadata(store, plan['input']['table_id'])
    require(meta[0]['sha256'] == plan['input']['csv_sha256'])
    ids = set(plan['test_row_ids'])
    mask = np.asarray([rid in ids for rid in meta[1].rows.row_ids])
    require(int(mask.sum()) == len(ids) > 0)
    return scope(meta, mask, side='test', split=sha(mask.tobytes()))


def protect_images(db, store, images, graph):
    """A frozen holdout in a table exported from images also protects the raw sources."""
    claimed = set().union(*(graph.group(row) for row in images))
    for reserved in holds(db, store):
        for row in reserved['images']:
            require(not claimed.intersection(graph.group(row)), HELD)


def protect(db, store, accessed, *, draft_sessions=None):
    graph = source_use.Graph(db, accessed['images'], draft_sessions=draft_sessions) if accessed['images'] else None
    for reserved in holds(db, store, draft_sessions=draft_sessions):
        require(not overlaps(accessed, reserved), HELD)
        if graph:
            held = set().union(*(graph.group(r) for r in reserved['images']))
            require(not any(graph.group(r) & held for r in accessed['images']), HELD)
    if graph:
        for row in accessed['images']:
            graph.protect(row)
            require(not graph.group(row) & graph.conflicts)


def exposed(db, build):
    tests = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='image_source_use'").fetchone() and db.execute(
            "SELECT 1 FROM image_source_use WHERE project_id=? AND purpose IN ('preprocess_preview','inference_foreground_preview') LIMIT 1",
            (projects.current(db),)).fetchone():
        tests = build()
        if tests['images']:
            graph = source_use.Graph(db, tests['images'])
            if any(graph.group(row) & graph.tuned for row in tests['images']):
                return True
    for raw, in db.execute('SELECT scope_json FROM csv_preprocess_use WHERE project_id=?', (projects.current(db),)):
        if tests is None:
            tests = build()
        if overlaps(json.loads(raw), tests):
            return True
    return False


def check_native(store, plan):
    with connect_database(store.database) as db:
        require(not exposed(db, lambda: native_scope(store, plan)), USED)


def check_experiment(db, dialogue, record, *, independent=False):
    doc = record['document']
    if not doc.get('csv_selection') or not doc.get('test'):
        return
    if 'binding' in doc.get('csv_snapshot', {}):
        from .managed import reserved_scope
        held = reserved_scope(db, doc)
        if independent or doc.get('test_usage') == 'independent_test':
            require(not exposed(db, lambda: held), USED)
    elif independent or doc.get('test_usage') == 'independent_test':
        def build():
            value, _ = manifest(record, dialogue.service.paths)
            return test_scope(dialogue.data_profiles.csv_store, doc, value.get('test_table_id'))
        require(not exposed(db, build), USED)


def register(db, project, operation, accessed, finish):
    raw = json.dumps(accessed, sort_keys=True)
    if not finish:
        db.execute('INSERT OR IGNORE INTO csv_preprocess_use(project_id,operation,scope_json,verified) VALUES(?,?,?,0)',
                   (project, operation, raw))
        require(db.execute('SELECT 1 FROM csv_preprocess_use WHERE project_id=? AND operation=? AND scope_json=?',
                           (project, operation, raw)).fetchone())
    else:
        require(db.execute('UPDATE csv_preprocess_use SET verified=1 WHERE project_id=? AND operation=? AND scope_json=?',
                           (project, operation, raw)).rowcount == 1)
