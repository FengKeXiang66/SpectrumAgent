import json
from pathlib import Path
from uuid import uuid4

import h5py
import numpy as np
import pytest
from scipy.io import savemat
from scipy.sparse import csc_matrix

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.data import DataError
from spectrumagent.experiments import mat_io
from spectrumagent.experiments.inference import InferenceConfig, file_entries, npz_values
from spectrumagent.experiments.inputs import load_input
from spectrumagent.experiments.schema import ArchiveInput
from test_experiment_conversation import application, workspace, wait_task, confirm_current
from test_experiment_inference import wait
from test_experiment_study import until
from test_single_loop_agent import Model, card, names, owner, say, send, tool


WAVES = np.arange(1100, 1140, 5, dtype=float)


def write_mat(path, version, **fields):
    if version == 'mat_v5':
        values = {}
        for key, value in fields.items():
            if value.dtype.kind in 'US' and value.ndim == 1:
                values[key] = value.astype(object).reshape(-1, 1)
            else:
                values[key] = value
        savemat(path, values, do_compression=True)
        return
    with h5py.File(path, 'w', userblock_size=512) as archive:
        refs = archive.create_group('#refs#')
        for name, value in fields.items():
            if value.dtype.kind in 'US':
                dataset = archive.create_dataset(name, (1, len(value)), dtype=h5py.ref_dtype)
                dataset.attrs['MATLAB_class'] = b'cell'
                for i, word in enumerate(value):
                    codes = np.frombuffer(word.encode('utf-16-le'), dtype='<u2')
                    char = refs.create_dataset(f'{name}{i}', data=codes[:, None])
                    char.attrs['MATLAB_class'] = b'char'
                    dataset[0, i] = char.ref
            else:
                dataset = archive.create_dataset(name, data=value.T)
                dataset.attrs['MATLAB_class'] = b'double'
    with path.open('r+b') as stream:
        stream.write(b'MATLAB 7.3 MAT-file')


