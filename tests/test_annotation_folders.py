"""Folder scope, association ownership and explicit L2 review, in isolated projects."""
from pathlib import Path
import json

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi
from backend.database import connect_database
from spectrumagent.annotation.labels import (LabelStore, CustomRequest, SimpleLabelRequest,
    ImportTreeScope, ImportTreeApply, FolderUndo)
from spectrumagent.annotation import folders
from spectrumagent.data import DataError
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from test_annotation_refresh import auto, scene, workspace, prepare, model, act, ticket, submit, reopen, files, swap


def add(s, root, name, data):
    path = root/name
    path.parent.mkdir(parents=True, exist_ok=True)
    envi.save_image(str(path), data, ext='.dat')
    return str(s.registry.import_path(str(path)).datasets[0].id)


@pytest.fixture
def case(auto, tmp_path):
    s, app, identity, other, pp, data = auto
    root = tmp_path/'source'
    cube = add(s, root, '训练集/批次A/PP/001.hdr', data)
    args = dict(project_id=pp['project_id'], root=str(root), cube_ids=[cube])
    return LabelStore(s.paths.database), args, cube


def plan(store, args, **kwargs):
    scope = ImportTreeScope(**(args | kwargs))
    result = store.import_tree(scope)
    return result, ImportTreeApply(**scope.model_dump(), preview_token=result['preview_token'])


def test_preview_selection_http(case, auto):
    store, args, cube = case
    s, app, identity, other, pp, data = auto
    add(s, Path(args['root']), '训练集/批次A/PP/002.hdr', data)
    prefix = '/api/v1/labels/import-tree/'
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        assert str(Path(args['root'])) in api.post(prefix+'context',json={'project_id':args['project_id']}).json()['roots']
        preview = api.post(prefix+'preview',json=args).json()
        assert preview['depth'] == 3 and preview['matched'] == 1
        row, = preview['candidates']
        assert row['label_id'] == pp['id'] and row['sample_count'] == 1
        assert not s.sessions.sample_labels()
        body = dict(args, preview_token=preview['preview_token'])
        for invalid in (dict(cube_ids=[]),dict(cube_ids=[other]),dict(depth=1),dict(mode='prefill'),
                        dict(project_id='other'),dict(rules=[dict(directory=row['directory'],exclude=True)])):
            assert not api.post(prefix+'apply',json=body|invalid).is_success
        assert not api.post(prefix+'apply',json=args).is_success
        legacy=api.post(prefix+'apply',json=dict(args,candidates=preview['candidates']))
        assert not legacy.is_success and '重新预览' in legacy.text
        assert not s.sessions.sample_labels()
        result = api.post(prefix+'apply',json=body).json()
        assert result['created_labels'] == 0 and result['created_samples'] == 1
        assert api.post(prefix+'apply',json=body).json()==result
        assert list(s.sessions.sample_labels()) == [cube]
        response = api.get('/api/v1/sample-labels',params={'project_id':args['project_id']})
        assert response.json()[cube][0]['id']==pp['id']
        assert s.sessions.drafts.get(cube) is None and not files(s)
        undo = dict(project_id=args['project_id'],batch_id=result['batch_id'])
        assert api.post(prefix+'undo',json=undo).json()['removed']==1
        assert not s.sessions.sample_labels()
        assert not api.post(prefix+'apply',json=body).is_success

def prefill(store, args, **rule):
    return plan(store,args,mode='prefill', rules=[dict(directory='训练集/批次A/PP',same_class=True,**rule)])[1]


def run_folder(app, cube, receipt):
    from test_annotation_quick import run
    job = run(app, [cube], receipt)
    assert job['ready_count']==1, job
    return app.state.automatic_annotation.read(cube)


def accept(s,cube,proposal):
    assert proposal['label_id']==s.read(cube)['image_label_id']
    return act(s,cube,'accept',0)


