"""BR6: returning to an earlier review must use its ordered SAM output."""
from threading import Event

import numpy as np
import pytest

from backend.database import connect_database
from spectrumagent.annotation import contours
from spectrumagent.annotation.confirmation import Selection, summary
from spectrumagent.data import DataError
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from test_annotation_refresh import (auto, scene, workspace, model, swap, prepare, act, files,
                                     masks, request, waitprep, reopen, ticket, submit)
from test_annotation_publication import edit


def pair():
    a, _, b, _ = masks()
    return [a, b]


def geometry(job):
    fields = ('candidate_ref', 'mask_index', 'status', 'rows', 'original_rows', 'pixel_count',
              'reviewed_label_id', 'reviewed_at', 'choice', 'reason', 'parent_ref', 'split_at')
    return [{k: c.get(k) for k in fields} for c in job['candidates']]


@pytest.mark.parametrize('variation', ['same', 'reverse', 'drop', 'shift', 'score', 'dense'])
def test_restore_exact_result(auto, monkeypatch, variation):
    service, app, _, cube, label, _ = auto
    opts, _ = model(service, label, monkeypatch)
    calls = []
    def generate(_, config, check, progress):
        items = pair()
        calls.append(config)
        if len(calls) == 2:
            if variation == 'reverse':
                return items[::-1]
            if variation == 'drop':
                return items[:1]
            if variation == 'shift':
                items[1]['segmentation'] = np.roll(items[1]['segmentation'], 1, axis=0)
            if variation == 'score':
                items[1]['predicted_iou'] = .7
            if variation == 'dense':
                progress(320, '细搜', 320)
        return items
    monkeypatch.setattr(service, '_masks', generate)
    prepare(app, cube, **opts)
    act(service, cube, 'reject', 0, reason='背景')
    before = service._load(cube)
    raw = contours.cached(service.paths.database, cube, before['cache_key'])
    prepare(app, cube, resegment=True, **opts)
    other = service._load(cube)
    assert other['job_ref'] != before['job_ref']
    assert (other['cache_key'] == before['cache_key']) == (variation == 'same')
    act(service, cube, 'discard')
    assert contours.cached(service.paths.database, cube, before['cache_key']) == raw
    assert prepare(app, cube, **swap(opts))['reused_contours']
    after = service._load(cube)
    assert after['job_ref'] == before['job_ref'] and after['history'] == before['history']
    assert after['statistics'] == before['statistics']
    assert geometry(after) == geometry(before)
    assert after['candidates'][0] == before['candidates'][0]
    assert after['candidates'][1]['recommendation']['label_id'] == label['id']
    assert len(calls) == 2 and not files(service)


def test_restart_undo_preserves_unreviewed_pixels(auto, monkeypatch, workspace):
    service, app, _, cube, label, _ = auto
    edit(service, cube, label)
    assert service.sessions.save(cube)['export']['ok']
    saved = files(service)
    outputs = iter([pair(), pair()[:1]])
    monkeypatch.setattr(service, '_masks', lambda *a: next(outputs))
    prepare(app, cube)
    act(service, cube, 'accept', 0, label_id=label['id'])
    original = service._load(cube)
    edit(service, cube, label)
    prepare(app, cube, resegment=True)
    service, app = reopen(workspace)
    act(service, cube, 'discard')
    service.sessions.undo(cube)
    restored = service._load(cube)
    assert geometry(restored) == geometry(original)
    assert restored['statistics'] == original['statistics']
    with pytest.raises(DataError):
        act(service, cube, 'checked')
    assert not summary(service, cube, Selection(cube_ids=[cube]))['operation']
    with connect_database(service.paths.database) as db:
        assert cube not in confirmed_cube_ids(db)
    assert len(saved) == 7 and files(service) == saved


def test_split_and_refilter_after_discard(auto, monkeypatch):
    s, app, _, cube, label, _ = auto
    opts, _ = model(s, label, monkeypatch)
    outputs = iter([pair(), pair()[::-1]])
    monkeypatch.setattr(s, '_masks', lambda *args: next(outputs))
    prepare(app, cube, **opts)
    act(s, cube, 'split', 0, axis='x', position=50)
    act(s, cube, 'accept', 2, label_id=label['id'])
    before = s._load(cube)
    prepare(app, cube, resegment=True, **opts)
    act(s, cube, 'discard')
    assert prepare(app, cube, **swap(opts))['reused_contours']
    after = s._load(cube)
    assert geometry(after) == geometry(before)
    assert after['statistics'] == before['statistics'] and after['history'] == before['history']
    assert after['candidates'][2] == before['candidates'][2]
    assert prepare(app, cube, edge_trim_radius=0, **swap(opts))['reused_contours']
    assert s._load(cube)['cache_key'] == before['cache_key']
    act(s, cube, 'discard')
    s.sessions.undo(cube)
    s.sessions.undo(cube)
    restored = s._load(cube)['candidates']
    assert len(restored) == 2 and all(c['status'] == 'pending' for c in restored)
    assert [c['original_rows'] for c in restored] == [c['original_rows'] for c in before['candidates'][:2]]
    assert not files(s)


