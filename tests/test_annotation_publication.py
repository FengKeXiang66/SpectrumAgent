"""P0-A exercises real app storage under pytest's isolated workspace."""
import json
import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_annotation_auto import auto, scene, workspace, start, wait
from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.data import DataError
from spectrumagent.preprocess.current import CurrentWorkspace
from spectrumagent.annotation.automatic import AutoReview
from spectrumagent.annotation.confirmation import Selection, CancelSummary, Submit, summary, submit
from spectrumagent.annotation.review import Decision, decide
from spectrumagent.annotation import projection_io, publication
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from spectrumagent.storage import guard


def files(service):
    return {p: (p.stat().st_mtime_ns, p.read_bytes())
            for root in (service.paths.exports, service.paths.snapshots)
            for p in root.rglob("*") if p.is_file() and p.suffix in (".json", ".npz")}


def test_no_implicit_publication(auto):
    service, app, identity, cube, label, _ = auto
    before = files(service)
    job = wait(service, cube, start(service, cube))
    with TestClient(app, headers={"Authorization": "Bearer "+identity.token}) as client:
        root = f"/api/v1/datasets/{cube}/annotations"
        assert client.post(root+"/save", json={}).status_code >= 400
        assert client.post(root+"/auto/review", json=dict(job_ref=job["job_ref"],
            candidate_ref=job["candidates"][0]["candidate_ref"], revision=0,
            action="accept")).is_success
        assert client.post(root+"/save", json={}).status_code >= 400
        result = app.state.agent_tools.invoke("workspace.save_annotation", {"cube_id": cube})
        assert result["status"] == "review_required"
        with pytest.raises(DataError) as error:
            CurrentWorkspace(service.sessions, app.state.preprocess_runner).process(cube, "invalid")
        assert error.value.code == "ANNOTATION_REQUIRED"
    assert files(service) == before
    with connect_database(service.paths.database) as db:
        assert not db.execute("select * from annotation_version").fetchall()


def act(service, cube, action, index=None, **kwargs):
    job = service.read(cube)
    body = dict(action=action, job_ref=job['job_ref'], revision=job['current_revision'], **kwargs)
    if index is None:
        return decide(service, cube, Decision(**body))
    return service.review(cube, AutoReview(**body, candidate_ref=job['candidates'][index]['candidate_ref']))


def ticket(service, cube, *others):
    result = summary(service, cube, Selection(cube_ids=[cube, *others]))
    assert result['operation'], result
    return Submit(operation=result['operation'], revisions={r['cube_id']:r['revision'] for r in result['items']})


def checked(service, cube, label):
    wait(service, cube, start(service, cube))
    act(service, cube, 'accept', 0)
    act(service, cube, 'exclude', 1, reason='背景')
    act(service, cube, 'checked')


def edit(service, cube, label):
    mask = np.zeros((12,18),bool)
    mask[0,0] = True
    service.sessions.edit(cube, mask, action='confirm', label_id=label['id'])


def test_restart_cancel_stale_and_discard(auto, workspace):
    service, app, identity, cube, label, _ = auto
    edit(service, cube, label)
    baseline = service.sessions.drafts.get(cube)['document']
    checked(service, cube, label)
    old = ticket(service, cube)
    assert not files(service)
    restarted = create_app(workspace, EngineIdentity()).state.automatic_annotation
    assert restarted.read(cube)['image_review']['status'] == 'checked'
    restarted.sessions.undo(cube)
    assert 'error' in submit(restarted, cube, old)['results'][0]
    restarted.sessions.undo(cube)
    assert restarted.read(cube)['candidates'][1]['status'] == 'pending'
    act(restarted, cube, 'discard')
    assert restarted.sessions.drafts.get(cube)['document'] == baseline
    assert not files(service)
    assert restarted.sessions.save(cube)['export']['ok']


