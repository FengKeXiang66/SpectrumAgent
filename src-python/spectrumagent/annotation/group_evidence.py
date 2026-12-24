"""Versioned L3 evidence. Connectivity protects data, coverage must be proved per source."""
from collections import defaultdict
from contextlib import nullcontext
from hashlib import sha256
import json

from spectrumagent.experiments import source_use as use, workspace_evidence
from spectrumagent.exports import snapshots
from spectrumagent.dataset_version.store import cube_content_hash
from . import band_scoring, band_validation, references, group_scoring
from .band_trials import Problem

STALE = '分组依据、映射或调参链发生变化，请重新准备。'
FIELDS = ('object_id', 'batch')


def token(field, value):
    name = value.strip().casefold()
    if not name or not name.isprintable() or name in ('null', 'nan', 'none', 'undefined', 'unknown', '未知'):
        raise Problem('请填写有效的实物编号或批次，未知项留空。')
    return field + ':' + sha256(name.encode()).hexdigest()


def lineage(db, prep):
    project = prep['project']
    generation = prep['generation']
    operations = [*prep['ancestors'], prep['trial_operation']]
    facts, feedback = [], {}
    for op in operations:
        record = db.execute("""SELECT cube_id,binary_hash,purpose,version_digest,tokens_json FROM image_source_use
            WHERE project_id=? AND operation=? AND verified=1 AND purpose IN ('band_l0','band_l1','band_adjust')""",
            (project, op)).fetchall()
        if len(record) != 1 or tuple(record[0][:2]) != (generation['cube_id'], generation['source_hash']):
            raise Problem('无法核实生成、笔画或继承用图，请重新试算。')
        facts.append([op, record])
    for ref in prep['feedback_reports']:
        saved = db.execute("""SELECT evidence,report FROM band_validation_report
            WHERE id=? AND project_id=? AND session_id=?""", (ref, project, prep['owner'])).fetchone()
        links = [link for link in db.execute("""SELECT operation,lineage,parent_letter,parent_group
            FROM band_validation_feedback WHERE report_id=? ORDER BY operation,lineage,parent_letter,parent_group""",
            (ref,)) if link[0] in operations]
        if not saved or not links:
            raise Problem('反馈继承凭据不完整，请核对原始报告。')
        proof, report = map(json.loads, saved)
        facts.append([ref, use.digest(saved), links])
        for source, row in zip(proof['sources'], report['rows'], strict=True):
            if row.get('error'):
                continue
            cube = source['cube_id']
            if source.get('number', row['number']) != row['number'] or not db.execute(
                    """SELECT 1 FROM image_source_use WHERE project_id=? AND operation=? AND cube_id=?
                       AND purpose='band_validation' AND binary_hash=? AND verified=1""",
                    (project, proof['operation'], cube, source['source_hash'])).fetchone():
                raise Problem(STALE)
            # The first explicit parent that consumed this report left a per-image feedback receipt.
            if not any(db.execute("""SELECT 1 FROM image_source_use WHERE project_id=? AND cube_id=?
                        AND binary_hash=? AND purpose='band_feedback' AND operation=? AND verified=1""",
                        (project, cube, source['source_hash'], use.digest([ref, parent, letter, op, chain]))).fetchone()
                       for op, chain, letter, parent in links):
                raise Problem('反馈图缺少真实调参记录，无法核实独立性。')
            item = (source['source_hash'], source['version'])
            if feedback.setdefault(cube, item) != item:
                raise Problem('反馈图存在多个版本，无法核实各版本实物，请另选方案。')
    if set(prep['feedback_sources']) != {v[0] for v in feedback.values()}:
        raise Problem('缺少反馈图来源，不能分组。')
    return use.digest(facts), feedback


