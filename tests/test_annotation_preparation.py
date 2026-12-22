"""Serial L1/L2 batches: durable progress, cancellation, reuse and review isolation."""
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

from test_experiments import workspace
from test_sam_annotation import scene
from test_annotation_auto import auto, masks, wait as wait_auto
from spectrumagent.annotation.automatic import AutoStart, AutoReview
from spectrumagent.annotation.preparation import Preparation, PrepareStart
from spectrumagent.data import DataError
from spectrumagent import projects
from backend.database import connect_database


def wait(service, cube, reference):
    deadline = monotonic()+20
    while monotonic() < deadline:
        job = service.read(cube, reference)
        if job['status'] not in ('queued', 'running', 'canceling'): return job
        sleep(.01)
    raise AssertionError('Preparation did not terminate')


def extra_cube(app, tmp_path, name='second'):
    path = tmp_path/'source'/f'{name}.hdr'
    envi.save_image(str(path), np.random.default_rng(54).uniform(.1, .9, (12,18,8)).astype(np.float32), ext='.dat')
    return str(app.state.dataset_registry.import_path(str(path)).datasets[0].id)


def request(ids, method='sam', **configuration):
    return PrepareStart(request_id=str(uuid4()), cube_ids=ids, method=method,
        sam=AutoStart(revision=0, view={'bands': [5,3,1]}, min_pixels=4, **configuration) if method == 'sam' else None)


def test_per_image_auto_bands_and_manual_batch_bounds(auto, tmp_path):
    automatic, app, _, cube, _, _ = auto
    service = app.state.annotation_preparation
    path = tmp_path/'source'/'short.hdr'
    envi.save_image(str(path), np.ones((12,18,4), dtype=np.float32), ext='.dat')
    short = str(app.state.dataset_registry.import_path(str(path)).datasets[0].id)
    config = request([cube, short], image_label_id=auto[4]["id"])
    try:
        with pytest.raises(DataError) as err:
            service.start(cube, config)
        assert err.value.code == 'INVALID_BANDS'
        assert automatic._load(cube) is None
        config.auto_bands = True
        started = service.start(cube, config)
        job = wait(service, cube, started['job_ref'])
        assert job['ready_count'] == 2, job
        assert automatic._load(cube)['request']['view']['bands'] == [6, 4, 1]
        assert automatic._load(short)['request']['view']['bands'] == [3, 2, 1]
        assert config.sam.view.bands == [5, 3, 1]
        assert service.start(cube, config)['job_ref'] == job['job_ref']
    finally:
        service.executor.shutdown(wait=True)


def test_zero_candidates_are_not_reported_ready_and_can_be_retried(auto,monkeypatch):
    automatic,app,_,cube,_,_=auto;service=app.state.annotation_preparation
    monkeypatch.setattr(automatic,'_masks',lambda *args:[])
    try:
        started=service.start(cube,request([cube], image_label_id=auto[4]['id']));job=wait(service,cube,started['job_ref'])
        assert job['ready_count'] == 0 and job['empty_count'] == 1 and job['processed_count'] == 1
        assert job['items'][0]['status'] == 'no_candidates' and job['failed_count'] == 0
        monkeypatch.setattr(automatic,'_masks',lambda *args:masks())
        retried=service.retry(cube,started['job_ref']);recovered=wait(service,cube,retried['job_ref'])
        assert recovered['ready_count'] == 1 and recovered['empty_count'] == 0
    finally:service.executor.shutdown(wait=True)


def test_http_batch_reuses_candidates_without_accepting_or_losing_reviews(auto, tmp_path):
    automatic, app, identity, cube, label, _ = auto
    service = app.state.annotation_preparation
    second = extra_cube(app, tmp_path)
    try:
        with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
            root = f'/api/v1/datasets/{cube}/annotations/preparation'
            body = request([cube, second], image_label_id=auto[4]['id']).model_dump(mode='json')
            started = client.post(root+'/start', json=body)
            assert started.status_code == 200, started.text
            ref = started.json()['job_ref']
            assert client.post(root+'/start', json=body).json()['job_ref'] == ref
            job = wait(service, cube, ref)
            assert (job['status'], job['ready_count'], job['failed_count'], job['processed_count']) == ('completed',2,0,2)
            assert all(row['candidate_count'] == 2 for row in job['items'])
            assert automatic.sessions.drafts.get(cube) is None
            assert automatic.sessions.drafts.get(second) is None
            child = automatic.read(cube, job['items'][0]['auto_job_ref'])
            candidate = child['candidates'][0]['candidate_ref']
            automatic.review(cube, AutoReview(job_ref=child['job_ref'], candidate_ref=candidate, revision=0,
                                             action='accept'))
            new = service.start(cube, request([cube,second], image_label_id=auto[4]['id']))
            reused = wait(service, cube, new['job_ref'])
            assert [r['action'] for r in reused['items']] == ['reused','reused']
            assert automatic.read(cube)['candidates'][0]['status'] == 'accepted'
            assert automatic.sessions._state(cube).revision == 1
            assert 'source_hash' not in reused['items'][0]
            assert 'request' not in reused
            # A different configuration requires fresh candidates, excluding human labels.
            new = service.start(cube, request([cube], image_label_id=auto[4]['id'], edge_trim_radius=0))
            assert wait(service,cube,new['job_ref'])['items'][0]['action'] == 'generated'
            assert automatic.sessions._state(cube).revision == 1
    finally: service.executor.shutdown(wait=True)


