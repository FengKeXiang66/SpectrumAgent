"""One target per cube. Palette entries and unused indices are not targets."""
import json

import numpy as np

from spectrumagent.data import DataError
from .labels import now

READ_ONLY = '历史多类或含显式背景的标注仅供查看和导出，不能覆盖或用于新训练'
CONFLICT = '图片类别与已有标注或样品关联不一致，请核对后使用整图改类'


def fail(detail=CONFLICT, code='IMAGE_CLASS_CONFLICT'):
    raise DataError(code, detail)


def palette(db, cube):
    return {code: key for key, code in db.execute(
        """SELECT l.id,l.code FROM label l JOIN dataset_registry d ON d.project_id=l.project_id
        WHERE d.id=? AND l.deleted_at IS NULL AND l.is_background=0""", (str(cube),))}


def codes(doc):
    if not doc:
        return set()
    try:
        classes = doc['classes']
        return {classes[r['class_index']]['code'] for r in doc['regions'] if r.get('op', 'add') == 'add'}
    except (IndexError, KeyError, TypeError):
        fail('标注类别映射损坏，已保留原数据', 'INVALID_LABEL_MAP')


def samples(db, cube):
    return [list(row) for row in db.execute(
        'SELECT label_id,source,created_at FROM sample_label WHERE cube_id=? ORDER BY label_id', (str(cube),))]


def saved_ids(db, cube):
    return {r[0] for r in db.execute("""SELECT DISTINCT a.label_id FROM annotation a
        WHERE a.version_id=(SELECT id FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1)
        AND a.pixel_count>0""", (str(cube),))}