def test_no_target_and_pending(auto, monkeypatch):
    service, app, _, cube, label, _ = auto
    wait(service, cube, start(service, cube))
    for action in ('trim','later'):
        act(service, cube, action, 0)
        with pytest.raises(DataError):
            act(service, cube, 'checked')
    act(service, cube, 'reject', 0)
    act(service, cube, 'non_target', 1)
    act(service, cube, 'no_target')
    assert not summary(service,cube,Selection(cube_ids=[cube]))['operation']
    assert not files(service)
    monkeypatch.setattr(service, '_masks', lambda *args: [])
    wait(service, cube, start(service, cube))
    assert not service.read(cube).get('image_review')
    act(service, cube, 'no_target')
    assert not files(service)


def test_adoption_undo_and_source_change(auto, monkeypatch):
    service, app, _, cube, label, _ = auto
    job = wait(service, cube, start(service, cube, image_label_id=label['id']))
    assert all(c['batch_allowed'] and c['draft_label_id']==label['id'] for c in job['candidates'])
    refs = [c['candidate_ref'] for c in job['candidates']]
    act(service,cube,'adopt',candidates=refs)
    assert len(service.sessions.drafts.get(cube)['document']['regions']) == 2
    assert not files(service)
    service.sessions.undo(cube)
    assert all(c['status']=='pending' for c in service.read(cube)['candidates'])
    act(service,cube,'adopt',candidates=refs)
    act(service,cube,'checked')
    request=ticket(service,cube)
    monkeypatch.setattr(service.sam.superpixels, 'source_identity', lambda *a, **kw: ('changed', None))
    assert 'error' in submit(service,cube,request)['results'][0]
    assert not files(service)


@pytest.mark.parametrize('failure', ['projection','disk','replace','database'])
def test_overwrite_atomicity_and_retry(auto, monkeypatch, failure):
    service, app, _, cube, label, _ = auto
    edit(service,cube,label)
    service.sessions.save(cube)
    before = files(service)
    assert len(before) == 7
    checked(service,cube,label)
    request = ticket(service,cube)
    with pytest.raises(DataError):
        service.sessions.save(cube,confirm=True)
    with pytest.raises(DataError):
        CurrentWorkspace(service.sessions,app.state.preprocess_runner).process(cube,'bad')
    assert files(service) == before

    def broken(*args, **kwargs):
        raise OSError('disk failure')
    replace = guard.replace
    def fail_manifest(source, dest, **options):
        if dest.name == 'manifest.json' and '.backup.' not in source.name:
            broken()
        return replace(source, dest, **options)
    with monkeypatch.context() as m:
        if failure == 'projection':
            m.setattr(projection_io, 'write_projection', broken)
        elif failure == 'disk':
            m.setattr(service.sessions, '_write_snapshot', broken)
        elif failure == 'replace':
            m.setattr(guard,'replace',fail_manifest)
        else:
            from spectrumagent.annotation import confirmation
            m.setattr(confirmation,'finish',broken)
        result = submit(service,cube,request)
        assert 'error' in result['results'][0],result
    assert files(service) == before
    with connect_database(service.paths.database) as db:
        assert db.execute('SELECT labeled_pixels FROM annotation_version').fetchone()[0] == 1
        assert cube not in confirmed_cube_ids(db)
    assert submit(service,cube,request) == result
    retry = ticket(service,cube)
    saved = submit(service,cube,retry)
    assert saved['results'][0]['saved']['export']['ok']
    after = files(service)
    assert after != before
    assert submit(service,cube,retry) == saved and files(service) == after
    with connect_database(service.paths.database) as db:
        assert cube in confirmed_cube_ids(db)
    mask = np.zeros((12,18),bool)
    mask[0,0] = True
    service.sessions.edit(cube, mask, action='erase')
    with pytest.raises(DataError):
        service.sessions.save(cube)
    act(service,cube,'discard')
    assert files(service) == after
    restored = service.read(cube)
    assert restored['current_revision'] == restored['saved_revision']
    with connect_database(service.paths.database) as db:
        assert cube in confirmed_cube_ids(db)


