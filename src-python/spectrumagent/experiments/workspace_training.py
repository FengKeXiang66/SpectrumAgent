"""Bridge saved pixel annotations to the shared experiment/Study pipeline."""
from copy import deepcopy
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent.annotation import image_class
from spectrumagent.agent.workflow_rules import check_inputs
from spectrumagent.data import DataError
from spectrumagent.api.registry import safe_name
from spectrumagent.projects import current as current_project
from spectrumagent.storage import guard
from .inputs import WAVELENGTH_UNITS
from .service import save_arrays, sha256, write_json

OPEN = '使用当前已标注数据新建训练方案'


def confirmed_cube_ids(db):
    return [row[0] for row in db.execute(
        'SELECT c.cube_id FROM annotation_confirmation_state c '
        'JOIN dataset_registry r ON r.id=c.cube_id '
        'JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision '
        'JOIN annotation_version v ON v.id=c.annotation_version_id '
        'WHERE r.project_id=? AND v.labeled_pixels>0 AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id) ORDER BY r.rowid', (current_project(db),))
        if image_class.eligible(db, row[0])]


@contextmanager
def _sample_diagnostic(display_name):
    from spectrumagent.agent.llm import ABSOLUTE_FRAGMENT

    try:
        yield
    except DataError as error:
        detail = ABSOLUTE_FRAGMENT.sub('本地输入源', error.payload.detail)
        raise DataError(error.code, f'样品“{display_name}”：{detail}', workspace_sample_error=True) from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise DataError('INVALID_LABEL_MAP', f'样品“{display_name}”：已保存标注无法读取，请重新保存标注。',
                        workspace_sample_error=True) from error


def verified_output(path, digest):
    """Recognize managed masks without registering app output as external data."""
    try:
        identifier = str(UUID(path.parent.name))
        record = json.loads((path.parent/'manifest.json').read_text('utf-8'))
        if identifier == path.parent.name and record['masks'][path.name] == digest:
            return identifier
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise DataError('ANNOTATION_SNAPSHOT_CHANGED', '训练区域副本与生成记录不一致，请重新建立训练方案。')


def restore_selection(dialogue, record):
    """Recover the numbered image list from a managed, archived workbench snapshot."""
    from spectrumagent import projects
    from .service import read_json

    document, sources = record['document'], record['sources']
    members = [row for role in ('train', 'test') for row in document.get(role, {}).get('members', [])]
    root = (dialogue.service.paths.exports / 'workspace-training').resolve()
    masks = [Path(sources[row['roi_ref']]).resolve() for row in members]
    if not masks or any(path.parent.parent != root for path in masks):
        return []
    inventory = read_json(dialogue.service.folder(record['base_experiment_id']) / 'sources.json')
    classes = {item['label']: item['name'] for item in document['classes']}
    rows = []
    with connect_database(dialogue.database) as db:
        for number, (member, path) in enumerate(zip(members, masks), 1):
            cube = path.stem
            projects.require(db, 'cube', cube)
            source = inventory.get(str(path), {})
            digest = source.get('sha256')
            with _sample_diagnostic(safe_name(Path(sources[member['header_ref']]).stem)):
                if not digest or sha256(path) != digest:
                    raise DataError('ANNOTATION_SNAPSHOT_CHANGED', '归档中的标注副本已变化，请用当前标注重新建立方案。')
                verified_output(path, digest)
                with np.load(path, allow_pickle=False) as data:
                    labels, counts = np.unique(data['label_map'], return_counts=True)
                    if len(np.unique(data['label_map'][data['region_map'] > 0])) != 1:
                        raise DataError('ANNOTATION_NOT_TRAINABLE', '该归档含有不符合一图一类的标注，仅供回看。')
            rows.append(dict(number=number, cube_id=cube, name=safe_name(Path(sources[member['header_ref']]).stem),
                             counts={classes[label]: int(count) for label, count in zip(labels, counts) if label in classes},
                             roi_ref=member['roi_ref'], roi_sha256=digest))
    return rows