def spectra(seed, rows=32):
    y = np.tile(['PE', '纸📄'], rows // 2)
    X = np.random.default_rng(seed).normal(0, .03, (rows, len(WAVES)))
    X += 3 + (y[:, None] == 'PE') * np.linspace(.1, 1., len(WAVES))
    return X, y


def archive_input(path):
    return dict(kind='npz', paths=[str(path)], spectra_key='X', labels_key='y',
                wavelengths_key='axis', wavelength_unit='um', input_stage='spectra',
                neighborhood=1, evaluation_unit='spectrum')


@pytest.mark.parametrize('version', ['mat_v5', 'mat_v73'])
def test_mat_inspection_and_rejections(tmp_path, version, monkeypatch):
    path = tmp_path / 'private filename.mat'
    X, y = spectra(44)
    write_mat(path, version, X=X, y=y, axis=(WAVES/1000)[None, :],
              cube=np.zeros((3, 4, 8)), complex_matrix=X + 1j, group=np.arange(len(y))[:, None])
    info = mat_io.inspect_archive(path)
    assert info['format'] == version
    fields = {field['name']: field for field in info['fields']}
    assert fields['X']['shape'] == X.shape and fields['X']['supported']
    assert fields['y']['shape'] == y.shape
    assert fields['group']['shape'] == (len(y), 1)
    assert fields['cube']['is_3d_cube'] and not fields['cube']['supported']
    assert '复数' in fields['complex_matrix']['note']
    encoded = json.dumps(info, ensure_ascii=False)
    assert all(secret not in encoded for secret in (path.name, str(path), '纸📄', str(X[0, 0])))
    arrays = mat_io.load_archive_arrays(path, ['X', 'y', 'axis'])
    np.testing.assert_array_equal(arrays['X'], X)
    np.testing.assert_array_equal(arrays['y'], y)
    spec = archive_input(path)
    def cancel():
        raise DataError('INFERENCE_CANCELLED', '已取消')
    with pytest.raises(DataError) as cancelled:
        npz_values(path, ArchiveInput.model_validate(spec), WAVES, cancel)
    assert cancelled.value.code == 'INFERENCE_CANCELLED'
    for key, classes, reason in [('cube', {1:'PE', 2:'纸📄'}, '三维立方体'),
                                 ('complex_matrix', {1:'PE', 2:'纸📄'}, '复数'),
                                 ('X', {1:'PE', 2:'PET'}, '未声明')]:
        with pytest.raises(DataError, match=reason) as bad:
            load_input(ArchiveInput.model_validate({**spec, 'spectra_key':key}), WAVES, classes)
        assert bad.value.code == 'EXPERIMENT_INPUT_INVALID'
    np.savez(tmp_path/'mix.npz', X=X)
    with pytest.raises(ValueError, match='同时包含 NPZ 与 MAT'):
        mat_io.archive_files(tmp_path)
    with pytest.raises(DataError, match='不能混用'):
        file_entries(ArchiveInput.model_validate({**spec, 'paths':[str(path), str(tmp_path/'mix.npz')]}))
    monkeypatch.setattr(mat_io, 'MAX_MAT_BYTES', 16)
    with pytest.raises(DataError, match='512 MiB'):
        mat_io.inspect_archive(path)


def test_mat_char_arrays(tmp_path):
    v5, hdf = tmp_path/'chars.mat', tmp_path/'chars73.mat'
    chars = np.array([list('PE '), list('PET')])
    savemat(v5, {'names':chars, 'sparse':csc_matrix((100_000, 100_000))})
    with h5py.File(hdf, 'w') as archive:
        dataset = archive.create_dataset('names', data=np.array([[ord(c) for c in row] for row in chars], dtype=np.uint16).T)
        dataset.attrs['MATLAB_class'] = b'char'
        archive['external'] = h5py.ExternalLink(v5.name, 'names')
    for path in (v5, hdf):
        np.testing.assert_array_equal(mat_io.load_archive_arrays(path, ['names'])['names'], ['PE', 'PET'])
    fields = {item['name']: item for item in mat_io.inspect_archive(v5)['fields']}
    assert not fields['sparse']['supported'] and '稀疏矩阵' in fields['sparse']['note']
    with pytest.raises(ValueError, match='稀疏矩阵'):
        mat_io.load_archive_arrays(v5, ['sparse'])
    with pytest.raises(ValueError, match='顶层数组'):
        mat_io.load_archive_arrays(hdf, ['external'])


def test_mat_dialogue_training_study_and_unlabelled_inference(application, tmp_path, monkeypatch):
    dialogue = application.state.agent_tools.experiment_dialogue
    sid = owner(application)
    training, testing = tmp_path/'private training.mat', tmp_path/'private testing.mat'
    X, y = spectra(46)
    validation, validation_y = spectra(47, 16)
    write_mat(training, 'mat_v5', X=X, y=y, axis=(WAVES/1000)[:, None],
              groups=np.repeat(np.arange(8), 4)[:, None])
    write_mat(testing, 'mat_v73', X=validation, y=validation_y, axis=(WAVES/1000)[None, :])
    def inspect(messages, tools):
        wire = json.dumps(messages, ensure_ascii=False)
        assert 'S1' in wire and all(secret not in wire for secret in (training.name, str(training), '纸📄'))
        assert 'experiments.input_inspect' in names(tools)
        return tool('experiments.input_inspect', {'source_ref':'S1'})
    events = send(application, sid, f'"{training}"', Model(inspect, say('字段已核对。')))
    assert card(events, 'experiments.input_inspect')['file_1_format'] == 'mat_v5'
    assert not card(events, 'datasets.intake')

    patch = dict(expected_revision=0, name='MAT 双文件训练', test_usage='development_regression',
                 axis=dict(kind='archive', role='train'), preprocessing=[dict(op='center')],
                 classes=[dict(label=1, name='PE'), dict(label=2, name='纸📄')],
                 model=dict(n_components=2, scale=False, max_iter=1000))
    for role, path, ref in [('train',training,'S1'), ('test',testing,'S2')]:
        patch[role] = archive_input(path)
        patch[role].pop('paths')
        patch[role]['source_refs'] = [ref]
    patch['train']['groups_key'] = 'groups'
    events = send(application, sid, f'测试用 "{testing}"', Model(tool('experiments.draft_update', patch)))
    assert card(events, 'experiments.draft_presentation')['draft_ready'], events
    # Verify Study preparation and execution do not open the held-out MAT file.
    with monkeypatch.context() as lock:
        opened = Path.open
        def no_holdout(path, *args, **kwargs):
            assert path != testing
            return opened(path, *args, **kwargs)
        lock.setattr(Path, 'open', no_holdout)
        _, preview = dialogue.study.prepare_structured(sid, str(uuid4()), dict(folds=2, profiles=['raw'],
            normalizations=['none'], components_min=1, components_max=2), structured=True)
        identifier = dialogue.study.submit_action(sid, str(uuid4()), preview['study_preview_id'])['study_id']
        assert until(dialogue.study, sid, identifier)['status'] == 'succeeded'
        assert dialogue.study.result(sid, identifier)['best']
    # Study retires its input draft. Restore it before checking the MAT sources
    # and issuing a separate formal training review.
    assert not dialogue._read(sid)['active'] and not dialogue.confirmation(sid, 'experiment')
    dialogue.resume_training(sid, expected_revision=dialogue._read(sid)['revision'])
    review = dialogue.presented(sid, str(uuid4()))
    assert review['can_run'], review.get('question')
    confirm_current(application, sid)
    task = wait_task(dialogue.tasks, sid, dialogue.tasks.latest(sid))
    assert task['status'] == 'succeeded', task
    model_id = task['experiment_id']
    model = dialogue.service.archive.load_model(model_id)
    expected = model.predict(validation, model.config.wavelengths_nm)
    with np.load(dialogue.service.artifact(model_id, 'test_predictions.npz'), allow_pickle=False) as data:
        np.testing.assert_array_equal(data['prediction'], expected)
    inference = dialogue.inference.service
    for version in ('mat_v5', 'mat_v73'):
        path = tmp_path/f'{version}.mat'
        write_mat(path, version, X=validation, axis=(WAVES/1000)[:, None])
        spec = archive_input(path)
        spec.pop('labels_key')
        config = InferenceConfig.model_validate(dict(model_id=model_id, input=spec))
        with pytest.raises(DataError, match='请先审阅推理方案'):
            inference.submit(sid, config, inference.inspect(config))
        from spectrumagent.agent.tools.inference import InferenceUpdate
        dialogue.inference.prepare_files(sid, model_id, [str(path)])
        spec.pop('paths')
        spec['source_refs'] = ['I1']
        dialogue.inference.update(sid, InferenceUpdate(
            expected_revision=dialogue.inference.read(sid)['revision'], input=spec))
        view = dialogue.inference.presented(sid, str(uuid4()))
        assert view['can_run'], view.get('question')
        assert card(confirm_current(application, sid, 'inference'), 'experiments.inference_run')
        ident = dialogue.inference.read(sid)['run_id']
        state = wait(inference, model_id, ident)
        assert state['status'] == 'succeeded', state
        with np.load(inference.artifact(model_id, ident, '0.npz'), allow_pickle=False) as data:
            np.testing.assert_array_equal(data['prediction'], expected)


def test_single_mat_split_profiles_trains_and_rejects_tampered_manifest(application, tmp_path):
    dialogue = application.state.agent_tools.experiment_dialogue
    with connect_database(dialogue.database) as db:
        project = projects.current(db)
    set_project_paths(dialogue.service.paths, project, '', str(tmp_path/'chosen'))
    sid = owner(application)
    path = tmp_path/'grouped spectra.mat'
    X, y = spectra(48)
    write_mat(path, 'mat_v73', X=X, y=y, groups=np.repeat(np.arange(8), 4)[:, None], axis=WAVES[None,:]/1000)
    args = dict(source_ref='S1', spectra_key='X', labels_key='y', wavelengths_key='axis',
                wavelength_unit='um', groups_key='groups', test_fraction=.25, split_mode='random', seed=123)
    events = send(application, sid, f'划分 "{path}"', Model(tool('experiments.archive_split', args)))
    assert card(events, 'experiments.draft_presentation')['draft_ready'], events
    review = card(events, 'experiments.draft_presentation')
    detail = review['draft_split_detail']
    assert detail['seed'] == 123 and (detail['train_total'], detail['test_total']) == (24, 8)
    assert sum(detail['train_class_counts'].values()) == 24
    assert {r['number'] for role in ('train_items','test_items') for r in detail[role]} == set(range(1,33))
    assert '[训练]' in review['draft_images'] and '[测试]' in review['draft_images']
    assert '种子 123' in review['draft_summary'] and path.name not in str(detail) and str(tmp_path) not in str(detail)
    assert dialogue.tasks.latest(sid) is None
    record = dialogue._read(sid)
    config = dialogue._config(record)
    train, test = Path(config.train.paths[0]), Path(config.test.paths[0])
    with np.load(train) as a, np.load(test) as b:
        assert set(a['groups']).isdisjoint(b['groups']) and len(b['y']) == 8
    assert dialogue.data_profiles.run(sid, 'active_draft')['profile_id']
    edit = dict(expected_revision=record['revision'], preprocessing=[dict(op='band_aggregate',
                mode='count', target_bands=4, reducer='mean')])
    events = send(application, sid, '聚合为四个波段', Model(tool('experiments.draft_update', edit)))
    assert card(events, 'experiments.draft_presentation')['draft_ready'], events
    confirm_current(application, sid)
    task = wait_task(dialogue.tasks, sid, dialogue.tasks.latest(sid))
    assert task['status'] == 'succeeded', task
    assert dialogue.service.get(task['experiment_id'])['config']['test_usage'] == 'development_regression'
    manifest = train.with_name('manifest.json')
    content = json.loads(manifest.read_bytes())
    assert content['source_sha256'] and content['parameters']['seed'] == 123
    content['parameters']['seed'] = 456
    manifest.write_text(json.dumps(content), encoding='utf-8')
    with pytest.raises(DataError, match='快照或清单已变化'):
        dialogue.service.run(config)


def test_split_details_are_bounded_without_truncating_totals():
    from spectrumagent.experiments.split_detail import table_split

    data = {role: ([1] * 501, None) for role in ('train', 'test')}
    detail = table_split('按行划分', [{'name':'PE','label':1}], data, seed=0)
    assert detail['truncated'] and detail['seed'] == 0
    for role in data:
        assert len(detail[role+'_items']) == 500
        assert detail[role+'_total'] == 501 and detail[role+'_class_counts'] == {'PE':501}
