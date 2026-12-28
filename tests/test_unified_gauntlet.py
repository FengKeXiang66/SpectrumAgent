"""Offline cross-feature acceptance tests using real local services and scripted tools."""
import builtins
from contextlib import contextmanager
import csv
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.tools.inference import InferenceUpdate
from spectrumagent.csv_store.probe import probe_csv_file
from spectrumagent.data import DataError
from spectrumagent.experiments import archive_split, csv_training, data_profile, workspace_training
from spectrumagent.experiments.cnn1d import NO_LINEAR_WEIGHTS
from spectrumagent.experiments.conversation import DraftIssue
from spectrumagent.experiments.inputs import load_input
from test_chat_csv_import import CARD, DRAFT, PROBE, URL, action, send as post, step
from test_cnn1d_classifier import CPU
from test_csv_primary_store import application, csv_env, workspace
from test_experiment_conversation import confirm_current, wait_task
from test_experiment_inference import prepare as prepare_inference, wait
from test_experiment_study import until
from test_mat_import import WAVES, spectra, write_mat
from test_single_loop_agent import Model, card, enable, journaled, names, say, send, tool
from test_workspace_training import imported

DISTANCES = {'sam_deg', 'cosine', 'euclidean'}
EGGS = Path(r'D:\data1022\egg\spectra and reference parameters.csv')


