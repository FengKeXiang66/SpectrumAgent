"""Read-only scheme checks, foreground/background probes and mask previews."""
import base64
from contextlib import nullcontext
from io import BytesIO
from itertools import combinations
import json
from time import perf_counter

import numpy as np
from PIL import Image

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments import source_use
from spectrumagent.exports.common import digest as file_digest
from . import contours, purification, sam_replay, schemes
from .automatic import MAX_AUTO_PIXELS
from .band_recommendation import sample_rows
from .band_selection import reading_limits
from .raster import decode_rle, rasterize


def _fail(detail):
    raise DataError('SCHEME_PREVIEW', detail)


def _access(registry, project, cube, ds, source, info, purpose, parameters, *, replay=None, library=None, stamp=None):
    row = dict(source_use.image(cube, file_digest(ds.data_path)), source=source,
               profile=schemes.digest(info.model_dump(mode='json')))

    from spectrumagent.agent.authorization import source_baseline
    original = source_baseline(registry, cube)
    if stamp and tuple(map(tuple, original)) != tuple(map(tuple, stamp)):
        _fail('比较期间图片发生变化，请重新选择。')
    rows = [row]
    if library:
        from . import references
        with connect_database(registry.database) as db:
            usage = references.permissions(db, project)
            seen = set()
            for item in library['examples']:
                live = usage.get(item['key'])
                if not live or not live['binary'] or live['cube_id'] != item['cube_id']:
                    _fail('参考来源无法核对，请重新冻结参考谱')
                if live['cube_id'] not in seen:
                    rows.append(source_use.image(live['cube_id'], live['binary']))
                    seen.add(live['cube_id'])

    def verify(db):
        projects.require(db, 'cube', cube)
        if replay:
            sam_replay.verify(db, project, cube, *replay)
        if library:
            references.check_permissions(db, library, [cube])
            references.check_band_versions(db, library)
        if (source_baseline(registry, cube) != original or
                schemes.revisions(db, cube) != [info.measurement_revision, info.selection_revision]):
            _fail('预览期间图片或有效波段已变化，请重试')

    return source_use.Exposure(registry.database, project, purpose, parameters, rows, verify)


def _samples(db, cube, ds, source, runs):
    if runs:
        rows, target = sample_rows(ds.shape, runs)
        y = np.repeat(list(rows), [len(cols) for cols in rows.values()])
        x = np.concatenate([np.asarray(cols) for cols in rows.values()])
        pixels = np.ravel_multi_index((y, x), ds.shape[:2])
        return pixels[target], pixels[~target]
    row = db.execute("""SELECT d.document_json,c.document_sha256,c.annotation_version_id,i.result
        FROM annotation_draft d
        JOIN annotation_confirmation_state c USING(cube_id)
        JOIN annotation_reference_proof p USING(cube_id)
        JOIN annotation_save_item i ON i.cube_id=p.cube_id AND i.operation=p.operation
        WHERE d.cube_id=? AND d.revision=c.draft_revision AND p.source_hash=?""", (cube, source)).fetchone()
    if not row:
        _fail('请选有已确认手绘区域的代表图，或从波段选区使用目标和背景笔画')
    doc = json.loads(row[0])
    from .references import digest
    if (doc.get('cube_id') != cube or digest(doc) != row[1]
            or (json.loads(row[3] or '{}').get('saved') or {}).get('id') != row[2]):
        _fail('手绘标注与上次确认的保存记录不一致，请换图')
    # Only hand-drawn geometry is eligible. Never use a class name, directory
    # or accepted automatic region to score a band. Exclude all other marks.
    regions = []
    for region in doc['regions']:
        hand = (region.get('source') == 'manual' and
                (region.get('provenance') or {}).get('method') not in ('automatic_l2', 'band_threshold'))
        regions.append(dict(region, class_index=0, op=region.get('op', 'add') if hand else 'uncertain'))
    pixels = rasterize(dict(doc, regions=regions), ds.shape)
    target = pixels == 0
    # Sample nearby unmarked pixels only as an explicit background proxy.
    from scipy import ndimage as ndi
    background = (pixels == -1) & ndi.maximum_filter(target, size=31) & ~ndi.maximum_filter(target, size=7)
    return np.flatnonzero(target), np.flatnonzero(background)


def _read_samples(db, cube, ds, source, runs, indices, access):
    target, background = _samples(db, cube, ds, source, runs)
    if min(len(target), len(background)) < 4:
        _fail('每张代表图需要至少 4 个目标和 4 个背景像素，请补充笔画或换图')
    def sample(group):
        return group[np.linspace(0, len(group)-1, min(len(group), 512), dtype=int)]
    target, background = sample(target), sample(background)
    pixels = np.concatenate([target, background])
    y, x = np.unravel_index(pixels, ds.shape[:2])
    data = np.empty((len(pixels), len(indices)), dtype=float)
    access.start()
    for row in np.unique(y):
        positions = y == row
        data[positions] = ds.read_subimage([int(row)], x[positions].tolist(), indices)[0]
    ignore, limit = reading_limits(ds)
    data[~np.isfinite(data)] = np.nan
    if ignore is not None:
        data[data == ignore] = np.nan
    saturated = None
    if limit is not None:
        saturated = data >= limit
        data[saturated] = np.nan
    return data, len(target), saturated


