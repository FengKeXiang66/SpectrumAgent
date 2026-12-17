"""Raw SAM masks are private to SQLite and independent of category predictions."""
import base64
import json
import zlib
from hashlib import sha256
from uuid import uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent.data import DataError
from .edge_trim import trim_mask, trim_summary
from .raster import encode_rle, decode_rle

LIMIT = 128
CACHE_LIMIT = 16 * 1024 * 1024


def key(source, request, weights, version):
    if not weights:
        return None
    inputs = [source, request.view.model_dump(), weights, version, request.points_per_side]
    return sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


CACHE_MISSING = '无法核实本轮原始轮廓，已保留核查与草稿。请在生成设置中选择“重新分割本图”'


def result_key(payload):
    # Hash the exact ordered representation (including actual search density,
    # quality scores and mask bytes). A search key alone cannot identify it.
    return 'raw1:' + sha256(payload).hexdigest()


def bound_key(job):
    # Pre-BR6 keys were search conditions. Even a single matching SQLite
    # slot cannot prove which generation produced it.
    ref = job.get('cache_key')
    if job.get('search_key') and isinstance(ref, str) and ref.startswith('raw1:'):
        return ref


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_contour_cache(
        cube_id TEXT PRIMARY KEY REFERENCES dataset_registry ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, payload BLOB NOT NULL)""")

    # Keep two bounded slots per image. Older installations have only the
    # first slot. Preserve its payload when adding the rollback slot.
    columns = {row[1] for row in db.execute('PRAGMA table_info(annotation_contour_cache)')}
    if 'prior_key' not in columns:
        db.execute('ALTER TABLE annotation_contour_cache ADD COLUMN prior_key TEXT')
        db.execute('ALTER TABLE annotation_contour_cache ADD COLUMN prior_payload BLOB')


def restore_cache(db, cube, fingerprint):
    if fingerprint:
        db.execute("""UPDATE annotation_contour_cache SET
            fingerprint=prior_key, payload=prior_payload, prior_key=fingerprint, prior_payload=payload
            WHERE cube_id=? AND prior_key=?""", (str(cube), fingerprint))


def store(db, cube, fingerprint, payload):
    # Slot identifiers are immutable content references. Duplicate output
    # reuses a slot and must not evict the preceding distinct result.
    if fingerprint.startswith('raw1:') and result_key(payload) != fingerprint:
        raise DataError('AUTO_CACHE_MISSING', CACHE_MISSING)
    db.execute("""INSERT INTO annotation_contour_cache(cube_id,fingerprint,payload) VALUES (?,?,?)
        ON CONFLICT(cube_id) DO UPDATE SET
          prior_key=CASE WHEN fingerprint=excluded.fingerprint THEN prior_key ELSE fingerprint END,
          prior_payload=CASE WHEN fingerprint=excluded.fingerprint THEN prior_payload ELSE payload END,
          fingerprint=excluded.fingerprint, payload=excluded.payload""", (cube, fingerprint, payload))


def decode(item, shape):
    if 'bits' in item:
        try:
            data = zlib.decompress(base64.b64decode(item['bits']))
        except (zlib.error, ValueError) as exc:
            raise DataError('AUTO_CACHE_MISSING', '轮廓缓存损坏，请重新分割本图') from exc
        return np.unpackbits(np.frombuffer(data, np.uint8), count=int(np.prod(shape))).reshape(shape).view(bool)
    mask = item['segmentation']
    if isinstance(mask, dict):
        from sam2.utils.amg import rle_to_mask
        mask = rle_to_mask(mask)
    return np.asarray(mask, dtype=bool)


def serialize(items, shape, density, check, search_key):
    # Compress separately so a cache hit only decodes one contour at a time.
    encoded = []
    size = 0
    for item in items:
        check()
        mask = decode(item, shape)
        if mask.shape != shape:
            raise DataError('AUTO_MASK_SHAPE', '分割结果尺寸不符，请重新生成')
        bits = base64.b64encode(zlib.compress(np.packbits(mask), 1)).decode()
        size += len(bits) + 256
        if size > CACHE_LIMIT:
            return None
        encoded.append(dict(area=int(mask.sum()), bits=bits, predicted_iou=item.get('predicted_iou'),
                            stability_score=item.get('stability_score')))
    payload = json.dumps(dict(search_key=search_key, shape=shape, items=encoded, density=density),
                         allow_nan=False, separators=(',', ':')).encode()
    return payload if len(payload) <= CACHE_LIMIT else None


def _payload(db, cube, ref):
    if not ref:
        return None
    row = db.execute("""SELECT CASE WHEN fingerprint=? THEN payload ELSE prior_payload END
                      FROM annotation_contour_cache WHERE cube_id=? AND (fingerprint=? OR prior_key=?)
                      AND length(CASE WHEN fingerprint=? THEN payload ELSE prior_payload END) <= ?""",
                     (ref, str(cube), ref, ref, ref, CACHE_LIMIT)).fetchone()
    if not row or not isinstance(row[0], bytes):
        return None
    if ref.startswith('raw1:') and result_key(row[0]) != ref:
        return None
    return row[0]


def cache_issue(db, cube, job):
    if job.get('needs_refresh'):
        return job['needs_refresh']
    # A fresh generation can exceed the cache budget. Its self-contained
    # candidates remain usable until a rebuild of effective pixels is needed.
    if job.get('cache_key') is None and 'search_key' in job and job.get('cache_notice'):
        return None
    if _payload(db, cube, bound_key(job)) is None:
        return CACHE_MISSING


def load_cache(db, cube, ref):
    payload = _payload(db, cube, ref)
    if payload is not None:
        return json.loads(payload)


def cached(database, cube, ref):
    with connect_database(database) as db:
        return load_cache(db, cube, ref)


def load_bound(db, cube, job, shape):
    raw = load_cache(db, cube, bound_key(job))
    if (not raw or raw.get('search_key') != job.get('search_key')
            or raw.get('shape') != list(shape)):
        raise DataError('AUTO_CACHE_MISSING', CACHE_MISSING)
    return raw


def invalid_shape(mask, shape):
    if mask.shape != shape or not mask.any():
        return 'small'
    if mask.sum() > mask.size*.85:
        return 'large'
    y, x = np.nonzero(mask)
    h, w = shape
    if (np.ptp(y)+1 > h*.9 and np.ptp(x)+1 < w*.12 and (x.max() < w*.12 or x.min() > w*.88)) or (
        np.ptp(x)+1 > w*.9 and np.ptp(y)+1 < h*.12 and (y.max() < h*.12 or y.min() > h*.88)):
        return 'strip'


def filter_masks(items, blank, request, check, previous=(), references=None):
    """Largest first. Keep decided candidates immutable, including manual subdivisions."""
    stats = dict(density=request.points_per_side, raw=len(items), small=0, large=0, strip=0,
                 duplicate=0, covered=0, overlap=0, unprocessed=0)
    refs = references if references is not None else {}
    refs.update({str(c['mask_index']): c['candidate_ref'] for c in previous if 'mask_index' in c})
    fixed = [c for c in previous if c['status'] != 'pending' or c.get('parent_ref')]
    # Deferral and manual subdivision must survive filtering, including when
    # all pixels are temporarily occupied. Keep their original extent for undo.
    candidates = []
    for c in fixed:
        if c['status'] in ('pending', 'trim', 'later'):
            raw = decode_rle(c['original_rows'], blank.shape)
            core = trim_mask(raw, c['edge_trim']['radius']) & blank
            if c.get('spectral_excluded'):
                core &= ~decode_rle(c['spectral_excluded'], blank.shape)
            rows = encode_rle(core)
            if rows != c['rows']:
                c = dict(c, rows=rows, pixel_count=int(core.sum()), batch_allowed=False)
                if c.get('parent_ref') or not c['pixel_count']:
                    reason = '人工拆分区域，请逐块指定类别' if c['pixel_count'] else '已被覆盖，请排除或撤销覆盖'
                    c.update(risk='unknown', recommendation=dict(label_id=None, reason=reason),
                             origin=dict(model=None, model_id=None, mapping={}))
        candidates.append(c)
    fixed_ids = {c.get('mask_index') for c in fixed}
    # A label map of candidate owners bounds duplicate checks to one pass per mask.
    owners = np.zeros(blank.shape, np.int32)
    def area(pair):
        item = pair[1]
        return item['area'] if 'area' in item else int(decode(item, blank.shape).sum())
    order = sorted(enumerate(items), key=area, reverse=True)
    runs = 0
    for position, (index, item) in enumerate(order):
        check()
        if len(candidates) >= LIMIT:
            stats['unprocessed'] = sum(i not in fixed_ids for i, _ in order[position:])
            break
        mask = decode(item, blank.shape)
        reason = invalid_shape(mask, blank.shape)
        if reason:
            stats[reason] += 1
            continue
        trimmed = trim_mask(mask, request.edge_trim_radius)
        if index in fixed_ids:
            if not (trimmed & blank).any() and any(
                    c.get('mask_index') == index and c['status'] in ('later', 'trim') for c in fixed):
                stats['covered'] += 1
            owners[trimmed] = index+1
            continue
        core = trimmed & blank
        pixels = int(core.sum())
        if pixels < request.min_pixels:
            stats['covered' if trimmed.sum() >= request.min_pixels else 'small'] += 1
            continue
        overlap = np.bincount(owners[core])[1:]
        if overlap.size and overlap.max() >= pixels*.85:
            stats['duplicate'] += 1
            continue
        if overlap.size:
            stats['overlap'] += 1
            for previous_item in candidates:
                i = previous_item.get('mask_index')
                if (previous_item['status'] == 'pending' and i is not None and i < len(overlap)
                        and overlap[i] and not previous_item.get('parent_ref')):
                    previous_item['overlap'] = True
        owners[core] = index+1
        border = np.concatenate((mask[0], mask[-1], mask[1:-1,0], mask[1:-1,-1]))
        rows, original = encode_rle(core), encode_rle(mask)
        runs += len(rows)+len(original)
        if runs > 200000:
            raise DataError('AUTO_COMPLEX', '轮廓过于破碎，请裁剪图片或使用手绘工具')
        candidates.append(dict(candidate_ref=refs.setdefault(str(index), 'ac-'+uuid4().hex),
            mask_index=index, status='pending', rows=rows, original_rows=original, pixel_count=pixels,
            predicted_iou=item.get('predicted_iou'), stability_score=item.get('stability_score'),
            edge_trim=trim_summary(mask, trimmed, request.edge_trim_radius),
            area_fraction=float(mask.mean()), border_fraction=float(border.mean()), overlap=bool(overlap.size)))
    # Reuse stable ordering as well as references. Undo targets the same logical candidate.
    old_order = {ref: i for i, ref in enumerate(refs.values())}
    for c in previous:
        old_order.setdefault(c['candidate_ref'], len(old_order))
    candidates.sort(key=lambda c: old_order.get(c['candidate_ref'], len(old_order)))
    stats['at_limit'] = len(candidates) >= LIMIT
    return candidates, stats