def test_folder_review_and_persistence(case,auto,workspace):
    store,args,cube=case
    s,app,_,_,pp,_=auto
    batch=store.apply_tree(prefill(store,args))
    before=run_folder(app,cube,batch)
    assert not files(s)
    s,app=reopen(workspace)
    info=s.read(cube)['folder_check']
    assert info['label_id']==pp['id'] and info['batch_id']==batch['batch_id']
    assert s.read(cube)['candidates']==before['candidates']
    accept(s,cube,info)
    s.sessions.undo(cube)
    assert s.read(cube)['candidates'][0]['status']=='pending'
    accept(s,cube,s.read(cube)['folder_check'])
    act(s,cube,'reject',1)
    act(s,cube,'checked')
    op=ticket(s,cube)
    assert not files(s)
    with connect_database(s.paths.database) as db:
        assert cube not in confirmed_cube_ids(db)
    assert submit(s,cube,op)['results'][0]['saved']
    saved=files(s)
    region=json.loads(next(data for p,(_,data) in saved.items() if p.name=='annotation.json'))['regions'][0]
    assert region['source']=='folder' and region['provenance']['expected_folder']['batch_id']==batch['batch_id']
    assert region['provenance']['choice']=='image'
    assert folders.undo(store,FolderUndo(project_id=pp['project_id'],batch_id=batch['batch_id']))['removed']==0
    with connect_database(s.paths.database) as db:
        assert cube in confirmed_cube_ids(db)
    with pytest.raises(DataError):
        store.apply_tree(plan(store,args,rules=[dict(directory=info['directory'],name='新材料')])[1])
    s.sessions.working(cube)
    with connect_database(s.paths.database) as db:
        assert cube in confirmed_cube_ids(db)
    assert files(s)==saved


def test_conflict_replay_mapping_and_undo(case,auto,monkeypatch):
    store,args,cube=case
    s,app,_,_,pp,_=auto
    other = store.add(SimpleLabelRequest(project_id=pp['project_id'],name='PE',color_hex='#2266aa'))
    prepare(app,cube,image_label_id=other['id'])
    original=s._load(cube)
    with pytest.raises(DataError):
        store.apply_tree(prefill(store,args))
    assert not s.sessions.sample_labels()
    assert s._load(cube)==original
    candidate = s.read(cube)['candidates'][0]
    assert candidate['draft_label_id']==other['id'] and 'recommendation' not in candidate
    with pytest.raises(DataError):
        s.sessions.assign_samples(pp['project_id'],[cube],pp['id'],'manual')
    assert s._load(cube)['job_ref']==original['job_ref'] and not files(s)


@pytest.mark.parametrize('change',['source','replacement','label','delete'])
def test_stale_plan(case,auto,change):
    store,args,cube=case
    s,_,_,other,pp,data=auto
    _,request=plan(store,args)
    if change=='source':
        path=Path(args['root'])/'训练集/批次A/PP/001.dat'
        import os
        before=path.stat()
        path.write_bytes(bytes([1])+path.read_bytes()[1:])
        os.utime(path,ns=(before.st_atime_ns,before.st_mtime_ns))
    elif change=='replacement':
        with connect_database(s.paths.database) as db:
            db.execute('UPDATE dataset_registry SET payload=(SELECT payload FROM dataset_registry WHERE id=?) WHERE id=?',(other,cube))
    elif change=='label':
        store.update(pp['id'],name='别名')
    else:
        store.delete(pp['id'],confirm=True)
    with pytest.raises(DataError):
        store.apply_tree(request)
    assert not s.sessions.sample_labels() and not files(s)

def test_one_index_per_preview_and_apply_100_choose_5(case,auto,monkeypatch):
    store,args,cube=case
    s,_,_,_,pp,data=auto
    from uuid import uuid4
    # One registered image per file, with the registry payload of the fixture.
    with connect_database(store.database) as db:
        template=json.loads(db.execute('SELECT payload FROM dataset_registry WHERE id=?',(cube,)).fetchone()[0])
        ids=[cube]
        for n in range(2,101):
            item=str(uuid4())
            path=Path(template['header_path']).with_name(f'{n:03d}.hdr')
            envi.save_image(str(path),data,ext='.dat')
            payload=dict(template,header_path=str(path),data_path=str(path.with_suffix('.dat')),id=item)
            db.execute('INSERT INTO dataset_registry(id,header_key,raw,payload,project_id) VALUES (?,?,0,?,?)',
                       (item,str(path).lower(),json.dumps(payload),pp['project_id']))
            ids.append(item)
    selected=ids[::20]
    queries=[]
    with connect_database(store.database) as db:
        db.set_trace_callback(queries.append)
        result,*_=folders.scan(store,db,ImportTreeScope(**(args|dict(cube_ids=selected))))
        assert result['matched']==5
    assert len([q for q in queries if 'FROM dataset_registry WHERE project_id' in q])==1
    req=plan(store,args,cube_ids=selected)[1]
    assert store.apply_tree(req)['created_samples']==5
    with connect_database(store.database) as db:
        assert {r[0] for r in db.execute('SELECT cube_id FROM sample_label')}==set(selected)