def inspect(db, cube, doc=None):
    cube = str(cube)
    if doc is None:
        row = db.execute('SELECT document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
        doc = json.loads(row[0]) if row else None
    active = palette(db, cube)
    used = {active.get(code) for code in codes(doc)}
    saved = saved_ids(db, cube)
    links = samples(db, cube)
    associated = {r[0] for r in links}
    locked = len(used) > 1 or None in used or len(saved) > 1 or not saved <= set(active.values())
    change = db.execute('SELECT label_id,previous FROM annotation_class_change WHERE cube_id=?', (cube,)).fetchone()
    approved = bool(change and json.loads(change[1]) == links and change[0] in active.values())
    current = used or ({change[0]} if approved else saved or associated)
    label = next(iter(current)) if len(current) == 1 and not locked else None
    conflict = bool(associated and associated != {label} and not (approved and change[0] == label))
    return dict(label_id=label, read_only=locked, conflict=conflict,
                reason=READ_ONLY if locked else CONFLICT if conflict else '',
                region_count=sum(r.get('op', 'add') == 'add' for r in (doc or {}).get('regions', [])))


def require_editable(db, cube, doc=None):
    state = inspect(db, cube, doc)
    if state['read_only']:
        fail(READ_ONLY, 'LEGACY_ANNOTATION_READ_ONLY')
    return state


def check_target(db, cube, label, *, required=True):
    if not label and required:
        fail('请先为图片指定一个目标类别', 'IMAGE_CLASS_REQUIRED')
    if label and label not in palette(db, cube).values():
        fail('请选择当前项目有效的前景类别', 'INVALID_LABEL')
    return label


def document_target(db, cube, doc):
    used = codes(doc)
    if len(used) > 1:
        fail('同一图片的所有目标区域必须使用同一类别')
    if used:
        return check_target(db, cube, palette(db, cube).get(used.pop()))


def validate_edit(db, cube, before, after, *, whole=False):
    from .review import latest
    state = require_editable(db, cube, before)
    label = document_target(db, cube, after)
    job = latest(db, cube)
    if job and not job.get('image_label_id'):
        fail('旧版候选仅供回看，请先放弃旧轮次并重新确认图片类别', 'LEGACY_AUTO_JOB')
    if label and not whole:
        bound = state['label_id'] or (job or {}).get('image_label_id')
        if bound and bound != label or job and job['image_label_id'] != label:
            fail()
        if state['conflict'] and not codes(before):
            fail()


def validate_map(labels, index, label, doc):
    present = set(np.unique(labels[labels >= 0]).tolist())
    if not present:
        fail('没有有效前景像素，不能保存或训练', 'EMPTY_ANNOTATION')
    if len(present) != 1 or index.get(str(next(iter(present)))) != label:
        fail()
    if len(codes(doc)) != 1 or any(r['class_index'] not in present for r in doc['regions']
                                    if r.get('op', 'add') == 'add'):
        fail()


def validate_save(db, cube, state, job):
    doc = json.loads(state.document_json)
    require_editable(db, cube)
    label = check_target(db, cube, document_target(db, cube, doc))
    validate_map(state.label_map, {str(i): v for i, v in enumerate(state.label_ids)}, label, doc)
    if job and job.get('image_label_id') != label:
        fail()
    previous = samples(db, cube)
    if previous and {r[0] for r in previous} != {label}:
        proof = db.execute('SELECT label_id,previous FROM annotation_class_change WHERE cube_id=?', (cube,)).fetchone()
        if not proof or proof[0] != label or json.loads(proof[1]) != previous:
            fail()
    return label


def restore_change(db, cube, label):
    # Undo may restore only an earlier explicitly authorized class. Never
    # authorize a newly added or changed sample association during undo.
    if not label:
        db.execute('DELETE FROM annotation_class_change WHERE cube_id=?', (cube,))
    else:
        db.execute('UPDATE annotation_class_change SET label_id=? WHERE cube_id=?', (label, cube))


def sync(db, cube, project, label, job=None):
    # A validated expected-only mapping owns no sample link. Publishing its
    # first same-class sample must not invalidate that mapping via folder_link_insert.
    check = (job or {}).get('folder_check') or {}
    keep = None
    if (check.get('mode') == 'expected' and check.get('label_id') == label
            and not samples(db, cube)):
        keep = db.execute("""SELECT batch_id FROM folder_item WHERE batch_id=? AND cube_id=?
            AND label_id=? AND live=1 AND inserted=0 AND same_class=0""",
            (check.get('batch_id'), cube, label)).fetchone()
    # Same-value links keep their original source and folder ownership.
    db.execute('UPDATE folder_item SET live=0 WHERE cube_id=? AND label_id<>?', (cube, label))
    db.execute('DELETE FROM sample_label WHERE cube_id=? AND label_id<>?', (cube, label))
    db.execute("""INSERT OR IGNORE INTO sample_label(project_id,cube_id,label_id,source,created_at)
                  VALUES (?,?,?,'manual',?)""", (project, cube, label, now()))
    if keep:
        db.execute('UPDATE folder_item SET live=1 WHERE batch_id=? AND cube_id=? AND label_id=?',
                   (keep[0], cube, label))
    db.execute('DELETE FROM annotation_class_change WHERE cube_id=?', (cube,))


def eligible(db, cube):
    row = db.execute('SELECT document_json FROM annotation_draft WHERE cube_id=?', (str(cube),)).fetchone()
    if not row:
        return False
    doc = json.loads(row[0])
    state = inspect(db, cube, doc)
    return bool(not state['read_only'] and not state['conflict'] and codes(doc)
                and saved_ids(db, cube) == {state['label_id']})


def confirmed_cube_ids(db, *, only=None):
    """Project-ordered, saved and trainable images for both selection and training."""
    from spectrumagent.projects import current
    return [row[0] for row in db.execute(
        'SELECT c.cube_id FROM annotation_confirmation_state c '
        'JOIN dataset_registry r ON r.id=c.cube_id '
        'JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision '
        'JOIN annotation_version v ON v.id=c.annotation_version_id '
        'WHERE r.project_id=? AND v.labeled_pixels>0 AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id) ORDER BY r.rowid', (current(db),))
        if (only is None or row[0] in only) and eligible(db, row[0])]


def training_target(db, cube):
    if not eligible(db, cube):
        fail('此图片的历史标注或样品类别不符合一图一类要求，请重新选择训练范围', 'ANNOTATION_NOT_TRAINABLE')
    return next(iter(saved_ids(db, cube)))


def verify_association(db, cube, label):
    check_target(db, cube, label)
    state = require_editable(db, cube)
    if (state['conflict'] or state['label_id'] and state['label_id'] != label
            or any(row[0] != label for row in samples(db, cube))):
        fail()
    from .review import latest
    job = latest(db, cube)
    if job and job.get('image_label_id') != label:
        fail()


def target_for_start(db, cube, selected, folder, *, resegment=False):
    state = require_editable(db, cube)
    expected = (folder or {}).get('label_id')
    if folder and (not expected or folder.get('reason')):
        fail()
    if resegment and not selected and not expected:
        from .review import latest
        previous = latest(db, cube)
        if previous and previous['status'] == 'ready':
            selected = previous.get('image_label_id')
    target = check_target(db, cube, selected or expected or state['label_id'])
    if (state['conflict'] or expected and expected != target
            or state['label_id'] and state['label_id'] != target):
        fail()
    return target


def live_folder(db, cube, job):
    from . import folders
    if job.get('mode') == 'prefill':
        info = folders._hint(db, cube, job['baseline'], 'prefill')
        return dict(info, mode='prefill') if info else None
    return folders.hint(db, cube, job)


def verify_job(db, cube, job, service, *, preview_cache=None):
    from . import folders, references, schemes
    require_editable(db, cube)
    if not job.get('image_label_id'):
        fail('旧版候选仅供回看，请重新确认图片类别', 'LEGACY_AUTO_JOB')
    target = check_target(db, cube, job['image_label_id'])
    if job['request'].get('image_label_id') != target:
        fail()
    if samples(db, cube) != job.get('sample_binding') or schemes.stale(db, cube, job):
        raise folders.stale()
    if job.get('folder_check'):
        info = live_folder(db, cube, job)
        if not info or info != job['folder_check'] or info['label_id'] != target or info.get('reason'):
            raise folders.stale()
    elif job.get('mapping_binding') != mapping_binding(db, cube):
        raise folders.stale()
    if schemes.purification(job.get('scheme')):
        from spectrumagent.agent.authorization import source_baseline
        stamp = [list(s) for s in source_baseline(service.registry, cube)]
        if stamp != job['scheme_input']['source_stamp']:
            fail('源文件已变化，请重新准备光谱提纯', 'SCHEME_CHANGED')
    token = job['request'].get('reference_id')
    if token:
        references.verify(service, db, cube, token, preview_cache=preview_cache)


def mapping_binding(db, cube):
    from .mapping_store import expectation
    from .folders import digest
    value = expectation(db, cube)
    return digest(value) if value else None


def geometry_quality(candidate, possible_miss=False):
    iou, stability = candidate.get('predicted_iou'), candidate.get('stability_score')
    area, border = candidate['area_fraction'], candidate['border_fraction']
    background = (area >= .5 and not candidate.get('subject')) or border >= .5 or candidate.get('like_border', False)
    issues = []
    if candidate['overlap']:
        issues.append('与其他候选轮廓重叠')
    if iou is None or stability is None:
        # Spectral candidates carry their own validation evidence and have no SAM scores.
        if (not candidate.get('subject', {}).get('inner_dark')
                and candidate.get('segmentation_evidence', {}).get('id') not in ('spectral_index_threshold','auto_single_threshold')):
            issues.append('缺少轮廓分数')
    else:
        if not iou >= .8:
            issues.append('轮廓 IoU 低于 0.80')
        if not stability >= .85:
            issues.append('稳定度低于 0.85')
    risk, reason = 'normal', ''
    if background:
        risk, reason = 'background', '覆盖大面积图像、边界或与边界信号相似，请检查背景'
    elif issues:
        risk, reason = 'segmentation', '、'.join(issues)+'，请检查边界'
    elif possible_miss:
        risk, reason = 'miss', '已达候选上限，请先逐项核对并回看整图'
    candidate.update(risk=risk, reason=reason, batch_allowed=risk == 'normal',
                     foreground='suspect' if background else 'no_warning',
                     contour_quality='check' if issues else 'pass')
