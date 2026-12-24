"""Replay verified ordered SAM output. No predictor, editor state or candidate store."""
from base64 import b64decode, b64encode
from hashlib import sha256
from io import BytesIO
import math
from statistics import median
import zlib

import numpy as np
from PIL import Image

from spectrumagent.data import DataError
from . import contours, image_class, overview, review, schemes
from .automatic import GENERATOR_VERSION, MAX_AUTO_PIXELS, StoredAutoStart, sam_search_key
from .engines.sam import MODEL, view_rgb
from .raster import decode_rle

SMALL = 64
STALE = '任务、来源、视图或映射已变化，请核对当前图片后重新试算。'
BROKEN = '原始轮廓已过期、损坏或不完整，请核对原任务，必要时另行重新分割。'
WEIGHTS = 'SAM 权重缺失或与原任务不符，请核对本地权重。'


def fail(reason):
    raise DataError('SAM_REPLAY', reason)


def weight_stamp(sam):
    try:
        stat = sam.checkpoint().stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except OSError:
        fail(WEIGHTS)


def weights(sam, check):
    stamp = weight_stamp(sam)
    digest = sha256()
    try:
        with sam.checkpoint().open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024**2), b''):
                check()
                digest.update(chunk)
    except OSError:
        fail(WEIGHTS)
    value = digest.hexdigest()
    if stamp != weight_stamp(sam) or sam.weight_hash not in (None, value):
        fail(WEIGHTS)
    return stamp, value


def job_binding(db, project, cube, job):
    if overview._preparing(db, project).get(cube) == 'processing' or job and job['status'] in (
            'queued', 'running', 'canceling'):
        fail('图片正在处理，请等当前任务结束后再查询。')
    if not job:
        fail('本图没有 SAM 原始轮廓，请换用已有就绪结果的图片。')
    if job['status'] != 'ready' or job.get('refresh') or job.get('error') or job.get('needs_refresh'):
        fail('当前结果未就绪或已过期，请先核对自动标注状态。')
    if job.get('inner_dark') or schemes.uses_index(job.get('scheme')):
        fail('当前为光谱指数分割，请使用指数方案比较。')
    if not contours.bound_key(job):
        fail('没有可核验的原始缓存（旧版、超限或未缓存），请换图或另行重新分割。')
    if schemes.stale(db, cube, job):
        fail(STALE)
    if contours.cache_issue(db, cube, job):
        fail(BROKEN)
    expected = job.get('folder_check')
    if expected and (expected.get('reason') or image_class.live_folder(db, cube, job) != expected):
        fail(STALE)
    mapping = image_class.mapping_binding(db, cube)
    samples = image_class.samples(db, cube)
    if samples != job.get('sample_binding') or (not expected and job.get('mapping_binding') != mapping):
        fail(STALE)
    return schemes.digest([job, mapping, samples])


def inspect(db, project, cube, ds, source, info, sam, check, *, manual=False):
    h, w = ds.shape[:2]
    if h*w > MAX_AUTO_PIXELS or max(h, w) > 4096:
        fail('超过 200 万像素或最长边 4096，请换用较小图片。')
    try:
        job = review.latest(db, cube)
        binding = job_binding(db, project, cube, job)
        if job['cube_id'] != cube or source != job['baseline'] or job['source_hash'] != source:
            fail(STALE)
        plan = job['scheme']
        if schemes.freeze(plan, plan['class_source']) != plan:
            fail('方案版本无法核实，请核对原任务。')
        request = StoredAutoStart.model_validate(job['request'], strict=True)
        if not {'view', 'points_per_side', 'min_pixels', 'edge_trim_radius'} <= request.model_fields_set:
            fail(BROKEN)
        if not manual and (schemes.purification(plan) or request.reference_id or job.get('scheme_input')):
            fail('原方案依赖提纯或参考条件，请在手动方案比较中核对完整配置。')
        bands = request.view.bands
        if len(set(bands)) != 3 or not set(bands) <= set(info.valid_indices):
            fail('原伪彩视图缺少三个不同的有效通道，请核对波段质量和视图。')
        if job.get('mode') and not job.get('folder_check'):
            fail('原任务背景过滤条件不完整，请核对目录映射。')
        if job['generator_version'] != schemes.generator(plan, GENERATOR_VERSION, False):
            fail('生成器版本不兼容，请核对原任务。')
        stamp, weight = weights(sam, check)
        model = job['segmentation_model']
        if model['name'] != MODEL or model['weight_hash'] != weight:
            fail(WEIGHTS)
        if sam_search_key(source, request, plan, weight) != job['search_key']:
            fail('原视图、密度或搜索条件不匹配，请核对原任务。')
        raw = contours.load_bound(db, cube, job, (h, w))
        items, actual, stats = raw['items'], raw['density'], job['statistics']
        density = request.points_per_side
        single, expanded = job.get('single_object', False), stats.get('expanded', False)
        if (type(single) is not bool or type(expanded) is not bool or type(actual) is not int
                or type(stats['raw']) is not int or type(stats['density']) is not int
                or type(density) is not int or actual != stats['density']
                or not (actual == density or density == 8 and actual == 16)
                or not isinstance(items, list) or len(items) != stats['raw'] or len(items) > 65536
                or any(not isinstance(i, dict) or not isinstance(i.get('bits'), str)
                       or type(i.get('area')) is not int or not 0 <= i['area'] <= h*w
                       or any(k not in i or i[k] is not None and
                              (type(i[k]) not in (float, int) or not math.isfinite(i[k]))
                              for k in ('predicted_iou', 'stability_score')) for i in items)):
            fail(BROKEN)
        config = dict(radius=request.edge_trim_radius, minimum=request.min_pixels, density=density,
                      actual=actual, limit=contours.candidate_limit(density, expanded), expanded=expanded,
                      single=single, background=bool(single or job.get('folder_check')), raw=len(items),
                      bands=bands, edited=bool(job.get('history') or job.get('image_review') or
                      any(c['status'] != 'pending' or c.get('parent_ref') for c in job['candidates'])),
                      saved=job.get('saved_revision') is not None)
        return dict(request=request, items=items, config=config, stamp=stamp, weight=weight,
                    binding=binding, raw_key=contours.bound_key(job), search=job['search_key'])
    except (KeyError, AttributeError, TypeError, ValueError, IndexError, OverflowError, zlib.error):
        fail(BROKEN)


