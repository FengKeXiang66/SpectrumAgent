"""Metadata-only CSV scope checks shared by preview and both holdout consumers."""
import json
from pathlib import Path

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.csv_store.store import bounded, safe_path, sha, parse_data_document
from spectrumagent.data import DataError
from . import source_use

CHANGED = '项目表发布依据、父表或冻结划分无法核实，请核对原项目表和快照。'
HELD = '该范围包含已留出的观测、重复数据或关联来源。请改用无交叉的冻结训练快照。'
USED = '留出范围与预处理或推理前景试算使用的数据交叉或无法证明隔离，请另选未使用的数据。'
LIMIT = '表格或来源证据超过有界试算预算，请使用较小的独立开发表。'


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS csv_preprocess_use (
        project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        operation TEXT NOT NULL, scope_json TEXT NOT NULL, verified INTEGER NOT NULL,
        accessed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(project_id,operation))""")


def require(condition, reason=CHANGED):
    if not condition:
        raise DataError('CSV_PREVIEW_SCOPE', reason)


def metadata(store, identifier, depth=0, *, pins=None):
    """Never call Store.read/_parents here. Only immutable metadata is needed for admission."""
    require(depth < 8, LIMIT)
    record = store.record(identifier)
    require(record.get('storage_kind') == 'csv_v3', '历史 NPZ 没有可核验的 V3 行范围，仅支持原只读入口。')
    plan = store.plan(identifier)
    require(plan and plan['record'] == record and record['id'] == identifier)
    entry = plan['files']['metadata.json']
    require(entry['bytes'] <= 4*1024**2 and record['n_samples'] <= 50000, LIMIT)
    root = store.root()
    path = safe_path(root, record['metadata_relative'])
    if pins is not None:
        from .inputs import file_snapshot
        pins[path] = file_snapshot(path)
    raw = bounded(path, entry['bytes'])
    require(sha(raw) == entry['sha256'] == record['metadata_sha256'])
    doc = parse_data_document(raw)
    require(doc.schema_version == 3 and doc.identity.artifact_id == identifier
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
        prior, ancestor, keys, _ = metadata(store, parent.artifact_id, depth+1, pins=pins)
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
    if set(used['roots']).intersection(test['roots']):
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


def holds(db, store):
    project = projects.current(db)
    rows = db.execute("""SELECT d.document_json,d.sources_json FROM experiment_dialogue d JOIN agent_session s
        ON d.session_id=s.id WHERE s.project_id=? AND json_type(d.document_json,'$.csv_selection')='object'
        AND json_extract(d.document_json,'$.test_usage')='independent_test'
        AND json_type(d.document_json,'$.test')='object'""", (project,))
    for raw, refs in rows:
        doc = json.loads(raw)
        sel = doc['csv_selection']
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


def protect(db, store, accessed):
    graph = source_use.Graph(db, accessed['images']) if accessed['images'] else None
    for reserved in holds(db, store):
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
    if doc.get('csv_selection') and doc.get('test') and (independent or doc.get('test_usage') == 'independent_test'):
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
