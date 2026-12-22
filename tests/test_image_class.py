"""New annotation contract. Exercise actual persistence and publication with synthetic masks."""
import json
import numpy as np
import pytest
from pydantic import ValidationError

from backend.database import connect_database
from test_annotation_auto import auto, scene, workspace, start, wait
from test_annotation_prefill import summary, submit, proposal
from spectrumagent.annotation.automatic import AutoStart, AutoReview
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.annotation.review import Decision, decide
from spectrumagent.annotation.image_class import eligible
from spectrumagent.data import DataError


def other(s, label):
    return LabelStore(s.paths.database).add(SimpleLabelRequest(
        project_id=label['project_id'], name='PE', color_hex='#00abdd'))


def test_manual_atomic_change_undo_and_history(auto):
    service, _, _, cube, pp, _ = auto
    pe = other(service, pp)
    sessions = service.sessions
    mask = np.zeros((12,18), bool)
    for x in (0,10):
        mask[:] = False
        mask[2:7,x:x+4] = True
        sessions.edit(cube, mask, action='confirm', label_id=pp['id'])
    before = sessions.drafts.get(cube)
    with pytest.raises(DataError):
        sessions.edit(cube, mask, action='confirm', label_id=pe['id'])
    with pytest.raises(DataError):
        sessions.drafts.patch(cube,'r-0001',before['revision'],{'class_code':pe['code']})
    assert sessions.drafts.get(cube) == before
    saved = sessions.save(cube)
    with connect_database(service.paths.database) as db:
        assert eligible(db,cube)
    sessions.reclassify(cube,before['revision'],pe['id'],pp['id'])
    sessions.undo(cube)
    assert sessions.drafts.get(cube)['document'] == before['document']
    sessions.reclassify(cube,sessions._state(cube).revision,pe['id'],pp['id'])
    sessions.save(cube)
    snap = sessions.read_version(saved['id'])
    assert [r['geometry'] for r in snap['document']['regions']] == [r['geometry'] for r in before['document']['regions']]
    assert {snap['label_index'][str(r['class_index'])] for r in snap['document']['regions']} == {pe['id']}
    with connect_database(service.paths.database) as db:
        assert db.execute('SELECT label_id FROM sample_label WHERE cube_id=?',(cube,)).fetchall() == [(pe['id'],)]
        old = before['document']
        old['regions'][1]['class_index'] = next(c['index'] for c in old['classes'] if c['code']==pe['code'])
        db.execute('UPDATE annotation_draft SET document_json=? WHERE cube_id=?',(json.dumps(old),cube))
        assert not eligible(db,cube)
    stale = sessions.drafts.get(cube)
    sessions.working(cube)
    with pytest.raises(DataError):
        sessions.save(cube)
    with pytest.raises(DataError):
        sessions.drafts.replace(cube,before['document'],stale['revision'])
    assert sessions.drafts.get(cube)==stale


def test_auto_image_target_split_undo_and_save(auto):
    s, _, _, cube, pp, _ = auto
    pe = other(s,pp)
    with pytest.raises(DataError):
        start(s,cube,image_label_id=None)
    with pytest.raises(ValidationError):
        AutoStart(revision=0,view={'bands':[1,2,3]},model_id='old')
    ref = start(s,cube,image_label_id=pp['id'])
    job = wait(s,cube,ref)
    assert job['status']=='ready', job
    assert [c['draft_label_id'] for c in job['candidates']]==[pp['id']]*2
    c = job['candidates'][0]['candidate_ref']
    with pytest.raises(ValidationError):
        AutoReview(job_ref=ref,candidate_ref=c,revision=0,action='accept',label_id=pe['id'])
    s.review(cube,AutoReview(job_ref=ref,candidate_ref=c,revision=0,action='split'))
    assert [r['draft_label_id'] for r in s.read(cube)['candidates'] if r.get('parent_ref')]==[pp['id']]*2
    s.sessions.undo(cube)
    for item in s.read(cube)['candidates']:
        s.review(cube, AutoReview(job_ref=ref,candidate_ref=item['candidate_ref'],
                                 revision=s.sessions._state(cube).revision,action='accept'))
    def check():
        decide(s,cube,Decision(job_ref=ref,revision=s.sessions._state(cube).revision,action='checked'))
        return summary(s,[cube])
    old = check()
    assert old['operation'], old
    s.sessions.reclassify(cube,s.sessions._state(cube).revision,pe['id'],pp['id'])
    assert 'error' in submit(s,[cube],old)[0]
    plan = check()
    assert plan['operation'], plan
    result = submit(s,[cube],plan)
    assert 'saved' in result[0], result
    assert submit(s,[cube],plan)==result
    with connect_database(s.paths.database) as db:
        assert eligible(db,cube)


