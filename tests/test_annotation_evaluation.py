"""P2-F hand-built object accounting and isolated production replay."""
from time import monotonic, sleep
from threading import Event

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.annotation import evaluation_metrics as metrics
from spectrumagent.annotation.raster import encode_rle
from spectrumagent.annotation.evaluation import Evaluations, EvaluationRequest
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from spectrumagent.data import DataError
from test_annotation_standards import (auto, scene, workspace, library, standards, install, call,
                                       files, submit, ticket, act, prepare)
from test_annotation_references import draw, create, lib, call_project
from test_annotation_preparation import wait, request
from test_annotation_auto import masks


def candidate(mask):
    return dict(original_rows=encode_rle(mask))


def match(owner, preds, complete=True):
    obj = [dict(region=str(i), label='P') for i in range(owner.max())]
    return metrics.geometry(owner, obj, list(map(candidate, preds)), complete, owner < 0, lambda: None)


@pytest.mark.parametrize('complete,reason', [(False, 'unmarked'), (True, 'background')])
def test_partial_never_penalizes_unmarked(complete, reason):
    owner = np.zeros((6, 8), int)
    owner[:3] = 1
    rows = match(owner, [owner == 0], complete)
    assert rows[0]['issues'] == ['miss'] and rows[1]['issues'] == [reason]


def test_one_to_one_and_overlap_graph():
    owner = np.ones((6, 8), int)
    first = np.indices(owner.shape)[0] < 3
    rows = match(owner, [first, ~first])
    assert rows[0]['iou'] == .5 and rows[0]['issues'] == ['split']
    assert rows[1]['issues'] == ['extra']
    owner[first] = 2
    rows = match(owner, [owner > 0])
    assert sum(r['candidate'] is None for r in rows) == 1
    assert rows[-1]['issues'] == ['merge']
    assert len(match(owner, [])) == 2


def test_metric_denominators():
    rows = [dict(region=str(i), candidate=i, label=label, issues=[])
            for i, label in enumerate(['A','A','B','other','other'])]
    preds = [dict(label_id=k, agreement=1) for k in ['A','B',None,'B',None]]
    known = ['A','B']
    matches = metrics.score(rows, preds, known)
    rows.append(dict(region='miss', label='B', candidate=None, issues=['miss']))
    result = metrics.summarize([dict(status='done', rows=rows, count=5, complete=True, negative=False,
        excluded=2, methods={'archive':dict(predictions=preds, known=known, matches=matches)},
        effort=None, seconds=12), dict(status='failed')])
    method = result['methods']['archive']
    assert method['classes'] == [dict(label='A', tp=1, predicted=1, actual=2),
                                 dict(label='B', tp=0, predicted=2, actual=1)]
    assert result['geometry']['objects'] == 6 and result['geometry']['matched'] == 5
    assert result['excluded_images'] == 1 and result['effort']['per100_seconds'] == 1200
    c = method['counts']
    assert (c['wrong'], c['high_vote'], c['unknown_accept'], c['unknown_reject'], c['reject']) == (1,2,1,1,1)
    assert (c['correct'], c['offered'], c['matched'], c['manual']) == (1,3,5,2)
    assert metrics.summarize([])['effort']['per100_seconds'] is None


def publish(s, t, pp, pe):
    draw(s,t,pp,3)
    draw(s,t,pp,11)
    assert submit(s,t,ticket(s,t))['results'][0]['saved']


def snapshot(s):
    with lib.connect_database(s.paths.database) as db:
        tables = ['annotation_preparation','annotation_reference_round','annotation_reference_usage',
                  'annotation_save_item','annotation_confirmation_state','annotation_draft','annotation_version',
                  'annotation_review_open','annotation_auto_job','annotation_publication','annotation_contour_cache']
        return files(s), confirmed_cube_ids(db), {k:db.execute('SELECT * FROM '+k).fetchall() for k in tables}


def evaluation(s, t):
    e = Evaluations(s)
    def send(action, **kwargs):
        return e.request(t, EvaluationRequest(action=action, **kwargs))
    return send