def _label_map(snapshot):
    with BytesIO(snapshot) as stream, np.load(stream, allow_pickle=False) as archive:
        return archive['label_map']


def prepare(dialogue, registry, sessions, owner, cube_ids, check=lambda: None, *, no_defaults=False):
    """Copy confirmed raster truth, never polygon projections or processed spectra."""
    if dialogue.tasks.active(owner) or dialogue.study.has_active(owner):
        raise DataError('EXPERIMENT_BUSY', '训练或寻优正在运行，请等待结束后再建立方案。')
    cube_ids = list(dict.fromkeys(cube_ids))
    missing, _ = check_inputs('training', 'workspace', images=bool(cube_ids))
    if missing:
        raise DataError('ANNOTATION_REQUIRED', '请先保存至少一张图片的区域标注。')
    captured, catalog, declared = [], {}, {}
    from spectrumagent.provenance import Sources
    from spectrumagent.preprocess.recipes import annotation_identity
    from .sources import workspace_roi, file_key
    bindings = {}
    from spectrumagent import projects
    with connect_database(dialogue.database) as db:
        for cube in cube_ids:
            projects.require(db, 'cube', cube)
    names_by_id = registry.display_names()
    for cube in cube_ids:
        check()
        lease = sessions.resources.lease(cube, required=False) if sessions.resources else nullcontext()
        with _sample_diagnostic(safe_name(names_by_id.get(cube))), lease, sessions._lock, connect_database(dialogue.database) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT v.snapshot_ref,c.draft_revision,d.revision,c.document_sha256,v.id FROM annotation_confirmation_state c '
                'JOIN annotation_version v ON v.id=c.annotation_version_id '
                'JOIN annotation_draft d ON d.cube_id=c.cube_id WHERE c.cube_id=? '
                'AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)', (cube,)).fetchone()
            missing, _ = check_inputs('training', 'workspace', images=True,
                                      annotation_version=bool(row and row[1] == row[2]))
            if missing:
                raise DataError('ANNOTATION_REQUIRED', '选中的图片有未保存的标注，请保存后重新建立训练方案。')
            base = sessions.paths.snapshots.resolve()
            folder = (base / row[0]).resolve()
            if not folder.is_relative_to(base):
                raise DataError('INVALID_SNAPSHOT_REF', '标注快照位置非法。')
            # Pin the exact saved bytes under the lease. Holding every decoded
            # raster and its image reader would scale with all selected pixels.
            snapshot = (folder/'label_map.npz').read_bytes()
            raster = _label_map(snapshot)
            mapping = json.loads((folder/'label_index.json').read_text('utf-8'))
            from spectrumagent.annotation.confirmation import digest as document_digest
            label = image_class.training_target(db, cube)
            doc = json.loads((folder/'annotation.json').read_text('utf-8'))
            if document_digest(doc) != row[3] or image_class.document_target(db, cube, doc) != label:
                raise DataError('ANNOTATION_SNAPSHOT_CHANGED', '已保存的标注文档或类别发生变化，请核对。')
            image_class.validate_map(raster, mapping, label, doc)
            labels = {r[0]: (r[1], bool(r[2]), r[3]) for r in db.execute('SELECT id,name,is_background,color_hex FROM label WHERE project_id=? AND deleted_at IS NULL', (projects.current(db),))}
            declared.update({key: labels[key][0] for key in mapping.values() if key in labels and not labels[key][1]})
            indices = np.unique(raster[raster >= 0])
            for index in indices:
                identifier = mapping[str(int(index))]
                if identifier not in labels:
                    raise DataError('LABEL_MAPPING_INVALID', '已保存标注引用的类别不存在，请核对后重新保存。')
                catalog[identifier] = labels[identifier]
            dataset, _ = registry.readable(cube, raw=True)
            if raster.shape != dataset.shape[:2]:
                raise DataError('INVALID_LABEL_MAP', '已保存标注尺寸与原图不一致。')
            # Runtime reader bindings aren't dataclass fields. Retain metadata
            # only and release the source file before opening the next image.
            captured.append((cube, replace(dataset), snapshot, mapping, indices))
            bindings[cube] = (Sources(db).head('annotation', row[4]), row[4], row[3],
                              annotation_identity(raster, mapping), file_key(dataset.header_path), file_key(dataset.data_path))
            del raster, dataset
    used = {key for key, (_, background, _) in catalog.items() if not background}
    names = [catalog[key][0] for key in sorted(used)]
    if len(names) < 2 or len(set(names)) != len(names):
        raise DataError('INSUFFICIENT_CLASSES', '训练至少需要两个名称互异且有已保存前景像素的类别；仅创建标签不算标注。')
    class_numbers = {key: i for i, key in enumerate(sorted(used), 1)}
    from scipy.ndimage import label as components

    sources, source_refs, members, summaries = {}, {}, [], []
    def reference(path):
        text = str(Path(path).resolve())
        ref = source_refs.get(text)
        if ref is None:
            ref = 'S'+str(len(sources)+1)
            sources[ref] = text
            source_refs[text] = ref
        return ref
    root = dialogue.service.paths.exports/'workspace-training'/str(uuid4())
    guard.mkdir(root, parents=True)
    axes, units = [], set()
    for cube, dataset, snapshot, mapping, indices in captured:
        check()
        raster = _label_map(snapshot)
        regions = np.zeros(raster.shape, np.int32)
        truth = np.zeros(raster.shape, np.int64)
        offset, counts = 0, {}
        for old in indices:
            identifier = mapping[str(int(old))]
            if identifier not in class_numbers:
                continue
            mask = raster == old
            regions_here, count = components(mask)
            regions[mask] = regions_here[mask]+offset
            truth[mask] = class_numbers[identifier]
            counts[catalog[identifier][0]] = int(mask.sum())
            offset += count
        if not counts:
            continue
        roi = root/(cube+'.npz')
        save_arrays(roi, region_map=regions, label_map=truth)
        header = reference(dataset.header_path)
        member = dict(header_ref=header, data_ref=reference(dataset.data_path),
                      roi_ref=reference(roi), sample_id=header)
        members.append(member)
        summaries.append(dict(number=len(members), cube_id=cube, name=dataset.name, counts=counts,
                              roi_ref=member['roi_ref'], roi_sha256=sha256(roi)))
        unit = str(dataset.metadata.get('wavelength units', '')).lower()
        units.add(next((key for key, aliases in WAVELENGTH_UNITS.items() if unit in aliases), None))
        axes.append(np.sort(np.asarray(dataset.wavelengths, float)))
    write_json(root/'manifest.json', {'masks': {Path(sources[row['roi_ref']]).name: row['roi_sha256'] for row in summaries}})
    masks = [(row['cube_id'], file_key(sources[row['roi_ref']]), row['roi_sha256']) for row in summaries]
    settings = dict(kind='roi_images', members=members, neighborhood=1, sampling_stride=1,
                    evaluation_unit='center_pixel', quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None))
    if len(units) == 1 and None not in units:
        settings['wavelength_unit'] = next(iter(units))
    document = dict(name='当前标注 PLS-DA', train=settings, classes=[dict(label=i, name=name) for i, name in enumerate(names, 1)],
                    class_colors={class_numbers[key]: catalog[key][2] for key in used},
                    preprocessing=[], model=dict(n_components=1, scale=False, max_iter=1000), additional_metrics=['kappa'],
                    test_usage='independent_test', workspace_selection=summaries,
                    notes='从已保存像素标注建立；默认单像元、步长1、无附加预处理。可在对话中修改或进行Study；实物分组未知。')
    if no_defaults:
        document.pop('preprocessing', None)
        document['model'] = {}
        document['notes'] = '仅接入用户指定的已保存标注；未替用户选择预处理或模型参数。'
    omitted = sorted({name for key, name in declared.items() if key not in used})
    if omitted:
        document['notes'] += '无前景标注像素的标签未纳入：'+'、'.join(omitted)+'。'
    if axes and len(axes[0]) >= 2 and all(np.array_equal(axis, axes[0]) for axis in axes) and np.all(np.diff(axes[0]) > 0):
        document['axis'] = dict(kind='saved_native', wavelengths=axes[0].tolist(), declared_unit=settings.get('wavelength_unit'))
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id) VALUES (?)', (owner,))
        book = Sources(db, owner=owner)
        for cube, key, sha in masks:
            projects.require(db, 'cube', cube)
            workspace_roi(book, root.name, cube, bindings[cube], key, sha)
        db.execute("UPDATE experiment_dialogue SET document_json=?,sources_json=?,revision=revision+1,active=1,"
                   "reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL,run_status='idle',experiment_id=NULL,"
                   "previous_document_json=NULL,base_experiment_id=NULL WHERE session_id=?",
                   (json.dumps(document, ensure_ascii=False), json.dumps(sources, ensure_ascii=False), owner))
        dialogue.clear_confirmation(db, owner, ('experiment', 'study'))
    return document


