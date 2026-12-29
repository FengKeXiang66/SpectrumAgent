from uuid import uuid4

import numpy as np
import pytest
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments.inputs import load_input
from spectrumagent.experiments.schema import ExperimentConfig
from test_csv_unified_workflow import application, workspace, csv_env, publish
from spectrumagent.experiments import csv_training, service
from spectrumagent.sample_set import SnapshotStore
from spectrumagent.data import DataError


@pytest.mark.parametrize('task', ['classification', 'regression'])
@pytest.mark.parametrize('external', [False, True])
def test_evaluation_after_fit(csv_env, tmp_path, monkeypatch, task, external):
    app, worker, caller = csv_env
    base, sid = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env, tmp_path, group='source', kind=task)
    reads = []
    read, fit = SnapshotStore.read, service.ExperimentModel.fit

    def observe(store, receipt):
        if receipt.identity.role == 'test':
            reads.append('test')
        return read(store, receipt)

    def fitted(model, X, y, **kwargs):
        result = fit(model, X, y, **kwargs)
        reads.append('fit')
        return result

    monkeypatch.setattr(SnapshotStore, 'read', observe)
    monkeypatch.setattr(service.ExperimentModel, 'fit', fitted)
    if external:
        held = publish(csv_env, tmp_path, group='source', kind=task, seed=29)
        csv_read = csv_training.CsvStore.read

        def watch(store, identifier, **kw):
            if identifier == held:
                reads.append('test')
            return csv_read(store, identifier, **kw)

        monkeypatch.setattr(csv_training.CsvStore, 'read', watch)
        if task == 'classification':
            csv_training.prepare_from_csv(base, worker.paths, sid, table, test_table_id=held)
        else:
            csv_training.prepare_from_csv(base, worker.paths, sid, table)
            csv_training.split_csv(base, worker.paths, sid, test_table_id=held)
    else:
        held = table
        csv_training.prepare_from_csv(base, worker.paths, sid, table, test_fraction=1/3)
    if task == 'classification':
        base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'],
                    excluded_ranges_nm=[dict(start_nm=1430, stop_nm=1475)]))
    record = base._read(sid)
    assert base._config(record, training_only=True).test is None
    cfg = base._config(record)
    assert cfg.test and len(base.review_sources(cfg)[0]) == 1
    with pytest.raises(DataError):
        load_input(cfg.test, cfg.wavelengths_nm, cfg.classes, local=worker.paths, **cfg.mask_options)
    card = base.presented(sid, str(uuid4()))
    assert card['can_run'], card.get('issues')
    assert not reads
    base.run_confirmed(sid, '确认执行', str(uuid4()))
    assert reads == ['fit','test']
    identifier = base._read(sid)['experiment_id']
    result = base.service.get(identifier)
    assert result['metrics']['test']['n'] == (48 if external else 16)
    assert result['metrics']['train']['n'] == (48 if external else 32)
    if task == 'classification':
        for side in ('train', 'test'):
            with np.load(base.service.folder(identifier) / (side + '_prepared.npz')) as data:
                axis = data['wavelengths_nm']
                assert data['X'].shape[1] == len(axis) == 88
                assert not np.any((1430 <= axis) & (axis <= 1475))
    assert base.service.archive.managed_evidence(identifier)['status'] == 'verified'
    with pytest.raises(DataError):
        csv_training.prepare_from_csv(base, worker.paths, sid, held)


def test_unknown_values_remain_exploratory(csv_env, tmp_path):
    app, worker, caller = csv_env
    base, sid = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env, tmp_path, group='source', quantity='unknown')
    csv_training.prepare_from_csv(base, worker.paths, sid, table, test_fraction=1/3)
    cfg = base._config(base._read(sid))
    assert cfg.test_usage == 'development_regression'
    with pytest.raises(ValueError, match='未声明'):
        ExperimentConfig.model_validate(dict(cfg.model_dump(), test_usage='independent_test'))
    with pytest.raises(ValueError, match='反射率'):
        ExperimentConfig.model_validate(dict(cfg.model_dump(), preprocessing=[dict(op='absorbance')]))
    with pytest.raises(ValueError, match='反射率'):
        base.study.prepare_structured(sid, str(uuid4()), dict(folds=2, profiles=['absorbance'],
            normalizations=['none'], components_min=1, components_max=1), structured=True)


def test_external_changed_after_review(csv_env, tmp_path):
    app, worker, caller = csv_env
    base, sid = app.state.agent_tools.experiment_dialogue, caller.session_id
    train = publish(csv_env, tmp_path, group='source')
    held = publish(csv_env, tmp_path, group='source', seed=43)
    csv_training.prepare_from_csv(base, worker.paths, sid, train, test_table_id=held)
    assert base.presented(sid, str(uuid4()))['can_run']
    store = csv_training.CsvStore(worker.paths)
    path = store.root() / store.record(held)['data_relative']
    path.write_bytes(path.read_bytes() + b'changed')
    with pytest.raises(DataError):
        base.run_confirmed(sid, '确认执行', str(uuid4()))
    assert base._read(sid)['run_status'] == 'failed'
