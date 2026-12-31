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
from test_experiment_study import until


def adopt_best(app, sid):
    study = app.state.agent_tools.experiment_dialogue.study
    identifier = study.latest(sid)['study_id']
    saved = study.result(sid, identifier)
    return chat(app, sid, '采用最高分候选新建正式训练', tool('experiments.study_adopt', {
        'study_id': identifier, 'candidate_id': saved['best']}))


def request(app, sid, model, **body):
    from test_single_loop_agent import journaled
    return journaled(app, sid, body, model)


def chat(app, sid, text, *replies):
    return request(app, sid, ScriptedModel(*replies), content=text)


def confirm_study(app, sid):
    preview = app.state.agent_tools.experiment_dialogue.study.draft_summary(sid)
    return request(app, sid, ScriptedModel(), ui_action=dict(
        kind='study_confirm', study_preview_id=preview['study_preview_id']))


def confirm_training(app, sid):
    plan = app.state.agent_tools.experiment_dialogue._read(sid)
    return request(app, sid, ScriptedModel(), ui_action=dict(
        kind='experiment_confirm', revision=plan['revision'], review_token=plan['review_turn']))


def imported(app, tmp_path, count=6, *, prepare_training=True):
    images, annotations = source(tmp_path, count)
    owner, send = session(app)
    # Intake is local. Training uses a journaled request with the live session binding.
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
        events = chat(app, owner, '用刚才导入的已标注原图建立训练方案',
                      tool('experiments.workspace_training_prepare', {'expected_count': count}))
        assert any(k == 'step' and row['tool'] == 'experiments.workspace_training_prepare'
                   and row['status'] == 'ok' for k, row in events), events
    return owner, app.state.agent_tools.experiment_dialogue, send


def test_workspace_training_tool_and_d_numbers_beyond_first_hundred(application, tmp_path, monkeypatch):
    sid, base, _ = imported(application, tmp_path, 15, prepare_training=False)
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

    def choose(messages):
        page = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
        assert page['dataset_count'] == 145 and page['dataset_131_name'] == 'PE_01'
        assert page['dataset_142_name'] == 'PP_04' and page['dataset_142_workflow_status'] == '已标注，可配置训练'
        return tool('experiments.workspace_training_prepare',
                    {'cube_ids': [page[f'dataset_{i}_ref'] for i in range(131, 143)], 'no_defaults': True})

    model = ScriptedModel(tool('datasets.list', {'offset':100}), choose)
    events = request(application, sid, model, content='用 D131–D142（PE_01 到 PP_04）这 12 张已标注图新建训练方案')
    assert events[-1][0] == 'done' and pages[-1] == 100, events
    local = next(row['result_summary'] for event, row in events if event == 'step' and row['tool'] == 'datasets.list')
    assert local['dataset_142_workflow_status'] == 'need_preprocess'
    result = base._read(sid)['document']
    assert [row['cube_id'] for row in result['workspace_selection']] == desired and not result['model']
    # The second request cannot silently replace the selection or enable a new preparation.
    from spectrumagent.agent.llm import ChatResult
    repeat = ScriptedModel(ChatResult(content='这批原图已有方案。', finish_reason='stop'))
    before = base._read(sid)
    request(application, sid, repeat, content='用 D131-D142 的已标注图新建训练方案')
    assert 'experiments.workspace_training_prepare' not in {t['function']['name'] for t in repeat.requests[0][1]}
    assert base._read(sid) == before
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
    assert events[-1][1]['code'] == 'RESOURCE_NOT_FOUND' and not (base._read(sid) or {}).get('document')

    machine = machine_for(application, sid, ScriptedModel(call))
    monkeypatch.setattr(machine.tools, 'work', True)
    events = list(machine.message(content='选指定图建草稿'))
    assert events[-1][1]['code'] == 'SESSION_SCOPE_MISMATCH' and not (base._read(sid) or {}).get('document')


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


