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