def _probe(samples, indices):
    def score(op, channels):
        values = []
        for data, n, sat in samples:
            x = data[:, channels[0]]
            with np.errstate(all='ignore'):
                if op != 'single':
                    y = data[:, channels[1]]
                    x = (np.where(y > 0, x/y, np.nan) if op == 'ratio' else (x-y)/(x+y))
            a, b = x[:n], x[n:]
            a, b = a[np.isfinite(a)], b[np.isfinite(b)]
            if a.size < max(4, .8*n) or b.size < max(4, .8*(len(x)-n)):
                return None
            ma, mb = float(np.median(a)), float(np.median(b))
            if ma == mb:
                return None
            mad = float(np.median(abs(a-ma)) + np.median(abs(b-mb)))
            contrast = abs(ma-mb) / max(mad, .01*max(abs(ma), abs(mb)), 1e-12)
            values.append((ma, mb, contrast, mad, float(np.mean(data[:, channels] == 0)),
                           None if sat is None else float(np.mean(sat[:, channels]))))
        bright = values[0][0] > values[0][1]
        if any((a > b) != bright for a, b, *_ in values):
            return None
        # Use the weakest representative, never a category-weighted average.
        lo = max(min(v[:2]) for v in values)
        hi = min(max(v[:2]) for v in values)
        if not lo < hi:
            return None
        snr = [abs(v[0]) / v[3] for v in values if v[3] > 0]
        if not all(np.isfinite(v) for v in [lo, hi, *snr, *(v[2] for v in values)]):
            return None
        return dict(operator=op, bands=[indices[i] for i in channels],
                    polarity='bright' if bright else 'dark', threshold=lo/2+hi/2,
                    score=min(v[2] for v in values), snr=min(snr) if snr else None,
                    zero_fraction=max(v[4] for v in values),
                    saturation=None if any(v[5] is None for v in values) else max(v[5] for v in values))
    singles = [(i, score('single', [i])) for i in range(len(indices))]
    singles = sorted(((i, s) for i, s in singles if s), key=lambda p: -p[1]['score'])
    # Include dispersed channels as well as individual leaders, so a useful
    # ratio need not consist of the two best single channels.
    shortlist = sorted(set([i for i, _ in singles[:6]] +
                           np.linspace(0, len(indices)-1, min(6, len(indices)), dtype=int).tolist()))
    result = [s for _, s in singles[:3]]
    for op in ('ratio', 'normalized_difference'):
        rows = [score(op, [i, j]) for i, j in combinations(shortlist, 2)]
        result.extend(sorted((s for s in rows if s), key=lambda s: -s['score'])[:2])
    return sorted(result, key=lambda s: -s['score'])


def _render(ds, band, mask):
    plane = ds.read_subimage(range(ds.shape[0]), range(ds.shape[1]), [band])[:, :, 0].astype(float)
    good = plane[np.isfinite(plane)]
    if not good.size:
        _fail('预览波段没有有效读数')
    from scipy import ndimage as ndi
    lo, hi = np.percentile(good, [1, 99])
    gray = np.nan_to_num((plane-lo)/max(hi-lo, 1e-12)).clip(0, 1)
    rgb = np.repeat((gray * 220).astype(np.uint8)[:, :, None], 3, axis=2)
    rgb[mask] = rgb[mask] * .55 + np.array([0, 100, 103])
    rgb[mask & ~ndi.binary_erosion(mask, iterations=2)] = [0, 255, 224]
    image = Image.fromarray(rgb)
    image.thumbnail((256, 256))
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode()


