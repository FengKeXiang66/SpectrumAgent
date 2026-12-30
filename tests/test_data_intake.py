"""Dataset intake runs without model guesses or mandatory train/test paths."""
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

from test_experiment_conversation import application, machine_for, ScriptedModel, workspace
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.state import AgentStore
from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import roi_maps, sha256
from spectrumagent.preprocess.current import CurrentWorkspace


def source(tmp_path, count=2):
    images = tmp_path / '原始 ENVI'
    annotations = tmp_path / '已有 ROI'
    images.mkdir(); annotations.mkdir()
    for i in range(count):
        header = images / f'plastic{i}.hdr'
        envi.save_image(str(header), np.random.default_rng(i).uniform(.1, .8, (8, 8, 6)).astype(np.float32),
                        ext='.dat', metadata={'wavelength': [1000, 1010, 1020, 1030, 1040, 1050], 'wavelength units': 'nm'})
        doc = dict(source_hdr=str(header), imagePath=header.with_suffix('.png').name,
                   imageHeight=8, imageWidth=8, shapes=[
                       dict(label=('pe','pet','pet','pe')[i%4], shape_type='rectangle', points=[[0, 0], [2, 7]]),
                       dict(label=('pe','pet','pet','pe')[i%4], shape_type='polygon', points=[[4, 0], [7, 0], [7, 7], [4, 7]]),
                   ])
        (annotations / f'plastic{i}.json').write_text(json.dumps(doc), 'utf-8')
    return images, annotations


def session(app):
    sid = AgentStore(app.state.experiments.paths.database).create_session()['id']
    app.state.agent_sessions.activate(sid)
    model = ScriptedModel()
    def send(text, *, offline=False):
        body = dict(ui_action=text) if isinstance(text, dict) else dict(content=text)
        events = list(machine_for(app, sid, None if offline else model).message(**body))
        assert events[-1][0] == 'done', events
        assert not model.requests
        return events[-1][1], events
    return sid, send


def confirm_project_labels(app, sid, **payload):
    """Use the active, offline preview and an independent live user message."""
    from unittest.mock import patch

    service = app.state.agent_sessions
    service.activate(sid)
    client = TestClient(app, headers={'Authorization': 'Bearer '+app.state.testing_identity.token})

    def post(body):
        response = client.post(f'/api/v1/agent/sessions/{sid}/messages',
                               json={**body, 'request_id': str(uuid4())})
        assert response.status_code == 200, response.text
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        assert events[-1]['reply_status'] in {'replied','needs_confirmation'}, events
        return events

    def labels():
        with connect_database(service.database) as db:
            return db.execute('SELECT id,name FROM label ORDER BY id').fetchall()

    with patch.object(app.state, 'agent_llm_factory', lambda owner: None):
        before = labels()
        post(payload)
        preview = service.annotation_dialogue[sid].card
        assert preview and preview['kind'] == 'labels' and before == labels()
        events = post({'content': '确认创建标签 #'+preview['review_ref']})
        assert any(row.get('tool') == 'annotation.review' and row['status'] == 'ok'
                   and row['result_summary']['stage'] == 'completed' for row in events), events
        return events


def seed_roi_labels(app):
    from spectrumagent.annotation.labels import LabelStore
    database = app.state.experiments.paths.database
    with connect_database(database) as db:
        project = projects.current(db)
    assert len(LabelStore(database).ensure_names(project, ['pe', 'pet'])) == 2


