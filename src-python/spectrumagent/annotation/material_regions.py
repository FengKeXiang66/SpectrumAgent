"""Spatial evidence for material checks. Votes propose locations, never labels."""
import numpy as np
from scipy import ndimage as ndi

from . import contours, folders, references
from .edge_trim import trim_summary
from .raster import decode_rle, encode_rle


# Discovery limits only. Region verification always uses the frozen v5 parameters.
PARAMS = dict(version='material-components-v1', min_area=9, max_area_floor=36,
              area_fraction=.0005, small_fraction=.20, signal_ratio=.1,
              connectivity=4, core_width=3, compact_fill=.8, min_signal_support=.5,
              classes=8, components=3,
              runs=4096, image_runs=40000, overlap=.15)


class Scan:
    """One temporary class map per candidate, including abstentions and holes."""

    def __init__(self, data, ds, mask, check, view, budget):
        self.data, self.ds, self.check = data, ds, check
        self.mask, self.view, self.budget = mask, view, budget
        self.params = data['params']
        self.classes = {}
        for index, row in enumerate(data['examples']):
            self.classes.setdefault(row['label_id'], []).append(index)
        self.indices = list(self.classes.values())
        self.signals = np.linalg.norm(np.asarray([r['curve'] for r in data['examples']]), axis=1)
        self.votes = None

    def observe(self, coords):
        if (self.params['reason'] or self.params['max_angle'] is None
                or self.params['min_gap'] is None or len(self.classes) < 2):
            return None
        self.valid = len(coords)
        self.votes = np.zeros(self.mask.shape, np.int16)

        def collect(offset, values, distances):
            # Reduce samples within each real class before comparing runners-up.
            best = np.full(len(values), np.inf)
            second = best.copy()
            winner = np.zeros(len(values), np.int16)
            for code, indices in enumerate(self.indices, 1):
                closest = distances[:, indices].min(axis=1)
                improves = closest < best
                second = np.where(improves, best, np.minimum(second, closest))
                best[improves] = closest[improves]
                winner[improves] = code
            gap = second - best
            floor = self.signals[distances.argmin(axis=1)] * PARAMS['signal_ratio']
            reliable = ((best <= self.params['max_angle']) & (gap > references.ANGLE_TIE)
                        & (gap >= self.params['min_gap']) & (np.linalg.norm(values, axis=1) >= floor))
            y, x = coords[offset:offset+len(values)].T
            self.votes[y, x] = np.where(reliable, winner, 0)
        return collect

    def _components(self, support, minimum, item, source):
        self.check()
        labels, count = ndi.label(support, ndi.generate_binary_structure(2, 1 if PARAMS['connectivity']==4 else 2))
        if not count:
            return
        sizes = np.bincount(labels.ravel())[1:]
        if source == 'original':
            item['largest'] = int(sizes.max())
        eligible = np.flatnonzero(sizes >= PARAMS['min_area'])
        if len(eligible) > PARAMS['components']:
            self.result['incomplete'] = True
        for i in eligible[np.argsort(-sizes[eligible])[:PARAMS['components']]]:
            self.check()
            region = labels == i+1
            # A narrow cut can be part of an already verified solid part.
            # A thin edge alone never establishes a new material.
            verified_part = source != 'original' and any(
                b['source']=='original' and 'mask' in b and
                any(region[y, x:x+n].any() for y, x, n in self.masks[b['mask']])
                for b in item['blocks'])
            if not verified_part and not ndi.minimum_filter(region, size=PARAMS['core_width'], mode='constant').any():
                continue
            ys, xs = ndi.find_objects(region, max_label=1)[0]
            if sizes[i] < minimum and region[ys, xs].mean() < PARAMS['compact_fill']:
                continue
            if self.view is not None and not contours.clear_foreground(*self.view, region):
                continue
            # Independently verify the connected area, even if the whole mask
            # failed its spread, margin or support check.
            rec = (self.whole if sizes[i] == self.valid else
                   references.match(self.data, self.ds, region, self.check))
            if rec['label_id'] != item['label_id'] or not rec['reference']['passed']:
                continue
            proof = rec['reference']
            bounds = [ys.start, xs.start, ys.stop, xs.stop]
            block = dict(source=source, pixels=int(sizes[i]), bounds=bounds,
                         angle=proof['nearest'][0]['angle'], gap=proof['gap'],
                         spread=proof['spread'], support=proof['support_fraction'])
            # Count runs before allocating Python lists for a fragmented mask.
            runs = int(region[:, 0].sum() + np.count_nonzero(region[:, 1:] & ~region[:, :-1]))
            if runs <= min(self.budget[0], PARAMS['runs']):
                self.budget[0] -= runs
                block['mask'] = len(self.masks)
                self.masks.append(encode_rle(region))
            else:
                self.result['incomplete'] = True
            item['blocks'].append(block)

    def before(self, candidate, whole):
        self.whole = whole
        evidence = candidate['material']
        self.masks = candidate['material_masks'] = []
        self.result = evidence['spatial'] = dict(params=PARAMS, classes=[], codes=[], incomplete=False)
        if self.votes is None:
            self.result.update(incomplete=True, codes=['insufficient_evidence'])
            return
        counts = np.bincount(self.votes.ravel(), minlength=len(self.classes)+1)[1:]
        minimum = max(PARAMS['min_area'], min(PARAMS['max_area_floor'],
                      int(np.ceil(self.valid * PARAMS['area_fraction']))))
        self.result.update(valid=self.valid, unknown=self.valid-int(counts.sum()), min_area=minimum)
        order = np.argsort(-counts, kind='stable')
        if any(counts[i] >= PARAMS['min_area'] for i in order[PARAMS['classes']:]):
            self.result['incomplete'] = True
        for i in order[:PARAMS['classes']]:
            if not counts[i]:
                break
            row = self.data['examples'][self.indices[i][0]]
            item = dict(label_id=row['label_id'], name=row['name'], code=int(i+1),
                        pixels=int(counts[i]), fraction=float(counts[i]/self.valid), largest=0, blocks=[])
            self.result['classes'].append(item)
            self._components(self.votes == i+1, minimum, item, 'original')
        confirmed = [r for r in self.result['classes'] if r['blocks']]
        if not confirmed:
            self.result['codes'].append('insufficient_evidence')
            self.result['incomplete'] = True
            return
        self.result['primary'] = confirmed[0]['label_id']
        if len(confirmed) > 1:
            self.result['codes'].append('mixed_within_region')
            self.secondary(confirmed[1])
        elif evidence['detected_id'] and (evidence['detected_id'] != self.result['primary']
                or confirmed[0]['fraction'] < PARAMS['min_signal_support']):
            self.result['incomplete'] = True
            self.result['codes'].append('insufficient_evidence')

    def secondary(self, item):
        self.result.setdefault('secondary', item['label_id'])
        if item['fraction'] < PARAMS['small_fraction'] and 'small_secondary_region' not in self.result['codes']:
            self.result['codes'].append('small_secondary_region')

    def after(self, candidate, geometric):
        if self.votes is None or not self.result.get('primary'):
            return
        final = decode_rle(candidate['rows'], self.mask.shape)
        # Re-use original votes. Neither occupancy nor invalid pixels cast votes.
        for source, removed in (('geometry', self.mask & ~geometric), ('spectral', geometric & ~final)):
            if not removed.any():
                continue
            for item in self.result['classes']:
                if item['label_id'] == self.result.get('primary'):
                    continue
                before = len(item['blocks'])
                self._components(removed & (self.votes == item['code']), PARAMS['min_area'], item, source)
                if len(item['blocks']) > before:
                    if 'removed_other_material' not in self.result['codes']:
                        self.result['codes'].append('removed_other_material')
                    self.secondary(item)


