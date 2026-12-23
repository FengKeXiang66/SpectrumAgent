"""Saved manual and imported truth share the train-only Study/experiment path."""
import json
from pathlib import Path

import numpy as np
import pytest

from test_experiment_conversation import AgentStore, application, enable_kit, machine_for, ScriptedModel, tool, wait_task, workspace
from backend.database import connect_database
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import image_samples
from spectrumagent.experiments.study import group_kind
from spectrumagent.experiments.workspace_training import prepare
from spectrumagent import projects
from test_data_intake import source, session
from test_experiment_study import chat, until


def imported(app, tmp_path, count=6, *, prepare_training=True):
    images, annotations = source(tmp_path, count)
    owner, send = session(app)
    # Training starts from confirmed project labels. Live planning and confirmation
    # require an active session and a user event, outside this offline fixture.
    database = app.state.experiments.paths.database
    with connect_database(database) as db:
        project = projects.current(db)
    labels = LabelStore(database).ensure_names(project, ['pe', 'pet'])
    assert {row['name'] for row in labels} == {'pe', 'pet'}
    reply, _ = send(f'导入 "{images}"')
    intake = reply['data_intake']['id']
    send(f'选择导入方式 {intake} 已有标注')
    send(f'标注 "{annotations}"')
    reply, _ = send(f'使用已配对标注 {intake}')
    if prepare_training:
        send('接下来对数据进行预处理')
    return owner, app.state.agent_tools.experiment_dialogue, send


def test_workspace_training_tool_and_d_numbers_beyond_first_hundred(application, tmp_path, monkeypatch):
    sid, base, send = imported(application, tmp_path, 15, prepare_training=False)
    registry = application.state.dataset_registry
    catalog = registry.catalog()['datasets']
    names = [f'PE_{index:02}' for index in range(1, 9)] + [f'PP_{index:02}' for index in range(1, 8)]
    rows = [dict(row, display_name=name) for row, name in zip(catalog, names)]
    desired = [row['id'] for row in rows[:12]]
    preceding = [dict(rows[0], display_name=f'先导入 {i}') for i in range(130)]
    pages = []

    def paged_catalog(*, limit=100, offset=0):
        pages.append(offset)
        return {'datasets': (preceding+rows)[offset:offset+limit], 'total':145}

    monkeypatch.setattr(registry, 'catalog', paged_catalog)
    send('用 D131–D142 的已标注图新建训练方案')
    assert pages == [0, 100]
    assert [row['cube_id'] for row in base._read(sid)['document']['workspace_selection']] == desired
    send('用 D131-D142 的已标注图新建训练方案')
    assert pages == [0, 100, 0, 100]
    assert [row['cube_id'] for row in base._read(sid)['document']['workspace_selection']] == desired

    def choose(messages):
        page = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
        assert page['dataset_count'] == 145 and page['dataset_131_name'] == 'PE_01'
        assert page['dataset_142_name'] == 'PP_04' and page['dataset_142_workflow_status'] == '已标注，可配置训练'
        return tool('experiments.workspace_training_prepare',
                    {'cube_ids': [page[f'dataset_{i}_ref'] for i in range(131, 143)], 'no_defaults': True})

    model = ScriptedModel(tool('datasets.list', {'offset':100}), choose)
    events = list(machine_for(application, sid, model).message(content='用 PE_01 到 PP_04 这 12 张已标注图新建训练方案'))
    assert events[-1][0] == 'clarify' and pages[-1] == 100, events
    local = next(row['result_summary'] for event, row in events if event == 'step' and row['tool'] == 'datasets.list')
    assert local['dataset_142_workflow_status'] == 'need_preprocess'
    result = base._read(sid)['document']
    assert [row['cube_id'] for row in result['workspace_selection']] == desired and not result['model']
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None