def test_large_unlabeled_intake_lists_and_opens_entire_batch(application, tmp_path):
    images, _ = source(tmp_path, 551)
    sid, send = session(application)
    store = AgentStore(application.state.experiments.paths.database)
    store.save_context(sid, {'last_imported_cube_ids': [str(uuid4())]})
    reply, _ = send(f'导入 "{images}"')
    choice = f'选择导入方式 {reply["data_intake"]["id"]} 未标注'
    assert reply['data_intake']['stage'] == 'imported', reply['content']
    assert reply['data_intake']['imported_count'] == 551
    state = application.state.agent_tools.data_intake.read(sid)
    assert len(set(state['imported_ids'])) == 551 and not state['issues']
    context = store.context(sid)
    assert 'last_imported_cube_ids' not in context
    assert context['catalogs']['dataset']['count'] == 551
    assert context['catalogs']['dataset']['truncated']
    assert '目录未更新' not in reply['content']
    assert [s['tool'] for s in store.steps(sid)] == ['datasets.import']
    send(choice)
    assert [s['tool'] for s in store.steps(sid)] == ['datasets.import']
    reply, _ = send('查看已导入的数据', offline=True)
    assert '已登记 551 个数据集' in reply['content'] and 'D551 · ' in reply['content']
    reply, _ = send(dict(kind='intake_enter_annotation', intake_id=state['id']))
    assert reply['annotation_target_cube_ids'] == state['imported_ids']
    assert store.context(sid)['annotation_pending_target']['member_count'] == 551
    assert len(store.session(sid)['context_json'].encode()) <= 65536

    # Old releases persisted every successful ID but failed before setting
    # headers or stage. The existing session can use those IDs without a rescan.
    restored, resume = session(application)
    state.pop('headers')
    state['stage'] = 'choose_mode'
    application.state.agent_tools.data_intake.save(restored, state)
    reply, _ = resume(dict(kind='intake_enter_annotation', intake_id=state['id']))
    assert reply['data_intake']['stage'] == 'imported'
    assert reply['annotation_target_cube_ids'] == state['imported_ids']
    assert not store.steps(restored)


@pytest.mark.parametrize('labeled', [False, True])
def test_context_failure_after_registration_preserves_completion(application, tmp_path, monkeypatch, labeled):
    images, annotations = source(tmp_path)
    sid, send = session(application)
    intake = application.state.agent_tools.data_intake
    store = AgentStore(intake.database)
    if labeled:
        seed_roi_labels(application)
        reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
        command = f'使用已配对标注 {reply["data_intake"]["id"]}'
    else:
        command = f'导入未标注原图 "{images}"'

    def unavailable(*args):
        raise DataError('AGENT_CONTEXT_LIMIT', '任务上下文过大')

    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, 'save_context', unavailable)
        reply, _ = send(command)
        assert '目录未更新' in reply['content'] and '数据接入未完成' not in reply['content']
        assert reply['data_intake']['stage'] == intake.read(sid)['stage'] == 'imported'
        assert reply['data_intake']['ready_count'] == (2 if labeled else 0)
        reply, _ = send(dict(kind='intake_enter_annotation', intake_id=intake.read(sid)['id']))
        assert '未能进入人工标注' in reply['content']
    assert [s['tool'] for s in store.steps(sid)].count('datasets.import') == 1
    reply, _ = send(dict(kind='intake_enter_annotation', intake_id=intake.read(sid)['id']))
    assert reply['annotation_target_cube_ids'] == intake.read(sid)['imported_ids']


def test_catalog_pages_bound_multibyte_names_and_preserve_other_context(application):
    from spectrumagent.agent import context as memory
    sid, _ = session(application)
    store = AgentStore(application.state.experiments.paths.database)
    prior = {'recipe_version_id': str(uuid4()), 'notes': '原有内容' * 3000}
    state = prior.copy()
    for offset in range(0, 600, 100):
        page = dict(dataset_count=600, offset=offset, page_count=100)
        for i in range(offset + 1, offset + 101):
            page.update({f'dataset_{i}_id': str(uuid4()), f'dataset_{i}_name': '样品' * 75 + str(i)})
        state = memory.observe(state, 'datasets.list', {}, page, round_id=str(uuid4()))
        store.save_context(sid, state)
        state = store.context(sid)
        assert prior.items() <= state.items()
        rows = state['dataset_catalog']
        assert rows[0]['ref'] == f'D{offset + 1}'
        assert [r['id'] for r in rows] == [r['id'] for r in state['catalogs']['dataset']['items']]
    with pytest.raises(DataError) as error:
        store.save_context(sid, {'notes': '大' * 22000})
    assert error.value.code == 'AGENT_CONTEXT_LIMIT'


def test_empty_raw_directory_requests_new_location(application, tmp_path):
    images = tmp_path / '联运-0602'
    images.mkdir()
    sid, send = session(application)

    reply, _ = send(f'"{images}"我有如下原数据目录')

    assert reply['data_intake']['stage'] == 'need_images'
    assert '没有可接入' in reply['content']
    assert reply['data_intake']['image_names'] == [images.name]
    assert str(images) not in reply['content']
    assert application.state.agent_tools.data_intake.read(sid)['images'] == [str(images)]
    assert application.state.dataset_registry.catalog()['total'] == 0