def test_roi_grid_mapping_tracks_step_until_each_value_is_overridden(application, tmp_path):
    owner, dialogue, _ = imported(application, tmp_path, count=4)
    record = dialogue._read(owner)
    assert record['document']['axis']['kind'] == 'saved_native'

    def change(step, window, tolerance, **patch):
        revision = dialogue._read(owner)['revision']
        view = dialogue.update(owner, DraftUpdate(expected_revision=revision,
            axis=dict(kind='grid', start_nm=1000, stop_nm=1050, step_nm=step), **patch))
        assert view['can_review'] and view['missing_count'] == 0, view['question']
        saved = dialogue._read(owner)
        config = dialogue._config(saved)
        for role in ('train', 'test'):
            spec = saved['document'][role]
            assert (spec['mapping_window_nm'], spec['nearest_tolerance_nm']) == (window, tolerance)
            actual = getattr(config, role)
            assert (actual.mapping_window_nm, actual.nearest_tolerance_nm) == (window, tolerance)
        assert '映射窗口 ' + str(float(window)) in view['plan']
        return config

    change(5, 5, 5, test_numbers=[2, 4])
    # Native channels are 10 nm apart. Exercise actual mapping, including targets 4 nm away.
    fine = change(2, 2, 5.0001)
    for spec in (fine.train, fine.test):
        assert len(image_samples(spec, np.asarray(fine.wavelengths_nm), fine.classes).y)
    # Explicitly re-enter the automatic value. Numeric equality cannot establish intent.
    dialogue.update(owner, DraftUpdate(expected_revision=dialogue._read(owner)['revision'],
                    train=dict(kind='roi_images', mapping_window_nm=2)))
    change(10, 2, 10)
    change(5, 2, 8, test=dict(kind='roi_images', nearest_tolerance_nm=8))
    change(2, 2, 8)

    # Archive the auto-filled configuration and read it through the ENVI inference defaults.
    change(2, 2, 5.0001, train=dict(kind='roi_images', mapping_window_nm=None, nearest_tolerance_nm=None))
    reviewed = dialogue.presented(owner, 'grid-review')
    assert reviewed['can_run'], reviewed['question']
    card = dialogue.draft_presentation(owner, reviewed)
    assert '映射窗口 2 nm' in card['draft_summary'] and '最近通道容差 5.0001 nm' in card['draft_summary']
    events = confirm_training(application, owner)
    assert dialogue.tasks.latest(owner), events
    state = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert state['status'] == 'succeeded', state
    identifier = state['experiment_id']
    archived = dialogue.service.get(identifier)['config']
    assert 'grid_auto_fields' not in archived
    assert archived['test']['nearest_tolerance_nm'] == 5.0001
    inference = dialogue.inference.config(owner, row=dict(sources={'I1': str(fine.test.members[0].header_path)}),
        document=dict(model_id=identifier, input=dict(kind='envi', source_refs=['I1'])))
    assert (inference.input.mapping_window_nm, inference.input.nearest_tolerance_nm) == (2., 5.0001)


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
    events = request(application, owner, model, content='2、4测试，其他用来训练')
    assert any(kind=='step' and data['tool']=='experiments.workspace_split' and data['status']=='ok' for kind,data in events),events
    assert not any(kind=='step' and data['tool']=='experiments.group_split' for kind,data in events)
    draft = next(json.loads(m['content'])['experiment_draft'] for m in model.requests[0][0]
                 if m['role'] == 'system' and m['content'].startswith('{"experiment_draft":'))
    assert [row['number'] for row in draft['workspace_selection']] == list(range(1,7))
    assert {key for row in draft['workspace_selection'] for key in row} == {
        'number', 'class_counts', 'role', 'annotation_version', 'registry_version'}
    assert events[-1][0] == 'done', events
    record = dialogue._read(owner)
    assert len(record['document']['train']['members']) == 4
    assert len(record['document']['test']['members']) == 2
    assert dialogue.view(owner)['can_run']
    model = ScriptedModel(tool('experiments.workspace_split', {'test_numbers': [6]}))
    events = request(application, owner, model, content='每类最后一张当测试')
    assert events[-1][0]=='done'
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
        model = ScriptedModel(enable_kit('experiment', 'study'),
                              tool('experiments.study_prepare', {'folds': 2, 'components_min': 1, 'components_max': 2}))
        events = request(application, owner, model, content='发起寻优，折数 2，潜变量 1-2')
        assert '确认探索性寻优' in events[-1][1]['question'], events
        confirm_study(application, owner)
        identifier = dialogue.study.latest(owner)['study_id']
        result = until(dialogue.study, owner, identifier)
        assert result['status'] == 'succeeded', result
    adoption = adopt_best(application, owner)
    assert any(k=='step' and v.get('tool')=='experiments.study_adopt' and v.get('status')=='ok'
               for k,v in adoption),adoption
    assert dialogue.tasks.latest(owner) is None
    events = confirm_training(application, owner)
    assert dialogue.tasks.latest(owner), events
    state = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert state['status'] == 'succeeded', json.dumps(state, ensure_ascii=False)
    archived = state['experiment_id']
    saved_config = dialogue.service.folder(archived) / 'config.json'
    before = saved_config.read_bytes()
    resume = AgentStore(dialogue.database).create_session()['id']
    application.state.agent_sessions.activate(resume)
    chat(application, resume, '打开归档实验', enable_kit('results'),
         tool('experiments.history_select', {'experiment_id': archived}))
    assert not (dialogue._read(resume) or {}).get('document')
    events = chat(application, resume, '改成第 6 张用于测试', enable_kit('experiment', 'workspace'),
                  tool('experiments.workspace_split', {'test_numbers': [6]}))
    assert events[-1][0] == 'done', events
    assert [row['number'] for row in dialogue.workspace_selection(resume) if row['role'] == 'test'] == [6]
    assert saved_config.read_bytes() == before and dialogue.tasks.latest(resume) is None


