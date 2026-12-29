"""Cross-session experiment discovery and reuse of self-produced fitted models."""
from datetime import datetime, timezone

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage
from .service import read_json


def prediction_goal(model):
    if model.get('task_type') == 'regression':
        unit = model.get('target_unit')
        return '预测' + (model.get('target_name') or '连续值') + (f'（{unit}）' if unit else '')
    return '判断样品类别'


def evaluation_label(record):
    usage = (record.get('metrics') or {}).get('test', {}).get('purpose') or record['config'].get('test_usage')
    if usage == 'development_regression':
        return '开发复现核验'
    return record.get('csv_partition', {}).get('evaluation_scope', '独立测试')


def score_summary(record):
    scores = record.get('metrics') or {}
    score = scores if scores.get('purpose') == 'prediction' else scores.get('test') or scores.get('train') or {}
    purpose = {'prediction':'新数据匹配真值', 'training_fit':'训练拟合', 'development_regression':'开发验证',
               'independent_test':'独立测试'}.get(score.get('purpose'), '测试' if scores.get('test') else '训练拟合')
    if score.get('purpose') == 'independent_test' and record.get('csv_partition'):
        purpose = evaluation_label(record)
    metrics = []
    if score.get('accuracy') is not None:
        metrics.append(f"准确率 {score['accuracy']:.1%}")
    for key, label in [('r2', 'R²'), ('rmse', 'RMSE')]:
        if score.get(key) is not None:
            metrics.append(f"{label} {score[key]:.4g}")
    return purpose + ' ' + ' · '.join(metrics) if metrics else '未记录评价指标'


def holdout_summary(config):
    train = config.get('train') or {}
    members = train.get('members') if train.get('kind') == 'roi_images' else None
    holdout_regions = sum(
        len((m.get('region_split') or {}).get('test_ids') or ())
        for m in (members or ())
        if isinstance(m, dict) and (m.get('region_split') or {}).get('spatial')
    )
    return ({'spatial_holdout_regions': holdout_regions, 'model_holdout_available': True}
             if holdout_regions > 0 else {})


