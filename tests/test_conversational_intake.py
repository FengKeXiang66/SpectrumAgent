"""Conversation-level checks. Only isolated projects and generated ENVI cubes."""
import json
import shutil
import re
from uuid import uuid4

from fastapi.testclient import TestClient
from backend.database import connect_database
from test_data_intake import source, session, seed_roi_labels
from test_experiment_conversation import workspace, application
from spectrumagent.annotation.session import SessionStore
from spectrumagent.preprocess.current import CurrentWorkspace


def test_register_skip_reimport_and_append(application,tmp_path):
    images,_=source(tmp_path)
    sid,send=session(application)
    reply,_=send(f'帮我导入 "{images}"，先不分类')
    assert reply['data_intake']['stage']=='imported',reply
    assert '新增 2' in reply['content']
    first=application.state.agent_tools.data_intake.read(sid)['imported_ids']
    assert '稍后' in send('先不分类')[0]['content']
    assert '2 张' in send('只看未分类')[0]['content']
    again=send(f'再导入 "{images}"')[0]
    assert '新增 0' in again['content'],again
    assert application.state.agent_tools.data_intake.read(sid)['imported_ids']==first
    assert '2 张' in send('放弃导入', offline=True)[0]['content']
    assert '已有 2' in send('继续上次导入', offline=True)[0]['content']
    assert application.state.dataset_registry.catalog()['total']==2
    with connect_database(application.state.experiments.paths.database) as db:
        assert db.execute('select count(*) from label').fetchone()[0]==0
        assert db.execute('select count(*) from annotation_version').fetchone()[0]==0


def test_discover_roi_and_reopen_for_processing(application,tmp_path):
    images,annotations=source(tmp_path)
    seed_roi_labels(application)
    shutil.copy(annotations/'plastic0.json',images)
    (images/'config.json').write_text('{}')
    sid,send=session(application)
    r=send(f'导入 "{images}"')[0]
    card=r['data_intake']
    assert (card['stage'],card['imported_count'],card['paired_count'])==('review',2,1),r
    dbpath=application.state.experiments.paths.database
    with connect_database(dbpath) as db:
        assert db.execute('select count(*) from annotation_version').fetchone()[0]==0
    done=send('沿用已有标注')[0]
    assert done['data_intake']['ready_count']==1,done
    state=application.state.agent_tools.data_intake.read(sid)
    cube=state['ready_ids'][0]
    restored=SessionStore(application.state.dataset_registry,application.state.experiments.paths)
    assert (restored.working(cube)['label_map']>=0).any()
    current=CurrentWorkspace(restored,application.state.preprocess_runner)
    recipe=application.state.preprocess_runner.recipes.create(code='IMPORTTEST',name='原值',description='',pipeline={'steps':[]})
    assert current.process(cube, recipe['id'])['status']=='succeeded'
    send(f'导入 "{images}"')
    send('只导原图')
    with connect_database(dbpath) as db:
        assert db.execute('select count(*) from annotation_version').fetchone()[0]==1


def test_preview_and_source_change(application,tmp_path):
    images,_=source(tmp_path)
    _,send=session(application)
    r=send(f'先检查 "{images}"')[0]
    assert r['data_intake']['imported_count']==0,r
    assert send('确认导入')[0]['data_intake']['imported_count']==2
    with (images/'plastic1.hdr').open('a') as stream:
        stream.write('\n')
    r=send(f'导入 "{images}"')[0]
    assert r['data_intake']['issue_count']==1,r
    assert '登记版本不同' in send('查看接入异常')[0]['content']


def test_http_local_dialogue(application,tmp_path,monkeypatch):
    images,_=source(tmp_path)
    def no_llm(sid):
        return None
    monkeypatch.setattr(application.state,'agent_llm_factory',no_llm)
    dbpath=application.state.experiments.paths.database
    with TestClient(application,headers={'Authorization':'Bearer '+application.state.testing_identity.token}) as client:
        sid=client.post('/api/v1/agent/sessions',json={'scope':{'kind':'global'}}).json()['id']
        application.state.agent_sessions.activate(sid)
        def say(text):
            res=client.post(f'/api/v1/agent/sessions/{sid}/messages',json={'content':text,'request_id':str(uuid4())})
            assert res.status_code==200,res.text
            events=[json.loads(line[6:]) for line in res.text.splitlines() if line.startswith('data: ')]
            return events
        assert say(f'导入 "{images}"')[-1]['data_intake']['imported_count']==2
        say('创建标签：取消示例')
        ref=application.state.agent_sessions.annotation_dialogue[sid].card['review_ref']
        say('放弃创建标签')
        say('确认创建标签 #'+ref)
        with connect_database(dbpath) as db:
            assert not db.execute('select id from label').fetchall()
        say('创建标签：黄芪测试数据')
        card=application.state.agent_sessions.annotation_dialogue[sid].card
        assert card and card['kind']=='labels'
        say('确认创建标签 #'+card['review_ref'])
        with connect_database(dbpath) as db:
            before=db.execute('select id,name from label').fetchall()
        assert len(before)==1
        preview=say('将标签名称修改为“黄芪切片”')[-1]['content']
        ref=re.search(r'确认改名 #[a-f0-9]{10}',preview)
        assert ref,preview
        say(ref[0])
        with connect_database(dbpath) as db:
            assert db.execute('select id,name from label').fetchall()==[(before[0][0],'黄芪切片')]
        events=say('按文件夹分类')
        assert any(x.get('tool')=='mapping.plan' for x in events),events
        card=application.state.agent_sessions.annotation_dialogue[sid].card
        assert card and card['kind']=='mapping',events
        say('先不分类')
        assert not application.state.agent_sessions.annotation_dialogue[sid].current()
        events=say('开始自动标注')
        assert any(x.get('tool')=='automatic.plan' for x in events),events
        assert not any(x.get('tool')=='experiments.session_summary' for x in events)


