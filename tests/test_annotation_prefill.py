"""A painted suggestion is never a manual decision or a publication."""
import base64
from io import BytesIO
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from test_annotation_quick import auto, scene, workspace, add, scan, authorize, run, files
from test_annotation_references import library, freeze, prepare, draw
from test_annotation_publication import act
from spectrumagent.annotation import folders, confirmation as save
from spectrumagent.annotation.automatic import AutoPreview
from spectrumagent.annotation.review import Decision, decide
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError
from spectrumagent.annotation.labels import LabelStore, FolderUndo


@pytest.fixture
def proposal(auto,tmp_path):
    s,app,_,_,pp,data=auto
    ids=[add(s,tmp_path/'source',name+'/a.hdr',data) for name in ('pe','pp')]
    receipt=authorize(s,scan(s,ids)['folder_scope'])
    assert run(app,ids,receipt)['ready_count']==2
    return s,ids,receipt,pp


def summary(s,ids):
    return save.summary(s,ids[0],save.Selection(cube_ids=ids,include_suggestions=True))


def submit(s,ids,plan):
    return save.submit(s,ids[0],save.Submit(operation=plan['operation'],
        revisions={r['cube_id']:r['revision'] for r in plan['items']}))['results']


def test_manual_brush_keeps_pixels_inside_the_curve_and_undo_restores_one_stroke(auto):
    service, app, identity, cube, label, _ = auto
    endpoint = f'/api/v1/datasets/{cube}/annotations/regions'
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        response = client.post(endpoint, json={'action':'confirm', 'label_id':label['id'],
            'geometry':{'polygon':[[1,1],[1,8],[8,8],[8,1]]}})
        assert response.status_code == 200, response.text
        before = service.sessions.working(cube)['label_map'].copy()
        revision = service.sessions.drafts.get(cube)['revision']
        runs = [[2,2,5],[3,6,1],[4,2,5]]
        request = {'action':'erase', 'geometry':{'revision':revision, 'erase_runs':runs}}
        response = client.post(endpoint, json=request)
        assert response.status_code == 200, response.text
        expected = before.copy()
        expected[decode_rle(runs, expected.shape)] = -1
        assert expected[3,3] >= 0
        assert np.array_equal(service.sessions.working(cube)['label_map'], expected)
        assert client.post(endpoint, json=request).status_code >= 400
        service.sessions.undo(cube)
        assert np.array_equal(service.sessions.working(cube)['label_map'], before)


def test_erase_materializes_only_touched_prefill_and_undo_is_atomic(proposal):
    service, ids, _, pp = proposal
    cube = ids[1]
    before = files(service)
    job = service.read(cube)
    ref = job['job_ref']
    shape = service.sessions.working(cube)['label_map'].shape
    first = service._load(cube)['candidates'][0]
    mask = decode_rle(first['rows'], shape)
    y, x = map(int, np.argwhere(mask)[0])

    def preview():
        return service.preview(cube, AutoPreview(job_ref=ref))

    def erase(frame, row, col):
        return decide(service, cube, Decision(action='erase', job_ref=ref, revision=frame['revision'],
            erase_key=frame['erase_key'], erase_runs=[[row, col, 1]]))

    frame = preview()
    assert not service.sessions.drafts.get(cube)
    with pytest.raises(DataError):
        erase(dict(frame, erase_key='0'*64), y, x)
    assert not service.sessions.drafts.get(cube)
    erase(frame, y, x)
    draft = service.sessions.drafts.get(cube)
    assert draft['revision'] == frame['revision']+1
    region, cut = draft['document']['regions']
    assert cut['op'] == 'erase' and region['source'] == 'folder'
    assert region['provenance']['auto_candidate_ref'] == first['candidate_ref']
    assert region['provenance']['reviewed_label_id'] == pp['id']
    assert [c['status'] for c in service.read(cube)['candidates']] == ['accepted','pending']
    assert files(service) == before
    with pytest.raises(DataError):
        erase(frame, y, x)
    reduced = mask.copy()
    reduced[y, x] = False
    assert np.array_equal(service.sessions.working(cube)['label_map'] >= 0, reduced)
    after = preview()
    rgba = np.array(Image.open(BytesIO(base64.b64decode(after['png_base64']))))
    assert not rgba[y,x,3] and rgba[reduced,3].all()
    erase(after, *map(int, np.argwhere(reduced)[0]))
    service.sessions.undo(cube)
    assert np.array_equal(service.sessions.working(cube)['label_map'] >= 0, reduced)
    service.sessions.undo(cube)
    assert not service.sessions.drafts.get(cube)['document']['regions']
    assert all(c['status']=='pending' for c in service.read(cube)['candidates'])
    assert files(service) == before
    erase(preview(), y, x)
    assert not summary(service, [cube])['operation']
    act(service, cube, 'accept', 1)
    act(service, cube, 'checked')
    plan = summary(service, [cube])
    assert plan['operation'], plan
    assert 'saved' in submit(service, [cube], plan)[0]
    assert service.sessions.working(cube)['label_map'][y, x] == -1
    assert not service.sessions.drafts.get(ids[0])


