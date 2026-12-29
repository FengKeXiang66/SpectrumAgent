"""Managed development inputs. Synthetic projects only, no worker, estimator or inference."""
from pathlib import Path
from uuid import uuid4
import json
import numpy as np
import pytest

from test_csv_unified_workflow import application, workspace, csv_env, publish, actions, step, DraftUpdate
from test_round29a import memory, loss
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.experiment_context import ExperimentContext
from spectrumagent.contracts import schema_v2 as v2
from spectrumagent.csv_store import CsvStore
from spectrumagent.data import DataError
from spectrumagent.experiments import managed, csv_training, inputs, service, study, data_profile
from spectrumagent.experiments.conversation import ExperimentDialogue, DraftIssue
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.sample_set import SnapshotStore, Identity, store as disk


@pytest.fixture(autouse=True)
def no_compute(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected numerical job')
    monkeypatch.setattr(study, 'evaluate', forbidden)
    monkeypatch.setattr(service.ExperimentModel, 'fit', forbidden)
    monkeypatch.setattr(service.ExperimentModel, 'decision_function', forbidden)
    monkeypatch.setattr(data_profile, 'plots', lambda *a, **kw: [])


def load(base, cfg):
    return inputs.load_input(cfg.train, cfg.wavelengths_nm, cfg.classes, local=base.service.paths)


def folds(base, owner):
    base.study.prepare_structured(owner, str(uuid4()), dict(folds=2, profiles=['raw'],
        normalizations=['none'], components_min=1, components_max=1), structured=True)
    with connect_database(base.database) as db:
        draft = base.study._active_preview(owner, db)
    cfg = ExperimentConfig.model_validate(draft['config'])
    data, (groups, splits, _, _) = base.study.prepare_evaluation(draft, cfg, lambda **kw: None)
    assert len(splits) == 2
    for train, valid in splits:
        assert not set(groups[train]) & set(groups[valid])
    return cfg, data, groups, [v.tolist() for _,v in splits]


@pytest.mark.parametrize('task', ['classification', 'regression'])
def test_real_entry(csv_env, tmp_path, monkeypatch, task):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    unit = 'g' if task == 'regression' else None
    axis = np.arange(1200.,1240.,5.)
    table = publish(csv_env, tmp_path, group='sample', kind=task, unit='um', target_unit=unit, axis=axis)
    source = CsvStore(worker.paths).read(table, cache=False)
    if not unit:
        events = actions(app, owner, ui_action=dict(kind='csv_start_training', table_id=table))
        assert step(events, 'experiments.draft_presentation')['csv_selection']
    else:
        csv_training.prepare_from_csv(base, worker.paths, owner, table)
    base.update(owner, DraftUpdate(expected_revision=1, test_usage='none'))
    reopened = ExperimentDialogue(base.service)
    record = reopened._read(owner)
    assert not record['sources'] and record['revision'] == 2
    cfg = reopened._config(record)
    assert cfg.train.kind == 'managed_v1' and cfg.test is None and cfg.target_unit == unit
    assert cfg.wavelengths_nm == axis.tolist() and cfg.train.spectrum.wavelength_unit == 'um'
    assert 'manifest_sha256' not in cfg.model_dump_json() and str(tmp_path) not in json.dumps(record['document'])
    hashes, checks = reopened.review_sources(cfg)
    assert checks['status'] == 'no_test' and len(hashes) == 1
    inputs.pin_reviewed_inputs(cfg, hashes, local=worker.paths)
    actual = load(reopened, cfg)
    assert actual.X.dtype == np.float64 and np.array_equal(actual.X, source.X)
    assert [o['row_id'] for o in actual.origins] == source.metadata.rows.row_ids
    assert [o['sample_id'] for o in actual.origins] == source.metadata.rows.sample_ids
    assert actual.y.tolist() == (list(range(48)) if unit else [1,2]*24)
    seen = []

    class StopFit(Exception):
        pass

    def intercept(model, X, y):
        seen.append((X,y))
        raise StopFit

    monkeypatch.setattr(service.ExperimentModel, 'fit', intercept)
    identifier = str(uuid4())
    with connect_database(base.database) as db:
        projects.register(db, 'experiment', identifier)
    folder = base.service.folder(identifier)
    from spectrumagent.storage import guard
    guard.mkdir(folder, parents=True)
    with pytest.raises(StopFit):
        reopened.service._execute(identifier, folder, cfg, source_claim=(owner,2,None), expected_sources=hashes)
    other, data, groups, _ = folds(base, owner)
    assert other.train == cfg.train and data.target_unit == actual.target_unit == unit
    assert actual.origins == data.origins and data.training_facts == actual.training_facts
    assert np.array_equal(seen[0][0], data.X) and np.array_equal(seen[0][1], data.y)
    assert len(set(groups)) == 6
    assert not base.tasks.latest(owner)


def test_reserved(csv_env, tmp_path, monkeypatch):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env, tmp_path, group='source', axis=np.arange(1000.,1010.))
    csv_training.prepare_from_csv(base, worker.paths, owner, table)
    stale = base._config(base._read(owner), training_only=True)
    csv_training.split_csv(base, worker.paths, owner, test_numbers=[5,6])
    record = base._read(owner)
    with connect_database(base.database) as db:
        _, pin, _ = managed.registered(db, record['document']['train']['binding'])
    train = SnapshotStore(worker.paths)._folder(pin.identity)
    calls = []
    original = Path.open
    original_hash = inputs.sha256

    def forbidden(*a, **kw):
        calls.append('forbidden')
        pytest.fail('parent or test accessed')

    def check(path):
        if path.name in ('samples.npz','manifest.json','metadata.json','evidence.json','data.csv','test.npz') and path.parent != train:
            forbidden()

    def watch(path, *a, **kw):
        check(path)
        return original(path, *a, **kw)

    def hashed(path, *a, **kw):
        check(Path(path))
        return original_hash(path, *a, **kw)

    monkeypatch.setattr(Path, 'open', watch)
    monkeypatch.setattr(inputs, 'sha256', hashed)
    for target, key in [(CsvStore,'read'), (SnapshotStore,'inspect'), (managed,'verify_source'),
                        (disk,'verify_source'), (disk.SampleSet,'take'), (inputs,'archives'), (inputs,'image_samples')]:
        monkeypatch.setattr(target,key,forbidden)
    with pytest.raises(DataError):
        load(base, stale)
    with pytest.raises(DraftIssue, match='留出'):
        base._config(record)
    cfg = base._config(record, training_only=True)
    base.review_sources(cfg)
    ctx = object.__new__(ExperimentContext)
    ctx.dialogue, ctx.owner = base, owner
    with connect_database(base.database) as db:
        ctx.sources_bound(db)
    profile = base.data_profiles.training_profile(owner, ctx)
    assert profile['total_count'] == 32 and 'PET' not in profile['facts_json']
    assert '8-0' not in profile['facts_json'] and 'sha256' not in profile['facts_json']
    _, data, groups, _ = folds(base, owner)
    assert len(data.X) == 32 and len(set(groups)) == 4
    assert data.training_facts['counts'] == {'PE':16,'PET':16}
    with pytest.raises(DataError):
        csv_training.prepare_from_csv(base, worker.paths, owner, table, test_table_id=str(uuid4()))
    with pytest.raises(DataError, match='留出'):
        csv_training.prepare_from_csv(base, worker.paths, owner, table)
    with pytest.raises(DataError):
        inputs.archive_files(train/'samples.npz')
    base.study.cancel_preview(owner)
    base.update(owner, DraftUpdate(expected_revision=2, axis=dict(kind='crop', start_nm=1001., stop_nm=1008.)))
    base.update(owner, DraftUpdate(expected_revision=3, axis=dict(kind='grid', start_nm=1001., stop_nm=1008., step_nm=.5)))
    changed = base._config(base._read(owner), training_only=True)
    assert changed.resample_method == 'linear'
    replay = load(base, changed)
    assert replay.X.shape == (32,15) and np.array_equal(replay.X[:,::2], data.X[:,1:-1])
    assert replay.origins == data.origins
    with pytest.raises(DataError):
        load(base, cfg)
    assert not calls