class ExperimentArchive:
    def __init__(self, service):
        self.service = service

    def folders(self):
        from backend.database import connect_database
        from spectrumagent import projects
        roots = self.service.archive_roots() if projects._maintenance.get() else (self.service.root,)
        folders = [root / folder.name for root in roots if storage.io_path(root).is_dir()
                   for folder in storage.io_path(root).iterdir()]
        if not folders:
            return
        # Share one short-lived connection for discovery. folder() still checks
        # project ownership and resolves each path immediately before use.
        with connect_database(self.service.paths.database) as db:
            allowed = {name for name in {p.name for p in folders} if projects.owned(db, 'experiment', name)}
        seen = set()
        for folder in folders:
            if folder.name in seen or folder.name not in allowed:
                continue
            try:
                if (storage.io_path(folder).is_dir() and
                        storage.resolved_path(self.service.folder(folder.name)) == storage.resolved_path(folder)):
                    seen.add(folder.name)
                    yield folder
            except DataError:
                continue

    def recover_interrupted(self):
        from spectrumagent.projects import maintenance
        with maintenance():
            return self._recover_interrupted()

    def _recover_interrupted(self):
        # Called once at app startup, while no experiment worker exists.
        from .service import write_json
        for folder in self.folders():
            try:
                status = read_json(folder / 'status.json')
                if status['status'] != 'running':
                    continue
                status.update(status='interrupted', finished_at=datetime.now(timezone.utc).isoformat(),
                              error={'error': 'EXPERIMENT_INTERRUPTED', 'detail': '应用退出时实验尚未完成；保留已有产物，不自动续训。'})
                write_json(folder / 'status.json', status)
            except (OSError, ValueError, KeyError):
                continue

    def item(self, identifier, *, include_input=False):
        record = self.service.get(identifier)
        config = record.get('config')
        if config is None:
            config = read_json(self.service.folder(identifier) / 'config.json')
        scores = record.get('metrics', {})
        details = {}
        if include_input and record['status'] == 'succeeded':
            train = config['train']
            spectrum = train.get('spectrum') or {}
            waves = config.get('wavelengths_nm') or []
            details = dict(model_kind=config['model'].get('kind', 'plsda'),
                           train_quantity=spectrum.get('quantity'), train_stage=spectrum.get('stage'),
                           grouping=train.get('csv_group_kind'))
            if train.get('evaluation_unit') == 'spectrum':
                details.update({role + '_rows': scores[role]['n'] for role in ('train', 'test') if role in scores})
            details.update(record.get('csv_partition', {}))
            if waves:
                details['axis_nm'] = f'{min(waves):g}–{max(waves):g} ({len(waves)})'
        elif record.get('csv_partition'):
            details['evaluation_scope'] = evaluation_label(record)
        return {'experiment_id': identifier, 'name': config['name'], 'status': record['status'], **details,
                'created_at': record.get('started_at', record.get('created_at', '')),
                'model_id': record.get('model_id', identifier) if record['status'] == 'succeeded' else None,
                'task_type':config.get('task_type','classification'),
                'goal': prediction_goal(config), 'score_summary': score_summary(record),
                'test_r2':scores.get('test',{}).get('r2'), 'test_rmse':scores.get('test',{}).get('rmse'),
                'train_accuracy': scores.get('train', {}).get('accuracy'),
                'test_accuracy': scores.get('test', {}).get('accuracy'),
                'evaluation_unit': (config.get('test') or config['train'])['evaluation_unit'], 'test_usage': config['test_usage'],
                'phase': record.get('phase'), 'error': record.get('error', {}).get('error'),
                **holdout_summary(config)}

    def list(self, *, offset=0, limit=20, include_input=False):
        rows = []
        for folder in self.folders():
            try:
                rows.append(self.item(folder.name, include_input=include_input))
            except (OSError, ValueError, KeyError, DataError):
                rows.append({'experiment_id': folder.name, 'name': '归档记录不可读', 'status': 'unreadable',
                             'created_at': '', 'model_id': None, 'error': 'EXPERIMENT_ARCHIVE_INVALID'})
        rows.sort(key=lambda row: (row['created_at'], row['experiment_id']), reverse=True)
        return {'items': rows[offset:offset + limit], 'total': len(rows), 'offset': offset, 'limit': limit}

    def managed_evidence(self, identifier, *, check=None):
        from .managed_archive import restore
        return restore(self.service, identifier, check=check)

    def model_metadata(self, identifier, *, check=None):
        record = self.service.get(identifier)
        if record['status'] != 'succeeded':
            raise DataError('EXPERIMENT_MODEL_NOT_READY', '只有成功实验才有可复用的完整模型')
        self.service.artifact(identifier, 'model.joblib',check=check)
        config = read_json(self.service.artifact(identifier, 'config.json',check=check))
        kind = config['model'].get('kind', 'plsda')
        from .classifiers import SCORE_DEFINITIONS
        from .schema import region_description
        train = config['train']
        from .csv_training import spectrum_label
        extra = {'input_kind':train['kind']} if record.get('spatial_policy_version') else {}
        if train['kind'] == 'managed_v1':
            checked = self.managed_evidence(identifier, check=check)
            extra.update(input_kind='managed_v1', spatial=checked['spatial'], evidence_status=checked['status'])
        return {**extra, 'spectrum': train.get('spectrum'), 'spectrum_label': spectrum_label(train.get('spectrum')),
                'model_id': record.get('model_id', identifier), 'experiment_id': identifier,
                'goal': prediction_goal(config), 'score_summary': score_summary(record),
                'csv_partition': record.get('csv_partition', {}),
                **({'region_sampling':region_description(train['region_method'], train.get('erosion_radius', 1))}
                   if train.get('region_method') else {}),
                'name': config['name'], 'stage': 'experiment', 'task_type':config.get('task_type','classification'), 'target_name':config.get('target_name'),'target_unit':config.get('target_unit'), 'format': f'explicit_{kind}_joblib_v1',
                'score_definition': record.get('score_definition', SCORE_DEFINITIONS[kind]),
                'sha256': record['model_sha256'], 'classes': config['classes'],
                'resample_method': config.get('resample_method'),
                **({'excluded_ranges_nm': config['excluded_ranges_nm']} if config.get('excluded_ranges_nm') else {}),
                'wavelengths_nm': config['wavelengths_nm'], 'preprocessing': config['preprocessing'],
                'parameters': config['model'], 'input_stage': config['train'].get('input_stage', 'roi_images'),
                'neighborhood': config['train']['neighborhood'],
                'evaluation_unit': config['train']['evaluation_unit'], 'environment': record['environment']}

    def load_model(self, identifier, *, check=None):
        """Internal inference boundary; never accept an arbitrary pickle path."""
        import joblib
        import sklearn

        from .service import ExperimentModel
        metadata = self.model_metadata(identifier,check=check)
        environment = metadata['environment']
        if environment['sklearn'] != sklearn.__version__ or environment['joblib'] != joblib.__version__:
            raise DataError('EXPERIMENT_MODEL_ENVIRONMENT_CHANGED', '当前模型依赖版本与训练时不同，拒绝直接复用')
        try:
            path = storage.io_path(self.service.artifact(identifier,'model.joblib',check=check))
            if check:
                from .inputs import CheckedStream
                with path.open('rb') as stream:
                    model = joblib.load(CheckedStream(stream,check))
            else:
                model = joblib.load(path)
            config = self.service.get(identifier)['config']
            if not isinstance(model, ExperimentModel):
                raise ValueError('model type mismatch')
            saved_config = model.config.model_dump(mode='json', exclude={'model'})
            saved_config['model'] = model.config.model.model_dump(mode='json')
            # Old archives can lack the discriminator in both the JSON and the pickle.
            for document in (config, saved_config):
                document.setdefault('task_type','classification')
                document.setdefault('target_name',None)
                document.setdefault('target_unit',None)
                document['model'] = {'kind': 'plsda', **document['model']}
                for role in ('train', 'test'):
                    if document.get(role) and document[role]['kind'] == 'roi_images':
                        document[role].setdefault('non_overlapping', False)
            if saved_config != config:
                raise ValueError('model/config mismatch')
            if not np.array_equal(model.classes_, sorted(map(int, metadata['classes']))):
                raise ValueError('class mismatch')
        except (OSError, ValueError, TypeError, AttributeError) as error:
            raise DataError('EXPERIMENT_MODEL_INVALID', '归档模型与配置不一致，不能复用') from error
        return model

    def compare(self, first, second):
        if first == second:
            raise DataError('EXPERIMENT_COMPARISON_INVALID', '请选择两个不同的实验')
        a, b = (self.service.get(identifier) for identifier in (first, second))
        if any(row['status'] != 'succeeded' for row in (a, b)):
            raise DataError('EXPERIMENT_RESULT_NOT_READY', '仅可比较两个已成功完成的实验')
        if a['config'].get('task_type','classification')!=b['config'].get('task_type','classification'):
            raise DataError('EXPERIMENT_COMPARISON_INVALID','分类与回归不能混比')
        scores = [read_json(self.service.artifact(identifier, 'metrics.json'))
                  for identifier in (first, second)]
        s0, s1 = (scores[0].get('test') or scores[0]['train']), (scores[1].get('test') or scores[1]['train'])
        checks = {'evaluation_unit': s0['evaluation_unit'] == s1['evaluation_unit'],
                  'test_usage': a['config']['test_usage'] == b['config']['test_usage'] and ('test' in scores[0]) == ('test' in scores[1]),
                  'classes': a['config']['classes'] == b['config']['classes'],
                  'input_declarations': all(a['config'].get(role) == b['config'].get(role) for role in ('train', 'test')),
                  'source_fingerprints': a['artifacts']['sources.json']['sha256'] == b['artifacts']['sources.json']['sha256'],
                  'wavelength_axis': a['config']['wavelengths_nm'] == b['config']['wavelengths_nm'],
                  'metric_definition': s0['definition'] == s1['definition']}
        if any(r['config'].get('workspace_evidence') for r in (a,b)):
            checks['workspace_evidence'] = a['config'].get('workspace_evidence') == b['config'].get('workspace_evidence')
        if a['config'].get('task_type') == 'regression':
            checks['target'] = all(a['config'].get(k)==b['config'].get(k) for k in ('target_name','target_unit'))
        # Verify both provenance manifests rather than trusting a listed hash alone.
        for identifier in (first, second):
            self.service.artifact(identifier, 'sources.json')
        from backend.database import connect_database
        from spectrumagent.provenance import Sources, ref
        with connect_database(self.service.paths.database) as db:
            book = Sources(db)
            for identifier, archive in ((first, a), (second, b)):
                original = book.identity(ref('experiment_model', identifier))
                if original.coverage != 'unknown':
                    checks['source_fingerprints'] &= (
                        original.evidence.get('sources_sha256') == archive['artifacts']['sources.json']['sha256']
                        and original.evidence.get('model_sha256') == archive.get('model_sha256'))
        return {'task_type':a['config'].get('task_type','classification'), 'first': first, 'second': second, 'comparable': all(checks.values()), 'checks': checks,
                'metrics': scores, 'note': '仅核对评价口径和输入一致性；不能依据测试结果反向选择训练参数。'}
