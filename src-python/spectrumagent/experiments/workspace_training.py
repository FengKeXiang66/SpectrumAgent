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
from spectrumagent.annotation.image_class import confirmed_cube_ids as confirmed_cube_ids
from spectrumagent.agent.workflow_rules import check_inputs, training_editable
from spectrumagent.data import DataError
from spectrumagent.api.registry import safe_name
from spectrumagent.storage import guard
from .inputs import WAVELENGTH_UNITS
from .class_order import class_key
from . import workspace_audit, workspace_evidence
from .service import save_arrays, sha256, write_json

OPEN = '使用当前已标注数据新建训练方案'


@contextmanager
def _sample_diagnostic(display_name):
    from spectrumagent.agent.llm import ABSOLUTE_FRAGMENT

    try:
        yield
    except DataError as error:
        detail = ABSOLUTE_FRAGMENT.sub('本地输入源', error.payload.detail)
        raise DataError(error.code, f'样品“{display_name}”：{detail}', workspace_sample_error=True,
                        reason_code=error.payload.context.get('reason_code', 'workspace_sample_invalid')) from error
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


def restore_selection(dialogue, record, *, training_only=False):
    """Recover the numbered image list from a managed, archived workbench snapshot."""
    from spectrumagent import projects
    from .service import read_json

    document, sources = record['document'], record['sources']
    members = [row for role in ('train', 'test') for row in document.get(role, {}).get('members', [])]
    root = (dialogue.service.paths.exports / 'workspace-training').resolve()
    members = list({row['roi_ref']: row for row in members}.values())
    masks = [Path(sources[row['roi_ref']]).resolve() for row in members]
    if not masks or any(path.parent.parent != root for path in masks):
        return []
    train_refs = {m['roi_ref'] for m in document['train']['members']}
    inventory = read_json(dialogue.service.folder(record['base_experiment_id']) / 'sources.json')
    classes = {item['label']: item['name'] for item in document['classes']}
    rows = []
    with connect_database(dialogue.database) as db:
        for number, (member, path) in enumerate(zip(members, masks), 1):
            cube = path.stem
            projects.require(db, 'cube', cube)
            source = inventory.get(str(path), {})
            digest = source.get('sha256')
            hashes = dict(source_hash=inventory[sources[member['data_ref']]]['sha256'],
                          header_hash=inventory[sources[member['header_ref']]]['sha256'])
            if training_only and member['roi_ref'] not in train_refs:
                rows.append(dict(number=number, cube_id=cube, name=safe_name(Path(sources[member['header_ref']]).stem),
                                 counts={}, roi_ref=member['roi_ref'], roi_sha256=digest, **hashes))
                continue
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
                             roi_ref=member['roi_ref'], roi_sha256=digest, **hashes))
    return rows


def _label_map(snapshot):
    with BytesIO(snapshot) as stream, np.load(stream, allow_pickle=False) as archive:
        return archive['label_map']


