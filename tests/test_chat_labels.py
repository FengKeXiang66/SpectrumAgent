"""Chat label forms and named requests execute locally, with atomic writes."""
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_data_intake import application, confirm_project_labels, source, session, workspace
from test_experiment_conversation import ScriptedModel
from backend.database import connect_database
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.data import DataError


def rows(app):
    with connect_database(app.state.experiments.paths.database) as db:
        return db.execute('SELECT id,code,name,color_hex,is_background FROM label WHERE deleted_at IS NULL ORDER BY sort_order').fetchall()


@pytest.mark.parametrize('text', [
    '为刚导入的数据创建标签，标签名称为：PE、PET、PP',
    '创建标签：PE、PET、PP',
    '创建标签 PE，PET，PP',
    '帮我新建标签：PE\nPET\nPP',
])
def test_chat_creates_explicit_names_without_model_or_pixel_assignment(application, tmp_path, text):
    images, _ = source(tmp_path, 1)
    sid, send = session(application)
    reply, _ = send(f'导入未标注的数据 "{images}"')
    assert reply['data_intake']['imported_count'] == 1
    events = confirm_project_labels(application, sid, content=text)
    reply = events[-1]
    assert [r[2] for r in rows(application)] == ['PE', 'PET', 'PP'], reply
    assert len({r[3] for r in rows(application)}) == 3
    assert not any(r[4] for r in rows(application))
    assert '新增 3 个' in reply['content']
    assert any(row.get('tool') == 'annotation.review' and row['result_summary']['created'] == 3
               for row in events)
    with connect_database(application.state.experiments.paths.database) as db:
        assert db.execute('SELECT count(*) FROM sample_label').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM annotation_version').fetchone()[0] == 0


def test_chat_opens_form_before_import_and_form_submit_reuses_names(application):
    sid, send = session(application)
    reply, _ = send('请帮我创建标签')
    card = reply['data_intake']
    assert card['stage'] == 'labels' and card['label_form_open']
    assert not rows(application)
    command = f'创建导入标签 {card["id"]} '+json.dumps(['PE', 'PET', 'PP', 'PE'])
    reply = confirm_project_labels(application, sid, content=command)[-1]
    assert len(rows(application)) == 3 and len(reply['data_intake']['labels']) == 3
    ids = [r[0] for r in rows(application)]
    reply = confirm_project_labels(application, sid, content=command)[-1]
    assert '新增 0 个项目标签，复用 3 个' in reply['content']
    assert [r[0] for r in rows(application)] == ids


def test_asking_about_labels_does_not_create_a_label(application):
    from test_experiment_conversation import machine_for
    sid, _ = session(application)
    machine = machine_for(application, sid, ScriptedModel())
    for content in ['创建标签是什么意思？', '如何创建标签', '不要创建标签']:
        assert application.state.agent_tools.data_intake.route(machine, content) is None
    assert not rows(application)


@pytest.mark.parametrize('payload', ['[]', '[""]', '["PE",42]', '["PE","bad\\tname"]', '["'+'x'*101+'"]', '{invalid'])
def test_invalid_form_payload_does_not_write_or_call_model(application, payload):
    _, send = session(application)
    reply, _ = send('创建标签')
    reply, _ = send(f'创建导入标签 {reply["data_intake"]["id"]} {payload}')
    assert '标签创建未完成' in reply['content']
    assert reply['data_intake']['label_form_open']
    assert not rows(application)


def test_old_form_cannot_create_labels_for_a_new_batch(application, tmp_path):
    _, send = session(application)
    first, _ = send('创建标签')
    images, _ = source(tmp_path, 1)
    send(f'导入未标注的数据 "{images}"')
    reply, _ = send(f'创建导入标签 {first["data_intake"]["id"]} ["PE"]')
    assert '失效' in reply['content'] and not rows(application)


