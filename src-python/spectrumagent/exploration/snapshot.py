"""Only the host reads project records. Never copy member names or source references."""
from collections import Counter
import csv
import json

import numpy as np
from sklearn.model_selection import GroupKFold, StratifiedGroupKFold, StratifiedKFold

from backend.database import connect_database
from spectrumagent import projects, sidebar_catalog
from spectrumagent.operator_catalog import EXPERIMENT_KERNELS, parameter_model
from spectrumagent.storage import guard
from spectrumagent.data import DataError
from spectrumagent.agent import model_views as views
from spectrumagent.agent.workflow_rules import training_inspectable
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.experiments import csv_usage
from spectrumagent.experiments.data_profile import wavelength_axis
from spectrumagent.experiments.inputs import load_input
from spectrumagent.experiments.study import workspace_groups
from spectrumagent.experiments.workspace_evidence import check_files, record_access


class SourceError(ValueError):
    pass


def _param_spec(prop):
    if 'const' in prop:
        return prop['const']
    if 'enum' in prop:
        return list(prop['enum'])
    if 'anyOf' in prop:
        items = []
        for branch in prop['anyOf']:
            spec = _param_spec(branch)
            items.extend(spec if isinstance(spec, list) else [spec])
        return items
    kind = prop.get('type')
    if kind == 'null':
        return None
    if kind == 'array':
        return 'array'
    if kind in ('integer', 'number'):
        lo = f'>{prop["exclusiveMinimum"]}' if 'exclusiveMinimum' in prop else (
            f'>={prop["minimum"]}' if 'minimum' in prop else '')
        hi = f'<{prop["exclusiveMaximum"]}' if 'exclusiveMaximum' in prop else (
            f'<={prop["maximum"]}' if 'maximum' in prop else '')
        bounds = ','.join(part for part in (lo, hi) if part)
        return f'{kind}({bounds})' if bounds else kind
    return kind or 'any'


def _schema_params(properties, discriminator):
    return {name: _param_spec(spec) for name, spec in properties.items() if name != discriminator}


def builtin_capabilities(task):
    # Publish executable training ops and current-task model kinds with their supported parameter specs.
    preprocessing = {
        kernel.op: _schema_params(parameter_model('experiments.pipeline', kernel.op).model_json_schema()['properties'], 'op')
        for kernel in EXPERIMENT_KERNELS
    }
    models = {
        row['schema']['properties']['kind']['const']: _schema_params(row['schema']['properties'], 'kind')
        for row in sidebar_catalog._models() if row['task'] == task
    }
    return dict(preprocessing=preprocessing, models=models)


def table_data(dialogue, table_id):
    store = dialogue.data_profiles.csv_store
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        meta = csv_usage.metadata(store, table_id)
        accessed = csv_usage.scope(meta)
        # Also protect non-blind test partitions, even when the normal profile allows them.
        project = projects.current(db)
        rows = db.execute("""SELECT d.session_id,d.revision,d.document_json FROM experiment_dialogue d JOIN agent_session s
            ON d.session_id=s.id WHERE s.project_id=? AND d.active=1
            AND NOT EXISTS (SELECT 1 FROM agent_session_archive a WHERE a.session_id=s.id)
            AND (json_type(d.document_json,'$.csv_selection')='object'
                 OR json_type(d.document_json,'$.workspace_selection')='array')""", (project,))
        active = set()
        for sid, revision, raw in rows:
            active.add(sid)
            origin = f'当前训练草稿（会话 {sid[:8]}，修订 {revision}）'
            doc = json.loads(raw)
            sel = doc.get('csv_selection') or {}
            held = {m['roi_ref'] for m in (doc.get('test') or {}).get('members', [])}
            held.update(m['roi_ref'] for m in (doc.get('train') or {}).get('members', []) if m.get('region_split'))
            reserved = [r for r in doc.get('workspace_selection', []) if r['roi_ref'] in held]
            reserved.extend(doc.get('inference_reserve') or [])
            if any(r['cube_id'] == image['cube_id'] or r.get('source_hash') == image['source_hash']
                   for r in reserved for image in accessed['images']):
                raise SourceError(f'该表包含{origin}的留出图片，请从该草稿启动。')
            if doc.get('test') is not None and (table_id == sel.get('test_table_id') or
                    (not sel.get('test_table_id') and table_id == sel.get('table_id'))):
                raise SourceError(f'该表关联了{origin}的测试划分，请从该草稿启动，仅使用训练侧。')
        try:
            csv_usage.guard_managed(db, table_id, store=store)
            csv_usage.protect(db, store, accessed, draft_sessions=active)
        except DataError as exc:
            raise SourceError('该表或关联来源涉及受保护的测试划分，或留出证明不完整。请核对来源并从已绑定的训练草稿启动。') from exc
        doc = meta[1]
        waves = wavelength_axis(doc.axis.wavelengths, doc.axis.wavelength_unit, doc.matrix.shape[1])
        if waves is None or doc.axis.axis_kind != 'wavelength' or doc.targets.kind not in ('classification','regression'):
            raise SourceError('请选择有目标列和有效波长轴的原始光谱表。')
        csv_usage.record_development(db, accessed)
    dataset = store.read(table_id, cache=False)
    return dataset.X, dataset.table.y, waves, doc.targets.kind, table_groups(doc), doc.targets.classes


