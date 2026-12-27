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
from test_experiment_conversation import confirm_current, wait_task
from test_data_intake import session, source
from test_single_loop_agent import Model, card, enable, journaled, owner, send, single_app, tool, workspace


@pytest.fixture
def project_images(single_app, tmp_path, request):
    size = getattr(request, 'param', 9)
    size, saved = size if isinstance(size, tuple) else (size, size)
    images, annotations = source(tmp_path, size)
    for i in range(size):
        folder = images / ('甲组', '乙组', '丙组')[i % 3]
        folder.mkdir(exist_ok=True)
        for path in images.glob(f'plastic{i}.*'):
            path.rename(folder / path.name)
        path = annotations / f'plastic{i}.json'
        if i >= saved:
            path.unlink()
            continue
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
    assert len(ids) == saved
    return base, ids


def test_workspace_profile_releases_cancelled_draft_but_not_sealed_images(single_app, project_images):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.data import DataError
    base, ids = project_images
    sid = owner(single_app)
    build(single_app, sid, '用三类所有已保存图片新建训练方案', cube_ids=ids)
    record = base._read(sid)
    rows = record['document']['workspace_selection']
    def numbers(indices):
        return [r['number'] for r in rows if r['name'] in {f'plastic{i}' for i in indices}]
    base.update(sid, DraftUpdate(expected_revision=record['revision'], test_numbers=numbers(range(3)),
                                 inference_numbers=numbers(range(3, 6))))
    profiles = base.data_profiles
    other = owner(single_app)
    with pytest.raises(DataError, match='留出'):
        profiles.run(other, 'workspace_annotations')
    assert base.cancel(sid)
    assert profiles.run(other, 'workspace_annotations')['profile_id']
    with connect_database(base.database) as db:
        db.execute('INSERT INTO workspace_data_use VALUES (?,?,?,?,?)',
                   (projects.current(db), str(uuid4()), 'independent_test', '2026-01-01', json.dumps(['cube:' + ids[0]])))
    with pytest.raises(DataError, match='封存'):
        profiles.run(other, 'workspace_annotations')