def test_workspace_training_tool_rejects_foreign_and_work_session(application, tmp_path, monkeypatch):
    sid, base, _ = imported(application, tmp_path, 2, prepare_training=False)
    registry = application.state.dataset_registry
    foreign_project = projects.Projects(base.database).create('其他项目')['id']
    foreign_dir = tmp_path / 'foreign'
    foreign_dir.mkdir()
    images, _ = source(foreign_dir, 1)
    with projects.bind(foreign_project):
        foreign = str(registry.import_path(str(images)).datasets[0].id)
    call = tool('experiments.workspace_training_prepare', {'cube_ids': [foreign]})
    events = list(machine_for(application, sid, ScriptedModel(enable_kit('experiment'), call)).message(content='选指定图建草稿'))
    assert events[-1][1]['code'] == 'RESOURCE_NOT_FOUND' and not base._read(sid)['document']

    machine = machine_for(application, sid, ScriptedModel(call))
    monkeypatch.setattr(machine.tools, 'work', True)
    events = list(machine.message(content='选指定图建草稿'))
    assert events[-1][1]['code'] == 'SESSION_SCOPE_MISMATCH' and not base._read(sid)['document']


def test_workspace_training_names_stale_sample_and_split_compares_last_revision(application, tmp_path, monkeypatch):
    sid, base, _ = imported(application, tmp_path, 4)
    registry, sessions = application.state.dataset_registry, application.state.annotation_sessions
    sources = base._read(sid)['document']['workspace_selection']
    cube = sources[0]['cube_id']
    with monkeypatch.context() as scoped:
        def stale(*_args, **_kwargs):
            from contextlib import contextmanager

            @contextmanager
            def lease():
                raise DataError('SEGMENTATION_STALE', f'过期来源 {tmp_path / "private.hdr"}')
                yield
            return lease()

        scoped.setattr(sessions.resources, 'lease', stale)
        with pytest.raises(DataError) as failure:
            prepare(base, registry, sessions, sid, [cube])
        assert failure.value.code == 'SEGMENTATION_STALE'
        assert registry.display_names()[cube] in failure.value.payload.detail
        assert str(tmp_path) not in failure.value.payload.detail

    base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'],
                                preprocessing=[{'op':'l2'}], model={'n_components':2}))
    before = base._read(sid)['document']
    from spectrumagent.experiments.workspace_training import split
    split(base, sid, [1])
    after = base._read(sid)
    assert json.loads(after['previous_document_json']) == before
    card = base.draft_presentation(sid, base.view(sid))
    detail = card['draft_split_detail']
    assert detail['test_total'] == 1 and detail['test_items'][0]['number'] == 1
    assert detail['test_class_counts'] == dict.fromkeys(detail['test_items'][0]['counts'], 1)
    assert '[训练]' in card['draft_images'] and '[测试]' in card['draft_images']
    assert '工作台按图片编号' in card['draft_summary'] and str(tmp_path) not in str(detail)
    assert '测试输入已更新' in card['draft_changes']
    assert 'l2' not in card['draft_changes'] and '模型参数' not in card['draft_changes']


