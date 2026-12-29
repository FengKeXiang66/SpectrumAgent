"""Read-only configuration and source pins for ENVI tuning, including legacy probes."""
from hashlib import sha256 as checksum
from pathlib import Path

import numpy as np
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import csv_usage, source_use
from pydantic import ValidationError
from .inference import EnviWindow, envi_mapping, file_entries, filtered_files, resolve_envi_region, supports_envi_staining
from .inputs import file_snapshot, sha256

PURPOSE = 'inference_foreground_preview'
STALE = '模型、推理草稿、预设、文件清单或用途已改变，请重新核对后试算。'
LIMIT = 2 * 1024**3


def require(condition, message=STALE):
    if not condition:
        raise DataError('FOREGROUND_SOURCE', message)


def draft(dialogue, owner, db, expected=None):
    project = projects.current(db)
    require(db.execute('''SELECT 1 FROM agent_session s JOIN desktop_project p ON s.project_id=p.project_id
        WHERE s.id=? AND s.project_id=? AND p.singleton=1''', (owner, project)).fetchone())
    require(not db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?',(owner,)).fetchone())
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
    require(meta['task_type'] == 'classification', '回归模型不适用于整图分类筛选。')
    require(not meta.get('spatial'), '受管模型使用归档的质量规则，不支持另行探测前景。')
    require(supports_envi_staining(meta), '该模型按光谱样本训练，无法比较整图前景筛选。')
    preset = dialogue.preset(model)
    incomplete = None
    try:
        config = dialogue.config(owner, row=row, preset=preset, for_probe=legacy)
    except ValidationError as exc:
        issues = exc.errors(include_input=False)
        if not issues or not all('foreground' in e['loc'] and e['type']=='missing' for e in issues):
            raise
        from .conversation import merge
        from .inference_dialogue import provided
        incomplete = merge(preset[1].get('foreground',{}),provided(row['document']['input']['foreground']))
        # Retain the submitted fragment. Only the explicit comparison control is off.
        config = dialogue.config(owner, row=row, preset=preset, for_probe=True)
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
    return dict(config=config, meta=meta, preset=preset, binding=binding, origin=origin,
                model_record={'config': record['config']} if region and region.mode == 'model_holdout' else None,
                model_sources=model_sources,
                incomplete=incomplete, defaults='训练配置' if not preset[0] else '上次成功推理和训练配置')


def manifest(frozen, row, check):
    spec = frozen['config'].input
    try:
        entries = file_entries(spec, check)
        paths, excluded = filtered_files(spec, check)
    except DataError as exc:
        if exc.code != 'INFERENCE_INPUT_INVALID':
            raise
        require(False, '原图缺失、重复、格式不符或全部被排除，请核对输入和排除规则。')
    ref = row['document']['input'].get('exclusions_ref')
    rules = pin(Path(row['sources'][ref]), check) if ref else None
    members = []
    require(len(entries)<=20000,'原图清单超过 20000 项，请缩小输入目录。')
    for path, entry, root in entries:
        require(not root or path.is_relative_to(root.resolve()), '目录成员指向输入范围之外。')
        members.append([str(path), str(entry), str(root), file_snapshot(path, check)])
    return paths, excluded, source_use.digest([members, rules, list(map(str, paths)), excluded])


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


def open_scene(path, frozen, check, *, representative=True):
    hdr = pin(path, check)
    spec, meta = frozen['config'].input, frozen['meta']
    from spectrumagent.data.readers import open_envi
    header = open_envi(path, raw=True)
    require(header.shape[2]*len(meta['wavelengths_nm']) <= 16*1024**2,
            '波长映射矩阵超过 64 MiB，无法在本次预算内核验。')
    dataset, weights = envi_mapping(path, spec, meta['wavelengths_nm'], dataset=header, excluded_ranges_nm=meta.get('excluded_ranges_nm', ()))
    h, w = dataset.shape[:2]
    require(min(h, w) >= (spec.neighborhood or meta['neighborhood']), '原图尺寸小于模型邻域。')
    require(np.dtype(dataset.dtype).kind != 'c', '复数光谱不适用于整图推理。')
    require(np.isfinite(dataset.wavelengths).all(), '原图波长轴包含非有限值。')
    binary = Path(dataset.data_path).resolve()
    if representative:
        require(file_snapshot(binary, check)['size'] <= LIMIT, '单图二进制超过 2 GiB，请换较小的代表图。')
    dataset = inference_window(path, dataset, frozen, check)
    return dataset, weights, hdr, binary


def identity(scene, check):
    dataset, weights, header, path = scene
    binary = pin(path, check)
    require(header['stat'] == file_snapshot(header['path'], check))
    fingerprint = binary['sha256']
    # Namespace only in the usage ledger. No synthetic workspace cube or inferred specimen.
    row = source_use.image('envi:' + fingerprint, fingerprint)
    row['version'] = source_use.digest([header, binary, dataset.shape, dataset.wavelengths,
                                        dataset.metadata['scale_factor'], dataset.dtype,
                                        dataset.metadata.get('wavelength units'), weights.shape,
                                        getattr(dataset, 'bounds', None)])
    return dict(row=row, header=header, binary=binary, shape=dataset.shape, bounds=getattr(dataset, 'bounds', None),
                axis=dataset.wavelengths, units=dataset.metadata.get('wavelength units'),
                scale=dataset.metadata['scale_factor'])


def protect(db, dialogue, source):
    row = source['row']
    graph = source_use.Graph(db, [row])
    graph.protect(row)
    group = graph.group(row)
    require(not group & graph.conflicts, '原始来源或实物、批次声明冲突，请先核实。')
    csv_usage.protect_images(db, dialogue.base.data_profiles.csv_store, [row], graph)
    return graph.validation_binding(group)


def exposure(dialogue, owner, project, row, source, operation, authorize):
    def verify(db):
        authorize(db)
        draft(dialogue, owner, db, row)
        for file in (source['header'], source['binary']):
            require(file_snapshot(file['path']) == file['stat'])
        protect(db, dialogue, source)
    return source_use.Exposure(dialogue.database, project, PURPOSE, operation, [source['row']], verify)


def verify_source(db, dialogue, source, check):
    for file in (source['header'], source['binary']):
        require(file == pin(Path(file['path']), check))
    saved = db.execute('''SELECT verified,version_digest FROM image_source_use
        WHERE project_id=? AND operation=? AND cube_id=? AND purpose=?''',
        (projects.current(db), source['operation'], source['row']['cube_id'], PURPOSE)).fetchone()
    require(saved and saved[0] and saved[1] == source_use.digest(source['row']))
    return protect(db, dialogue, source)


def legacy_probe(dialogue, owner, row, sample, check):
    from .foreground_probe import suggest
    with connect_database(dialogue.database) as db:
        project, _ = draft(dialogue, owner, db, row)
    frozen = configuration(dialogue, owner, row, check, legacy=True)
    paths, excluded, signature = manifest(frozen, row, check)
    path = sample.resolve() if sample else paths[0]
    require(path in paths, '样本图必须在本次待推理原图清单内。')
    scene = open_scene(path, frozen, check)
    source = identity(scene, check)
    operation = [owner, row['revision'], frozen['binding'], 'legacy', paths.index(path)]
    access = exposure(dialogue, owner, project, row, source, operation, lambda db: None)
    access.start()
    result = suggest(frozen['config'].input, frozen['meta']['wavelengths_nm'],
                     prepared=(scene[0], path, excluded), check=check)
    current = configuration(dialogue, owner, row, check, legacy=True)
    require(current['binding'] == frozen['binding'] and manifest(current, row, check)[2] == signature)
    require(identity(open_scene(path, current, check), check) == source)
    access.finish()
    return result, source