def test_subsets():
    identity = Identity(project_id='p', asset_id='s', snapshot_id='v')
    projections = []
    for outside in ['B','very_long_unknown']:
        raw = memory(identity, np.array([[.5,1.],[1/3,1/7]]), y=['A',outside], loss=loss(1e-5),
            targets=dict(kind='classification', dtype='utf8', classes={'A':'first',outside:'private'},
                         unit=None, missing_count=0))
        train = raw.take([0], identity.model_copy(update=dict(snapshot_id='train',role='train',split_id='s1')))
        assert train.metadata.parent.fingerprint == raw.fingerprint and train.metadata.conversion.measured_max > 0
        assert np.max(abs(train.X-np.array([[.5,1.]]))) == 0
        facts = managed.observed(train)
        assert facts['measured_max'] is None and facts['counts'] == {'A':1}
        with pytest.raises(DataError):
            managed.observed(train, raw.metadata.targets.classes)
        projections.append(facts)
    assert projections[0] == projections[1]
    with pytest.raises(DataError):
        managed.exact(np.array([2**53+1], np.uint64))


def test_memory_and_binding(csv_env, monkeypatch):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    identity = Identity(project_id=caller.project_id, asset_id='memory', snapshot_id='v')
    values = v2.ValueSemantics(stage='reflectance', quantity='reflectance', unit=None, scale=None, offset=None,
                              declaration_source='user', warnings=[])
    processing = v2.Processing(path='none', state='known', input_values=values, b01=None, steps=[], transform_fingerprint=None)
    processing.transform_fingerprint = v2.transform_fingerprint(processing)
    opts = dict(values=values, processing=processing, fitting=dict(scope='none', split_id=None, fold_id=None,
                training_fingerprint=None, state_refs=[]), axis=dict(axis_kind='wavelength', feature_count=2,
                wavelengths=[1.,1.1], wavelength_unit='um', names=None, units=None, fingerprint_policy='definition_only',
                implementation=None, axis_sha256=None))
    targets = dict(kind='classification', dtype='integer', classes={'0':'zero','-2':'low'}, unit=None, missing_count=0)
    sample = memory(identity, y=[0,-2], targets=targets, **opts)
    missing = memory(identity, y=[0,None], targets=dict(targets,missing_count=1), **opts)
    with pytest.raises(DataError):
        managed.save_memory(base,owner,missing)
    with pytest.raises(DataError):
        managed.save_memory(base,owner,sample.take([0], identity.model_copy(update=dict(role='test',split_id='s',snapshot_id='t'))))
    with monkeypatch.context() as patch:
        patch.setattr(disk,'MAX_NPZ',24)
        with pytest.raises(DataError,match='512'):
            managed.save_memory(base,owner,sample)
    with monkeypatch.context() as patch:
        def late(*args):
            raise RuntimeError('rollback')
        patch.setattr(base.study,'discard_preview',late)
        with pytest.raises(RuntimeError):
            managed.save_memory(base,owner,sample)
    assert not base._read(owner)
    with connect_database(base.database) as db:
        assert not db.execute('SELECT 1 FROM experiment_sample_binding').fetchone()
    managed.save_memory(base,owner,sample,request_id='first')
    with pytest.raises(DataError):
        managed.save_memory(base,owner,sample,request_id='first')
    cfg = base._config(base._read(owner))
    data = load(base,cfg)
    assert [cfg.classes[k] for k in data.y] == ['zero','low']
    with connect_database(base.database) as db:
        evidence, receipt, _ = managed.registered(db, cfg.train.binding)
        db.execute('UPDATE experiment_sample_binding SET enabled=0')
    with pytest.raises(DataError):
        load(base,cfg)
    with connect_database(base.database) as db:
        evidence['receipt']['identity']['role']='test'
        db.execute('UPDATE experiment_sample_binding SET enabled=1,evidence=?',(json.dumps(evidence),))
    with pytest.raises(DataError):
        load(base,cfg)
    with connect_database(base.database) as db:
        evidence['receipt']['identity']['role']='train'
        db.execute('UPDATE experiment_sample_binding SET evidence=?',(json.dumps(evidence),))
    with projects.bind(str(uuid4())), pytest.raises(DataError):
        load(base,cfg)
    carrier = SnapshotStore(worker.paths)._folder(receipt.identity)/'samples.npz'
    carrier.write_bytes(b'bad')
    with pytest.raises(DataError):
        load(base,cfg)
    compare_holdouts(base, owner, identity, opts)