def prepare(dialogue, registry, sessions, owner, cube_ids, check=lambda: None, *, no_defaults=False,
            fit_only=False, authorize=None, request_id=None, refresh=None, initial=None, class_source="annotation",
            checkpoint=None, test_numbers=None, inference_numbers=None, test_usage=None, preset=None):
    """Copy confirmed raster truth, never polygon projections or processed spectra."""
    if dialogue.tasks.active(owner) or dialogue.study.has_active(owner):
        raise DataError('EXPERIMENT_BUSY', '训练或寻优正在运行，请等待结束后再建立方案。')
    cube_ids = list(dict.fromkeys(cube_ids))
    if refresh:
        ordered = [row['cube_id'] for row in refresh['document']['workspace_selection']]
        if not authorize or len(ordered)!=len(cube_ids) or set(cube_ids)!=set(ordered):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT','图片范围已变化，已保留原方案。')
        workspace_evidence.check_files(refresh, check=check)
        cube_ids = ordered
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
            dataset, _ = registry.readable(cube, raw=True, db=db)
            if class_source == 'folder':
                from spectrumagent.annotation.folders import norm
                from spectrumagent.annotation.mapping_store import expectation
                mapped = expectation(db, cube)
                matches = (mapped.get('status') == 'mapped' and mapped.get('label_id') == label
                           if mapped else norm(Path(dataset.header_path).parent.name) == norm(labels[label][0]))
                if not matches:
                    raise DataError('LABEL_MAPPING_INVALID', '原图所在文件夹与已保存的前景类别不一致，请先核对类别映射。')
            source_version = workspace_evidence.registry_version(db, cube)
            if raster.shape != dataset.shape[:2]:
                raise DataError('INVALID_LABEL_MAP', '已保存标注尺寸与原图不一致。')
            # Runtime reader bindings aren't dataclass fields. Retain metadata
            # only and release the source file before opening the next image.
            captured.append((cube, replace(dataset), snapshot, mapping, indices, doc, source_version))
            bindings[cube] = (Sources(db).head('annotation', row[4]), row[4], row[3],
                              annotation_identity(raster, mapping), file_key(dataset.header_path), file_key(dataset.data_path))
            del raster, dataset
    used = {key for key, (_, background, _) in catalog.items() if not background}
    ordered = sorted(used, key=lambda key: class_key(catalog[key][0]))
    names = [catalog[key][0] for key in ordered]
    if len(names) < 2 or len(set(names)) != len(names):
        raise DataError('INSUFFICIENT_CLASSES', '训练至少需要两个名称互异且有已保存前景像素的类别；仅创建标签不算标注。')
    class_numbers = {key: i for i, key in enumerate(ordered, 1)}
    from scipy.ndimage import find_objects, label as components

    def _supports_5x5(regions_here):
        for region_id, bounds in enumerate(find_objects(regions_here), 1):
            if bounds is None:
                continue
            r_span, c_span = bounds
            if r_span.stop - r_span.start < 5 or c_span.stop - c_span.start < 5:
                continue
            for r in range(r_span.start + 2, r_span.stop - 2, 5):
                for c in range(c_span.start + 2, c_span.stop - 2, 5):
                    if (regions_here[r - 2:r + 3, c - 2:c + 3] == region_id).all():
                        return True
        return False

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
    fit_5x5 = True
    for cube, dataset, snapshot, mapping, indices, doc, source_version in captured:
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
            if fit_5x5 and not _supports_5x5(regions_here):
                fit_5x5 = False
            regions[mask] = regions_here[mask]+offset
            truth[mask] = class_numbers[identifier]
            counts[catalog[identifier][0]] = int(mask.sum())
            offset += count
        if not counts:
            raise DataError('ANNOTATION_REQUIRED','选中范围包含没有有效前景像素的图片，未建立草稿。')
        roi = root/(cube+'.npz')
        from spectrumagent.exports.region_map import replay
        owners, region_index = replay(doc, cube, raster.shape)
        owners[truth == 0] = -1
        save_arrays(roi, region_map=regions, label_map=truth, annotation_regions=owners + 1)
        header = reference(dataset.header_path)
        member = dict(header_ref=header, data_ref=reference(dataset.data_path),
                      roi_ref=reference(roi), sample_id=header)
        members.append(member)
        header_stamp, header_hash = workspace_evidence.pin(sources[header], check)
        data_stamp, data_hash = workspace_evidence.pin(sources[member['data_ref']], check)
        roi_stamp, roi_hash = workspace_evidence.pin(roi, check)
        effective = [dict(index=int(i)+1, region_id=str(region_index[int(i)]['region_id']))
                     for i in np.unique(owners[owners >= 0])]
        summaries.append(dict(number=len(members), cube_id=cube, name=dataset.name, counts=counts,
                              roi_ref=member['roi_ref'], roi_sha256=roi_hash, regions=effective,
                              annotation_version=bindings[cube][1], annotation_sha256=bindings[cube][2],
                              source_hash=data_hash, header_hash=header_hash, registry_version=source_version,
                              stamps=dict(header=header_stamp, data=data_stamp, roi=roi_stamp)))
        unit = str(dataset.metadata.get('wavelength units', '')).lower()
        units.add(next((key for key, aliases in WAVELENGTH_UNITS.items() if unit in aliases), None))
        axes.append(np.sort(np.asarray(dataset.wavelengths, float)))
    write_json(root/'manifest.json', {'masks': {Path(sources[row['roi_ref']]).name: row['roi_sha256'] for row in summaries}})
    masks = [(row['cube_id'], file_key(sources[row['roi_ref']]), row['roi_sha256']) for row in summaries]
    default_5x5 = fit_5x5 and bool(members)
    settings = dict(kind='roi_images', members=members,
                    neighborhood=5 if default_5x5 else 1, sampling_stride=1,
                    evaluation_unit='center_pixel', quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None))
    if default_5x5:
        settings['non_overlapping'] = True
    if len(units) == 1 and None not in units:
        settings['wavelength_unit'] = next(iter(units))
    default_note = ('从已保存像素标注建立；默认 5×5 无重叠邻域取谱、无附加预处理。可在对话中修改或进行Study。'
                    if default_5x5 else
                    '从已保存像素标注建立；部分标注区域不足 5×5，已自动回退为单像元、步长 1、无附加预处理。可在对话中修改或进行Study。')
    document = dict(name='当前标注 PLS-DA', train=settings, classes=[dict(label=i, name=name) for i, name in enumerate(names, 1)],
                    class_colors={class_numbers[key]: catalog[key][2] for key in used},
                    preprocessing=[], model=dict(n_components=1, scale=False, max_iter=1000), additional_metrics=['kappa'],
                    test_usage='none' if fit_only else 'development_regression',
                    workspace_selection=summaries, mapping_version=0,
                    notes=default_note)
    if no_defaults and not (initial and initial.model):
        document.pop('preprocessing', None)
        document['model'] = {}
        document['notes'] = '仅接入用户指定的已保存标注；未替用户选择预处理或模型参数。'
    if preset:
        from .sampling_preset import configure
        if refresh or initial:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '已有训练方案，请在新对话中选择预处理。')
        configure(document, preset)
        document['notes'] = ('使用标注原图，默认 5×5 无重叠邻域取谱。'
                             if default_5x5 else '使用标注原图，部分标注区域不足 5×5，已按单像元取谱，步长 1。')
    if initial:
        document['notes'] = '使用已保存的原图区域标注。'
    if class_source == 'folder':
        document['notes'] = '原图 ROI 按文件夹分类，已核对保存的标注类别。'
    omitted = sorted({name for key, name in declared.items() if key not in used})
    if omitted:
        document['notes'] += '无前景标注像素的标签未纳入：'+'、'.join(omitted)+'。'
    if axes and len(axes[0]) >= 2 and all(np.array_equal(axis, axes[0]) for axis in axes) and np.all(np.diff(axes[0]) > 0):
        document['axis'] = dict(kind='saved_native', wavelengths=axes[0].tolist(), declared_unit=settings.get('wavelength_unit'))
    if initial:
        document = dialogue.configure_workspace(owner, document, sources, initial, check)
    # Partition the verified selection before publishing the first revision.
    # The transaction below rechecks versions, isolation and exposure history.
    if inference_numbers:
        reserve_images(document, inference_numbers, test_numbers)
    if test_numbers:
        if fit_only:
            raise DataError('INVALID_SPLIT', '仅训练定型不能同时指定测试图片。', reason_code='train_only_with_test')
        if test_usage == 'development_regression':
            document['development_only'] = True
        used = workspace_evidence.history_for_goal(dialogue.database, document, None)
        document, details, reason = image_plan(document, test_numbers, exposed=used)
        if reason:
            raise image_split_error(reason, details)
        if test_usage == 'independent_test' and not details['audit']['eligible']:
            raise DataError('INVALID_SPLIT', details['audit']['summary'] + '未满足独立测试条件，未建稿。',
                            reason_code=workspace_audit.isolation_reason(details['audit']))
    if refresh:
        # Rebuild the saved pixel masks, never the user's model or preprocessing.
        old = refresh['document'].copy()
        old.pop('workspace_audit', None)
        stable = ('cube_id','header_hash','source_hash','registry_version')
        if (not old.keys() <= document.keys() or
                any(old.get(k)!=document.get(k) for k in ('axis','classes','mapping_version')) or
                any(left.get(k)!=right.get(k) for left,right in zip(old['workspace_selection'],summaries) for k in stable) or
                [m['roi_ref'] for m in old['train']['members']] != [r['roi_ref'] for r in old['workspace_selection']]):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT','数据、分类或划分已变化，已保留原方案。请在新对话中建立训练方案。')
        document = dict(old, train=dict(old['train'],members=members), workspace_selection=summaries)
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        check()
        dialogue._check_training_change(db,owner)
        if preset and (dialogue._read(owner, db) or {}).get('document'):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '已有训练方案，请在新对话中选择预处理。')
        if authorize:
            authorize(db)
        if refresh:
            workspace_evidence.check_stamps(refresh)
            workspace_audit.refresh(document, exposed=workspace_evidence.history(db, document))
        db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id) VALUES (?)', (owner,))
        workspace_evidence.recheck(db, document)
        book = Sources(db, owner=owner)
        for cube, key, sha in masks:
            projects.require(db, 'cube', cube)
            workspace_roi(book, root.name, cube, bindings[cube], key, sha)
        db.execute("UPDATE experiment_dialogue SET document_json=?,sources_json=?,revision=revision+1,active=1,"
                   "reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL,run_status='idle',experiment_id=NULL,"
                   "previous_document_json=NULL,base_experiment_id=NULL WHERE session_id=?",
                   (json.dumps(document, ensure_ascii=False), json.dumps(sources, ensure_ascii=False), owner))
        dialogue.clear_confirmation(db, owner, ('experiment', 'study'))
        if checkpoint:
            checkpoint(db, dialogue._read(owner, db)['revision'])
        elif request_id:
            db.execute("""UPDATE agent_request_progress SET phase='draft', revision=(
                SELECT revision FROM experiment_dialogue WHERE session_id=?)
                WHERE session_id=? AND request_id=?""",(owner,owner,request_id))
    return document