def test_chinese_multiple_folders_and_exclusion(case,auto):
    store,args,cube=case
    s,_,_,_,pp,data=auto
    base=Path(args['root'])
    (base/'空目录').mkdir()
    extra=[add(s,base,path,data) for path in ('材料甲/实物01/x.hdr','材料甲/实物02/y.hdr',
                                              '混合/q.hdr','2026-12-14/d.hdr',' pp/z.hdr')]
    rules=[dict(directory='训练集/批次A/PP',exclude=True)]
    preview,request=plan(store,args,depth=1,cube_ids=[cube,*extra],rules=rules)
    rows={r['directory']:r for r in preview['candidates']}
    assert rows['空目录']['reason'] and rows['混合']['reason'] and rows['2026-12-14']['reason']
    assert rows[' pp']['label_id']==pp['id']
    assert preview['matched']==3 and not s.sessions.sample_labels()
    receipt=store.apply_tree(request)
    assert receipt['created_labels']==1 and receipt['created_samples']==3
    assigned=s.sessions.sample_labels()
    assert assigned[extra[0]][0]['name']=='材料甲' and assigned[extra[0]][0]['id']==assigned[extra[1]][0]['id']
    assert cube not in assigned
    _,again=plan(store,args,depth=1,cube_ids=[cube,*extra],rules=rules)
    assert store.apply_tree(again)['created_samples']==0
    ambiguous,_=plan(store,args,cube_ids=[extra[2]],mode='prefill',
             rules=[dict(directory='混合',label_id=pp['id'],same_class=True)])
    assert not ambiguous['matched'] and not ambiguous['candidates'][0]['same_class']
    assert extra[2] not in assigned
    assert not files(s)


def test_name_code_conflict_and_project_guard(case, auto):
    store,args,cube=case
    s,_,_,_,pp,_=auto
    other=store.add(CustomRequest(project_id=pp['project_id'],code='PP',name='异名',
                                   tree_path='材料',color_hex='#778899'))
    result,req=plan(store,args)
    assert result['candidates'][0]['conflict']
    with pytest.raises(DataError):
        store.apply_tree(req)
    _,req=plan(store,args,rules=[dict(directory='训练集/批次A/PP',label_id=other['id'])])
    assert store.apply_tree(req)['created_samples']==1
    assert s.sessions.sample_labels()[cube][0]['id']==other['id']
    from spectrumagent.projects import Projects
    projects=Projects(store.database)
    other_project=projects.create('其他项目')['id']
    projects.select(other_project)
    with pytest.raises(DataError):
        store.apply_tree(req)
    with pytest.raises(DataError):
        plan(store,args,project_id=other_project)
    assert not files(s)


@pytest.mark.parametrize('change',['reinsert','merge','subsequent','manual','unchanged'])
def test_batch_undo_identity(case,auto,workspace,change):
    store,args,cube=case
    s,_,_,_,pp,_=auto
    if change=='manual':
        s.sessions.assign_samples(pp['project_id'],[cube],pp['id'],'manual')
    batch=store.apply_tree(plan(store,args)[1])
    if change=='reinsert':
        with connect_database(store.database) as db:
            row=db.execute('SELECT * FROM sample_label WHERE cube_id=?',(cube,)).fetchone()
            db.execute('DELETE FROM sample_label WHERE cube_id=?',(cube,))
            db.execute('INSERT INTO sample_label VALUES (?,?,?,?,?)',row)
    elif change=='merge':
        other=store.add(SimpleLabelRequest(project_id=pp['project_id'],name='另一个',color_hex='#334455'))
        store.merge(pp['id'],other['id'])
    elif change=='subsequent':
        store.apply_tree(plan(store,args)[1])
    s,_=reopen(workspace)
    store=LabelStore(s.paths.database)
    undo=FolderUndo(project_id=pp['project_id'],batch_id=batch['batch_id'])
    result=folders.undo(store,undo)
    assert result==folders.undo(store,undo)
    assert result['removed']==int(change=='unchanged')
    assert bool(result['skipped']) == (change!='unchanged')
    assert (cube in s.sessions.sample_labels()) == (change!='unchanged')
    assert not files(s)