def test_split_uses_file_stamps_until_training(application, tmp_path, monkeypatch):
    from spectrumagent.experiments import workspace_evidence, image_preview, inputs
    sid, dialogue, _ = imported(application, tmp_path, count=18)
    record = dialogue._read(sid)
    binaries = {Path(record['sources'][m['data_ref']]).resolve() for m in record['document']['train']['members']}
    hashed = []
    original = inputs.sha256

    def count(path, check=None):
        if Path(path).resolve() in binaries:
            hashed.append(Path(path).resolve())
        return original(path, check)

    for module in (inputs, workspace_evidence):
        monkeypatch.setattr(module, 'sha256', count)
    assert image_preview.preview(dialogue, sid, [2,4], mode='images')['can_apply']
    chat(application, sid, '整图划分', tool('experiments.workspace_split', {'test_numbers':[2,4]}))
    assert dialogue._read(sid)['review_turn']
    assert not hashed, len(hashed)
    chat(application, sid, '更新测试和预留编号', tool('experiments.draft_update', {
        'expected_revision':dialogue._read(sid)['revision'], 'test_numbers':[2,5], 'inference_numbers':[3]}))
    updated = dialogue._read(sid)
    assert updated['revision'] == record['revision'] + 2 and updated['review_turn']
    assert not hashed, len(hashed)
    confirm_training(application, sid)
    task = dialogue.tasks.latest(sid)
    assert task and wait_task(dialogue.tasks, sid, task)['status']=='succeeded'
    reserved = updated['document']['inference_reserve'][0]['member']['data_ref']
    assert set(hashed) == binaries - {Path(updated['sources'][reserved]).resolve()}


