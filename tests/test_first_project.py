"""A fresh installation requires an explicitly named, located first project."""
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'src-python')]

from backend.database import connect_database
from backend.identity import EngineIdentity
from backend.paths import AppPaths
from spectrumagent import projects
from spectrumagent.app import create_app
from spectrumagent.storage import guard
from spectrumagent.annotation.migrations import migrate


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    temp = tmp_path/'system-temp'
    temp.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(temp))
    monkeypatch.setattr(guard, '_guards', {})
    monkeypatch.setattr(guard, '_current', None)
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(tmp_path/'permanent'))
    paths = AppPaths(tmp_path/'app')
    paths.create_directories()
    yield paths
    for instance in guard._guards.values():
        instance.close()


def test_empty_install_stays_empty_and_blocks_work_until_project_creation(fresh, tmp_path):
    identity = EngineIdentity()
    app = create_app(fresh, identity)
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        assert client.get('/api/v1/agent/projects').json() == {'projects':[], 'deleted_projects':[], 'current_project_id':None}
        assert client.get('/api/v1/agent/sessions').json() == {'sessions':[], 'next_cursor':None}
        assert client.get('/api/v1/agent/runtime').status_code == 200
        for path, body in [('/api/v1/agent/sessions', {}), ('/api/v1/datasets/import', {'path':str(tmp_path/'not-imported')})]:
            response = client.post(path, json=body)
            assert response.status_code == 409, response.text
            assert response.json()['error'] == 'PROJECT_REQUIRED'
        with connect_database(fresh.database) as db:
            assert db.execute('SELECT count(*) FROM project').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM agent_session').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM dataset_registry').fetchone()[0] == 0
        response = client.post('/api/v1/agent/projects', json={'name':'我的第一个项目', 'output_root':str(tmp_path/'chosen')})
        assert response.status_code == 201, response.text
        project = response.json()['id']
        assert client.get('/api/v1/agent/projects').json()['current_project_id'] == project
        response = client.post('/api/v1/agent/sessions', json={'project_id':project})
        assert response.status_code == 200, response.text
        sid = response.json()['id']
        assert (tmp_path/'chosen'/project/'conversations'/sid/'context.json').is_file()
    restarted = create_app(fresh, EngineIdentity())
    listing = projects.Projects(restarted.state.dataset_registry.database).list()
    assert listing['current_project_id'] == project
    assert [item['name'] for item in listing['projects']] == ['我的第一个项目']


def test_reopening_an_unused_install_does_not_seed_a_project(fresh):
    for _ in range(2):
        create_app(fresh, EngineIdentity())
        assert projects.Projects(fresh.database).list()['projects'] == []
        assert projects.Projects(fresh.database).list()['current_project_id'] is None


def test_deleting_last_project_stays_empty_after_restart_and_allows_recovery(fresh, tmp_path):
    identity = EngineIdentity()
    app = create_app(fresh, identity)
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        project = client.post('/api/v1/agent/projects', json={
            'name':'默认项目', 'output_root':str(tmp_path/'chosen')}).json()['id']
        sid = client.post('/api/v1/agent/sessions', json={'project_id':project}).json()['id']
        context = tmp_path/'chosen'/project/'conversations'/sid/'context.json'
        assert context.is_file()
        preview = client.get(f'/api/v1/agent/projects/{project}/deletion-preview').json()
        response = client.post(f'/api/v1/agent/projects/{project}/trash', json={
            'confirm_name':preview['name'], 'confirmation_token':preview['confirmation_token']})
        assert response.status_code == 200, response.text
        assert response.json() == {'project_id':project, 'deleted':True, 'current_project_id':None}
        assert client.get('/api/v1/agent/projects').json()['projects'] == []
        assert client.get('/api/v1/agent/sessions').json() == {'sessions':[], 'next_cursor':None}
        assert client.post('/api/v1/agent/sessions', json={}).json()['error'] == 'PROJECT_REQUIRED'
        assert context.is_file()

    identity = EngineIdentity()
    restarted = create_app(fresh, identity)
    with TestClient(restarted, headers={'Authorization':'Bearer '+identity.token}) as client:
        page = client.get('/api/v1/agent/projects').json()
        assert page['projects'] == [] and page['current_project_id'] is None
        assert [p['id'] for p in page['deleted_projects']] == [project]
        assert context.is_file()
        assert client.post(f'/api/v1/agent/projects/{project}/restore').status_code == 200
        assert client.put(f'/api/v1/agent/projects/{project}/current').status_code == 200
        assert client.get(f'/api/v1/agent/sessions/{sid}').status_code == 200
        preview = client.get(f'/api/v1/agent/projects/{project}/deletion-preview').json()
        assert client.post(f'/api/v1/agent/projects/{project}/trash', json={
            'confirm_name':preview['name'], 'confirmation_token':preview['confirmation_token']}).status_code == 200
        response = client.post('/api/v1/agent/projects', json={
            'name':'默认项目', 'output_root':str(tmp_path/'new-location')})
        assert response.status_code == 201, response.text
        new_project = response.json()['id']
        assert new_project != project
        assert client.get('/api/v1/agent/projects').json()['current_project_id'] == new_project
        assert client.post('/api/v1/agent/sessions', json={'project_id':new_project}).status_code == 200
        assert context.is_file()
        assert client.post(f'/api/v1/agent/projects/{project}/restore').json() == {'id':project, 'name':'默认项目'}
        page = client.get('/api/v1/agent/projects').json()
        assert page['current_project_id'] == new_project
        assert {p['id'] for p in page['projects']} == {project, new_project}
        assert client.get(f'/api/v1/agent/sessions/{sid}').status_code == 200
        assert len(list((tmp_path/'new-location'/new_project/'conversations').glob('*/context.json'))) == 1
        with connect_database(fresh.database) as db:
            with projects.bind(new_project):
                assert not projects.owned(db, 'experiment', 'unindexed-legacy-archive')
            with projects.bind(project):
                assert projects.owned(db, 'experiment', 'unindexed-legacy-archive')


def test_legacy_unassigned_datasets_still_receive_a_compatibility_project(fresh):
    with connect_database(fresh.database) as db:
        db.execute('CREATE TABLE dataset_registry(id TEXT PRIMARY KEY)')
        db.execute("INSERT INTO dataset_registry VALUES('legacy-cube')")
    with connect_database(fresh.database) as db:
        migrate(db)
    with connect_database(fresh.database) as db:
        project = db.execute("SELECT id FROM project WHERE name='默认项目'").fetchone()[0]
        assert db.execute('SELECT project_id FROM dataset_registry').fetchone()[0] == project
    with connect_database(fresh.database) as db:
        migrate(db)
    with connect_database(fresh.database) as db:
        assert db.execute('SELECT count(*) FROM project').fetchone()[0] == 1
