"""Recover one ordered workspace regression from its actual inputs. Read only."""
import json
import os
from pathlib import Path

import numpy as np

from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.exports import snapshots
from spectrumagent.exports.common import safe_path
from spectrumagent.impact import assess_product
from spectrumagent.modeling.regression import PROTOCOL, check_provenance
from spectrumagent.preprocess.drafts import assert_available
from spectrumagent.preprocess.recipes import (annotation_identity, input_fingerprint,
                                             pipeline_identity, RECIPE_HASH_ALGORITHM)
from spectrumagent.preprocess.references import registered_run
from spectrumagent.preprocess.run import file_sha256
from spectrumagent.provenance import digest, ref
from spectrumagent.review_sources import _input
from .regression_plan import FIELDS, PlanPatch


def require(ok, message='归档成员或参数无法核对，请重新选择原始输入'):
    if not ok:
        raise DataError('REBUILD_INCOMPLETE', message)


def source_stamp(db, run):
    projects.require(db, 'training', run)
    row = db.execute("""SELECT cube_ids,annotation_version_ids,preprocess_run_ids,
        target_schema_id,model_params,cv_strategy,cv_folds,seed FROM training_run
        WHERE id=? AND status='succeeded' AND task='regression' AND split_strategy='ks'
        AND model_family='pls'""", (run,)).fetchone()
    require(row, '仅可从本项目成功的工作台 KS 回归训练建立方案')
    artifacts = db.execute("""SELECT kind,relative_path,sha256 FROM model_artifact
        WHERE run_id=? AND kind IN ('calibration','split','replay','predictions') ORDER BY kind""",
        (run,)).fetchall()
    return tuple(row), digest([tuple(row), list(map(tuple, artifacts))])


def definition(book, schema):
    row = book.db.execute("""SELECT project_id,tree_path,name,unit,config FROM label_schema
        WHERE id=? AND field_type='continuous' AND project_id=?""", (schema, book.project)).fetchone()
    require(row, '请重新选择项目内的连续量字段')
    return digest(tuple(row)), row[2]