@contextmanager
def no_test_reads(monkeypatch, *paths, allow_identity=False):
    """Guard both direct opens and pathlib/NumPy reads, including background Study."""
    attempts = []

    class IdentityOnly:
        # file_snapshot checks fstat and Windows ChangeTime via fileno.
        def __init__(self, stream):
            self.fileno = stream.fileno

        def __getattr__(self, name):
            attempts.append(name)
            raise AssertionError('holdout access: ' + name)

    @contextmanager
    def identity_only(file, *args, **kwargs):
        with io_open(file, *args, **kwargs) as stream:
            yield IdentityOnly(stream)

    def guard(original):
        def checked(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and Path(file).absolute() in paths:
                if allow_identity and original is io_open and args[:1] == ('rb',):
                    return identity_only(file, *args, **kwargs)
                attempts.append(True)
                raise AssertionError('holdout read')
            return original(file, *args, **kwargs)
        return checked

    io_open = io.open
    with monkeypatch.context() as m:
        for module, name in ((builtins, 'open'), (io, 'open'), (np, 'load')):
            m.setattr(module, name, guard(getattr(module, name)))
        yield
    assert not attempts


class Conversation:
    def __init__(self, app, sid):
        self.app, self.sid = app, sid
        app.state.agent_sessions.activate(sid)
        self.base = app.state.agent_tools.experiment_dialogue
        self.model = Model()

    def call(self, text, name, **kwargs):
        full_name = 'experiments.' + name

        def invoke(messages, tools):
            if full_name not in names(tools):
                self.model.replies.insert(0, tool(full_name, kwargs))
                return enable('results' if name == 'explain_result' else 'experiment')
            return tool(full_name, kwargs)

        self.model.replies = [invoke, say('已核对。')]
        events = send(self.app, self.sid, text, self.model)
        assert card(events, full_name) is not None, [
            p['result_summary'] for event, p in events if event == 'step' and p['status'] != 'ok']
        return events

    def update(self, **patch):
        events = self.call('修改训练方案', 'draft_update',
                           expected_revision=self.base._read(self.sid)['revision'], **patch)
        assert card(events, 'experiments.draft_presentation')['draft_ready']
        return self.config()

    def config(self):
        return self.base._config(self.base._read(self.sid))

    def profile(self, source='active_draft', **kwargs):
        events = self.call('体检数据，查看类间差异', 'data_profile', source_kind=source, **kwargs)
        identifier = card(events, 'experiments.data_profile_presentation')['profile_id']
        return self.base.data_profiles.summary(self.sid, identifier)

    def compare(self, count):
        report = self.profile()
        comparison = report['preprocessing_comparison']
        assert comparison['available'] and comparison['output_feature_count'] == count
        assert 'SNV' in comparison['pipeline_label'] and set(comparison['metrics']) == DISTANCES
        assert report['plots'] == list(data_profile.PLOTS)
        return report

    def train(self):
        assert self.base.confirmation(self.sid)[0] == 'experiment'
        assert self.base.tasks.latest(self.sid) is None
        confirm_current(self.app, self.sid)
        task = wait_task(self.base.tasks, self.sid, self.base.tasks.latest(self.sid))
        assert task['status'] == 'succeeded', task
        identifier = task['experiment_id']
        return identifier, self.base.service.archive.load_model(identifier)

    def predict(self, identifier, *, paths, **spec):
        dialogue = self.base.inference
        dialogue.prepare_files(self.sid, identifier, paths)
        revision = dialogue.read(self.sid)['revision']
        dialogue.update(self.sid, InferenceUpdate(expected_revision=revision, input=spec))
        review = dialogue.presented(self.sid, str(uuid4()))
        assert review['can_run'], review
        events = confirm_current(self.app, self.sid, 'inference')
        run = card(events, 'experiments.inference_run')['inference_run_id']
        inf = dialogue.service
        state = wait(inf, identifier, run)
        assert state['status'] == 'succeeded', state
        return inf.artifact(identifier, run, '0.csv' if spec['kind'] == 'csv' else '0.npz')

    def audit(self, root, X, *secrets, review=None):
        # Local review credentials belong only to native UI steps, never to model history.
        with connect_database(self.base.database) as db:
            rows = db.execute('SELECT * FROM agent_step WHERE session_id=?', (self.sid,)).fetchall()
        assert rows and self.model.requests
        outbound = json.dumps(self.model.requests, ensure_ascii=False)
        stored = json.dumps([tuple(row) for row in rows], ensure_ascii=False)
        for text in (outbound, stored):
            assert not re.search(r'[A-Za-z]:[\\/]|\\\\\\\\[^\\ ]+\\\\', text)
            for value in (str(root), root.as_posix(), 'png_base64', 'iVBORw0KGgo', *secrets):
                assert json.dumps(value, ensure_ascii=False)[1:-1] not in text
            compact = text.replace(' ', '')
            for row in X:
                assert ','.join(map(str, row)) not in compact
            for value in X[0, :3]:
                assert str(value) not in text
        for key in ('review_token', 'operation_ref', 'expected_sha256'):
            assert key not in outbound
            if review:
                assert review[key] not in outbound


def other_sessions(app, worker, caller):
    create = app.state.agent_sessions.create
    same = create(project_id=caller.project_id)['id']
    foreign = projects.Projects(worker.database).create('foreign')['id']
    return same, create(project_id=foreign)['id']


def test_mat73_grouped_cnn_study_resume_and_predict(csv_env, tmp_path, monkeypatch):
    app, worker, caller = csv_env
    sid = caller.session_id
    chat = Conversation(app, sid)
    base = chat.base
    path = tmp_path / 'private grouped spectra.mat'
    X, y = spectra(48)
    write_mat(path, 'mat_v73', X=X, y=y, groups=np.repeat(np.arange(8), 4)[:, None], axis=WAVES[None, :]/1000)
    events = chat.call(f'检查 "{path}"', 'input_inspect', source_ref='S1')
    assert card(events, 'experiments.input_inspect')['file_1_format'] == 'mat_v73'
    chat.call('按组切分这个文件', 'archive_split', source_ref='S1', spectra_key='X', labels_key='y',
              wavelengths_key='axis', wavelength_unit='um', groups_key='groups',
              test_fraction=.25, split_mode='random', seed=123)
    cfg = chat.config()
    np.testing.assert_allclose(cfg.wavelengths_nm, WAVES)
    train, test = Path(cfg.train.paths[0]), Path(cfg.test.paths[0])
    with np.load(train) as a, np.load(test) as b:
        assert set(a['groups']).isdisjoint(b['groups']) and len(b['y']) == 8
    with no_test_reads(monkeypatch, test):
        assert chat.profile()['preprocessing_comparison'] is None
    prep = [dict(op='band_aggregate', mode='count', target_bands=4), dict(op='snv')]
    chat.update(preprocessing=prep, model=CPU)
    with no_test_reads(monkeypatch, test):
        report = chat.compare(4)
        options = dict(folds=2, profiles=['raw'], normalizations=['none'], center=False,
                       components_min=1, components_max=1, model_kinds=['plsda', 'cnn1d'],
                       cnn_epochs=[2], cnn_learning_rates=[.002], include_current_preprocessing=True)
        initial = card(chat.call('比较 PLS-DA 和一维卷积', 'study_prepare', **options), 'experiments.study_preview')
    # Leaving Study reopens the formal train/test review, which must verify both inputs.
    cancelled = journaled(app, sid, {'ui_action': dict(kind='study_cancel',
                          study_preview_id=initial['study_preview_id'])}, Model())
    assert card(cancelled, 'experiments.study_preview_cancelled') == {}
    assert card(cancelled, 'experiments.draft_presentation')['draft_ready']
    with no_test_reads(monkeypatch, test):
        preview = card(chat.call('再准备一份', 'study_prepare', **options), 'experiments.study_preview')
        run = card(confirm_current(app, sid, 'study'), 'experiments.study')['study_id']
        assert run == preview['study_preview_id']
        state = until(base.study, sid, run)
        assert state['status'] == 'succeeded', state
        saved = base.study.result(sid, run)
        result = chat.call('展示刚才的成绩', 'study_result', limit=4)
        assert card(result, 'experiments.study_result')['best'] == saved['best']
    rows = saved['candidates']
    assert {r['model_kind'] for r in rows if not r.get('error')} == {'cnn1d', 'plsda'}
    chosen = next(r for r in rows if r['model_kind'] == 'cnn1d' and r['preprocessing']
                  and r['preprocessing'][0]['op'] == 'band_aggregate')
    chat.call('把卷积候选装入训练方案', 'study_adopt', study_id=run, candidate_id=chosen['id'])
    assert base._read(sid)['document']['model'] == chosen['model_params']
    identifier, model = chat.train()
    folder = base.service.folder(identifier)
    files = [folder / name for name in ('result.json', 'model.joblib', 'config.json')]
    before = [sha256(f.read_bytes()).digest() for f in files]
    resumed = chat.call('返回修改训练设置', 'draft_resume')
    record = base._read(sid)
    assert record['active'] and record['base_experiment_id'] == identifier
    assert record['run_status'] == 'succeeded' and not base.confirmation(sid)
    assert not card(resumed, 'experiments.draft_presentation')['draft_ready']
    chat.update(additional_metrics=['balanced_accuracy'])
    assert base._read(sid)['run_status'] == 'idle'
    fresh = tmp_path / 'private unknown.mat'
    new_X, _ = spectra(69)
    write_mat(fresh, 'mat_v73', X=new_X, wavelengths_nm=WAVES[None, :])
    prepare_inference(base.inference, sid, identifier, fresh)
    cancelled = journaled(app, sid, {'ui_action': dict(kind='inference_cancel',
                          revision=base.inference.read(sid)['revision'])}, Model())
    assert card(cancelled, 'experiments.inference_draft_cancelled') == {}
    output = chat.predict(identifier, kind='npz', paths=[str(fresh)], spectra_key='X',
                          wavelengths_key='wavelengths_nm', input_stage='spectra', neighborhood=1,
                          evaluation_unit='spectrum')
    with np.load(output) as data:
        np.testing.assert_array_equal(data['prediction'], model.predict(new_X, WAVES))
    explanation = chat.call('解读关键波段', 'explain_result', topic='coefficients', experiment_id=identifier)
    assert any(NO_LINEAR_WEIGHTS in str(row) for _, row in explanation)
    assert before == [sha256(f.read_bytes()).digest() for f in files]
    chat.audit(tmp_path, np.vstack([X, new_X]), path.name, fresh.name)

    digest = sha256(train.with_name('manifest.json').read_bytes()).hexdigest()
    archive_split.verify_snapshot(train, None, digest, worker.database)
    other, foreign = other_sessions(app, worker, caller)
    with projects.bind(projects.session_project(worker.database, foreign)), pytest.raises(DataError) as caught:
        archive_split.verify_snapshot(train, None, digest, worker.database)
    assert caught.value.code == 'ARCHIVE_SNAPSHOT_CHANGED'
    with TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token}) as client:
        for owner in (sid, other, foreign):
            url = f"{URL}/sessions/{owner}/data-profiles/{report['profile_id']}"
            for suffix in ['', *('/plots/' + name for name in data_profile.PLOTS)]:
                status = client.get(url + suffix).status_code
                assert status == 200 if owner == sid else status in (403, 404)