def capture(db, prep, sessions, graph, members, check, hash_file, source):
    chain, feedback = lineage(db, prep)
    prep['chain'] = chain
    origins = [(prep['generation'], None)] + [(use.image(cube, binary), version)
                                              for cube, (binary, version) in feedback.items()]
    items = []
    for i, (row, version) in enumerate(origins):
        check()
        cube = row['cube_id']
        if cube not in members:
            raise Problem('调参来源超出当前授权范围，不能分组。')
        graph.protect(row)
        ds, _ = sessions.registry.readable(cube, db=db)
        stamp = references._file_stamp(ds)
        saved = band_validation.version(db, cube)
        if i:
            binary = hash_file(ds.data_path, check)
            full = cube_content_hash(hash_file(ds.header_path, check), binary)
            if (binary != row['source_hash'] or not saved or version != saved[0] or full != saved[3]
                    or stamp != references._file_stamp(ds)):
                raise Problem(f'反馈图 {i} 的版本或来源已变化，请更换候选。')
        else:
            full = source
        regions, labels = {}, {}
        # Pure stroke sources need an explicit whole-image identity. Never infer one from strokes.
        if saved and saved[2] and saved[3] == full and saved[4] and saved[0] == saved[5] and saved[7] == saved[8] and not saved[9]:
            pixels = ds.shape[0]*ds.shape[1]
            if pixels > 16_777_216:
                raise Problem('调参来源超出核验预算。')
            budget = sessions.resources.validation_budget(pixels*80+32*1024**2) if sessions.resources else nullcontext()
            with budget, sessions._lock, snapshots.publication_lock():
                snap = references.confirmed_snapshot(sessions, db, cube, saved[2:5])
                if snap.version_id != saved[0]:
                    raise Problem(STALE)
                regions = band_scoring.ranges(snap)['regions']
                labels = {r['region_id']: snap.label_index[str(r['class_index'])]
                          for r in snap.document['regions'] if r.get('op', 'add') == 'add' and r['region_id'] in regions}
                snapshots.check(sessions, snap)
                del snap
        elif i:
            raise Problem(f'反馈图 {i} 已失去原正式版本依据。')
        items.append(dict(title=f'反馈图 {i}' if i else '生成图', number=0, row=row, stamp=stamp,
                          regions=regions, labels=labels, saved=saved, full=full,
                          proof=band_validation.fingerprint(db, graph, row)))
    for n, item in prep['rows'].items():
        if item['status'] == 'manual':
            items.append(dict(title=f'第{n}张', number=n, **{k: item[k] for k in
                              ('row', 'regions', 'saved', 'stamp', 'proof')}, full=item['saved'][3],
                              labels={rid: prep['target'] for rid in item['regions']}))
    prep['inputs'] = items


def check_sources(db, prep, graph, registry, members):
    if lineage(db, prep)[0] != prep['chain']:
        raise Problem(STALE)
    for item in prep['inputs']:
        if item['number']:
            continue
        row = item['row']
        cube = row['cube_id']
        if cube not in members:
            raise Problem(STALE)
        graph.protect(row)
        ds, _ = registry.readable(cube, db=db)
        if (references._file_stamp(ds) != item['stamp'] or
                band_validation.fingerprint(db, graph, row) != item['proof']):
            raise Problem(STALE)


