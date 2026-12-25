"""Automatic annotation from a live chat, with no model or SAM dependency."""
import json
import time
from uuid import uuid4

import numpy as np
import pytest
from spectral.io import envi
from fastapi.testclient import TestClient
from backend.database import connect_database
from test_experiment_conversation import ScriptedModel, application, enable_kit, tool, workspace


@pytest.mark.parametrize('repair', [False, True])
@pytest.mark.parametrize('online', [False, True])
def test_automatic_chat(application,tmp_path,monkeypatch,online,repair):
    images=tmp_path/'images'
    for index,folder in enumerate(('01','02')):
        (images/folder).mkdir(parents=True)
        cube=np.zeros((64,64,6),dtype=np.uint16)
        cube[12:52,12:52,index+2]=1000
        envi.save_image(str(images/folder/f'image{index}.hdr'),cube,ext='.dat')
    monkeypatch.setattr(application.state,'agent_llm_factory',lambda sid:None)
    dbpath=application.state.experiments.paths.database
    with TestClient(application,headers={'Authorization':'Bearer '+application.state.testing_identity.token}) as client:
        sid=client.post('/api/v1/agent/sessions',json={'scope':{'kind':'global'}}).json()['id']
        application.state.agent_sessions.activate(sid)
        def say(text):
            res=client.post(f'/api/v1/agent/sessions/{sid}/messages',json={**({'content':text} if isinstance(text,str) else {'ui_action':text}),'request_id':str(uuid4())})
            assert res.status_code==200,res.text
            events=[json.loads(line[6:]) for line in res.text.splitlines() if line.startswith('data: ')]
            if text=='核对并保存':
                assert any(e.get('result_summary',{}).get('review_images') and
                           e['result_summary'].get('receipt_ref')==job['job_ref'] for e in events),events
            print(text,events[-1].get('content',events[-1].get('detail')))
            return events[-1].get('content','')

        service=application.state.agent_sessions
        def card():
            return service.annotation_dialogue[sid].card or {}
        say(f'导入 "{images}"')
        say('按文件夹创建标签')
        say('确认设置标签')
        if online:
            model = ScriptedModel(tool('workspace.current', {}), enable_kit('annotation'),
                                  tool('automatic.plan', dict(operation='start', scope='intake',
                                                              method='screen', polarity='bright', radius=1)))
            with monkeypatch.context() as scoped:
                scoped.setattr(application.state, 'agent_llm_factory', lambda sid: model)
                say('先核对工作台，再为刚导入的这批预览单波段阈值自动标注，亮目标，剪边 1 像素')
            assert len(model.requests) == 3 and not model.responses
            assert any(m['role'] == 'tool' and 'annotated_count' in m['content'] for m in model.requests[1][0])
            assert 'automatic.plan' in {t['function']['name'] for t in model.requests[2][1]}
            assert card()['total'] == 2 and card()['trim'] == 1 and '亮目标' in str(card()), card()
            assert not card()['blocked'] and not service.preparation.read(None, owner=sid)
            old = card()['review_ref']
            adjust = ScriptedModel(tool('automatic.plan', dict(operation='adjust', radius=2, polarity='bright')))
            with monkeypatch.context() as scoped:
                scoped.setattr(application.state, 'agent_llm_factory', lambda sid: adjust)
                say('亮目标，剪边 2 像素')
            assert len(adjust.requests) == 1 and not adjust.responses
            assert card()['total'] == 2 and card()['trim'] == 2 and card()['review_ref'] != old, card()
            focused = ScriptedModel(tool('automatic.plan', dict(operation='adjust', radius=3)))
            with monkeypatch.context() as scoped:
                scoped.setattr(application.state, 'agent_llm_factory', lambda sid: focused)
                say('剪边 3 像素')
            assert len(focused.requests) == 1 and card()['trim'] == 3
            say(dict(kind='annotation_card', operation='trim', card_ref=old, radius=1))
            assert card()['trim'] == 3
            say(dict(kind='annotation_card', operation='trim', card_ref=card()['review_ref'], radius=2))
            assert card()['trim'] == 2 and not service.preparation.read(None, owner=sid)
        else:
            say('开始自动标注')
            assert card().get('guide')=='scope',card()
            say('确认开始')
            assert not service.preparation.read(None,owner=sid)
            say('自动标注本批，单波段阈值，剪边 2 像素，最小区域 12 像素')
            assert card().get('trim')==2 and card().get('minimum')==12 and card()['total']==2,card()
            say('修改标注范围')
            say('文件夹 01')
            assert card().get('guide')=='method' and card()['total']==1,card()
            say('剪边 2 像素')
            assert card().get('guide')=='method',card()
            say('自动筛选单波段阈值，剪边 2 像素')
            assert card().get('trim')==2 and card()['total']==1,card()
            say('文件夹 02，用单波段，剪边 1 像素')
            assert card().get('trim')==1 and card()['total']==1 and '02' in card()['note'],card()
            say('修改标注范围')
            assert card().get('guide')=='scope'
            say('自动标注当前导入批次')
            assert card().get('guide')=='method',card()
            say('自动筛选单波段阈值')
            assert card().get('total')==2 and not card().get('blocked'),card()
            say('不剪边')
            assert card()['trim']==0
            say('亮目标')
            assert '亮目标' in card()['lines'][2]
            say('单主体')
            assert card()['single']
            say('多目标')
            assert not card()['single']
            say('剪边 11 像素')
            assert card()['trim']==0
            old=card()['review_ref']
            say('剪边 2 像素')
            assert card()['review_ref']!=old and '剪边 2 px' in str(card()),card()
        say('确认开始自动标注 #'+old)
        assert not service.preparation.read(None,owner=sid)
        say(dict(kind='annotation_card',operation='start',card_ref=card()['review_ref']))
        for _ in range(200):
            job=service.preparation.read(None,owner=sid)
            assert job
            if job['status'] not in ('queued','running','canceling'):
                break
            time.sleep(.1)
        print('JOB',str(job)[:850])
        assert job['status']=='completed' and job['ready']==2
        with connect_database(dbpath) as db:
            assert not db.execute('select * from annotation_version').fetchall()

        from spectrumagent.agent.automatic_dialogue import progress
        assert len(progress(service,sid)['images'])==job['ready']
        for item in progress(service,sid)['images']:
            url=f"/api/v1/datasets/{item['id']}/annotations/auto/"
            overlay=client.post(url+'preview',json={'job_ref':item['ref']}).json()
            read=client.post(url+'read',json={'job_ref':item['ref']}).json()
            assert overlay.get('erase_key') and overlay['revision']==read['current_revision'],str(overlay)[:160]
            assert read['job_ref']==item['ref'] and read['candidates'][0]['segmentation_evidence']['indices']
        assert '核对轮廓' in say('核对并保存')
        from spectrumagent.annotation import confirmation as save
        from spectrumagent import projects
        with connect_database(dbpath) as db:
            task=service.preparation._load(projects.current(db),job['job_ref'])
            ids=[row['cube_id'] for row in task['items']]
        if repair:
            # The same draft must survive switching from automatic to manual edits in chat.
            url=f'/api/v1/datasets/{ids[0]}/annotations/'
            ref=task['items'][0]['auto_job_ref']
            def post(path,body=None):
                response=client.post(url+path,json=body)
                assert response.status_code==200,response.text[:400]
                return response.json()
            def decide(action,**values):
                frame=post('auto/preview',dict(job_ref=ref))
                return post('auto/decide',dict(action=action,job_ref=ref,revision=frame['revision'],
                                              erase_key=frame['erase_key'],**values))
            decide('remove_region',point=[22,22])
            post('undo')
            decide('erase',erase_runs=[[20,17,6]])
            label=post('auto/read',dict(job_ref=ref))['image_label_id']
            post('regions',dict(action='confirm',label_id=label,geometry=dict(polygon=[[3,3],[3,8],[8,8],[8,3]])))
            revision=post('auto/preview',dict(job_ref=ref))['revision']
            assert revision>0
            # Manual corrections invalidate earlier whole-image confirmation.
            blocked=save.summary(service.automatic,ids[0],save.Selection(
                cube_ids=ids,batch_ref=job['job_ref'],include_suggestions=True))
            assert not blocked['operation']
            post('auto/decide',dict(action='finalize',job_ref=ref,revision=revision))
        plan=save.summary(service.automatic,ids[0],save.Selection(
            cube_ids=ids,batch_ref=job['job_ref'],include_suggestions=True))
        print('SAVE',str(plan['items'][0])[:350])
        assert plan['operation'] and all(not r['issues'] and not r['overwrite'] for r in plan['items'])
        results=save.submit(service.automatic,ids[0],save.Submit(operation=plan['operation'],
            revisions={r['cube_id']:r['revision'] for r in plan['items']}))['results']
        assert all(r.get('saved',{}).get('export',{}).get('ok') for r in results),str(results[0])[:180]
        with connect_database(dbpath) as db:
            assert db.execute('select count(*) from annotation_version').fetchone()[0]==len(ids)
        assert not progress(service,sid)['images']
        assert progress(service,sid)['review_saved'] == job['ready']
        say('开始自动标注')
        say('本批全部')
        say('自动筛选单波段阈值')
        assert card().get('blocked') and card()['guide']=='scope'
        say('取消')
        assert not card()
        for cube in ids:
            mask=application.state.annotation_sessions.working(cube)['label_map']>=0
            if repair and cube==ids[0]:
                assert mask[4,4] and mask[22,22]
                assert not mask[20,17:23].any()
            else:
                assert mask.sum()==36*36