def scope_for(send, t, **kwargs):
    row = send('catalog', cubes=[t])['images'][0]
    assert not row.get('issue'), row
    ids = [r['region_id'] for r in row['regions']]
    return dict(targets=[dict(cube=t, instances=ids, complete=True,
                 objects={k:'target-'+k for k in ids})],
                search=request([t]).sam.model_dump(mode='json'), **kwargs)


def finish(send, run):
    deadline = monotonic()+80
    while monotonic() < deadline:
        job = send('read', run=run)
        if job['status'] not in ('running','canceling'):
            return job
        sleep(.05)
    raise AssertionError('evaluation timeout')


def run_scope(send, scope):
    token = send('preview',scope=scope)['token']
    return finish(send,send('start',scope=scope,token=token)['run'])


def test_http_two_methods_readonly_restart(standards, workspace):
    s,app,identity,t,keys,pp,pe,path,manage,args = standards
    publish(s,t,pp,pe)
    version = install(manage,args)
    before = snapshot(s)
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as api:
        def send(action, **kw):
            resp = api.post(f'/api/v1/datasets/{t}/annotations/auto/evaluation',json=dict(action=action, **kw))
            assert resp.is_success, resp.text
            return resp.json()
        scope = scope_for(send,t,selected=keys,standard_id=version)
        report = run_scope(send,scope)
        assert report['status']=='completed' and report['detail']['status']=='done', report
        assert report['summary']['geometry']['matched']==2
        assert set(report['summary']['methods'])=={'project','external'}
        for method in report['summary']['methods'].values():
            assert (method['counts']['correct'], method['counts']['wrong'])==(1,1)
        assert send('locate',run=report['run'])['png_base64']
    app = create_app(workspace,EngineIdentity())
    s = app.state.automatic_annotation
    assert evaluation(s,t)('read')['run']==report['run']
    assert snapshot(s)==before


@pytest.mark.parametrize('no_target', [False, True])
def test_pure_background_and_zero_candidates(library, monkeypatch, no_target):
    s,app,_,t,keys,pp,pe = library
    if no_target:
        prepare(app,t)
        act(s,t,'reject',0)
        act(s,t,'non_target',1)
        act(s,t,'no_target')
    else:
        publish(s,t,pp,pe)
        monkeypatch.setattr(s,'_masks',lambda *a: [])
    before = snapshot(s)
    send = evaluation(s,t)
    result = run_scope(send,scope_for(send,t))
    g = result['summary']['geometry']
    if no_target:
        assert g['background']==2 and g['objects']==0
        assert result['summary']['effort']['rejected']==2
    else:
        assert g['zero']==1 and g['miss']==2
    assert snapshot(s)==before


@pytest.mark.parametrize('condition',['same_object','same_batch','cross_batch','duplicate','test_reference','missing','same_source'])
def test_group_guards(standards,condition,tmp_path):
    s,app,_,t,keys,pp,pe,path,manage,args = standards
    if condition=='same_source':
        t,_=create(s,tmp_path,'duplicate',.002)
    publish(s,t,pp,pe)
    send=evaluation(s,t)
    scope=scope_for(send,t,selected=keys)
    target=scope['targets'][0]
    a,b=target['instances']
    if condition=='same_object':
        target['objects'][a]='OBJ0'
    elif condition in ('same_batch','cross_batch'):
        scope['grouping']='batch'
        first=next(r for r in call(s,t)['rows'] if r['key']==keys[0])
        target['batches']={a:first['batch'],b:'different'}
        if condition=='cross_batch':
            target['objects'][b]=target['objects'][a]
    elif condition=='duplicate':
        scope['targets']*=2
    elif condition=='test_reference':
        sample=next(r for r in call(s,t)['rows'] if r['key']==keys[0])
        change={k:sample[k] for k in ('key','revision','object_id','batch')}
        call(s,t,'configure',changes=[dict(change,purpose='test',allowed=False)])
    elif condition=='missing':
        target['objects'].pop(a)
    before=snapshot(s)
    with pytest.raises(DataError):
        send('preview',scope=scope)
    assert snapshot(s)==before


