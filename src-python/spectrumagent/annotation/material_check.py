"""Independent region verdicts. Directory expectations never enter spectral matching."""
from spectrumagent.data import DataError
from . import folders, references, schemes, material_regions
from .mapping_store import expectation
from .raster import decode_rle, encode_rle

VERSION = 'material-v2'
EXPECTED = 'expected'
STALE = '预期映射、来源或核对条件已变化，请重新准备'
NO_REFERENCE = '没有可靠的独立参考样本，请先标注并授权参考实物'
UNKNOWN = {
    'missing': '材质为空', 'multiple': '存在多个材质', 'invalid': '记录值无效',
    'unmatched': '未匹配到记录', 'conflict': '对应记录冲突',
    'uncertain': '分类依据待核查', 'protected': '人工设置待核查',
}


def material_basis(config):
    # M01 stores one-based column positions. Its fuzzy role() also matches
    # identifiers such as "material code", so use only unambiguous headings.
    plan, fields = config['plan'], config['fields']
    target = plan.get('target', 0)
    return bool(plan.get('table') and 0 < target <= len(fields) and
                folders.norm(fields[target-1]) in {
                    '材质', '材料', '材料类型', '材质类型', '材质名称', '材料名称',
                    'material', 'material type', 'material name', 'matière', 'werkstoff', '재질'})


def mapping(db, cube, checked=None):
    row = expectation(db, cube, checked)
    if not row:
        return None
    status = row['status']
    if status == 'stale' or status == 'excluded' or row['handling'] == 'skip':
        return dict(status='stale' if status == 'stale' else 'skip')
    config = row['mapping']
    known = status == 'mapped' and row['handling'] == 'expect'
    return dict(batch_id=row['batch_id'], status=status, manual=row['manual'],
                label_id=row['label_id'] if known else None, name=row['name'] if known else '',
                code=row.get('label_code') if known else None, directory=row['directory'],
                source_stamp=row['source_stamp'], mapping_version=folders.digest(config),
                material_basis=material_basis(config), reason='')


def available(info):
    return info and info['status'] not in ('skip', 'stale')


def _expectation(db, cube, checked=None):
    # No mapping grants no directory permission. A later mapping invalidates
    # this explicit absence in the same way as a changed expectation.
    return mapping(db, cube, checked) or dict(status='unmapped', name='', label_id=None,
        batch_id=None, material_basis=False, directory='', reason='')


def scope(db, ids, mode, batch, library, purify, setting):
    from spectrumagent import projects
    mapped = mode == EXPECTED
    folders.spectral_scope(db, projects.current(db), batch, ids, library,
                           purify=purify, material=True, mapped=mapped)
    inputs, checked = {}, {}
    for cube in ids:
        item = _expectation(db, cube, checked) if mapped else None
        if mapped and not available(item):
            raise DataError('FOLDER_STALE', STALE)
        policy = setting or ('check' if item and item['material_basis'] else 'off')
        inputs[cube] = dict(version=VERSION, spatial=material_regions.PARAMS, policy=policy, mode=mode,
                            revisions=schemes.revisions(db, cube), mapping=item)
    return inputs


def bind(db, cube, batch, source, context):
    if (context['version'] != VERSION or context.get('spatial') != material_regions.PARAMS
            or schemes.revisions(db, cube) != context['revisions']):
        raise DataError('FOLDER_STALE', STALE)
    if context['mode'] == EXPECTED:
        current = _expectation(db, cube)
        if not available(current) or current != context['mapping']:
            raise DataError('FOLDER_STALE', STALE)
        info = dict(current, source_hash=source)
    else:
        info = folders.spectral_hint(db, cube, batch, source)
    return dict(info, material_version=VERSION, spatial_config=folders.digest(material_regions.PARAMS), policy=context['policy'],
                revisions=context['revisions'], mode=context['mode'])


def has_reference_history(db):
    from spectrumagent import projects
    return bool(db.execute('SELECT 1 FROM annotation_reference_usage WHERE project_id=? LIMIT 1',
                           (projects.current(db),)).fetchone())