def table_groups(doc):
    r = doc.rows
    groups = next((v for v in (r.group_ids, r.sample_ids) if all(v)), None)
    if groups is None and (len(set(r.source_ids)) > 1 or r.grouping_basis == 'source'):
        groups = r.source_ids
    if groups is None and all(r.batch_ids):
        groups = r.batch_ids
    if groups is None and all(r.region_ids):
        groups = r.region_ids
    if groups is None and doc.sources:
        groups = r.source_ids
    if groups is None and any(r.sample_ids):
        groups = r.sample_ids  # Unknown physical identities stay together.
    return groups


def draft_record(dialogue, session_id):
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', session_id)
    record = dialogue._read(session_id)
    if (not record or not record['document'].get('train')
            or not training_inspectable(active=record['active'], status=record['run_status'])):
        raise DataError('EXPLORATION_DRAFT_REQUIRED', '请先打开可用的训练草稿。')
    return record


def draft_data(dialogue, record, run_id, check, context):
    doc = record['document']
    if doc.get('csv_selection') and not doc.get('csv_snapshot'):
        raise SourceError('请先完成训练侧划分。')
    # For legacy inputs training_only mirrors train into a placeholder test spec.
    # Validate and load only the train selector, never either kind of test spec.
    config = dialogue._config(record, training_only=True)
    train = config.train
    # training_only substitutes a placeholder PLS model and clears preprocessing.
    # Only use it for loading data. Project the saved draft for the actual baseline.
    axis = doc.get('axis') or {}
    context['baseline'] = dict(
        axis=views.project(axis, views.axis),
        model=views.project(ExperimentConfig.legacy_classifier(doc.get('model')), {
            **views.model, 'class_weight': views.enum('balanced'), 'tol': views.number,
            'conv_channels': views.many(views.count, 4), 'kernel_sizes': views.many(views.count, 4),
            'weight_decay': views.number}),
        preprocessing=views.many(views.obj({
            **views.op_fields, 'clip': views.boolean, 'tolerance_nm': views.number,
            'target_bands': views.count}), 24)(doc.get('preprocessing', [])),
        extraction=views.project(train.model_dump(mode='json', include=set(views.extraction)), views.extraction),
    )
    context.update(axis_kind=axis.get('kind') if axis.get('kind') in ('grid','saved_native') else 'configured',
                   excluded_ranges_nm=config.excluded_ranges_nm,
                   cropped=bool(axis.get('kind') == 'grid' or axis.get('start_nm') is not None))
    if getattr(train, 'holdout', False) or any(
            member.region_split and member.region_split.role != 'train'
            for member in getattr(train, 'members', ())):
        raise SourceError('训练侧隔离未通过。')
    if config.workspace_evidence:
        check_files(record, training_only=True, check=check)
        record_access(dialogue.database, config.workspace_evidence, run_id, 'profile')
    check()
    samples = load_input(train, config.wavelengths_nm, config.classes, lambda **_: check(),
                         local=dialogue.service.paths, **config.mask_options)
    grouped = workspace_groups(config, 'image')
    if grouped:
        groups = [grouped(row['source'], row.get('region')) for row in samples.origins]
    else:
        groups = next(([row[key] for row in samples.origins] for key in ('group_id','sample_id','source')
                       if all(row.get(key) for row in samples.origins)
                       and (key != 'source' or config.train.kind == 'roi_images'
                            or len({r[key] for r in samples.origins}) > 1)), None)
    return samples.X, samples.y, np.asarray(config.wavelengths_nm), config.task_type, groups, config.classes


