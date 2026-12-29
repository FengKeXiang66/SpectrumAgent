"""Paired, in-memory preprocessing. No run engine, dataset publication or estimator training."""
from hashlib import sha256
from types import SimpleNamespace
from collections import defaultdict, deque

import numpy as np
from pydantic import ValidationError

from spectrumagent.csv_preprocessing import engine, models
from spectrumagent.data import DataError
from spectrumagent.experiments import schema, workspace_parameters
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.source_use import digest
from spectrumagent.parameter_feedback import display
from . import preview

Invalid = preview.Invalid
FIT = {'center', 'standard_scale', 'msc', 'pca'}
TRAIN = {**{op: models.MODELS[op] for op in ('savgol', 'snv', 'l2')},
         'center': schema.Center, 'standard_scale': schema.Standard, 'msc': schema.MSC, 'pca': schema.PCA}
NAMES = dict(savgol='SG', center='中心化', standard_scale='标准化', msc='MSC', pca='PCA',
             snv='SNV', l2='L2', absorbance='吸光度', continuum='连续统去除', crop='裁剪', resample='重采样')


def sample(labels, groups, limit, check):
    """Balance classes, then cycle groups without replacement. Regression has just one stratum."""
    rng = np.random.default_rng(preview.SEED)
    n = len(groups)
    if n < 1:
        raise Invalid('当前范围没有可用光谱。')
    buckets = defaultdict(lambda: defaultdict(deque))
    for pos, i in enumerate(rng.permutation(n)):
        if pos % 8192 == 0:
            check()
        label = labels[i] if labels is not None else None
        buckets[label][groups[i]].append(int(i))
        if len(buckets) > 128:
            raise Invalid('分类超过 128 类，请缩小训练范围。')
    pending = deque(deque(by_group.values()) for by_group in buckets.values())
    selected = []
    while pending and len(selected) < limit:
        if len(selected) % 128 == 0:
            check()
        by_group = pending.popleft()
        q = by_group.popleft()
        selected.append(q.popleft())
        if q:
            by_group.append(q)
        if by_group:
            pending.append(by_group)
    take = np.asarray(sorted(selected))
    known = {g for g in groups if g is not None}
    covered = {groups[i] for i in take} - {None}
    # Repeated group keys can be long source paths. Hash the dictionary once
    # and stream the integer membership vector instead of expanding every path.
    codes = {}
    assignments = np.fromiter((codes.setdefault(g, len(codes)) for g in groups), dtype='<u4', count=n)
    membership = digest([list(codes), sha256(assignments).hexdigest()])
    stats = dict(total=n, sampled=len(take), groups=len(known), covered=len(covered),
                 classes=len(buckets) if labels is not None else 0,
                 represented=len({labels[i] for i in take}) if labels is not None else 0,
                 grouping=membership, order=digest(take.tolist()))
    return take, stats


def describe(steps):
    def label(step):
        p = step['params']
        return NAMES[step['op']] + ' ' + ' '.join(k+'='+display(v) for k, v in p.items())
    return ' → '.join(map(label, steps)) or '输入'