def evidence_issue(job):
    if job.get('refresh_invalid'):
        return '材质依据未能更新，请重新准备或逐区人工核查'
    info = job.get('folder_check') or {}
    if (job.get('single_object') and info.get('material_version') and info.get('policy') == 'independent'
            and not job.get('statistics', {}).get('raw_scope_incomplete')
            and any(c.get('subject') and not c['subject'].get('checked_raw') for c in job['candidates'])):
        return '原始候选核查范围不完整，请逐区人工核查'


def live(db, cube, job, expected, checked=None, *, current=None):
    if (expected['material_version'] != VERSION or expected.get('spatial_config') != folders.digest(material_regions.PARAMS)
            or job['baseline'] != expected['source_hash']
            or expected['revisions'] != schemes.revisions(db, cube)
            or expected['mode'] != job.get('mode')):
        return dict(expected, reason=STALE)
    if expected['mode'] == EXPECTED:
        current = dict(current) if current else _expectation(db, cube, checked)
        if not available(current):
            return dict(expected, reason=STALE)
        current['source_hash'] = job['baseline']
    else:
        current = folders._hint(db, cube, job['baseline'], folders.SPECTRAL)
    base = {k:v for k,v in expected.items() if k not in ('material_version','spatial_config','policy','revisions','mode')}
    return expected if current == base else dict(expected, reason=STALE)


def evaluate(candidate, blank, expected, data, spectral, token, check, *, view=None, budget=None, purify=None, withheld=False):
    # Check all available SAM pixels before even the geometric erosion. The
    # existing pixel reader retains row-major coordinates and filters invalid data.
    mask = decode_rle(candidate['original_rows'], blank.shape) & blank
    rows = encode_rle(mask)
    candidate['check_rows'] = rows
    label = expected['label_id']
    evidence = dict(version=VERSION, expected_id=label, detected_id=None, status='unverified',
                    reference_id=token, batch_id=expected['batch_id'], policy=expected['policy'],
                    checked_pixels=int(mask.sum()), checked_hash=folders.digest(rows),
                    initial_overlap=candidate['overlap'],
                    prefill_allowed=False, batch_allowed=False)
    candidate['material'] = evidence
    rec = dict(label_id=None, risk='unknown', reason='')
    candidate['expected_reference'] = False

    def unresolved(code, reason):
        evidence.update(reason_code=code, reason=reason)
        risk = 'mixed' if rec['risk']=='mixed' else 'unknown'
        return dict(rec, label_id=None, risk=risk, reason='未核验 · '+reason)

    if expected['policy'] == 'off':
        return unresolved('disabled', '已关闭材质核对')
    if not data and withheld:
        return unresolved('independence', '已有参考登记，但本轮未确认独立性或无合格参考')
    if not data:
        return unresolved('no_reference', NO_REFERENCE)
    ids = {r['label_id'] for r in data['examples']}
    candidate['expected_reference'] = label in ids
    if not ids:
        return unresolved('no_object', '参考样本缺少可核实的实物编号')
    if expected['policy'] != 'independent':
        return unresolved('independence', '尚未确认目标与参考样本来自不同实物')
    scan = material_regions.Scan(data, spectral, mask, check, view,
                                 budget if budget is not None else [material_regions.PARAMS['image_runs']])
    rec = references.match(data, spectral, mask, check, observe=scan.observe)
    proof = rec['reference']
    reasons = []
    if label and label not in ids:
        reasons.append(('missing_expected', '预期类别缺少可靠参考样本'))
    if len(ids) < 2:
        reasons.append(('no_contrast', '没有可比较的异类样本'))
    if not label:
        reasons.append(('no_expectation', UNKNOWN.get(expected['status'], '没有唯一预期类别')))
    if not proof['passed']:
        reasons.append((proof.get('failure', 'invalid_pixels'), rec['reason']))
    else:
        nearest = proof['nearest'][0]
        evidence.update(detected_id=rec['label_id'], detected_name=nearest['name'])
        if not label:
            reasons.append(('suggestion', f"光谱建议 {nearest['name']}，请人工确认"))
    geometric = decode_rle(candidate['rows'], blank.shape)
    evidence.update(geometric_hash=folders.digest(candidate['rows']), geometric_pixels=candidate['pixel_count'],
                    original_hash=folders.digest(candidate['original_rows']),
                    trim_radius=candidate['edge_trim']['radius'])
    scan.before(candidate, rec)
    if (purify and not reasons and rec['label_id'] == label and not material_regions.is_mixed(candidate)
            and not scan.result['incomplete']):
        purify(candidate)
    scan.after(candidate, geometric)
    if reasons:
        evidence['reasons'] = [code for code, _ in reasons]
        return unresolved(reasons[0][0], '；'.join(reason for _, reason in reasons))
    if rec['label_id'] != label:
        reason = f"区域类别冲突 · 预期 {expected['name']}，光谱更接近 {nearest['name']}，请核查"
        evidence.update(status='conflict', reason_code='different_class', reason=reason)
        # Never present the eroded core as the sole editable conflict area.
        material_regions.restore(candidate, blank.shape)
        return dict(rec, label_id=None, risk='conflict', reason=reason)
    evidence.update(status='verified', reason_code='match', reason='区域光谱与预期类别一致')
    return rec


