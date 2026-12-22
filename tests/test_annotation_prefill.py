"""A painted suggestion is never a manual decision or a publication."""
import base64
from io import BytesIO
import numpy as np
import pytest
from PIL import Image

from test_annotation_quick import auto, scene, workspace, add, scan, authorize, run, files
from test_annotation_references import library, freeze, prepare, draw
from test_annotation_publication import act
from spectrumagent.annotation import folders, confirmation as save
from spectrumagent.annotation.automatic import AutoPreview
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


def test_expand_from_cached_masks_keeps_review_and_restores_folder_prefill(auto, tmp_path, monkeypatch):
    from test_annotation_auto import wait
    from test_annotation_preparation import request, wait as wait_batch
    from spectrumagent.annotation.review import Decision, decide
    from spectrumagent.data import DataError

    s, app, _, _, pp, _ = auto
    data = np.zeros((80, 96, 8), dtype=np.float32)
    masks = []
    for i in range(135):
        y, x = divmod(i, 15)
        mask = np.zeros(data.shape[:2], bool)
        mask[2+y*7:8+y*7, 2+x*6:8+x*6] = True
        data[mask] = .9
        masks.append(dict(segmentation=mask, predicted_iou=.97, stability_score=.99))
    ids = [add(s, tmp_path/'source', name+'/scene.hdr', data) for name in ('pp','pe')]
    cube = ids[0]
    receipt = authorize(s, scan(s, ids)['folder_scope'])
    batch = app.state.annotation_preparation
    config = request(ids, points_per_side=16)
    config.folder_batch = receipt['batch_id']
    monkeypatch.setattr(s, '_masks', lambda *_: masks)
    result = wait_batch(batch, cube, batch.start(cube, config)['job_ref'])
    first = s.read(cube)
    assert first.get('expand_limit') == 512, result
    assert len(first['candidates']) == 128 and first['statistics']['unprocessed'] == 7
    assert not any(c.get('draft_label_id') for c in first['candidates'])
    monkeypatch.setattr(s, '_masks', lambda *_: pytest.fail('unexpected SAM search'))
    before = files(s)
    stale = Decision(job_ref=first['job_ref'], revision=first['current_revision'], action='expand_limit')
    act(s, cube, 'reject', 0, reason='非目标')
    assert s.read(cube)['has_review_edits']
    with pytest.raises(DataError):
        decide(s, cube, stale)
    queued = act(s, cube, 'expand_limit')
    assert queued['job_ref'] == first['job_ref']
    job = wait(s, cube, queued['job_ref'])
    assert not job['error'] and job['reused_contours'], job.get('error')
    assert job['statistics']['density'] == 16 and not job['statistics']['at_limit']
    assert len(job['candidates']) == 135 and 'expand_limit' not in job
    assert job['candidates'][0]['status'] == 'rejected'
    assert job['candidates'][0]['candidate_ref'] == first['candidates'][0]['candidate_ref']
    assert all(c.get('draft_label_id') == pp['id'] for c in job['candidates'][1:])
    assert files(s) == before and s.read(ids[1])['statistics']['at_limit']
    with pytest.raises(DataError):
        act(s, cube, 'expand_limit')
    s.sessions.undo(cube)
    assert len(s.read(cube)['candidates']) == 135

    # A lost cache must not implicitly launch a new search or discard the original job.
    from backend.database import connect_database
    with connect_database(s.paths.database) as db:
        db.execute('DELETE FROM annotation_contour_cache WHERE cube_id=?', (ids[1],))
    broken = s.read(ids[1])
    assert 'expand_limit' not in broken and '重新分割' in broken['needs_refresh']
    with pytest.raises(DataError):
        act(s, ids[1], 'expand_limit')
    assert s.read(ids[1])['candidates'] == broken['candidates']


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
        assert all(c['status']=='accepted' and c['choice']=='folder' for c in job['candidates'])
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


def test_confirm_reference_suggestions_once(library):
    s,app,_,cube,keys,pp,_=library
    token=freeze(s,cube,keys)
    assert prepare(app,cube,reference_id=token)['status']=='ready'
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
