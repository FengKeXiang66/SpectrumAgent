"""Quick annotation reuses unreviewed regions and protects real edits."""
import pytest

from test_annotation_folders import auto, scene, workspace, add, files, accept, prepare
from test_annotation_preparation import request, wait
from test_annotation_references import call, draw, library, ticket, submit, create
from spectrumagent.annotation.labels import LabelStore, ImportTreeScope, ImportTreeApply, FolderUndo, SimpleLabelRequest
from spectrumagent.annotation import folders
from spectrumagent.data import DataError


def scan(s, ids):
    return call(s, ids[0], targets=ids, remaining_only=True)


def authorize(s, scope):
    store = LabelStore(s.paths.database)
    preview = store.import_tree(ImportTreeScope(**scope))
    assert preview['matched'] == len(scope['cube_ids'])
    return store.apply_tree(ImportTreeApply(**scope, preview_token=preview['preview_token']))


def run(app, ids, receipt):
    service = app.state.annotation_preparation
    req = request(ids)
    req.folder_batch = receipt['batch_id']
    return wait(service, ids[0], service.start(ids[0], req)['job_ref'])


def test_saved_single_rescan_keeps_versions_and_can_discard(auto, monkeypatch):
    from test_annotation_auto import masks
    from test_annotation_publication import act, checked
    from backend.database import connect_database
    s, app, _, cube, label, _ = auto
    prep = app.state.annotation_preparation
    checked(s, cube, label)
    assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    original = s.sessions.drafts.get(cube)['document']
    def version():
        with connect_database(s.paths.database) as db:
            return db.execute('SELECT document_sha256 FROM annotation_confirmation_state WHERE cube_id=?', (cube,)).fetchone()[0]
    first = version()

    def request_saved():
        catalog = scan(s, [cube])
        assert catalog['quick_status'][cube] == 'saved' and cube not in catalog['remaining']
        target = catalog['rescans'][cube]
        assert target['saved']
        req = request([cube], resegment=True, points_per_side=24, image_label_id=target['label_id'])
        req.resegment_from = target['token']
        return req

    def search(req):
        return wait(prep, cube, prep.start(cube, req)['job_ref'])

    monkeypatch.setattr(s, '_masks', lambda *_: [])
    assert search(request_saved())['items'][0]['error']['code'] == 'AUTO_NO_CANDIDATES'
    assert s.sessions.drafts.get(cube)['document'] == original
    monkeypatch.setattr(s, '_masks', lambda *_: masks())
    stale = request_saved()
    result = search(request_saved())
    assert result['ready_count'] == 1, result
    job = s.read(cube)
    assert len(job['candidates']) == 2 and job['statistics']['density'] == 24
    assert not s.sessions.drafts.get(cube)['document']['regions']
    assert version() == first
    with pytest.raises(DataError):
        prep.start(cube, stale)
    act(s, cube, 'discard')
    assert s.sessions.drafts.get(cube)['document'] == original
    assert search(request_saved())['ready_count'] == 1
    act(s, cube, 'finalize')
    assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    assert version() != first
    assert len(s.sessions.drafts.get(cube)['document']['regions']) == 2


def test_folder_rescan_recovers_only_current_missing_cache_and_preserves_edits(auto, tmp_path, monkeypatch):
    from backend.database import connect_database
    from test_annotation_auto import masks
    from test_annotation_publication import act
    s, app, _, _, _, data = auto
    prep = app.state.annotation_preparation
    ids = [add(s, tmp_path/'beans', f'PP/{i}.hdr', data) for i in range(2)]
    a, b = ids
    receipt = authorize(s, scan(s, ids)['folder_scope'])
    assert run(app, ids, receipt)['ready_count'] == 2
    before, sibling = s._load(a), s._load(b)
    with connect_database(s.paths.database) as db:
        db.execute('DELETE FROM annotation_contour_cache WHERE cube_id=?', (a,))
    catalog = scan(s, ids)
    assert catalog['quick_status'][a] == 'unavailable'
    assert a not in catalog['folder_directories']
    target = catalog['rescans'][a]
    assert target['cache_missing'] and target['folder_batch'] == receipt['batch_id']
    def rescan():
        req = request([a], resegment=True, points_per_side=64)
        req.folder_batch = target['folder_batch']
        req.resegment_from = target['token']
        return wait(prep, a, prep.start(a, req)['job_ref'])
    calls = []
    def search(cube, config, *_):
        calls.append((cube, config.points_per_side))
        if len(calls) == 1:
            raise DataError('AUTO_CANCELED', '取消')
        if len(calls) == 2:
            return []
        return masks()
    monkeypatch.setattr(s, '_masks', search)
    rescan()
    assert s._load(a)['candidates'] == before['candidates']
    assert s.read(a)['needs_refresh']
    assert rescan()['items'][0]['error']['code'] == 'AUTO_NO_CANDIDATES'
    assert s._load(a)['candidates'] == before['candidates']
    result = rescan()
    assert result['ready_count'] == 1, result
    assert calls == [(a,64)] * 3
    assert s._load(b) == sibling
    current = s.read(a)
    assert not current.get('needs_refresh') and current['statistics']['density'] == 64
    assert current['image_label_id'] == before['image_label_id']
    assert scan(s, ids)['quick_status'][a] == 'pending'
    with pytest.raises(DataError):
        rescan()  # The confirmed request predates the new contours.
    target = scan(s, ids)['rescans'][a]
    act(s, a, 'reject', 0)
    assert a not in scan(s, ids).get('rescans', {})
    with pytest.raises(DataError):
        rescan()
    assert s._load(a)['candidates'][0]['status'] == 'rejected'