def test_final_test_is_separate_and_never_learned(standards):
    s,app,_,t,keys,pp,pe,*_=standards
    publish(s,t,pp,pe)
    rows=[r for r in call(s,t)['rows'] if r['cube_id']==t]
    call(s,t,'configure',changes=[dict(key=r['key'],purpose='test',allowed=False,
        object_id='target-'+r['region_id'],batch='reserved') for r in rows])
    send=evaluation(s,t)
    scope=scope_for(send,t,selected=keys)
    before=snapshot(s)
    with pytest.raises(DataError):
        send('preview',scope=scope)
    result=run_scope(send,dict(scope,purpose='test'))
    assert result['summary']['geometry']['matched']==2
    assert snapshot(s)==before


@pytest.mark.parametrize('change',['csv','source','scope','consent','draft','parts'])
def test_stale_preview_rejected(standards,change):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    publish(s,t,pp,pe)
    send=evaluation(s,t)
    scope=scope_for(send,t,selected=keys,standard_id=install(manage,args))
    token=send('preview',scope=scope)['token']
    if change=='csv':
        path.write_bytes(path.read_bytes()+b'\n')
    elif change=='source':
        from pathlib import Path
        hdr=Path(s.registry.readable(t)[0].header_path)
        hdr.write_bytes(hdr.read_bytes()+b'\n')
    elif change=='scope':
        scope['targets'][0]['complete']=False
    elif change=='draft':
        draw(s,t,pp,2)
    elif change=='parts':
        part=s.paths.snapshots/t/'current'/'label_map.npz'
        part.write_bytes(part.read_bytes()+b'x')
    else:
        row=next(r for r in call(s,t)['rows'] if r['key']==keys[0])
        change={k:row[k] for k in ('key','revision','object_id','batch')}
        call(s,t,'configure',changes=[dict(change,purpose='exclude',allowed=False)])
    before=snapshot(s)
    with pytest.raises(DataError):
        send('start',scope=scope,token=token)
    assert snapshot(s)==before


def test_original_preparation_retry_and_draft_unchanged(standards,monkeypatch,tmp_path):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    a,_=create(s,tmp_path,'active',.01)
    b,_=create(s,tmp_path,'failed',.02)
    publish(s,t,pp,pe)
    manager=app.state.annotation_preparation
    install(manage,args)
    def segment(cube,*args):
        if cube==b:
            raise DataError('SIMULATED','first B')
        return masks()
    with monkeypatch.context() as m:
        m.setattr(s,'_masks',segment)
        parent=manager.start(a,request([a,b],image_label_id=pp))['job_ref']
        assert wait(manager,a,parent)['failed_count']==1
    act(s,a,'reject',1)
    draw(s,a,pp,3)
    before=snapshot(s)
    send=evaluation(s,t)
    assert send('catalog',cubes=[a])['images'][0]['issue']
    assert run_scope(send,scope_for(send,t,selected=keys))['detail']['count']==2
    assert snapshot(s)==before
    child=manager.retry(a,parent)['job_ref']
    assert wait(manager,a,child)['ready_count']==2
    assert s.read(a)['candidates'][1]['status']=='rejected'
    assert files(s)==before[0]


def test_stop_and_resume_readonly(library,monkeypatch,workspace):
    s,app,_,t,keys,pp,pe=library
    publish(s,t,pp,pe)
    entered,release=Event(),Event()
    def pause(cube,req,check,progress):
        entered.set()
        assert release.wait(30)
        check()
        return masks()
    monkeypatch.setattr(s,'_masks',pause)
    send=evaluation(s,t)
    scope=scope_for(send,t)
    token=send('preview',scope=scope)['token']
    before=snapshot(s)
    run=send('start',scope=scope,token=token)['run']
    try:
        assert entered.wait(20)
        with pytest.raises(DataError):
            send('start',scope=scope,token=token)
        send('cancel',run=run)
    finally:
        release.set()
    assert finish(send,run)['status']=='canceled'
    assert snapshot(s)==before
    with lib.connect_database(s.paths.database) as db:
        db.execute("UPDATE annotation_evaluation SET status='running' WHERE id=?",(run,))
    new=create_app(workspace,EngineIdentity()).state.automatic_annotation
    assert evaluation(new,t)('read',run=run)['status']=='interrupted'
    assert snapshot(new)==before