def _compare(db, cube, ds, source, request, plan, indices, sessions, cache, info, accesses):
    t = perf_counter()
    shape = ds.shape[:2]
    indexed = schemes.uses_index(plan)
    library = None
    params = schemes.purification(plan)
    if indexed:
        from types import SimpleNamespace
        masks = schemes.generate(plan, ds, indices, lambda: None)
        config = SimpleNamespace(points_per_side=0, edge_trim_radius=request.edge_trim_radius,
                                 min_pixels=request.min_pixels)
        candidates, stats = contours.filter_masks(masks, np.ones(shape, bool), config, lambda: None,
                                                  max_mask_fraction=schemes.mask_limit(plan),
                                                  subject=schemes.subject(masks, request.single_object))
        band = indices[0]
    else:
        project, sam = str(request.project_id), sessions.sam_engine
        if 'snapshot' not in cache:
            cache['snapshot'] = sam_replay.inspect(db, project, cube, ds, source, info, sam,
                                                  lambda: None, manual=True)
        snapshot = cache['snapshot']
        if params and params['source'] == 'samples':
            from . import references
            if not request.reference_id:
                _fail('请先冻结本轮人工前景参考谱')
            library, spectral = references.verify(sessions, db, cube, request.reference_id, with_reader=True)
            if library.get('refinement') != purification.VERSION:
                _fail('请重新选择光谱提纯的人工参考谱')
        options = dict(single=request.single_object, radius=request.edge_trim_radius, minimum=request.min_pixels,
                       background=request.single_object or request.class_source == 'folder_spectral')
        evidence = {k: snapshot[k] for k in ('binding', 'weight', 'stamp')}
        access = _access(sessions.registry, project, cube, ds, source, info, 'sam_preview',
                         ['manual', plan, options, evidence, request.reference_id],
                         replay=(sam, evidence), library=library, stamp=cache['stamp'])
        accesses.append(access)
        access.start()
        if 'view' not in cache:
            cache['view'] = sam_replay.read_view(snapshot, ds, lambda: None)
        candidates, stats = sam_replay.replay(snapshot, cache['view'], options, lambda: None,
                                               target=schemes.target_mask(plan, shape))
        band = snapshot['config']['bands'][0]
    if not candidates and stats.get('outside_brush'):
        _fail('没有候选覆盖目标笔画，请在目标内部重新取样')
    overlay = np.zeros(shape, bool)
    extra = {}
    if params:
        before = np.zeros(shape, bool)
        examples, reader, reflectance = (), ds, False
        if library:
            reader = spectral
            examples = purification.foreground(library, indices)
            reflectance = references.is_reflectance(library, reader)
        for c in candidates:
            before |= decode_rle(c['rows'], shape)
            purification.apply(c, reader, indices, params, request.min_pixels, lambda: None,
                               examples=examples, reflectance=reflectance)
        # Compare the two displayed unions, keeping per-candidate totals separate.
        extra = dict(before_png=_render(ds, band, before), before_pixels=int(before.sum()),
                     purification=purification.summary(candidates))
    for c in candidates:
        overlay |= decode_rle(c['rows'], shape)
    return dict(**extra, count=len(candidates), pixels=int(overlay.sum()), fraction=float(overlay.mean()),
                cached=not indexed, elapsed_ms=round((perf_counter()-t)*1000, 1),
                threshold=masks[0]['evidence']['threshold'] if indexed and masks else None,
                png_base64=_render(ds, band, overlay)), library