def compare_holdouts(base, owner, identity, opts):
    from spectrumagent.sample_set import Confirmation
    # Each object has two sources. An external key additionally connects the first two objects.
    ids = [f'private-{i//2}' for i in range(14)]
    src = ['left','right']*7
    rids = [f'r{i}' for i in range(14)]
    rows = dict(row_ids=rids, source_ids=src, sample_ids=ids, sample_mapping_status='user_confirmed',
                batch_ids=[None]*14, region_ids=[None]*14, group_ids=[None]*14,
                grouping_basis='unknown', grouping_scope_id=None)
    confirmation = Confirmation(project_id=identity.project_id, reference='known',revision=1,
        assignments={rid:[s,i] for rid,s,i in zip(rids,src,ids)})
    external = dict(scope_id='lab', group_ids=['merged' if i in (0,2) else f'key-{i}' for i in range(14)])
    views = []
    for unknown, value in [('B',1/7), ('held-secret',1/3)]:
        X = np.arange(28,dtype=np.float64).reshape(14,2)
        X[-2:] = value
        parent = memory(identity, X, rows=rows, y=['A','C']*6+[unknown]*2, loss=loss(1e-5),
                        confirmation=confirmation, fold_groups=external, targets=dict(kind='classification',
                        dtype='utf8',unit=None,classes={'A':'first','C':'third',unknown:'private'},missing_count=0), **opts)
        dev = parent.take(list(range(12)),identity.model_copy(update=dict(role='train',split_id='approved',snapshot_id='dev')))
        managed.save_memory(base,owner,dev)
        record = base._read(owner)
        cfg = base._config(record)
        data = load(base,cfg)
        assert data.training_facts['measured_max'] is None
        assert cfg.classes == {1:'first',2:'third'}
        groups, parts, _, _ = study.make_folds(data, 'npz_group', dict(seed=42,folds=2),cfg)
        assert groups[0] == groups[1] == groups[2] == groups[3]
        assert len(set(groups)) == 5
        assert all(not set(groups[a]) & set(groups[b]) for a,b in parts)
        ctx = object.__new__(ExperimentContext)
        ctx.dialogue, ctx.owner = base, owner
        with connect_database(base.database) as db:
            ctx.sources_bound(db)
        summary = base.data_profiles.training_profile(owner,ctx)['facts_json']
        assert 'private-' not in summary and 'held-secret' not in summary
        views.append((data.X.tobytes(), data.training_facts, summary, [v.tolist() for _,v in parts]))
    assert views[0] == views[1]


