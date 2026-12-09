"""Chosen directories survive restarts and contain actual products and chats."""
import csv
import json
from pathlib import Path
import sys
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'src-python')]

from test_experiments import workspace
from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.agent.state import AgentStore
from spectrumagent.annotation.labels import SimpleLabelRequest
from spectrumagent.annotation.export import export_annotation
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.storage import guard


def make_project(app, paths, output, name='保存测试'):
    item = projects.Projects(paths.database).create(name, output_root=str(output))
    projects.Projects(paths.database).select(item['id'])
    return item['id']


def annotated(app, tmp_path, project, *, reflectance=False):
    from spectral.io import envi
    source = tmp_path/'source'
    source.mkdir(exist_ok=True)
    cube = np.arange(4*5*6, dtype=np.float32).reshape(4,5,6)+1
    if reflectance:
        cube /= 200
    envi.save_image(str(source/'sample.hdr'), cube, ext='.dat', interleave='bip', metadata={'wavelength': list(range(1000,1060,10))})
    registry, sessions = app.state.dataset_registry, app.state.annotation_sessions
    imported = registry.import_path(str(source/'sample.hdr'))
    cube_id = str(imported.datasets[0].id)
    from spectrumagent.annotation.labels import LabelStore
    label = LabelStore(sessions.database).add(SimpleLabelRequest(project_id=project, name='材料', color_hex='#3388cc'))
    mask = np.zeros(cube.shape[:2], bool)
    mask[1:3,2:4] = True
    sessions.edit(cube_id, mask, action='confirm', label_id=label['id'])
    saved = sessions.save(cube_id)
    return cube_id, saved, cube, mask


def test_project_directories_chats_and_exports_survive_restart(workspace, tmp_path, monkeypatch):
    app = create_app(workspace, EngineIdentity())
    project = make_project(app, workspace, tmp_path/'chosen')
    root = tmp_path/'chosen'/project
    cube_id, saved, cube, mask = annotated(app, tmp_path, project)
    assert (root/'annotations'/cube_id/'current'/'label_map.npz').is_file()
    assert Path(saved['export']['path']).is_relative_to(root/'exports')
    sessions = [app.state.agent_sessions.create(project_id=project)['id'] for _ in range(2)]
    AgentStore(workspace.database).new_round(sessions[0], '第一段上下文', [], status='done')
    AgentStore(workspace.database).new_round(sessions[1], '另一段上下文', [], status='done')
    first = json.loads((root/'conversations'/sessions[0]/'context.json').read_text('utf-8'))
    second = json.loads((root/'conversations'/sessions[1]/'context.json').read_text('utf-8'))
    assert first['session']['project_id'] == project
    assert first['state']['agent_round'][0]['user_message'] == '第一段上下文'
    assert second['state']['agent_round'][0]['user_message'] == '另一段上下文'
    for fmt in ('csv','npz','mat'):
        result = export_annotation(app.state.annotation_sessions, cube_id, fmt)
        folder = root/'exports'/'instances'/result['export_id']
        assert Path(result['path']).parent == folder
        assert result['n_spectra'] == 4
        metadata = json.loads((folder/'meta.json').read_text('utf-8'))
        assert metadata['schema_version'] == 2
        assert metadata['identity']['artifact_id'] == result['export_id']
        assert metadata['matrix']['shape'] == [4, cube.shape[2]]
        if fmt == 'npz':
            with np.load(result['path'], allow_pickle=False) as arrays:
                np.testing.assert_array_equal(arrays['X'], cube[mask])
                np.testing.assert_array_equal(arrays['y'], np.zeros(4, dtype=np.int32))
        elif fmt == 'csv':
            with open(result['path'], encoding='utf-8-sig', newline='') as stream:
                reader = csv.DictReader(stream)
                rows = list(reader)
            assert reader.fieldnames == ['row_id','source_id','region_id','sample_id','group_id',
                                         'row','col','y',*[f'x_{i+1}' for i in range(cube.shape[2])]]
            assert len(rows) == 4
            assert rows[0]['row_id'] == 'px-000001-000002'
            assert all(row['source_id'] == cube_id and row['region_id'] == 'r-0001' for row in rows)
            assert all(row['sample_id'] == row['group_id'] == '' for row in rows)
            np.testing.assert_array_equal([[int(row['row']),int(row['col'])] for row in rows], np.argwhere(mask))
            assert [row['y'] for row in rows] == ['0']*4
            np.testing.assert_array_equal([[float(row[f'x_{i+1}']) for i in range(cube.shape[2])] for row in rows], cube[mask])
        else:
            from scipy.io import loadmat
            arrays = loadmat(result['path'])
            np.testing.assert_array_equal(arrays['X'], cube[mask])
            assert arrays['X'].dtype == cube.dtype
            np.testing.assert_array_equal(arrays['y'], np.zeros((4,1), dtype=np.int32))
    for instance in guard._guards.values():
        instance.close()
    monkeypatch.setattr(guard, '_guards', {})
    monkeypatch.setattr(guard, '_current', None)
    identity = EngineIdentity()
    restarted = create_app(workspace, identity)
    assert workspace.product_root == root
    with TestClient(restarted, headers={'Authorization':'Bearer '+identity.token}) as client:
        response = client.get(f'/api/v1/settings/projects/{project}/paths')
        assert response.status_code == 200, response.text
        assert response.json()['data_root'] == str(root)
        assert response.json()['output_enabled']
        result = client.post(f'/api/v1/datasets/{cube_id}/annotations/export', json={'format':'npz'})
        assert result.status_code == 200, result.text