@pytest.mark.parametrize('evict', [False, True])
def test_consecutive_rollbacks(auto, monkeypatch, evict):
    s, app, _, cube, label, _ = auto
    outputs = iter([pair(), pair()[:1], pair()[1:] if evict else pair()[:1], pair()])
    monkeypatch.setattr(s, '_masks', lambda *args: next(outputs))
    prepare(app, cube)
    act(s, cube, 'accept', 0, label_id=label['id'])
    act(s, cube, 'reject', 1)
    act(s, cube, 'checked')
    first = s._load(cube)
    document = s.sessions.drafts.get(cube)['document']
    prepare(app, cube, resegment=True)
    second = s._load(cube)
    prepare(app, cube, resegment=True)
    third = s._load(cube)
    with connect_database(s.paths.database) as db:
        slots = db.execute('SELECT fingerprint,prior_key FROM annotation_contour_cache WHERE cube_id=?',
                           (cube,)).fetchall()
        assert [tuple(row) for row in slots] == [(third['cache_key'], (second if evict else first)['cache_key'])]
    act(s, cube, 'discard')
    assert s._load(cube)['job_ref'] == second['job_ref'] and not s.read(cube).get('needs_refresh')
    act(s, cube, 'discard')
    restored = s._load(cube)
    assert restored['job_ref'] == first['job_ref']
    assert restored['candidates'] == first['candidates'] and restored['history'] == first['history']
    assert s.sessions.drafts.get(cube)['document'] == document
    if evict:
        assert '重新分割' in s.read(cube)['needs_refresh']
        with pytest.raises(DataError):
            act(s, cube, 'checked')
        assert not summary(s, cube, Selection(cube_ids=[cube]))['operation']
        assert prepare(app, cube, resegment=True)['action'] == 'generated'
        assert not s.read(cube).get('needs_refresh')
        assert s.sessions.drafts.get(cube)['document'] == document
    else:
        assert prepare(app, cube)['reused_contours']
        assert s._load(cube)['candidates'] == first['candidates']
    assert not files(s)


@pytest.mark.parametrize('damage', ['legacy', 'corrupt', 'missing'])
def test_unverifiable_result_blocks_old_ticket(auto, monkeypatch, damage):
    s, app, _, cube, label, _ = auto
    monkeypatch.setattr(s, '_masks', lambda *args: pair())
    prepare(app, cube)
    act(s, cube, 'accept', 0, label_id=label['id'])
    act(s, cube, 'reject', 1)
    act(s, cube, 'checked')
    old = ticket(s, cube)
    before = s.sessions.drafts.get(cube)
    job = s._load(cube)
    with connect_database(s.paths.database) as db:
        if damage == 'legacy':
            job['cache_key'] = job.pop('search_key')
            db.execute('UPDATE annotation_contour_cache SET fingerprint=? WHERE cube_id=?',
                       (job['cache_key'], cube))
        elif damage == 'corrupt':
            db.execute('UPDATE annotation_contour_cache SET payload=? WHERE cube_id=?', (b'{}', cube))
        else:
            db.execute('DELETE FROM annotation_contour_cache WHERE cube_id=?', (cube,))
    if damage == 'legacy':
        s._store(job)
    assert '重新分割' in s.read(cube)['needs_refresh']
    with pytest.raises(DataError) as invalid:
        act(s, cube, 'accept', 0, label_id=label['id'])
    assert invalid.value.code == 'AUTO_REFRESH_REQUIRED'
    with pytest.raises(DataError):
        act(s, cube, 'checked')
    assert not summary(s, cube, Selection(cube_ids=[cube]))['operation']
    assert 'error' in submit(s, cube, old)['results'][0]
    assert prepare(app, cube)['error']['code'] == 'AUTO_CACHE_MISSING'
    assert s._load(cube)['job_ref'] == job['job_ref']
    assert s.sessions.drafts.get(cube) == before and not files(s)
    with connect_database(s.paths.database) as db:
        assert cube not in confirmed_cube_ids(db)
    assert prepare(app, cube, resegment=True)['action'] == 'generated'
    act(s, cube, 'discard')
    assert s._load(cube)['candidates'] == job['candidates']
    # Recomputing exactly the same bytes repairs a missing or corrupt
    # slot. A pre-upgrade job has no digest and still cannot prove identity.
    assert bool(s.read(cube).get('needs_refresh')) == (damage == 'legacy')
    if damage != 'legacy':
        assert s._load(cube)['cache_key'] == job['cache_key']
        assert prepare(app, cube)['reused_contours']
    assert not files(s)


@pytest.mark.parametrize('cancel', [True, False])
def test_aborted_new_round_preserves_cache(auto, monkeypatch, cancel):
    s, app, _, cube, _, _ = auto
    prep = app.state.annotation_preparation
    monkeypatch.setattr(s, '_masks', lambda *args: pair())
    prepare(app, cube)
    act(s, cube, 'reject', 0)
    before = s._load(cube)
    entered, release = Event(), Event()
    def generate(_, config, check, progress):
        entered.set()
        assert release.wait(15)
        check()
        return pair()[::-1]
    monkeypatch.setattr(s, '_masks', generate)
    if not cancel:
        store = contours.store
        def fail(*args):
            store(*args)
            raise OSError('simulated rollback after cache write')
        monkeypatch.setattr(contours, 'store', fail)
    ref = prep.start(cube, request([cube], resegment=True))['job_ref']
    try:
        assert entered.wait(15)
        if cancel:
            prep.cancel(cube, ref)
    finally:
        release.set()
    waitprep(prep, cube, ref)
    assert s.read(cube)['status'] == ('canceled' if cancel else 'failed')
    with connect_database(s.paths.database) as db:
        row = db.execute('SELECT fingerprint,prior_key FROM annotation_contour_cache WHERE cube_id=?',
                         (cube,)).fetchone()
        assert tuple(row) == (before['cache_key'], None)
    act(s, cube, 'discard')
    assert prepare(app, cube)['reused_contours']
    assert s._load(cube)['candidates'] == before['candidates'] and not files(s)