def test_saved_masks_study_split_adopt_and_train(application, tmp_path, monkeypatch):
    owner, dialogue, send = imported(application, tmp_path)
    record = dialogue._read(owner)
    assert not record['document'].get('test')
    assert dialogue.view(owner)['can_study'] and not dialogue.view(owner)['can_run']
    config = dialogue._config(record, training_only=True)
    assert group_kind(config, {'grouping': 'auto'}) == 'image'
    data = image_samples(config.train, np.array(config.wavelengths_nm), config.classes)
    assert len(data.y) == sum(sum(row['counts'].values()) for row in record['document']['workspace_selection'])
    for member, row in zip(config.train.members, record['document']['workspace_selection']):
        saved = application.state.annotation_sessions.working(row['cube_id'])
        with np.load(member.roi_path) as archive:
            assert np.array_equal(archive['region_map'] > 0, saved['label_map'] >= 0)
            assert np.all(archive['label_map'][saved['label_map'] < 0] == 0)
        assert member.sample_id == member.header_path
    # Shared extraction settings do not invent a held-out test set.
    dialogue.update(owner, DraftUpdate(expected_revision=record['revision'],
                    train={'kind': 'roi_images', 'sampling_stride': 2}))
    assert 'test' not in dialogue._read(owner)['document']
    # Explicit numbered split persists and keeps all training classes.
    model = ScriptedModel(tool('experiments.workspace_split', {'test_numbers': [2,4]}))
    events = list(machine_for(application, owner, model).message(content='2、4测试，其他用来训练'))
    assert any(kind=='step' and data['tool']=='experiments.workspace_split' and data['status']=='ok' for kind,data in events),events
    assert not any(kind=='step' and data['tool']=='experiments.group_split' for kind,data in events)
    draft = next(json.loads(m['content'])['experiment_draft'] for m in model.requests[0][0]
                 if m['role'] == 'system' and m['content'].startswith('{"experiment_draft":'))
    assert [row['number'] for row in draft['workspace_selection']] == list(range(1,7))
    assert {key for row in draft['workspace_selection'] for key in row} == {'number','class_counts','role'}
    assert events[-1][0] == 'clarify', events
    record = dialogue._read(owner)
    assert len(record['document']['train']['members']) == 4
    assert len(record['document']['test']['members']) == 2
    assert dialogue.view(owner)['can_run']
    model = ScriptedModel(tool('experiments.workspace_split', {'test_numbers': [6]}))
    events = list(machine_for(application, owner, model).message(content='每类最后一张当测试'))
    assert events[-1][0]=='clarify'
    current = dialogue.workspace_selection(owner)
    assert [item['number'] for item in current if item['role']=='test'] == [6]
    from spectrumagent.experiments.workspace_training import split
    with pytest.raises(DataError) as invalid:
        split(dialogue, owner, [7])
    assert invalid.value.code=='INVALID_SPLIT'
    split(dialogue, owner, [2,4])
    record = dialogue._read(owner)
    members = {role: record['document'][role]['members'] for role in ('train', 'test')}
    dialogue.update(owner, DraftUpdate(expected_revision=record['revision'],
                    train={'kind': 'roi_images', 'neighborhood': 3, 'sampling_stride': 1}))
    record = dialogue._read(owner)
    assert all(record['document'][role]['members'] == members[role] and record['document'][role]['neighborhood'] == 3
               for role in ('train', 'test'))
    test_paths = {str(dialogue._source(record, m['roi_ref'])) for m in record['document']['test']['members']}
    real_load = np.load
    def no_test(file, *args, **kwargs):
        assert str(file) not in test_paths, 'Study read held-out labels'
        return real_load(file, *args, **kwargs)
    with monkeypatch.context() as scoped:
        scoped.setattr(np, 'load', no_test)
        model = ScriptedModel(tool('experiments.study_prepare', {'folds': 2, 'components_min': 1, 'components_max': 2}))
        events = list(machine_for(application, owner, model).message(content='发起寻优，折数 2，潜变量 1-2'))
        assert '确认探索性寻优' in events[-1][1]['question'], events
        chat(application, owner, '确认探索性寻优')
        identifier = dialogue.study.latest(owner)['study_id']
        result = until(dialogue.study, owner, identifier)
        assert result['status'] == 'succeeded', result
    adoption = chat(application, owner, '采用最高分候选新建正式训练',
                    enable_kit('experiment'), tool('experiments.study_adopt', {}))
    assert any(k=='step' and v.get('tool')=='experiments.study_adopt' and v.get('status')=='ok'
               for k,v in adoption),adoption
    assert dialogue.tasks.latest(owner) is None
    events = chat(application, owner, '确认执行')
    assert dialogue.tasks.latest(owner), events
    state = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert state['status'] == 'succeeded', json.dumps(state, ensure_ascii=False)
    archived = state['experiment_id']
    saved_config = dialogue.service.folder(archived) / 'config.json'
    before = saved_config.read_bytes()
    resume = AgentStore(dialogue.database).create_session()['id']
    chat(application, resume, '打开归档实验', enable_kit('results'),
         tool('experiments.history_select', {'experiment_id': archived}))
    assert not (dialogue._read(resume) or {}).get('document')
    events = chat(application, resume, '改成第 6 张用于测试', enable_kit('experiment'),
                  tool('experiments.workspace_split', {'test_numbers': [6]}))
    assert events[-1][0] == 'clarify', events
    assert [row['number'] for row in dialogue.workspace_selection(resume) if row['role'] == 'test'] == [6]
    assert saved_config.read_bytes() == before and dialogue.tasks.latest(resume) is None