def test_reserved_after_replacing_current_draft(csv_env, tmp_path, monkeypatch, record_property):
    from spectrumagent.experiments import csv_usage

    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    sessions = app.state.agent_sessions
    other = sessions.create(project_id=caller.project_id)['id']
    store = CsvStore(worker.paths)
    a, b = [publish(csv_env, tmp_path, seed=i, group='source', axis=np.arange(1000.,1010.)) for i in (8, 19)]
    assert a != b

    def select(table, request, session=owner):
        csv_training.prepare_from_csv(base, worker.paths, session, table, request_id=request)

    def rows():
        cfg = base._config(base._read(owner), training_only=True)
        return {row['row_id'] for row in load(base, cfg).origins}

    def counts():
        with connect_database(base.database) as db:
            return dict(reservations=db.execute('SELECT count(*) FROM experiment_sample_reservation').fetchone()[0],
                        visible_holds=len(list(csv_usage.holds(db, store))))

    all_a, all_b = [set(store.read(t, cache=False).metadata.rows.row_ids) for t in (a, b)]
    select(a, 'initial')
    csv_training.split_csv(base, worker.paths, owner, test_numbers=[5,6], request_id='initial')
    dev = rows()
    held = all_a - dev
    assert len(dev) == 32 and len(held) == 16 and not (dev & held)
    out = dict(initial_train=len(dev), initial_held=len(held), initial_overlap=len(dev & held), before=counts())
    assert out['before'] == dict(reservations=1, visible_holds=1)
    original, checked = CsvStore.read, csv_training._checked
    opened, checks = [], []

    def tracked(store, identifier, *args, **kwargs):
        if identifier == a:
            opened.append('read')
        return original(store, identifier, *args, **kwargs)

    def tracked_check(store, identifier):
        if identifier == a:
            checks.append('checked')
        return checked(store, identifier)

    monkeypatch.setattr(CsvStore, 'read', tracked)
    monkeypatch.setattr(csv_training, '_checked', tracked_check)

    def blocked(request, session=owner, code='MANAGED_HOLDOUT'):
        with pytest.raises(DataError) as error:
            select(a, request, session)
        assert error.value.code == code
        assert not opened and not checks
        return error.value.code

    out['duplicate'] = blocked('initial', code='EXPERIMENT_DRAFT_CONFLICT')
    out['active_reopen'] = blocked('while_active')
    select(b, 'replace')
    replaced = base._read(owner)
    base = ExperimentDialogue(base.service)
    assert base._read(owner) == replaced
    out['after_replace'] = counts()
    assert out['after_replace'] == out['before']
    different = projects.Projects(base.database).create('independent')['id']
    with projects.bind(different), connect_database(base.database) as db:
        assert not list(managed.reservations(db))
        csv_usage.guard_managed(db, a)
    out['return_error'] = blocked('return')
    blocked('initial', code='EXPERIMENT_DRAFT_CONFLICT')
    out['other_session'] = blocked('return', other)
    assert not base._read(other) and base._read(owner) == replaced
    current = rows()
    out.update(current_training_size=len(current), reserved_rows_in_training=len(current & held),
               is_a=replaced['document']['csv_selection']['table_id'] == a)
    assert replaced['document']['csv_selection']['table_id'] == b and current == all_b and not current & held
    assert not base.tasks.latest(owner)
    with connect_database(base.database) as db:
        binding, raw = db.execute('SELECT binding,scope FROM experiment_sample_reservation').fetchone()
        db.execute('UPDATE experiment_sample_binding SET enabled=0 WHERE binding=?', (binding,))
        db.execute("UPDATE spectral_table SET name='renamed' WHERE id=?", (a,))
    blocked('disabled', other)
    assert base.cancel(owner)
    assert sessions.archive(owner)['archived']
    out['after_archive'] = counts()
    assert out['after_archive'] == out['before']
    blocked('archived', other)
    with connect_database(base.database) as db:
        with pytest.raises(DataError):
            managed.registered(db, binding)
        db.execute("UPDATE experiment_sample_reservation SET scope=json_set(scope,'$.mask','00')")
    blocked('bad_scope', other)
    with connect_database(base.database) as db:
        db.execute('DELETE FROM experiment_sample_reservation')
    blocked('missing_scope', other)
    select(b, 'unrelated', other)
    assert len(load(base, base._config(base._read(other), training_only=True)).X) == 48
    with connect_database(base.database) as db:
        db.execute('INSERT INTO experiment_sample_reservation VALUES (?,?)', (binding, raw))
        db.execute('DELETE FROM experiment_sample_binding WHERE binding=?', (binding,))
        assert not db.execute('SELECT 1 FROM experiment_sample_reservation').fetchone()
    blocked('cascade', other)
    # B was actually read for development. It cannot acquire independent-test status later.
    csv_training.split_csv(base, worker.paths, other, test_numbers=[5,6])
    prior = base._read(other)
    assert prior['document']['test_usage'] == 'development_regression'
    with connect_database(base.database) as db, pytest.raises(DataError, match='交叉'):
        csv_usage.check_experiment(db, base, prior, independent=True)
    out.update(a_reads_after_reservation=len(opened), a_checks=len(checks))
    record_property('holdout_counts', out)