def test_split_rejects_incomplete_pins_and_modified_files(application, tmp_path):
    import os
    from copy import deepcopy
    from spectrumagent.experiments import workspace_evidence, image_preview, workspace_training
    sid, dialogue, _ = imported(application, tmp_path)
    record = dialogue._read(sid)
    for field in ('stamps','header_hash','source_hash','roi_sha256'):
        bad = deepcopy(record)
        bad['document']['workspace_selection'][0].pop(field)
        with pytest.raises(DataError) as error:
            workspace_evidence.check_files(bad, trust_unchanged_stamps=True)
        assert error.value.code=='EXPERIMENT_INPUT_CHANGED'
    path = Path(record['sources'][record['document']['train']['members'][0]['data_ref']])
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns+2_000_000_000))
    assert image_preview.preview(dialogue, sid, [2,4])['issue_code']=='EXPERIMENT_INPUT_CHANGED'
    with path.open('ab') as stream:
        stream.write(b'x')
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(DataError) as error:
        workspace_training.split(dialogue, sid, [2,4])
    assert error.value.code=='EXPERIMENT_INPUT_CHANGED'
    assert dialogue._read(sid)==record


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
    from spectrumagent.agent.training_handoff import inspect
    def assessment():
        with connect_database(dialogue.database) as db:
            return inspect(db, machine_for(application, owner, ScriptedModel()).tools, project, '')
    incomplete = assessment()
    assert not incomplete.ready and incomplete.summary['annotated_count'] == incomplete.summary['class_count'] == 1
    assert '1 张未保存' in incomplete.answer
    events = chat(application, owner, '用这两张原图准备训练方案',
                  tool('experiments.workspace_training_prepare', {}))
    assert '未保存' in str(events), events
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
    assert assessment().ready and assessment().summary['annotated_count'] == 2
    chat(application, owner, '用工作台图片建训练方案，预处理用默认的',
         tool('experiments.workspace_training_prepare', {}))
    dialogue = application.state.agent_tools.experiment_dialogue
    assert dialogue.view(owner)['can_study']
    record = dialogue._read(owner)
    assert all(sum(row['counts'].values()) == 8 for row in record['document']['workspace_selection'])
    # Editing the canvas cannot silently change an existing training snapshot,
    # and Stage 2B version checks reject training on unsaved canvas edits.
    from spectrumagent.experiments.conversation import DraftIssue
    assert dialogue._config(record, training_only=True)
    sessions.edit(cubes[0], other, action='confirm', label_id=labels[0])
    with pytest.raises(DraftIssue, match='标注版本'):
        dialogue._config(record, training_only=True)
    with pytest.raises(DataError, match='保存'):
        prepare(dialogue, registry, sessions, owner, cubes)


@pytest.mark.parametrize('method', [None, 'region_mean', 'region_median', 'eroded_mean'])
def test_region_split_keeps_annotation_identity_and_study_folds(application, tmp_path, monkeypatch, method):
    from spectrumagent.experiments.study import make_folds
    from spectrumagent.experiments.workspace_training import split
    def adjacent(folder, count, source=source):
        images, annotations = source(folder, count)
        for file in annotations.glob('*.json'):
            doc = json.loads(file.read_text('utf8'))
            # Five touching objects of one class would merge in a component mask.
            doc['shapes'] = [dict(doc['shapes'][0], points=[[x, y], [x+1, y+2]])
                             for x, y in [(0,0), (2,0), (4,0), (0,3), (2,3)]]
            if method == 'eroded_mean':
                doc['shapes'] = [dict(doc['shapes'][0], points=[[x,y],[x+3,y+3]])
                                 for x,y in [(0,0),(4,0),(0,4),(4,4)]]
            file.write_text(json.dumps(doc), encoding='utf8')
        return images, annotations
    monkeypatch.setattr('test_workspace_training.source', adjacent)
    sid, dialogue, _ = imported(application, tmp_path, count=2)
    application.state.agent_sessions.activate(sid)
    model = ScriptedModel(tool('experiments.workspace_split', {'region_test_fraction': .2}))
    events = request(application, sid, model, content='请按每张图内标注区域固定留出20%测试')
    assert len(model.requests) == 2
    names = {t['function']['name'] for t in model.requests[0][1]}
    assert 'experiments.workspace_split' in names and 'dialogue.delegate' not in names
    assert any(k == 'step' and v['tool'] == 'experiments.workspace_split' and v['status'] == 'ok'
               for k, v in events), events
    record = dialogue._read(sid)
    if method:
        patch = dict(expected_revision=record['revision'], train=dict(kind='roi_images', region_method=method))
        events = chat(application, sid, '改用每标注区域一条光谱', tool('experiments.draft_update', patch))
        assert any(k=='step' and v['tool']=='experiments.draft_update' and v['status']=='ok' for k,v in events)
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
    n_train = 6 if method == 'eroded_mean' else 8
    assert len(regions(train)) == n_train and len(regions(test)) == 2
    assert len(set(test.y)) == 2
    assert not regions(train) & regions(test)
    if method:
        assert train.unit == test.unit == 'region'
        assert (len(train.y), len(test.y)) == (n_train, 2)
    else:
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
    model = ScriptedModel(enable_kit('experiment', 'study'),
                          tool('experiments.study_prepare', {'folds':2, 'components_min':1, 'components_max':2}))
    events = request(application, sid, model, content='准备两折寻优')
    assert '确认探索性寻优' in events[-1][1].get('question',''), events
    assert not dialogue.tasks.latest(sid)
    confirm_study(application, sid)
    job = dialogue.study.latest(sid)
    result = until(dialogue.study, sid, job['study_id'])
    assert result['status'] == 'succeeded', result
    adoption = adopt_best(application, sid)
    assert any(k == 'step' and v['tool'] == 'experiments.study_adopt' and v['status'] == 'ok'
               for k, v in adoption), adoption
    assert dialogue._read(sid)['document']['test'] == record['document']['test']
    assert not dialogue.tasks.latest(sid)
    events = confirm_training(application, sid)
    assert dialogue.tasks.latest(sid), events
    state = wait_task(dialogue.tasks, sid, dialogue.tasks.latest(sid))
    assert state['status'] == 'succeeded', state
    trained = dialogue.service.get(state['experiment_id'])
    assert trained['metrics']['test']['n'] == len(test.y)
    assert trained['metrics']['test']['evaluation_unit'] == train.unit