@pytest.mark.parametrize('entry', ['text', 'button'])
def test_delayed_label_form_does_not_bind_to_replacement_batch(application, entry):
    from spectrumagent.agent.ui_actions import dispatch
    from test_experiment_conversation import machine_for

    sid, send = session(application)
    service = application.state.agent_sessions
    service.activate(sid)
    card = send('创建标签')[0]['data_intake']
    model = ScriptedModel()
    machine = machine_for(application, sid, model)
    intake = machine.tools.data_intake
    if entry == 'text':
        pending = intake.route(machine, f'创建导入标签 {card["id"]} ["PE"]')
    else:
        pending = dispatch(machine, dict(kind='intake_create_labels', intake_id=card['id'], names=['PE']))
    replaced = dict(intake.read(sid), id=str(uuid4()))
    intake.save(sid, replaced)
    assert '失效' in list(pending)[-1][1]['content']
    assert not service.detail(sid, include_live=True).get('annotation_card')
    assert intake.read(sid) == replaced
    assert not rows(application) and not model.requests


def test_batch_rolls_back_on_mid_write_failure_and_concurrent_requests_reuse(application, monkeypatch):
    import spectrumagent.annotation.labels as labels_module
    database = application.state.experiments.paths.database
    project = LabelStore(database).projects()[0]['id']
    original = labels_module.insert_label
    def fail_second(db, request, *, origin):
        if request.name == 'PET':
            raise DataError('TEST_WRITE_FAILURE', 'synthetic failed second insert')
        return original(db, request, origin=origin)
    monkeypatch.setattr(labels_module, 'insert_label', fail_second)
    with pytest.raises(DataError):
        LabelStore(database).ensure_names(project, ['PE', 'PET', 'PP'])
    assert not rows(application)
    monkeypatch.setattr(labels_module, 'insert_label', original)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: LabelStore(database).ensure_names(project, ['PE', 'PET', 'PP']), range(2)))
    assert len(rows(application)) == 3
    assert sum(not label['existing'] for result in results for label in result) == 3


def test_http_form_submission_and_history_work_with_an_offline_model(application):
    service = application.state.agent_sessions
    application.state.agent_llm_factory = lambda sid: ScriptedModel()
    identity = application.state.testing_identity
    with TestClient(application, headers={'Authorization': 'Bearer '+identity.token}) as client:
        sid = client.post('/api/v1/agent/sessions', json={'scope': {'kind': 'global'}}).json()['id']
        application.state.agent_sessions.activate(sid)
        endpoint = f'/api/v1/agent/sessions/{sid}/messages'
        def post(body):
            response = client.post(endpoint, json=body)
            assert response.status_code == 200, response.text
            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')][-1]
        card = post({'content': '创建标签', 'request_id': str(uuid4())})['data_intake']
        body = {'content': f'创建导入标签 {card["id"]} ["PE","PET","PP"]', 'request_id': str(uuid4())}
        preview = post(body)
        ref = service.detail(sid, include_live=True)['annotation_card']['review_ref']
        assert post(body) == preview and not rows(application)
        assert service.detail(sid, include_live=True)['annotation_card']['review_ref'] == ref
        confirmation = {'content':'确认创建标签 #'+ref, 'request_id':str(uuid4())}
        created = post(confirmation)
        repeated = post(confirmation)
        assert created == repeated and len(rows(application)) == 3
        history = client.get(f'/api/v1/agent/sessions/{sid}/history').json()['events']
        assert any(e['kind'] == 'done' and len(e['payload'].get('data_intake', {}).get('labels', [])) == 3 for e in history)