def test_legacy_training_only_never_hashes_a_held_out_image(csv_env, tmp_path, monkeypatch):
    app, _, _ = csv_env
    sid, base, _ = imported(app, tmp_path, count=4)
    workspace_training.split(base, sid, [4])
    record = base._read(sid)
    doc = record['document']
    member = doc['test']['members'][0]
    held = [Path(record['sources'][member[k + '_ref']]) for k in ('header', 'data', 'roi')]
    # The original numbered workspace list stored the mask digest only.
    keys = ('number', 'cube_id', 'name', 'counts', 'roi_ref', 'roi_sha256')
    doc['workspace_selection'] = [{k: row[k] for k in keys} for row in doc['workspace_selection']]
    for key in ('workspace_audit', 'mapping_version', 'mapping_receipt', 'isolation_goal', 'development_only'):
        doc.pop(key, None)
    with connect_database(base.database) as db:
        db.execute('UPDATE experiment_dialogue SET document_json=? WHERE session_id=?', (json.dumps(doc), sid))
    with no_test_reads(monkeypatch, *held):
        with pytest.raises(DataError, match='留出图片') as profile:
            base.data_profiles.run(sid, 'active_draft')
        with pytest.raises(DataError, match='留出图片') as study:
            base.study.prepare_structured(sid, str(uuid4()), dict(folds=2))
        assert profile.value.code == study.value.code == 'INVALID_SPLIT'
    assert base._read(sid) == record and not base.study.draft_summary(sid)
    assert not base.view(sid)['can_study']
    # Explicit full split review may check all file identities and persist the missing hashes.
    workspace_training.split(base, sid, [4])
    refreshed = base._read(sid)
    assert all(r['source_hash'] for r in refreshed['document']['workspace_selection'])
    with no_test_reads(monkeypatch, *held):
        cfg = base._config(refreshed, training_only=True)
        assert len(cfg.train.members) == 3 and not cfg.workspace_evidence['audit']['eligible']


