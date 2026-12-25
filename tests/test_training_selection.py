"""A project can supply several experiments without duplicating or relabelling images."""
import json
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.annotation.overview import _rows
from spectrumagent.experiments import workspace_training
from spectrumagent.experiments import study
from test_experiment_study import until
from test_experiment_conversation import wait_task
from test_data_intake import session, source
from test_single_loop_agent import Model, card, enable, journaled, owner, send, single_app, tool, workspace


@pytest.fixture
def project_images(single_app, tmp_path):
    images, annotations = source(tmp_path, 9)
    for i in range(9):
        folder = images / ('甲组', '乙组', '丙组')[i % 3]
        folder.mkdir(exist_ok=True)
        for path in images.glob(f'plastic{i}.*'):
            path.rename(folder / path.name)
        path = annotations / f'plastic{i}.json'
        doc = json.loads(path.read_text('utf-8'))
        doc['source_hdr'] = str(folder / f'plastic{i}.hdr')
        for shape in doc['shapes']:
            shape['label'] = ('红波旁', '铁皮卡', '卡蒂姆')[i % 3]
        path.write_text(json.dumps(doc), 'utf-8')
    base = single_app.state.agent_tools.experiment_dialogue
    registry = projects.Projects(base.database)
    project = registry.create('训练范围测试', output_root=str(tmp_path/'output'))['id']
    registry.select(project)
    LabelStore(base.database).ensure_names(project, ['红波旁','铁皮卡','卡蒂姆'])
    sid, local = session(single_app)
    intake = local(f'导入 "{images}"')[0]['data_intake']['id']
    local(f'选择导入方式 {intake} 已有标注')
    local(f'标注 "{annotations}"')
    local(f'使用已配对标注 {intake}')
    with connect_database(base.database) as db:
        ids = workspace_training.confirmed_cube_ids(db)
    assert len(ids) == 9
    return base, ids


def build(app, sid, text, **scope):
    model = Model(enable('experiment','inputs'),tool('experiments.workspace_training_prepare', scope))
    return send(app, sid, text, model)


def test_selected_classes_only_reach_training_study_and_profile(single_app, project_images, monkeypatch):
    base, ids = project_images
    sid = owner(single_app)
    events = build(single_app, sid, '只用红波旁和卡蒂姆建立二分类训练草稿', class_names=['红波旁','卡蒂姆'])
    assert card(events, 'experiments.draft_presentation'), events[-1]
    record = base._read(sid)
    doc = record['document']
    assert {c['name'] for c in doc['classes']} == {'红波旁','卡蒂姆'}
    assert len(doc['workspace_selection']) == 6
    assert {r['name'] for r in doc['workspace_selection']} == {f'plastic{i}' for i in [0,2,3,5,6,8]}
    by_label = {next(iter(r['counts'])):r['number'] for r in doc['workspace_selection']}
    workspace_training.split(base, sid, list(by_label.values()))
    record = base._read(sid)
    config = base._config(record)
    assert len(config.train.members) == 4 and len(config.test.members) == 2
    reads = []
    load = study.load_input
    def track(spec, *args, **kwargs):
        reads.append({m.header_path for m in spec.members})
        return load(spec, *args, **kwargs)
    monkeypatch.setattr(study, 'load_input', track)
    profile = base.data_profiles
    summary = profile.summary(sid,profile.run(sid,'active_draft')['profile_id'])
    assert len(summary['annotation_previews']) == 4
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None
    base.study.prepare_structured(sid, str(uuid4()), dict(folds=2, profiles=['raw'], normalizations=['none'],
                                                        components_min=1, components_max=1))
    result = card(send(single_app, sid, '确认探索性寻优', Model()), 'experiments.study')
    outcome = until(base.study, sid, result['study_id'])
    assert outcome['status'] == 'succeeded', outcome
    assert reads == [{m.header_path for m in config.train.members}]
    base.resume_training(sid, expected_revision=record['revision'])
    review = base.presented(sid,str(uuid4()))
    assert review['can_run'], review['question']
    assert card(send(single_app,sid,'确认训练',Model()), 'experiments.run')
    task = wait_task(base.tasks,sid,base.tasks.latest(sid))
    assert task['status']=='succeeded', task
    result = base.service.get(task['experiment_id'])
    assert {item['name'] for item in result['metrics']['test']['per_class']} == {'红波旁','卡蒂姆'}
    with connect_database(base.database) as db:
        assert workspace_training.confirmed_cube_ids(db) == ids


def test_folders_and_manual_selection(single_app, project_images):
    base, ids = project_images
    with connect_database(base.database) as db:
        rows = [item for item, _ in _rows(db,ids)]
    assert all(row['available'] and row['status']=='saved' and not row['needs_review'] for row in rows)
    assert {row['folder']['name'] for row in rows} == {'红波旁','卡蒂姆','铁皮卡'}
    sid = owner(single_app)
    events = build(single_app,sid,'用甲组和乙组文件夹建分类草稿',folder_names=['甲组','乙组'])
    assert card(events,'experiments.draft_presentation'), events[-1]
    doc = base._read(sid)['document']
    assert len(doc['workspace_selection']) == 6
    assert {c['name'] for c in doc['classes']} == {'红波旁','铁皮卡'}
    other = owner(single_app)
    selected = [r['cube_id'] for r in doc['workspace_selection']][:4]
    events = journaled(single_app, other, dict(ui_action=dict(kind='annotation_complete',cube_ids=selected)), Model())
    assert card(events,'experiments.draft_presentation'), events[-1]
    assert [r['cube_id'] for r in base._read(other)['document']['workspace_selection']] == selected
    assert base._read(sid)['document'] == doc


def test_files_from_catalog_and_no_implicit_replacement(single_app, project_images):
    base, ids = project_images
    sid = owner(single_app)
    events = send(single_app,sid,'只用 D1、D2、D3、D4 建立分类草稿', Model(
        enable('experiment','inputs'),tool('datasets.list',{}),
        tool('experiments.workspace_training_prepare',dict(cube_ids=['D1','D2','D3','D4']))))
    assert card(events,'experiments.draft_presentation'), events[-1]
    original = base._read(sid)
    assert [r['cube_id'] for r in original['document']['workspace_selection']] == ids[:4]
    build(single_app,sid,'用甲组和乙组文件夹建新草稿', folder_names=['甲组','乙组'])
    assert base._read(sid)['document'] == original['document']


def test_no_partial_match_or_project_fallback(single_app, project_images):
    base, ids = project_images
    sid = owner(single_app)
    for scope in (dict(class_names=['红波旁']),dict(folder_names=['甲组','乙组','不存在']),
                  dict(class_names=['红波旁','铁皮卡','错误']),dict(cube_ids=ids[:4], folder_names=['甲组']),
                  dict(cube_ids=[*ids[:4],str(uuid4())]),dict(cube_ids=[*ids[:4],ids[0]])):
        events = build(single_app,sid,'用指定的部分标注图片建分类草稿',**scope)
        assert not card(events,'experiments.draft_presentation')
        assert not base._read(sid)
    with connect_database(base.database) as db:
        db.execute('UPDATE annotation_draft SET revision=revision+1 WHERE cube_id=?', (ids[0],))
    build(single_app,sid,'用三类标注建稿',class_names=['红波旁','铁皮卡','卡蒂姆'])
    assert not base._read(sid)