def test_assistant_uses_identical_scope_and_ticket(case,auto):
    store,args,cube=case
    s,app,_,other,_,_=auto
    from spectrumagent.agent.tools import ToolRegistry
    from spectrumagent.agent.tools.interactive import register_interactive
    for action in ('labels.tree_preview','labels.tree_apply'):
        with pytest.raises(DataError) as e:
            app.state.agent_tools.invoke(action,args)
        assert e.value.code=='TOOL_NOT_FOUND'
    # The retired assistant write entry must stay closed. Exercise the signed
    # request through the same service used by the authorized workbench.
    with pytest.raises(ValueError, match='retired tool'):
        register_interactive(ToolRegistry(),database=s.paths.database)
    result=store.import_tree(ImportTreeScope(**args,depth=3))
    assert result['matched']==1
    request=dict(args,depth=3,preview_token=result['preview_token'])
    with pytest.raises(DataError):
        store.apply_tree(ImportTreeApply(**(request|dict(cube_ids=[other]))))
    assert not s.sessions.sample_labels()
    assert store.apply_tree(ImportTreeApply(**request))['created_samples']==1
    assert list(s.sessions.sample_labels())==[cube] and not files(s)


def test_manual_and_split_protection(case,auto):
    store,args,cube=case
    s,app,_,_,pp,_=auto
    prepare(app,cube)
    act(s,cube,'split',0,axis='x',position=50)
    act(s,cube,'trim',1)
    before=s._load(cube)
    store.apply_tree(prefill(store,args))
    assert before==s._load(cube)
    assert all(not c.get('folder',{}).get('token') for c in s.read(cube)['candidates'])
    assert not files(s)


def test_rollback_after_first_insert(case,auto,monkeypatch):
    store,args,cube=case
    s,_,_,_,pp,data=auto
    extra=add(s,Path(args['root']),'B/2.hdr',data)
    _,req=plan(store,args,depth=1,cube_ids=[cube,extra],rules=[dict(directory='训练集/批次A/PP',name='A')])
    original=folders.insert_label
    def fail(db,request,**kw):
        if request.name=='A':
            raise OSError('simulated storage failure')
        return original(db,request,**kw)
    monkeypatch.setattr(folders,'insert_label',fail)
    with pytest.raises(OSError):
        store.apply_tree(req)
    assert not s.sessions.sample_labels()
    assert [l['name'] for l in folders.context(store,args['project_id'])['labels']]==['PP']
    assert not folders.context(store,args['project_id'])['batches']

def test_real_relink_requires_new_preview(case,auto,tmp_path):
    from spectrumagent.api.relink import RelinkRequest,relink_sources
    store,args,cube=case
    s,app,_,_,pp,data=auto
    prior=run_folder(app,cube,store.apply_tree(prefill(store,args)))['folder_check']
    _,pending=plan(store,args)
    old=Path(args['root'])/'训练集/批次A/PP'
    moved=Path(args['root'])/'训练集/批次A/PE'
    old.rename(moved)
    req=RelinkRequest(project_id=pp['project_id'],cube_ids=[cube],path=str(moved/'001.hdr'),directory=False)
    draft=relink_sources(s.registry,req)
    assert not draft['applied']
    result=relink_sources(s.registry,req.model_copy(update=dict(preview_token=draft['preview_token'],accept_partial=True)))
    assert result['applied']
    assert s.read(cube)['needs_refresh']
    with pytest.raises(DataError):
        accept(s,cube,prior)
    with pytest.raises(DataError):
        store.apply_tree(pending)
    result,_=plan(store,args)
    change,=result['changes']
    assert change['before']!=change['after'] and change['previous_label']=='PP' and change['next_label']=='PE'
    assert s.sessions.sample_labels()[cube][0]['id']==pp['id'] and not files(s)


def test_ambiguous_parent_is_skipped_and_flat_background_never_publishes(case,auto):
    store,args,cube=case
    s,app,_,_,pp,data=auto
    root=Path(args['root'])
    mixed=add(s,root,'混合/PP/组合.hdr',data)
    flat=add(s,root,'训练集/批次A/PP/纯背景.hdr',np.ones_like(data))
    result,req=plan(store,args,cube_ids=[mixed,flat],depth=2,mode='prefill',rules=[
        dict(directory='训练集/批次A/PP',label_id=pp['id'],same_class=True)])
    assert result['matched']==1
    receipt=store.apply_tree(req)
    assert mixed not in s.sessions.sample_labels()
    assert s.read(mixed)['status']=='empty'
    assert receipt['created_samples']==1
    from test_annotation_quick import run
    outcome=run(app,[flat],receipt)
    assert outcome['processed_count']==1
    assert not s.sessions.drafts.get(flat)
    assert not files(s)