def test_manual(application, tmp_path):
    from spectrumagent.annotation.engines.superpixels import Parameters
    from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
    images, _ = source(tmp_path, 2)
    owner, send = session(application)
    reply, _ = send(f'导入 "{images}"')
    send(f'选择导入方式 {reply["data_intake"]["id"]} 未标注')
    registry, sessions = application.state.dataset_registry, application.state.annotation_sessions
    cubes = [row['id'] for row in registry.catalog()['datasets']]
    with connect_database(registry.database) as db:
        project = db.execute('SELECT project_id FROM dataset_registry WHERE id=?', (cubes[0],)).fetchone()[0]
    store = LabelStore(registry.database)
    labels = [store.add(SimpleLabelRequest(project_id=project, name=name, color_hex='#2288cc'))['id'] for name in ('PE', 'PET')]
    for cube in cubes:
        application.state.segmentation_resources.prepare(cube, Parameters(n_segments=4, pca_components=3))
        mask = np.zeros((8,8), bool); mask[1:3, 1:3] = True
        sessions.edit(cube, mask, action='confirm', label_id=labels[cubes.index(cube)])
    sessions.save(cubes[0])
    dialogue = application.state.agent_tools.experiment_dialogue
    reply, _ = send('标注完成了')
    assert '两个不同的已标注前景类' in reply['content'] and '仍有 1 张未保存' in reply['content']
    events = chat(application, owner, '发起寻优', tool('experiments.workspace_training_prepare', {}))
    assert '至少需要两个' in events[-1][1]['detail'], events
    # Binding the experiment kit can initialize an empty, inactive source record.
    record = dialogue._read(owner)
    assert not record or (not record['active'] and record['revision'] == 0
                          and not record['document'] and not record['sources'])
    assert dialogue.confirmation(owner, 'experiment') is None
    assert not any(event.get('tool') == 'experiments.draft_presentation' for _, event in events)
    for cube in cubes:
        other = np.zeros((8,8), bool); other[5:7, 5:7] = True
        sessions.edit(cube, other, action='confirm', label_id=labels[cubes.index(cube)])
        sessions.save(cube)
    for text in ('我已经对数据标注完毕', '标注完成了', '标完了', '已经标好了'):
        reply, _ = send(text)
        assert reply['data_intake']['ready_count'] == 2
    chat(application, owner, '预处理用默认的', tool('experiments.workspace_training_prepare', {}))
    dialogue = application.state.agent_tools.experiment_dialogue
    assert dialogue.view(owner)['can_study']
    record = dialogue._read(owner)
    assert all(sum(row['counts'].values()) == 8 for row in record['document']['workspace_selection'])
    # Editing the canvas cannot silently change an existing training snapshot.
    sessions.edit(cubes[0], other, action='confirm', label_id=labels[0])
    assert dialogue._config(record, training_only=True)
    with pytest.raises(DataError, match='保存'):
        prepare(dialogue, registry, sessions, owner, cubes)