def verify(db, project, cube, sam, evidence):
    if (weight_stamp(sam) != tuple(evidence['stamp']) or sam.weight_hash not in (None, evidence['weight'])
            or job_binding(db, project, cube, review.latest(db, cube)) != evidence['binding']):
        fail(STALE)


def read_view(snapshot, ds, check):
    """After the exposure reservation, validate even masks skipped by the cap or single-subject ranking."""
    h, w = ds.shape[:2]
    size = (h*w+7)//8
    for item in snapshot['items']:
        check()
        try:
            stream = zlib.decompressobj()
            data = stream.decompress(b64decode(item['bits'], validate=True), size+1)
            if len(data) != size or not stream.eof or stream.unused_data:
                fail(BROKEN)
            bits = np.unpackbits(np.frombuffer(data, np.uint8))
            if bits[h*w:].any() or int(bits.sum()) != item['area']:
                fail(BROKEN)
        except (ValueError, zlib.error):
            fail(BROKEN)
    check()
    rgb = ds.read_subimage(list(range(h)), list(range(w)), snapshot['config']['bands'])
    edge = np.concatenate((rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]))
    return rgb, np.median(edge.astype(float), axis=0)


def replay(snapshot, view, params, check, *, target=None):
    request = snapshot['request'].model_copy(update=dict(
        edge_trim_radius=params['radius'], min_pixels=params['minimum']))
    # No fixed decisions, owner map or references survive between alternatives.
    return contours.filter_masks(snapshot['items'], np.ones(view[0].shape[:2], bool), request, check,
        single_object=params['single'], background_view=view if params['background'] else None,
        expanded=snapshot['config']['expanded'], target=target)


def encoded(image, fmt):
    # Lossless overlays retain one-pixel changes at original resolution.
    buf = BytesIO()
    image.save(buf, format=fmt, quality=85)
    return b64encode(buf.getvalue()).decode()


def layer(common, added=None, lost=None):
    colors = np.zeros(common.shape, np.uint8)
    colors[common] = 1
    if added is not None:
        colors[added], colors[lost] = 2, 3
    image = Image.fromarray(colors)
    image.putpalette([0, 0, 0, 20, 206, 217, 95, 255, 83, 255, 72, 102])
    image.info['transparency'] = bytes([0, 142, 235, 235])
    return encoded(image, 'PNG')


def compare(snapshot, ds, plans, check):
    view = read_view(snapshot, ds, check)
    base = encoded(Image.fromarray(view_rgb(view[0], snapshot['request'].view)), 'JPEG')
    rows, proofs = [], {}
    baseline = small = None
    for letter, patch in zip('ABCD', plans):
        check()
        params = snapshot['config'] | patch
        values = dict(radius=params['radius'], minimum=params['minimum'])
        try:
            candidates, stats = replay(snapshot, view, params, check)
        except DataError as error:
            if error.code != 'AUTO_COMPLEX':
                raise
            rows.append(dict(letter=letter, **values, error='轮廓过于破碎，超过处理上限'))
            continue
        union = np.zeros(ds.shape[:2], bool)
        areas = {}
        for c in candidates:
            check()
            union |= decode_rle(c['rows'], union.shape)
            areas[c['mask_index']] = c['pixel_count']
        sizes = sorted(areas.values())
        tiny = {k for k, n in areas.items() if n <= SMALL}
        if letter == 'A':
            baseline, small = union, tiny
        pixels = int(union.sum())
        row = dict(letter=letter, **values, count=len(sizes), pixels=pixels, coverage=pixels/union.size,
                   smallest=min(sizes, default=None), median=median(sizes) if sizes else None,
                   largest=max(sizes, default=None), small=len(tiny), overlap=stats['overlap'],
                   excess=sum(sizes)-pixels, duplicates=stats['duplicate'], at_limit=stats['at_limit'],
                   unprocessed=stats['unprocessed'], removed=stats.get('background_removed', 0),
                   subject_missing=bool(stats.get('subject_missing')), overlay=layer(union))
        if baseline is not None:
            common, added, lost = baseline & union, union & ~baseline, baseline & ~union
            row.update(common=int(common.sum()), added=int(added.sum()), lost=int(lost.sum()),
                       net=pixels-int(baseline.sum()), retained=len(small.intersection(areas)),
                       disappeared=len(small.difference(areas)), delta=len(sizes)-rows[0]['count'] if rows else 0,
                       difference=layer(common, added, lost) if rows else row['overlay'])
        proofs[letter] = dict(**values, digest=schemes.digest([areas, sha256(union.tobytes()).hexdigest()]))
        rows.append(row)
        del candidates
    check()
    return dict(base=base, width=ds.shape[1], height=ds.shape[0], config=snapshot['config'], rows=rows), proofs