def test_folder_batch_can_save_two_distinct_image_classes(proposal):
    s,ids,_,_=proposal
    plan=summary(s,ids)
    assert plan['operation'],plan
    assert len({r['image_class']['label_id'] for r in plan['items']})==2
    results=submit(s,ids,plan)
    assert all('saved' in r for r in results),results


def test_saved_legacy_is_exportable_and_never_a_new_training_input(auto):
    from hashlib import sha256
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from spectrumagent.experiments.workspace_training import confirmed_cube_ids, prepare
    s, app, identity, cube, pp, _ = auto
    pe = other(s,pp)
    for left in (2,11):
        mask = np.zeros((12,18),bool)
        mask[2:7,left:left+4] = True
        s.sessions.edit(cube, mask, action='confirm', label_id=pp['id'])
    version = s.sessions.save(cube)['id']
    snap = s.sessions.read_version(version)
    doc, pixels = snap['document'], snap['label_map']
    i = next(int(k) for k,v in snap['label_index'].items() if v==pe['id'])
    doc['regions'][1]['class_index'] = i
    pixels[mask] = i
    raw = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',',':'))
    with connect_database(s.paths.database) as db:
        assert cube in confirmed_cube_ids(db)
        path = s.paths.snapshots / db.execute('SELECT snapshot_ref FROM annotation_version WHERE id=?',(version,)).fetchone()[0]
        (path/'annotation.json').write_text(raw,encoding='utf8')
        np.savez_compressed(path/'label_map.npz',label_map=pixels)
        db.execute('UPDATE annotation SET pixel_count=20 WHERE version_id=?',(version,))
        db.execute("""INSERT INTO annotation(id,cube_id,version_id,granularity,label_id,geometry,pixel_count,source,created_at)
                      SELECT ?,cube_id,version_id,granularity,?,geometry,20,source,created_at
                      FROM annotation WHERE version_id=?""",(str(uuid4()), pe['id'], version))
        db.execute('UPDATE annotation_draft SET document_json=? WHERE cube_id=?',(raw,cube))
        db.execute('UPDATE annotation_confirmation_state SET document_sha256=? WHERE cube_id=?',
                   (sha256(raw.encode()).hexdigest(),cube))
        assert cube not in confirmed_cube_ids(db)
        from spectrumagent.annotation.overview import _rows
        status, _ = next(_rows(db,[cube]))
        assert status['status']=='read_only' and not status['needs_review']
    original = {p:p.read_bytes() for p in path.iterdir() if p.is_file()}
    prefix = f'/api/v1/datasets/{cube}/annotations/'
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as client:
        assert client.get(prefix+'working').json()['image_class']['read_only']
        response = client.post(prefix+'export',json={'format':'npz','annotation_version_id':version})
        assert response.status_code==200, response.text
    with pytest.raises(DataError):
        prepare(app.state.agent_tools.experiment_dialogue,s.registry,s.sessions,str(uuid4()),[cube])
    with pytest.raises(DataError):
        s.sessions.assign_samples(pp['project_id'], [cube], pp['id'], 'manual')
    with pytest.raises(DataError):
        s.sessions.save(cube)
    assert s.sessions.read_version(version)['document']==doc
    assert all(p.read_bytes()==data for p,data in original.items())


def test_reclassify_only_sample_requires_matching_previous_and_save(auto):
    from fastapi.testclient import TestClient
    s, app, identity, cube, pp, _ = auto
    pe = other(s,pp)
    s.sessions.assign_samples(pp['project_id'],[cube],pp['id'],'manual')
    prefix = f'/api/v1/datasets/{cube}/annotations/'
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as client:
        view = client.get(prefix+'working').json()
        assert view['image_class']['label_id']==pp['id']
        change = dict(revision=view['draft_revision'],previous=None,label_id=pe['id'])
        assert client.post(prefix+'image-class',json=change).status_code==409
        change['previous']=pp['id']
        response = client.post(prefix+'image-class',json=change)
        assert response.status_code==200, response.text
        assert response.json()['image_class']['label_id']==pe['id']
        assert client.post(prefix+'image-class',json=change).status_code==409
        original = response.json()['draft_revision']
        back = dict(revision=original,previous=pe['id'],label_id=pp['id'])
        assert client.post(prefix+'image-class',json=back).json()['image_class']['label_id']==pp['id']
        assert client.post(prefix+'undo').json()['image_class']['label_id']==pe['id']
        mask = np.zeros((12,18),bool)
        mask[2:8,3:9]=True
        s.sessions.edit(cube,mask,action='confirm',label_id=pe['id'])
        assert client.post(prefix+'undo').json()['image_class']['label_id']==pe['id']
        assert client.post(prefix+'undo').json()['image_class']['label_id']==pp['id']
    with connect_database(s.paths.database) as db:
        assert db.execute('SELECT label_id FROM sample_label WHERE cube_id=?',(cube,)).fetchall()==[(pp['id'],)]