def test_per_image_failure_and_partial_subset(library,monkeypatch,tmp_path):
    s,app,_,t,keys,pp,pe=library
    b,_=create(s,tmp_path,'problem',.01)
    for cube in (t,b):
        publish(s,cube,pp,pe)
    def segment(cube,*args):
        if cube==b:
            raise DataError('SIMULATED','cannot segment B')
        return masks()
    monkeypatch.setattr(s,'_masks',segment)
    send=evaluation(s,t)
    scope=scope_for(send,t)
    first=scope['targets'][0]
    first['instances'].pop()
    first['seconds']=45
    first['complete']=False
    scope['targets'].extend(scope_for(send,b)['targets'])
    r=run_scope(send,scope)
    assert r['summary']['geometry']['unmarked']==1
    assert r['summary']['geometry']['excluded']==1
    assert r['images'][1]['error']=='cannot segment B' and r['summary']['excluded_images']==1
    assert r['summary']['effort']['per100_seconds']==4500


def test_offline_angles_same_candidates_without_archive(standards,monkeypatch):
    from pydantic import ValidationError
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    publish(s,t,pp,pe)
    monkeypatch.setattr(app.state.experiments.archive,'load_model',lambda *a:pytest.fail('no archive'))
    calls=[]
    monkeypatch.setattr(s,'_masks',lambda *args: calls.append(1) or masks())
    send=evaluation(s,t)
    scope=scope_for(send,t,selected=keys,standard_id=install(manage,args))
    with pytest.raises(ValidationError):
        send('preview',scope=dict(scope,search=dict(scope['search'],model_id='x',class_mapping={'1':pp})))
    result=run_scope(send,scope)
    assert 'archive' not in result['basis']['methods']
    methods=result['summary']['methods']
    assert set(methods)=={'project','external'} and calls==[1]
    assert all(m['counts']['matched']==2 for m in methods.values())


def test_saved_decisions_and_manual_addition(library):
    s,app,_,t,keys,pp,pe=library
    assert prepare(app,t,image_label_id=pp)['status']=='ready'
    act(s,t,'accept',0)
    s.sessions.reclassify(t,s.sessions._state(t).revision,pe,pp)
    act(s,t,'reject',1)
    draw(s,t,pe,11)
    act(s,t,'checked')
    assert submit(s,t,ticket(s,t))['results'][0]['saved']
    before=snapshot(s)
    send=evaluation(s,t)
    report=run_scope(send,scope_for(send,t))
    e=report['summary']['effort']
    assert (e['reclassified'],e['rejected'],e['additions'])==(1,1,1)
    assert e['per100_seconds'] is None
    assert snapshot(s)==before


