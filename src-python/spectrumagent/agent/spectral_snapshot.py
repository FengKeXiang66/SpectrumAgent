"""Read barriers and reproducible input bindings for non-image preprocessing trials."""
from copy import deepcopy
import json
from pathlib import Path
from time import time
from types import SimpleNamespace
from zipfile import ZipFile, BadZipFile

import numpy as np

from backend.database import connect_database
from spectrumagent import projects, provenance
from spectrumagent.contracts.csv_v3 import decode_csv
from spectrumagent.csv_preprocessing.engine import physical
from spectrumagent.csv_preprocessing.service import requires_confirmation
from spectrumagent.csv_store.store import bounded, safe_path, sha
from spectrumagent.data import DataError
from spectrumagent.experiments import (csv_training, csv_usage, image_preview, inputs, source_use,
                                       workspace_evidence, workspace_plan, workspace_audit)
from spectrumagent.experiments.conversation import draft_wavelengths
from spectrumagent.preprocess.preview import Invalid
from spectrumagent.preprocess.spectral_preview import sample
from .sam_snapshot import reading
from .tools.preprocess_preview import TOOL

STALE = '试算已过期或来源、权限、草稿、候选、划分或用途已变化，请重新核对后比较。'
LIMIT = '超出有界读取预算。请换较小的训练来源、减少波段或缩小试算链。'
PURPOSE = 'preprocess_preview'
digest = source_use.digest


def require(ok, reason=STALE):
    if not ok:
        raise Invalid(reason, 'source')


def inventory(db, tools):
    project = projects.current(db)
    image_preview._require_session(db, tools.session_id)
    require(not db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (tools.session_id,)).fetchone())
    require(db.execute('SELECT 1 FROM desktop_project WHERE singleton=1 AND project_id=?', (project,)).fetchone())
    tables = db.execute("""SELECT id,name FROM spectral_table WHERE project_id=?
        AND json_extract(document,'$.storage_kind')='csv_v3' ORDER BY created_at DESC,id""", (project,)).fetchall()
    draft = tools.experiment_dialogue._read(tools.session_id, db)
    card = image_preview.latest(db, tools.session_id)
    return list(map(tuple, tables)), draft, card


def freeze(db, tools):
    tables, record, card = inventory(db, tools)
    active = record and record['active'] and record['document']
    return dict(tables=digest(tables), count=len(tables), draft=digest(record),
                candidate=card.get('plan_ref') if card.get('expires_at', 0) > time() else None,
                chain=[s['op'] for s in active.get('preprocessing', [])[:12]] if active else [],
                csv=bool(active and active.get('csv_selection')))


def workspace(db, tools, record, check):
    document = record['document']
    refs = [m['roi_ref'] for m in document['train']['members']]
    selected = {row['roi_ref']: row for row in document['workspace_selection']}
    require(refs and len(set(refs)) == len(refs))
    rows = [selected[ref] for ref in refs]
    graph = source_use.Graph(db, selected.values())
    files = image_preview._metadata_files(record, check)
    workspace_evidence.recheck(db, deepcopy(document))
    pixels = regions = 0
    width = len(draft_wavelengths(document))
    for row in rows:
        graph.protect(row)
        require(not graph.group(row) & graph.conflicts, '训练图的实物或批次声明冲突，请先核对映射。')
        stored, _, _ = tools.service.registry._lookup(row['cube_id'], db)
        h, w, bands = stored.shape
        pixels += h*w
        regions += len(row.get('regions', []))
        radius = document['train'].get('neighborhood', 1)//2
        require(pixels <= 1048576 and bands*width <= 2097152 and
                (32+2*radius)*w*(bands+width) <= 3145728, LIMIT)
        if document['train'].get('region_method'):
            require(h*w <= 262144, LIMIT)
            require(regions*width <= 2097152 and regions <= 32768, LIMIT)
            if document['train']['region_method'] == 'region_median':
                require(h*w*width <= 4194304, LIMIT)
    require(len(set(row['source_hash'] for row in rows)) == len(rows),
            '训练侧存在重复的原始影像，不能作为不同来源试算。')
    require(not any(m.get('centers_ref') for m in document['train']['members']),
            '显式外部中心清单缺少同版本取谱依据。')
    store = tools.experiment_dialogue.data_profiles.csv_store
    csv_usage.protect_images(db, store, rows, graph)
    keys = set().union(*(graph.group(r) for r in rows))
    return rows, files, graph.association_binding(keys)