def test_training_question_after_import_uses_only_main_model(application, tmp_path):
    from spectrumagent.agent.llm import ChatResult
    sid, dialogue, _ = imported(application, tmp_path, count=2)
    application.state.agent_sessions.activate(sid)
    model = ScriptedModel(ChatResult(content='可以按区域探索性划分。', finish_reason='stop', tool_calls=[]))
    events = request(application, sid, model, content='每类只有一张图，能不能图内划分出百分之20%的样本固定为测试集？')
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
    events = request(application, sid, model, content='按图内区域留出20%')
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
        events = request(application, sid, model, content=text)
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
    from spectrumagent.agent.annotation_dialogue import route
    from spectrumagent.agent.annotation_planner import PreviewContext

    sid, dialogue, _ = imported(application, tmp_path, count=6)
    application.state.agent_sessions.activate(sid)
    text = '将第2张设为测试，其余用于训练'
    before = dialogue._read(sid)
    model = ScriptedModel(tool('experiments.workspace_split', {'test_numbers': [2]}))
    machine = machine_for(application, sid, model)
    assert route(machine, text) is None
    with capture_logs() as logs:
        events = request(application, sid, model, content=text)
    assert len(model.requests) == 2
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
    choice = next(r for r in trace if r['event'] == 'agent_route_choice')
    assert choice['selected'] == ['experiments.workspace_split']
    assert trace[-1]['route'] == 'workflow' and trace[-1]['error_code'] is None
    assert text not in str(trace)
    # A live reference is eligible. A made-up or expired handle grants nothing.
    from types import SimpleNamespace
    from time import monotonic
    preview = PreviewContext(machine, '请把 R0123456789 保留为独立测试')
    assert 'references.plan' not in preview.candidates(SimpleNamespace(annotation=None))[0]
    preview.state.samples['R0123456789'] = ('source', 'sample', monotonic() + 30)
    assert 'references.plan' in preview.candidates(SimpleNamespace(annotation=None))[0]


