"""Region voting v1. Geometry and prediction only, with separate state and class planes."""
import csv
from io import BytesIO, StringIO
import json

import numpy as np
from PIL import Image

from spectrumagent.data import DataError

VERSION = 'region_vote.v1'
PARAMETERS = dict(weight='one_per_valid_pixel', rule='unique_maximum', threshold=None)
STATUS = ('outside', 'winner', 'tie', 'empty')
NOTE = ('得票率仅描述区域内部一致程度，不代表概率或准确率。整区补色不增加有效预测。'
        '区域数不等同于独立实物数。')


def require(condition, message='投票来源或归档校验失败，请核对原记录。'):
    if not condition:
        raise DataError('REGION_VOTE_INVALID', message)


def align(regions, full, box):
    require(regions.ndim == 2 and regions.dtype.kind in 'iu' and not np.any(regions < 0)
            and list(regions.shape) == full, '实例轮廓编码或原图坐标不匹配。')
    a, b, c, d = box
    require(all(type(x) is int for x in box) and 0 <= a < b <= full[0] and 0 <= c < d <= full[1],
            '裁剪范围无效。')
    crop = regions[a:b, c:d]
    if crop.size != regions.size:
        ids, counts = np.unique(regions, return_counts=True)
        kept, sizes = np.unique(crop[crop > 0], return_counts=True)
        require(np.array_equal(counts[np.searchsorted(ids, kept)], sizes),
                '裁剪边界截断了标注区域，不能作为完整区域投票。')
    return crop


def vote(prediction, valid, reason, regions, classes):
    require(prediction.ndim == 2 and prediction.size and prediction.shape == valid.shape == reason.shape == regions.shape
            and prediction.dtype.kind in 'iu' and valid.dtype == np.bool_ and reason.dtype.kind in 'iu'
            and regions.dtype.kind in 'iu' and not np.any(regions < 0), '预测、有效位、排除原因或轮廓的尺寸或编码不匹配。')
    require(np.array_equal(reason == 0, valid) and np.all((reason >= 0) & (reason <= 4))
            and not np.any(prediction[~valid]), '原有效位与预测或排除原因冲突。')
    keys = sorted(classes, key=int)
    require(keys and all(str(int(k)) == k and -(2**63) <= int(k) < 2**63 for k in keys))
    labels = np.array(keys, dtype=np.int64)
    require((prediction.dtype.kind != 'u' or np.all(prediction <= np.iinfo(np.int64).max))
            and np.isin(prediction[valid].astype(np.int64), labels).all(), '存在未登记的预测类别。')
    # Work in dense ordinal space, never index by the largest class or instance ID.
    ids, inverse, totals = np.unique(regions.ravel(), return_inverse=True, return_counts=True)
    require(ids[-1] > 0, '当前范围内没有已保存的正编号区域。')
    inverse = inverse.ravel()
    # A representative pixel inside the instance, even for non-convex contours.
    middle = np.argsort(inverse, kind='stable')[np.cumsum(totals)-1-totals//2]
    inside = regions > 0
    voters = inside & valid
    rows = inverse[voters.ravel()]
    cols = np.searchsorted(labels, prediction[voters].astype(np.int64))
    counts = np.bincount(rows * len(keys) + cols, minlength=len(ids)*len(keys)).reshape(len(ids), -1)
    status = np.zeros(len(ids), np.uint8)
    winner = np.zeros(len(ids), np.int64)
    details = []
    for i, rid in enumerate(ids):
        if not rid:
            continue
        values = counts[i].tolist()
        n, total = sum(values), int(totals[i])
        high, second = sorted(values+[0], reverse=True)[:2]
        margin = high - second
        status[i] = 3 if not n else 2 if not margin else 1
        key = keys[values.index(high)] if margin else None
        if key is not None:
            winner[i] = int(key)
        y, x = divmod(int(middle[i]), regions.shape[1])
        details.append(dict(region_id=str(rid), total=total, valid=n, coverage=n/total,
                            counts=dict(zip(keys, values)), shares={k:v/n if n else None for k,v in zip(keys, values)},
                            winner=key, top_share=high/n if n else None, margin=margin,
                            margin_share=margin/n if n else None, status=STATUS[status[i]], x=x, y=y))
    state = status[inverse].reshape(regions.shape)
    classified = voters & (state == 1)
    matrix = winner[inverse].reshape(regions.shape)
    arrays = dict(annotation_regions=regions, region_status=state, region_class=np.where(classified, matrix, 0),
                  class_valid=classified, vote_mask=voters, display_class=matrix)
    return details, arrays


def render(arrays, colors, only_valid):
    state = arrays['region_status']
    show = arrays['vote_mask'] if only_valid else state != 0
    rgb = np.full((*state.shape, 3), (10, 17, 25), dtype=np.uint8)
    rgb[show & (state == 2)] = (255, 206, 66)
    rgb[show & (state == 3)] = (151, 163, 184)
    for key, color in colors.items():
        require(len(color) == 7 and color.startswith('#'))
        rgb[show & (state == 1) & (arrays['display_class'] == int(key))] = tuple(bytes.fromhex(color[1:]))
    return Image.fromarray(rgb)


def png(image):
    out = BytesIO()
    image.save(out, format='PNG')
    return out.getvalue()


def products(details, arrays, colors):
    data = BytesIO()
    np.savez_compressed(data, **arrays)
    table = StringIO(newline='')
    columns = [k for k in details[0] if k not in ('counts','shares')]
    keys = sorted(colors, key=int)
    writer = csv.writer(table)
    writer.writerow(columns+[f'{field}_{key}' for field in ('counts','shares') for key in keys])
    for row in details:
        writer.writerow([row[k] for k in columns]+[row[field][k] for field in ('counts','shares') for k in keys])
    return {'regions.csv': table.getvalue().encode('utf-8-sig'), 'regions.npz': data.getvalue(),
            'details.json': json.dumps(details, allow_nan=False, separators=(',', ':')).encode(),
            'whole.png': png(render(arrays, colors, False)), 'valid.png': png(render(arrays, colors, True))}