def snapshot_regions(record, row):
    ref = row["roi_ref"]
    return read_snapshot(Path(record['sources'][ref]), row['roi_sha256'])


def read_snapshot(path, digest):
    if sha256(path) != digest:
        raise DataError('ANNOTATION_SNAPSHOT_CHANGED', '已保存的区域副本发生变化，请重新建立方案。')
    with np.load(path, allow_pickle=False) as archive:
        if 'annotation_regions' not in archive:
            raise DataError('REGION_SNAPSHOT_REQUIRED', '旧方案未保存标注区域编号，请用当前已保存标注重新建立训练方案。')
        regions = archive['annotation_regions']
        if not np.array_equal(regions > 0, archive['label_map'] > 0):
            raise DataError('INVALID_SPLIT', '标注区域与已保存像元不一致，请重新核对标注。', reason_code='region_snapshot_stale')
    return regions


def _region_plan(record, rows, fraction, seed):
    rng = np.random.default_rng(seed)
    plans = {}
    for row in rows:
        ref = row['roi_ref']
        regions = snapshot_regions(record, row)
        ids = np.unique(regions[regions > 0])
        if len(ids) < 2:
            raise DataError('REGION_COUNT_INSUFFICIENT', '图内划分要求每张图至少有两个有效标注区域。')
        count = min(len(ids)-1, max(1, int(len(ids)*fraction + .5)))
        plans[ref] = dict(test_ids=sorted(rng.choice(ids, count, replace=False).tolist()),
                          fraction=fraction, seed=seed, total=len(ids))
    return plans