def test_region_split_keeps_annotation_identity_and_study_folds(application, tmp_path, monkeypatch):
    from spectrumagent.experiments.study import make_folds
    from spectrumagent.experiments.workspace_training import split
    def adjacent(folder, count, source=source):
        images, annotations = source(folder, count)
        for file in annotations.glob('*.json'):
            doc = json.loads(file.read_text('utf8'))
            # Five touching objects of one class would merge in a component mask.
            doc['shapes'] = [dict(doc['shapes'][0], points=[[x, y], [x+1, y+2]])
                             for x, y in [(0,0), (2,0), (4,0), (0,3), (2,3)]]
            file.write_text(json.dumps(doc), encoding='utf8')
        return images, annotations
    monkeypatch.setattr('test_workspace_training.source', adjacent)
    sid, dialogue, _ = imported(application, tmp_path, count=2)
    application.state.agent_sessions.activate(sid)
    model = ScriptedModel(tool('experiments.workspace_split', {'region_test_fraction': .2}))
    events = list(machine_for(application, sid, model).message(content='请按每张图内标注区域固定留出20%测试'))
    assert len(model.requests) == 1
    names = {t['function']['name'] for t in model.requests[0][1]}
    assert 'experiments.workspace_split' in names and 'dialogue.delegate' not in names
    assert any(k == 'step' and v['tool'] == 'experiments.workspace_split' and v['status'] == 'ok'
               for k, v in events), events
    record = dialogue._read(sid)
    assert dialogue.view(sid)['can_run'], dialogue.view(sid)
    config = dialogue._config(record)
    assert config.test_usage == 'development_regression'
    with pytest.raises(DataError, match='独立测试'):
        dialogue.update(sid, DraftUpdate(expected_revision=record['revision'], test_usage='independent_test'))
    assert dialogue._read(sid)['revision'] == record['revision']
    def read(side):
        return image_samples(side, np.array(config.wavelengths_nm), config.classes)
    train, test = read(config.train), read(config.test)
    def regions(data):
        return {(r['source'], r['region']) for r in data.origins}
    assert len(regions(train)) == 8 and len(regions(test)) == 2
    assert len(set(test.y)) == 2
    assert not regions(train) & regions(test)
    assert len(train.y)+len(test.y) == sum(sum(r['counts'].values()) for r in record['document']['workspace_selection'])
    study = dialogue._config(record, training_only=True)
    assert regions(read(study.train)) == regions(train)
    kind = group_kind(study, {'grouping':'auto'})
    assert kind == 'region'
    groups, folds, _, _ = make_folds(train, kind, {'folds':2, 'seed':42}, study)
    for a, b in folds:
        assert not set(groups[a]) & set(groups[b])
    split(dialogue, sid, region_test_fraction=.2)
    assert dialogue._read(sid)['document']['train'] == record['document']['train']
    model = ScriptedModel(tool('experiments.study_prepare', {'folds':2, 'components_min':1, 'components_max':2}))
    events = list(machine_for(application, sid, model).message(content='准备两折寻优'))
    assert '确认探索性寻优' in events[-1][1].get('question',''), events
    assert not dialogue.tasks.latest(sid)
    chat(application, sid, '确认探索性寻优')
    job = dialogue.study.latest(sid)
    result = until(dialogue.study, sid, job['study_id'])
    assert result['status'] == 'succeeded', result
    adoption = chat(application, sid, '采用最高分候选新建正式训练',
                    enable_kit('experiment'), tool('experiments.study_adopt', {}))
    assert any(k == 'step' and v['tool'] == 'experiments.study_adopt' and v['status'] == 'ok'
               for k, v in adoption), adoption
    assert dialogue._read(sid)['document']['test'] == record['document']['test']
    assert not dialogue.tasks.latest(sid)
    events = chat(application, sid, '确认训练')
    assert dialogue.tasks.latest(sid), events
    state = wait_task(dialogue.tasks, sid, dialogue.tasks.latest(sid))
    assert state['status'] == 'succeeded', state
    trained = dialogue.service.get(state['experiment_id'])
    assert trained['metrics']['test']['n'] == len(test.y)


def test_training_question_after_import_uses_only_main_model(application, tmp_path):
    from spectrumagent.agent.llm import ChatResult
    sid, dialogue, _ = imported(application, tmp_path, count=2)
    application.state.agent_sessions.activate(sid)
    model = ScriptedModel(ChatResult(content='可以按区域探索性划分。', finish_reason='stop', tool_calls=[]))
    events = list(machine_for(application, sid, model).message(content='每类只有一张图，能不能图内划分出百分之20%的样本固定为测试集？'))
    assert len(model.requests) == 1
    assert 'experiments.workspace_split' in {t['function']['name'] for t in model.requests[0][1]}
    assert 'annotation.guide' not in {t['function']['name'] for t in model.requests[0][1]}
    assert events[-1][1].get('content') == '可以按区域探索性划分。', events
    assert not dialogue._read(sid)['document'].get('test')


def test_legacy_workspace_without_region_ids_keeps_original_draft(application, tmp_path, monkeypatch):
    from spectrumagent.experiments import workspace_training
    original = workspace_training.save_arrays

    def legacy(path, **arrays):
        arrays.pop('annotation_regions')
        original(path, **arrays)

    monkeypatch.setattr(workspace_training, 'save_arrays', legacy)
    sid, dialogue, _ = imported(application, tmp_path, count=2)
    before = dialogue._read(sid)
    model = ScriptedModel(tool('experiments.workspace_split', {'region_test_fraction': .2}))
    events = list(machine_for(application, sid, model).message(content='按图内区域留出20%'))
    assert events[-1][0] == 'clarify' and '重新建立训练方案' in events[-1][1]['question'], events
    assert dialogue._read(sid)['document'] == before['document']
    assert dialogue._read(sid)['revision'] == before['revision']