def test_reservation_between_read_and_commit(csv_env, tmp_path, monkeypatch, record_property):
    from spectrumagent.experiments import csv_usage

    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    old, late = [app.state.agent_sessions.create(project_id=caller.project_id)['id'] for _ in range(2)]
    table = publish(csv_env, tmp_path, group='source', axis=np.arange(1000.,1010.))
    store = CsvStore(worker.paths)
    scope = csv_usage.scope(csv_usage.metadata(store, table))
    for session in (owner, old):
        csv_training.prepare_from_csv(base, worker.paths, session, table)
    stale = base._config(base._read(old), training_only=True)
    original = csv_training._save
    calls = []

    def interleave(*args, **kwargs):
        assert args[1] == late and kwargs['pending']['scope']['train']['mask'] is None
        monkeypatch.setattr(csv_training, '_save', original)
        csv_training.split_csv(base, worker.paths, owner, test_numbers=[5,6], request_id='win')
        calls.append(base._read(owner))
        monkeypatch.setattr(CsvStore, 'read', lambda *a, **kw: pytest.fail('parent reopened'))

    def stale_save(*args, **kwargs):
        interleave(*args, **kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(csv_training, '_save', stale_save)
    with pytest.raises(DataError) as rejected:
        csv_training.prepare_from_csv(base, worker.paths, late, table, request_id='late')
    assert rejected.value.code == 'MANAGED_HOLDOUT'
    assert calls == [base._read(owner)] and not base._read(late)
    assert calls[0]['document']['test_usage'] == 'independent_test'
    with connect_database(base.database) as db:
        assert not db.execute('SELECT 1 FROM experiment_sample_binding WHERE owner=?', (late,)).fetchone()
        assert len(list(csv_usage.holds(db, store))) == 1
        with pytest.raises(DataError):
            csv_usage.protect(db, store, scope)
    assert len(load(base, base._config(calls[0], training_only=True)).X) == 32
    monkeypatch.setattr(SnapshotStore, 'read', lambda *a, **kw: pytest.fail('old full snapshot read'))
    with pytest.raises(DataError):
        base.review_sources(stale)
    with pytest.raises(DataError):
        inputs.load_input(stale.train, stale.wavelengths_nm, stale.classes, local=worker.paths,
                          claim=(old, stale.train.revision, None))
    with pytest.raises(DataError):
        base.data_profiles._csv(table)
    with pytest.raises(DraftIssue):
        base.data_profiles._draft(base._read(old), lambda: None)
    with pytest.raises(DataError):
        study.study_group_support(stale, None, 'npz_group', local=worker.paths)
    with pytest.raises(DataError):
        csv_training.split_csv(base, worker.paths, old, test_numbers=[1,2])
    record_property('holdout_counts', dict(late_commits=0, authorized_train=32, stale_snapshot_reads=0,
                                          parent_reads_after_reservation=0))