def metadata(db, tools, spec, check, *, admitted=False):
    check()
    tools.resolve(TOOL)
    require(not tools.work and tools.experiment_dialogue, '请在对应项目的全局会话核对训练草稿或项目表。')
    tables, record, card = inventory(db, tools)
    project = projects.current(db)
    dialogue = tools.experiment_dialogue
    store = dialogue.data_profiles.csv_store
    source = spec['source']
    key = [project, tools.session_id, tools.annotation_epoch, tools.service.boot_id, spec]
    meta = dict(project=project, pins={}, rows=[], axis_unit='nm', steps=[], adapter='experiments.pipeline')
    if source == 'native':
        raise Invalid('原生 CSV 建模的冻结行和训练链需整表验证，目前没有隔离的训练侧读取路径。未读取整表或重新划分。')
    if source == 'table':
        choice = spec['table']
        if type(choice) is int:
            require(1 <= choice <= len(tables), '请核对项目 CSV 清单中的表号。')
            index = choice-1
        else:
            matches = [i for i, (_, name) in enumerate(tables) if choice is None or choice == name]
            require(len(matches) == 1, '要比较项目 CSV 清单中的哪张开发表？请给出唯一表名或编号。')
            index = matches[0]
        table_id = tables[index][0]
        csv_usage.guard_parent(db, store, table_id)
        csv = csv_usage.metadata(store, table_id, pins=meta['pins'])
        rec, doc, _, plan = csv
        accessed = csv_usage.scope(csv)
        csv_usage.protect(db, store, accessed)
        require(doc.fitting.scope == 'none' and doc.processing.state == 'known',
                '该表已有拟合或处理历史不明，请改用无拟合且来源明确的开发表。')
        require(not requires_confirmation(SimpleNamespace(metadata=doc)) or spec['repeat'],
                '该表已处理。是否明确在当前数值上再次试算？请连同表名和步骤说明。')
        n, width = doc.matrix.shape
        require(n*width <= 524288 and plan['files']['data.csv']['bytes'] <= 8*1024**2, LIMIT)
        require(doc.axis.axis_kind in ('wavelength', 'unknown'), '特征或成分轴不能当作光谱。')
        axis = physical(doc.axis) if doc.axis.axis_kind == 'wavelength' else np.arange(1, width+1)
        root = store.root()
        path = safe_path(root, rec['data_relative'])
        require(plan['files']['evidence.json']['bytes'] <= 8*1024**2, LIMIT)
        evidence = safe_path(root, rec['evidence_relative'])
        meta['pins'][evidence] = inputs.file_snapshot(evidence,check)
        meta['pins'][path] = inputs.file_snapshot(path,check)
        require(sha(bounded(evidence, plan['files']['evidence.json']['bytes'])) == rec['evidence_sha256']
                == plan['files']['evidence.json']['sha256'])
        key += [digest(tables), digest(plan), meta['pins'][path], accessed]
        meta.update(table_record=rec, path=path, plan=plan, table=doc, table_number=index+1, access=accessed, rows=accessed['images'],
                    axis_unit='nm' if doc.axis.axis_kind == 'wavelength' else '波段序号',
                    unit=unit(doc), adapter='csv.preprocess', label=f'项目开发表第 {index+1} 张')
    else:
        require(record and record['active'] and record['run_status'] == 'idle' and record['document'],
                '需要当前会话可核验的活动实验训练草稿。')
        document = record['document']
        require(document.get('train') and not document.get('split_id') and not document.get('resume_pending_revision'),
                '请先核对训练侧划分和来源修订，不能使用尚待重新划分的方案。')
        key += [digest(record)]
        if spec.get('candidate'):
            require(card.get('plan_ref') == spec['candidate'], '候选已变化，不能以正式草稿代替。')
        axis = draft_wavelengths(document)
        require(axis is not None and (document.get('axis') or {}).get('role') != 'test',
                '需要草稿中已确认的训练侧物理波长轴。')
        axis = np.asarray(axis, dtype=float)
        meta.update(record=record, unit='训练输入', revision=record['revision'],
                    excluded_ranges_nm=document.get('excluded_ranges_nm', ()))
        steps = document.get('preprocessing', [])
        if document.get('workspace_selection'):
            rows, files, associations = workspace(db, tools, record, check)
            meta.update(rows=rows, files=files, label='工作台草稿训练侧')
            key += [files, associations]
            if spec.get('candidate'):
                require(card.get('plan_ref') == spec['candidate'] and card.get('split_revision') == record['revision']
                        and card.get('expires_at', 0) > time() and card.get('split_details_json'))
                details = json.loads(card['split_details_json'])
                request = details['request']
                params = request.get('params', {})
                require(request['mode'] == 'keep' and not params.get('extraction'),
                        '候选包含划分或取谱变更，无法直接沿用原成员。要单独比较正式草稿训练侧吗？')
                if not admitted:
                    state = image_preview._state(dialogue, db, tools.session_id, inspect=True, querying=True)
                    require(card['split_binding'] == image_preview._binding(state, files, details))
                candidate, error = workspace_plan.compose(document, params)
                require(not error, '候选尚不合法，请先修正候选。')
                steps = candidate.get('preprocessing', [])
                meta.update(candidate=card, files=files, candidate_params=params)
                key += [digest(card)]
                meta['label'] = '工作台训练候选'
        elif document['train'].get('kind') == 'managed_v1':
            from spectrumagent.experiments.managed import registered, SnapshotStore
            require(not spec.get('candidate'))
            evidence, receipt, current = registered(db, document['train']['binding'], record['revision'])
            require(current == document and evidence['owner'] == tools.session_id and evidence['scope'])
            accessed = evidence['scope']
            csv_usage.protect(db, store, accessed)
            path = SnapshotStore(dialogue.service.paths)._folder(receipt.identity) / 'samples.npz'
            expected = document['csv_selection']['split_counts']['train']
            require(expected*len(axis) <= 2097152 and expected <= 50000 and path.stat().st_size <= 32*1024**2, LIMIT)
            meta['pins'][path] = inputs.file_snapshot(path, check)
            meta.update(access=accessed, rows=accessed['images'], path=path, sha=receipt.npz_sha256,
                        managed=True, expected=expected, label='受管训练侧', unit=document['train']['spectrum']['quantity'])
            key += [accessed, receipt.fingerprint]
        elif document.get('csv_selection'):
            require(not spec.get('candidate'), '工作台候选不能代替 CSV 草稿。')
            selection = document['csv_selection']
            manifest, path = csv_usage.manifest(record, dialogue.service.paths, pins=meta['pins'])
            info = manifest['files']['train']
            book = provenance.Sources(db)
            frozen = provenance.ref('csv_snapshot', path.parent.name, 'train')
            proof = book.identity(frozen)
            require(proof.evidence.get('sha256') == info['sha256'] and proof.coverage == 'complete'
                    and any(u.role == 'source_table' and u.source == provenance.ref('csv_table', selection['table_id'])
                            for u in book.upstream(frozen).items),
                    '冻结训练侧缺少与项目表对应的来源凭据，不能改读原表。')
            frozen_axis = np.asarray(document['wavelengths_nm'])
            require(document['train'] == csv_training._archive_spec(info['ref'], selection['group_kind'], manifest.get('spectrum'))
                    and manifest['project_id'] == project and np.array_equal(frozen_axis, manifest['wavelengths_nm'])
                    and manifest.get('axis_operations', []) == selection.get('axis_operations', []))
            csv = csv_usage.metadata(store, selection['table_id'], pins=meta['pins'])
            rec, doc = csv[:2]
            require(rec['sha256'] == manifest['data_csv_sha256'] and rec['metadata_sha256'] == manifest['metadata_sha256']
                    and doc.processing.state == 'known' and doc.fitting.scope == 'none')
            csv_training._axis_replay(csv_training.wavelengths(doc.axis), frozen_axis, manifest.get('axis_operations', []))
            mask = csv_usage.partition(document, doc)
            split = selection.get('test_partition_sha256')
            expected = selection['split_counts']['train']
            require(doc.targets.kind == document.get('task_type','classification'))
            require(expected*len(frozen_axis) <= 2097152 and expected <= 50000 and path.stat().st_size <= 32*1024**2, LIMIT)
            require((mask is None and (split or expected == doc.matrix.shape[0])) or
                    (mask is not None and int((~mask).sum()) == expected))
            require(not split or mask is not None or selection['group_kind'] == 'row',
                    '旧分组清单不完整，无法核验训练组与封存组的来源。')
            accessed = csv_usage.scope(csv, None if mask is None else ~mask, side='train', split=split)
            csv_usage.protect(db, store, accessed)
            meta.update(access=accessed, rows=accessed['images'], path=path, sha=info['sha256'],
                        expected=expected, label='CSV 草稿冻结训练侧', unit=unit(doc))
            key += [accessed, info]
        else:
            raise Invalid('旧归档或外部配对缺少可追溯的训练成员和跨会话留出证明，未读取文件。')
        prefix = spec.get('prefix')
        require(not prefix or prefix <= len(steps), '原链没有指定的前缀长度。')
        require(len(steps[:prefix]) <= 12 and len(json.dumps(steps[:prefix])) <= 32768, LIMIT)
        meta['full_chain'] = steps
        meta['steps'] = [dict(op=s['op'], version=1, params={k:v for k,v in s.items() if k!='op'})
                         for s in steps[:prefix]]
    require(1 <= len(axis) <= 4096 and np.isfinite(axis).all() and (np.diff(axis)>0).all(), LIMIT)
    meta.update(binding=digest([key, axis.tolist(), meta['steps']]), axis=axis)
    check()
    return meta