@pytest.mark.parametrize('project_images', [12], indirect=True)
def test_whole_image_reserve_end_to_end(single_app, project_images, monkeypatch):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.data import DataError
    from spectrumagent.experiments import workspace_evidence
    from pathlib import Path

    base, ids = project_images
    sid = owner(single_app)
    result = build(single_app, sid, '用三类所有已保存图片新建训练方案', cube_ids=ids)
    presentation = card(result, 'experiments.draft_presentation')
    assert presentation and len(presentation['draft_image_roles']) == 12, result[-1]
    record = base._read(sid)
    rows = record['document']['workspace_selection']
    excluded = {'plastic6', 'plastic7', 'plastic8'}
    test = [r['number'] for r in rows if r['name'] in {'plastic3', 'plastic4', 'plastic5'}]
    reserved = [r['number'] for r in rows if r['name'] in excluded]
    pin = workspace_evidence.pin
    def guard(path, check=None):
        assert Path(path).stem not in excluded
        return pin(path, check)
    monkeypatch.setattr(workspace_evidence, 'pin', guard)
    def action(**fields):
        return journaled(single_app, sid, {'ui_action':fields}, Model())
    params = dict(kind='workspace_image_roles', revision=record['revision'], test_numbers=test, inference_numbers=reserved)
    result = action(**params)
    presentation = card(result, 'experiments.draft_presentation')
    assert presentation and presentation['draft_split_detail']['train_total']==6, result[-1]
    assert [r['number'] for r in presentation['draft_image_roles'] if r['role']=='inference'] == reserved
    current = base._read(sid)
    assert current['revision'] == record['revision']+1
    action(**params)
    with pytest.raises(DataError):
        base.update(sid, DraftUpdate(expected_revision=current['revision'], inference_numbers=[999]))
    assert base._read(sid)['revision']==current['revision']
    with pytest.raises(DataError):
        base.data_profiles.run(sid, 'workspace_annotations')
    profile = base.data_profiles.run(sid, 'active_draft')
    assert len(base.data_profiles.summary(sid, profile['profile_id'])['annotation_previews']) == 6
    cfg = base._config(current)
    assert len(cfg.train.members)==6 and len(cfg.test.members)==3
    assert not excluded.intersection(Path(m.header_path).stem for m in cfg.train.members+cfg.test.members)
    assert [r['number'] for r in cfg.workspace_evidence['inference_reserve']] == reserved
    base.study.prepare_structured(sid, str(uuid4()), dict(folds=2, profiles=['raw'], normalizations=['none'],
                                                        components_min=1, components_max=1))
    study_card = card(confirm_current(single_app, sid, 'study'), 'experiments.study')
    assert study_card
    assert until(base.study,sid,study_card['study_id'])['status']=='succeeded'
    base.resume_training(sid, expected_revision=current['revision'])
    review = base.presented(sid,str(uuid4()))
    assert review['can_run'], review['question']
    assert card(confirm_current(single_app, sid), 'experiments.run')
    task = wait_task(base.tasks,sid,base.tasks.latest(sid))
    assert task['status']=='succeeded', task
    model = task['experiment_id']
    archive = base.service.get(model)['config']['workspace_evidence']
    assert len(archive['selection'])==9 and len(archive['inference_reserve'])==3
    monkeypatch.setattr(workspace_evidence, 'pin', pin)
    result = action(kind='inference_from_reserve', experiment_id=model)
    draft = base.inference.read(sid)
    assert draft and not draft['run_id'], result[-1]
    assert {Path(path).stem for path in draft['sources'].values()} == excluded
    assert draft['document']['model_id'] == model
    assert not base.inference.service.has_active(sid)
    assert card(result, 'experiments.inference_presentation'), result[-1]
    with pytest.raises(DataError,match='取消当前推理方案'):
        base.inference.prepare_reserved(sid, model)
    other = owner(single_app)
    base.resume_training(other, archive_id=model)
    restored = base._read(other)
    assert len(restored['document']['inference_reserve']) == 3
    assert not excluded.intersection(Path(path).stem for path in restored['sources'].values())
    from spectrumagent.agent.tools.inference import InferenceUpdate
    base.inference.update(other, InferenceUpdate(expected_revision=0, reset=True, model_id=model,
                                                input={'kind':'reserved_images'}))
    assert set(base.inference.read(other)['sources'].values()) == set(draft['sources'].values())
    Path(next(iter(draft['sources'].values()))).write_text('changed', encoding='utf-8')
    empty = owner(single_app)
    with pytest.raises(DataError):
        base.inference.prepare_reserved(empty, model)
    assert not base.inference.read(empty)
    registry = projects.Projects(base.database)
    foreign = registry.create('另一项目',output_root=str(Path(next(iter(draft['sources'].values()))).parents[2]/'other'))['id']
    registry.select(foreign)
    with pytest.raises(DataError):
        base.inference.prepare_reserved(owner(single_app), model)


def build(app, sid, text, **scope):
    model = Model(enable('experiment','inputs'),tool('experiments.workspace_training_prepare', scope))
    return send(app, sid, text, model)


