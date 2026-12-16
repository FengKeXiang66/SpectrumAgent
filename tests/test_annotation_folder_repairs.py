"""Cross-image saves, visible foreground and shared folder link lifetimes."""
from pathlib import Path
import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from spectrumagent.annotation import folders
from spectrumagent.annotation.confirmation import digest
from spectrumagent.annotation.labels import CustomRequest, FolderUndo, LabelStore
from spectrumagent.annotation.raster import rasterize
from spectrumagent.data import DataError
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from test_annotation_auto import masks
from test_annotation_folders import (
    accept, act, add, auto, case, files, model, plan, prefill, prepare, reopen,
    scene, submit, swap, ticket, workspace,
)


def patch(x=1):
    mask = np.zeros((12, 18), bool)
    mask[9:11, x:x+3] = True
    return mask


def undo(store, args, batch):
    return folders.undo(store, FolderUndo(project_id=args['project_id'], batch_id=batch['batch_id']))


@pytest.mark.parametrize('mode', ['manual', 'review', 'overwrite', 'undo'])
def test_publish_original_document_after_other_image_gains_label(case, auto, workspace, monkeypatch, mode):
    store, args, cube = case
    s, app, _, _, pp, data = auto
    other = add(s, Path(args['root']), '新类别/002.hdr', data)
    s.sessions.edit(cube, patch(), action='confirm', label_id=pp['id'])
    if mode == 'overwrite':
        assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    if mode != 'manual':
        prepare(app, cube)
        act(s, cube, 'accept', 0, label_id=pp['id'])
        act(s, cube, 'reject', 1)
        act(s, cube, 'checked')
    before = s.sessions.drafts.get(cube)
    job = s._load(cube)
    original = files(s)
    stale = ticket(s, cube)
    batch = store.apply_tree(plan(store, args, cube_ids=[other], depth=1)[1])
    assert batch['created_labels'] == 1
    if mode == 'undo':
        assert undo(store, args, batch)['removed'] == 1
    s, app = reopen(workspace)
    assert 'error' in submit(s, cube, stale)['results'][0]
    fresh = ticket(s, cube)
    assert s.sessions.drafts.get(cube) == before and s._load(cube) == job
    assert files(s) == original
    receipt = submit(s, cube, fresh)
    assert 'saved' in receipt['results'][0]
    saved = files(s)
    assert len(saved) == 7 and s.sessions.drafts.get(cube) == before
    assert submit(s, cube, fresh) == receipt and files(s) == saved
    snapshot = next(p.parent for p in saved if p.name == 'annotation.json')
    doc = before['document']
    assert json.loads((snapshot/'annotation.json').read_text('utf8')) == doc
    assert json.loads((snapshot/'label_index.json').read_text('utf8')) == {'0': pp['id']}
    with np.load(snapshot/'label_map.npz') as pixels:
        np.testing.assert_array_equal(pixels['label_map'], rasterize(doc, (12, 18)))
    with connect_database(store.database) as db:
        assert db.execute('SELECT draft_revision, document_sha256 FROM annotation_confirmation_state '
                          'WHERE cube_id=?', (cube,)).fetchone() == (before['revision'], digest(doc))
        assert cube in confirmed_cube_ids(db) and other not in confirmed_cube_ids(db)
    monkeypatch.setattr(s, '_masks', lambda *a: masks())
    prepare(app, cube, resegment=True)
    s, _ = reopen(workspace)
    act(s, cube, 'discard')
    assert files(s) == saved and s.sessions.drafts.get(cube)['document'] == doc
    with connect_database(store.database) as db:
        assert cube in confirmed_cube_ids(db)


def test_batch_receipts_span_palette_change(case, auto):
    store, args, cube = case
    s, app, identity, second, pp, data = auto
    other = add(s, Path(args['root']), '材料乙/001.hdr', data)
    s.sessions.edit(cube, patch(), action='confirm', label_id=pp['id'])
    store.apply_tree(plan(store, args, cube_ids=[other], depth=1)[1])
    s.sessions.edit(second, patch(), action='confirm', label_id=pp['id'])
    path = f'/api/v1/datasets/{cube}/annotations/auto/'
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as api:
        result = api.post(path+'summary', json={'cube_ids': [cube, second]}).json()
        assert result['operation'] and not files(s)
        body = dict(operation=result['operation'], revisions={r['cube_id']: r['revision'] for r in result['items']})
        response = api.post(path+'submit', json=body).json()
        assert {r['cube_id'] for r in response['results'] if 'saved' in r} == {cube, second}
        assert len(files(s)) == 14