def test_envi_disjoint_footprints_width_aggregation_and_image_prediction(csv_env, tmp_path, monkeypatch):
    from spectral.io import envi

    app, _, _ = csv_env
    sid, base, _ = imported(app, tmp_path, count=4, prepare_training=False)
    chat = Conversation(app, sid)
    assert chat.profile('workspace_annotations')['source_kind'] == 'workspace_annotations'
    chat.call('用已导入的标注建立训练方案', 'workspace_training_prepare', expected_count=4)
    workspace_training.split(base, sid, [4])
    cfg = chat.update(train=dict(kind='roi_images', neighborhood=3), preprocessing=[
        dict(op='band_aggregate', mode='width_nm', width_nm=20.), dict(op='snv')])
    assert cfg.train.non_overlapping and cfg.train.neighborhood == cfg.test.neighborhood == 3
    for side in (cfg.train, cfg.test):
        samples = load_input(side, cfg.wavelengths_nm, cfg.classes)
        used = set()
        for center in samples.origins:
            pixels = {(center['source'], center['row'] + i, center['col'] + j)
                      for i in (-1, 0, 1) for j in (-1, 0, 1)}
            assert used.isdisjoint(pixels)
            used.update(pixels)
        assert len(used) == 9 * len(samples.X) > 9
    held = cfg.test.members[0]
    with no_test_reads(monkeypatch, Path(held.header_path), Path(held.data_path), Path(held.roi_path),
                       allow_identity=True):
        chat.compare(3)
    identifier, model = chat.train()
    cube = np.random.default_rng(35).uniform(.1, .8, (10, 12, 6)).astype(np.float32)
    path = tmp_path / 'unseen.hdr'
    envi.save_image(str(path), cube, ext='.dat', metadata={
        'wavelength': cfg.wavelengths_nm, 'wavelength units': 'nm'})
    output = chat.predict(identifier, kind='envi', paths=[str(path)], wavelength_unit='nm',
                          mapping_window_nm=5., nearest_tolerance_nm=5., quality=cfg.train.quality.model_dump(),
                          foreground=dict(mode='none'))
    reference = np.array([cube[i:i+3, j:j+3].mean(axis=(0, 1), dtype=np.float64)
                          for i in range(8) for j in range(10)])
    with np.load(output) as data:
        valid = data['valid_mask']
        assert valid[1:-1, 1:-1].all() and valid.sum() == 80
        np.testing.assert_array_equal(data['prediction_map'][valid], model.predict(reference, cfg.wavelengths_nm))
    chat.audit(tmp_path, reference)
    # The training-only check still rejects a replaced holdout before any formal evaluation.
    Path(held.header_path).write_bytes(b'changed')
    with pytest.raises(DraftIssue, match='来源、标注版本或区域副本已变化'):
        base._config(base._read(sid), training_only=True)