def test_intake_previews_bind_batch_without_starting_work(application, tmp_path):
    from test_model_planning import run, stream, steps

    sessions = application.state.agent_sessions
    sid = sessions.create()['id']
    sessions.activate(sid)
    images = tmp_path/'synthetic'
    for category in ('PE','PET'):
        folder = images/category
        folder.mkdir(parents=True)
        envi.save_image(str(folder/'image.hdr'),np.ones((16,16,6),dtype=np.uint16),ext='.dat')
    events = run(application,sid,f'导入 "{images}"',None)
    intake = events[-1][1]['data_intake']
    assert intake['imported_count']==2
    model = ScriptedModel()

    def click(name, batch):
        return list(stream(application,sid,{'ui_action':dict(kind=name,intake_id=batch)},model,str(uuid4())))

    for name in ('intake_preview_folders','intake_preview_auto'):
        stale = click(name,str(uuid4()))
        assert not set(steps(stale)) & {'mapping.plan','automatic.plan'}
        assert '失效' in str(stale)
    mapping = click('intake_preview_folders',intake['id'])
    assert 'mapping.plan' in steps(mapping), mapping[-1]
    assert sessions.annotation_dialogue[sid].card['kind']=='mapping'
    run(application,sid,'确认设置标签',None)
    preview = click('intake_preview_auto',intake['id'])
    actual = sessions.annotation_dialogue[sid].card
    assert actual['kind']=='automatic' and actual['total']==2 and actual['guide']=='method', preview[-1]
    assert not sessions.preparation.read(None,owner=sid) and not model.requests
    with connect_database(sessions.database) as db:
        assert not db.execute('SELECT 1 FROM annotation_version').fetchone()