def finish(candidate, stats, single, cached):
    evidence = candidate['material']
    evidence.update(final_hash=folders.digest(candidate['rows']), final_pixels=candidate['pixel_count'])
    if evidence.get('review_required'):
        reason = '疑似多材质，请逐区核查' if evidence['image_mixed'] else '多材质核查不完整，请逐区核查'
        evidence['review_reason'] = reason
        evidence['initial_risk'] = candidate['risk']
        evidence['initial_reason'] = candidate['recommendation']['reason']
        candidate['recommendation'].update(label_id=None, reason=reason)
        candidate.update(risk='mixed' if evidence['image_mixed'] else 'unknown', batch_allowed=False)
        return
    if evidence['status'] == 'verified':
        if (candidate['risk'] != 'normal' or not candidate.get('clear_foreground')
                or single and (stats.get('subject_missing') or stats.get('covered'))
                or evidence['initial_overlap'] or not cached):
            reason = (candidate['recommendation']['reason'] if candidate['risk'] != 'normal'
                      else '提纯前轮廓重叠，请逐项核查' if evidence['initial_overlap']
                      else '未能确认主体或原始轮廓，请逐项核查')
            evidence.update(status='unverified', reason_code='contour', reason=reason)
            candidate['recommendation'].update(label_id=None, reason=reason)
            candidate.update(risk='unknown' if candidate['risk']=='normal' else candidate['risk'], batch_allowed=False)
        else:
            evidence.update(prefill_allowed=True, batch_allowed=True)


def directory_quality(db, cube, candidates, ds, baseline, check):
    """No class prediction. Require disjoint raw masks and the existing v5 quality gates."""
    import numpy as np
    try:
        indices, _ = references.quality.current(db, cube, ds, baseline)
        axis = references.axis(ds, indices=indices)
        view = references.quality.selected(ds, axis)
        reflectance = references.is_reflectance({'axis':axis}, ds)
        occupied = np.zeros(ds.shape[:2], dtype=bool)
        for candidate in candidates:
            check()
            raw = decode_rle(candidate['check_rows'], occupied.shape)
            if occupied[raw].any():
                candidate['material'].update(initial_overlap=True, reason_code='overlap', reason='原始候选重叠，请逐区核查')
                return
            occupied |= raw
            try:
                for rows in (candidate['check_rows'], candidate['rows']):
                    mask = raw if rows is candidate['check_rows'] else decode_rle(rows, occupied.shape)
                    _, stats = references.pixels(view, np.argwhere(mask), check, reflectance=reflectance)
                    if not stats['spread'] <= references.MAX_SPREAD:
                        candidate['material'].update(reason_code='spread', reason='区域光谱离散度过高，请逐区核查')
                        return
                    if candidate['rows'] == candidate['check_rows']:
                        break
            except DataError as exc:
                if exc.code != 'REFERENCE_INVALID':
                    raise
                candidate['material'].update(reason_code='quality', reason=exc.payload.detail)
                return
    except (ValueError, KeyError, TypeError, DataError) as exc:
        if isinstance(exc, DataError) and exc.code != 'REFERENCE_INVALID':
            raise
        for candidate in candidates:
            candidate['material'].update(reason_code='quality', reason='无法核实有效波段或光谱质量')
        return
    for candidate in candidates:
        candidate['material']['directory_quality'] = True