@pytest.mark.parametrize('change', ['erase', 'uncertain', 'cover', 'background', 'reclassify', 'confirmed'])
def test_directory_promise_checks_visible_materials(case, auto, workspace, monkeypatch, change):
    store, args, cube = case
    s, app, _, _, pp, _ = auto
    opts, _ = model(s, pp, monkeypatch)
    pe = opts['class_mapping']['2']
    bg = store.add(CustomRequest(project_id=pp['project_id'], name='背景', code='BG', tree_path='材料',
                                 color_hex='#334455', is_background=True))['id']
    s.sessions.edit(cube, patch(), action='confirm', label_id=pp['id'])
    if change == 'confirmed':
        s.sessions.edit(cube, patch(12), action='confirm', label_id=pe)
        assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    old = files(s)
    prepare(app, cube, **swap(opts))
    store.apply_tree(prefill(store, args))
    info = s.read(cube)['candidates'][0]['folder']
    if change == 'confirmed':
        s, _ = reopen(workspace)
        assert 'token' not in s.read(cube)['candidates'][0]['folder'] and files(s) == old
        return
    assert info['token']
    if change == 'reclassify':
        act(s, cube, 'accept', 1, label_id=pp['id'])
        act(s, cube, 'accept', 1, label_id=pe)
    else:
        s.sessions.edit(cube, patch(12), action='confirm', label_id=pe)
    s, _ = reopen(workspace)
    s.sessions.working(auto[3])
    current = s.read(cube)['candidates'][0]
    assert current['folder']['conflict'] and 'token' not in current['folder']
    assert not current['batch_allowed'] and current['recommendation']['label_id'] == pp['id']
    before = s.sessions.drafts.get(cube)
    with pytest.raises(DataError):
        accept(s, cube, info)
    with pytest.raises(DataError):
        act(s, cube, 'adopt', candidates=[current['candidate_ref']])
    assert s.sessions.drafts.get(cube) == before
    if change == 'reclassify':
        s.sessions.undo(cube)
    elif change in ('background', 'cover'):
        s.sessions.edit(cube, patch(12), action='confirm', label_id=bg if change == 'background' else pp['id'])
    else:
        s.sessions.edit(cube, patch(12), action=change)
    assert s.read(cube)['candidates'][0]['folder']['token']
    assert not files(s)


@pytest.mark.parametrize('order', ['012', '021', '102', '120', '201', '210'])
def test_last_dependent_releases_only_its_own_links(case, auto, workspace, order):
    store, args, cube = case
    s, app, _, _, pp, data = auto
    other = add(s, Path(args['root']), '训练集/批次A/PP/002.hdr', data)
    prepare(app, cube)
    scopes = [[cube, other], [cube], [cube, other]]
    batches = [store.apply_tree(prefill(store, dict(args, cube_ids=ids))) for ids in scopes]
    proposal = s.read(cube)['candidates'][0]['folder']
    remaining = set(range(3))
    for i in map(int, order):
        before = set(s.sessions.sample_labels())
        remaining.remove(i)
        expected = {item for j in remaining for item in scopes[j]}
        receipt = undo(store, args, batches[i])
        assert receipt['removed'] == len(before - expected)
        assert receipt == undo(store, args, batches[i])
        assert set(s.sessions.sample_labels()) == expected
        if 2 not in remaining:
            assert 'folder' not in s.read(cube)['candidates'][0]
            with pytest.raises(DataError):
                accept(s, cube, proposal)
        if len(remaining) == 1:
            s, _ = reopen(workspace)
            store = LabelStore(s.paths.database)
    assert not files(s) and not s.sessions.sample_labels()


@pytest.mark.parametrize('external', ['replace', 'update', 'manual'])
def test_deferred_removal_never_claims_manual_or_replaced_rows(case, auto, external):
    store, args, cube = case
    s, _, _, _, pp, _ = auto
    if external == 'manual':
        s.sessions.assign_samples(pp['project_id'], [cube], pp['id'], 'manual')
    first = store.apply_tree(plan(store, args)[1])
    last = store.apply_tree(prefill(store, args))
    assert not undo(store, args, first)['removed']
    with connect_database(store.database) as db:
        if external == 'replace':
            row = db.execute('SELECT * FROM sample_label WHERE cube_id=?', (cube,)).fetchone()
            db.execute('INSERT OR REPLACE INTO sample_label VALUES (?,?,?,?,?)', row)
        if external == 'update':
            db.execute("UPDATE sample_label SET source='manual' WHERE cube_id=?", (cube,))
    assert not undo(store, args, last)['removed']
    assert s.sessions.sample_labels()[cube][0]['id'] == pp['id']


@pytest.mark.parametrize('fault', ['after_publish', 'changed_source', 'changed_pixels'])
def test_palette_projection_does_not_bypass_second_validation_or_rollback(case, auto, monkeypatch, fault):
    from spectrumagent.annotation.publication import Publication
    store, args, cube = case
    s, _, _, _, pp, data = auto
    s.sessions.edit(cube, patch(), action='confirm', label_id=pp['id'])
    assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    original = files(s)
    s.sessions.edit(cube, patch(12), action='confirm', label_id=pp['id'])
    other = add(s, Path(args['root']), '新材料/001.hdr', data)
    store.apply_tree(plan(store, args, cube_ids=[other], depth=1)[1])
    before = s.sessions.drafts.get(cube)
    op = ticket(s, cube)
    stage, publish = Publication.stage, Publication.publish
    reached = []

    def inject(plan, *args):
        if fault == 'after_publish':
            publish(plan, *args)
            reached.append(fault)
            raise OSError('simulated failure after replacing files')
        stage(plan, *args)
        with connect_database(store.database) as db:
            doc = json.loads(json.dumps(before['document']))
            if fault == 'changed_source':
                doc['regions'][0]['source'] = 'library'
            else:
                doc['regions'][0]['geometry']['rows'][0][2] -= 1
            db.execute('UPDATE annotation_draft SET document_json=? WHERE cube_id=?', (json.dumps(doc), cube))
        reached.append(fault)

    monkeypatch.setattr(Publication, 'publish' if fault == 'after_publish' else 'stage', inject)
    receipt = submit(s, cube, op)
    assert reached == [fault] and 'error' in receipt['results'][0]
    assert files(s) == original and submit(s, cube, op) == receipt
    with connect_database(store.database) as db:
        assert not db.execute('SELECT 1 FROM annotation_publication').fetchall()
        assert cube not in confirmed_cube_ids(db)
    if fault == 'after_publish':
        assert s.sessions.drafts.get(cube) == before
    else:
        assert s.sessions.drafts.get(cube)['document'] != before['document']
