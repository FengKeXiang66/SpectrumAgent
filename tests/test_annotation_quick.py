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
