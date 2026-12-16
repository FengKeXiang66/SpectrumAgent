"""Cross-operation invariants for L2. Synthetic ENVI, fixed masks and a controllable archive."""
import base64
from io import BytesIO
import json

import numpy as np
from PIL import Image
import pytest

from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.annotation import contours
from spectrumagent.annotation.automatic import AutoPreview, AutoReview
from spectrumagent.annotation.confirmation import summary, Selection
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from test_annotation_evidence import auto, scene, workspace, prepare, model, act, files, ticket, submit, masks
from test_annotation_preparation import request, wait as waitprep


def swap(opts):
    mapping = opts['class_mapping']
    return dict(opts, class_mapping={'1': mapping['2'], '2': mapping['1']})


def reopen(workspace):
    app = create_app(workspace, EngineIdentity())
    s = app.state.automatic_annotation
    s.sam.weight_hash = 'b' * 64
    return s, app


@pytest.mark.parametrize('status', ['later', 'trim'])
@pytest.mark.parametrize('change', ['disable', 'swap', 'archive'])
def test_deferred_source(auto, monkeypatch, workspace, status, change):
    s, app, _, cube, label, _ = auto
    opts, fake = model(s, label, monkeypatch)
    pe = opts['class_mapping']['2']
    prepare(app, cube, **opts)
    act(s, cube, status, 0)
    act(s, cube, 'accept', 1, choice='recommendation', label_id=pe)
    original = s._load(cube)
    if change == 'archive':
        fake.decision_function = lambda x, w: np.tile([.95, .05], (len(x), 1))
        new = dict(opts, model_id='another')
    else:
        new = {} if change == 'disable' else swap(opts)
    assert prepare(app, cube, **new)['action'] == 'refreshed'
    s, _ = reopen(workspace)
    current = s._load(cube)
    first, accepted = current['candidates']
    assert accepted == original['candidates'][1]
    assert first['status'] == status and first['reviewed_at'] == original['candidates'][0]['reviewed_at']
    assert first['recommendation']['label_id'] == (None if not new else label['id'])
    if not new:
        assert 'ranking' not in first['recommendation'] and current['model'] is None
    before = s.sessions.drafts.get(cube)
    with pytest.raises(DataError):
        act(s, cube, 'accept', 0, choice='recommendation', label_id=pe)
    assert s.sessions.drafts.get(cube) == before
    act(s, cube, 'accept', 0, choice='manual', label_id=label['id'])
    assert not files(s)


@pytest.mark.parametrize('decision', ['reject', 'accept', 'split'])
def test_configuration_survives_undo(auto, workspace, monkeypatch, decision):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    pe = opts['class_mapping']['2']
    prepare(app, cube, **opts)
    for i in range(2):
        act(s, cube, decision, i, **(dict(choice='recommendation', label_id=pe) if decision == 'accept' else {}))
    before = s._load(cube)
    prepare(app, cube, **swap(opts))
    s, _ = reopen(workspace)
    assert s._load(cube)['candidates'] == before['candidates']
    assert s._load(cube)['request']['class_mapping'] == swap(opts)['class_mapping']
    s.sessions.undo(cube)
    candidate = s.read(cube)['candidates'][1]
    assert candidate['status'] == 'pending' and not candidate['batch_allowed']
    assert 'ranking' not in candidate['recommendation']
    with pytest.raises(DataError):
        act(s, cube, 'accept', 1, label_id=pe, choice='recommendation')
    with pytest.raises(DataError):
        act(s, cube, 'adopt', candidates=[candidate['candidate_ref']])
    assert not files(s)