def preview(sessions, identifier, request):
    registry, sam = sessions.registry, sessions.sam_engine
    ids = list(map(str, request.cube_ids))
    action = request.action
    with registry.recycle.coordinator.job(), connect_database(registry.database) as db:
        if projects.current(db) != str(request.project_id):
            _fail('项目已切换，请重新选择方案')
        registry.get(str(identifier))
        available = sam.status()['available']
        if action == 'catalog':
            return dict(schemes.catalog(), sam_available=available)
        if not ids or len(ids) != len(set(ids)) or (action != 'check' and len(ids) > 3):
            _fail('试运行和探针需要 1 至 3 张不同代表图')
        if (action == 'probe' and request.schemes) or (action != 'probe' and request.brushes):
            _fail('笔画只能用于探针，探针不接收方案参数')
        plans = [schemes.freeze(p, request.class_source) for p in request.schemes]
        if action != 'probe' and (not plans or action == 'compare' and len(plans) > 4):
            _fail('请选择方案，一次最多对比 4 个')
        checks = [dict(index=i, compatible=True, failed=0, issues=[]) for i in range(len(plans))]
        results, images, contexts = [], [], []
        used_library = None
        accesses = []
        condition_sets = [set() for _ in plans]
        def issue(i, cube, error):
            reason = error.payload.detail
            checks[i]['compatible'] = False
            checks[i]['failed'] += 1
            if len(checks[i]['issues']) < 5:
                checks[i]['issues'].append(dict(cube_id=cube, reason=reason))
            if action == 'compare':
                results.append(dict(index=i, cube_id=cube, issue=reason))

        for cube in ids:
            projects.require(db, 'cube', cube)
            try:
                ds, _ = registry.readable(cube, raw=False, db=db)
                size = ds.shape[0] * ds.shape[1]
                if size > MAX_AUTO_PIXELS or max(ds.shape[:2]) > 4096:
                    _fail('方案预览仅支持最长边 4096、最多 200 万像素')
                source = None
                if action != 'check':
                    source, stamp = sam.superpixels.source_identity(cube, full=True)
                info = schemes.profile(db, cube, ds, source)
            except DataError as exc:
                if action == 'probe':
                    raise
                for i in range(len(plans)):
                    issue(i, cube, exc)
                continue
            if action != 'check':
                source_use.Graph(db).protect(source_use.image(cube, file_digest(ds.data_path)))
                images.append(dict(cube_id=cube, source_hash=source,
                                   profile_hash=schemes.digest(info.model_dump(mode='json'))))
                contexts.append((cube, ds, info, source, stamp))
            cache = {'stamp': stamp} if action == 'compare' else {}
            for i, plan in enumerate(plans):
                try:
                    params = schemes.purification(plan)
                    schemes.check_brush(params, cube, ds.shape)
                    schemes.check_brush_context(db, sessions, request.project_id, cube, params)
                    indices = schemes.check(plan, info, ds, sam_available=available or action == 'compare',
                                            references_available=request.references_available)
                    if schemes.uses_index(plan):
                        condition_sets[i].add(schemes.conditions(info, plan['steps'][0]['params']['unit']))
                    if action == 'compare':
                        budget = (size*224 + 32*1024**2 if schemes.uses_index(plan)
                                  else size*96 + 80*1024**2)
                        if params:
                            budget += purification.memory_budget(size)
                        with (sessions.resources.temporary(budget) if sessions.resources else nullcontext()):
                            if schemes.uses_index(plan):
                                access = _access(registry, str(request.project_id), cube, ds, source, info,
                                                 'index_compare', [plan, ids])
                                accesses.append(access)
                                access.start()
                            result, library = _compare(db, cube, ds, source, request, plan, indices, sessions,
                                                       cache, info, accesses)
                        if library is not None:
                            used_library = library
                        results.append(dict(index=i, cube_id=cube, **result))
                except DataError as exc:
                    if exc.payload.detail in (source_use.RESERVED, source_use.UNRECORDED, source_use.CHANGED):
                        raise
                    issue(i, cube, exc)
            cache.clear()
        if action == 'check':
            for entry, values in zip(checks, condition_sets):
                if entry['compatible'] and len(values) == 1:
                    entry['condition_hash'] = next(iter(values))
            return dict(checks=checks)
        calibration = dict(examples=[img['cube_id'] for img in images], images=images,
                           assumptions='同采集条件和读数缩放，迁移前重新核对')
        if action == 'probe':
            common = sorted(set.intersection(*(set(ctx[2].valid_indices) for ctx in contexts)))
            if not common:
                _fail('代表图缺少共同的有效波段')
            signatures = {schemes.conditions(ctx[2], 'index') for ctx in contexts}
            if len(signatures) != 1:
                _fail('代表图的波长轴、读数或测量方式不一致，请分组校准')
            calibration['condition_hash'] = signatures.pop()
            if len(common) > 256:
                common = [common[i] for i in np.linspace(0, len(common)-1, 256, dtype=int)]
            brushes = {str(k): v for k, v in request.brushes.items()}
            if brushes and set(brushes) != set(ids):
                _fail('笔画与代表图不一致')
            with (sessions.resources.temporary(48*1024**2) if sessions.resources else nullcontext()):
                samples = []
                for cube, ds, profile, src, _ in contexts:
                    access = _access(registry, str(request.project_id), cube, ds, src, profile,
                                     'index_probe', [ids, brushes, common])
                    accesses.append(access)
                    samples.append(_read_samples(db, cube, ds, src, brushes.get(cube), common, access))
                candidates = _probe(samples, common)
            basis = '目标和背景笔画' if brushes else '手绘区域与附近未标注像素（假定为背景）'
            calibration.update(basis=basis+'，按中位数差与 MAD 评估')
            result = dict(candidates=candidates, notes=[basis, f'抽样评估 {len(common)} 个共同波段及部分组合',
                          '信噪比为目标中位数绝对值与两组 MAD 之和的比值，仅用于比较候选。'])
        else:
            if len(condition_sets[0]) > 1:
                _fail('代表图采集条件或轴不一致，请按条件分别试运行')
            if condition_sets[0]:
                calibration['condition_hash'] = condition_sets[0].pop()
            calibration.update(basis='按代表图试运行，未使用类别标签')
            result = dict(results=results)
        from spectrumagent.agent.authorization import source_baseline
        for cube, _, info, _, stamp in contexts:
            if (tuple(map(tuple, source_baseline(registry, cube))) != tuple(map(tuple, stamp))
                    or schemes.revisions(db, cube) != [info.measurement_revision, info.selection_revision]):
                _fail('预览期间图片或有效波段已变化，请重试')
        if used_library is not None:
            # All sample-based comparisons in this request share one frozen round.
            from . import references
            references.check_band_versions(db, used_library)
        for access in accesses:
            access.finish()
        return dict(result, calibration=calibration)