def recover(plans, book, run):
    row, stamp = source_stamp(book.db, run)
    cubes, annotations, runs = map(json.loads, row[:3])
    schema, raw, cv, folds, seed = row[3:]
    definition_hash, name = definition(book, schema)
    params = json.loads(raw)
    def archived(kind, name):
        try:
            return plans.training.artifact(run,kind)
        except (DataError,OSError,ValueError):
            raise DataError('REBUILD_INCOMPLETE',name+'缺失或摘要不一致，请重新选择原始输入') from None

    snapshot = archived('calibration','训练快照')
    split = archived('split','划分归档')
    replay = archived('replay','逐样品输入归档')
    predictions = archived('predictions','训练与留出评价归档')
    check_provenance(snapshot)
    calibration = book.db.execute("SELECT sha256 FROM model_artifact WHERE run_id=? AND kind='calibration'",
                                  (run,)).fetchone()
    require(calibration and params.get('calibration_sha256') == calibration[0], '缺少可信训练快照')
    train, test = split['train_cube_ids'], split['test_cube_ids']
    require(snapshot['training_run_id'] == run and snapshot['origin'] == 'training_snapshot'
            and PROTOCOL == snapshot['training_protocol'] == split['training_protocol'] == params['training_protocol']
            and train == params['train_cube_ids'] == snapshot['fit_sample_ids'] and test == params['test_cube_ids']
            and sorted(train + test) == sorted(cubes) and len(set(cubes)) == len(cubes)
            and 4 <= len(cubes) <= 256 and cubes == replay['cube_ids'] and runs == replay['preprocess_run_ids']
            and len(set(runs)) == len(runs) == len(cubes) and annotations == params['annotation_version_ids']
            and cv == split['cv_strategy'] and folds == len(split['inner_folds']) and seed == split['seed']
            and split['test_ratio'] == params['test_ratio'] and split['split_input'] == 'raw_sample_mean')
    positions = {cube:i for i,cube in enumerate(cubes)}
    fitted = snapshot['provenance']
    require(train and test and fitted['source_preprocess_run_ids']==[runs[positions[c]] for c in train]
            and fitted['source_input_fingerprints']==[replay['members'][positions[c]]['input_fingerprint'] for c in train]
            and snapshot['recipe_version_ids']==sorted({m['recipe_version_id'] for m in replay['members']}))
    doc = dict(target_schema_id=schema, preprocess_run_ids=runs, split_strategy='ks',
               test_ratio=split['test_ratio'], cv_strategy=cv, seed=seed)
    if cv == 'kfold':
        doc['cv_folds'] = folds
    reviewed = snapshot.get('reviewed_plan')
    require(reviewed == params.get('reviewed_plan'))
    if reviewed:
        source = reviewed['document']
        require(all(source.get(k) == v for k,v in doc.items()))
        doc.update({k:source[k] for k in FIELDS if k in source and (source[k] is not None or k=='n_components')})
    PlanPatch.model_validate(dict(expected_revision=0, **doc))

    uses = [{} for _ in cubes]
    indexed = book.ready and book.db.execute("""SELECT 1 FROM source_identity
        WHERE project_id=? AND kind='training' AND object_id=? AND version=?""",(book.project,run,run)).fetchone()
    offset = 0
    while True:
        page = book.upstream(ref('training', run), limit=64, offset=offset)
        for use in page.items:
            if use.role == 'claim':
                continue
            require(0 <= use.member < len(cubes) and use.role not in uses[use.member])
            uses[use.member][use.role] = use.source
        if not page.more:
            break
        offset += 64

    members = []
    for i, (cube, ann, old, meta, y, prediction, hashes, links) in enumerate(zip(
            cubes, annotations, runs, replay['members'], replay['y'], predictions,
            snapshot['source_hashes'], uses, strict=True)):
        for kind, key in [('cube',cube), ('preprocess',old), ('annotation',ann),
                          ('recipe_version',meta['recipe_version_id'])]:
            projects.require(book.db, kind, key)
        role = 'train' if cube in train else 'holdout'
        require(links.get('preprocess') == ref('preprocess', old)
                and cube == meta['cube_id'] == prediction['cube_id'] and ann == meta['annotation_version_id']
                and meta['pipeline'] == snapshot['pipeline'] and prediction['y_true'] == y
                and prediction['set'] == ('calibration' if role == 'train' else 'prediction')
                and hashes == dict(cube_id=cube, **meta['source_hashes']),
                f'原样品序号 {i+1} 的运行、角色或源文件证据不一致，请重新选择输入')
        pipeline_hash = pipeline_identity(meta['pipeline'], plans.runner.operators)[1]
        target_id = None
        old_raster = None
        if indexed or len(links) > 1:
            require(set(links) == {role,'annotation','preprocess','pipeline','target_definition','target_value'}
                    and links[role] == ref('cube',cube,digest(meta['source_hashes']))
                    and links['annotation'].kind in ('annotation','annotation_read')
                    and links['annotation'].object_id == ann
                    and links['pipeline'].kind in ('recipe','recipe_read')
                    and links['pipeline'].object_id == meta['recipe_version_id']
                    and book.identity(links['pipeline']).evidence.get('pipeline_sha256') == pipeline_hash
                    and links['target_value'].kind in ('target','target_read')
                    and links['target_definition'].kind == 'schema'
                    and links['target_definition'].object_id == schema,
                    f'原样品序号 {i+1} 的标注、配方或目标依赖缺失，请重新选择输入')
            old_raster = book.identity(links['annotation']).evidence.get('raster_index_sha256')
            target_id = links['target_value'].object_id
            value = book.identity(links['target_value']).evidence
            require(value.get('cube_id') == cube and value.get('schema_id') == schema
                    and value.get('value_sha256') == digest(float(y)))
        members.append(dict(index=i, cube_id=cube, original=old, role=role, annotation=ann,
            recipe=meta['recipe_version_id'], pipeline=pipeline_hash, fingerprint=meta['input_fingerprint'],
            files=meta['source_hashes'], value=y, target=target_id, raster=old_raster,
            definition=links['target_definition'].version if 'target_definition' in links else None))
    return dict(stamp=stamp, document=doc, members=members, schema=name, definition=definition_hash,
                pipeline=snapshot['pipeline'])