def unit(doc):
    v = doc.values
    return v.quantity + ('（按存储值，未应用缩放）' if v.scale not in (None, 1) or v.offset not in (None, 0) else '')


def verify(db, tools, entry, check):
    meta = metadata(db, tools, entry['spec'], check, admitted=bool(entry.get('operation') or entry.get('admitted')))
    require(meta['binding'] == entry['binding'])
    if op := entry.get('operation'):
        if 'access' in meta:
            row = db.execute('SELECT scope_json,verified FROM csv_preprocess_use WHERE project_id=? AND operation=?',
                             (meta['project'], op)).fetchone()
            require(row and row[1] and json.loads(row[0]) == meta['access'])
        for image in meta['rows']:
            require(db.execute("""SELECT 1 FROM image_source_use WHERE project_id=? AND operation=?
                AND cube_id=? AND purpose=? AND version_digest=? AND verified=1""",
                (meta['project'], op, image['cube_id'], PURPOSE, digest(image))).fetchone())
    return meta


def exposure(tools, entry, meta, check):
    def guard(db):
        verify(db, tools, entry, check)
    service = tools.service
    exposure = source_use.Exposure(service.database, meta['project'], PURPOSE,
        [entry['binding'], entry['effective'], entry['seed'], entry['limit']], meta['rows'], guard)
    if meta.get('candidate'):
        with reading(tools) as db:
            if not db.execute('SELECT 1 FROM image_source_use WHERE project_id=? AND operation=?',
                              (meta['project'], exposure.operation)).fetchone():
                entry['own_access'] = exposure.operation
    def commit(finish):
        if 'access' in meta:
            with connect_database(service.database) as db:
                db.execute('BEGIN IMMEDIATE')
                guard(db)
                csv_usage.register(db, meta['project'], exposure.operation, meta['access'], finish)
        if meta['rows']:
            if finish:
                exposure.finish()
            else:
                exposure.start()
                entry['admitted'] = True
        if finish:
            entry['operation'] = exposure.operation
    return commit