def test_file_picker_dedup_and_numeric_folders(application,tmp_path):
    images,_=source(tmp_path,3)
    folder=images.rename(tmp_path/'01')
    # This scenario checks local routing, with no model configured.
    from test_experiment_conversation import machine_for
    sid,_=session(application)
    def send(text):
        events = list(machine_for(application, sid, None).message(content=text))
        assert events[-1][0]=='done',events
        return events[-1][1],events
    assert send('导入数据')[0]['data_intake']['stage']=='need_images'
    selected=' '.join(f'"{folder / name}"' for name in ('plastic1.dat','plastic0.hdr','plastic1.hdr'))
    preview=send('原图位置为 '+selected)[0]['data_intake']
    assert preview['stage']=='choose_mode' and preview['imported_count']==0
    reply=send('只导原图')[0]
    assert reply['data_intake']['imported_count']==2, reply
    assert '只有编号' in send('建议标签')[0]['content']
    assert '1 个标签，匹配 2 张' in send('按文件夹分类')[0]['content']
    with connect_database(application.state.experiments.paths.database) as db:
        assert not db.execute('select name from label').fetchall()
    assert send('再导一批')[0]['data_intake']['stage']=='need_images'
    preview=send(str(folder/'plastic2.hdr'))[0]['data_intake']
    assert preview['stage']=='choose_mode' and preview['imported_count']==0
    reply=send('只导原图')[0]
    assert reply['data_intake']['imported_count']==1,reply
    assert application.state.dataset_registry.catalog()['total']==3


def test_broken_sidecar_does_not_block_images(application,tmp_path):
    images,_=source(tmp_path)
    (images/'plastic0.json').write_text('{')
    _,send=session(application)
    reply=send(f'导入 "{images}"')[0]
    card=reply['data_intake']
    assert card['imported_count']==2 and card['paired_count']==0 and card['issue_count']>0
    assert send('只导原图')[0]['data_intake']['stage']=='imported'


def test_numbered_folders_need_explicit_preview(application,tmp_path,monkeypatch):
    images,_=source(tmp_path)
    for index,folder in enumerate(('01','1')):
        (images/folder).mkdir()
        for path in images.glob(f'plastic{index}.*'):
            path.rename(images/folder/path.name)
    monkeypatch.setattr(application.state,'agent_llm_factory',lambda sid:None)
    dbpath=application.state.experiments.paths.database
    with TestClient(application,headers={'Authorization':'Bearer '+application.state.testing_identity.token}) as client:
        sid=client.post('/api/v1/agent/sessions',json={'scope':{'kind':'global'}}).json()['id']
        application.state.agent_sessions.activate(sid)
        def say(text):
            res=client.post(f'/api/v1/agent/sessions/{sid}/messages',json={'content':text,'request_id':str(uuid4())})
            assert res.status_code==200,res.text
            events=[json.loads(line[6:]) for line in res.text.splitlines() if line.startswith('data: ')]
            print(text,events[-1].get('content',events[-1].get('detail')))
            return events[-1].get('content','')
        say(f'导入 "{images}"')
        assert '2 张未分类' in say('按标签查看')
        preview=say('按照文件夹创建标签')
        assert '2 个标签' in preview,preview
        with connect_database(dbpath) as db:
            assert not db.execute('select name from label').fetchall()
        say('先不分类')
        assert '2 个标签' in say('按文件夹创建标签')
        say('确认设置标签')
        with connect_database(dbpath) as db:
            assert {r[0] for r in db.execute('select name from label')}=={'1','01'}
            assert db.execute('select count(*) from folder_item').fetchone()[0]==2
            assert not db.execute('select * from annotation_version').fetchall()
            assert not db.execute('select * from sample_label').fetchall()
        summary=say('按标签查看')
        assert '预期 01：1 张' in summary and '预期 1：1 张' in summary
        assert '\\n' not in summary and '.hdr' not in summary
        assert '没有未分类' in say('只看未分类')
