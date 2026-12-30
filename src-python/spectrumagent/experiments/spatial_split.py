"""Single-axis workspace split. Only local previews carry ROI geometry."""
import base64
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import json
from uuid import uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.workflow_rules import training_inspectable
from spectrumagent.data import DataError
from .workspace_training import read_snapshot, snapshot_regions


def latest(dialogue, owner, revision, preview_id=None):
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        row = db.execute("SELECT result_summary FROM agent_step WHERE session_id=? "
                         "AND tool='experiments.workspace_split' AND status='ok' "
                         "AND json_extract(result_summary,'$.spatial_id') IS NOT NULL ORDER BY seq DESC LIMIT 1",
                         (owner,)).fetchone()
    card = json.loads(row[0]) if row else {}
    if card.get('spatial_revision') != revision:
        card = {}
    if preview_id and card.get('spatial_id') != preview_id:
        raise DataError('INVALID_SPLIT', '划分预览已更新，请使用最新预览。', reason_code='spatial_preview_stale')
    return card


def current(dialogue, owner):
    record = dialogue._read(owner)
    if not (record and training_inspectable(active=record['active'], status=record['run_status'])
            and record['document'].get('workspace_selection')):
        raise DataError('SPATIAL_DRAFT_REQUIRED', '请先从已保存标注建立可编辑的工作台训练方案。')
    return record


def geometry(regions):
    # Use pixel centres and outer pixel edges in the original image coordinates.
    from scipy.ndimage import find_objects, center_of_mass
    ids, dense = np.unique(regions, return_inverse=True)
    dense = dense.reshape(regions.shape).astype(np.int32) + int(ids[0] != 0)
    ids = ids[ids > 0]
    bounds = find_objects(dense)
    centres = center_of_mass(dense > 0, dense, range(1, len(ids)+1))
    items = [[float(x)+.5, float(y)+.5, c.start, r.start, c.stop, r.stop]
             for (r, c), (y, x) in zip(bounds, centres)]
    return ids, dense, items


def line_position(settings, number):
    return settings['overrides'].get(str(number), settings['position'])


@lru_cache(maxsize=64)
def measurements(path, digest):
    # Cache only small immutable-snapshot measurements. Apply always verifies the file again.
    regions = read_snapshot(path, digest)
    ids, _, items = geometry(regions)
    return ids, items, regions.shape


def partition(record, row, settings, *, render=False, preview_only=False):
    if preview_only:
        ids, items, (h, w) = measurements(Path(record['sources'][row['roi_ref']]), row['roi_sha256'])
    else:
        regions = snapshot_regions(record, row)
        ids, dense, items = geometry(regions)
        h, w = regions.shape
    axis = int(settings['axis'] == 'horizontal')
    low, high = 0, (h if axis else w)
    if settings['basis'] == 'annotations':
        low = min(r[axis+2] for r in items)
        high = max(r[axis+4] for r in items)
    fraction = line_position(settings, row['number'])
    cut = low + fraction * (high-low)
    held = [int(i) for i, r in zip(ids, items) if (r[axis] < cut) == (settings['test_side'] == 'before')]
    crossing = sum(r[axis+2] < cut < r[axis+4] for r in items)
    if not render:
        return dict(total=len(items), test_ids=held, fraction=fraction, spatial=settings), crossing
    from PIL import Image
    image = Image.fromarray(dense)
    image.thumbnail((720, 720), Image.Resampling.NEAREST)
    values = np.asarray(image)
    buffer = BytesIO()
    Image.fromarray(np.stack([((values >> n) & 255).astype('uint8') for n in (0,8,16)], axis=-1)).save(buffer, 'PNG')
    return dict(width=w, height=h, low=low, high=high, regions=items, cube_id=row['cube_id'],
                mask=base64.b64encode(buffer.getvalue()).decode('ascii'))