def region_holdout(document):
    """Only paired, complementary selectors can share image paths in Study."""
    train, test = ((document.get(role) or {}).get('members', []) for role in ('train', 'test'))
    if not any(m.get('region_split') for m in train + test):
        return False
    if document.get('test_usage') == 'none' and not test:
        if (not train or len({m['header_ref'] for m in train}) != len(train)
                or any(not m.get('region_split') or m['region_split']['role'] != 'train' for m in train)):
            raise DataError('INVALID_SPLIT', '图内留出训练侧清单无效，请重新划分。', reason_code='region_training_list_invalid')
        return True
    if (not train or len(train) != len(test) or len({m['header_ref'] for m in train}) != len(train)
            or document.get('test_usage') != 'development_regression'
            or any(not m.get('region_split') or m['region_split']['role'] != 'train'
                   or {**m, 'region_split': {**m['region_split'], 'role': 'test'}} != other
                   for m, other in zip(train, test))):
        raise DataError('INVALID_SPLIT', '图内留出须使用配套的训练与测试区域清单，不能声明为独立测试。',
                        reason_code='region_holdout_not_independent')
    return True


def reserve_images(document, numbers, test_numbers):
    """Remove reserved whole images from the working set before any file checks or training."""
    if region_holdout(document):
        raise DataError('INVALID_SPLIT', '当前为图内区域划分，请先切换到整图划分再指定仅推理图片。',
                        reason_code='region_split_switch_to_image_first')
    reserved = set(numbers)
    old = {r['number']: r for r in document.get('inference_reserve', [])}
    rows = {r['number']: r for r in document['workspace_selection']}
    if len(reserved) != len(numbers) or not reserved <= rows.keys() | old.keys():
        raise DataError('INVALID_SPLIT', '仅推理图片编号重复或超出当前方案范围。', reason_code='inference_numbers_invalid')
    if reserved.intersection(test_numbers or []):
        raise DataError('INVALID_SPLIT', '同一张图片不能同时用于测试和仅推理。', reason_code='reserve_test_overlap')
    if reserved == old.keys() and (test_numbers != [] or not document.get('test')):
        return
    members = workspace_audit.members(document)
    test_refs = {m['roi_ref'] for m in (document.get('test') or {}).get('members', [])}
    for number in old.keys() - reserved:
        row = old.pop(number)
        if 'member' not in row:
            raise DataError('INVALID_SPLIT', '归档仅保留推理清单，需另选图片建新方案才能把原留出图片用于训练。',
                            reason_code='reserve_archive_readonly')
        members[row['roi_ref']] = row.pop('member')
        rows[number] = row
    for number in reserved - old.keys():
        row = rows.pop(number)
        if not all(row.get(k) for k in ('header_hash', 'source_hash', 'registry_version')):
            raise DataError('INVALID_SPLIT', '旧方案缺少原图校验信息，请另选图片建新方案再预留推理图片。',
                            reason_code='reserve_missing_provenance')
        old[number] = dict(row, member=members[row['roi_ref']])
    active = [rows[n] for n in sorted(rows)]
    tests = set(test_numbers) if test_numbers is not None else {
        r['number'] for r in active if r['roi_ref'] in test_refs}
    if not active or not rows.keys() - tests:
        raise DataError('INVALID_SPLIT', '请至少保留一张训练图片。', reason_code='training_images_required')
    labels = {name for r in active if r['number'] not in tests for name in r['counts']}
    if missing := {c['name'] for c in document['classes']} - labels:
        raise DataError('INVALID_SPLIT', '训练集缺少类别：' + '、'.join(sorted(missing)) + '。请保留对应训练图片。',
                        reason_code='split_class_coverage_missing')
    document['workspace_selection'] = active
    if old:
        document['inference_reserve'] = [old[n] for n in sorted(old)]
    else:
        document.pop('inference_reserve', None)
    document.pop('study_selection', None)
    document.pop('split_seed', None)
    for role in ('train', 'test'):
        if not document.get(role):
            continue
        # A simultaneous test_numbers update is partitioned by image_plan below.
        keep = [members[r['roi_ref']] for r in active
                if (test_numbers != [] and r['roi_ref'] in test_refs) == (role == 'test')]
        if role == 'test' and not keep:
            document.pop('test')
        else:
            document[role]['members'] = keep


