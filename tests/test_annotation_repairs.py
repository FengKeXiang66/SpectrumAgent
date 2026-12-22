"""P0-A acceptance regressions. Only synthetic scenes and pytest workspaces."""
import json
import os

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.annotation import publication
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.annotation.projection_io import configure_project
from spectrumagent.app import create_app
from spectrumagent.data import DataError
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from spectrumagent.preprocess.current import CurrentWorkspace
from test_annotation_preparation import request, wait as waitprep
from test_annotation_publication import (
    auto, scene, workspace, checked, act, edit, files, ticket, start, wait, summary, Selection, submit,
)


def save(service, cube):
    assert submit(service, cube, ticket(service, cube))['results'][0]['saved']['export']['ok']


def regenerate(app, identity, cube):
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        result = client.post(f'/api/v1/datasets/{cube}/annotations/preparation/start',
                             json=request([cube], points_per_side=16).model_dump(mode='json'))
        row = waitprep(app.state.annotation_preparation, cube, result.json()['job_ref'])['items'][0]
        assert row['action'] == 'generated'


@pytest.mark.parametrize('dirty', [True, False])
def test_discard_after_restart(auto, workspace, dirty):
    s, app, identity, cube, label, _ = auto
    checked(s, cube, label)
    save(s, cube)
    if dirty:
        edit(s, cube, label)
    previous = s.read(cube)
    before = files(s)
    draft = s.sessions.drafts.get(cube)['document']
    pixels = s.sessions._state(cube).label_map.copy()
    regenerate(app, identity, cube)
    app = create_app(workspace, EngineIdentity())
    s = app.state.automatic_annotation
    act(s, cube, 'discard')
    assert s.sessions.drafts.get(cube)['document'] == draft
    np.testing.assert_array_equal(s.sessions._state(cube).label_map, pixels)
    restored = s.read(cube)
    assert restored['job_ref'] == previous['job_ref']
    assert restored['candidates'] == previous['candidates']
    assert files(s) == before
    with connect_database(workspace.database) as db:
        assert (cube in confirmed_cube_ids(db)) == (not dirty)
    if dirty:
        with pytest.raises(DataError) as error:
            CurrentWorkspace(s.sessions, app.state.preprocess_runner).process(cube, 'bad')
        assert error.value.code == 'ANNOTATION_REQUIRED'
        act(s, cube, 'checked')
        assert files(s) == before
        save(s, cube)
        assert files(s) != before
    else:
        assert restored['saved_revision'] == restored['current_revision']


def test_retry_discard_and_undo_boundary(auto, monkeypatch):
    s, app, identity, cube, label, _ = auto
    edit(s, cube, label)
    checked(s, cube, label)
    old = s.read(cube)
    draft = s.sessions.drafts.get(cube)
    with monkeypatch.context() as m:
        def fail(*args):
            raise OSError('test mask failure')
        m.setattr(s, '_masks', fail)
        assert wait(s, cube, start(s, cube, points_per_side=16))['status'] == 'failed'
    assert wait(s, cube, start(s, cube, points_per_side=16))['status'] == 'ready'
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        response = client.post(f'/api/v1/datasets/{cube}/annotations/undo')
        assert response.status_code == 409 and '撤销' in response.text
    assert s.sessions.drafts.get(cube) == draft
    act(s, cube, 'discard')
    assert s.read(cube)['job_ref'] == old['job_ref']
    assert s.read(cube)['image_review']['revision'] == s.read(cube)['current_revision']
    s.sessions.undo(cube)
    assert not s.read(cube).get('image_review')
    s.sessions.undo(cube)
    assert s.read(cube)['candidates'][1]['status'] == 'pending'
    assert not files(s)


def test_mixed_undo_order_and_limit(auto, workspace, monkeypatch):
    s, _, _, cube, label, _ = auto
    job = wait(s, cube, start(s, cube))
    act(s, cube, 'adopt', candidates=[c['candidate_ref'] for c in job['candidates']])
    edit(s, cube, label)
    act(s, cube, 'checked')
    edit(s, cube, label)
    s = create_app(workspace, EngineIdentity()).state.automatic_annotation
    for n, reviewed in [(3, True), (3, False), (2, False), (0, False)]:
        s.sessions.undo(cube)
        assert len(s.sessions.drafts.get(cube)['document']['regions']) == n
        assert bool(s.read(cube).get('image_review')) == reviewed
        assert all(c['status'] == ('accepted' if n else 'pending') for c in s.read(cube)['candidates'])
    for _ in range(31):
        edit(s, cube, label)
    for _ in range(30):
        s.sessions.undo(cube)
    with pytest.raises(DataError):
        s.sessions.undo(cube)
    assert len(s.sessions.drafts.get(cube)['document']['regions']) == 1
    assert not files(s)