def test_reserve_edit_preserves_numbers_and_excludes_by_default(single_app, project_images):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.experiments import spatial_split
    from spectrumagent.data import DataError
    from pydantic import ValidationError

    base, ids = project_images
    sid = owner(single_app)
    build(single_app, sid, '使用三类全部图片建方案', cube_ids=ids)
    initial = base._read(sid)
    rows = initial['document']['workspace_selection']
    by_name = {r['name']:r['number'] for r in rows}
    reserved = sorted(by_name[f'plastic{i}'] for i in range(3))
    tests = sorted(by_name[f'plastic{i}'] for i in range(3,6))
    train = sorted(by_name[f'plastic{i}'] for i in range(6,9))
    def update(**fields):
        return base.update(sid,DraftUpdate(expected_revision=base._read(sid)['revision'], **fields))
    with pytest.raises(ValidationError):
        update(inference_numbers=tests, test_numbers=tests)
    with pytest.raises(DataError, match='训练集缺少类别'):
        update(inference_numbers=[by_name[f'plastic{i}'] for i in (0,3,6)])
    assert base._read(sid)['revision']==initial['revision']
    args = dict(expected_revision=initial['revision'], inference_numbers=reserved, test_numbers=tests)
    events = send(single_app,sid,f'第{reserved}张仅推理，第{tests}张测试，其余训练',
                  Model(tool('experiments.draft_update',args)))
    view = card(events,'experiments.draft_presentation')
    assert view and '仅推理' in view['draft_changes'], events[-1]
    update(test_numbers=train)
    def numbers(role):
        return [r['number'] for r in base.workspace_selection(sid) if r['role']==role]
    assert numbers('inference')==reserved and numbers('train')==tests
    with pytest.raises(DataError):
        update(test_numbers=reserved)
    with pytest.raises(DataError):
        spatial_split.preview(base, sid, dict(image_number=reserved[0],position=.5))
    assert spatial_split.preview(base, sid, dict(position=.5))['image_numbers']==sorted(train+tests)
    update(test_usage='none')
    assert numbers('inference')==reserved and numbers('train')==sorted(train+tests)
    assert base._config(base._read(sid)).test is None
    update(inference_numbers=[])
    assert numbers('inference')==[] and len(numbers('train'))==9
    update(undo=True)
    assert numbers('inference')==reserved and len(numbers('train'))==6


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
    result = card(confirm_current(single_app, sid, 'study'), 'experiments.study')
    outcome = until(base.study, sid, result['study_id'])
    assert outcome['status'] == 'succeeded', outcome
    assert reads == [{m.header_path for m in config.train.members}]
    base.resume_training(sid, expected_revision=record['revision'])
    review = base.presented(sid,str(uuid4()))
    assert review['can_run'], review['question']
    assert card(confirm_current(single_app, sid), 'experiments.run')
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


def test_registered_directory_scopes_and_training_readiness(single_app, project_images):
    from spectrumagent.agent.training_handoff import named_selection
    from spectrumagent.agent.experiment_authorization import EditDenied
    from spectrumagent.annotation.overview import OverviewRead, overview
    from pathlib import Path
    from types import SimpleNamespace

    base, ids = project_images
    service = SimpleNamespace(paths=SimpleNamespace(database=base.database))
    with connect_database(base.database) as db:
        project = projects.current(db)
        rows = [row for row, _ in _rows(db, ids)]
        by_id = {r['cube_id']: r for r in rows}
        target = by_id[ids[0]]['directory']
        other = next(r['directory'] for r in rows if r['directory']!=target)
        expected = [i for i in ids if by_id[i]['directory']==target]
        assert named_selection(db, project, folder_names=[by_id[ids[0]]['directory_ref']]) == expected
        assert named_selection(db, project, folder_names=[target]) == expected
        for unsafe in ('../'+target, '/'+target, 'D:/'+target):
            with pytest.raises(EditDenied):
                named_selection(db, project, folder_names=[unsafe])

    # The only authority for a folder is its registered identity, including its parent.
    with connect_database(base.database) as db:
        db.execute('BEGIN')
        header = Path(db.execute("SELECT json_extract(payload,'$.header_path') FROM dataset_registry WHERE id=?",
                                 (ids[0],)).fetchone()[0])
        nested = header.parent / 'sub' / header.parent.name / header.name
        db.execute("UPDATE dataset_registry SET payload=json_set(payload,'$.header_path',?) WHERE id=?",
                   (str(nested), ids[0]))
        with pytest.raises(EditDenied, match='同名'):
            named_selection(db, project, folder_names=[header.parent.name])
        nested_row = next(_rows(db, [ids[0]]))[0]
        ref, display = nested_row['directory_ref'], nested_row['directory']
        assert named_selection(db, project, folder_names=[ref]) == [ids[0]]
        assert named_selection(db, project, folder_names=[display]) == [ids[0]]
        db.rollback()

    assert all('training_issue' not in r for r in overview(service, ids[0], OverviewRead(cube_ids=ids))['items'])
    good_sid = owner(single_app)
    ready = build(single_app, good_sid, '使用选图界面显示的目录建方案', folder_names=[target, other])
    assert card(ready, 'experiments.draft_presentation'), ready[-1]
    assert [r['cube_id'] for r in base._read(good_sid)['document']['workspace_selection']] == [
        i for i in ids if by_id[i]['directory'] in (target, other)]
    with connect_database(base.database) as db:
        db.execute('UPDATE annotation_draft SET revision=revision+1 WHERE cube_id=?', (ids[0],))
    request = OverviewRead(cube_ids=ids, for_training=True)
    items = overview(service, ids[0], request)['items']
    assert [r['cube_id'] for r in items if r['training_issue']] == [ids[0]]
    assert '未保存' in next(r['training_issue'] for r in items if r['cube_id']==ids[0])
    sid = owner(single_app)
    events = build(single_app, sid, '选择这两组数据建方案', folder_names=[target, other])
    assert not base._read(sid)
    assert '未保存' in str(events[-1]) and '排除 1 张' in str(events[-1]), events[-1]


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