def test_old_tokens_after_class_change_and_rejection(case,auto):
    store,args,cube=case
    s,app,_,_,pp,data=auto
    proposal=run_folder(app,cube,store.apply_tree(prefill(store,args)))['folder_check']
    accept(s,cube,proposal)
    before=s._load(cube)
    with pytest.raises(DataError):
        store.apply_tree(prefill(store,args,name='新类'))
    other=store.add(SimpleLabelRequest(project_id=pp['project_id'],name='新类',color_hex='#557799'))
    s.sessions.reclassify(cube,s.read(cube)['current_revision'],other['id'],pp['id'])
    assert s.read(cube)['candidates'][0]['choice']=='reclassified'
    s.sessions.undo(cube)
    assert s._load(cube)['candidates'][0]==before['candidates'][0]
    s.sessions.undo(cube)
    from spectrumagent.annotation.automatic import AutoReview
    with pytest.raises(DataError):
        s.review(cube,AutoReview(job_ref=before['job_ref'], revision=before['base_revision'],
                             candidate_ref=before['candidates'][0]['candidate_ref'],action='accept'))
    act(s,cube,'reject',0)
    assert s.read(cube)['candidates'][0]['status']=='rejected' and not files(s)

def test_conflicting_sample_assignment_and_merge_preserve_original_link(case,auto):
    store,args,cube=case
    s,_,_,_,pp,_=auto
    batch=store.apply_tree(plan(store,args)[1])
    other=store.add(SimpleLabelRequest(project_id=pp['project_id'],name='独立人工标签',color_hex='#557799'))
    with pytest.raises(DataError):
        s.sessions.assign_samples(pp['project_id'],[cube],other['id'],'manual')
    assert len(s.sessions.sample_labels()[cube])==1
    store.merge(other['id'],pp['id'])
    undo=FolderUndo(project_id=pp['project_id'],batch_id=batch['batch_id'])
    assert s.sessions.sample_labels()[cube][0]['id']==pp['id']
    assert folders.undo(store,undo)['removed']==1
    assert cube not in s.sessions.sample_labels()


def test_no_unselected_root_members_or_legacy_preview(case,auto,tmp_path):
    from pydantic import ValidationError
    store,args,cube=case
    s,_,_,other,_,_=auto
    root=Path(args['root'])/'训练集'
    preview,req=plan(store,args,cube_ids=[cube,other],root=str(root))
    assert preview['matched']==1 and preview['skipped'][0]['cube_id']==other
    with pytest.raises(DataError):
        plan(store,args,root=str(tmp_path))
    with pytest.raises(ValidationError):
        ImportTreeScope(**(args|dict(cube_ids=[cube,cube])))
    with pytest.raises(DataError,match='重新预览'):
        ImportTreeApply(**args,candidates=preview['candidates'])
    with pytest.raises(DataError):
        store.apply_tree(req.model_copy(update={'root':args['root']}))
    assert not s.sessions.sample_labels()


def test_duplicate_normalized_labels_require_explicit_id(case,auto):
    store,args,cube=case
    s,_,_,_,pp,_=auto
    other=store.add(SimpleLabelRequest(project_id=pp['project_id'],name='ＰＰ',color_hex='#224466'))
    result,request=plan(store,args)
    assert result['candidates'][0]['conflict']
    with pytest.raises(DataError):
        store.apply_tree(request)
    _,req=plan(store,args,rules=[dict(directory='训练集/批次A/PP',label_id=pp['id'])])
    store.delete(pp['id'],confirm=True)
    with pytest.raises(DataError):
        store.apply_tree(req)
    assert not s.sessions.sample_labels()
    assert plan(store,args)[0]['candidates'][0]['label_id']==other['id']


def test_changed_label_invalidates_authorization_without_touching_geometry(case,auto):
    store,args,cube=case
    s,app,_,_,pp,_=auto
    original=run_folder(app,cube,store.apply_tree(prefill(store,args)))['folder_check']
    candidates=s._load(cube)['candidates']
    store.update(pp['id'],name='新名称')
    assert s.read(cube)['needs_refresh']
    assert s._load(cube)['candidates']==candidates
    with pytest.raises(DataError):
        accept(s,cube,original)
    assert not files(s)