def test_independent_project_roots_and_copy_on_path_change(workspace, tmp_path):
    app = create_app(workspace, EngineIdentity())
    first = make_project(app, workspace, tmp_path/'one', '甲')
    cube_id, saved, _, _ = annotated(app, tmp_path, first)
    original = Path(saved['export']['path'])
    content = original.read_bytes()
    set_project_paths(workspace, first, '', str(tmp_path/'moved'))
    new_root = tmp_path/'moved'/first
    assert original.read_bytes() == content
    assert (new_root/'exports'/cube_id/original.name).read_bytes() == content
    second = make_project(app, workspace, tmp_path/'two', '乙')
    assert workspace.product_root == tmp_path/'two'/second
    with projects.bind(first):
        assert workspace.product_root == new_root
        assert app.state.annotation_sessions.registry.get(cube_id)
        assert Path(export_annotation(app.state.annotation_sessions, cube_id, 'npz')['path']).is_relative_to(new_root)
    assert not (workspace.product_root/'exports'/cube_id).exists()


def test_restart_preserves_trashed_legacy_products_without_copying_another_project(workspace, tmp_path, monkeypatch):
    app = create_app(workspace, EngineIdentity())
    service = projects.Projects(workspace.database)
    original = service.list()['current_project_id']
    cube_id, saved, _, _ = annotated(app, tmp_path, original)
    exported = Path(saved['export']['path'])
    other = make_project(app, workspace, tmp_path/'other', '其他项目')
    own_archive, foreign_archive = str(uuid4()), str(uuid4())
    for identifier, content in [(own_archive,b'old model'),(foreign_archive,b'foreign model')]:
        folder = workspace.credential_root/'experiments'/identifier
        folder.mkdir(parents=True)
        (folder/'config.json').write_text('{}', encoding='utf-8')
        (folder/'status.json').write_text('{"status":"succeeded"}', encoding='utf-8')
        (folder/'model.bin').write_bytes(content)
    with projects.bind(other), connect_database(workspace.database) as db:
        projects.register(db, 'experiment', foreign_archive)
    for identifier in (original, other):
        preview = service.deletion_preview(identifier)
        service.delete(identifier, preview['name'], preview['confirmation_token'])
    with connect_database(workspace.database) as db:
        db.execute('INSERT INTO project_path_settings VALUES(?,?,?,?)', (original,'',str(tmp_path/'legacy-output'),'now'))
    for instance in guard._guards.values():
        instance.close()
    monkeypatch.setattr(guard, '_guards', {})
    monkeypatch.setattr(guard, '_current', None)
    create_app(workspace, EngineIdentity())
    page = service.list()
    assert page['projects'] == [] and page['current_project_id'] is None
    assert {p['id'] for p in page['deleted_projects']} == {original,other}
    target = tmp_path/'legacy-output'/original
    assert (target/'exports'/cube_id/exported.name).read_bytes() == exported.read_bytes()
    assert (target/'experiments'/own_archive/'model.bin').read_bytes() == b'old model'
    assert not (target/'experiments'/foreign_archive).exists()
    with projects.bind(original), pytest.raises(DataError) as failure:
        app.state.dataset_registry.get(cube_id)
    assert failure.value.code == 'RESOURCE_NOT_FOUND'