def registered_evidence(db, run, cube):
    projects.require(db, 'preprocess', run)
    row = db.execute("""SELECT p.annotation_version_id,p.recipe_version_id,p.input_fingerprint,v.recipe_id
        FROM preprocess_run p JOIN preprocess_recipe_version v ON v.id=p.recipe_version_id
        JOIN annotation_version a ON a.id=p.annotation_version_id AND a.cube_id=p.cube_id
        WHERE p.id=? AND p.cube_id=? AND p.status='succeeded'""", (run,cube)).fetchone()
    require(row, '原运行或替换运行缺少成功记录')
    artifacts = db.execute("""SELECT kind,relative_path,sha256 FROM preprocess_artifact
        WHERE run_id=? AND kind IN ('report','sample_spectra') ORDER BY kind""", (run,)).fetchall()
    return tuple(row), list(map(tuple,artifacts))


def current(book, member, schema, replacement):
    """Only indexed SQLite reads. Repeated under the admission lock."""
    db, cube = book.db, member['cube_id']
    projects.require(db, 'cube', cube)
    original, files = registered_evidence(db, member['original'], cube)
    require(original[:3] == (member['annotation'],member['recipe'],member['fingerprint']),
            '原运行与归档输入不一致')
    active = replacement['run'] if replacement else member['original']
    if replacement:
        replaced, files = registered_evidence(db, active, cube)
        require(replaced == (replacement['annotation'],replacement['recipe'],replacement['fingerprint'],original[3]),
                '替换运行与确认范围不一致')
    row = db.execute("""SELECT c.annotation_version_id,v.id,v.pipeline,h.algorithm,h.sha256
        FROM annotation_confirmation_state c JOIN annotation_version a ON a.id=c.annotation_version_id AND a.cube_id=c.cube_id
        JOIN preprocess_recipe_version v ON v.recipe_id=? JOIN recipe_pipeline_hash h ON h.recipe_version_id=v.id
        WHERE c.cube_id=? ORDER BY v.version_no DESC LIMIT 1""", (original[3],cube)).fetchone()
    require(row, '请确认标注保存状态并重新选择有效配方')
    ann, recipe, pipeline, algorithm, hashed = row
    projects.require(db, 'annotation', ann)
    projects.require(db, 'recipe_version', recipe)
    assert_available(db, version_id=recipe)
    inputs = dict(cube_id=cube, annotation_version_id=ann, recipe_version_id=recipe)
    binding = _input(db, inputs)
    require(binding and binding[0][0][1] == hashed and algorithm == RECIPE_HASH_ALGORITHM,
            '标注待复核或配方缺少有效保存，请先确认保存')
    from spectrumagent.annotation import image_class
    labels = {r[0] for r in db.execute('SELECT DISTINCT label_id FROM annotation WHERE version_id=? AND pixel_count>0',(ann,))}
    require(len(labels)==1 and labels <= set(image_class.palette(db,cube).values()), '请确认唯一图片类别和有效前景')
    label = labels.pop()
    target = db.execute("""SELECT id,value FROM sample_target WHERE cube_id=? AND schema_id=?
        AND project_id=?""", (cube,schema,book.project)).fetchone()
    require(target and (not member['target'] or member['target'] == target[0]), '请补齐目标值或重新选择目标行')
    from spectrumagent.modeling.dataset import SampleTargets
    SampleTargets._validate(db,cube,schema,target[1])
    return dict(inputs=inputs, binding=binding, recipe_id=original[3], pipeline=hashed, raw=pipeline,
                value=target[1], target=target[0], target_save=book.head('target',target[0]),
                label=label, files=files, active=active)