def image_split_error(reason, details):
    """Identify audit failures without exposing the local report to the model."""
    if not details['requested'] or not set(details['requested']) < set(details['available']):
        key = 'image_selection_invalid'
    elif details.get('missing', {}).get('train'):
        key = 'split_class_coverage_missing'
    else:
        key = workspace_audit.isolation_reason(details['audit'])
    return DataError('INVALID_SPLIT', reason, reason_code=key)


def image_plan(document, test_numbers, *, goal=None, exposed=()):
    """Calculate both sides from the same immutable numbered selection."""
    rows = document['workspace_selection']
    numbers = {r['number'] for r in rows}
    refs = {r['roi_ref']: r['number'] for r in rows}
    shared = region_holdout(document)
    try:
        current = {role: [refs[m['roi_ref']] for m in (document.get(role) or {}).get('members', [])]
                   for role in ('train', 'test')}
    except KeyError:
        raise DataError('INVALID_SPLIT', '草稿中有清单外的图片，请重新接入已保存标注。', reason_code='workspace_members_changed') from None
    members = current['train'] + current['test']
    if (len(numbers) != len(rows) or len(refs) != len(rows) or set(members) != numbers
            or len(members) != len(rows) * (2 if shared and current['test'] else 1)):
        raise DataError('INVALID_SPLIT', '图片清单与训练来源不一致，请重新接入已保存标注。', reason_code='workspace_members_changed')
    selected = set(test_numbers)
    classes = {c['name'] for c in document['classes']}
    details = dict(available=sorted(numbers), current=current, shared=shared,
                   classes=sorted(classes), requested=sorted(selected))
    if not selected:
        return None, details, '测试集为空，请至少选择一张测试图片，并保留训练图片。'
    if unknown := selected - numbers:
        return None, details, '图片编号超出清单：' + '、'.join(map(str, sorted(unknown)[:12])) + '。请按有效编号重新选择。'
    sides = {'train': numbers - selected, 'test': selected}
    coverage = {role: {name for r in rows if r['number'] in chosen
                       for name, count in r['counts'].items() if count > 0}
                for role, chosen in sides.items()}
    missing = {role: sorted(classes - names) for role, names in coverage.items()}
    previous = set(current['test'])
    details.update(proposed={k: sorted(v) for k, v in sides.items()},
                   covered={k: sorted(v) for k, v in coverage.items()}, missing=missing,
                   added=sorted(selected - previous), removed=sorted(previous - selected))
    if not sides['train']:
        return None, details, '不能将全部图片用于测试，请为每个类别保留训练图片。'
    candidate = _partition(document, selected, {})
    candidate['isolation_goal'] = goal or document.get('isolation_goal', 'object')
    report = workspace_audit.refresh(candidate, exposed=exposed)
    details['audit'] = report
    if report['blocked']:
        details['alternatives'] = workspace_audit.alternatives(candidate, report, selected)
    if missing['train']:
        return None, details, '训练集缺少类别：' + '、'.join(missing['train'][:10]) + '。请将对应类别的图片留在训练集。'
    if report['blocked']:
        return None, details, report['summary']
    return candidate, details, ''