def test_agent_freezes_explicit_class_before_segmentation(auto, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4
    from spectrumagent.agent import automatic_dialogue as dialogue
    from test_annotation_preparation import wait as completed
    s, app, _, cube, pp, _ = auto
    prep = app.state.annotation_preparation
    monkeypatch.setattr(s.sam,'status',lambda:dict(available=True))
    turn = SimpleNamespace(text='整批标为 PP', sid=str(uuid4()), service=SimpleNamespace(preparation=prep),
                           machine=SimpleNamespace(tools=SimpleNamespace(work=False)), views={}, check=lambda:None)
    rows = [dict(cube_id=cube, status='new', available=True)]
    with pytest.raises(ValidationError):
        dialogue.PlanIntent(model_id='old')
    with pytest.raises(DataError):
        dialogue.configuration(turn,dialogue.PlanIntent(image_class='PE'),None)
    config = dialogue.configuration(turn,dialogue.PlanIntent(image_class='PP',minimum=4),None)
    with connect_database(s.paths.database) as db:
        report, req = dialogue.build(turn, db, config, rows, str(uuid4()))
    assert req and req.sam.image_label_id==pp['id'] and not req.single_object, report
    assert s.sessions.drafts.get(cube) is None
    job = completed(prep, cube, prep.start(cube,req)['job_ref'])
    assert job['ready_count']==1, job
    assert {c['draft_label_id'] for c in s.read(cube)['candidates']}=={pp['id']}
    assert wait(s,cube,start(s,cube,resegment=True,image_label_id=None))['image_label_id']==pp['id']


def test_merge_exact_union_requires_review_and_is_reversible(auto):
    from spectrumagent.annotation.raster import decode_rle
    s,_,_,cube,label,_=auto
    ref=start(s,cube)
    before=wait(s,cube,ref)['candidates']
    refs=[c['candidate_ref'] for c in before]
    raw=s._load(cube)['candidates']
    masks=[decode_rle(c['rows'],(12,18)) for c in raw]
    def decision(action, candidates):
        return decide(s,cube,Decision(job_ref=ref,revision=s.read(cube)['current_revision'],
                                      action=action,candidates=candidates))
    for selection in (refs[:1],refs[:1]*2):
        with pytest.raises(DataError):
            decision('merge',selection)
    decision('merge',refs)
    merged=s.read(cube)['candidates'][-1]
    assert merged['draft_label_id']==label['id'] and not merged['batch_allowed']
    assert not summary(s,[cube])['operation']
    with pytest.raises(DataError):
        decision('adopt',[merged['candidate_ref']])
    s.sessions.undo(cube)
    assert s.read(cube)['candidates']==before
    decision('merge',refs)
    merged=s.read(cube)['candidates'][-1]
    s.review(cube,AutoReview(job_ref=ref,revision=s.read(cube)['current_revision'],
                             action='accept',candidate_ref=merged['candidate_ref']))
    decision('checked',[])
    result=submit(s,[cube],summary(s,[cube]))[0]
    assert result['saved'],result
    region,=s.sessions.drafts.get(cube)['document']['regions']
    assert region['provenance']['merged_from']==refs
    np.testing.assert_array_equal(decode_rle(region['geometry']['rows'],(12,18)),masks[0]|masks[1])


@pytest.mark.parametrize('ancestor',['mixed','混装样品','背景','PP+PE'])
def test_directory_mapping_needs_manual_choice_under_ambiguous_parent(ancestor):
    from spectrumagent.annotation.mapping import Item, MappingPlan, Override, compile_rows
    item = Item('cube', f'root/{ancestor}/PP', (ancestor,'PP'), 'a', 'group', 'file')

    def mapped(*overrides):
        rows, _, _ = compile_rows([item], MappingPlan(overrides=list(overrides)), None, [], {}, basis='')
        return rows[0]

    assert mapped()['status']=='uncertain'
    assert mapped(Override(ref='group', name='PP'))['status']=='uncertain'
    confirmed = mapped(Override(ref='file', name='PP'))
    assert confirmed['status']=='mapped' and confirmed['manual'] and confirmed['name']=='PP'
