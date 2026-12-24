"""Read saved geometry and provenance only. Never construct an evaluation or a SAM job."""
from contextlib import nullcontext

import numpy as np

from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.exports import snapshots
from spectrumagent.experiments import source_use, workspace_evidence
from . import image_class, references, review
from .band_selection import MAX_PIXELS
from .raster import rasterize


def version(db, cube):
    return db.execute("""SELECT v.id,v.version_no,p.operation,p.source_hash,p.parts,
        c.annotation_version_id,c.document_sha256,c.draft_revision,d.revision,
        EXISTS(SELECT 1 FROM annotation_review_open o WHERE o.cube_id=v.cube_id)
        FROM annotation_version v LEFT JOIN annotation_reference_proof p USING(cube_id)
        LEFT JOIN annotation_confirmation_state c USING(cube_id)
        LEFT JOIN annotation_draft d USING(cube_id)
        WHERE v.cube_id=? ORDER BY v.version_no DESC LIMIT 1""", (cube,)).fetchone()


def fingerprint(db, graph, row):
    cube = row['cube_id']
    saved = version(db, cube)
    receipt = db.execute("""SELECT result FROM annotation_save_item
        WHERE cube_id=? AND operation=?""", (cube, saved[2])).fetchone() if saved and saved[2] else None
    return source_use.digest([workspace_evidence.registry_version(db, cube), saved, receipt,
                              image_class.samples(db, cube),
                              image_class.inspect(db, cube), graph.validation_binding(graph.group(row)),
                              sorted(graph.group(row) & graph.used), sorted(graph.group(row) & graph.held)])


def geometry(sessions, db, cube, ds, source, saved, foreground, *, details=None):
    if not saved:
        job = review.latest(db, cube)
        if ((job or {}).get('image_review') or {}).get('status') == 'no_target':
            return 'missing', '有无目标核查，但没有正式保存版本及完整无目标依据，不能把空白当背景'
        return 'missing', '无正式版本，当前笔画、草稿和空白不能作真值'
    vid, _, operation, baseline, parts, confirmed, _, revision, draft, opened = saved
    if not operation or not parts or not baseline:
        return 'missing', '旧版本缺少来源凭据，请核对原图并重新保存'
    if source != baseline:
        return 'excluded', '原始数据与保存时的来源不一致'
    if confirmed != vid or revision != draft or opened:
        return 'missing', '保存确认、当前修订或审核状态不一致，请先完成核查和保存'
    if not foreground:
        return 'missing', '方案缺少前景定义，请选定前景类别并重新试算'
    with sessions._lock, snapshots.publication_lock():
        snap = references.confirmed_snapshot(sessions, db, cube, (operation, source, parts))
        labels = snap.label_map
        if labels.shape != ds.shape[:2] or not np.array_equal(labels, rasterize(snap.document, ds.shape)):
            return 'excluded', '标注尺寸或保存区域与原图不一致'
        state = image_class.inspect(db, cube, snap.document)
        if state['conflict'] or state['read_only'] or state['label_id'] != foreground:
            return 'excluded', '前景定义、样品绑定或图片类别与方案不一致'
        origins = set()
        for region in snap.document['regions']:
            proof = region.get('provenance') or {}
            method = proof.get('method')
            if method == 'band_threshold':
                origins.add('波段阈值生成')
            elif method == 'automatic_l2':
                reviewed = (proof.get('review_status') == 'human_accepted' and
                            proof.get('source_hash') == source and proof.get('reviewed_label_id') == foreground)
                origins.add('人工复核的自动轮廓' if reviewed else '未核实自动轮廓')
            elif region.get('source') == 'manual' and not method and not proof.get('candidate_ref'):
                origins.add('手绘')
            else:
                origins.add('模型或算法辅助轮廓' if region.get('source') in ('model', 'algorithm') else '来源未核实')
        if origins != {'手绘'}:
            return 'excluded', '、'.join(sorted(origins)) + '，无法证明全部边界独立手绘，请另选人工版本'
        label = db.execute("""SELECT code,name FROM label WHERE id=? AND is_background=0
                              AND deleted_at IS NULL AND project_id=?""",
                           (foreground, projects.current(db))).fetchone()
        indices = np.unique(labels[labels >= 0])
        if not len(indices):
            return 'missing', '无有效前景，缺少完整无目标核查'
        for index in indices:
            definition = snap.document['classes'][int(index)]
            if snap.label_index[str(index)] != foreground or label != (definition['code'], definition['name']):
                return 'excluded', '已保存的类别身份与当前前景定义不一致'
        unknown = int(np.count_nonzero(labels < -1))
        blank = int(np.count_nonzero(labels == -1))
        if details is not None:
            from .band_scoring import ranges
            details.update(ranges(snap))
            if not details['foreground']:
                return 'missing', '排除冲突后无可核实前景'
        snapshots.check(sessions, snap)
    if details is not None:
        return 'manual', (f"原图与正式版本一致，前景类别一致。始终忽略 "
                          f"{labels.size-details['foreground']-details['candidate']} 像素，未确认空白不计背景")
    return 'manual', f'原图与正式版本一致，手绘前景一致，未标 {blank}、不确定 {unknown} 像素均忽略'