def _touching_edges(regions, test_ids):
    # Count actual adjacent foreground pixel pairs across different roles (4-connectivity).
    held = np.isin(regions, test_ids)
    count = 0
    for axis in (0, 1):
        mask = np.moveaxis(regions > 0, axis, 0)
        test = np.moveaxis(held, axis, 0)
        count += int(np.count_nonzero(mask[1:] & mask[:-1] & (test[1:] != test[:-1])))
    return count


def _partition(original, selected, plans, *, no_test=False):
    document = deepcopy(original)
    members = {item['roi_ref']: item for role in ('train', 'test')
               for item in (document.get(role) or {}).get('members', [])}
    document.pop('split_seed', None)
    document.pop('study_selection', None)
    if plans:
        document['isolation_goal'] = 'object'
    roles = (('train', False),) if (plans and no_test) else (('train', False), ('test', True))
    for role, is_test in roles:
        spec = deepcopy(original.get(role) or original['train'])
        spec['members'] = []
        for item in document['workspace_selection']:
            ref = item['roi_ref']
            item.pop('touching_edges', None)
            member = members[ref].copy()
            member.pop('region_split', None)
            if plans:
                member['region_split'] = dict(plans[ref], role=role)
            elif (item['number'] in selected) != is_test:
                continue
            spec['members'].append(member)
        if is_test:
            spec.pop('max_per_class', None)
        document[role] = spec
    if plans and no_test:
        document['test'] = None
        document['test_usage'] = 'none'
    return document


