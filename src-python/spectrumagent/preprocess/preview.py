"""Read-only, paired image trials. No run engine submission or persisted fitting."""
from copy import deepcopy
from hashlib import sha256

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.operator_catalog import LEGACY_AI, ai_operators
from spectrumagent.parameter_feedback import Issue, Recommendation
from .run import fit_standard
from .registry import PreprocessError

ALGORITHM = 'balanced_rank_pcg64_v1'
SEED = 5101
MAX_CELLS = 1_048_576


class Invalid(ValueError):
    def __init__(self, message, field='image', code='preview_input', options=(), basis=''):
        super().__init__(message)
        rec = Recommendation(tuple(options), basis) if options else None
        self.issue = Issue(field, code, message, rec).details()


def apply_changes(steps, changes):
    result = deepcopy(steps)
    for offset, change in enumerate(changes):
        matches = [i for i, step in enumerate(result, 1) if step['op'] == change.op]
        if change.step and change.step not in matches:
            raise Invalid('指定位置的算子不匹配，请核对步骤。', 'step')
        if change.append or not matches:
            result.append(dict(op=change.op, version=1, params={}))
            index = len(result)
        elif change.step or len(matches) == 1:
            index = change.step or matches[0]
        else:
            issue = Invalid(f'{change.op} 出现在第 {matches} 步，要改哪一步？', 'step', 'ambiguous_step')
            issue.offset = offset
            raise issue
        fields = change.model_dump(exclude_unset=True, exclude={'op','step','append'})
        if change.op == 'resample' and ('target' in fields or 'grid_nm' in fields):
            result[index-1]['params'].pop('target' if 'grid_nm' in fields else 'grid_nm', None)
        result[index-1]['params'].update(fields)
    return result