def test_spatial_preview_adjust_apply(application, tmp_path):
    from fastapi.testclient import TestClient
    from test_ui_actions import action, step
    from spectrumagent.experiments.spatial_split import latest

    sid, dialogue, _ = imported(application, tmp_path, count=2)
    client = TestClient(application, headers={'Authorization':'Bearer '+application.state.testing_identity.token})
    application.state.agent_sessions.activate(sid)
    revision = dialogue._read(sid)['revision']
    def preview(text, **params):
        model = ScriptedModel(tool('experiments.workspace_split', {'spatial':params}))
        events = list(machine_for(application, sid, model).message(content=text))
        assert events[-1][0] == 'clarify', events
        assert 'mask' not in str(model.requests[0][0])
        return latest(dialogue, sid, revision)
    card = preview('左半边测试', axis='vertical', position=.5, test_side='before')
    assert card['test_regions'] == card['training_regions'] == 2
    url = f"/api/v1/agent/sessions/{sid}/spatial-preview/{card['spatial_id']}/1"
    response = client.get(url)
    assert response.status_code == 200, response.text
    view = response.json()
    assert len(view['regions']) == 2 and view['mask'] and 'hdr' not in view
    card2 = preview('仅第二张往右移动5%', shift=.05, image_number=2)
    assert client.get(url).status_code >= 400
    assert json.loads(card2['spatial_json'])['overrides'] == {'2':.55}
    horizontal = preview('改为上半部分测试', axis='horizontal', position=.5)
    assert horizontal['invalid_images'] and horizontal['crossing'] == 4
    action(client, sid, 'spatial_apply', preview_id=horizontal['spatial_id'])
    assert dialogue._read(sid)['revision'] == revision
    vertical = preview('恢复竖线，按整图', axis='vertical', basis='image')
    events = action(client, sid, 'spatial_move', preview_id=vertical['spatial_id'], position=.47)
    moved = step(events, 'experiments.workspace_split')
    assert json.loads(moved['spatial_json'])['position'] == .47
    assert dialogue._read(sid)['revision'] == revision
    events = action(client, sid, 'spatial_apply', preview_id=moved['spatial_id'])
    assert '空间分界线' in step(events, 'experiments.draft_presentation')['draft_summary'], events
    record = dialogue._read(sid)
    config = dialogue._config(record)
    assert record['revision'] == revision+1
    assert all(m.region_split.test_ids == [1] for m in config.train.members)
    assert group_kind(config, {'grouping':'auto'}) == 'region'
    assert not dialogue.tasks.latest(sid)
    action(client, sid, 'spatial_apply', preview_id=moved['spatial_id'])
    assert dialogue._read(sid)['revision'] == revision+1


def test_numbered_workspace_split_has_no_reference_permission_target(application, tmp_path):
    from structlog.testing import capture_logs
    from spectrumagent.agent.annotation_dialogue import route, Turn
    from spectrumagent.agent.annotation_planner import preview_tools

    sid, dialogue, _ = imported(application, tmp_path, count=6)
    application.state.agent_sessions.activate(sid)
    text = '将第2张设为测试，其余用于训练'
    before = dialogue._read(sid)
    model = ScriptedModel(tool('experiments.workspace_split', {'test_numbers': [2]}))
    machine = machine_for(application, sid, model)
    assert route(machine, text) is None
    with capture_logs() as logs:
        events = list(machine.message(content=text))
    assert len(model.requests) == 1
    names = {t['function']['name'] for t in model.requests[0][1]}
    assert 'experiments.workspace_split' in names and 'references.plan' not in names
    steps = [v for k, v in events if k == 'step' and v['tool'] != 'experiments.draft_presentation']
    assert [v['tool'] for v in steps] == ['experiments.workspace_split']
    assert steps[0]['status'] == 'ok' and steps[0]['result_summary']['test_count'] == 1
    after = dialogue._read(sid)
    assert after['revision'] == before['revision'] + 1
    assert len(after['document']['train']['members']) == 5
    assert [m['roi_ref'] for m in after['document']['test']['members']] == [
        before['document']['workspace_selection'][1]['roi_ref']]
    assert not dialogue.tasks.latest(sid)
    trace = [r for r in logs if r['event'].startswith('agent_route_')]
    assert len({r['trace_id'] for r in trace}) == 1
    assert set(trace[0]['visible']) == names
    assert trace[1]['selected'] == ['experiments.workspace_split']
    assert trace[-1]['route'] == 'workflow' and trace[-1]['error_code'] is None
    assert text not in str(trace)
    # A real R handle still enables the permission tool. Its ownership is
    # independently verified by reference_dialogue.selected on execution.
    turn = Turn(machine, '请把 R0123456789 保留为独立测试')
    assert 'references.plan' in {t['function']['name'] for t in preview_tools(turn)}