def split(dialogue, owner, test_numbers=None, *, region_test_fraction=None, seed=42, spatial_id=None, goal=None, authorize=None, checkpoint=None):
    original = dialogue._read(owner)
    record = dialogue.focused_training(owner, original)
    if dialogue.tasks.active(owner) or dialogue.study.has_active(owner) or (record and record['run_status'] == 'running'):
        raise DataError('EXPERIMENT_BUSY', '训练或寻优正在运行，暂不能修改划分。')
    if record is not original and not record['document'].get('workspace_selection'):
        record['document']['workspace_selection'] = restore_selection(dialogue, record)
    if not training_editable(record) or not record['document'].get('workspace_selection'):
        raise DataError('INVALID_SPLIT', '当前草稿没有工作台图片清单，请先接入已保存标注。', reason_code='workspace_images_required')
    selected = set(test_numbers or [])
    files = workspace_evidence.check_files(record, trust_unchanged_stamps=True)
    source_doc = workspace_evidence.legacy_sources(record['document'], record['sources'], files)
    rows = source_doc['workspace_selection']
    plans = {}
    if spatial_id:
        from .spatial_split import latest, partition
        if record is not original or not record['active']:
            raise DataError('INVALID_SPLIT', '训练方案已切换，请重新预览。', reason_code='spatial_preview_stale')
        card = latest(dialogue, owner, record['revision'], spatial_id)
        settings = json.loads(card['spatial_json'])
        for item in rows:
            plan, _ = partition(record, item, settings)
            if not 0 < len(plan['test_ids']) < plan['total']:
                raise DataError('INVALID_SPLIT', '每幅图须同时有训练和测试区域。', reason_code='spatial_empty_side')
            plans[item['roi_ref']] = plan
    elif region_test_fraction is not None:
        plans = _region_plan(record, rows, region_test_fraction, seed)
    no_test = bool(plans and source_doc.get('test_usage') == 'none')
    if plans:
        covered = {name for item in rows for name in item['counts']}
        missing = {item['name'] for item in record['document']['classes']} - covered
        if missing:
            raise DataError('INVALID_SPLIT', '该划分的训练集缺少类别：'+'、'.join(sorted(missing))+'。请调整测试图片。',
                            reason_code='split_class_coverage_missing')
        document = _partition(source_doc, set(), plans, no_test=no_test)
        for row in document['workspace_selection']:
            row['touching_edges'] = _touching_edges(snapshot_regions(record, row), plans[row['roi_ref']]['test_ids'])
    else:
        used = workspace_evidence.history_for_goal(dialogue.database, source_doc, goal)
        document, details, reason = image_plan(source_doc, selected, goal=goal, exposed=used)
        if (document and details['audit']['band_tuned']
                and source_doc.get('test_usage') == 'independent_test'
                and not source_doc.get('development_only')):
            raise DataError('INVALID_SPLIT', details['audit']['summary'] + '原方案为独立测试，请先明确改为开发验证用途或另选未参与开发的测试图片。',
                            split_reason='downgrade')
        if reason:
            if details.get('alternatives'):
                reason += '请先预览，核对冲突组和可选的测试图片。'
            raise image_split_error(reason, details)

    # Refreshed audit metadata alone is not an edit to a reopened split.
    if (record['document'].get('resume_pending_revision') == record['revision']
            and all(document.get(k) == source_doc.get(k) for k in ('train', 'test'))
            and document.get('isolation_goal', 'object') == source_doc.get('isolation_goal', 'object')):
        raise DataError('INVALID_SPLIT', '划分未变化，请调整分界线或测试集。', reason_code='spatial_unchanged')

    def verify(db):
        if authorize:
            authorize(db)
        from .inputs import file_snapshot
        if any(file_snapshot(path) != stamp for path, (stamp, _) in files.items()):
            raise DataError('EXPERIMENT_INPUT_CHANGED', workspace_evidence.CHANGED)

    saved = save_split(dialogue, owner, original, record, document, verify=verify, checkpoint=checkpoint)
    receipt = dict(revision=saved['revision'], draft_changed=saved != original)
    if plans:
        if no_test:
            return dict(**receipt, training_count=len(rows), test_count=0,
                        held_out_regions=sum(len(p['test_ids']) for p in plans.values()),
                        training_regions=sum(p['total']-len(p['test_ids']) for p in plans.values()),
                        no_test=True)
        return dict(**receipt, training_count=len(rows), test_count=len(rows),
                    test_regions=sum(len(p['test_ids']) for p in plans.values()),
                    training_regions=sum(p['total']-len(p['test_ids']) for p in plans.values()))
    return {**receipt, 'training_count': len(rows)-len(selected), 'test_count': len(selected)}