def test_unlabeled_import_choice_and_resume_do_not_infer_labels(application, tmp_path):
    images, _ = source(tmp_path)
    sid, send = session(application)
    reply, _ = send(f'导入 "{images}"')
    card = reply['data_intake']
    assert card['stage'] == 'imported'
    assert application.state.dataset_registry.catalog()['total'] == 2
    assert str(images) not in json.dumps(card)
    # Every send constructs a fresh state machine: selection is durable.
    reply, _ = send(f'选择导入方式 {card["id"]} 未标注')
    assert reply['data_intake']['imported_count'] == 2
    with connect_database(application.state.experiments.paths.database) as db:
        assert db.execute('SELECT count(*) FROM label').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM annotation_version').fetchone()[0] == 0
    assert {row['workflow_status'] for row in application.state.dataset_registry.catalog()['datasets']} == {'need_annotation'}
    reply, _ = send('查看已导入的数据', offline=True)
    assert '2 个数据集' in reply['content'] and '训练原图' not in reply['content']
    context = json.loads(AgentStore(application.state.experiments.paths.database).session(sid)['context_json'])
    assert len(context['dataset_catalog']) == 2
    assert all(row['name'].startswith('plastic') for row in context['dataset_catalog'])
    # Old choices cannot change the mode or accidentally start a second import.
    reply, _ = send(f'选择导入方式 {card["id"]} 已有标注')
    assert reply['data_intake']['mode'] == 'unlabeled'
    assert application.state.dataset_registry.catalog()['total'] == 2
    history = machine_for(application, sid, ScriptedModel())._history_messages(
        AgentStore(application.state.experiments.paths.database).skill(sid))
    assert str(images) not in json.dumps(history, ensure_ascii=False)


@pytest.mark.parametrize("adjust_path", [False, True])
def test_empty_annotation_review_can_switch_to_unlabeled_import(application, tmp_path, adjust_path):
    images, _ = source(tmp_path)
    owner, send = session(application)
    reply, _ = send(f'先检查 "{images}"')
    assert reply['data_intake']['stage'] == 'choose_mode'
    identifier = reply['data_intake']['id']
    reply, _ = send(f'检查同目录标注 {identifier}')
    card = reply['data_intake']
    assert card['stage'] == 'review' and card['paired_count'] == 0 and card['imported_count'] == 0
    assert application.state.dataset_registry.catalog()['total'] == 0
    if adjust_path:
        reply, _ = send(f'调整标注路径 {identifier}')
        assert reply['data_intake']['stage'] == 'need_annotations'
    reply, _ = send(f'选择导入方式 {identifier} 未标注')
    assert reply['data_intake']['stage'] == 'imported' and reply['data_intake']['imported_count'] == 2
    assert reply['data_intake']['ready_count'] == 0
    state = application.state.agent_tools.data_intake.read(owner)
    assert state['mode'] == 'unlabeled' and not any(state[key] for key in ('annotations','pairs','issues','unused'))
    assert application.state.dataset_registry.catalog()['total'] == 2