def test_sam_superpixels_and_legacy_endpoints_share_one_execution_lane(auto, tmp_path, monkeypatch):
    automatic, app, _, cube, _, _ = auto
    service = app.state.annotation_preparation
    second, third = extra_cube(app,tmp_path), extra_cube(app,tmp_path,'third')
    entered, release, legacy_ran = Event(), Event(), Event()
    calls = []
    def blocked(identifier, config, check, progress):
        calls.append(identifier)
        if identifier == cube:
            entered.set(); assert release.wait(10); check()
        return masks()
    monkeypatch.setattr(automatic,'_masks',blocked)
    runner = None
    try:
        started = service.start(cube,request([cube,second], image_label_id=auto[4]['id']))
        assert entered.wait(8)
        progress = service.read(cube, started['job_ref'])
        assert progress['current_cube_id'] == cube and progress['processed_count'] == 0
        with pytest.raises(DataError, match='已有准备任务'):
            service.start(cube,request([cube],method='superpixels'))
        # A legacy preparation request is queued on the same worker and cannot overlap.
        runner = Thread(target=lambda: app.state.superpixel_engine.preparation_tasks.run_sync(legacy_ran.set))
        runner.start()
        single = automatic.start(third,AutoStart(revision=0,view={'bands':[5,3,1]},min_pixels=4,image_label_id=auto[4]['id']))
        assert not legacy_ran.wait(.1)
        assert calls == [cube]
        service.cancel(cube,started['job_ref']); release.set()
        job = wait(service,cube,started['job_ref'])
        assert job['status'] == 'canceled' and job['failed_count'] == 0
        assert all(row['status'] == 'not_attempted' for row in job['items'])
        assert wait_auto(automatic,third,single['job_ref'])['status'] == 'ready'
        runner.join(5); assert legacy_ran.is_set()
        assert calls == [cube,third]
    finally:
        release.set()
        if runner: runner.join(5)
        service.executor.shutdown(wait=True)


def test_failed_only_retry_preserves_ready_results_and_source_snapshot(auto, tmp_path, monkeypatch):
    automatic, app, _, cube, _, _ = auto
    service = app.state.annotation_preparation
    second = extra_cube(app,tmp_path)
    calls = []
    def generate(identifier,*args):
        calls.append(identifier)
        if identifier == second and calls.count(second) == 1: raise DataError('SAM_TEST_FAILURE','测试失败')
        return masks()
    monkeypatch.setattr(automatic,'_masks',generate)
    try:
        initial = service.start(cube,request([cube,second], image_label_id=auto[4]['id']))
        job = wait(service,cube,initial['job_ref'])
        assert (job['ready_count'],job['failed_count']) == (1,1)
        child = job['items'][0]['auto_job_ref']
        retried = service.retry(cube,initial['job_ref'])
        recovered = wait(service,cube,retried['job_ref'])
        assert recovered['ready_count'] == 2
        assert recovered['items'][0]['auto_job_ref'] == child
        assert calls == [cube,second,second]
        assert service.read(cube)['job_ref'] == recovered['job_ref']
        assert service.read(cube,initial['job_ref'])['failed_count'] == 1
    finally: service.executor.shutdown(wait=True)


def test_real_superpixels_persist_and_reopening_does_not_restart(auto, tmp_path):
    automatic, app, _, cube, _, _ = auto
    service = app.state.annotation_preparation
    second = extra_cube(app,tmp_path)
    try:
        started = service.start(cube, request([cube,second],method='superpixels'))
        job = wait(service,cube,started['job_ref'])
        assert job['ready_count'] == 2, job
        assert all(row['superpixel_count'] > 0 for row in job['items'])
        reopened = Preparation(service.batch, automatic)
        try:
            assert reopened.read(second)['job_ref'] == job['job_ref']
            assert reopened.read(second)['ready_count'] == 2
        finally: reopened.executor.shutdown(wait=True)
        with connect_database(service.paths.database) as db:
            db.execute("UPDATE annotation_preparation SET status='running' WHERE ref=?", (job['job_ref'],))
        recovered = Preparation(service.batch, automatic)
        try:
            assert recovered.read(cube)['status'] == 'interrupted'
            assert recovered.read(cube)['ready_count'] == 2
        finally: recovered.executor.shutdown(wait=True)
        assert not automatic.sessions.drafts.get(cube)
    finally: service.executor.shutdown(wait=True)