def test_existing_annotations_are_copied_and_bad_path_keeps_previous(workspace, tmp_path):
    app = create_app(workspace, EngineIdentity())
    with connect_database(workspace.database) as db:
        project = projects.current(db)
    cube_id, saved, _, _ = annotated(app, tmp_path, project)
    original = Path(saved['export']['path'])
    result = set_project_paths(workspace, project, '', str(tmp_path/'chosen'))
    assert (Path(result['data_root'])/'exports'/cube_id/original.name).is_file()
    from spectrumagent.data import DataError
    with pytest.raises(DataError):
        set_project_paths(workspace, project, str(tmp_path/'source'), str(tmp_path/'source'))
    assert workspace.product_root == Path(result['data_root'])


def test_local_settings_messages_are_saved_and_secrets_are_redacted(workspace, tmp_path):
    identity = EngineIdentity()
    app = create_app(workspace, identity)
    project = make_project(app, workspace, tmp_path/'chosen')
    sid = app.state.agent_sessions.create(project_id=project)['id']
    from uuid import uuid4
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        body = {'request_id': str(uuid4()), 'user_input': '设置API KEY为do-not-save-this-key', 'answer': 'API KEY 已在本机保存。'}
        response = client.post(f'/api/v1/agent/sessions/{sid}/local-exchanges', json=body)
        assert response.status_code == 200, response.text
        assert [event['kind'] for event in response.json()['events']] == ['user', 'done']
        repeated = client.post(f'/api/v1/agent/sessions/{sid}/local-exchanges', json=body)
        assert len(repeated.json()['events']) == 2
    text = (workspace.product_root/'conversations'/sid/'context.json').read_text('utf-8')
    assert 'do-not-save-this-key' not in text
    assert '内容已隐藏' in text


def test_disconnected_project_does_not_prevent_other_project_saving(workspace, tmp_path):
    app = create_app(workspace, EngineIdentity())
    first = make_project(app, workspace, tmp_path/'one', '甲')
    first_root = workspace.product_root
    first_root.rename(first_root.with_name(first+'-offline'))
    second = make_project(app, workspace, tmp_path/'two', '乙')
    sid = app.state.agent_sessions.create(project_id=second)['id']
    AgentStore(workspace.database).new_round(sid, '保存到第二个项目', [], status='done')
    assert (workspace.product_root/'conversations'/sid/'context.json').is_file()
    assert not first_root.exists()
    assert first in guard.for_database(workspace.database).project_save_errors
    from spectrumagent.data import DataError
    with pytest.raises(DataError, match='无法复制'):
        set_project_paths(workspace, first, '', str(tmp_path/'new-one'))
    assert guard.for_database(workspace.database).project_outputs[first] == first_root


def test_sam_binary_state_projects_losslessly_and_can_be_read_again(workspace, tmp_path):
    import base64
    from hashlib import sha256
    from spectrumagent.annotation.engines.sam import packed, unpacked
    from spectrumagent.storage.workspaces import persist
    app = create_app(workspace, EngineIdentity())
    project = make_project(app, workspace, tmp_path/'chosen')
    cube_id, _, _, _ = annotated(app, tmp_path, project)
    payload = packed({'rows': [[1, 2, 2]], 'score': 0.875, 'model_name': 'SAM'})
    with connect_database(workspace.database) as db:
        db.execute('INSERT INTO annotation_sam_view VALUES (?,?,?,?)', ('view', cube_id, 'hash', '{}'))
        db.execute('INSERT INTO annotation_sam_candidate(ref,cube_id,view_ref,revision,group_ref,payload) VALUES (?,?,?,?,?,?)',
                   ('candidate', cube_id, 'view', 1, 'group', payload))
    root = workspace.product_root
    state = json.loads((root/'project.json').read_text('utf-8'))
    binary = state['state']['annotation_sam_candidate'][0]['payload']
    assert binary == dict(kind='sqlite_blob', encoding='base64', data=base64.b64encode(payload).decode('ascii'),
                          size_bytes=len(payload), sha256=sha256(payload).hexdigest())
    assert unpacked(base64.b64decode(binary['data'], validate=True))['rows'] == [[1, 2, 2]]
    with connect_database(workspace.database) as db:
        assert db.execute('SELECT payload FROM annotation_sam_candidate').fetchone()[0] == payload
    persist(workspace.database, projects={project})
    assert json.loads((root/'project.json').read_text('utf-8')) == state
    assert project not in guard.for_database(workspace.database).project_save_errors