def test_spatial_region_methods_keep_partition_and_use_only_selected_pixels(application, tmp_path, monkeypatch):
    from spectrumagent.experiments import spatial_split
    from test_ui_actions import action
    from fastapi.testclient import TestClient
    from spectrumagent.extraction import kernel

    sid, dialogue, _ = imported(application, tmp_path, count=2)
    application.state.agent_sessions.activate(sid)
    client = TestClient(application, headers={'Authorization':'Bearer '+application.state.testing_identity.token})
    def update(**fields):
        dialogue.update(sid, DraftUpdate(expected_revision=dialogue._read(sid)['revision'],
                                        train={'kind':'roi_images', **fields}))
        return dialogue._config(dialogue._read(sid))
    model = ScriptedModel(tool('experiments.workspace_split', {'spatial':dict(
        axis='vertical', position=.5, test_side='before')}))
    request(application, sid, model, content='左半边测试')
    card = spatial_split.latest(dialogue,sid,dialogue._read(sid)['revision'])
    action(client,sid,'spatial_apply',preview_id=card['spatial_id'])
    frozen = update(max_per_class=10)
    baseline = [m.region_split for m in frozen.train.members]
    assert all(p.test_ids==[1] and p.spatial.position==.5 for p in baseline)
    def load(spec):
        return image_samples(spec, np.asarray(frozen.wavelengths_nm), frozen.classes)
    pixels = update(neighborhood=1,max_per_class=None)
    refs = [load(pixels.train),load(pixels.test)]
    update(max_per_class=10)
    for method in ('region_mean','region_median','eroded_mean'):
        config = update(region_method=method)
        assert config.train.max_per_class is None
        assert [m.region_split for m in config.train.members] == baseline
        study = dialogue._config(dialogue._read(sid),training_only=True)
        assert study.train.region_method == config.test.region_method == method
        with monkeypatch.context() as guard:
            original = kernel.blocks
            def check_blocks(group, **kw):
                assert all(col>=4 for row,col in group.pixels)
                yield from original(group, **kw)
            guard.setattr(kernel,'blocks',check_blocks)
            observed = load(study.train)
        for data, raw in zip((observed,load(config.test)),refs):
            assert data.unit=='region' and len(data.X)==2
            for spectrum, origin in zip(data.X,data.origins):
                points = [i for i,r in enumerate(raw.origins) if r['source']==origin['source']
                          and r['region']==origin['region'] and (method!='eroded_mean' or
                          (1<=r['row']<=6 and r['col'] in (1,5,6)))]
                assert origin['pixel_count']==len(points)>0
                expected = np.median if method=='region_median' else np.mean
                np.testing.assert_allclose(spectrum,expected(raw.X[points].astype(float),axis=0),rtol=1e-6)
    with pytest.raises(DataError,match='腐蚀后为空'):
        load(update(region_method='eroded_mean',erosion_radius=2).test)
    for size in (3,1):
        config=update(neighborhood=size)
        assert config.train.region_method is config.test.region_method is None
        assert config.test.evaluation_unit == config.train.evaluation_unit == 'center_pixel'
        assert [m.region_split for m in config.train.members] == baseline
        assert len(load(config.train).X) == (4 if size==3 else len(refs[0].X))