def test_overlay_cancel_and_confirm_all(proposal):
    s,ids,receipt,pp=proposal
    before=files(s)
    job=s.read(ids[1])
    first=job['candidates'][0]
    assert first['draft_label_id']==pp['id'] and first['status']=='pending'
    preview=s.preview(ids[1],AutoPreview(job_ref=job['job_ref'],candidate_ref=first['candidate_ref']))
    assert first['focus_bounds']==preview['focus_bounds']
    rgba=np.array(Image.open(BytesIO(base64.b64decode(preview['png_base64']))))
    assert (rgba[:,:,:3]==np.array(tuple(bytes.fromhex(pp['color_hex'].lstrip('#'))))).all(2).any()
    assert not save.summary(s,ids[0],save.Selection(cube_ids=ids))['operation']
    result=summary(s,ids)
    assert result['operation'],result
    assert all(r['prefilled'] and not r['issues'] for r in result['items'])
    save.summary(s,ids[0],save.CancelSummary(cancel_operation=result['operation']))
    assert files(s)==before
    assert s.read(ids[1])['candidates'][0]['status']=='pending'
    assert not s.sessions.drafts.get(ids[1])
    result=summary(s,ids)
    saved=submit(s,ids,result)
    assert all('saved' in r for r in saved),saved
    final=files(s)
    assert final!=before and submit(s,ids,result)==saved and final==files(s)
    for cube in ids:
        job=s.read(cube)
        assert job['image_review']['status']=='checked'
        assert all(c['status']=='accepted' and c['choice']=='image' and c['reviewed_label_id']==job['image_label_id'] for c in job['candidates'])
        assert job['saved_revision']==job['current_revision']
    assert s.read(ids[1])['candidates'][0]['focus_bounds']==first['focus_bounds']


def test_revoked_after_summary_never_publishes(proposal):
    s,ids,receipt,pp=proposal
    before=files(s)
    plan=summary(s,ids)
    folders.undo(LabelStore(s.paths.database),FolderUndo(project_id=pp['project_id'],batch_id=receipt['batch_id']))
    assert all('error' in row for row in submit(s,ids,plan))
    assert not summary(s,ids)['operation'] and files(s)==before


def test_edit_after_summary_and_risk_require_attention(proposal):
    s,ids,receipt,pp=proposal
    old=summary(s,ids)
    act(s,ids[0],'later',0)
    assert not summary(s,ids)['operation']
    saved=submit(s,ids,old)
    assert 'error' in saved[0] and 'saved' in saved[1]
    assert s.read(ids[0])['candidates'][0]['status']=='later'


def test_old_reference_cannot_assign_classes_or_publish(library):
    s,app,_,cube,keys,pp,_=library
    token=freeze(s,cube,keys)
    with pytest.raises(DataError):
        prepare(app,cube,reference_id=token)
    assert not summary(s,[cube])['operation']
    assert prepare(app,cube,image_label_id=pp)['status']=='ready'
    assert s.read(cube)['candidates'][0]['draft_label_id']==pp
    plan=summary(s,[cube])
    assert plan['operation'],plan
    outcome=submit(s,[cube],plan)
    assert 'saved' in outcome[0],outcome


def test_unrelated_batch_never_publishes(proposal):
    from backend.database import connect_database
    from spectrumagent.annotation.engines.sam import packed, unpacked
    s,ids,_,_=proposal
    with connect_database(s.paths.database) as db:
        ref,payload=db.execute('select ref,payload from annotation_preparation').fetchone()
    request=save.Selection(cube_ids=ids,include_suggestions=True,batch_ref=ref)
    assert save.summary(s,ids[0],request)['operation']
    batch=unpacked(payload)
    batch['items'][0]['auto_job_ref']=batch['items'][1]['auto_job_ref']
    with connect_database(s.paths.database) as db:
        db.execute('update annotation_preparation set payload=? where ref=?',(packed(batch),ref))
    result=save.summary(s,ids[0],request)
    assert not result['operation'] and result['items'][0]['issues']


def test_failed_final_transaction_restores_pending_and_can_retry(proposal, monkeypatch):
    s,ids,_,_=proposal
    target=ids[:1]
    initial=files(s)
    before=s.read(ids[0])
    plan=summary(s,target)
    def fail(*args,**kwargs):
        raise OSError('rollback the final transaction')
    with monkeypatch.context() as patch:
        patch.setattr(save,'finish',fail)
        failed=submit(s,target,plan)
        assert 'error' in failed[0]
    assert files(s)==initial
    assert s.read(ids[0])==before and not s.sessions.drafts.get(ids[0])
    assert submit(s,target,plan)==failed
    assert 'saved' in submit(s,target,summary(s,target))[0]
    assert not s.sessions.drafts.get(ids[1]) and not summary(s,target)['operation']


def test_batch_preview_skips_saved_source_without_granting_a_ticket(proposal, auto, monkeypatch):
    s, ids, _, _ = proposal
    first, second = ids
    assert submit(s, [first], summary(s, [first]))[0]['saved']
    batch = auto[1].state.annotation_preparation.read(first)['job_ref']
    original = s.sam.superpixels.source_identity
    def check_source(cube, **kwargs):
        assert cube != first
        return original(cube, **kwargs)
    monkeypatch.setattr(s.sam.superpixels, 'source_identity', check_source)
    result = save.summary(s, second, save.Selection(cube_ids=ids, include_suggestions=True, batch_ref=batch))
    assert not result['operation']
    assert result['items'][0]['issues'] == ['当前结果已保存']
    assert not result['items'][1]['issues']
    narrowed = save.summary(s, second, save.Selection(cube_ids=ids, include_suggestions=True,
                            batch_ref=batch, narrow_to_ready=True))
    assert narrowed['operation'] and [i['cube_id'] for i in narrowed['items']] == [second]
    blocked = save.summary(s, first, save.Selection(cube_ids=ids, include_suggestions=True,
                           batch_ref=batch, narrow_to_ready=True))
    assert not blocked['operation'] and len(blocked['items']) == 2
    subset = save.summary(s, second, save.Selection(cube_ids=[second], include_suggestions=True, batch_ref=batch))
    assert subset['operation']
    assert submit(s, [second], narrowed)[0]['saved']