@pytest.mark.parametrize('preview', [False, True])
def test_http_eleven_image_import_then_named_labels_without_selecting_a_cube(application, tmp_path, preview):
    """A project label request must precede generic dataset clarification."""
    from spectrumagent.agent.state import AgentStore

    images, _ = source(tmp_path, 11)
    model = ScriptedModel()
    application.state.agent_llm_factory = lambda sid: model
    database = application.state.experiments.paths.database
    store = AgentStore(database)
    identity = application.state.testing_identity
    with TestClient(application, headers={'Authorization': 'Bearer '+identity.token}) as client:
        sid = client.post('/api/v1/agent/sessions', json={'scope': {'kind': 'global'}}).json()['id']
        endpoint = f'/api/v1/agent/sessions/{sid}/messages'

        def post(content):
            body = dict(ui_action=content) if isinstance(content, dict) else dict(content=content)
            response = client.post(endpoint, json={**body, 'request_id': str(uuid4())})
            assert response.status_code == 200, response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
            return events[-1]

        # The mode picker belongs to the explicit preview flow. Direct
        # imports with no annotation sidecars register images immediately.
        if preview:
            card = post(f'先检查路径"{images}"下的数据，之后新建标签')['data_intake']
            assert card['stage'] == 'choose_mode'
            assert card['imported_count'] == 0 and not rows(application)
            imported = post(f'选择导入方式 {card["id"]} 未标注')['data_intake']
        else:
            card = imported = post(f'导入路径"{images}"下的数据，之后新建标签')['data_intake']
        assert imported['stage'] == 'imported' and not rows(application)
        assert imported['imported_count'] == 11
        context = store.context(sid)
        assert len(context['dataset_catalog']) == 11
        assert not context.get('selected_cube_id')
        # A restored conversation may still have an earlier unanswered data
        # question. It must not block a project-level label operation either.
        context['pending_clarify'] = {'kind': 'dataset', 'reason': 'not_found', 'asked': False}
        store.save_context(sid, context)
        result = confirm_project_labels(application, sid, content='创建标签：PE、PET、PP')[-1]
        assert result['reply_status'] == 'replied', result
        assert result['data_intake']['id'] == card['id']
        assert [label['name'] for label in result['data_intake']['labels']] == ['PE', 'PET', 'PP']
        assert [row[2] for row in rows(application)] == ['PE', 'PET', 'PP']
        assert not store.context(sid).get('selected_cube_id')
        assert not model.requests
        assert len(application.state.dataset_registry.catalog()['datasets']) == 11
        assert result['data_intake']['ready_count'] == 0
        assert result['data_intake']['imported_count'] - result['data_intake']['ready_count'] == 11
        assert '按文件夹绑定类别' in result['content'] and '再预览自动标注' in result['content']
        # The entry resolves the exact scope without starting segmentation.
        selected = post(dict(kind='intake_enter_annotation', intake_id=card['id']))
        targets = selected['annotation_target_cube_ids']
        assert targets == context['last_imported_cube_ids']
        assert '11 张图片' in selected['content'] and '预览自动标注方案' in selected['content']
        assert '工作台' in selected['content'] and '保存' in selected['content'] and '标注等级' not in selected['content']
        assert '逐张' not in selected['content'] and '提前生成全部超像素' not in selected['content']
        assert not selected.get('annotation_task_id')
        assert not application.state.agent_sessions.annotation_tasks.receipts
        assert not store.context(sid).get('pending_clarify')
        # Choosing a mode uses the existing task endpoint, retaining all eleven
        # targets for on-demand navigation while preparing only the first image.
        response = client.post(f'/api/v1/agent/sessions/{sid}/annotation-flow', json={
            'cube_ids': targets, 'mode': 'per_image', 'request_id': str(uuid4())})
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted['member_count'] == 11
        import time
        tasks = application.state.agent_sessions.annotation_tasks
        deadline = time.monotonic() + 15
        task = tasks.view(sid, accepted['task_id'])
        while task['task_status'] not in {'completed', 'failed', 'canceled'} and time.monotonic() < deadline:
            time.sleep(.02)
            task = tasks.view(sid, accepted['task_id'])
        assert task['counts']['ready'] == 1, task
        with connect_database(database) as db:
            assert db.execute('SELECT count(*) FROM annotation_version').fetchone()[0] == 0
        assert not model.requests