def directory_candidate(job, c):
    info = job.get('folder_check') or {}
    m = c.get('material') or {}
    stats = job.get('statistics') or {}
    return (info.get('material_version') == VERSION and info.get('mode') == EXPECTED
            and info.get('status') == 'mapped' and info.get('material_basis') and not info.get('manual')
            and info.get('policy') == 'check' and info.get('label_id') and not info.get('reason')
            and m.get('version') == VERSION and m.get('reason_code') == 'no_reference'
            and m.get('directory_quality') is True and m.get('status') == 'unverified'
            and m.get('expected_id') == info['label_id'] and not m.get('detected_id')
            and not any(m.get(k) for k in ('reference_id','spatial','review_required','initial_overlap','incomplete'))
            and not any(stats.get(k) for k in ('subject_missing','at_limit','unprocessed','outside_brush',
                                               'partial_index','covered','overlap','purification'))
            and not job.get('refresh_invalid') and not job.get('single_object') and not job.get('model') and not job['request'].get('reference_id')
            and not job.get('needs_refresh') and not job.get('reference_issue') and job.get('cache_key')
            and not c.get('parent_ref') and not c.get('overlap') and c.get('clear_foreground')
            and c.get('risk') == 'unknown' and c.get('foreground') == 'no_warning'
            and c.get('contour_quality') == 'pass' and c.get('pixel_count',0) >= job['request']['min_pixels']
            and c['check_rows'] == c['original_rows'] and c['spectral_key'] == folders.evidence_key(info, c))


def blocked(job):
    return any(c.get('material', {}).get('review_required') for c in job['candidates'])


def resolved(c, by_ref):
    if not c.get('reviewed_at'):
        return False
    if c['status'] == 'split':
        children = c['split_at']['children']
        return bool(children) and all(k in by_ref and resolved(by_ref[k], by_ref) for k in children)
    return (c['status'] in ('rejected', 'non_target', 'exclude') or
            c['status'] == 'accepted' and c.get('choice') in ('manual','reclassified','directory_confirmed'))


def summary(candidates):
    rows = [c for c in candidates if c.get('material')]
    if not rows:
        return None
    by_ref = {c['candidate_ref']: c for c in candidates}
    counts = {status:sum(c['material']['status']==status for c in rows)
              for status in ('verified','conflict','unverified')}
    suspects = [c for c in rows if material_regions.is_mixed(c)]
    pending = [c for c in rows if not resolved(c, by_ref)]
    codes = sorted({code for c in rows for code in material_regions.spatial(c).get('codes', [])})
    remaining = sum(not resolved(c, by_ref) for c in suspects)
    incomplete = any(c['material'].get('incomplete') for c in rows)
    required = sum(bool(c['material'].get('review_required')) for c in pending)
    status = ('mixed' if remaining else 'conflict' if any(c['material']['status']=='conflict' for c in pending)
              else 'unverified' if required or any(c['status']=='split' or c['material']['status']=='unverified' for c in pending)
              else 'reviewed' if not pending else 'verified')
    labels, names = material_regions.ranked_classes(suspects)
    return dict(counts, mixed=bool(suspects), primary_status=status, incomplete=incomplete,
                labels=labels, names=names, codes=codes,
                removed='removed_other_material' in codes, regions=len(suspects),
                resolved=len(suspects)-remaining, unresolved=remaining, review_required=required,
                automatic_blocked=any(c['material'].get('review_required') for c in rows))