def split(dialogue, owner, test_numbers):
    original = dialogue._read(owner)
    record = dialogue.focused_training(owner, original)
    if dialogue.tasks.active(owner) or dialogue.study.has_active(owner):
        raise DataError('EXPERIMENT_BUSY', '训练或寻优正在运行，暂不能修改划分。')
    if record is not original:
        record['document']['workspace_selection'] = restore_selection(dialogue, record)
    if not record or not record['document'].get('workspace_selection'):
        raise DataError('INVALID_SPLIT', '当前草稿没有工作台图片清单，请先接入已保存标注。')
    selected = set(test_numbers)
    document = deepcopy(record['document'])
    members = {item['roi_ref']: item for role in ('train', 'test') for item in document.get(role, {}).get('members', [])}
    rows = document['workspace_selection']
    if not selected or not selected < {r['number'] for r in rows}:
        raise DataError('INVALID_SPLIT', '请指定清单中部分图片作为测试集，其余保留训练，例如“将第2、4张设为测试”。')
    covered = {name for item in rows if item['number'] not in selected for name in item['counts']}
    missing = {item['name'] for item in document['classes']} - covered
    if missing:
        raise DataError('INVALID_SPLIT', '该划分的训练集缺少类别：'+'、'.join(sorted(missing))+'。请调整测试图片。')
    for role, is_test in (('train', False), ('test', True)):
        spec = deepcopy(document['train'])
        spec['members'] = [members[r['roi_ref']] for r in rows if (r['number'] in selected) == is_test]
        if is_test:
            spec.pop('max_per_class', None)
        document[role] = spec
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        if record is not original:
            dialogue._save_resumed_training(db, owner, original, record)
        updated = db.execute("UPDATE experiment_dialogue SET document_json=?,revision=revision+1,reviewed_revision=NULL,"
            "review_turn=NULL,review_sources_json=NULL,previous_document_json=?,active=1 "
            "WHERE session_id=? AND revision=? AND run_status='idle'",
            (json.dumps(document, ensure_ascii=False), json.dumps(record['document'], ensure_ascii=False),
             owner, record['revision']))
        if not updated.rowcount:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请读取当前方案后再划分。')
        dialogue.clear_confirmation(db, owner, ('experiment', 'study'))
    return {'training_count': len(rows)-len(selected), 'test_count': len(selected)}


def sides(document, sources):
    return {title: [dict(hdr=sources[m['header_ref']], img=sources[m['data_ref']]) for m in document[role]['members']]
            for role, title in (('train', '训练'), ('test', '测试')) if document.get(role, {}).get('members')}