def test_stop_superpixels_finishes_only_current_image(auto, tmp_path, monkeypatch):
    _, app, _, cube, _, _ = auto
    service = app.state.annotation_preparation
    second = extra_cube(app,tmp_path)
    entered, release = Event(), Event(); calls=[]
    prepare = service.batch._prepare_item
    def blocked(member,name,**kwargs):
        calls.append(member['cube_id']); entered.set(); assert release.wait(8)
        return prepare(member,name,**kwargs)
    monkeypatch.setattr(service.batch,'_prepare_item',blocked)
    try:
        started=service.start(cube,request([cube,second],method='superpixels'))
        assert entered.wait(8)
        service.cancel(cube,started['job_ref']); release.set()
        result=wait(service,cube,started['job_ref'])
        assert result['status'] == 'canceled' and result['ready_count'] == 1
        assert result['items'][1]['status'] == 'not_attempted'
        assert calls == [cube]
    finally: release.set(); service.executor.shutdown(wait=True)


def test_generation_allows_edits_and_detects_concurrent_revision(auto, monkeypatch):
    automatic, app, _, cube, label, _ = auto
    service=app.state.annotation_preparation
    entered, release, edited = Event(), Event(), Event()
    def blocked(*args): entered.set(); assert release.wait(8); return masks()
    monkeypatch.setattr(automatic,'_masks',blocked)
    def edit():
        with automatic.sam._lease(cube):
            mask=np.zeros((12,18),bool);mask[1:4,1:4]=True
            automatic.sessions.edit(cube,mask,action='confirm',label_id=label['id'])
        edited.set()
    thread=None
    try:
        started=service.start(cube,request([cube], image_label_id=auto[4]['id'])); assert entered.wait(8)
        thread=Thread(target=edit);thread.start()
        assert edited.wait(2), 'Background inference must not hold the global editing lock'
        release.set();result=wait(service,cube,started['job_ref'])
        assert result['failed_count'] == 1
        assert automatic.sessions._state(cube).revision == 1
        assert np.count_nonzero(automatic.sessions._state(cube).label_map >= 0) == 9
    finally:
        release.set()
        if thread: thread.join(5)
        service.executor.shutdown(wait=True)


def test_retry_reports_changed_successful_sources_instead_of_claiming_ready(auto, tmp_path, monkeypatch):
    automatic, app, _, cube, _, _ = auto
    service=app.state.annotation_preparation;second=extra_cube(app,tmp_path)
    failed=[False]
    def generate(identifier,*args):
        if identifier == second and not failed[0]: failed[0]=True;raise DataError('TEST','测试失败')
        return masks()
    monkeypatch.setattr(automatic,'_masks',generate)
    try:
        first=service.start(cube,request([cube,second], image_label_id=auto[4]['id']));assert wait(service,cube,first['job_ref'])['ready_count'] == 1
        dataset,_=service.registry.get(cube)
        with open(dataset.data_path,'r+b') as stream: stream.write(np.float32(.321).tobytes())
        retried=service.retry(cube,first['job_ref']);result=wait(service,cube,retried['job_ref'])
        assert result['ready_count'] == 1 and result['failed_count'] == 1
        assert result['items'][0]['error']['code'] in ('SOURCE_CHANGED','DATASET_SOURCE_CHANGED')
        assert not automatic.sessions.drafts.get(cube)
    finally: service.executor.shutdown(wait=True)


def test_scope_and_receipts_cannot_cross_projects(auto, tmp_path, workspace):
    automatic, app, _, cube, _, _ = auto
    service = app.state.annotation_preparation
    try:
        started = service.start(cube,request([cube], image_label_id=auto[4]['id']))
        wait(service,cube,started['job_ref'])
        manager = projects.Projects(workspace.database)
        foreign = manager.create('foreign'); manager.select(foreign['id'])
        other = extra_cube(app,tmp_path,'foreign')
        with pytest.raises(DataError) as error: service.read(other,started['job_ref'])
        assert error.value.code == 'PREPARATION_NOT_FOUND'
        with pytest.raises(DataError): service.start(other,request([other,cube], image_label_id=auto[4]['id']))
    finally: service.executor.shutdown(wait=True)