def test_real_rf_holdout_and_archive_change(standards,tmp_path):
    from spectrumagent.experiments.schema import ExperimentConfig
    from test_annotation_references import PP,PE
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    publish(s,t,pp,pe)
    config=dict(name='Evaluation RF',wavelengths_nm=list(range(1100,1140,5)),classes={1:'PP',2:'PE'},
        preprocessing=[{'op':'standard_scale'}],model={'kind':'rf','n_estimators':10,'random_state':42},
        additional_metrics=['kappa','weighted_f1'],test_usage='independent_test')
    rng=np.random.default_rng(17)
    for role,n in [('train',36),('test',18)]:
        file=tmp_path/'source'/(role+'.npz')
        y=np.tile([1,2],n//2)
        X=rng.normal(0,.01,(n,8)) + np.where(y[:,None]==1,PP,PE)
        np.savez(file,X=X,y=y,wavelengths_nm=config['wavelengths_nm'])
        config[role]=dict(kind='npz',paths=[str(file)],spectra_key='X',input_stage='spectra',
                          neighborhood=1,evaluation_unit='spectrum')
    model=app.state.experiments.run(ExperimentConfig.model_validate(config))['experiment_id']
    send=evaluation(s,t)
    scope=scope_for(send,t,selected=keys,standard_id=install(manage,args))
    from pydantic import ValidationError
    before=snapshot(s)
    with pytest.raises(ValidationError):
        send('preview',scope=dict(scope,search=dict(scope['search'],model_id=model,class_mapping={'1':pe,'2':pp})))
    report=run_scope(send,scope)
    assert 'archive' not in report['summary']['methods']
    for source in ('project','external'):
        counts=report['summary']['methods'][source]['counts']
        assert (counts['correct'],counts['wrong'])==(1,1)
    token=send('preview',scope=scope)['token']
    artifact=app.state.experiments.artifact(model,'model.joblib').resolve()
    assert artifact.is_relative_to(tmp_path.resolve())
    artifact.rename(artifact.with_suffix('.held'))
    # The archived classifier cannot affect replay, including after preview.
    assert finish(send,send('start',scope=scope,token=token)['run'])['status']=='completed'
    assert snapshot(s)==before


def test_missing_weights_and_changed_origin(library,monkeypatch):
    s,app,_,t,keys,pp,pe=library
    publish(s,t,pp,pe)
    send=evaluation(s,t)
    scope=scope_for(send,t)
    result=run_scope(send,scope)
    before=snapshot(s)
    monkeypatch.setattr(s,'_weights',lambda:None)
    with pytest.raises(DataError,match='权重'):
        send('preview',scope=scope)
    from pathlib import Path
    source=Path(s.registry.readable(t)[0].data_path)
    source.write_bytes(source.read_bytes()[::-1])
    with pytest.raises(DataError):
        send('locate',run=result['run'])
    assert files(s)==before[0]


def test_unmarked_final_region_is_not_background(library):
    s,app,_,t,keys,pp,pe=library
    publish(s,t,pp,pe)
    send=evaluation(s,t)
    scope=scope_for(send,t)
    scope['targets'][0]['instances'].pop()
    result=run_scope(send,scope)
    assert result['summary']['geometry']['unmarked']==1
    assert result['summary']['geometry']['background']==0


def test_csv_changes_during_replay(standards,monkeypatch):
    s,app,_,t,keys,pp,pe,path,manage,args=standards
    publish(s,t,pp,pe)
    send=evaluation(s,t)
    scope=scope_for(send,t,selected=keys,standard_id=install(manage,args))
    before=snapshot(s)
    def alter(*_):
        path.write_bytes(path.read_bytes()+b'\n')
        return masks()
    monkeypatch.setattr(s,'_masks',alter)
    report=run_scope(send,scope)
    assert report['detail']['status']=='failed' and report['detail']['error']
    assert not report['summary']['methods'] and snapshot(s)==before


def test_transitive_batch_exclusion_across_repeated_acquisitions():
    from types import SimpleNamespace
    from spectrumagent.annotation.evaluation_inputs import partition
    scope=SimpleNamespace(targets=[SimpleNamespace(cube='target', instances=['r'],unknown=[],
        objects={},batches={},complete=True)],grouping='object',purpose='validation',selected=['ref'])
    images=[dict(binary='target',negative=False,regions=[
        dict(region_id='r',object_id='target',batch='B1',purpose='exclude')])]
    def member(cube,obj,batch):
        return dict(cube_id=cube,binary=cube,object_id=obj,batch=batch,purpose='reference',allowed=True)
    usage={'a':member('A','Sample','B1'), 'b':member('B','sample','B2'), 'ref':member('C','other','B2')}
    assert partition(scope,images,usage)[1] is False
    scope.grouping='batch'
    with pytest.raises(DataError,match='重叠'):
        partition(scope,images,usage)