@pytest.mark.skipif(not EGGS.is_file(), reason='External egg reference table is not installed')
def test_real_egg_csv_read_only_full_chain(csv_env, tmp_path, monkeypatch):
    def identity():
        return EGGS.stat().st_size, sha256(EGGS.read_bytes()).digest()

    started = time.monotonic()
    before = identity()
    try:
        _egg_table_chain(csv_env, tmp_path, monkeypatch)
    finally:
        assert identity() == before
    assert time.monotonic() - started < 180


def _egg_table_chain(csv_env, tmp_path, monkeypatch):
    app, worker, caller = csv_env
    sid = caller.session_id
    chat = Conversation(app, sid)
    probe = probe_csv_file(EGGS)
    assert (probe['row_count'], probe['column_count']) == (1228, 308)
    assert probe['columns'][0] == 'Sample ID' and probe['columns'][4] == 'Fertility status'
    chat.model.replies = [
        tool(PROBE, dict(source_ref='S1')),
        tool(DRAFT, dict(source_ref='S1', wavelength_unit='nm', values_stage='raw_dn',
                         sample_col_ref='C1', target_col_ref='C5', ordinary_without_complete_batches=True,
                         next_intent='training')),
        say('已阅读摘要。'),
    ]
    app.state.agent_llm_factory = lambda _: chat.model
    with TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token}) as client:
        events = post(client, caller, content=f'导入 "{EGGS}"，第五列为分类目标，第一列为样品编号')
        review = step(events, CARD)
        assert review['ready'] and review['feature_count'] == 300
        url = f'{URL}/spectral-tables/probe-preview'
        other, foreign = other_sessions(app, worker, caller)
        for owner, error in ((sid, None), (other, 'EXPERIMENT_SOURCE_INVALID'), (foreign, 'TASK_SCOPE_MISMATCH')):
            response = client.post(url, json=dict(session_id=owner, source_ref='S1'))
            if owner == sid:
                assert response.status_code == 200 and len(response.json()['preview']) == 5
            else:
                assert response.status_code >= 400 and 'preview' not in response.json()
                assert response.status_code in (403, 404) or error in response.text
        result = step(post(client, caller, ui_action=action(review)), CARD)
        assert result['stage'] == 'imported'
        post(client, caller, content='说明刚才的导入结果')
    table = result['table_id']
    data = worker.store.read(table)
    X = np.asarray(data.table.X)
    assert X.shape == (1228, 300)
    report = chat.profile('project_csv', table_id=table)
    assert (report['total_count'], report['feature_count']) == X.shape
    assert report['equidistant'] is False and not report['sg_ready']
    assert set(report['distances']) == DISTANCES and report['plots'] == list(data_profile.PLOTS[:2])
    for name in report['plots']:
        assert chat.base.data_profiles.file(sid, report['profile_id'], name).startswith(b'\x89PNG')
    csv_training.prepare_from_csv(chat.base, worker.paths, sid, table)
    selection = chat.base._read(sid)['document']['csv_selection']
    assert selection['group_kind'] == 'confirmed_sample' and len(selection['groups']) == 1228
    tail = {'known:' + value for value in data.metadata.rows.sample_ids[-246:]}
    numbers = [r['number'] for r in selection['groups'] if r['id'] in tail]
    assert len(numbers) == 246
    csv_training.split_csv(chat.base, worker.paths, sid, test_numbers=numbers)
    cfg = chat.update(preprocessing=[dict(op='band_aggregate', mode='count', target_bands=30), dict(op='snv')])
    test = Path(cfg.test.paths[0])
    with no_test_reads(monkeypatch, test):
        assert chat.compare(30)['total_count'] == 982
    identifier, model = chat.train()
    new_X = X[-246:]
    with np.load(test) as partition:
        np.testing.assert_allclose(partition[cfg.test.spectra_key], new_X)
    path = tmp_path / 'unlabelled.csv'
    columns = [f'b{i}' for i in range(300)]
    np.savetxt(path, new_X, header=','.join(columns), delimiter=',', comments='')
    output = chat.predict(identifier, kind='csv', paths=[str(path)], spectral_columns=columns,
                          wavelengths_nm=cfg.wavelengths_nm)
    with output.open(encoding='utf-8-sig', newline='') as stream:
        actual = [int(row['class_id']) for row in csv.DictReader(stream)]
    np.testing.assert_array_equal(actual, model.predict(new_X, cfg.wavelengths_nm))
    chat.audit(tmp_path, X, str(EGGS), EGGS.name, review=review)
