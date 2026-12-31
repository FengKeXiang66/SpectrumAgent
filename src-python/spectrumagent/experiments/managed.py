"""Project-local sample inputs. Only the confirmed evaluator opens a frozen holdout."""
from collections import Counter
from hashlib import sha256
import json
from uuid import uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.sample_set import Identity, Receipt, SnapshotStore, verify_source
from spectrumagent.sample_set.samples import encoded, wavelengths

from .class_order import class_key
from .schema import ManagedInput


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS experiment_sample_binding(
        binding TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        owner TEXT NOT NULL REFERENCES agent_session(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, request_id TEXT, evidence TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, UNIQUE(owner,revision), UNIQUE(owner,request_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS experiment_sample_reservation(
        binding TEXT PRIMARY KEY REFERENCES experiment_sample_binding(binding) ON DELETE CASCADE,
        scope TEXT NOT NULL)""")


def marked(doc):
    return ('binding' in (doc.get('csv_snapshot') or {}) or 'binding' in (doc.get('train') or {}) or
            (doc.get('train') or {}).get('kind') == 'managed_v1')


def require(condition):
    if not condition:
        raise DataError('SAMPLE_BINDING_INVALID', '受管训练版本、划分或来源无法核实，请重新审阅当前项目草稿。')


def digest(value):
    return sha256(encoded(value)).hexdigest()


def observed(samples, approved=None):
    """Observed codes only. An independently frozen vocabulary may additionally require full coverage."""
    m = samples.metadata
    require(m.identity.role != 'test')
    if samples.y is None or samples.y_missing.any():
        raise DataError('SAMPLE_TARGET_INVALID', '需要逐行完整目标，不能补零或删除缺失行。')
    counts = Counter(map(str, samples.y.tolist())) if m.targets.kind == 'classification' else {}
    if approved is not None:
        require(set(counts) == set(approved) and all(m.targets.classes[k] == approved[k] for k in counts))
    conversion = m.conversion
    return dict(counts=dict(counts), codes=sorted(counts, key=class_key),
                error_bound=conversion.request.max_absolute_error if conversion else None,
                measured_max=conversion.measured_max if conversion and m.parent is None else None)


def exact(values):
    if not np.isfinite(values).all() or (values.dtype.kind in 'iu' and
            any(int(float(value)) != int(value) for value in values.flat)):
        raise DataError('SAMPLE_PRECISION', '数值非有限或不能无损转换到计算精度。')
    return values.astype(np.float64, copy=False)


def check_values(m, saved=None):
    if (m.fitting.scope != 'none' or m.processing.state != 'known' or m.processing.steps or
            m.processing.b01 or m.values.stage == 'preprocessed' or
            m.values.quantity == 'transformed' or m.values.scale not in ((1/saved['review']['divisor'],) if saved else (None, 1))
            or m.values.offset not in (None, 0)):
        raise DataError('SAMPLE_STAGE_INVALID', '请核对物理量和缩放，使用无需重复变换且未经拟合的已知输入。')


def projection(samples, approved=None, saved=None):
    m = samples.metadata
    if samples.wavelengths_nm is None or len(samples.wavelengths_nm) < 2:
        raise DataError('CSV_WAVELENGTH_REQUIRED', '需要已声明物理单位的递增波长轴。')
    check_values(m, saved)
    facts = observed(samples, approved)
    codes = facts['codes']
    classes = {i: m.targets.classes[key] for i, key in enumerate(codes, 1)}
    if m.targets.kind == 'classification':
        if len(set(classes.values())) != len(classes) or len(classes) < 2:
            raise DataError('INSUFFICIENT_CLASSES', '训练侧需要至少两个名称互异的实见类别。')
        mapping = {code: i for i, code in enumerate(codes, 1)}
        y = np.asarray([mapping[str(v)] for v in samples.y.tolist()], dtype=np.int64)
    else:
        y = exact(samples.y)
    X = exact(samples.X)
    if saved:
        X = X / saved['review']['divisor']
        require(np.isfinite(X).all())
    return X, y, classes, facts


def groups_for(samples):
    """Connected components of known identities and declared anti-leakage constraints."""
    from .csv_training import _group_kind, _groups
    m = samples.metadata
    rows = m.rows
    kind = _group_kind(rows)
    base = _groups(rows, kind)
    constraints = []
    if base is not None:
        constraints.append(base)
    if any(rows.sample_ids):
        constraints.append(rows.sample_ids)
    if rows.grouping_basis != 'unknown':
        constraints.append(rows.group_ids)
    if m.fold_groups:
        constraints.append(m.fold_groups.group_ids)
    if not constraints:
        return kind, None
    parent = list(range(len(samples.X)))

    def root(i):
        while i != parent[i]:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for values in constraints:
        seen = {}
        for i, value in enumerate(values):
            if value is not None:
                a, b = root(i), root(seen.setdefault(value, i))
                parent[max(a, b)] = min(a, b)
    return ('external' if m.fold_groups or kind == 'row' else kind), [str(root(i)) for i in range(len(parent))]


def origins(samples, groups):
    m = samples.metadata
    rows, geo = m.rows, m.geometry
    return [dict(row_id=rid, source=rows.source_ids[i], sample_id=rows.sample_ids[i],
                 batch=rows.batch_ids[i], region_id=rows.region_ids[i],
                 row=geo.spatial.rows[i], col=geo.spatial.cols[i],
                 declared_group=rows.group_ids[i], group_scope=rows.grouping_scope_id,
                 group_id=groups[i] if groups else None, support=geo.support[i].model_dump() if geo.support[i] else None,
                 external_group=m.fold_groups.group_ids[i] if m.fold_groups else None,
                 external_scope=m.fold_groups.scope_id if m.fold_groups else None)
            for i, rid in enumerate(rows.row_ids)]


def prepare(paths, parent, document, *, indices=None, approved=None, scope=None, saved=None):
    """Authorized preparation only. Keep the parent and the independent check outside all consumers."""
    from .csv_training import spectrum
    identity = parent.metadata.identity
    require(parent._from_input and identity.role != 'test')
    version = str(uuid4())
    selected = np.arange(len(parent.X)) if indices is None else indices
    train = parent.take(selected, Identity(project_id=identity.project_id, asset_id=identity.asset_id,
                        snapshot_id=version, role='train', split_id=identity.split_id or version))
    m = train.metadata
    _, y, classes, facts = projection(train, approved, saved)
    kind, groups = groups_for(train)
    document.update(classes=[dict(label=k, name=v) for k, v in classes.items()], target_unit=m.targets.unit)
    if 'csv_selection' in document:
        selection = document['csv_selection']
        selection.update(table_name='项目训练表', class_counts=dict(Counter(classes.get(i, '观测') for i in y.tolist())),
                         split_counts={'train': len(y)}, total_rows=len(y), group_kind=kind,
                         split_group_counts={'train':len(set(groups))} if groups else {})
        selection['groups'] = [dict(number=g['number'], name=f"分组 {g['number']}",
                                    counts={m.targets.classes.get(k, k):v for k,v in g['counts'].items()})
                               for g in selection['groups']] if indices is None else []
        if saved:
            selection['groups'] = []
            document['notes'] = ('实物成员经本机确认，分折同时保留所有防重组。' if saved['mode'] in ('MAPPED','IMAGE')
                                 else '实物确认不完整或一图多物，仅作观测评价。')
        selection['split_method'] = 'train_only'
        if indices is not None:
            selection['split_counts']['test'] = len(parent.X)-len(selected)
            selection.pop('test_mask_hex', None)
            selection['split_method'] = 'same_table'
            document['test'] = dict(kind='reserved')
            document.pop('split_preview', None)
    axis = train.wavelengths_nm.tolist()
    document.update(axis=dict(kind='saved_native', wavelengths=axis, declared_unit='nm'), wavelengths_nm=axis)
    spec = dict(kind='managed_v1', csv_group_kind=kind, input_stage=m.input_stage,
                neighborhood=getattr(m.geometry.extraction, 'window', 1), evaluation_unit='spectrum',
                spectrum=spectrum(m), target_unit=m.targets.unit)
    if saved and saved['mode'] in ('IMAGE', 'MAPPED'):
        spec['roster'] = dict(mode=saved['mode'], identities={member['ref']:digest(member['object_id'])
                               if saved['mode'] == 'MAPPED' else member['ref'] for member in saved['members']})
    ManagedInput.model_validate(dict(spec, binding='0'*64, revision=1))
    store = SnapshotStore(paths)
    holdout = None
    if indices is not None:
        # Use the complement of the actual selected positions, including any
        # filtering performed by the locally reviewed image extraction.
        remaining = np.setdiff1d(np.arange(len(parent.X)), selected)
        test = parent.take(remaining, Identity(project_id=identity.project_id, asset_id=identity.asset_id,
                          snapshot_id=str(uuid4()), role='test', split_id=version))
        holdout = store.publish(test).model_dump()
    if 'unknown' in (m.values.quantity, m.values.stage):
        document['notes'] = (document.get('notes', '') + ' 光谱物理量或数值阶段未声明，按表内数值探索性建模，不推定为反射率。').strip()
        if holdout or (scope and scope.get('reserved')):
            document['test_usage'] = 'development_regression'
    receipt = store.publish(train)
    verify_source(store.read(receipt), parent)
    return dict(receipt=receipt.model_dump(), holdout=holdout, spec=spec, facts=facts, approved=approved,
                parent=parent.fingerprint, scope=scope, saved=saved,
                source=m.origin.model_dump(include={'identity','metadata_sha256','csv_sha256','evidence_sha256'})
                if m.origin else None)


def fixed(document):
    selection = dict(document.get('csv_selection') or {})
    selection.pop('axis_operations', None)
    return digest([selection, document.get('test'), document['classes'], document.get('target_unit'),
                   document.get('task_type', 'classification')])


def active_owner(db, owner):
    projects.require(db, 'session', owner)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_session_archive'").fetchone():
        require(not db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (owner,)).fetchone())


def check_request(db, owner, request_id):
    active_owner(db, owner)
    if request_id and db.execute('SELECT 1 FROM experiment_sample_binding WHERE owner=? AND request_id=?',
                                 (owner, request_id)).fetchone():
        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '请求已登记，未重复修改方案。')


def register(db, owner, revision, request_id, document, pending):
    from .sources import csv_snapshot
    project = projects.current(db)
    projects.require(db, 'session', owner)
    receipt = Receipt.model_validate(pending['receipt'])
    require(receipt.identity.project_id == project and receipt.identity.role == 'train')
    verify_version(db, project, receipt, pending['source'])
    scopes = pending['scope'] or {}
    reserved = scopes.get('reserved')
    evidence = dict(pending, owner=owner, revision=revision, fixed=fixed(document), purpose='development',
                    scope=scopes.get('train'), reserved_digest=digest(reserved) if reserved else None)
    binding = digest(evidence)
    # The same user turn may create a draft and then apply one split through separate registered tools.
    if request_id and pending.get('operation') == 'split':
        request_id = 'split:' + request_id
    check_request(db, owner, request_id)
    db.execute("""INSERT INTO experiment_sample_binding(binding,project_id,owner,revision,request_id,evidence)
                  VALUES(?,?,?,?,?,?)""", (binding, project, owner, revision, request_id, encoded(evidence).decode()))
    if reserved:
        db.execute('INSERT INTO experiment_sample_reservation VALUES (?,?)', (binding, encoded(reserved).decode()))
    document.update(train=dict(pending['spec'], binding=binding), csv_snapshot=dict(binding=binding))
    if origin := pending['source']:
        manifest = dict(table_id=origin['identity']['artifact_id'], data_csv_sha256=origin['csv_sha256'],
                        metadata_sha256=origin['metadata_sha256'])
        files = {'train':dict(sha256=receipt.npz_sha256)}
        if external := pending.get('external'):
            table = external['identity']['artifact_id']
            verify_version(db, project, receipt, external, table=table)
            manifest['test_source'] = dict(table_id=table, data_csv_sha256=external['csv_sha256'],
                                           metadata_sha256=external['metadata_sha256'])
            files['test'] = dict(sha256=external['csv_sha256'])
        if pending.get('holdout'):
            files['test'] = dict(sha256=pending['holdout']['npz_sha256'])
        csv_snapshot(db, binding, manifest, files, document['csv_selection'])


def registered(db, binding, revision=None):
    project = projects.current(db)
    row = db.execute("""SELECT b.owner,b.revision,b.evidence,d.revision,d.document_json FROM experiment_sample_binding b
        JOIN experiment_dialogue d ON d.session_id=b.owner
        WHERE b.binding=? AND b.project_id=? AND b.enabled=1 AND d.active=1""", (binding, project)).fetchone()
    require(row)
    owner, created, raw, current, document = row
    active_owner(db, owner)
    evidence, doc = json.loads(raw), json.loads(document)
    require(digest(evidence) == binding and evidence['owner'] == owner and evidence['revision'] == created
            and current >= created and (revision is None or revision == current)
            and evidence['purpose'] == 'development' and evidence['fixed'] == fixed(doc)
            and doc['train'] == dict(evidence['spec'], binding=binding) and doc['csv_snapshot'] == dict(binding=binding))
    receipt = Receipt.model_validate(evidence['receipt'])
    require(receipt.identity.role == 'train' and receipt.identity.project_id == project)
    verify_version(db, project, receipt, evidence['source'])
    if evidence['source']:
        from .csv_usage import guard_managed
        require(doc['csv_selection']['table_id'] == receipt.identity.asset_id)
        held = guard_managed(db, receipt.identity.asset_id, accessed=evidence['scope'], binding=binding)
        if evidence.get('external'):
            held = reserved_scope(db, doc)
        require(bool(held) == bool(evidence['reserved_digest']))
        if held:
            require(doc['csv_selection']['test_partition_sha256'] == held['split'])
    return evidence, receipt, doc


def verify_version(db, project, receipt, origin, *, table=None):
    if origin:
        table = table or receipt.identity.asset_id
        require(origin['identity']['project_id'] == project
                and origin['identity']['artifact_id'] == table)
        # Only the local registration version. Never reopen the parent CSV, annotations or a test manifest.
        row = db.execute("""SELECT json_extract(document,'$.snapshot_id'),json_extract(document,'$.metadata_sha256'),
            json_extract(document,'$.evidence_sha256'),json_extract(document,'$.sha256'),json_extract(document,'$.data_fingerprint')
            FROM spectral_table WHERE project_id=? AND id=? AND json_valid(document)""", (project, table)).fetchone()
        require(row and tuple(row) == (origin['identity']['snapshot_id'], origin['metadata_sha256'],
                                        origin['evidence_sha256'], origin['csv_sha256'],
                                        origin['identity']['data_fingerprint']))


def _check_reservation(db, project, binding, row, proof, table):
    owner, revision, raw, scope = row
    evidence = json.loads(raw)
    require(digest(evidence) == binding and evidence['owner'] == owner
            and evidence['revision'] == revision and revision > 0 and evidence['purpose'] == 'development')
    projects.require(db, 'session', owner)  # Archived sessions still own their evidence.
    receipt = Receipt.model_validate(evidence['receipt'])
    identity = receipt.identity
    require(identity.role == 'train' and identity.project_id == project and identity.asset_id == table
            and identity.split_id == identity.snapshot_id and proof.coverage == 'complete'
            and proof.evidence['sha256'] == receipt.npz_sha256)
    origin = evidence['source']
    verify_version(db, project, receipt, origin)
    held, train = json.loads(scope), evidence['scope']
    if external := evidence.get('external'):
        from .csv_usage import overlaps
        require(proof.evidence['split_method'] == 'external_table' and not evidence.get('holdout')
                and digest(held) == evidence['reserved_digest'] and held['side'] == 'test' and train['side'] == 'train'
                and train['table'] == table != held['table'] and not train['mask'] and not held['mask']
                and external['csv_sha256'] in held['roots'] and origin['csv_sha256'] in train['roots']
                and not overlaps(train, held))
        verify_version(db, project, receipt, external, table=held['table'])
        return evidence, held
    require(proof.evidence['split_method'] == 'same_table')
    require(digest(held) == evidence['reserved_digest'] and held['side'] == 'test' and train['side'] == 'train'
            and held['table'] == train['table'] == table and held['roots'] == train['roots']
            and origin['csv_sha256'] in held['roots'] and held['size'] == train['size']
            and held['split'] == train['split'])
    n = held['size']
    require(0 < n <= 50000)
    mask = np.unpackbits(np.frombuffer(bytes.fromhex(held['mask']), dtype=np.uint8))[:n].astype(bool)
    require(len(mask) == n and mask.any() and not mask.all()
            and np.packbits(mask).tobytes().hex() == held['mask']
            and np.packbits(~mask).tobytes().hex() == train['mask']
            and sha256(mask.tobytes()).hexdigest() == held['split'])
    return evidence, held


def reservations(db):
    """The immutable snapshot edge survives the session/binding FK cascade.
    Read both directions so a missing scope, binding or edge cannot silently unreserve a table.
    No current draft, execution permission or filesystem access is needed.
    """
    from spectrumagent.provenance import Sources, ref
    project = projects.current(db)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_sample_binding'").fetchone():
        return
    rows = {key: row for key, *row in db.execute("""
        SELECT b.binding,b.owner,b.revision,b.evidence,r.scope FROM experiment_sample_binding b
        LEFT JOIN experiment_sample_reservation r ON r.binding=b.binding
        WHERE b.project_id=? AND (r.binding IS NOT NULL OR CASE WHEN json_valid(b.evidence)
            THEN json_extract(b.evidence,'$.reserved_digest') IS NOT NULL
              OR json_extract(b.evidence,'$.scope.split') IS NOT NULL ELSE 1 END)""", (project,))}
    book = Sources(db)
    if book.ready:
        for key, in db.execute("""SELECT object_id FROM source_identity WHERE project_id=?
                AND kind='csv_snapshot' AND version='train' AND length(object_id)=64
                AND CASE WHEN json_valid(evidence) THEN json_extract(evidence,'$.split_method') IN ('same_table','external_table')
                         ELSE 1 END""", (project,)):
            rows.setdefault(key, None)
    for binding, row in rows.items():
        snapshot = ref('csv_snapshot', binding, 'train')
        tables = set()
        if row:
            for raw, path in ((row[2], '$.receipt.identity.asset_id'), (row[2], '$.source.identity.artifact_id'),
                              (row[2], '$.external.identity.artifact_id'), (row[3], '$.table')):
                value, = db.execute('SELECT CASE WHEN json_valid(?) THEN json_extract(?,?) END',
                                    (raw, raw, path)).fetchone()
                if value:
                    tables.add(value)
        try:
            proof = book.identity(snapshot)
            page = book.upstream(snapshot)
            edges = page.items
            tables.update(u.source.object_id for u in edges if u.role == 'source_table' and u.source.kind == 'csv_table')
            external = proof.evidence.get('split_method') == 'external_table'
            if external:
                target = ref('csv_snapshot', binding, 'test')
                links = book.upstream(target)
                tables.update(u.source.object_id for u in links.items if u.source.kind == 'csv_table')
            require(row and page.coverage == 'complete' and len(tables) == 1 + int(external) and len(edges) == 1)
            table = edges[0].source.object_id
            require(edges[0].role == 'source_table' and edges[0].source == ref('csv_table', table))
            evidence, held = _check_reservation(db, project, binding, row, proof, table)
            if external:
                require(links.coverage == 'complete' and len(links.items) == 1
                        and links.items[0].role == 'source_table' and links.items[0].source == ref('csv_table', held['table'])
                        and book.identity(target).evidence['sha256'] == evidence['external']['csv_sha256'])
            origin = evidence['source']
            source = book.identity(edges[0].source).evidence
            require(source['snapshot_id'] == origin['identity']['snapshot_id']
                    and source['sha256'] == origin['csv_sha256']
                    and source['metadata_sha256'] == origin['metadata_sha256']
                    and source['evidence_sha256'] == origin['evidence_sha256'])
        except (DataError, ValueError, TypeError, KeyError, AttributeError, IndexError):
            # Never infer a safe subset from broken evidence. Quarantine known sources only.
            for table in tables:
                roots = [v for v, in db.execute("""SELECT json_extract(document,'$.sha256')
                         FROM spectral_table WHERE project_id=? AND id=? AND json_valid(document)""", (project, table))]
                original = book.identity(ref('csv_table', table)).evidence.get('sha256')
                if original and original not in roots:
                    roots.append(original)
                yield binding, None, dict(table=table, roots=roots, size=0, side='test', mask=None,
                                          split=None, keys=[], images=[], invalid=True)
        else:
            yield binding, evidence, held


def reserved_scope(db, doc):
    binding = doc['csv_snapshot']['binding']
    for key, evidence, held in reservations(db):
        if binding == key:
            require(evidence and evidence['fixed'] == fixed(doc) and doc['train']['binding'] == binding
                    and doc['csv_selection']['test_partition_sha256'] == held['split'])
            return held
    require(False)


def save_memory(dialogue, owner, parent, *, approved=None, verify=None, request_id=None):
    """Local-only registration of an already authorized in-memory input."""
    from .csv_training import _save
    require(parent.metadata.memory_source and not parent.metadata.origin)
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        check_request(db, owner, request_id)
    previous = dialogue._read(owner)
    task = parent.metadata.targets.kind
    document = dict(name='本机训练表', task_type=task, preprocessing=[], test_usage='none',
                    model=dict(kind='plsr' if task == 'regression' else 'plsda', n_components=1, scale=False, max_iter=1000))
    pending = prepare(dialogue.service.paths, parent, document, approved=approved)
    _save(dialogue, owner, previous, document, {}, verify=verify, request_id=request_id, pending=pending)


def spec_for(doc, revision):
    return ManagedInput.model_validate(dict(doc['train'], revision=revision,
        operations=(doc.get('csv_selection') or {}).get('axis_operations', [])))


def _training_binding(paths, record):
    document = record['document']
    spec = spec_for(document, record['revision'])
    with connect_database(paths.database) as db:
        evidence, receipt, current = registered(db, spec.binding, spec.revision)
        require(current == document and record.get('managed_owner') == evidence['owner'])
    require(document['axis'] == dict(kind='saved_native', wavelengths=document['wavelengths_nm'], declared_unit='nm'))
    return spec, receipt, evidence


def training_axis(paths, record, *, restore=None):
    """Read the bound training axis only. Never open the reserved test set for editing."""
    from .csv_training import _axis_replay
    _, receipt, evidence = _training_binding(paths, record)
    store = SnapshotStore(paths)
    document = record['document']
    if restore is not None:
        require(fixed(restore) == evidence['fixed'] and restore['train'] == document['train']
                and restore['csv_snapshot'] == document['csv_snapshot'])
        document = restore
    try:
        if restore is not None:
            store.verify_bytes(receipt)
        native = wavelengths(store.inspect(receipt).axis)
    except DataError as error:
        raise DataError('CSV_SNAPSHOT_CHANGED', '训练快照核验失败，请核对项目表和快照。') from error
    expected = document['wavelengths_nm']
    require(native is not None and document['axis'] == dict(kind='saved_native', wavelengths=expected, declared_unit='nm'))
    rules = (document.get('csv_selection') or {}).get('axis_operations', [])
    if rules:
        _axis_replay(native, expected, rules)
    else:
        require(np.array_equal(native, expected))
    return native


def configuration(paths, record, training_only):
    try:
        document = record['document']
        spec, receipt, evidence = _training_binding(paths, record)
        SnapshotStore(paths).verify_bytes(receipt)
        if document.get('test') and not training_only:
            if not (evidence.get('holdout') or evidence.get('external')):
                raise DataError('MANAGED_HOLDOUT', '旧划分缺少已冻结的测试快照，仅可在训练侧开发，不能直接外测。',
                                reason_code='managed_test_snapshot_missing')
            require(evidence['reserved_digest'] and document['test'] == {'kind':'reserved'})
        return spec.model_dump()
    except DataError:
        raise
    except Exception:
        require(False)


def test_receipt(evidence, train):
    test = Receipt.model_validate(evidence['holdout'])
    require(evidence['reserved_digest'] and test.identity.role == 'test'
            and test.identity.project_id == train.identity.project_id
            and test.identity.split_id == train.identity.split_id
            and test.identity.snapshot_id != train.identity.snapshot_id)
    return test


def reviewed_axis(doc, target, excluded):
    from .schema import retained_bands
    axis = np.asarray(doc['wavelengths_nm'])
    keep = retained_bands(axis, excluded)
    require(list(excluded) == (doc.get('excluded_ranges_nm') or []) and np.array_equal(axis[keep], target))
    return axis, keep


def evaluate_input(paths, config, claim, identifier):
    """Training access still requires the running experiment claim."""
    return _evaluate_reserved(paths, config, claim, identifier, exploration=None)


def evaluate_exploration(paths, config, frozen, identifier):
    """Local-only evaluation after exploration, bound to the original active draft."""
    return _evaluate_reserved(paths, config, None, identifier, exploration=frozen)


def _evaluate_reserved(paths, config, claim, identifier, *, exploration):
    from . import csv_usage
    from .inputs import Samples
    from .csv_training import _axis_replay, _replay_spectra
    spec = config.train
    with connect_database(paths.database) as db:
        db.execute('BEGIN IMMEDIATE')
        evidence, train, doc = registered(db, spec.binding, spec.revision)
        require(spec_for(doc, spec.revision) == spec and doc.get('test') == {'kind':'reserved'}
                and config.test_usage == doc['test_usage'])
        if exploration is None:
            require(claim and claim[:2] == (evidence['owner'], spec.revision)
                    and db.execute("SELECT 1 FROM experiment_dialogue WHERE session_id=? AND run_status='running'",
                                   (claim[0],)).fetchone())
        else:
            require(exploration['managed_owner'] == evidence['owner'] and exploration['document'] == doc
                    and exploration['revision'] == spec.revision and exploration['active']
                    and db.execute("SELECT 1 FROM experiment_dialogue WHERE session_id=? AND run_status<>'running'",
                                   (evidence['owner'],)).fetchone())
        held = reserved_scope(db, doc)
        csv_usage.check_experiment(db, None, dict(document=doc))
        external = evidence.get('external')
        if not external:
            receipt = test_receipt(evidence, train)
        csv_usage.register(db, projects.current(db), 'evaluation:' + identifier, held, False)
    if external:
        from spectrumagent.csv_store.store import CsvStore, safe_path
        from spectrumagent.sample_set import from_v3
        store = CsvStore(paths)
        test = from_v3(store, held['table'], identity=Identity(project_id=train.identity.project_id,
                       asset_id=held['table'], snapshot_id=external['identity']['snapshot_id']))
        require(test.metadata.origin.model_dump(include=set(external)) == external)
        path = safe_path(store.root(), store.record(held['table'])['data_relative'])
        source = dict(path=str(path), size=path.stat().st_size, sha256=external['csv_sha256'])
    else:
        store = SnapshotStore(paths)
        test = store.read(receipt)
        require(test.metadata.parent.fingerprint == evidence['parent'])
        path = store._folder(receipt.identity) / 'samples.npz'
        source = dict(path=str(path), size=path.stat().st_size, sha256=receipt.npz_sha256,
                      fingerprint=receipt.fingerprint, manifest_sha256=receipt.manifest_sha256)
    m = test.metadata
    saved = evidence.get('saved')
    require(test.y is not None and not test.y_missing.any() and m.targets.unit == spec.target_unit)
    check_values(m, saved)
    X = exact(test.X)
    if saved:
        X = X / saved['review']['divisor']
    axis, keep = reviewed_axis(doc, config.wavelengths_nm, config.excluded_ranges_nm)
    X = _replay_spectra(X, _axis_replay(test.wavelengths_nm, axis, spec.operations))
    if not keep.all():
        X = X[:, keep]
    require(np.isfinite(X).all() and m.targets.kind == config.task_type)
    if config.classes:
        ids = {name: code for code, name in config.classes.items()}
        try:
            y = np.asarray([ids[m.targets.classes[str(label)]] for label in test.y], dtype=np.int64)
        except KeyError:
            raise DataError('CSV_TEST_CLASSES', '留出侧存在训练未覆盖的类别，无法按原类别映射评价。') from None
    else:
        y = exact(test.y)
    with connect_database(paths.database) as db:
        registered(db, spec.binding, spec.revision)
        csv_usage.register(db, projects.current(db), 'evaluation:' + identifier, held, True)
    return Samples(X, y, origins(test, groups_for(test)[1]), {str(path):source}, 'spectrum', target_unit=m.targets.unit)


def resolve(paths, spec, target, classes, *, claim=None, excluded_ranges_nm=()):
    """Resolve against live business ownership both before and after the checked read."""
    require(not spec.holdout)
    from .inputs import Samples
    from .csv_training import _axis_replay, _replay_spectra
    try:
        with connect_database(paths.database) as db:
            db.execute('BEGIN IMMEDIATE')
            evidence, receipt, doc = registered(db, spec.binding, spec.revision)
            require(spec == spec_for(doc, spec.revision))
            axis, keep = reviewed_axis(doc, target, excluded_ranges_nm)
            if claim is not None:
                require(claim[:2] == (evidence['owner'], spec.revision)
                        and bool(doc.get('test')) == bool(evidence.get('holdout') or evidence.get('external'))
                        and bool(doc.get('test')) == (doc.get('test_usage') != 'none'))
            if evidence['source']:
                from .csv_usage import record_development
                record_development(db, evidence['scope'] or dict(table=receipt.identity.asset_id,
                    roots=[evidence['source']['csv_sha256']], side='all', split=None, mask=None,
                    size=0, keys=[], images=[]))
        store = SnapshotStore(paths)
        samples = store.read(receipt)
        m = samples.metadata
        require(m.parent.fingerprint == evidence['parent'])
        saved = evidence.get('saved')
        if saved:
            require(len(saved['positions']) == len(samples.X) and m.origin.evidence_sha256 == saved['review']['evidence_sha256'])
            positions = saved['positions']
            scope = evidence['scope']
            require(positions == sorted(set(positions)) and 0 <= positions[0] <= positions[-1] < scope['size'])
            require(m.parent.indices == sorted(set(m.parent.indices)))
            if scope['mask']:
                allowed = np.unpackbits(np.frombuffer(bytes.fromhex(scope['mask']), dtype=np.uint8))
                require(allowed[positions].all())
            members = {mem['cube_id']:mem for mem in saved['members']}
            for i,sid in enumerate(m.rows.source_ids):
                require(members[sid]['object_id'] == m.rows.sample_ids[i]
                        and members[sid]['component'] == m.fold_groups.group_ids[i])
        elif evidence['source'] and (scope := evidence['scope']):
            require(m.parent.row_count == scope['size'])
            if scope['mask']:
                bits = np.unpackbits(np.frombuffer(bytes.fromhex(scope['mask']), dtype=np.uint8))
                require(m.parent.indices == np.flatnonzero(bits[:scope['size']]).tolist())
        X, y, names, facts = projection(samples, evidence['approved'], saved)
        require(names == classes and facts == evidence['facts'])
        kind, groups = groups_for(samples)
        require(kind == spec.csv_group_kind)
        if not spec.operations:
            require(np.array_equal(samples.wavelengths_nm, axis))
        else:
            X = _replay_spectra(X, _axis_replay(samples.wavelengths_nm, axis, spec.operations))
        if not keep.all():
            X = X[:, keep]
        path = store._folder(receipt.identity) / 'samples.npz'
        source = dict(path=str(path), size=path.stat().st_size, sha256=receipt.npz_sha256,
                      fingerprint=receipt.fingerprint, manifest_sha256=receipt.manifest_sha256,
                      storage_dtype=m.matrix.storage_dtype, precision=m.matrix.precision, upstream_lossy=m.upstream_lossy)
        with connect_database(paths.database) as db:
            registered(db, spec.binding, spec.revision)
        records = origins(samples, groups)
        if saved:
            refs = {member['cube_id']:member['ref'] for member in saved['members']}
            for row in records:
                row['source'] = refs[row['source']]
                if spec.roster:
                    row['sample_id'] = spec.roster.identities[row['source']]
        return Samples(X, y, records, {str(path):source}, 'spectrum',
                       training_facts=facts, target_unit=m.targets.unit)
    except DataError:
        raise
    except Exception:
        require(False)


def guard_images(paths, *files, cube=None):
    """Deny registered reserved images before a header read, digest or image mapping."""
    if paths is None:
        return
    from pathlib import Path
    wanted = {Path(p).resolve() for p in files if p}
    with connect_database(paths.database) as db:
        held = [scope for _,_,scope in reservations(db)]
        if not held:
            return
        from . import source_use
        images = [image for scope in held for image in scope['images']]
        if any(s.get('invalid') for s in held):
            require(False)
        if not images:
            return
        graph = source_use.Graph(db, images)
        blocked = set().union(*(graph.group(row) for row in images))
        denied = set()
        for sid, raw in db.execute('SELECT id,payload FROM dataset_registry WHERE project_id=?',
                                   (projects.current(db),)):
            if 'cube:'+sid in blocked or cube == sid:
                record = json.loads(raw)
                endpoints = {Path(record[key]).resolve() for key in ('header_path','data_path')}
                if cube == sid:
                    wanted.update(endpoints)
                if 'cube:'+sid in blocked:
                    denied.update(endpoints)
        if wanted & denied or (cube and 'cube:'+cube in blocked):
            raise DataError('MANAGED_HOLDOUT', '该影像已留出，不能作为开发或推理输入。', reason_code='managed_source_reserved')