def test_review_class_and_manual_patch(auto):
    s, app, identity, cube, label, _ = auto
    pe = LabelStore(s.paths.database).add(SimpleLabelRequest(
        project_id=label['project_id'], name='PE', color_hex='#2266aa'))
    checked(s, cube, label)
    old = ticket(s, cube)
    draft = s.sessions.drafts.get(cube)
    def patch(client, draft):
        region = draft['document']['regions'][-1]['region_id']
        return client.post(f'/api/v1/annotations/{cube}/draft/regions/{region}',
                           json=dict(revision=draft['revision'], class_code=pe['code']))
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        rejected = patch(client, draft)
        assert rejected.is_client_error
        assert s.sessions.drafts.get(cube) == draft
        s.sessions.reclassify(cube,draft['revision'],pe['id'],label['id'])
        assert 'error' in submit(s, cube, old)['results'][0]
        assert not files(s)
        s.sessions.undo(cube)
        assert s.read(cube)['candidates'][0]['reviewed_label_id'] == label['id']
        s.sessions.reclassify(cube,s.sessions._state(cube).revision,pe['id'],label['id'])
        act(s, cube, 'checked')
        assert summary(s, cube, Selection(cube_ids=[cube]))['items'][0]['classes'] == {'PE': 1}
        save(s, cube)
        saved = files(s)
        doc = json.loads(next(data for p, (_, data) in saved.items() if p.name == 'annotation.json'))
        region = doc['regions'][0]
        assert doc['classes'][region['class_index']]['code'] == pe['code']
        assert region['provenance']['reviewed_label_id'] == s.read(cube)['candidates'][0]['reviewed_label_id'] == pe['id']
        with pytest.raises(DataError):
            edit(s, cube, label)
        edit(s, cube, pe)
        assert patch(client, s.sessions.drafts.get(cube)).is_client_error
        s.sessions.undo(cube)
        with pytest.raises(DataError):
            s.sessions.undo(cube)
        assert files(s) == saved


def test_inconsistent_region_cannot_be_confirmed(auto):
    s, _, _, cube, label, _ = auto
    LabelStore(s.paths.database).add(SimpleLabelRequest(project_id=label['project_id'], name='PE', color_hex='#2266aa'))
    checked(s, cube, label)
    old = ticket(s, cube)
    draft = s.sessions.drafts.get(cube)
    draft['document']['regions'][0]['class_index'] ^= 1
    with pytest.raises(DataError):
        s.sessions.drafts.replace(cube, draft['document'], draft['revision'])
    assert s.sessions.drafts.get(cube)['document'] != draft['document']
    edit(s,cube,label)
    assert not summary(s, cube, Selection(cube_ids=[cube]))['operation']
    assert 'error' in submit(s, cube, old)['results'][0]
    assert not files(s)


@pytest.mark.parametrize('name', ['scene.json', 'label_map.npz', '.obsolete.json', 'config'])
def test_equal_size_rewrite(auto, name):
    s, _, _, cube, label, _ = auto
    checked(s, cube, label)
    if name == '.obsolete.json':
        configure_project(s.paths, label['project_id'], filenames={cube: name})
    save(s, cube)
    edit(s, cube, label)
    act(s, cube, 'checked')
    if name == 'config':
        path = configure_project(s.paths, label['project_id'], filenames={cube: 'aa.json'})
    else:
        if name == '.obsolete.json':
            # Revert the naming rule. The previous projection would be retired.
            configure_project(s.paths, label['project_id'])
        path = next(p for p in files(s) if p.name == name)
    op = ticket(s, cube)
    stat = path.stat()
    data = bytearray(path.read_bytes())
    i = data.index(b'aa.json') if name == 'config' else next((i for i, b in enumerate(data) if 97 <= b <= 122), 0)
    data[i] = ord('x') if data[i] != ord('x') else ord('y')
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    before = files(s)
    result = submit(s, cube, op)
    assert '核对' in result['results'][0]['error']
    assert submit(s, cube, op) == result
    assert files(s) == before and path.read_bytes() == data
    assert path.stat().st_mtime_ns == stat.st_mtime_ns and path.stat().st_ino == stat.st_ino
    with connect_database(s.paths.database) as db:
        assert cube not in confirmed_cube_ids(db)