@pytest.mark.parametrize('from_annotation_choice', [False, True])
def test_failed_intake_shows_first_reason_and_retry_replaces_issues(application, tmp_path, from_annotation_choice):
    images, _ = source(tmp_path)
    if from_annotation_choice:
        database = application.state.experiments.paths.database
        other = projects.Projects(database).create('不可见项目')['id']
        with projects.bind(other):
            foreign = application.state.dataset_registry.import_path(str(images)).datasets
        reason = '此路径已在其他项目登记，请切换到原项目或另选来源'
    else:
        for path in images.glob('*.hdr'):
            path.write_text('ENVI\nmissing-equals\n', 'utf-8')
        reason = '头字段必须为key=value，花括号必须配对'

    sid, send = session(application)
    reply, _ = send(f'导入 "{images}"')
    card = reply['data_intake']
    if from_annotation_choice:
        reply, _ = send(f'选择导入方式 {card["id"]} 已有标注')
        assert reply['data_intake']['stage'] == 'need_annotations'

    reply, _ = send(f'选择导入方式 {card["id"]} 未标注')
    assert f'plastic0.hdr：登记失败，{reason}' in reply['content']
    assert '共 2 条异常' in reply['content'] and '。。' not in reply['content']
    assert str(images) not in reply['content'] and '不可见项目' not in reply['content']
    assert reply['data_intake']['issue_count'] == 2
    assert reply['data_intake']['stage'] == 'need_images'
    assert reply['data_intake']['imported_count'] == 0

    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})
    response = client.post(f'/api/v1/agent/sessions/{sid}/messages', json={
        'ui_action': {'kind': 'intake_view_issues', 'intake_id': card['id']}, 'request_id': str(uuid4())})
    assert response.status_code == 200, response.text
    details = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')][-1]['content']
    assert details == f'原图登记失败，{reason}：plastic0.hdr、plastic1.hdr（共 2 个）'
    if from_annotation_choice:
        assert all(str(record.id) not in details for record in foreign)

    # A retry reuses the intake ID, so stale issues would otherwise accumulate.
    reply, _ = send(f'原图位置为 "{images}"')
    assert reply['data_intake']['id'] == card['id'] and reply['data_intake']['issue_count'] == 2
    fresh = tmp_path / 'replacement'
    fresh.mkdir()
    replacement, _ = source(fresh, 1)
    reply, _ = send(f'原图位置为 "{replacement}"')
    assert reply['data_intake']['id'] == card['id'] and reply['data_intake']['stage'] == 'imported'
    assert reply['data_intake']['issue_count'] == 0 and reply['data_intake']['imported_count'] == 1
    assert application.state.agent_tools.data_intake.read(sid)['issues'] == []


def test_training_prerequisite_keeps_failed_intake_out_of_reply(application, tmp_path):
    header = tmp_path / 'broken.hdr'
    header.write_text('ENVI\nmissing-equals\n', 'utf-8')
    sid, send = session(application)
    reply, _ = send(f'导入未标注原图 "{header}"')
    assert reply['data_intake']['issue_count'] == 1
    assert '共 1 条异常' not in reply['content']

    intake = application.state.agent_tools.data_intake
    failed_card = intake.read(sid)
    reply, _ = send('使用当前已标注数据新建训练方案', offline=True)
    assert '已保存有效标注 0 张' in reply['content'] and '请指定含有已登记图片' in reply['content']
    assert '数据接入未完成' not in reply['content'] and '。。' not in reply['content']
    assert 'data_intake' not in reply
    assert intake.read(sid) == failed_card


def test_multiclass_roi_is_rejected_before_import(application, tmp_path):
    images, annotations = source(tmp_path, 1)
    path = annotations/'plastic0.json'
    doc = json.loads(path.read_text('utf-8'))
    doc['shapes'][1]['label'] = 'pet'
    path.write_text(json.dumps(doc),'utf-8')
    sid, send = session(application)
    send(f'导入带标注的数据，原图 "{images}"')
    reply, _ = send(f'标注位置为 "{annotations}"')
    assert not reply['data_intake']['paired_count']
    assert '同一类别' in str(application.state.agent_tools.data_intake.read(sid)['issues'])
    assert application.state.dataset_registry.catalog()['total'] == 0