@pytest.mark.parametrize('resume_action', ['spatial', 'study', 'random'])
def test_spatial_study_adoption_preserves_region_method_and_exact_masks(application, tmp_path, resume_action):
    from fastapi.testclient import TestClient
    from spectrumagent.api.project_paths import set_project_paths
    from spectrumagent.agent.experiment_context import draft_metadata
    from spectrumagent.agent.session_summary import session_summary
    from spectrumagent.experiments.workspace_training import split
    from test_ui_actions import action, step
    from spectrumagent.experiments.spatial_split import latest

    paths = application.state.experiments.paths
    with connect_database(paths.database) as db:
        project = projects.current(db)
    set_project_paths(paths, project, '', str(tmp_path/'output'))
    sid, dialogue, _ = imported(application, tmp_path, count=6)
    application.state.agent_sessions.activate(sid)
    client = TestClient(application, headers={'Authorization':'Bearer '+application.state.testing_identity.token})
    model = ScriptedModel(tool('experiments.workspace_split', {'spatial':dict(
        axis='vertical', position=.5, test_side='after')}))
    request(application, sid, model, content='右半边做测试')
    card = latest(dialogue,sid,dialogue._read(sid)['revision'])
    action(client,sid,'spatial_apply',preview_id=card['spatial_id'])
    old = dialogue._read(sid)
    masks = {side:old['document'][side]['members'] for side in ('train','test')}
    patch = dict(expected_revision=old['revision'],test=dict(kind='roi_images',region_method='region_mean'))
    events = chat(application,sid,'保留分界线，每个区域取平均谱',tool('experiments.draft_update',patch))
    summary = next(v['result_summary']['draft_summary'] for k,v in events
                   if k=='step' and v['tool']=='experiments.draft_presentation')
    assert '区域均值' in summary and '按标注区域评价' in summary and '空间分界线' in summary
    chat(application,sid,'准备两折寻优',enable_kit('experiment','study'),
         tool('experiments.study_prepare',dict(folds=2,components_min=1,components_max=2)))
    confirm_study(application, sid)
    result = until(dialogue.study, sid, dialogue.study.latest(sid)['study_id'])
    assert result['status']=='succeeded'
    adopt_best(application, sid)
    adopted = dialogue._read(sid)['document']
    assert adopted.get('study_selection')
    for side in masks:
        assert adopted[side]['members']==masks[side]
        assert adopted[side]['region_method']=='region_mean'
    confirm_training(application, sid)
    state = wait_task(dialogue.tasks,sid,dialogue.tasks.latest(sid))
    assert state['status']=='succeeded', state
    trained = dialogue.service.get(state['experiment_id'])
    for side in masks:
        assert trained['metrics'][side]['n']==6
        assert trained['metrics'][side]['evaluation_unit']=='region'
    assert '区域均值' in dialogue.service.archive.model_metadata(state['experiment_id'])['region_sampling']
    if resume_action == 'spatial':
        from io import BytesIO
        from zipfile import ZipFile
        from PIL import Image
        from spectrumagent.experiments.results import ExperimentResults
        results = ExperimentResults(dialogue)
        html = results.export(sid, None, 'report', experiment_id=state['experiment_id'])
        assert '图内空间划分' in html.decode() and b'src="spatial_split_' not in html
        assert html.count(b'data-confusion=') == 2 and '模型与预处理' in html.decode()
        with ZipFile(BytesIO(results.export(sid, None, 'bundle', experiment_id=state['experiment_id']))) as bundle:
            assert bundle.read('report.html') == html
            for i in range(1, 7):
                image = Image.open(BytesIO(bundle.read(f'spatial_split_{i:03d}.png')))
                assert {1,2,3} <= set(np.unique(image))

        # Re-export a previous-format report using only its verified mask snapshots.
        legacy = {**trained, 'artifacts': {k:v for k,v in trained['artifacts'].items()
                                          if not k.startswith('spatial_split_')}}
        results.record = lambda *args, **kwargs: legacy
        read = results.read
        old_html = '<html><h1>旧实验</h1>'+2*'<details><summary>完整指标与混淆矩阵</summary><pre>{}</pre></details>'+'</html>'
        results.read = lambda record, name: old_html.encode() if name == 'report.html' else read(record, name)
        with ZipFile(BytesIO(results.export(sid, None, 'bundle', experiment_id=state['experiment_id']))) as bundle:
            upgraded = bundle.read('report.html').decode()
            assert upgraded.count('data-confusion=') == 2 and '<pre>' not in upgraded
            assert '模型与预处理' in upgraded and upgraded.count('data:image/png;base64,') == 6
            assert bundle.read('spatial_split_001.png') == read(trained, 'spatial_split_001.png')

    # Reopening an archive allows inspection before the first edit, never resubmission.
    dialogue.resume_training(sid, require_edit=True)
    before = dialogue._read(sid)
    assert before['active'] and before['run_status'] == 'succeeded'
    profile = dialogue.data_profiles.run(sid, 'active_draft')
    assert profile['total_count'] == 6  # no held-out regions
    model = ScriptedModel(tool('experiments.workspace_split', {'spatial': {}}))
    request(application, sid, model, content='查看当前分界线')
    preview = latest(dialogue, sid, before['revision'])
    assert json.loads(preview['spatial_json']) == json.loads(card['spatial_json'])
    url = f"/api/v1/agent/sessions/{sid}/spatial-preview/{preview['spatial_id']}/1"
    assert client.get(url).json()['mask']
    assert dialogue._read(sid) == before
    assert not dialogue.view(sid)['can_run'] and not dialogue.confirmation(sid)
    assert '尚未修改' in draft_metadata(dialogue, sid)['next_step']
    assert '等待修改' in session_summary(dialogue, sid)['pending_json']
    view = dialogue.view(sid)
    reopened = dialogue.draft_presentation(sid, view)
    assert reopened['draft_awaiting_edit'] and not reopened['draft_changes']
    assert '本轮变更' not in view['plan']
    if resume_action == 'random':
        split(dialogue, sid, region_test_fraction=.5, seed=17)
        after = dialogue._read(sid)
        assert after['revision'] == before['revision'] + 1 and after['run_status'] == 'idle'
        assert all(m.region_split.seed == 17 for m in dialogue._config(after).train.members)
        return
    if resume_action == 'study':
        from spectrumagent.experiments.session_state import snapshot
        from spectrumagent.agent.workflow_rules import training_editable
        assert reopened['study_folds'] >= 2
        events = action(client, sid, 'study_auto_start', revision=before['revision'], folds=2)
        pending = step(events, 'experiments.study_preview')
        events = action(client, sid, 'study_cancel', study_preview_id=pending['study_preview_id'])
        assert step(events, 'experiments.draft_presentation')['draft_awaiting_edit']
        assert not dialogue.view(sid)['can_run']
        project = projects.session_project(dialogue.database, sid)
        reopened_state = snapshot(dialogue.database, sid, project_id=project)['training_draft']
        assert reopened_state['awaiting_edit'] is True and reopened_state['experiment_id'] is None
        assert dialogue._read(sid)['document']['workspace_selection'] == before['document']['workspace_selection']
        assert training_editable({**dialogue._read(sid), 'run_status': 'failed', 'document': {}})
        split(dialogue, sid, test_numbers=[1,2])
        assert len(dialogue._config(dialogue._read(sid)).test.members) == 2
        assert 'resume_pending_revision' not in dialogue._read(sid)['document']
        return
    with pytest.raises(DataError, match='划分未变化'):
        split(dialogue, sid, spatial_id=preview['spatial_id'])
    moved = action(client, sid, 'spatial_move', preview_id=preview['spatial_id'], position=.48)
    changed = latest(dialogue, sid, before['revision'])
    assert changed['spatial_id'] != preview['spatial_id'], moved
    result = action(client, sid, 'spatial_apply', preview_id=changed['spatial_id'])
    edited = dialogue._read(sid)
    assert edited['revision'] == before['revision'] + 1 and edited['run_status']=='idle', result
    assert edited['base_experiment_id'] == state['experiment_id'] and not edited['experiment_id']
    assert dialogue._config(edited).train.members[0].region_split.spatial.position == .48
    assert dialogue.service.get(state['experiment_id'])['config'] == trained['config']