def test_invalid_projection_reports_file_field_and_type_without_losing_local_commit(workspace, tmp_path):
    from spectrumagent.storage.workspaces import persist
    app = create_app(workspace, EngineIdentity())
    project = make_project(app, workspace, tmp_path/'chosen')
    root = workspace.product_root
    previous = (root/'project.json').read_bytes()
    with connect_database(workspace.database) as db:
        db.execute('CREATE TABLE projection_probe(project_id TEXT, value REAL)')
        db.execute('INSERT INTO projection_probe VALUES (?,?)', (project, float('inf')))
    error = guard.for_database(workspace.database).project_save_errors[project]
    assert str(root/'project.json') in error
    assert 'state.projection_probe[0].value' in error and 'float' in error
    assert (root/'project.json').read_bytes() == previous
    with connect_database(workspace.database) as db:
        assert db.execute('SELECT value FROM projection_probe').fetchone()[0] == float('inf')
    with pytest.raises(ValueError, match='projection_probe'):
        persist(workspace.database, projects={project})


def test_experiment_products_use_bound_project_and_remain_discoverable(workspace, tmp_path):
    from test_experiments import config_for
    from spectrumagent.experiments.schema import ExperimentConfig
    from spectrumagent.experiments.service import ExperimentService
    app = create_app(workspace, EngineIdentity())
    first = make_project(app, workspace, tmp_path/'one', '甲')
    service = ExperimentService(workspace)
    result = service.run(ExperimentConfig.model_validate(config_for(tmp_path)))
    identifier = result['experiment_id']
    assert service.folder(identifier).is_relative_to(tmp_path/'one'/first/'experiments')
    second = make_project(app, workspace, tmp_path/'two', '乙')
    assert service.archive.list()['total'] == 0
    with projects.bind(first):
        assert service.archive.list()['total'] == 1
        assert service.artifact(identifier, 'model.joblib').is_file()
    assert workspace.product_root == tmp_path/'two'/second


def test_preprocess_and_deletion_follow_project_directory(workspace, tmp_path):
    from spectrumagent.preprocess.recipes import RecipeStore
    app = create_app(workspace, EngineIdentity())
    project = make_project(app, workspace, tmp_path/'chosen')
    cube_id, saved, _, _ = annotated(app, tmp_path, project, reflectance=True)
    source = tmp_path/'source'/'sample.dat'
    before = source.read_bytes()
    recipe = RecipeStore(workspace.database).create('project-storage-test', '测试配方', None,
                        {'steps':[{'op':'snv','version':1,'params':{}}]})
    run = app.state.preprocess_runner.run(cube_id, saved['id'], recipe['versions'][0]['id'])
    assert run['status'] == 'succeeded', run
    root = workspace.product_root
    assert list((root/'preprocessed'/cube_id/run['id']).glob('*.json'))
    recycle = app.state.dataset_registry.recycle
    preview = recycle.preview(cube_id)
    recycle.delete(cube_id, confirm=True, preview_token=preview['preview_token'])
    assert not (root/'annotations'/cube_id/'current').exists()
    assert not (root/'preprocessed'/cube_id/run['id']).exists()
    assert source.read_bytes() == before


def test_creation_requires_directory_and_path_change_checks_background_queue(workspace, tmp_path):
    identity = EngineIdentity()
    app = create_app(workspace, identity)
    project = make_project(app, workspace, tmp_path/'chosen')
    sid = app.state.agent_sessions.create(project_id=project)['id']
    tasks = app.state.agent_sessions.annotation_tasks
    tasks.receipts['test-pending'] = {'owner_session_id':sid, 'task_status':'queued'}
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        assert client.post('/api/v1/agent/projects', json={'name':'缺少目录'}).status_code == 400
        changed = client.put(f'/api/v1/settings/projects/{project}/paths', json={'source_path':'', 'output_root':str(tmp_path/'new')})
        assert changed.status_code == 409, changed.text
        assert changed.json()['error'] == 'PROJECT_BUSY'
    tasks.receipts.pop('test-pending')
    assert workspace.product_root == tmp_path/'chosen'/project