def identity(db, graph, item, slot, updates, goal, errors, warnings):
    row, saved = item['row'], item['saved']
    cube, binary, title = row['cube_id'], row['source_hash'], item['title']
    registry = workspace_evidence.registry_version(db, cube)
    version = use.digest([binary, item['full'], registry, saved, item['regions']])
    assignments = defaultdict(lambda: defaultdict(set))
    sources = set()
    single = False
    stale = False
    regions = list(item['regions'])
    for revision, old in graph.workspace_rows[cube]:
        if not (revision and saved and old.get('annotation_version') == saved[0] == saved[5]
                and old.get('source_hash') == binary and old.get('registry_version') == registry
                and old.get('annotation_sha256') == saved[6] and old.get('header_hash')
                and cube_content_hash(old['header_hash'], binary) == item['full']
                and saved[7] == saved[8] and not saved[9]):
            stale = True
            continue
        mapping = old['identity']
        sources.add(f'工作台 v{revision}')
        single |= bool(mapping.get('single'))
        effective = {r['region_id'] for r in old.get('regions', [])}
        for field in FIELDS:
            if value := mapping.get(field):
                assignments[''][field].add(token(field, value))
            for rid in regions:
                if rid in effective and (value := mapping.get('regions', {}).get(rid, {}).get(field)):
                    assignments[rid][field].add(token(field, value))
    for rid in regions:
        key = references.digest([cube, saved[2], saved[4], rid, item['labels'][rid]])
        ref = graph.reference_rows.get(key)
        if ref and ref['binary'] == binary and ref['region_id'] == rid and ref['cube_id'] == cube:
            sources.add(f"正式区域 v{ref['revision']}")
            for field in FIELDS:
                if ref[field]:
                    assignments[rid][field].add(token(field, ref[field]))
    for prior in graph.identity_rows[cube]:
        if prior['version'] != version:
            stale = True
            continue
        sources.add('已确认开发映射')
        for rid, values in prior['assignments'].items():
            for field, key in values.items():
                assignments[rid][field].add(key)
    if stale:
        warnings.append(title+' 有旧映射，仅保留隔离关联，请核实当前版本。')
    for index, values in updates.items():
        if index > len(regions):
            raise Problem(STALE)
        rid = regions[index-1] if index else ''
        sources.add('本次补充')
        for field in FIELDS:
            if value := values.get(field):
                assignments[rid][field].add(token(field, value))
    values = {f: set() for f in FIELDS}
    slots = []
    for index, rid in enumerate(['', *regions]):
        data = {}
        for field in FIELDS:
            keys = assignments[rid][field] | assignments[''][field]
            if len(keys) > 1:
                errors.append(title+(' 区域 '+rid if rid else '')+' 编号冲突。请核对工作台、参考映射或本次输入。')
            values[field].update(keys)
            data[field] = bool(keys)
        slots.append(dict(index=index, region=rid, pixels=item['regions'].get(rid, 0), **data))
    if single and len(values['object_id']) > 1:
        errors.append(title+' 与图级单实物声明冲突。')
    for field, label in zip(FIELDS, ('实物', '批次')):
        missing = [r['region'] for r in (slots[1:] or slots) if not r[field]]
        if missing:
            msg = title+' 缺'+label+'编号'+('，区域 '+'、'.join(missing) if regions else '，请核实整图声明')
            (errors if field == 'object_id' or goal == 'batch' else warnings).append(msg)
    keys = use.tokens(row) | values['object_id'] | values['batch']
    record = dict(version=version, keys=sorted(keys), assignments={
        rid: {f: sorted(v)[0] for f, v in fields.items() if v} for rid, fields in assignments.items()})
    public = dict(slot=slot, title=title, number=item['number'], version=saved[1] if saved else None,
                  sources=sorted(sources), slots=slots, mapping=use.digest(record)[:10])
    return record, public, values