def spatial(candidate):
    return candidate.get('material', {}).get('spatial', {})


def ranked_classes(suspects):
    # For display order only. Never turn summed (possibly overlapping) areas
    # into an image-level percentage.
    names, totals = {}, {}
    for c in suspects:
        for item in spatial(c)['classes']:
            if item['blocks']:
                key = item['label_id']
                names[key] = item['name']
                totals[key] = totals.get(key, 0) + item['pixels']
    labels = sorted(totals, key=totals.get, reverse=True)[:4]
    return labels, [names[k] for k in labels]


def protect(items, stats, shape, check):
    """Freeze image-level stops before single-subject reduction or assignment."""
    from .purification import overlaps
    owners = np.zeros(shape, np.uint8)
    for c in items:
        check()
        for y, left, n in c.get('check_rows', ()):
            owners[y, left:left+n] += 1
    reliable = []
    incomplete = bool(stats['at_limit'] or stats.get('unprocessed') or stats.get('outside_brush')
                      or stats.get('partial_index'))
    for c in items:
        check()
        s = spatial(c)
        if not s:
            continue
        incomplete |= s['incomplete']
        m = c['material']
        shared = sum(np.count_nonzero(owners[y, x:x+n] > 1) for y, x, n in c['check_rows'])
        m['initial_overlap'] |= bool(shared)
        if (s.get('primary') and m['detected_id'] == s['primary']
                and any(r['label_id']==s['primary'] and r['fraction'] >= PARAMS['min_signal_support']
                        for r in s['classes'])
                and shared <= m['checked_pixels'] * PARAMS['overlap']
                and ((c.get('predicted_iou') or 0) >= .8 and (c.get('stability_score') or 0) >= .85
                     or c.get('segmentation_evidence'))):
            reliable.append(c)
    distinct = {spatial(c)['primary'] for c in reliable}
    if len(distinct) > 1:
        for c in reliable:
            spatial(c)['codes'].append('multiple_candidates')
    elif len({c.get('material', {}).get('detected_id') for c in items
              if c.get('material', {}).get('detected_id')}) > 1:
        # A second whole-region match lacking spatial separation or contour
        # quality is evidence to review, not a second confirmed object.
        incomplete = True
        for c in items:
            s = spatial(c)
            if s and 'insufficient_evidence' not in s['codes']:
                s['codes'].append('insufficient_evidence')
    suspects = [c for c in items if is_mixed(c)]
    if suspects:
        labels, _ = ranked_classes(suspects)
        for c in suspects:
            spatial(c)['display_primary'] = labels[0]
    if suspects or incomplete:
        for c in items:
            if not c.get('material'):
                continue
            c['material'].update(review_required=True, image_mixed=bool(suspects), incomplete=incomplete)
            if incomplete and spatial(c) and 'insufficient_evidence' not in spatial(c)['codes']:
                spatial(c)['codes'].append('scope_incomplete')
            if is_mixed(c) or spatial(c).get('incomplete'):
                restore(c, shape)
    overlaps(items, shape, stats, force=True)


def restore(candidate, shape):
    """Retain the proposed cut for comparison. Review uses the full free mask."""
    rows = candidate['check_rows']
    if candidate['rows'] == rows:
        return
    candidate['proposed_rows'] = candidate['rows']
    evidence = candidate['material']
    evidence['proposed_hash'] = folders.digest(candidate['rows'])
    evidence['proposed_pixels'] = candidate['pixel_count']
    if candidate.get('purification'):
        candidate['purification']['restored'] = True
    mask = decode_rle(rows, shape)
    candidate.update(rows=rows, pixel_count=evidence['checked_pixels'], edge_trim=trim_summary(mask, mask, 0))


def is_mixed(candidate):
    return any(code in spatial(candidate).get('codes', ()) for code in
               ('multiple_candidates', 'mixed_within_region', 'removed_other_material'))
