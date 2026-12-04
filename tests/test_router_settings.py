"""Main model settings upgrade and write-only credential boundaries."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from test_experiments import workspace
from backend.database import connect_database
from backend.identity import EngineIdentity
from backend.paths import AppPaths
from spectrumagent.agent import credential_store, llm, settings_store
from spectrumagent.api import settings as settings_api
from spectrumagent.app import create_app


SETTINGS = '/api/v1/settings/llm'
MAIN = dict(base_url='https://main.example.test/v1', model='main-model', temperature='0.35',
            max_tokens='321', timeout_ms='2000', egress_enabled=False)
OBSOLETE_FIELDS = dict(router_model='small-model', router_base_url='https://retired.example.test/v1')


def start(paths):
    paths.create_directories()
    identity = EngineIdentity()
    return TestClient(create_app(paths, identity), headers={'Authorization': 'Bearer ' + identity.token})


@pytest.mark.parametrize('legacy', [{}, OBSOLETE_FIELDS])
def test_permanent_snapshot_restores_every_main_setting_and_only_writes_current_fields(workspace, tmp_path, monkeypatch, legacy):
    root = tmp_path / 'permanent'
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(root))
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    path = settings_store.config_path(root)
    path.parent.mkdir(parents=True)
    snapshot = json.dumps({**MAIN, **legacy})
    path.write_text(snapshot, encoding='utf-8', newline='\n')
    with start(workspace) as client:
        assert client.get(SETTINGS).json() == {**MAIN, 'has_key': False}
        assert path.read_text('utf-8') == snapshot
        for field, value in OBSOLETE_FIELDS.items():
            assert client.put(SETTINGS, json={**MAIN, field: value}).status_code == 400
        assert client.put(SETTINGS, json={**MAIN, 'unknown': ''}).status_code == 400
        assert client.put(SETTINGS + '/router-key', json={'key': ''}).status_code == 404
        assert client.post(SETTINGS + '/verify-router').status_code == 404
        with connect_database(workspace.database) as db:
            db.executemany('INSERT INTO llm_settings(key,value) VALUES (?,?)', OBSOLETE_FIELDS.items())
        assert client.get(SETTINGS).json() == {**MAIN, 'has_key': False}
        updated = {**MAIN, 'max_tokens': '650'}
        assert client.put(SETTINGS, json=updated).json() == {**updated, 'has_key': False}
        assert json.loads(path.read_bytes()) == updated


def test_main_verification_respects_model_key_and_egress(workspace, monkeypatch):
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    requests = []

    def mock(request):
        requests.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ready'}, 'finish_reason': 'stop'}]})

    monkeypatch.setattr(settings_api, 'OpenAICompatibleClient',
                        lambda db, **kw: llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(mock), **kw))
    with start(workspace) as client:
        client.put(SETTINGS, json=MAIN)
        assert client.post(SETTINGS + '/verify').json()['status'] == 'disabled'
        client.put(SETTINGS, json={**MAIN, 'egress_enabled': True})
        assert client.post(SETTINGS + '/verify').json()['status'] == 'unconfigured' and not requests
        llm.set_api_key('main-probe-key')
        response = client.post(SETTINGS + '/verify')
        assert response.json()['status'] == 'available' and 'main-probe-key' not in response.text
        assert requests[0].headers['authorization'] == 'Bearer main-probe-key'
        assert str(requests[0].url) == MAIN['base_url'] + '/chat/completions'
        assert json.loads(requests[0].content)['model'] == MAIN['model']


@pytest.mark.skipif(not credential_store.available(), reason='Windows DPAPI required')
def test_main_credential_is_encrypted_restored_and_cleared(workspace, tmp_path, monkeypatch):
    root = tmp_path / 'permanent'
    monkeypatch.setenv('SPECTRUMAGENT_PERMANENT_ROOT', str(root))
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    secret = 'primary-fixture-secret'
    with start(workspace) as client:
        assert client.put(SETTINGS, json=MAIN).status_code == 200
        assert client.put(SETTINGS + '/key', json={'key': secret}).json() == {'has_key': True}
        assert secret not in client.get(SETTINGS).text
    slot = credential_store.credential_path(root)
    encrypted = slot.read_bytes()
    assert encrypted.startswith(credential_store.MAGIC) and secret.encode() not in encrypted
    llm.set_api_key('')
    with start(AppPaths(tmp_path / 'restart')) as client:
        assert client.get(SETTINGS).json() == {**MAIN, 'has_key': True}
        assert client.put(SETTINGS + '/key', json={'key': ''}).json() == {'has_key': False}
    assert not slot.exists() and not llm.has_api_key()