def test_summary_and_saved_training_state(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    prepare(app, cube, **opts)
    act(s, cube, 'adopt', candidates=[c['candidate_ref'] for c in s.read(cube)['candidates']])
    act(s, cube, 'checked')
    old = ticket(s, cube)
    prepare(app, cube, **swap(opts))
    assert 'error' in submit(s, cube, old)['results'][0] and not files(s)
    fresh = ticket(s, cube)
    result = submit(s, cube, fresh)
    assert result['results'][0]['saved']
    before = files(s)
    prepare(app, cube)
    saved = s.read(cube)
    assert saved['saved_revision'] == saved['current_revision']
    assert submit(s, cube, fresh) == result and before == files(s)
    with connect_database(s.paths.database) as db:
        assert cube in confirmed_cube_ids(db)
    doc = json.loads(next(data for p, (_, data) in before.items() if p.name == 'annotation.json'))
    assert all(r['provenance']['class_mapping'] == opts['class_mapping'] for r in doc['regions'])


@pytest.mark.parametrize('action', ['confirm', 'uncertain'])
@pytest.mark.parametrize('width', [1, 4])
def test_undo_coverage_and_erase(auto, monkeypatch, workspace, action, width):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    prepare(app, cube, **opts)
    ref = s.read(cube)['candidates'][0]['candidate_ref']
    mask = np.zeros((12, 18), bool)
    mask[3:7, 4:4+width] = True
    s.sessions.edit(cube, mask, action=action, label_id=label['id'])
    prepare(app, cube, **swap(opts))
    assert sum(c['pixel_count'] for c in s.read(cube)['candidates']) == 32 - width*4
    s.sessions.edit(cube, mask, action='erase')
    assert sum(c['pixel_count'] for c in s.read(cube)['candidates']) == 32
    s, _ = reopen(workspace)
    s.sessions.undo(cube)
    assert sum(c['pixel_count'] for c in s.read(cube)['candidates']) == 32 - width*4
    s.sessions.undo(cube)
    job = s.read(cube)
    assert job['statistics']['covered'] == job['covered_count'] == 0
    first, second = job['candidates']
    assert first['candidate_ref'] == ref and first['pixel_count'] == 16 and not first['batch_allowed']
    assert second['recommendation']['label_id'] == label['id']
    act(s, cube, 'accept', 1, label_id=label['id'])
    with pytest.raises(DataError):
        act(s, cube, 'checked')
    assert not summary(s, cube, Selection(cube_ids=[cube]))['operation']
    assert not files(s)


@pytest.mark.parametrize(('axis', 'position', 'action'), [('x', 50, 'confirm'), ('y', 33, 'uncertain')])
def test_split_pixels_and_revision(auto, axis, position, action):
    s, app, _, cube, label, _ = auto
    prepare(app, cube)
    mask = np.zeros((12, 18), bool)
    mask[3:7, 4] = True
    if axis == 'y':
        mask[:] = False
        mask[3, 4:8] = True
    s.sessions.edit(cube, mask, action=action, label_id=label['id'])
    job = s.read(cube)
    args = dict(job_ref=job['job_ref'], candidate_ref=job['candidates'][0]['candidate_ref'],
                revision=job['current_revision'], axis=axis, position=position)
    for invoke in (lambda a: s.preview(cube, AutoPreview(**a)),
                   lambda a: s.review(cube, AutoReview(**a, action='split'))):
        with pytest.raises(DataError) as err:
            invoke(dict(args, position=1))
        assert err.value.code == 'AUTO_SPLIT_SMALL'
    preview = s.preview(cube, AutoPreview(**args))
    rgba = np.asarray(Image.open(BytesIO(base64.b64decode(preview['png_base64']))))
    guide = (rgba == [255, 72, 88, 255]).all(axis=2)
    before = s.sessions._state(cube).label_map.copy()
    act(s, cube, 'split', 0, axis=axis, position=position)
    left, right = [decode_rle(c['rows'], mask.shape) for c in s._load(cube)['candidates'][-2:]]
    expected = np.zeros_like(mask)
    expected[3:7, 4:8] = True
    assert np.array_equal(left | right, expected & ~mask) and not (left & right).any()
    coord = np.indices(mask.shape)[int(axis == 'x')]
    assert np.array_equal(guide, right & (coord == coord[right].min()))
    s.sessions.undo(cube)
    assert np.array_equal(s.sessions._state(cube).label_map, before)
    with pytest.raises(DataError):
        s.preview(cube, AutoPreview(**args))
    with pytest.raises(DataError):
        s.review(cube, AutoReview(**args, action='split'))
    assert not files(s)


@pytest.mark.parametrize('action', ['reject', 'split'])
def test_density_discard_and_retry(auto, monkeypatch, workspace, action):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    calls = []
    def generate(*args):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError('temporary')
        return masks()
    monkeypatch.setattr(s, '_masks', generate)
    prepare(app, cube, **opts)
    act(s, cube, action, 0)
    before = s._load(cube)
    service = app.state.annotation_preparation
    ref = service.start(cube, request([cube], points_per_side=16, **opts))['job_ref']
    assert waitprep(service, cube, ref)['failed_count'] == 1
    retry = service.retry(cube, ref)
    assert waitprep(service, cube, retry['job_ref'])['ready_count'] == 1
    s, app = reopen(workspace)
    act(s, cube, 'discard')
    monkeypatch.setattr(s, '_masks', generate)
    # Attach a deterministic archive to the new process without creating another label.
    monkeypatch.setattr(s.archive, 'model_metadata', auto[0].archive.model_metadata)
    monkeypatch.setattr(s.archive, 'load_model', auto[0].archive.load_model)
    result = prepare(app, cube, **swap(opts))
    after = s._load(cube)
    assert result['reused_contours'] and len(calls) == 3
    assert after['job_ref'] == before['job_ref'] and after['history'] == before['history']
    assert after['candidates'][0]['status'] == ('rejected' if action == 'reject' else 'split')
    assert after['candidates'][0] == before['candidates'][0]
    assert after['candidates'][2:] == before['candidates'][2:]
    assert not files(s)


def test_missing_cache_blocks_unsafe_completion(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    monkeypatch.setattr(contours, 'CACHE_LIMIT', 1)
    prepare(app, cube, **opts)
    act(s, cube, 'reject', 0)
    ref = s.read(cube)['job_ref']
    assert prepare(app, cube, **swap(opts))['error']['code'] == 'AUTO_CACHE_MISSING'
    assert s.read(cube)['job_ref'] == ref
    mask = np.zeros((12, 18), bool)
    mask[3:7, 12:16] = True
    s.sessions.edit(cube, mask, action='uncertain')
    s.sessions.undo(cube)
    assert s.read(cube)['needs_refresh']
    with pytest.raises(DataError):
        act(s, cube, 'checked')
    assert not summary(s, cube, Selection(cube_ids=[cube]))['operation']
    assert prepare(app, cube, resegment=True)['action'] == 'generated'
    act(s, cube, 'discard')
    assert s.read(cube)['job_ref'] == ref and not files(s)


def test_mismatched_stored_source_is_not_actionable(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    prepare(app, cube, **opts)
    job = s._load(cube)
    job['request']['class_mapping'] = swap(opts)['class_mapping']
    s._store(job)
    ref = job['candidates'][0]['candidate_ref']
    shown = s.read(cube)['candidates'][0]
    assert not shown['batch_allowed'] and 'ranking' not in shown['recommendation']
    with pytest.raises(DataError):
        act(s, cube, 'adopt', candidates=[ref])
    with pytest.raises(DataError):
        act(s, cube, 'accept', 0, label_id=opts['class_mapping']['2'], choice='recommendation')
    assert not s.sessions.drafts.get(cube)
    act(s, cube, 'accept', 0, label_id=label['id'])
    info = s.sessions.drafts.get(cube)['document']['regions'][0]['provenance']
    assert info['recommendation_source'] == 'none' and info['choice'] == 'manual'
    assert not files(s)


@pytest.mark.parametrize('action', ['trim', 'split'])
def test_manual_coverage_keeps_unfinished_decisions(auto, monkeypatch, action):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    prepare(app, cube, **opts)
    act(s, cube, action, 0)
    index = 2 if action == 'split' else 0
    original = s._load(cube)['candidates'][index]
    mask = decode_rle(original['rows'], (12, 18))
    s.sessions.edit(cube, mask, action='uncertain')
    assert prepare(app, cube, **swap(opts))['action'] == 'refreshed'
    covered = s.read(cube)['candidates'][index]
    assert covered['pixel_count'] == 0 and not covered['recommendation']['label_id']
    s.sessions.undo(cube)
    current = s._load(cube)['candidates'][index]
    assert current['rows'] == original['rows'] and current['status'] == original['status']
    assert current.get('parent_ref') == original.get('parent_ref')
    assert not current.get('batch_allowed') and not files(s)


def test_empty_refresh_commits_configuration(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    monkeypatch.setattr(s, '_masks', lambda *a: [])
    prepare(app, cube, **opts)
    ref = s.read(cube)['job_ref']
    prepare(app, cube, **swap(opts))
    job = s._load(cube)
    assert job['request']['class_mapping'] == swap(opts)['class_mapping']
    assert job['job_ref'] == ref and not job['candidates'] and not files(s)


def test_cache_upgrade_and_bound():
    import sqlite3
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE annotation_contour_cache(cube_id TEXT PRIMARY KEY, fingerprint TEXT, payload BLOB)')
        db.execute("INSERT INTO annotation_contour_cache VALUES ('cube', '8', ?)", (b'{"density":8}',))
        contours.initialize(db)
        contours.initialize(db)
        contours.store(db, 'cube', '16', b'{"density":16}')
        assert contours.load_cache(db, 'cube', '8')['density'] == 8
        contours.restore_cache(db, 'cube', '8')
        contours.store(db, 'cube', 'third', b'{"density":8}')
        assert contours.load_cache(db, 'cube', '16') is None
        assert contours.load_cache(db, 'cube', '8')['density'] == 8
        assert contours.load_cache(db, 'cube', 'third')['density'] == 8


def test_missing_cache_after_undo_rejects_checked_and_submit(auto):
    s, app, _, cube, label, _ = auto
    prepare(app, cube)
    act(s, cube, 'accept', 0, label_id=label['id'])
    act(s, cube, 'reject', 1)
    act(s, cube, 'checked')
    previous = ticket(s, cube)
    mask = np.zeros((12, 18), bool)
    mask[1, 1] = True
    s.sessions.edit(cube, mask, action='uncertain')
    with connect_database(s.paths.database) as db:
        db.execute("DELETE FROM annotation_contour_cache WHERE cube_id=?", (cube,))
    s.sessions.undo(cube)
    job = s.read(cube)
    assert job['needs_refresh'] and not job.get('image_review')
    with pytest.raises(DataError) as err:
        act(s, cube, 'checked')
    assert err.value.code == 'AUTO_REFRESH_REQUIRED'
    result = summary(s, cube, Selection(cube_ids=[cube]))
    assert not result['operation'] and job['needs_refresh'] in result['items'][0]['issues']
    assert 'error' in submit(s, cube, previous)['results'][0]
    assert not files(s)