def test_external_annotations_reach_preprocessing_without_superpixels(application, tmp_path, monkeypatch):
    images, annotations = source(tmp_path)
    sid, send = session(application)
    seed_roi_labels(application)
    reply, _ = send(f'导入带标注的数据，原图 "{images}"')
    assert reply['data_intake']['stage'] == 'need_annotations'
    assert '训练原图' not in reply['content']
    reply, _ = send(f'标注位置为 "{annotations}"')
    card = reply['data_intake']
    assert card['stage'] == 'review' and card['paired_count'] == 2
    assert card['classes'] == ['pe', 'pet']
    assert application.state.dataset_registry.catalog()['total'] == 0  # read-only preview
    def forbidden(*args, **kwargs):
        raise AssertionError('external annotations must not prepare or restore superpixels')
    with monkeypatch.context() as patch:
        patch.setattr(application.state.superpixel_engine, 'prepare', forbidden)
        patch.setattr(application.state.segmentation_resources, '_read', forbidden)
        reply, _ = send(f'使用已配对标注 {card["id"]}')
    assert reply['data_intake']['ready_count'] == 2, application.state.agent_tools.data_intake.read(sid)['issues']
    current = CurrentWorkspace(application.state.annotation_sessions, application.state.preprocess_runner)
    assert {row['status'] for row in current.state()['members']} == {'need_preprocess'}
    for row in application.state.dataset_registry.catalog()['datasets']:
        cube = row['id']
        assert row['workflow_status'] == 'need_preprocess'
        application.state.annotation_sessions.working(cube)
        assert application.state.annotation_sessions._states[cube].segments is None
        header = Path(row['source_path'])
        _, expected = roi_maps(annotations / (header.stem + '.json'), (8, 8), {1:'pe', 2:'pet'}, sha256(header))
        saved = application.state.annotation_sessions.working(cube)
        actual = saved['label_map']
        assert np.array_equal(actual == -1, expected == 0)
        for index, label_id in saved['label_index'].items():
            with connect_database(current.database) as db:
                name = db.execute('SELECT name FROM label WHERE id=?', (label_id,)).fetchone()[0]
            assert np.array_equal(actual == int(index), expected == {'pe':1, 'pet':2}[name])
        recipe = application.state.preprocess_runner.recipes.create(code='EXT'+header.stem.upper(), name='外部标注基线', description='', pipeline={'steps': []})
        result = current.process(cube, recipe['id'])
        assert result['status'] == 'succeeded', result
    assert {row['workflow_status'] for row in application.state.dataset_registry.catalog()['datasets']} == {'ready'}
    # Restart reconstructs the saved annotation without an in-memory segmentation.
    from spectrumagent.annotation.session import SessionStore
    restored = SessionStore(application.state.dataset_registry, application.state.experiments.paths)
    assert np.any(restored.working(cube)['label_map'] >= 0)
    assert CurrentWorkspace(restored, application.state.preprocess_runner).state()['members'][0]['annotation_id']
    reply, events = send(f'进入预处理 {card["id"]}')
    assert not any(kind == 'workspace' for kind, data in events)
    assert any(kind == 'step' and data.get('tool') == 'experiments.draft_presentation' for kind, data in events)
    dialogue = application.state.agent_tools.experiment_dialogue
    assert dialogue.view(sid)['can_study']
    assert not dialogue.view(sid)['can_run']
    # A completed card is idempotent.
    send(f'使用已配对标注 {card["id"]}')
    with connect_database(current.database) as db:
        assert db.execute('SELECT count(*) FROM annotation_version').fetchone()[0] == 2


def test_partial_batch_ambiguity_and_single_annotation_path(application, tmp_path):
    images, annotations = source(tmp_path, 3)
    (annotations / 'plastic2.json').unlink()
    duplicate = json.loads((annotations / 'plastic1.json').read_text())
    (annotations / 'duplicate.json').write_text(json.dumps(duplicate))
    sid, send = session(application)
    seed_roi_labels(application)
    reply, _ = send(f'先检查 "{images}"')
    intake = reply['data_intake']['id']
    send(f'选择导入方式 {intake} 已有标注')
    reply, _ = send(f'标注 "{annotations}"')
    card = reply['data_intake']
    assert (card['image_count'], card['paired_count'], card['missing_count'], card['issue_count']) == (3, 1, 2, 1)
    reply, _ = send(f'使用已配对标注 {intake}')
    assert reply['data_intake']['ready_count'] == 1
    reply, _ = send(f'配置预处理与训练 {intake}')
    assert '有效前景类别 1 个' in reply['content']
    assert '需排除 2 张（标注未就绪 2 张）' in reply['content']
    assert '未自动缩小范围' in reply['content']
    assert not (application.state.agent_tools.experiment_dialogue._read(sid) or {}).get('document')
    assert card['missing_count'] == 2
    assert sorted(r['workflow_status'] for r in application.state.dataset_registry.catalog()['datasets']) == ['need_annotation', 'need_annotation', 'need_preprocess']
    # A single JSON can be attached to one explicitly selected image.
    _, other = session(application)
    reply, _ = other(f'导入已有标注的原图 "{images / "plastic2.hdr"}"')
    single = dict(duplicate, source_hdr=str(images / 'plastic2.hdr'), imagePath='plastic2.png')
    single_path = annotations / 'single.json'
    single_path.write_text(json.dumps(single))
    reply, _ = other(f'标注文件 "{single_path}"')
    assert reply['data_intake']['paired_count'] == 1