def folds(y, groups, classification, cv_folds=3):
    n = len(set(groups))
    if classification:
        support = [len(set(groups[y == c])) for c in np.unique(y)]
        if len(support) < 2:
            raise SourceError('分类至少需要两个类别。')
        if n == len(y) or (n == len(support) and min(support) == 1):
            smallest = min(Counter(y).values())
            k = min(cv_folds, smallest)
            if k < 2:
                raise SourceError('每类至少需要两条开发集光谱。')
            warning = '' if n == len(y) else '组数等于类别数且无法按组分层，已退回逐行分层。同一来源可能跨折，仅作探索。'
            if k < cv_folds:
                warning += f'请求 {cv_folds} 折，但最小类仅有 {smallest} 条光谱，已按 {k} 折验证。'
            splitter = StratifiedKFold(k, shuffle=True, random_state=42)
            return splitter.split(y, y), k, warning or None
        limit = min(cv_folds, min(support))
        for k in range(limit, 1, -1):
            for seed in (*range(42, 58), None):
                splitter = StratifiedGroupKFold(k, shuffle=seed is not None, random_state=seed)
                pairs = list(splitter.split(y, y, groups))
                if all(len(set(y[v])) == len(support) for _, v in pairs):
                    reason = (f'最小类仅有 {min(support)} 个分组' if k == limit
                              else '更高折数无法保证各折覆盖全部类别')
                    warning = f'请求 {cv_folds} 折，但{reason}，已按 {k} 折分组验证。' if k < cv_folds else None
                    return pairs, k, warning
    else:
        for k in range(min(cv_folds, n, len(y)//2), 1, -1):
            pairs = list(GroupKFold(k).split(y, groups=groups))
            if all(len(v) >= 2 for _, v in pairs):
                warning = (f'请求 {cv_folds} 折，当前 {n} 个分组须保证每折至少两条观测，已按 {k} 折分组验证。'
                           if k < cv_folds else None)
                return pairs, k, warning
    raise SourceError('开发集可用分组不足，无法生成有效交叉验证折。')


def class_codes(names):
    return {str(key): i for i, key in enumerate(names, 1)}


def label_map(names):
    return {str(i): name for i, name in enumerate(names.values(), 1)}


def build(dialogue, source, path, run_id, check, local_label_map=None, *, record=None):
    context = dict(source='table' if source.table_id else 'draft')
    if source.table_id:
        X, raw, waves, kind, ids, names = table_data(dialogue, str(source.table_id))
    else:
        record = record or draft_record(dialogue, str(source.session_id))
        X, raw, waves, kind, ids, names = draft_data(dialogue, record, run_id, check, context)
    if raw is None or len(raw) != len(X) or any(v is None for v in raw) or len(waves) != X.shape[1]:
        raise SourceError('请核对开发集的目标列与波长轴。')
    classification = kind == 'classification'
    if classification:
        codes = class_codes(names)
        try:
            y = np.array([codes[str(v)] for v in raw])
        except KeyError as exc:
            raise SourceError('类别编号无法与开发集标签对应。') from exc
        if local_label_map is not None:
            local_label_map.update(label_map(names))
        distribution = dict(Counter(map(str, y)))
    else:
        y = np.asarray(raw, dtype=float)
        if not np.isfinite(y).all():
            raise SourceError('回归目标含缺失或无效值。')
        distribution = dict(min=float(y.min()), max=float(y.max()), mean=float(y.mean()), std=float(y.std()))
    keys = {}
    groups = np.array([keys.setdefault(v, len(keys)+1) for v in (ids if ids is not None else range(len(y)))])
    splits, k, warning = folds(y, groups, classification, source.cv_folds)
    if ids is None:
        warning = '未提供实物或来源分组，按行分折，独立性未验证。' + (warning or '')
    fold = np.full(len(y), -1)
    for i, (_, validation) in enumerate(splits):
        fold[validation] = i
    check()
    missing = constant = abnormal = 0
    X = np.asarray(X, dtype=np.float32)
    for start in range(0, len(y), 4096):
        check()
        block = X[start:start+4096]
        finite = np.isfinite(block).all(axis=1)
        missing += int(np.isnan(block).sum())
        abnormal += int((~finite).sum())
        constant += int((np.ptp(block[finite], axis=1) == 0).sum())
    with guard.atomic_output(path.with_suffix('.npz'), kind='EXPLORATION', exclusive=True) as output:
        np.savez(output, X=X, y=y, group_id=groups, fold_id=fold, wavelengths_nm=np.asarray(waves, float),
                 row_id=np.arange(len(y)))
    check()
    if len(y) <= 5000:
        with guard.atomic_output(path.with_suffix('.csv'), kind='EXPLORATION', newline='', encoding='utf-8', exclusive=True) as output:
            writer = csv.writer(output)
            writer.writerow(['row_id', 'target', 'group_id', 'fold_id', *waves])
            writer.writerows([j, y[j], groups[j], fold[j], *row.tolist()] for j, row in enumerate(X))
    step = np.diff(waves)
    return dict(**context, task_type=kind, builtin_capabilities=builtin_capabilities(kind),
                n_classes=len(distribution) if classification else None,
                grouped=ids is not None, n_samples=len(y), distribution=distribution, n_groups=len(keys),
                n_splits=k, fold_warning=warning, n_bands=len(waves), min_nm=float(min(waves)),
                max_nm=float(max(waves)), min_step_nm=float(step.min()) if step.size else None,
                max_step_nm=float(step.max()) if step.size else None,
                uniform=bool(step.size and np.allclose(step, step[0])),
                missing_values=missing, zero_variance_rows=constant, nonfinite_rows=abnormal)