def validate(operators, plans, bands):
    normalized = {}
    for letter, steps in plans.items():
        if len(steps) > 12:
            raise Invalid(f'{letter} 超过 12 步，不能省略后续步骤。', 'steps')
        for i, step in enumerate(steps, 1):
            op, p = step['op'], step['params']
            loc = f'{letter} 第{i}步 {op}'
            if op not in LEGACY_AI or op not in ai_operators() or step['version'] != 1:
                raise Invalid(loc + ' 当前不支持试算，无法评价整条链。', 'steps')
            model = operators.resolve(op, step['version']).model
            for key, field in model.model_fields.items():
                if field.is_required() and key not in p:
                    label = {'window':'奇数窗口', 'polyorder':'多项式阶数', 'order':'求导阶数（1 或 2）',
                             'method':'标准化方法（standard、minmax、area 或 vector）'}[key]
                    raise Invalid(f'{loc} 缺少{label}，要用多少或哪一种？', f'{letter}.{i}.{key}', 'required')
            if op.startswith('sg_'):
                w, poly = p['window'], p['polyorder']
                order = p.get('order', 0)
                if op == 'sg_derivative' and order not in (1, 2):
                    raise Invalid(f'{loc} 求导阶数 {order} 只能选 1 或 2。', f'{letter}.{i}.order')
                if poly < 0 or poly > 32:
                    raise Invalid(f'{loc} 多项式阶数 {poly} 应为非负整数，试算上限 32，且须小于窗口。',
                                  f'{letter}.{i}.polyorder')
                high = min(513, bands) if p.get('mode','interp') == 'interp' else 513
                legal = range(1 + 2*((poly+1)//2), high+1, 2)
                if w not in legal:
                    near = sorted(legal, key=lambda n: abs(w-n))[:2]
                    why = f'须为大于多项式阶数 {poly} 的奇数，当前上限 {high}（interp 还受输入 {bands} 波段限制）'
                    raise Invalid(f'{loc} 窗口 {w} {why}。', f'{letter}.{i}.window', 'sg_window', near,
                                  '保持阶数和边界模式的邻近合法窗口')
            try:
                operators.parse_pipeline({'steps':[step]})
            except PreprocessError as exc:
                raise Invalid(loc + ' 参数不适用，请核对方法、边界模式和零分母规则。', f'{letter}.{i}') from exc
        normalized[letter] = operators.effective_definition({'steps':steps})['steps']
    return normalized


def sample(labels, index, region, bands, check):
    """Choose ranks per class independent of stripe boundaries. Preserve raster order."""
    if labels.dtype != np.int32 or labels.min() < -2:
        raise Invalid('已保存标注编码无效。')
    labeled = labels.max() >= 0
    if labeled != (region == 'labeled'):
        raise Invalid('已有标签时仅支持已标区域。' if labeled else
                      '没有已保存的标注像素。若要试算无标签有效区域，请明确范围。')
    flat = labels.ravel()
    counts = {}
    for start in range(0, flat.size, 65536):
        check()
        block = flat[start:start+65536]
        values, sizes = np.unique(block[block >= (0 if labeled else -1)], return_counts=True)
        for value, size in zip(values, sizes):
            counts[int(value)] = counts.get(int(value), 0) + int(size)
    cap = min(2048, MAX_CELLS // bands)
    if not counts:
        raise Invalid('不确定像素已排除，没有可处理光谱。')
    if len(counts) > min(cap, 128) or labeled and any(str(k) not in index for k in counts):
        raise Invalid('类别超过抽样预算或已保存类别索引不完整。')
    remaining = min(cap, sum(counts.values()))
    rng = np.random.Generator(np.random.PCG64(SEED))
    positions, strata = [], []
    for j, key in enumerate(sorted(counts, key=lambda k: (counts[k], k))):
        count = counts[key]
        take = min(count, remaining // (len(counts)-j))
        remaining -= take
        ranks = np.sort(rng.choice(count, take, replace=False, shuffle=False))
        seen = 0
        for start in range(0, flat.size, 262144):
            check()
            hits = np.flatnonzero(flat[start:start+262144] == key)
            end = seen + len(hits)
            selected = ranks[(ranks >= seen) & (ranks < end)]
            positions.extend((start + hits[selected-seen]).tolist())
            seen = end
        strata.append((key, count, take))
    positions = np.asarray(sorted(positions), dtype='<i8')
    return positions, strata, sha256(positions.tobytes()).hexdigest()


def read_sample(dataset, positions, operators, check):
    from .run import read_hdr
    from .operators.reflectance import resolve_branch
    height, columns, bands = dataset.shape
    width = max(1, MAX_CELLS // bands)
    hdr = read_hdr(dataset)

    def initial_block():
        # Match RunEngine's default first 32 lines without allocating the full block.
        for y in range(min(height, 32)):
            for x in range(0, columns, width):
                check()
                yield np.asarray(dataset.read_region(y, y+1, x, min(columns, x+width)), dtype=float)

    _, branch = resolve_branch(hdr, initial_block())
    convert = operators.prepare({'steps':[dict(op='reflectance', version=1,
                                                params=dict(hdr=hdr, branch=branch, guard='clip'))]})
    rows, cols = np.divmod(positions, dataset.shape[1])
    spectra = np.empty((len(rows), bands), dtype=float)
    clipped = 0
    for row in np.unique(rows):
        check()
        left, right = np.searchsorted(rows, [row, row+1])
        # Same logical lines and selected pixels as BoundedInput. Bound very wide lines too.
        while left < right:
            x = int(cols[left])
            stop = min(int(np.searchsorted(cols[left:right], x+width))+left, right)
            raw = dataset.read_region(int(row), int(row)+1, x, int(cols[stop-1])+1)[0]
            result = convert(raw[cols[left:stop]-x])
            meta = result.steps[0]['meta']
            clipped += meta['negative_clipped']
            spectra[left:stop] = result.spectra
            left = stop
    return spectra, branch, clipped


def transform(runner, spectra, plans, axis, check):
    finite = np.isfinite(spectra).all(axis=1)
    if not finite.any():
        raise Invalid('校正后没有全波段有限的光谱，无法配对。')
    outputs = {'输入':spectra}
    units = {'输入':'反射率'}
    notes = []
    for name, steps in plans.items():
        x, unit = spectra, '反射率'
        pipeline = runner.operators.parse_pipeline({'steps':steps})
        for i, step in enumerate(pipeline.steps, 1):
            check()
            label = f'{name} 第{i}步'
            p = step.params
            fit = None
            try:
                if step.op == 'standardize' and p['method'] in ('standard','minmax'):
                    if not np.isfinite(x[finite]).all():
                        raise Invalid(label + ' 前序产生非有限值，不能更换拟合成员。')
                    fit = fit_standard(lambda: (x[finite],), p)
                    notes.append(f"{label} 在固定 {int(finite.sum())} 条开发谱拟合，可能不同于全量")
                apply = runner._prepare_step(step, fit)
                result = np.full_like(spectra, np.nan)
                valid = np.flatnonzero(np.isfinite(x).all(axis=1))
                zero = 0
                for start in range(0, len(valid), 128):
                    check()
                    ids = valid[start:start+128]
                    out = apply(x[ids], wavelengths=axis)
                    result[ids] = out.spectra
                    meta = out.steps[0]['meta']
                    zero += meta.get('zero_std_count', meta.get('zero_scale_count', 0))
                if fit:
                    zero = fit[1]['zero_scale_count']
                if zero:
                    notes.append(f"{label} 零分母 {zero} {'波段' if fit else '条'}，按 {p['zero_std']} 处理")
                x = result
            except (DataError, FloatingPointError, np.linalg.LinAlgError, ValueError) as exc:
                if isinstance(exc, Invalid):
                    raise
                if getattr(exc, 'code', '') in ('NORMALIZATION_DEGENERATE', 'SCATTER_MODEL_DEGENERATE'):
                    raise Invalid(label+' 出现零方差或零分母，当前为 error。可明确改用 zeros 或 nan。',
                                  f'{name}.{i}.zero_std', 'zero_scale', ('zeros','nan'), '影像算子零分母策略') from exc
                raise Invalid(label+' 计算失败，请核对窗口、阶数和输入数值。', f'{name}.{i}') from exc
            if step.op == 'sg_derivative':
                if p['order'] > p['polyorder']:
                    notes.append(label+' 求导阶数高于多项式阶数，拟合多项式的该阶导数为零')
                unit += f"/波段序号^{p['order']}"
            elif step.op in ('standardize','snv'):
                unit = f"{p.get('method', 'SNV')}（{unit}，无量纲）"
        outputs[name], units[name] = x, unit
    valid = {k:np.isfinite(v).all(axis=1) for k,v in outputs.items()}
    common = np.logical_and.reduce(list(valid.values()))
    counts = {k:int(v.sum()) for k,v in valid.items()}
    if not common.any():
        raise Invalid(f'抽取 {len(spectra)} 条，各自全谱有效 {counts}，无共同有效光谱，无法比较。')
    return dict(outputs=outputs, common=common, units=units, counts=counts, notes=notes)


def interval(entry, nm):
    axis = entry['axis']
    if nm:
        if entry['axis_unit'] != 'nm':
            raise Invalid('缺少可信波长单位或递增轴，只能显示波段序号。', 'nm')
        if not axis[0] <= nm[0] < nm[1] <= axis[-1]:
            raise Invalid(f'请在 {axis[0]:g}–{axis[-1]:g} nm 范围内指定递增区间。', 'nm')
        part = slice(*[int(np.searchsorted(axis, n, side)) for n, side in zip(nm, ('left','right'))])
        if part.stop-part.start < 3:
            raise Invalid('范围不足 3 个实测波段，无法比较局部起伏。', 'nm')
        return part
    return slice(None)


def metrics(entry, nm=None, *, curves=False, reference_unit='反射率'):
    part = interval(entry, nm)
    paired = entry['common']
    axis = entry['axis'][part]
    rows = {}
    base = entry['outputs']['输入'][paired, part]
    def rough(x):
        return np.abs(np.diff(x, n=2, axis=1)).mean(axis=1)
    with np.errstate(over='raise', invalid='raise'):
        original = rough(base) if len(axis) >= 3 else None
        for name, matrix in entry['outputs'].items():
            x = matrix[paired, part]
            unit = entry['units'][name]
            item = dict(unit=unit, valid=entry['counts'][name])
            if curves:
                item['values'] = np.median(x, axis=0).tolist()
            if original is not None:
                local = rough(x)
                item['rough'] = float(np.median(local))
            if name != '输入' and unit == reference_unit:
                item['rms'] = float(np.median(np.sqrt(np.mean((x-base)**2, axis=1))))
                if original is not None:
                    item['delta'] = float(np.median(local-original))
            rows[name] = item
    return axis, rows