def preview(dialogue, owner, patch, *, preview_id=None):
    record = current(dialogue, owner)
    previous = latest(dialogue, owner, record['revision'], preview_id)
    applied = next((m['region_split']['spatial'] for m in record['document']['train']['members']
                    if (m.get('region_split') or {}).get('spatial')), None)
    settings = json.loads(previous['spatial_json']) if previous else (applied or dict(
        axis='vertical', basis='annotations', position=.5, test_side='after', overrides={}))
    rows = record['document']['workspace_selection']
    number = patch.get('image_number')
    numbers = [r['number'] for r in rows]
    if number is not None and number not in numbers:
        raise DataError('SPATIAL_POSITION_INVALID', '图片编号不在当前方案内。')
    if any(k in patch and patch[k] != settings[k] for k in ('axis', 'basis')):
        settings['overrides'] = {}
    for key in ('axis', 'basis', 'test_side'):
        if key in patch:
            settings[key] = patch[key]
    if 'position' in patch or 'shift' in patch:
        pos = patch.get('position', line_position(settings, number) + patch.get('shift', 0))
        if not 0 < pos < 1:
            raise DataError('SPATIAL_POSITION_INVALID', '分界线超出范围。')
        if number is None:
            settings.update(position=pos, overrides={})
        else:
            settings['overrides'][str(number)] = pos
    held = total = crossing = 0
    invalid = []
    for row in rows:
        plan, count = partition(record, row, settings, preview_only=True)
        n = len(plan['test_ids'])
        if n in (0, plan['total']):
            invalid.append(row['number'])
        held += n
        total += plan['total']
        crossing += count
    no_test = record['document'].get('test_usage') == 'none'
    return dict(spatial_id=str(uuid4()), spatial_revision=record['revision'],
                spatial_json=json.dumps(settings, separators=(',', ':')), image_count=len(rows),
                image_number=number or numbers[0], training_regions=total-held, test_regions=held,
                **({'image_numbers': numbers} if record['document'].get('inference_reserve') else {}),
                crossing=crossing, invalid_images='、'.join(map(str, invalid)), no_test=no_test)


def image(dialogue, owner, preview_id, number):
    record = current(dialogue, owner)
    card = latest(dialogue, owner, record['revision'], preview_id)
    rows = record['document']['workspace_selection']
    row = next((r for r in rows if r['number'] == number), None)
    if row is None:
        raise DataError('INVALID_SPLIT', '图片编号超出预览范围。', reason_code='spatial_image_out_of_range')
    return partition(record, row, json.loads(card['spatial_json']), render=True)


def report_maps(config, sources, exports):
    """Render the saved assignment, never recalculate membership from a live draft."""
    from PIL import Image, ImageDraw
    from .workspace_training import verified_output

    root = (exports / 'workspace-training').resolve()
    for number, member in enumerate(config['train'].get('members', []), 1):
        plan = member.get('region_split') or {}
        line = plan.get('spatial')
        if not line:
            continue
        try:
            path = Path(member['roi_path']).resolve(strict=True)
            if path.parent.parent != root:
                raise ValueError
            digest = sources[str(path)]['sha256']
            verified_output(path, digest)
            regions = read_snapshot(path, digest)
            ids = np.unique(regions)
            ids = ids[ids > 0]
            held = plan['test_ids']
            if len(ids) != plan['total'] or not np.isin(held, ids).all():
                raise ValueError
        except (DataError, OSError, ValueError, KeyError):
            yield None, None, f'第 {number} 张标注快照缺失或无法核验，未生成划分图。'
            continue
        horizontal = line['axis'] == 'horizontal'
        length = regions.shape[0 if horizontal else 1]
        low, high = 0, length
        if line['basis'] == 'annotations':
            indices = np.flatnonzero(np.any(regions > 0, axis=1 if horizontal else 0))
            low, high = indices[0], indices[-1]+1
        fraction = plan['fraction']
        position = (low + fraction*(high-low))/length
        mask = (regions > 0).astype(np.uint8) + np.isin(regions, held).astype(np.uint8)
        image = Image.fromarray(mask)
        image.thumbnail((720, 720), Image.Resampling.NEAREST)
        image.putpalette([19,34,46, 28,146,255, 255,108,20, 255,240,90])
        w, h = image.size
        index = min((h if horizontal else w)-1, int(position*(h if horizontal else w)))
        ImageDraw.Draw(image).line((0,index,w,index) if horizontal else (index,0,index,h), fill=3, width=1)
        buffer = BytesIO()
        image.save(buffer, 'PNG')
        basis = '标注外接框' if line['basis']=='annotations' else '整幅图'
        side = ('上','下') if horizontal else ('左','右')
        no_test = config.get('test_usage') == 'none' or config.get('test') is None
        held_label = '留出' if no_test else '测试'
        side_suffix = '侧留出（不设测试集，可供推理）' if no_test else '侧测试'
        caption = (f'第 {number} 张 · 训练 {len(ids)-len(held)} 区域 · {held_label} {len(held)} 区域 · '
                   f'{basis}自{side[0]} {fraction:.2%} · {side[int(line["test_side"]=="after")]}{side_suffix}')
        yield f'spatial_split_{number:03d}.png', buffer.getvalue(), caption


def answer(card):
    no_test = bool(card.get('no_test'))
    held_label = '留出' if no_test else '测试'
    tail = '（不设测试集，留出区仅保留供推理）' if no_test else ''
    return (f"空间划分预览 · 训练 {card['training_regions']} 个区域，{held_label} {card['test_regions']} 个区域{tail}。"
            f"跨线 {card['crossing']} 个，按区域重心整体归组。"
            + (f"第 {card['invalid_images']} 张有一侧为空，请调整分界线。" if card['invalid_images']
               else "请核对后点击“应用划分”。当前训练方案尚未修改。"))