def test_folder_density_change_performs_new_search(auto, tmp_path, monkeypatch):
    from test_annotation_auto import masks
    s, app, _, _, _, data = auto
    cube = add(s, tmp_path/'beans', 'PP/a.hdr', data)
    receipt = authorize(s, scan(s, [cube])['folder_scope'])
    assert run(app, [cube], receipt)['ready_count'] == 1
    prep = app.state.annotation_preparation
    calls = []
    monkeypatch.setattr(s, '_masks', lambda _, req, *args: calls.append(req.points_per_side) or masks())
    for density in (48, 48, 64):
        req = request([cube], points_per_side=density)
        req.folder_batch = receipt['batch_id']
        assert wait(prep, cube, prep.start(cube, req)['job_ref'])['ready_count'] == 1
        assert s.read(cube)['statistics']['density'] == density
    assert calls == [48, 64]


def test_quick_folder_reuse_before_review_and_skip_edits(auto, tmp_path):
    s, app, _, _, pp, data = auto
    root = tmp_path/'source'/'plastic'
    ids = [add(s, root, name+'/a.hdr', data) for name in ['pe','pet','pp']]
    before = files(s)
    pe = LabelStore(s.paths.database).add(SimpleLabelRequest(project_id=pp['project_id'],name='PE',color_hex='#2288cc'))
    first = prepare(app, ids[0], image_label_id=pe['id'])
    candidate = s.read(ids[0])['candidates'][0]
    result = scan(s, ids)
    assert result['quick_status'] == dict(zip(ids, ['pending','new','new']))
    assert result['folder_directories'] == dict(zip(ids, ['pe', 'pet', 'pp']))
    plan = result['folder_scope']
    assert plan['rules'][-1]['label_id'] == pp['id']
    assert plan['rules'][1]['name'] == 'PET'
    assert not s.sessions.sample_labels()
    receipt = authorize(s, plan)
    with pytest.raises(DataError):
        run(app, ids[:2], receipt)
    completed = run(app, ids, receipt)
    assert completed['ready_count'] == 3, completed
    assert completed['items'][0]['auto_job_ref'] == first['auto_job_ref']
    assert s.read(ids[0])['candidates'][0]['candidate_ref'] == candidate['candidate_ref']
    assert all(s.read(k)['candidates'][0]['draft_label_id']==s.read(k)['image_label_id'] for k in ids)
    from spectrumagent.annotation.automatic import AutoPreview
    for cube, name in zip(ids, ['PE', 'PET', 'PP']):
        preview = s.preview(cube, AutoPreview(job_ref=s.read(cube)['job_ref']))
        assert preview['legend'][0]['name'] == name
        assert preview['legend'][0]['color'].startswith('#')
        assert preview['legend'][0]['count'] == len(s.read(cube)['candidates']) == 2
        assert preview['unassigned'] == 0
    assert not scan(s, ids)['remaining']
    assert scan(s, ids)['folder_scope']['cube_ids'] == ids
    from test_annotation_publication import act
    act(s,ids[0],'accept',0)
    assert scan(s, ids)['folder_scope']['cube_ids'] == ids[1:]
    assert scan(s, ids)['quick_status'][ids[0]] == 'draft'
    assert run(app, ids, receipt)['failed_count'] == 1
    assert files(s) == before