def test_workspace_training_defaults_to_5x5_non_overlapping_when_regions_fit(application, tmp_path, monkeypatch):
    from spectral.io import envi

    def large_source(root, count=2):
        images, annotations = root / '原始 ENVI', root / '已有 ROI'
        images.mkdir(); annotations.mkdir()
        for i in range(count):
            header = images / f'bean{i}.hdr'
            envi.save_image(str(header), np.random.default_rng(i).uniform(.2, .8, (16, 16, 6)).astype(np.float32),
                            ext='.dat', metadata={'wavelength': [1000, 1010, 1020, 1030, 1040, 1050], 'wavelength units': 'nm'})
            doc = dict(source_hdr=str(header), imagePath=header.with_suffix('.png').name,
                       imageHeight=16, imageWidth=16, shapes=[
                           dict(label=('pe', 'pet')[i % 2], shape_type='rectangle', points=[[1, 1], [12, 12]]),
                       ])
            (annotations / f'bean{i}.json').write_text(json.dumps(doc), 'utf-8')
        return images, annotations

    monkeypatch.setattr('test_workspace_training.source', large_source)
    sid, dialogue, _ = imported(application, tmp_path, count=2)
    doc = dialogue._read(sid)['document']
    assert doc['train']['neighborhood'] == 5
    assert doc['train']['non_overlapping'] is True
    assert doc['train']['sampling_stride'] == 1
    assert '5×5 无重叠' in doc['notes']
    cfg = dialogue._config(dialogue._read(sid), training_only=True)
    data = image_samples(cfg.train, np.array(cfg.wavelengths_nm), cfg.classes)
    assert len(data.X) == 8 and set(data.y.tolist()) == {1, 2}
    # Explicit override to single-pixel or region_mean still works cleanly.
    rev = dialogue._read(sid)['revision']
    dialogue.update(sid, DraftUpdate(expected_revision=rev, train=dict(kind='roi_images', neighborhood=1)))
    single = dialogue._read(sid)['document']['train']
    assert single['neighborhood'] == 1 and single['non_overlapping'] is False
    rev = dialogue._read(sid)['revision']
    dialogue.update(sid, DraftUpdate(expected_revision=rev, train=dict(kind='roi_images', region_method='region_mean')))
    region = dialogue._read(sid)['document']['train']
    assert region['region_method'] == 'region_mean' and region['neighborhood'] == 1 and region['non_overlapping'] is False