def test_manual_saved_annotations_refresh_intake_count_and_path_detour_can_return(application, tmp_path):
    from unittest.mock import patch
    import numpy as np
    from spectrumagent.annotation.engines.superpixels import Parameters

    images, _ = source(tmp_path, 2)
    sid, send = session(application)
    imported, _ = send(f'导入未标注的数据 "{images}"')
    intake_id = imported['data_intake']['id']
    created = confirm_project_labels(application, sid, content='创建标签：PE、PET、PP')[-1]
    label = created['data_intake']['labels'][0]['id']
    with connect_database(application.state.experiments.paths.database) as db:
        cube = db.execute('SELECT id FROM dataset_registry ORDER BY rowid LIMIT 1').fetchone()[0]
    resources = application.state.segmentation_resources
    resources.prepare(cube, Parameters(n_segments=4, pca_components=3))
    sessions = application.state.annotation_sessions
    sessions.edit(cube, np.ones((8, 8), bool), action='confirm', label_id=label)
    assert resources._evict(cube)
    assert sessions._states[cube].segments is None
    with patch.object(resources, 'lease', wraps=resources.lease) as lease:
        saved = sessions.save(cube)
    lease.assert_called_once_with(cube, required=False, restore=False)
    assert sessions._states[cube].segments is None
    assert saved['quality']['checks']['superpixel_spectra'] == 'not_applicable'
    assert saved['quality']['completeness']['labeled_pixels'] == 64
    # The original intake persisted zero external annotations. A later manual
    # save must count, and reopening the label form must not erase the result.
    refreshed, _ = send('创建标签')
    assert refreshed['data_intake']['ready_count'] == 1
    detour, _ = send(f'调整标注路径 {intake_id}')
    assert detour['data_intake']['stage'] == 'need_annotations'
    returned, events = send(dict(kind='intake_enter_annotation', intake_id=intake_id))
    assert returned['data_intake']['stage'] == 'imported'
    assert len(returned['annotation_target_cube_ids']) == 2
    assert not any(kind == 'workspace' for kind, _ in events)
    # A new draft edit invalidates the saved input until it is saved again.
    sessions.edit(cube, np.ones((8, 8), bool), action='erase')
    refreshed, _ = send('创建标签')
    assert refreshed['data_intake']['ready_count'] == 0


def test_duplicate_live_names_abort_and_deleted_name_gets_new_identity(application):
    database = application.state.experiments.paths.database
    store = LabelStore(database)
    project = store.projects()[0]['id']
    old = store.add(SimpleLabelRequest(project_id=project, name='PE', color_hex='#123456'))
    assert store.add(SimpleLabelRequest(project_id=project, name='pe', color_hex='#abcdef'))['id'] == old['id']
    # Reproduce a legacy duplicate; current named creation cannot create it.
    from spectrumagent.annotation.labels import CustomRequest
    with pytest.raises(DataError):
        store.add(CustomRequest(project_id=project, code='OLD_PE', name='pe', tree_path='材料', color_hex='#abcdef'))
    with connect_database(database) as db:
        db.execute("INSERT INTO label(id,project_id,schema_id,code,name,tree_path,color_hex,sort_order,is_background,created_at) "
                   "SELECT ?,project_id,schema_id,'OLD_PE','pe',tree_path,'#abcdef',sort_order+1,0,created_at FROM label WHERE id=?",
                   (str(uuid4()), old['id']))
    with pytest.raises(DataError):
        store.ensure_names(project, ['PP', 'PE'])
    assert len(rows(application)) == 2
    for row in rows(application):
        store.delete(row[0], confirm=True)
    replacement = store.ensure_names(project, ['PE'])[0]
    assert replacement['id'] != old['id'] and replacement['code'] != old['code']


def test_case_variants_reuse_chat_labels(application):
    sid, _ = session(application)
    confirm_project_labels(application, sid, content='创建标签：PE、PET、PP、pe')
    before = rows(application)
    assert [r[2] for r in before] == ['PE', 'PET', 'PP']
    reply = confirm_project_labels(application, sid, content='创建标签：pe、pet、pp')[-1]
    assert '新增 0 个项目标签，复用 3 个' in reply['content']
    assert rows(application) == before