def test_selection_and_partial_batch(auto, tmp_path):
    from spectral.io import envi
    service, app, _, cube, label, data = auto
    others = []
    for name in ('selected','hidden'):
        path = tmp_path/'source'/(name+'.hdr')
        envi.save_image(str(path),data,ext='.dat')
        other = str(service.registry.import_path(str(path)).datasets[0].id)
        edit(service,other,label)
        others.append(other)
    checked(service,cube,label)
    request = ticket(service,cube,others[0])
    summary(service,cube,CancelSummary(cancel_operation=request.operation))
    with pytest.raises(DataError):
        submit(service,cube,request)
    request = ticket(service,cube,others[0])
    changed = request.model_copy(deep=True)
    changed.revisions[others[1]] = changed.revisions.pop(others[0])
    with pytest.raises(DataError):
        submit(service,cube,changed)
    assert not files(service)
    edit(service,others[0],label)
    first,second = submit(service,cube,request)['results']
    assert first['saved']['export']['ok'] and second['error']
    assert len(files(service)) == 7
    with connect_database(service.paths.database) as db:
        assert confirmed_cube_ids(db) == [cube]
    published = files(service)
    assert submit(service, cube, request)['results'][0] == first
    assert files(service) == published
    recovery = ticket(service, others[0])
    assert submit(service, others[0], recovery)['results'][0]['saved']['export']['ok']
    assert all(files(service)[p] == value for p, value in published.items())
    with connect_database(service.paths.database) as db:
        assert set(confirmed_cube_ids(db)) == {cube, others[0]}


def test_restart_rolls_back_uncommitted_replacements(auto,workspace):
    service, app, _, cube, label, _ = auto
    edit(service,cube,label)
    service.sessions.save(cube)
    before=files(service)
    state=service.sessions._state(cube)
    from spectrumagent.annotation.session import aggregate_spectra
    plan=publication.Publication(service.sessions,cube,workspace.snapshots/cube/'current',
        {workspace.exports/cube/'manifest.json':'{}'},[])
    plan.stage(state,aggregate_spectra(service.registry,cube,state.label_map))
    with connect_database(workspace.database) as db:
        db.execute('BEGIN IMMEDIATE')
        plan.publish(db)
        db.rollback()  # Simulate interruption before the SQLite commit.
    assert files(service)!=before
    create_app(workspace,EngineIdentity())
    assert files(service)==before


def test_legacy_save_and_mirror_after_generation(workspace, tmp_path, monkeypatch):
    from test_project_storage import make_project, annotated
    app = create_app(workspace, EngineIdentity())
    project = make_project(app, workspace, tmp_path/'chosen')
    cube, saved, data, mask = annotated(app, tmp_path, project)
    service = app.state.automatic_annotation
    service.sam.weight_hash = 'b'*64
    monkeypatch.setattr(service, '_masks', lambda *args: [])
    before = files(service)
    wait(service, cube, start(service, cube))
    with pytest.raises(DataError):
        service.sessions.save(cube)
    with pytest.raises(DataError):
        CurrentWorkspace(service.sessions,app.state.preprocess_runner).process(cube,'bad')
    with connect_database(workspace.database) as db:
        assert cube not in confirmed_cube_ids(db)
    act(service,cube,'no_target')
    mirror = json.loads((tmp_path/'chosen'/project/'project.json').read_text('utf-8'))['state']
    assert not {'annotation_auto_job','annotation_draft','annotation_save_item'} & set(mirror)
    act(service,cube,'discard')
    assert files(service) == before
    with connect_database(workspace.database) as db:
        assert cube in confirmed_cube_ids(db)