def acknowledged(db, sid, candidate):
    row = db.execute("""SELECT receipt_json FROM business_operation WHERE owner_session_id=?
        AND kind='preprocess.run' AND status='succeeded' AND run_id=?""",(sid,candidate['run'])).fetchone()
    if not row or not row[0]:
        return False
    try:
        receipt = json.loads(row[0])
    except (ValueError,TypeError):
        return False
    if not isinstance(receipt,dict):
        return False
    return all(receipt.get(k)==v for k,v in dict(id=candidate['run'],status='succeeded',
        cube_id=candidate['cube'],annotation_version_id=candidate['annotation'],
        recipe_version_id=candidate['recipe'],input_fingerprint=candidate['fingerprint']).items())


def alternatives(plans, book, source, member):
    """Explicit bounded suggestions only. Never auto-fill from workspace discovery."""
    rows = book.db.execute("""SELECT p.id,p.annotation_version_id,p.recipe_version_id,p.input_fingerprint,h.sha256
        FROM preprocess_run p JOIN business_operation o ON o.run_id=p.id AND o.owner_session_id=?
        JOIN preprocess_recipe_version v ON v.id=p.recipe_version_id
        JOIN preprocess_recipe_version old ON old.recipe_id=v.recipe_id AND old.id=?
        JOIN recipe_pipeline_hash h ON h.recipe_version_id=v.id
        JOIN annotation_confirmation_state c ON c.cube_id=p.cube_id AND c.annotation_version_id=p.annotation_version_id
        JOIN current_run_input i ON i.run_id=p.id AND i.annotation_digest=c.document_sha256 AND i.recipe_digest=h.sha256
        WHERE p.cube_id=? AND p.status='succeeded' AND o.status='succeeded' AND o.kind='preprocess.run'
        AND p.id<>? ORDER BY p.created_at DESC,p.id LIMIT 5""",
        (book.owner,member['recipe'],member['cube_id'],member['original'])).fetchall()
    for run, ann, recipe, fp, hashed in rows:
        candidate = dict(run=run,cube=member['cube_id'],annotation=ann,recipe=recipe,fingerprint=fp,pipeline=hashed)
        if acknowledged(book.db,book.owner,candidate):
            view, checked = inspect_member(plans,book,source,member,candidate,None)
            if view['state']=='reuse':
                checked['replacement'] = dict(checked['scope'],run=run)
                yield run, checked


