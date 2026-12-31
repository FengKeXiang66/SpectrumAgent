"""Read-only configuration and source pins for ENVI tuning, including legacy probes."""
from hashlib import sha256 as checksum
from pathlib import Path

import numpy as np
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import source_use, workspace_evidence
from pydantic import ValidationError
from .inference import EnviWindow, envi_mapping, file_entries, filtered_files, resolve_envi_region, supports_envi_staining
from .inputs import file_snapshot, sha256

PURPOSE = source_use.FOREGROUND_PREVIEW
HOLDOUT_NOTICE = ('当前输入包含本项目留出图片、区域或关联组。已记录实际预览访问，可调整去背景参数。'
                  '接触过前景调参的图片及关联组后续评估仅作开发验证，不再视为未接触的独立盲测。')
STALE = '模型、推理草稿、预设、文件清单或用途已改变，请重新核对后试算。'
LIMIT = 2 * 1024**3


def probe_receipt(probe):
    receipt = {'foreground_probe': True, 'probe_id': probe['probe_id']}
    if probe.get('holdout_notice') == HOLDOUT_NOTICE:
        receipt['holdout_notice'] = HOLDOUT_NOTICE
    return receipt


def require(condition, message=STALE):
    if not condition:
        raise DataError('FOREGROUND_SOURCE', message)


def draft(dialogue, owner, db, expected=None):
    from spectrumagent.agent.sessions import SessionService
    project = projects.current(db)
    require(db.execute('''SELECT 1 FROM agent_session s JOIN desktop_project p ON s.project_id=p.project_id
        WHERE s.id=? AND s.project_id=? AND p.singleton=1''', (owner, project)).fetchone())
    require(SessionService._scope_in(db, owner)['scope_kind'] == 'global')
    row = dialogue.read(owner, db)
    require(row, '请先准备一份 ENVI 整图分类推理草稿。')
    require(not row['run_id'] and row['active'], '原推理已提交或关闭，试算只适用于尚未提交的活动草稿。')
    require(expected is None or expected == row)
    doc = row['document']
    kind = (doc.get('input') or {}).get('kind')
    require(kind == 'envi', {'csv': 'CSV 表没有原图邻域，不能试算整图前景。',
                             'npz': 'NPZ/MAT 光谱没有原图邻域，不能试算整图前景。'}.get(
                                 kind, '请先指定 ENVI 整图输入。'))
    require(doc.get('model_id'), '请先为原草稿选定成功归档的分类模型。')
    projects.require(db, 'experiment', doc['model_id'])
    return project, row