def compile_steps(meta, plans):
    table = meta.get('table')
    available = models.REQUEST_MODELS if table else TRAIN
    result, effective = {}, {}
    cells = len(meta['axis'])
    for letter, chain in plans.items():
        if len(chain) > 12:
            raise Invalid('试算最多 12 步，不能自动省略后续步骤。', 'steps')
        result[letter], effective[letter] = [], []
        axis = meta['axis'] if meta['axis_unit'] == 'nm' else None
        width = len(meta['axis'])
        doc = table
        for i, item in enumerate(chain, 1):
            op, p = item['op'], dict(item['params'])
            loc = f'{letter} 第{i}步 {op}'
            prefix = f'{letter}.{i}'
            def fail(reason, key='op', code='invalid_step'):
                raise Invalid(loc + ' ' + reason, prefix+'.'+key, code)
            if op not in available:
                if table and op in FIT:
                    fail('需要训练侧拟合。请明确使用已有实验训练草稿，独立表不能全表拟合。')
                fail('该适配器不支持此步试算。可以明确只比较此前的前缀。')
            model = available[op]
            if op == 'resample' and 'grid_nm' in p:
                start, end, step = p.pop('grid_nm')
                count = (end-start)/step if step > 0 else 0
                if not 1 <= count <= 4095 or not np.isclose(count, round(count), rtol=0, atol=1e-8):
                    fail('起止点须与正间隔对齐，输出 2–4096 列。', 'grid_nm')
                p['target'] = np.linspace(start, end, round(count)+1).tolist()
            if set(p) - (model.model_fields.keys() - {'source', 'op'}):
                fail('参数不属于这个算子，请核对适配器。')
            if op == 'savgol':
                p.setdefault('derivative', 0)
                report = workspace_parameters.Report()
                report.facts[prefix] = {}
                fields = report.group(schema.SG, prefix, p, None, p, candidate=True)
                workspace_parameters._sg(report, p, axis, prefix, fields, meta.get('excluded_ranges_nm', ()))
                if report.issues:
                    issue = report.issues[0]
                    key = issue.field.split('.')[-1]
                    err = Invalid(loc + ' ' + issue.reason, issue.field, issue.code)
                    err.issue = issue.details()
                    err.issue['reason'] = str(err)
                    if key in p:
                        err.issue['specified'] = p[key]
                    elif key in ('window', 'polyorder'):
                        err.issue['code'] = 'required'
                    raise err
                if p['window'] > 513 or p['polyorder'] > 32:
                    fail('试算窗口上限 513，多项式阶上限 32。', 'window' if p['window'] > 513 else 'polyorder')
            raw = dict(p, op=op) if 'op' in model.model_fields else p
            try:
                parsed = model.model_validate(raw)
            except ValidationError as error:
                issue = error.errors(include_input=False)[0]
                key = str((issue['loc'] or ['op'])[0])
                if issue['type'] == 'missing':
                    fail(f'请补充 {key}。', key, 'required')
                fail(f'{key}={display(p.get(key))} 不合法。ddof 仅 0 或 1，分量数为正整数，epsilon 须大于零，波长按升序。', key)
            if op == 'snv' and width <= parsed.ddof:
                fail(f'当前 {width} 列，须大于 ddof。', 'ddof')
            if op == 'pca' and parsed.n_components > width:
                fail(f'分量数 {parsed.n_components} 超过当前输入列数 {width}。', 'n_components')
            params = parsed.model_dump(mode='json', exclude={'op'})
            args = params
            if table:
                if op in ('crop', 'resample'):
                    key = 'range' if op == 'crop' else 'target'
                    grid = params[key]
                    if axis is None or not axis[0] <= grid[0] < grid[-1] <= axis[-1]:
                        fail('需可信物理波长，范围不得越界或外推。', key)
                order = dict(order=[op], **{models.key(0, op, k): v for k, v in params.items()})
                try:
                    (_, parsed, args, next_axis, values), = engine.compile_plan(doc, order)
                except (ValueError, DataError):
                    fail('吸光度要求当前为未缩放反射率，DN、归一化或未知数值阶段不可用。'
                         if op == 'absorbance' else '请核对实际波长、目标网格和本步列数。')
                doc = SimpleNamespace(axis=next_axis, values=values, matrix=doc.matrix)
                width = next_axis.feature_count
                if axis is not None:
                    axis = engine.physical(next_axis)
            elif op == 'pca':
                width, axis = parsed.n_components, None
            cells += width
            result[letter].append((op, parsed, args, axis, width))
            effective[letter].append(dict(op=op, version=1, params=params))
    return result, effective, cells


def transform(X, entry, compiled, check):
    # Keep all intermediate matrices so changing a view never fits again.
    if not np.isfinite(X).all():
        raise Invalid('抽取输入含非有限数，不能补值或删行。')
    if X.dtype.kind in 'iu' and any(int(float(v)) != int(v) for v in X.flat):
        raise Invalid('抽取整数不能精确转为 float64，拒绝有损计算和展示。')
    initial = (X, entry['axis'], entry['unit'])
    stages, notes = {}, []
    for letter, chain in compiled.items():
        stages[letter] = [initial]
        data, axis, unit = initial
        for i, (op, step, params, next_axis, width) in enumerate(chain, 1):
            check()
            loc = f'{letter} 第{i}步 {NAMES[op]}'
            try:
                with np.errstate(over='raise', invalid='raise', divide='raise'):
                    if op == 'crop':
                        data, _ = engine.crop(data, params)
                    elif op == 'resample':
                        data = np.concatenate([engine.resample(block.astype(float), params)[0]
                                               for block in chunks(data, check)])
                    else:
                        pipe = SpectralPipeline([step], entry.get('excluded_ranges_nm', ()))
                        if op == 'pca':
                            centered = data.astype(float)
                            centered -= centered.mean(axis=0)
                            rank = int(np.linalg.matrix_rank(centered))
                            limit = min(rank, len(data)-1, data.shape[1])
                            if step.n_components > limit:
                                raise Invalid(f'{loc} 指定 {step.n_components}，上限 {limit}（中心化秩 {rank}、'
                                              f'{len(data)} 条、{data.shape[1]} 列）。不会自动减少。',
                                              f'{letter}.{i}.n_components', 'pca_rank')
                        if op in FIT:
                            data = pipe.fit_transform(data, wavelengths_nm=axis)
                            if op == 'pca':
                                ratio = pipe.fitted[0].explained_variance_ratio_
                                notes.append(f'{loc} {width} 维，中心化秩 {rank}，训练样本累计解释方差 {ratio.sum():.2%}')
                        else:
                            blocks = iter(chunks(data, check))
                            first = pipe.fit_transform(next(blocks), wavelengths_nm=axis)
                            data = np.concatenate([first, *(pipe.transform(block) for block in blocks)])
                        if axis is not None:
                            out = pipe.output_wavelengths(axis)
                            if out is not None and not np.array_equal(out, next_axis):
                                raise Invalid(loc+' 输出轴无法对应。')
                    if not np.isfinite(data).all() or data.shape != (len(X), width):
                        raise FloatingPointError
            except (DataError, ArithmeticError, np.linalg.LinAlgError) as error:
                reason = {'msc':'参考谱变化或回归斜率过小', 'snv':'零方差或标准差过小，不删除该谱',
                          'absorbance':'请核对正反射率和截断规则', 'continuum':'包络值过小'}.get(op, '非有限数或数值退化')
                raise Invalid(loc+' '+reason+'，整组停止。', f'{letter}.{i}.op', 'degenerate') from error
            if op == 'savgol' and step.derivative:
                unit += f' · {step.derivative} 阶导数/nm^{step.derivative}'
            elif op not in ('savgol', 'crop', 'resample'):
                unit += ' · '+NAMES[op]+(f' ddof={step.ddof}' if op == 'snv' else '')
            axis = next_axis
            stages[letter].append((data, axis, unit))
    entry.update(stages=stages, notes=notes, outputs={'输入': X})