def _bounded_archive(path, max_bytes):
    try:
        with ZipFile(path) as archive:
            members = archive.infolist()
            require(0 < len(members) <= 8 and sum(m.file_size for m in members) <= max_bytes, LIMIT)
    except BadZipFile:
        raise Invalid('冻结归档格式与训练输入不符。') from None


def load(tools, meta, entry, check):
    limit = entry['limit']
    if 'table' in meta:
        doc = meta['table']
        info = meta['plan']['files']['data.csv']
        raw = bounded(meta['path'], info['bytes'])
        require(sha(raw) == info['sha256'])
        check()
        data = decode_csv(raw, doc)
        X = np.asarray(data.X, dtype=doc.matrix.storage_dtype)
        if X.dtype.kind in 'iu' and any(int(float(v)) != int(v) for v in X.flat):
            raise Invalid('开发表整数无法精确转为 float64，不降精度或用有损结果展示。')
        if not np.isfinite(X).all():
            raise Invalid('开发表含非有限数值，不能删行、补值或改换样本。')
        kind = csv_training._group_kind(doc.rows)
        groups = csv_training._groups(doc.rows, kind)
        groups = [None if g == 'unknown' else g for g in groups] if groups is not None else [None]*len(X)
        labels = data.y if doc.targets.kind == 'classification' else None
        take, stats = sample(labels, groups, limit, check)
        entry.update(stats=stats, grouping=csv_training.GROUP_NAMES[kind], members=digest([entry['binding'],stats['order']]))
        return X[take]
    record = meta['record']
    doc = record['document']
    dialogue = tools.experiment_dialogue
    if 'access' in meta:
        path = meta['path']
        require(inputs.sha256(path, check) == meta['sha'])
        if not meta.get('managed'):
            csv_training.verified_output(path, meta['sha'], dialogue.database)
            _bounded_archive(path, 32*1024**2)
    else:
        workspace_evidence.check_files(record, training_only=True, check=check)
        for row in meta['rows']:
            _bounded_archive(record['sources'][row['roi_ref']], 24*1024**2)
    config = dialogue._config(record, training_only=True)
    require(np.array_equal(config.wavelengths_nm, entry['axis']))
    def select(labels, members, owners):
        ids = [m.sample_id for m in members]
        chosen, entry['stats'] = sample(labels, [ids[i] for i in owners], limit, check)
        return chosen
    samples = inputs.load_input(config.train, config.wavelengths_nm, config.classes, lambda **_: check(), select=select,
                                local=dialogue.service.paths, **config.mask_options)
    if 'access' in meta:
        require(len(samples.X) == meta['expected'] and samples.sources[str(meta['path'])]['sha256'] == meta['sha'])
        kind = doc['csv_selection']['group_kind']
        groups = [o.get('group_id') or o.get('sample_id') for o in samples.origins]
        groups = [None if g == 'unknown' else g for g in groups]
        entry['grouping'] = csv_training.GROUP_NAMES[kind]
    else:
        workspace_evidence.validate_config(config, training_only=True,
            hashes={p: info['sha256'] for p, info in samples.sources.items()})
        groups = [o['sample_id'] for o in samples.origins]
        known = set()
        for row in meta['rows']:
            identity = workspace_audit.identities(row)
            if not identity['object_id_missing'] and len(identity['object_id']) == 1:
                known.update(identity['object_id'])
        spec = config.train
        entry['grouping'] = (f'按实物或来源图分组，单一实物编号已核实 {len(known)} 个，其他未知。'
            f'{spec.region_method or "中心像元"}，邻域 {spec.neighborhood}，步长 {spec.sampling_stride}，'
            f'质量与邻域排除 {samples.excluded}，每类上限 {spec.max_per_class or "无"}，抽样种子 {spec.sampling_seed}')
        if any(m.region_split for m in spec.members):
            entry['grouping'] += '。图内留出仅作开发验证'
    if 'stats' not in entry:
        take, entry['stats'] = sample(samples.y if config.classes else None, groups, limit, check)
    else:
        take = np.arange(len(samples.X))
    origins = [samples.origins[i] for i in take]
    entry['members'] = digest([entry['binding'], origins])
    entry['stats']['regions'] = len({(o['source'], int(o['region'])) for o in origins if 'region' in o})
    return samples.X[take]