def configuration(dialogue, owner, row, check, *, legacy=False):
    model = row['document']['model_id']
    archive = dialogue.base.service
    meta = archive.archive.model_metadata(model, check=check)
    require(meta['model_id'] == model)
    require(meta['task_type'] == 'classification', '回归模型不适用于整图分类筛选。')
    require(not meta.get('spatial'), '受管模型使用归档的质量规则，不支持另行探测前景。')
    require(supports_envi_staining(meta), '该模型按光谱样本训练，无法比较整图前景筛选。')
    preset = dialogue.preset(model)
    incomplete = None
    try:
        config = dialogue.config(owner, row=row, preset=preset, for_probe=legacy, model=meta)
    except ValidationError as exc:
        issues = exc.errors(include_input=False)
        if not issues or not all('foreground' in e['loc'] and e['type']=='missing' for e in issues):
            raise
        from .conversation import merge
        from .inference_dialogue import provided
        incomplete = merge(preset[1].get('foreground',{}),provided(row['document']['input']['foreground']))
        # Retain the submitted fragment. Only the explicit comparison control is off.
        config = dialogue.config(owner, row=row, preset=preset, for_probe=True, model=meta)
    from .service import encode, read_json
    record = archive.get(model)
    require(record['config_sha256']==checksum(encode(record['config']).encode()).hexdigest()
            and read_json(archive.artifact(model,'config.json',check=check))==record['config'],
            '模型配置与归档摘要不一致，请重新核验原模型。')
    artifacts = record['artifacts']
    require(artifacts['model.joblib']['sha256'] == meta['sha256'], '归档模型摘要不一致。')
    region = config.input.region
    model_sources = None
    if region and region.mode == 'model_holdout':
        try:
            model_sources = read_json(archive.artifact(model, 'sources.json', check=check))
        except (DataError, OSError, ValueError):
            raise DataError('INFERENCE_SOURCE_CHANGED', '无法读取训练原图摘要，无法继承模型留出区域。')
    binding = source_use.digest([meta,record['config'],artifacts['config.json']['sha256'],
                                 preset,config.model_dump(mode='json'),incomplete,model_sources])
    supplied = row['document']['input'].get('foreground')
    origin = ('草稿指定项合并上次推理' if supplied and supplied.get('mode')=='brightness_edges'
              and preset[1].get('foreground') and preset[1]['foreground'].keys()-supplied.keys() else
              '草稿显式设置' if supplied else '继承上次成功推理' if 'foreground' in preset[1]
              else '待探查，按关闭对照')
    if incomplete:
        origin = '前景参数未齐，仅以关闭作临时对照'
    # The originating training dialogue may already have been replaced.
    saved = record['config'].get('workspace_evidence') or {}
    tests = set((saved.get('sides') or {}).get('test', ()))
    for ref, member in zip((saved.get('sides') or {}).get('train', ()),
                           record['config']['train'].get('members', ())):
        if (member.get('region_split') or {}).get('test_ids'):
            tests.add(ref)
    holds = list(saved.get('inference_reserve', ()))
    holds.extend(item for item in saved.get('selection', ()) if item['roi_ref'] in tests)
    return dict(config=config, meta=meta, preset=preset, binding=binding, origin=origin, holds=holds,
                model_record={'config': record['config']} if region and region.mode == 'model_holdout' else None,
                model_sources=model_sources,
                incomplete=incomplete, defaults='训练配置' if not preset[0] else '上次成功推理和训练配置')


def protect_group(db, dialogue, project, pairs, sources, frozen):
    from spectrumagent.extraction import scope
    rows = [source_use.image(scope.external_id(project, str(path)), None) for path in pairs]
    external = [dict(hdr=path, img=binary) for path, binary in pairs.items()]
    for source in sources:
        rows.append(source['row'])
        if 'binary' in source:
            external.append(dict(hdr=source['header']['path'], img=source['binary']['path']))
    matched, held = scope.foreground_scope(db, dialogue.base.data_profiles.csv_store, project, rows,
                                           external=external, archived_holds=frozen['holds'])
    if held:
        frozen['holdout_notice'] = HOLDOUT_NOTICE
    return matched


def manifest(dialogue, owner, frozen, row, check, *, db=None, sources=()):
    """Check the entire included set before opening even a single file for a snapshot."""
    from spectrumagent.agent.object_catalog import check_bound_inputs
    from spectrumagent.data.readers.fallback import FallbackEnviReader
    from spectrumagent.data.readers.header import resolve_data, validate_size
    if db is None:
        with connect_database(dialogue.database) as conn:
            conn.execute('BEGIN')
            return manifest(dialogue, owner, frozen, row, check, db=conn, sources=sources)
    project, _ = draft(dialogue, owner, db, row)
    spec = frozen['config'].input
    try:
        entries = file_entries(spec, check)
        paths, excluded = filtered_files(spec, check)
    except DataError as exc:
        if exc.code != 'INFERENCE_INPUT_INVALID':
            raise
        require(False, '原图缺失、重复、格式不符或全部被排除，请核对输入和排除规则。')
    require(len(entries)<=20000,'原图清单超过 20000 项，请缩小输入目录。')
    roots = {path: root.resolve() if root else path.parent for path, _, root in entries}
    for path, root in roots.items():
        require(path.is_relative_to(root), '目录成员指向输入范围之外。')
    pairs = dict.fromkeys(paths)
    protect_group(db, dialogue, project, pairs, sources, frozen)
    registry = getattr(dialogue, 'registry', None)
    bound = check_bound_inputs(db, owner, row, registry, frozen['meta']['sha256'], metadata_only=True, foreground=True)
    # A new external header may point at a reserved binary under a different name.
    for path in paths:
        if check:
            check()
        require(path.stat().st_size <= LIMIT)
        header = FallbackEnviReader.header(path)
        pairs[path] = resolve_data(path, header)
        require(pairs[path].is_relative_to(roots[path]), '配对数据文件指向输入范围之外。')
        validate_size(pairs[path], header)
    matched = protect_group(db, dialogue, project, pairs, sources, frozen)
    if bound:
        check_bound_inputs(db, owner, row, registry, bound, foreground=True)
    versions = [(key, workspace_evidence.registry_version(db, key)) for key in sorted(matched)]
    ref = row['document']['input'].get('exclusions_ref')
    rules = pin(Path(row['sources'][ref]), check) if ref else None
    members = [[str(path), str(entry), str(root)] for path, entry, root in entries]
    files = [[str(path), file_snapshot(path, check), str(binary), file_snapshot(binary, check)]
             for path, binary in pairs.items()]
    signature = source_use.digest([project, versions, members, rules, files, excluded])
    return paths, excluded, signature, pairs