def test_source_changes_and_existing_manual_edits_are_not_overwritten(application, tmp_path):
    images, annotations = source(tmp_path, 1)
    _, send = session(application)
    seed_roi_labels(application)
    reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    intake = reply['data_intake']['id']
    annotation = annotations / 'plastic0.json'
    annotation.write_text(annotation.read_text() + '\n')
    reply, _ = send(f'使用已配对标注 {intake}')
    assert '来源发生变化' in reply['content']
    assert application.state.dataset_registry.catalog()['total'] == 0
    send(f'调整标注路径 {intake}')
    send(f'标注 "{annotation}"')
    reply, _ = send(f'使用已配对标注 {intake}')
    assert reply['data_intake']['ready_count'] == 1, reply
    cube = application.state.dataset_registry.catalog()['datasets'][0]['id']
    sessions = application.state.annotation_sessions
    old = sessions.drafts.get(cube)
    edited = json.loads(json.dumps(old['document']))
    edited['regions'].pop()
    sessions.drafts.replace(cube, edited, old['revision'])
    original = sessions.drafts.get(cube)
    _, again = session(application)
    reply, _ = again(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    reply, _ = again(f'使用已配对标注 {reply["data_intake"]["id"]}')
    assert reply['data_intake']['ready_count'] == 0
    assert sessions.drafts.get(cube) == original


def test_http_cards_survive_history_and_stale_actions_are_rejected(application, tmp_path):
    images, annotations = source(tmp_path, 1)
    identity = application.state.testing_identity
    with TestClient(application, headers={'Authorization':'Bearer '+identity.token}) as client:
        sid = client.post('/api/v1/agent/sessions', json={'scope':{'kind':'global'}}).json()['id']
        def send(text):
            response = client.post(f'/api/v1/agent/sessions/{sid}/messages', json={'content':text, 'request_id':str(uuid4())})
            assert response.status_code == 200, response.text
            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')][-1]
        first = send(f'先检查 "{images}"')['data_intake']
        second = send(f'先检查 "{images}"')['data_intake']
        assert first['id'] != second['id']
        reply = send(f'选择导入方式 {first["id"]} 未标注')
        assert '失效' in reply['content']
        assert application.state.dataset_registry.catalog()['total'] == 0
        send(f'选择导入方式 {second["id"]} 已有标注')
        # Same-directory scanning is an explicit action, with no assumed labels.
        (images / 'plastic0.json').write_text((annotations / 'plastic0.json').read_text())
        card = send(f'检查同目录标注 {second["id"]}')['data_intake']
        assert card['paired_count'] == 1
        history = client.get(f'/api/v1/agent/sessions/{sid}/history').json()['events']
        assert any(item['kind'] == 'done' and item['payload'].get('data_intake', {}).get('paired_count') == 1 for item in history)


def test_intake_does_not_capture_questions_npz_or_explicit_training_roles(application, tmp_path):
    images, _ = source(tmp_path, 1)
    sid, _ = session(application)
    intake = application.state.agent_tools.data_intake
    machine = machine_for(application, sid, ScriptedModel())
    for content in ('为什么导入数据后只有一个？', '不要导入数据', '如何导入带标注的数据？',
                    f'导入 NPZ 数据 "{images}"', f'训练原图 "{images}"，测试原图 "{images}"'):
        assert intake.route(machine, content) is None
    # Directory names are local paths, not instructions assigning train/test roles.
    folder = tmp_path / '训练数据'
    folder.mkdir()
    events = list(intake.route(machine, f'导入 "{folder}"'))
    assert events[-1][1]['data_intake']['stage'] == 'need_images'


@pytest.mark.parametrize('signature', [None, {'hdr_sha256': 'bad-signature'}, {'img_bytes': True}])
def test_invalid_annotation_signatures_are_reported_without_writing(application, tmp_path, signature):
    images, annotations = source(tmp_path, 1)
    path = annotations / 'plastic0.json'
    doc = json.loads(path.read_text())
    doc['source_signature'] = signature
    path.write_text(json.dumps(doc))
    _, send = session(application)
    reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    card = reply['data_intake']
    assert card['paired_count'] == 0 and card['issue_count'] == 1
    assert application.state.dataset_registry.catalog()['total'] == 0


def test_labelme_relocation_and_annotation_dimension_errors(application, tmp_path):
    images, annotations = source(tmp_path, 2)
    good = annotations / 'plastic0.json'
    doc = json.loads(good.read_text())
    doc['source_hdr'] = r'Z:\old-workstation\plastic0.hdr'
    good.write_text(json.dumps(doc))
    bad = annotations / 'plastic1.json'
    doc = json.loads(bad.read_text()); doc['imageWidth'] = 123
    bad.write_text(json.dumps(doc))
    _, send = session(application)
    seed_roi_labels(application)
    reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    card = reply['data_intake']
    assert card['paired_count'] == 1 and card['issue_count'] == 1
    reply, _ = send(f'使用已配对标注 {card["id"]}')
    assert reply['data_intake']['ready_count'] == 1


def test_bad_unmatched_header_does_not_block_valid_pairs_or_widen_preview(application, tmp_path):
    images, annotations = source(tmp_path, 2)
    (images / 'plastic1.hdr').write_text('not an ENVI header')
    _, send = session(application)
    seed_roi_labels(application)
    reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    card = reply['data_intake']
    assert card['paired_count'] == 1 and card['issue_count'] == 1
    # New directory members are not part of the reviewed batch.
    envi.save_image(str(images / 'new.hdr'), np.ones((8, 8, 6), np.float32), ext='.dat')
    reply, _ = send(f'使用已配对标注 {card["id"]}')
    assert reply['data_intake']['imported_count'] == reply['data_intake']['ready_count'] == 1
    assert application.state.dataset_registry.catalog()['total'] == 1


def test_roi_requires_chat_labels_and_retry_matches_case(application, tmp_path):
    images, annotations = source(tmp_path, 2)
    owner, send = session(application)
    reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    intake = reply['data_intake']['id']
    reply, _ = send(f'使用已配对标注 {intake}')
    assert reply['data_intake']['ready_count'] == 0
    assert reply['data_intake']['annotation_retry']
    with connect_database(application.state.experiments.paths.database) as db:
        assert db.execute('SELECT count(*) FROM label').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM annotation_version').fetchone()[0] == 0
    confirm_project_labels(application, owner, content='创建标签：PE、PET')
    assert len(application.state.agent_tools.data_intake.read(owner)['labels']) == 2
    reply, _ = send(f'使用已配对标注 {intake}')
    assert reply['data_intake']['ready_count'] == 2, application.state.agent_tools.data_intake.read(owner)['issues']
    assert not reply['data_intake']['annotation_retry']
    assert reply['data_intake']['issue_count'] == 0
    with connect_database(application.state.experiments.paths.database) as db:
        assert {row[0] for row in db.execute('SELECT name FROM label')} == {'PE', 'PET'}


def test_create_labels_preserves_roi_preview(application, tmp_path):
    images, annotations = source(tmp_path, 2)
    sid, send = session(application)
    reply, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    intake = reply['data_intake']['id']
    confirm_project_labels(application, sid, content='创建标签：PE、PET')
    service = application.state.agent_tools.data_intake
    card = service.card(service.read(sid))
    assert card['id'] == intake and card['stage'] == 'review'
    assert card['paired_count'] == 2
    assert application.state.dataset_registry.catalog()['total'] == 0
    reply, _ = send(f'使用已配对标注 {intake}')
    assert reply['data_intake']['ready_count'] == 2


def test_review_registration_retry_and_explicit_label_button(application, tmp_path, monkeypatch):
    from spectrumagent.agent.data_intake import issue_summary
    from spectrumagent.data import DataError

    images, annotations = source(tmp_path, 6)
    sid, send = session(application)
    first, _ = send(f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"')
    card = first['data_intake']
    assert card['missing_labels'] == ['pe', 'pet']
    state = application.state.agent_sessions.detail(sid)['workflow_state']
    assert state['stage'] == 'data_intake' and state['data_intake']['missing_labels'] == ['pe', 'pet']
    assert str(tmp_path) not in str(state)
    command = f"使用已配对标注 {card['id']}"

    def fail(path, *, result):
        assert result == 'batch'
        raise DataError('DATASET_IMPORT_FAILED', '模拟登记错误')
    with monkeypatch.context() as m:
        m.setattr(application.state.dataset_registry, 'import_path', fail)
        for _ in range(2):
            assert send(command)[0]['data_intake']['issue_count'] == 6
        report = send(f"查看导入异常 {card['id']}")[0]['content']
        assert report.count('模拟登记错误') == 1 and '等共 6 个' in report and 'plastic5.hdr' not in report
    after = send(command)[0]['data_intake']
    assert after['stage'] == 'imported' and after['missing_labels'] == ['pe', 'pet']
    assert after['issue_count'] == 6 and after['annotation_retry']
    report = send(f"查看导入异常 {card['id']}")[0]['content']
    assert '登记错误' not in report and '缺少项目标签' in report
    assert '未配对原图' in issue_summary({'issues': [], 'unused':[str(images/'missing.hdr')]})
    def create(names):
        confirm_project_labels(application, sid, ui_action={
            'kind':'intake_create_labels','intake_id':card['id'],'names':names})
        service = application.state.agent_tools.data_intake
        return service.card(service.read(sid))
    assert create(['PE', 'PET'])['missing_labels'] == []
    done = send(command)[0]['data_intake']
    assert done['ready_count'] == 6 and not done['issue_count'] and not done['annotation_retry']
    assert application.state.agent_sessions.detail(sid)['workflow_state']['data_intake']['ready_count'] == 6
    fresh, _ = session(application)
    reply = list(machine_for(application, fresh, ScriptedModel()).message(
        content=f'导入已有标注的数据，原图 "{images}"，标注 "{annotations}"'))[-1][1]
    assert reply['data_intake']['missing_labels'] == []


def test_pending_annotation_excluded_from_sampling_and_counts(application, tmp_path):
    from backend.database import connect_database
    from spectrumagent.experiments.session_state import _intake
    images, annotations = source(tmp_path)
    sid, send = session(application)
    seed_roi_labels(application)
    send(f'导入带标注的数据，原图 "{images}"')
    reply, _ = send(f'标注位置为 "{annotations}"')
    send(f'使用已配对标注 {reply["data_intake"]["id"]}')
    intake = application.state.agent_tools.data_intake
    state = intake.read(sid)
    cube = state['imported_ids'][0]
    service = application.state.extraction
    caller = service.sampling.caller(sid)
    from spectrumagent.extraction.sampling import SamplingDraft, Confirm
    from spectrumagent.data import DataError
    service.sampling.draft(sid,SamplingDraft(method='stride'))
    card = service.sampling.read(caller)['card']
    for pending, expected in [(True, 1), (False, 2)]:
        with connect_database(service.database) as db:
            if pending:
                db.execute('INSERT INTO annotation_review_open(cube_id) VALUES (?)', (cube,))
            else:
                db.execute('DELETE FROM annotation_review_open WHERE cube_id=?', (cube,))
            assert _intake(db, sid, caller.project_id).ready_count == expected
        intake.refresh_annotations(state)
        assert len(state['ready_ids']) == expected
        assert {row['cube_id'] for row in service.inputs(caller)['inputs']} == set(state['ready_ids'])
        if pending:
            with pytest.raises(DataError, match='人工核查'):
                service.sampling.action(caller, Confirm(kind='sampling_confirm',
                    review_token=card['review_token'], ordinary_without_complete_batches=True))


def test_chat_registers_selected_parent_for_folder_labels(application, tmp_path):
    from spectrumagent.annotation.folders import quick_scope
    from spectrumagent.annotation.labels import ImportTreeScope, LabelStore
    from spectrumagent.storage.guard import for_database

    root = tmp_path/'plastics'
    for i, name in enumerate(('PE', 'PET', 'PP')):
        folder = root/name
        folder.mkdir(parents=True)
        envi.save_image(str(folder/f'{chr(97+i)}.hdr'), np.full((8, 8, 6), i+1, np.float32),
                        ext='.dat', metadata={'wavelength': [1000, 1010, 1020, 1030, 1040, 1050]})
    sid, send = session(application)
    first, _ = send(f'导入 "{root}"')
    reply, _ = send(f'选择导入方式 {first["data_intake"]["id"]} 未标注')
    assert reply['data_intake']['imported_count'] == 3
    database = application.state.experiments.paths.database
    assert root in for_database(database).sources
    ids = application.state.agent_tools.data_intake.read(sid)['imported_ids']
    with connect_database(database) as db:
        scope = quick_scope(db, projects.current(db), dict.fromkeys(ids, 'new'))
    assert scope['root'] == str(root)
    preview = LabelStore(database).import_tree(ImportTreeScope(**scope))
    assert preview['matched'] == 3
    assert {item['directory'] for item in preview['candidates']} == {'PE', 'PET', 'PP'}