def save_split(dialogue, owner, original, record, document, *, verify=None, checkpoint=None):
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        if verify:
            verify(db)
        dialogue._check_training_change(db, owner)
        if dialogue._read(owner, db) != original:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请重新预览。')
        workspace_evidence.check_versions(db, document)
        expected = document.get('workspace_audit') or {}
        independent = document.get('test_usage') == 'independent_test'
        report = workspace_audit.refresh(document, exposed=workspace_evidence.history(db, document))
        if (independent and report['band_tuned'] or
                expected.get('use_binding') and expected['use_binding'] != report['use_binding']
                and document.get('mapping_version') == record['document'].get('mapping_version')
                and not report['shared']):
            raise DataError('INVALID_SPLIT', '用途或分组已变化，请重新预览。' + report['summary'],
                            reason_code='test_eligibility_changed')
        if report['blocked'] and document.get('mapping_version') == record['document'].get('mapping_version'):
            raise DataError('INVALID_SPLIT', report['summary'], reason_code=workspace_audit.isolation_reason(report))
        if record is original and document == original['document']:
            return original
        document.pop('resume_pending_revision', None)
        if record is not original:
            dialogue._save_resumed_training(db, owner, original, record)
        dialogue.persist_edit(db, owner, record, document)

        saved = dialogue._read(owner, db)
        if checkpoint:
            checkpoint(db, saved['revision'])
        return saved


def sides(document, sources):
    return {title: [dict(hdr=sources[m['header_ref']], img=sources[m['data_ref']]) for m in document[role]['members']]
            for role, title in (('train', '训练'), ('test', '测试')) if document.get(role, {}).get('members')}
