"""Full, non-overlapping squares on final region ownership, in source coordinates."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.ndimage import distance_transform_cdt, find_objects

from spectrumagent.data import DataError

CANDIDATES = tuple(range(3, 32, 2))
MIN_PERCENT = 95


@dataclass(slots=True)
class Tile:
    raster: object
    region_id: str
    class_index: int
    original: int
    row: int
    col: int
    size: int
    aggregate = True
    cluster_id = 0
    zero_removed = 0

    @property
    def pixels(self):
        return [[y, x] for y in range(self.row, self.row+self.size)
                for x in range(self.col, self.col+self.size)]


@dataclass(slots=True)
class Region:
    raster: object
    region_id: str
    class_index: int
    top: int
    left: int
    mask: np.ndarray

    @property
    def label(self):
        return self.raster.snapshot.document['classes'][self.class_index]['name']

    def capacity(self):
        # Padding counts the outside as background, including for rectangular masks.
        distance = distance_transform_cdt(np.pad(self.mask, 1), metric='chessboard')
        return 2*int(distance.max())-1

    def tiles(self, size):
        n = int(self.mask.sum())
        for row, col in origins(self.mask, size):
            yield Tile(self.raster, self.region_id, self.class_index, n,
                       self.top+row, self.left+col, size)


def regions(raster, owner, index, valid):
    """Index all final bounding boxes once instead of scanning the image per ROI."""
    if not index:
        return
    labels = raster.snapshot.label_map
    classes = {r['region_id']: r['class_index'] for r in raster.snapshot.document['regions']
               if r['op'] == 'add'}
    bounds = find_objects(np.where(valid, owner+1, 0), max_label=len(index))
    for i, box in enumerate(bounds):
        if box is None:
            continue
        key = index[i]['region_id']
        mask = valid[box] & (owner[box] == i)
        if np.any(labels[box][mask] != classes[key]):
            raise DataError('EXTRACTION_INVALID', '最终区域类别与标签图不一致')
        yield Region(raster, key, classes[key], box[0].start, box[1].start, mask)


def origins(mask, k):
    """Maximize complete squares on one regular grid. Ties favor central blocks."""
    h, w = mask.shape
    if k > min(h, w):
        return
    prefix = np.zeros((h+1, w+1), dtype=np.int64)
    np.cumsum(mask, axis=0, out=prefix[1:, 1:])
    np.cumsum(prefix, axis=1, out=prefix)
    sums = prefix[k:, k:] - prefix[:-k, k:] - prefix[k:, :-k] + prefix[:-k, :-k]
    y, x = np.nonzero(sums == k*k)
    if not y.size:
        return
    # Two origins have the same remainder iff they lie on the same grid.
    phase = (y % k)*k + x % k
    counts = np.bincount(phase)
    costs = np.bincount(phase, weights=(2*y + k - h)**2 + (2*x + k - w)**2)
    costs[counts < counts.max()] = np.inf
    keep = phase == costs.argmin()
    yield from zip(y[keep].tolist(), x[keep].tolist())


def recommendation(items):
    """Largest common odd size with >=95% geometric coverage in every class."""
    capacities = defaultdict(list)
    for item in items:
        capacities[item.label].append(item.capacity())
    best = None
    candidates = []
    for size in CANDIDATES:
        counts = [sum(n >= size for n in values) for values in capacities.values()]
        candidates.append(dict(size=size, covered=sum(counts)))
        if counts and all(n*100 >= len(values)*MIN_PERCENT
                          for n, values in zip(counts, capacities.values())):
            best = size
    return dict(recommended=best or CANDIDATES[0], meets_goal=best is not None,
                threshold=MIN_PERCENT, candidates=candidates)


def summarize(items, rasters, groups, size, advice):
    # Counts and preview positions both come from the *retained* blocks.
    classes, images = {}, {}
    positions = {r.source_id: [] for r in rasters}
    for r in rasters:
        name = Path(r.paths.get('source/header', '')).stem
        images[r.source_id] = dict(name=name, total=0, covered=0, rows=0)
    used = Counter()
    for g in groups:
        positions[g.raster.source_id].append([g.row, g.col])
        used[g.raster.source_id, g.region_id] += 1
    for item in items:
        key = item.raster.source_id
        count = used[key, item.region_id]
        cls = classes.setdefault(item.label, dict(name=item.label, total=0, covered=0, rows=0, sources=0))
        for row in (cls, images[key]):
            row['total'] += 1
            row['covered'] += int(count > 0)
            row['rows'] += count
    sources = {(item.label, item.raster.source_id) for item in items
               if (item.raster.source_id, item.region_id) in used}
    for label, _ in sources:
        classes[label]['sources'] += 1
    return (dict(**advice, size=size, covered=len(used), rows=len(groups),
                 classes=list(classes.values()), images=list(images.values())),
            list(positions.values()), {sid+':'+rid for sid, rid in used})



def render(raster, owner, positions, k):
    """Only render the requested source. No image data enters chat storage."""
    import base64
    from io import BytesIO
    from PIL import Image, ImageDraw

    ds = raster.dataset
    h, w, bands = ds.shape
    step = max(1, (max(h, w)+2047)//2048)
    # Stay under the native 8 MiB response limit even for noisy previews.
    while ((h+step-1)//step)*((w+step-1)//step) > 1_450_000:
        step += 1
    channels = [round((bands-1)*fraction) for fraction in (.8, .5, .2)]
    indices = sorted(set(channels))
    raw = ds.read_subimage(list(range(0, h, step)), list(range(0, w, step)), indices)
    rgb = np.zeros((*raw.shape[:2], 3), dtype=np.uint8)
    for i, band in enumerate(channels):
        values = raw[:, :, indices.index(band)].astype(np.float64)
        valid = np.isfinite(values)
        if valid.any():
            lo, hi = np.percentile(values[valid], [1, 99.5])
            if hi > lo:
                rgb[:, :, i][valid] = np.clip((values[valid]-lo)*255/(hi-lo), 0, 255)

    used = {int(owner[y, x]) for y, x in positions}
    region = owner[::step, ::step]
    missed = (region >= 0) & (raster.snapshot.label_map[::step, ::step] >= 0) & ~np.isin(region, list(used))
    layer = Image.fromarray(missed.astype(np.uint8))
    layer.putpalette([0,0,0, 255,149,43, 15,199,151, 65,255,194])
    layer.info['transparency'] = bytes([0,205,100,255])
    draw = ImageDraw.Draw(layer)
    for y, x in positions:
        draw.rectangle((x//step, y//step, (x+k-1)//step, (y+k-1)//step),
                       fill=2, outline=3)

    def encode(image):
        data = BytesIO()
        image.save(data, format='PNG', compress_level=2)
        return base64.b64encode(data.getvalue()).decode('ascii')

    return dict(image=encode(Image.fromarray(rgb)), overlay=encode(layer), step=step)