def test_suggestion_does_not_survive_cache_loss_or_manual_overlap(case,auto):
    store,args,cube=case
    s,app,_,_,pp,_=auto
    suggestion=run_folder(app,cube,store.apply_tree(prefill(store,args)))['folder_check']
    mask=np.zeros((12,18),bool)
    mask[4,5]=True
    s.sessions.edit(cube,mask,action='confirm',label_id=pp['id'])
    assert not s.read(cube)['can_prefill']
    with pytest.raises(DataError):
        accept(s,cube,suggestion)
    s.sessions.undo(cube)
    with connect_database(store.database) as db:
        db.execute('DELETE FROM annotation_contour_cache WHERE cube_id=?',(cube,))
    with pytest.raises(DataError):
        accept(s,cube,suggestion)
    assert not files(s)

def test_folder_palette_then_discard_restores_exact_confirmed_draft(case,auto,workspace):
    store,args,cube=case
    s,app,_,_,pp,_=auto
    prepare(app,cube)
    act(s,cube,'accept',0)
    act(s,cube,'reject',1)
    act(s,cube,'checked')
    submit(s,cube,ticket(s,cube))
    original=s.sessions.drafts.get(cube)['document']
    saved=files(s)
    with pytest.raises(DataError):
        store.apply_tree(plan(store,args,rules=[dict(directory='训练集/批次A/PP',name='新材料')])[1])
    assert prepare(app,cube,resegment=True)['action']=='generated'
    s,app=reopen(workspace)
    act(s,cube,'discard')
    with connect_database(store.database) as db:
        assert cube in confirmed_cube_ids(db)
    assert s.sessions.drafts.get(cube)['document']==original and files(s)==saved

def test_prefill_requires_explicit_confirmation_per_directory(case,auto):
    store,args,cube=case
    s,app,_,_,pp,data=auto
    extra=add(s,Path(args['root']),'测试集/批次B/PP/2.hdr',data)
    args=dict(args,cube_ids=[cube,extra])
    preview,req=plan(store,args,mode='prefill')
    with pytest.raises(DataError):
        store.apply_tree(req)
    with pytest.raises(DataError):
        store.apply_tree(req.model_copy(update={'preview_token':prefill(store,args).preview_token}))
    assert not s.sessions.sample_labels()
    result=store.apply_tree(prefill(store,args))
    assert result['authorized']==1 and result['created_samples']==2
    from test_annotation_quick import run
    with pytest.raises(DataError):
        run(app,[cube,extra],result)
    assert s.read(extra)['status']=='empty'
    run_folder(app,cube,result)
    assert all(c['draft_label_id']==pp['id'] and c['status']=='pending' for c in s.read(cube)['candidates'])
    assert not files(s)


def test_direct_registered_siblings_only(auto, tmp_path, monkeypatch):
    s, _, _, _, pp, data = auto
    root = tmp_path/'plastics'
    ids = [add(s, root, name+'/a.hdr', data) for name in ('PE', 'PET')]
    (root/'private').mkdir()
    project = pp['project_id']
    store = LabelStore(s.paths.database)
    sources = folders.for_database(store.database).sources
    assert root not in sources and all(root/name in sources for name in ('PE', 'PET'))
    with connect_database(store.database) as db:
        scope = folders.quick_scope(db, project, dict.fromkeys(ids, 'new'))
    assert scope['root'] == str(root)
    monkeypatch.setattr(store, '_tree_directories', lambda *_: pytest.fail('不得枚举未登记父目录'))
    preview = store.import_tree(ImportTreeScope(**scope))
    assert preview['matched'] == 2
    assert {item['directory'] for item in preview['candidates']} == {'PE','PET'}
    assert root not in folders.for_database(store.database).sources
    for change in (dict(cube_ids=ids[:1]), dict(depth=2), dict(depth=None), dict(root=str(tmp_path))):
        with pytest.raises(DataError) as error:
            store.import_tree(ImportTreeScope(**(scope | change)))
        assert error.value.code == 'INVALID_LABEL'
        assert error.value.payload.context['fields'][0]['message'] == '根目录超出已登记数据根'

    # Simulate a missing source grant without modifying the persisted inventory.
    from types import SimpleNamespace
    monkeypatch.setattr(folders, 'for_database', lambda _: SimpleNamespace(sources={root/'PE'}))
    with connect_database(store.database) as db:
        assert folders.quick_scope(db, project, dict.fromkeys(ids, 'new')) is None
    with pytest.raises(DataError) as error:
        store.import_tree(ImportTreeScope(**scope))
    assert error.value.code == 'INVALID_LABEL'