def pin(path, check):
    before = file_snapshot(path, check)
    require(before['size'] <= LIMIT, '单个文件超过 2 GiB，无法在预算内核验。')
    digest = sha256(path, check)
    require(before == file_snapshot(path, check))
    return dict(path=str(path), stat=before, sha256=digest)


def inference_window(path, dataset, frozen, check=None):
    region = resolve_envi_region(path, dataset, frozen['config'].input,
                                 frozen['model_record'], frozen['model_sources'],
                                 neighborhood=frozen['config'].input.neighborhood or frozen['meta']['neighborhood'], check=check)
    return EnviWindow(dataset, region) if region else dataset


def open_scene(path, frozen, check, *, pairs, representative=True):
    hdr = pin(path, check)
    spec, meta = frozen['config'].input, frozen['meta']
    from spectrumagent.data.readers import open_envi
    header = open_envi(path, pairs[path], raw=True)
    require(header.shape[2]*len(meta['wavelengths_nm']) <= 16*1024**2,
            '波长映射矩阵超过 64 MiB，无法在本次预算内核验。')
    dataset, weights = envi_mapping(path, spec, meta['wavelengths_nm'], dataset=header, excluded_ranges_nm=meta.get('excluded_ranges_nm', ()))
    h, w = dataset.shape[:2]
    require(min(h, w) >= (spec.neighborhood or meta['neighborhood']), '原图尺寸小于模型邻域。')
    require(np.dtype(dataset.dtype).kind != 'c', '复数光谱不适用于整图推理。')
    require(np.isfinite(dataset.wavelengths).all(), '原图波长轴包含非有限值。')
    binary = Path(dataset.data_path).resolve()
    require(binary == pairs[path])
    if representative:
        require(file_snapshot(binary, check)['size'] <= LIMIT, '单图二进制超过 2 GiB，请换较小的代表图。')
    dataset = inference_window(path, dataset, frozen, check)
    return dataset, weights, hdr, binary


def preview_pins(dialogue, owner, row, frozen, pairs, selected, check):
    """Resolve previously unknown copies together, before the first tuning access."""
    from spectrumagent.extraction.scope import external_id
    pins = {}
    for path in selected:
        pins[path] = pin(pairs[path], check)
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN')
        project, _ = draft(dialogue, owner, db, row)
        sources = [dict(row=source_use.image(external_id(project, str(path)), file['sha256']))
                   for path, file in pins.items()]
        protect_group(db, dialogue, project, pairs, sources, frozen)
    return pins


def identity(scene, check, project, binary=None):
    dataset, weights, header, path = scene
    if binary is None:
        binary = pin(path, check)
    else:
        require(binary['path'] == str(path) and binary['stat'] == file_snapshot(path, check))
    require(header['stat'] == file_snapshot(header['path'], check))
    fingerprint = binary['sha256']
    # Retain a project-local path link to the binary for later pre-read checks.
    from spectrumagent.extraction.scope import external_id
    row = source_use.image(external_id(project, header['path']), fingerprint)
    row['version'] = source_use.digest([header, binary, dataset.shape, dataset.wavelengths,
                                        dataset.metadata['scale_factor'], dataset.dtype,
                                        dataset.metadata.get('wavelength units'), weights.shape,
                                        getattr(dataset, 'bounds', None)])
    return dict(row=row, header=header, binary=binary, shape=dataset.shape, bounds=getattr(dataset, 'bounds', None),
                axis=dataset.wavelengths, units=dataset.metadata.get('wavelength units'),
                scale=dataset.metadata['scale_factor'])