def inspect_member(plans, book, source, member, replacement, failed):
    cube = member['cube_id']
    out = dict(index=member['index'], cube_id=cube, role=member['role'], original=member['original'],
               state='blocked', reason='成员材料不足，请重新选择输入', old_value=member['value'])
    try:
        now = current(book, member, source['document']['target_schema_id'], replacement)
        dataset, _ = plans.datasets.readable(cube, raw=True)
        out.update(name=dataset.name, recipe_id=now['recipe_id'], target_id=now['target'], value=now['value'])
        paths = [Path(dataset.header_path), Path(dataset.data_path)]
        root = Path(os.path.commonpath([str(p.parent) for p in paths]))
        hashes = {p.relative_to(root).as_posix():file_sha256(p) for p in paths}
        require(member['files'] == dict(zip(('header','data'),(hashes[p.relative_to(root).as_posix()] for p in paths))),
                '原始文件已变化，请重新选择数据')
        inputs = now['inputs']
        ann, recipe = inputs['annotation_version_id'], inputs['recipe_version_id']
        snap = snapshots.capture(plans.sessions, cube, ann)
        raster = annotation_identity(snap.label_map, snap.label_index)
        labels = snap.label_map[snap.label_map >= 0]
        require(snap.label_map.shape == dataset.shape[:2] and len(labels) and np.all(labels == labels[0])
                and snap.label_index.get(str(int(labels[0]))) == now['label'], '请确认唯一图片类别和有效前景')
        binding, stamp = now['binding']
        require(digest(snap.document) == binding[0][0] and
                (not binding[1] or book.identity(binding[1]).evidence.get('raster_index_sha256') == raster),
                '标注文件与当前保存不一致，请复核')
        encoded, current_hash = pipeline_identity(now['raw'],plans.runner.operators)
        require(current_hash == now['pipeline'] and
                (not binding[2] or book.identity(binding[2]).evidence.get('pipeline_sha256')==current_hash),
                '配方内容与保存摘要不一致')
        fp = input_fingerprint(cube,hashes,ann+':'+raster,len(labels))
        previous = replacement or member
        out.update(recipe_changed=member['pipeline'] != now['pipeline'], target_changed=now['value'] != member['value'],
                   definition_changed=bool(member['definition'] and member['definition'] != source['definition']))
        analysis = assess_product(book, ref('preprocess',now['active']))
        fields = {r.field for f in analysis.findings for r in f.reasons if r.state=='recompute'}
        changes = []
        if previous['pipeline'] != now['pipeline']:
            changes.append('配方内容已改变')
        if fp != previous['fingerprint']:
            require(binding[1] and ((previous.get('raster') and previous['raster']!=raster)
                    or 'raster_index_sha256' in fields), '缺少有效区域变化证据，请重新选择预处理输入')
            changes.append('有效标注区域或标签索引已改变')
        scope = dict(index=member['index'],cube=cube,annotation=ann,recipe=recipe,pipeline=now['pipeline'],raster=raster,
                     fingerprint=fp,stamp=stamp, original=member['original'])
        if changes:
            retry = failed[0] if failed and all(failed[1].get(k)==v for k,v in scope.items() if k!='stamp') else None
            out.update(state='retry' if retry else 'compute', reason='、'.join(changes))
        else:
            retry = None
            require(registered_run(book.db, cube, ann, recipe, run_id=now['active'], fingerprint=fp),
                    '标注文档待复核或引用已失效，请重新选择有效运行')
            require([f[0] for f in now['files']] == ['report','sample_spectra'], '缺少预处理产物，请重新选择')
            for kind, relative, sha in now['files']:
                path = safe_path(plans.runner.paths.artifact_root,relative)
                require(file_sha256(path) == sha, '预处理产物摘要不符，请重新选择')
                if kind == 'report':
                    report = json.loads(path.read_bytes())
                    require(all(report.get(k) == v for k,v in dict(**inputs,run_id=now['active'],
                        input_fingerprint=fp, source_hashes=hashes,recipe_hash_alg=RECIPE_HASH_ALGORITHM,
                        recipe_pipeline_sha256=now['pipeline']).items()), '预处理报告来源不一致')
            out.update(state='reuse', run=now['active'], reason='已核对替换运行' if replacement else '沿用原运行')
        if out['target_changed'] or out['definition_changed']:
            out['reason'] += '，目标变化需重新审阅' + ('原留出评价' if member['role']=='holdout' else '训练输入')
        return out, dict(scope=scope, retry=retry, evidence=digest(now), replacement=replacement,
                         parameters=json.loads(encoded) if out['recipe_changed'] else None)
    except DataError as error:
        if error.code == 'REBUILD_INCOMPLETE':
            out['reason'] = str(error)
        elif error.code in ('SOURCE_CHANGED','INVALID_SNAPSHOT_REF','RECIPE_DELETED','DATASET_NOT_FOUND'):
            out['reason'] = '原文件、标注快照或配方不可用，请补齐后重新核对'
    except (ValueError, OSError, TypeError, KeyError, IndexError):
        out['reason'] = '文件缺失或内容不一致，请重新选择'
    return out, None