def test_concurrent_duplicate_and_replaced_job(auto):
    from concurrent.futures import ThreadPoolExecutor
    service, app, _, cube, label, _ = auto
    checked(service,cube,label)
    request=ticket(service,cube)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results=list(executor.map(lambda _: submit(service,cube,request),range(2)))
    assert results[0] == results[1] and 'saved' in results[0]['results'][0]
    before = files(service)
    edit(service,cube,label)
    act(service,cube,'checked')
    old = ticket(service,cube)
    wait(service,cube,start(service,cube))
    assert 'error' in submit(service,cube,old)['results'][0]
    assert files(service)==before


def test_assistant_batch_does_not_publish(auto):
    from spectrumagent.preprocess import submissions
    service,app,_,cube,label,_=auto
    checked(service,cube,label)
    with submissions.execution_context(submissions.explicit_submission(source='test')):
        result = app.state.agent_tools.invoke('workspace.preprocess',dict(cube_ids=[cube],recipe_id='invalid'))
    assert result['failed']==1 and result['review_cube_id']==cube
    assert not files(service)


def test_reclass_and_undo_preserve_manual_draft(auto):
    from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
    service,app,_,cube,label,_=auto
    second = LabelStore(service.paths.database).add(SimpleLabelRequest(
        project_id=label['project_id'],name='PE',color_hex='#2266aa'))
    edit(service,cube,label)
    checked(service,cube,label)
    before = service.sessions.drafts.get(cube)['document']
    request = ticket(service,cube)
    service.sessions.reclassify(cube,service.sessions._state(cube).revision,second['id'],label['id'])
    after = service.sessions.drafts.get(cube)['document']
    assert [r['geometry'] for r in after['regions']] == [r['geometry'] for r in before['regions']]
    assert after['regions'][0]['class_index'] == after['regions'][1]['class_index']
    assert after['regions'][1]['class_index'] != before['regions'][1]['class_index']
    assert 'error' in submit(service,cube,request)['results'][0]
    service.sessions.undo(cube)
    assert service.sessions.drafts.get(cube)['document'] == before
    assert not files(service)


def test_changed_output_requires_fresh_summary(auto):
    service,_,_,cube,label,_=auto
    edit(service,cube,label)
    service.sessions.save(cube)
    checked(service,cube,label)
    request=ticket(service,cube)
    manifest=service.paths.exports/cube/'manifest.json'
    manifest.write_bytes(manifest.read_bytes()+b' ')
    before=files(service)
    result=submit(service,cube,request)
    assert 'error' in result['results'][0] and files(service)==before


def test_saved_reclassification_can_be_abandoned(auto):
    from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
    service,app,_,cube,label,_=auto
    second = LabelStore(service.paths.database).add(SimpleLabelRequest(
        project_id=label['project_id'],name='PE',color_hex='#2266aa'))
    checked(service,cube,label)
    assert 'saved' in submit(service,cube,ticket(service,cube))['results'][0]
    before=files(service)
    service.sessions.reclassify(cube,service.sessions._state(cube).revision,second['id'],label['id'])
    act(service,cube,'discard')
    assert service.read(cube)['candidates'][0]['reviewed_label_id']==label['id']
    assert files(service)==before


def test_conflict_and_wrong_project_do_not_publish(auto):
    from spectrumagent import projects
    from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
    service,app,_,cube,label,_=auto
    second=LabelStore(service.paths.database).add(SimpleLabelRequest(
        project_id=label['project_id'],name='PE',color_hex='#2266aa'))
    checked(service,cube,label)
    request=ticket(service,cube)
    foreign=projects.Projects(service.paths.database).create('隔离项目')
    with projects.bind(foreign['id']), pytest.raises(DataError):
        submit(service,cube,request)
    mask=np.zeros((12,18),bool)
    mask[4,5]=True
    with pytest.raises(DataError) as blocked:
        service.sessions.edit(cube,mask,action='confirm',label_id=second['id'])
    assert blocked.value.code == 'IMAGE_CLASS_CONFLICT'
    assert service.sessions._state(cube).revision == request.revisions[cube]
    assert not files(service)