@pytest.mark.parametrize('project_images', [(12, 10)], indirect=True)
def test_explicit_saved_subset(single_app, project_images):
    base, ids = project_images
    all_ids = [row['id'] for row in single_app.state.agent_tools.data_intake.catalog_rows()]
    assert len(all_ids) == 12 and len(ids) == 10
    sid = owner(single_app)
    model = Model()
    def select(cubes):
        return journaled(single_app, sid, dict(ui_action=dict(kind='annotation_complete', cube_ids=cubes)), model)
    assert not card(select(all_ids), 'experiments.draft_presentation')
    assert not (base._read(sid) or {}).get('document')
    assert card(select(ids), 'experiments.draft_presentation')
    assert [row['cube_id'] for row in base._read(sid)['document']['workspace_selection']] == ids
    assert not model.requests

    # Keep the other two images completely outside training, testing and prediction.
    from io import BytesIO
    from zipfile import ZipFile
    from test_experiment_inference import wait

    def click(kind, **fields):
        return journaled(single_app, sid, dict(ui_action=dict(kind=kind, **fields)), model)

    current = base._read(sid)
    numbers = {r['name']: r['number'] for r in current['document']['workspace_selection']}
    events = click('workspace_image_roles', revision=current['revision'],
                   test_numbers=[numbers[f'plastic{i}'] for i in (3, 4, 5)], inference_numbers=[numbers['plastic6']])
    review = card(events, 'experiments.draft_presentation')
    assert review and review['draft_ready'], events[-1]
    run = click('experiment_confirm', revision=review['draft_revision'], review_token=review['draft_review_token'])
    task_id = card(run, 'experiments.run')['experiment_task_id']
    task = wait_task(base.tasks, sid, task_id)
    assert task['status'] == 'succeeded', task
    identifier = task['experiment_id']
    archived = base.service.get(identifier)['config']['workspace_evidence']
    assert len(archived['selection']) == 9 and len(archived['inference_reserve']) == 1
    preview = click('inference_from_reserve', experiment_id=identifier)
    draft = json.loads(card(preview, 'experiments.inference_presentation')['inference_card_json'])
    assert draft['probe_id'] and not draft['ready']
    reviewed = click('inference_probe', action='disable', revision=draft['revision'], probe_id=draft['probe_id'])
    draft = json.loads(card(reviewed, 'experiments.inference_presentation')['inference_card_json'])
    assert draft['ready'], draft['todo']
    prediction = click('inference_confirm', revision=draft['revision'], review_token=draft['review_token'])
    run_id = card(prediction, 'experiments.inference_run')['inference_run_id']
    service = base.inference.service
    assert wait(service, identifier, run_id)['status'] == 'succeeded'
    output = BytesIO()
    service.export(identifier, run_id, output=output)
    with ZipFile(output) as bundle:
        result = json.loads(bundle.read('result.json'))
        assert result['run_id'] == run_id and len(result['files']) == 1
        assert '0.png' in bundle.namelist()
    assert not model.requests