def chunks(data, check):
    for offset in range(0, len(data), 128):
        check()
        yield data[offset:offset+128]


def report(entry, nm, step, curves=False):
    lines, parts = [], []
    common = np.ones(entry['stats']['sampled'], dtype=bool)
    axes, scores = [], {}
    reference = reference_unit = reference_axis = None
    first_output = None
    for letter, stages in entry['stages'].items():
        if step and step >= len(stages):
            raise Invalid(f'{letter} 没有第 {step} 步，请核对步骤。', 'view_step')
        before, axis, unit = stages[step-1 if step else 0]
        after, target, output_unit = stages[step or -1]
        chain = entry['effective'][letter]
        if target is None and entry['axis_unit'] == 'nm':
            if nm:
                raise Invalid('PCA 输出没有波长轴，请指定 PCA 前的步骤。', 'nm')
            parts.append(f'{letter} 成分空间 {after.shape[1]} 维')
            continue
        if target is None:
            target = axis = entry['axis']
        # Statistics must not subtract unsigned storage values in the storage dtype.
        before, after = before.astype(float, copy=False), after.astype(float, copy=False)
        same = np.array_equal(axis, target)
        comparable = same and unit == output_unit
        if reference is None:
            reference, reference_unit, reference_axis = before, unit, axis
        same_reference = (unit == reference_unit and np.array_equal(axis, reference_axis)
                          and np.array_equal(before, reference))
        outputs = {'输入': before, letter: after} if same else {'输入': after}
        frame = dict(axis=target, axis_unit=entry['axis_unit'], common=common, outputs=outputs,
                     units={'输入':unit if same else output_unit, letter:output_unit},
                     counts=dict.fromkeys(outputs, len(common)))
        grid, rows = preview.metrics(frame, nm, curves=curves, reference_unit=unit if comparable else None)
        axes.append(grid)
        item = rows[letter if same else '输入']
        result = letter
        if 'rms' in item:
            result += f" RMS {item['rms']:.4g}"
            if same_reference:
                scores[letter] = item['rms']
            if 'delta' in item:
                result += f"，起伏变化 {item['delta']:+.4g}"
        else:
            result += ' '+output_unit+('，网格改变' if not same else '，量纲或阶段变化')+'，无同口径差值'
            result += f"，起伏 {item['rough']:.4g}" if 'rough' in item else '，不足三列'
        # A shared crop/grid or normalization may prevent an input delta while still
        # permitting a direct, paired output comparison against A on that same scale.
        if first_output is None and letter == 'A':
            first_output = after, target, output_unit
        elif first_output and first_output[2] == output_unit and np.array_equal(first_output[1], target):
            paired = dict(frame, outputs={'输入':first_output[0], letter:after},
                          units={'输入':output_unit, letter:output_unit})
            _, difference = preview.metrics(paired, nm, reference_unit=output_unit)
            result += f"，相对 A 输出 RMS {difference[letter]['rms']:.4g}"
        parts.append(result)
        if curves:
            if same and not any(line['name'].endswith('输入') and line['unit'] == unit
                                and line['values'] == rows['输入']['values'] and line['axis'] == grid.tolist()
                                for line in lines):
                lines.append(dict(name=letter+' 输入' if step else '输入', unit=unit, axis=grid.tolist(),
                                  values=rows['输入']['values'], parameters=describe(chain[:step-1]) if step else '原输入'))
            if not same:
                initial = dict(frame, axis=axis, outputs={'输入':before}, units={'输入':unit})
                original, base = preview.metrics(initial, nm, curves=True)
                lines.append(dict(name=letter+' 输入', unit=unit, axis=original.tolist(),
                                  values=base['输入']['values'], parameters='变换前'))
            lines.append(dict(name=letter, unit=output_unit, axis=grid.tolist(), values=item['values'],
                              parameters=describe(chain[:step])))
    if curves and not lines:
        raise Invalid('成分没有物理波长。可指定 PCA 前的步骤查看光谱。', 'view_step')
    aligned = len(axes) == len(entry['plans']) and all(np.array_equal(a, axes[0]) for a in axes)
    return parts, lines, axes, scores if aligned and len(scores) == len(axes) else {}