def inspect(sessions, db, graph, cube, expected, generation, foreground, binding, check, hash_file,
            *, list_only=False, pinned=None, scoring=False):
    row = source_use.image(cube, None)
    sealed = dict(status='excluded', reason=source_use.RESERVED)
    if graph.group(row) & graph.held:
        return sealed
    ds, _ = sessions.registry.readable(cube, db=db)
    stamp = references._file_stamp(ds)
    binary = hash_file(ds.data_path, check)
    row = source_use.image(cube, binary)
    group = graph.group(row)
    if group & graph.held:
        return sealed
    if stamp != references._file_stamp(ds):
        raise DataError('SOURCE_CHANGED', source_use.CHANGED)
    source = cube_content_hash(hash_file(ds.header_path, check), binary)
    registered = db.execute('SELECT signature FROM dataset_source_signature WHERE cube_id=?', (cube,)).fetchone()
    if registered and registered[0]:
        from spectrumagent.api.relink import source_signature
        if registered[0] != 'full:' + source and (
                not registered[0].startswith('sample:') or registered[0] != source_signature(ds)):
            return dict(status='excluded', reason='登记签名与原始文件不一致，请核对来源')
    if expected and source != expected:
        return dict(status='excluded', reason='图片与会话绑定的来源版本不一致')
    saved = version(db, cube)
    version_no = saved[1] if saved else None
    proof = fingerprint(db, graph, row)
    info = dict(name=ds.name, version=version_no, stamp=stamp, row=row, proof=proof,
                ref='V' + source_use.digest([binding, cube, source, proof])[:10])
    if list_only:
        return dict(info, status='listed', reason='仅列编号，尚未核验')
    if cube == generation['cube_id'] or binary == generation['source_hash']:
        return dict(info, status='excluded', reason='方案生成或继承来源及其原始数据副本，已参与调参')
    if pinned and (not saved or saved[0] != pinned.get('annotation_version') or binary != pinned.get('source_hash')):
        return dict(info, status='missing', reason='训练清单绑定的标注或来源已变化，请重新接入')
    if ds.shape[0] * ds.shape[1] > MAX_PIXELS:
        return dict(info, status='missing', reason='超出单图核验预算')
    resources = getattr(sessions, 'resources', None)
    amount = ds.shape[0] * ds.shape[1] * 80 + 32 * 1024**2
    with resources.validation_budget(amount) if scoring and resources else nullcontext():
        status, reason = geometry(sessions, db, cube, ds, source, saved, foreground,
                                  details=info if scoring else None)
    direct = source_use.tokens(row)
    obj = graph.group(row, 'object')
    risks = []
    used = set().union(*(graph.events[k] for k in direct))
    names = {'band_validation': '逐图开发验证', 'band_feedback': '验证反馈调参', 'band_l0': 'L0 试算', 'band_l1': 'L1 试算', 'band_adjust': '连续调整',
             'band_distribution_otsu': '读数分布与阈值', 'band_recommend': '笔画建议',
             'preprocess_preview': '影像预处理试算', 'inference_foreground_preview': '推理前景调参',
             'sam_preview': 'SAM 轮廓调参', 'band_compare': '代表图比较', 'band_manual_recommend': '手动推荐',
             'band_manual_preview': '手动预览', 'band_index_probe': '代表图采样',
             'band_index_compare': '指数试算', 'fit': '训练', 'study': '寻优',
             'profile': '体检', 'development_regression': '开发评价'}
    if used:
        risks.append('可查历史含' + '、'.join(names.get(k, '其他开发用途') for k in sorted(used)))
    if direct & graph.uncertain and status == 'manual':
        status = 'missing'
    if obj & graph.group(generation, 'object'):
        risks.append('与生成图同实物或传递关联，仅可逐图比较，不能作独立实物组')
    elif group & graph.group(generation):
        risks.append('与生成图批次关联，不能作跨批次依据')
    if not any(k.startswith('object_id:') for k in obj):
        risks.append('实物未知，不能证明独立分组')
    if not any(k.startswith('batch:') for k in group):
        risks.append('批次未知，不能证明跨批次独立')
    if obj & graph.conflicts:
        risks.append('来源或身份映射冲突，须先核对')
        if status == 'manual':
            status = 'missing'
    if obj & graph.uncertain:
        risks.append('有未完成调参或开发验证读取，按可能已使用保护')
    if direct & graph.incomplete_validation:
        risks.append('曾中断开发验证，已按可能访问保护')
    if direct & graph.validated:
        risks.append('复用开发数据，不能视为全新独立证据')
    if obj & graph.tuned:
        risks.append(('本图、副本或关联批次' if direct & graph.tuned else '实物关联组') + '有调参记录，不能作新盲测')
    elif obj & graph.used:
        risks.append('本图或关联组有历史使用，不能作新盲测')
    elif group & graph.used:
        risks.append('同批次有使用史，不能作跨批次盲测')
    else:
        risks.append('未见项目内使用记录')
    return dict(info, status=status, reason='，'.join([reason, *risks]))