def test_preview_can_take_job_lock_while_generation_waits_for_session(auto, monkeypatch):
    """A canvas lease holds the session while preview acquires the job lock."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    s, _, _, cube, _, _ = auto
    child = s.start(cube, request([cube], image_label_id=auto[4]['id']).sam, enqueue=False)['job_ref']
    waiting = Event()
    session = s.sessions._lock

    class ObservedSession:
        def __enter__(self):
            waiting.set()
            return session.__enter__()

        def __exit__(self, *args):
            return session.__exit__(*args)

    monkeypatch.setattr(s.sessions, '_lock', ObservedSession())
    with ThreadPoolExecutor(max_workers=1) as pool:
        with session:
            task = pool.submit(s._run, cube, child)
            assert waiting.wait(5)
            acquired = s.lock.acquire(timeout=1)
            if acquired:
                s.lock.release()
        task.result(timeout=15)
    assert acquired, 'generation blocked a preview that already holds the session'
    assert s.read(cube)['status'] == 'ready'


def test_quick_revoked_folder_never_starts(auto, tmp_path):
    s, app, _, _, pp, data = auto
    cube = add(s, tmp_path/'source', 'pp/a.hdr', data)
    scope = scan(s, [cube])['folder_scope']
    receipt = authorize(s, scope)
    folders.undo(LabelStore(s.paths.database), FolderUndo(project_id=pp['project_id'],batch_id=receipt['batch_id']))
    with pytest.raises(DataError):
        run(app, [cube], receipt)
    assert s.read(cube)['status'] == 'empty'


def test_quick_mixed_folder_no_automatic_mapping(auto, tmp_path):
    s, _, _, _, _, data = auto
    cubes = [add(s, tmp_path/'source', name+'/a.hdr', data) for name in ['pe','mixed']]
    assert scan(s, cubes)['folder_scope'] is None


def test_quick_sample_refresh_preserves_existing_contours(library):
    s, app, _, target, keys, pp, _ = library
    original = prepare(app, target)
    assert scan(s, [target])['quick_status'][target] == 'pending'
    args = dict(remaining_only=True, selected=keys, targets=[target])
    token = call(s, target, 'preview', **args)['preview']
    call(s, target, 'freeze', preview=token, **args)
    with pytest.raises(DataError):
        prepare(app, target, reference_id=token)
    assert s.read(target)['job_ref'] == original['auto_job_ref']
    assert s.read(target)['candidates'][0]['draft_label_id'] == pp
    draw(s, target, pp, 3)
    with pytest.raises(DataError):
        call(s, target, 'preview', **args)


def test_three_confirmed_examples_and_eight_pending_targets(auto, tmp_path):
    """A sample shortfall must not hide previously segmented folder targets."""
    s, app, _, _, pp, data = auto
    store = LabelStore(s.paths.database)
    for folder in ('pe','pet','pp'):
        (tmp_path/'source'/'plastic'/folder).mkdir(parents=True)
    known = {name:store.add(SimpleLabelRequest(project_id=pp['project_id'], name=name.upper(),
                                             color_hex='#2563eb'))['id'] for name in ('pe','pet')}
    ids, targets = [], []
    for name, total, counts in [('pe',3,[3]), ('pet',4,[2,1]), ('pp',4,[])]:
        for i in range(total):
            cube, _ = create(s, tmp_path, f'plastic/{name}/{i}', len(ids)*.001)
            ids.append(cube)
            if i < len(counts):
                for x in (0,6,12)[:counts[i]]:
                    draw(s, cube, known[name], x)
                assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
            else:
                targets.append(cube)
    prep = app.state.annotation_preparation
    proposed = scan(s,ids)['folder_scope']
    initial = request(targets)
    initial.folder_batch = authorize(s, proposed)['batch_id']
    task = prep.start(ids[0], initial)
    assert wait(prep, ids[0], task['job_ref'])['ready_count'] == 8
    before = files(s)
    catalog = scan(s, ids)
    assert len(catalog['rows']) == 6
    assert catalog['remaining'] == []
    assert list(catalog['quick_status'].values()).count('saved') == 3
    assert catalog['folder_scope']['cube_ids'] == targets
    batch = run(app, targets, authorize(s, catalog['folder_scope']))
    assert batch['ready_count'] == 8 and all(r['reused_contours'] for r in batch['items'])
    assert all(s.read(k)['candidates'][0]['draft_label_id']==s.read(k)['image_label_id'] for k in targets)
    assert files(s) == before


def test_search_progress_contains_real_points_and_transient_masks():
    from base64 import b64decode
    from io import BytesIO
    import numpy as np
    from PIL import Image
    from spectrumagent.annotation.automatic import SearchPreview
    frame = SearchPreview((100, 120))
    mask = np.zeros((100,120), bool)
    mask[60:78, 70:98] = True
    before = frame.update([(12, 15)], [])
    after = frame.update([(44, 45)], [mask])
    first, last = [np.asarray(Image.open(BytesIO(b64decode(v)))) for v in (before, after)]
    assert first[15, 12, 3] and not first[60, 70, 3]
    assert last[45, 44, 3] and last[60, 70, 3] and not last[60, 69, 3]
    assert np.array_equal(mask, frame.found)