def validation_binding(db, source):
    row = source['row']
    graph = source_use.Graph(db, [row])
    group = graph.group(row)
    require(not group & graph.conflicts, '原始来源或实物、批次声明冲突，请先核实。')
    return graph.validation_binding(group)


def exposure(dialogue, owner, project, row, source, operation, authorize, frozen, signature):
    def verify(db):
        authorize(db)
        require(manifest(dialogue, owner, frozen, row, None, db=db, sources=[source])[2] == signature)
        for file in (source['header'], source['binary']):
            require(file_snapshot(file['path']) == file['stat'])
    return source_use.Exposure(dialogue.database, project, PURPOSE, operation, [source['row']], verify)


def verify_source(db, dialogue, source, check, *, content=True):
    for file in (source['header'], source['binary']):
        stamp = file_snapshot(file['path'], check)
        require(stamp == file['stat'])
        if content or not stamp['change_time'] or not stamp['file_id']:
            require(file == pin(Path(file['path']), check))
    saved = db.execute('''SELECT verified,version_digest,binary_hash FROM image_source_use
        WHERE project_id=? AND operation=? AND cube_id=? AND purpose=?''',
        (projects.current(db), source['operation'], source['row']['cube_id'], PURPOSE)).fetchone()
    require(saved and saved[0] and saved[1] == source_use.digest(source['row'])
            and saved[2] == source['binary']['sha256'] == source['row']['source_hash'])
    return validation_binding(db, source)


def verify_probe(db, dialogue, owner, row, proof, check=None):
    draft(dialogue, owner, db, row)
    require(proof['target'] == source_use.digest([row['document'], row['sources']]))
    current = configuration(dialogue, owner, row, check, legacy=True)
    require(current['binding'] == proof['binding'])
    source = proof['source']
    paths, _, signature, pairs = manifest(dialogue, owner, current, row, check, db=db, sources=[source])
    path = Path(source['header']['path'])
    require(signature == proof['manifest'] and path in paths and str(pairs[path]) == source['binary']['path'])
    parameters = [owner, row['revision'], current['binding'], 'legacy', paths.index(path)]
    require(source['operation'] == source_use.digest([PURPOSE, parameters, [source['row']]]))
    verify_source(db, dialogue, source, check, content=False)
    return current.get('holdout_notice')


def legacy_probe(dialogue, owner, row, sample, check):
    from .foreground_probe import suggest
    with connect_database(dialogue.database) as db:
        project, _ = draft(dialogue, owner, db, row)
    frozen = configuration(dialogue, owner, row, check, legacy=True)
    paths, excluded, signature, pairs = manifest(dialogue, owner, frozen, row, check)
    path = sample.resolve() if sample else paths[0]
    require(path in paths, '样本图必须在本次待推理原图清单内。')
    pins = preview_pins(dialogue, owner, row, frozen, pairs, [path], check)
    scene = open_scene(path, frozen, check, pairs=pairs)
    source = identity(scene, check, project, pins[path])
    operation = [owner, row['revision'], frozen['binding'], 'legacy', paths.index(path)]
    access = exposure(dialogue, owner, project, row, source, operation, lambda db: None, frozen, signature)
    access.start()
    result = suggest(frozen['config'].input, frozen['meta']['wavelengths_nm'],
                     prepared=(scene[0], path, excluded), check=check)
    current = configuration(dialogue, owner, row, check, legacy=True)
    require(current['binding'] == frozen['binding'])
    _, _, actual, pairs = manifest(dialogue, owner, current, row, check, sources=[source])
    require(actual == signature)
    require(identity(open_scene(path, current, check, pairs=pairs), check, project) == source)
    access.finish()
    if frozen.get('holdout_notice') or current.get('holdout_notice'):
        result['holdout_notice'] = HOLDOUT_NOTICE
    evidence = {key:source[key] for key in ('row','header','binary')}
    evidence['operation'] = access.operation
    return result, dict(source=evidence, manifest=signature, binding=frozen['binding'],
                        target=source_use.digest([row['document'], row['sources']]))