@pytest.mark.parametrize('overwrite', [False, True])
@pytest.mark.parametrize('failure', ['stage', 'validate', 'after_publish'])
def test_foreign_file_survives_failure(auto, workspace, monkeypatch, overwrite, failure):
    s, _, _, cube, label, _ = auto
    checked(s, cube, label)
    if overwrite:
        save(s, cube)
        edit(s, cube, label)
        act(s, cube, 'checked')
    before = files(s)
    op = ticket(s, cube)
    path = s.paths.exports / cube / 'scene.json'
    data = b'{"external":true}'
    method = 'publish' if failure == 'after_publish' else 'stage'
    original = getattr(publication.Publication, method)
    modified = []
    def interfere(self, *args):
        original(self, *args)
        path.write_bytes(data)
        modified.append(path.stat().st_mtime_ns)
        if failure != 'validate':
            raise OSError('injected interruption')
    monkeypatch.setattr(publication.Publication, method, interfere)
    result = submit(s, cube, op)
    assert 'error' in result['results'][0] and modified
    create_app(workspace, EngineIdentity())
    publication.recover(s.sessions, cube)
    assert submit(s, cube, op) == result
    if overwrite and failure == 'after_publish':
        assert files(s) == before
        assert '冲突' in result['results'][0]['error']
        path = next(p for p in path.parent.iterdir() if p.is_file() and p.read_bytes() == data)
    else:
        assert {p:v for p,v in files(s).items() if p != path} == {p:v for p,v in before.items() if p != path}
    assert path.read_bytes() == data and path.stat().st_mtime_ns == modified[0]
    with connect_database(workspace.database) as db:
        assert cube not in confirmed_cube_ids(db)
        assert db.execute('SELECT COUNT(*) FROM annotation_version').fetchone()[0] == int(overwrite)
        assert not db.execute('SELECT * FROM annotation_publication').fetchall()


@pytest.mark.parametrize('overwrite', [False, True])
@pytest.mark.parametrize('phase', ['staged', 'interrupted', 'committed'])
def test_restart_publication_phases(auto, workspace, monkeypatch, overwrite, phase):
    """Lose the running process, including its exception handler, then restart twice."""
    from spectrumagent.annotation import confirmation
    s, _, _, cube, label, _ = auto
    checked(s, cube, label)
    if overwrite:
        save(s, cube)
        edit(s, cube, label)
        act(s, cube, 'checked')
    before = files(s)
    op = ticket(s, cube)
    foreign = s.paths.exports / cube / 'scene.json'

    class PowerLoss(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise PowerLoss()

    with monkeypatch.context() as m:
        if phase == 'committed':
            m.setattr(publication.Publication, 'cleanup', interrupt)
        else:
            recover = publication.recover
            def skip_rollback(sessions, cube):
                with connect_database(workspace.database) as db:
                    if db.execute('SELECT 1 FROM annotation_publication').fetchone():
                        raise PowerLoss()
                recover(sessions, cube)
            m.setattr(publication, 'recover', skip_rollback)
            if phase == 'staged':
                def before_publish(plan, db):
                    foreign.write_bytes(b'{"third_party":1}')
                    raise PowerLoss()
                m.setattr(publication.Publication, 'publish', before_publish)
            else:
                m.setattr(confirmation, 'finish', interrupt)
        with pytest.raises(PowerLoss):
            submit(s, cube, op)
    # A committed overwrite interrupted before cleanup still contains a
    # private backup directory. Compare the seven *published* paths only.
    current = {p: value for p, value in files(s).items() if not p.parent.name.endswith('.backup.tmp')}
    if phase == 'committed':
        assert len(current) == 7 and current != before
    with connect_database(workspace.database) as db:
        assert db.execute('SELECT committed FROM annotation_publication').fetchone() == (int(phase == 'committed'),)
    for _ in range(2):
        restarted = create_app(workspace, EngineIdentity()).state.automatic_annotation
        receipt = submit(restarted, cube, op)['results'][0]
        if phase == 'committed':
            assert receipt['saved']['export']['ok'] and files(s) == current
        else:
            assert 'error' in receipt
            if phase == 'staged':
                assert files(s) == before | {foreign: current[foreign]}
            else:
                assert files(s) == before
        with connect_database(workspace.database) as db:
            assert (cube in confirmed_cube_ids(db)) == (phase == 'committed')
            assert not db.execute('SELECT * FROM annotation_publication').fetchall()
            assert db.execute('SELECT COUNT(*) FROM annotation_version').fetchone()[0] == int(overwrite or phase == 'committed')


def test_first_discard_keeps_manual_undo(auto):
    s, _, _, cube, label, _ = auto
    edit(s, cube, label)
    original = s.sessions.drafts.get(cube)['document']
    checked(s, cube, label)
    edit(s, cube, label)
    act(s, cube, 'discard')
    assert s.sessions.drafts.get(cube)['document'] == original
    s.sessions.undo(cube)
    assert not s.sessions.drafts.get(cube)['document']['regions']
    assert not files(s)


def test_foreign_creation_between_check_and_move(auto, monkeypatch):
    s, _, _, cube, label, _ = auto
    checked(s, cube, label)
    op = ticket(s, cube)
    path = s.paths.exports / cube / 'scene.json'
    move = publication.storage.replace

    def race(source, target, **kwargs):
        if target == path:
            path.write_bytes(b'{"other":1}')
        move(source, target, **kwargs)

    monkeypatch.setattr(publication.storage, 'replace', race)
    assert 'error' in submit(s, cube, op)['results'][0]
    assert list(files(s)) == [path] and path.read_bytes() == b'{"other":1}'
    with connect_database(s.paths.database) as db:
        assert not db.execute('SELECT * FROM annotation_version').fetchall()
        assert cube not in confirmed_cube_ids(db)