def preview(db, prep, config, edits):
    goal, protocol, objective = config['grouping'], config['protocol'], config.get('objective')
    errors, warnings, groups = [], [], []
    public, records, values = [], {}, {}
    graph = use.Graph(db, own_validation=prep['visited'])
    changes = defaultdict(dict)
    for edit in edits:
        slot, index = edit['slot'], edit['index']
        if slot >= len(prep['inputs']) or index in changes[slot]:
            raise Problem(STALE)
        changes[slot][index] = edit
    for slot, item in enumerate(prep['inputs']):
        record, display, identifiers = identity(db, graph, item, slot, changes[slot], goal, errors, warnings)
        public.append(display)
        if item['number']:
            values[item['number']] = identifiers
        cube = item['row']['cube_id']
        records[cube] = record
        graph.join(record['keys'])
    graph.reindex()
    origins, batches, selected = set(), set(), {}
    for item in prep['inputs']:
        row = item['row']
        group = graph.group(row, goal)
        if graph.group(row) & graph.held:
            raise Problem(use.RESERVED)
        if group & (graph.conflicts | graph.uncertain):
            errors.append(item['title']+' 的关联组存在冲突或未完成的调参记录。')
        if not item['number']:
            origins.update(group)
            batches.update(graph.group(row))
        else:
            n = item['number']
            if group & origins:
                errors.append(item['title']+' 与生成、继承或反馈调参来源在同一不可拆组。')
            if goal == 'object' and (batches - group) & graph.group(row):
                warnings.append('存在同批次关联，不能推断跨批次表现。')
            batches.update(graph.group(row))
            if group & graph.validated:
                warnings.append(item['title']+' 或关联组已有开发验证记录，属于数据复用。')
            if group & graph.tuned:
                warnings.append(item['title']+' 或关联组有调参历史，请核实未参与当前候选。')
            selected[n] = group
    for a, b in prep.get('same', []):
        if a not in values or b not in values or not (values[a]['object_id'] & values[b]['object_id']):
            errors.append(f'请核对第{a}、{b}张的同物关系，为对应实物使用相同编号。')
    for root in sorted({min(group) for group in selected.values()},
                       key=lambda k: min(n for n, group in selected.items() if k in group)):
        numbers = sorted(n for n, group in selected.items() if root in group)
        links = set()
        for i, a in enumerate(numbers):
            for b in numbers[i+1:]:
                shared = [label for field, label in zip(FIELDS, ('同实物', '同批次'))
                          if (field != 'batch' or goal == 'batch') and values[a][field] & values[b][field]]
                links.add(f"第{a}、{b}张 " + ('、'.join(shared) or '经其他映射传递关联'))
        groups.append(dict(id=f'G{len(groups)+1}', numbers=numbers, basis=sorted(links) or ['无其他入选图关联']))
    if len(selected) != len(prep['rows']):
        errors.append('有图片未通过逐图资格或隔离检查，不能跳过。')
    if len(groups) < 2:
        warnings.append('不足两个组，只能查看组内明细。')
    folds = []
    if protocol == 'leave_one_group_out':
        if len(groups) < 3 or len(prep['letters']) < 2:
            errors.append('逐组留出需要至少三个独立组、两个成功候选。')
        if not objective:
            errors.append('请先明确选择主指标并预览。')
        folds = [dict(held=g['id'], training=[h['id'] for h in groups if h != g]) for g in groups]
    elif objective:
        raise Problem('固定比较不接受重选指标。')
    counts = [len(set().union(*(v[field] for v in values.values()))) for field in FIELDS]
    for item in prep['inputs']:
        row = item['row']
        records[row['cube_id']]['binding'] = graph.validation_binding(graph.group(row))
    plan = dict(rule=group_scoring.RULE, grouping=goal, protocol=protocol, objective=objective, focus=prep['focus'],
                groups=groups, folds=folds, objects=counts[0], batches=counts[1], inputs=public,
                errors=list(dict.fromkeys(errors)), warnings=list(dict.fromkeys(warnings)))
    return plan, records


def history_binding(db, graph, records):
    facts = []
    for cube, record in records.items():
        keys = set().union(*(graph.index['batch'].get(graph.root(k, 'batch'), {k}) for k in record['keys']))
        facts.append([cube, sorted(keys), sorted(keys & graph.conflicts),
                      sorted({v for k in keys for v in graph.associations[k]}),
                      band_validation.version(db, cube), workspace_evidence.registry_version(db, cube)])
    return use.digest(facts)


def persist(db, prep, n):
    cube = prep['rows'][n]['row']['cube_id']
    for item in prep['inputs']:
        if item['number'] != n and (item['number'] or prep['visited']):
            continue
        key = item['row']['cube_id']
        db.execute('INSERT INTO band_validation_identity VALUES (?,?,?,?,?)',
                   (prep['project'], prep['operation'], cube, key, json.dumps(prep['records'][key])))


def verify_records(db, prep):
    visited = prep['visited']
    if not visited:
        return
    actual = {cube: (access, json.loads(raw)) for access, cube, raw in db.execute(
        'SELECT access_cube,cube_id,evidence FROM band_validation_identity WHERE project_id=? AND operation=?',
        (prep['project'], prep['operation']))}
    first = prep['rows'][next(iter(prep['rows']))]['row']['cube_id']
    expected = {}
    for item in prep['inputs']:
        cube = item['row']['cube_id']
        if not item['number'] or (prep['operation'], cube) in visited:
            expected[cube] = (cube if item['number'] else first, prep['records'][cube])
    if expected != actual:
        raise Problem(STALE)
