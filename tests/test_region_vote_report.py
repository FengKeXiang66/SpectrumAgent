"""Local comparison reports use authorized prediction archives, never models or cubes."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from spectrumagent.data import DataError
from spectrumagent.experiments import inference_report, vote_archive
from test_region_vote import actions, configured, image, workspace, synthetic, checksum
from test_operator_read_scope import restrict


def test_comparison_uses_original_session_and_keeps_archive(actions, monkeypatch):
    service, sid, _, _, _, app = actions
    result, folder, _ = synthetic(actions)
    model, run = result['model_id'], result['run_id']
    api = app.state.agent_tools.experiment_dialogue.inference.service
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected source/model read or duplicate vote')
    monkeypatch.setattr(service.runner.registry, 'readable', forbidden)
    monkeypatch.setattr(api.experiments.archive, 'load_model', forbidden)
    monkeypatch.setattr(api, '_image', forbidden)
    # A legacy cached report has no voting column.
    api.prepare_report(model, run)
    before = {p:checksum(p.read_bytes()) for p in folder.iterdir() if p.is_file()}
    monkeypatch.setattr(inference_report, 'companion_artifacts', forbidden)
    base = f'/api/v1/agent/sessions/{sid}/experiment-history/{model}/inferences/{run}'
    client = TestClient(app)
    assert client.get(base+'/report-location').status_code == 401
    client.headers['Authorization'] = 'Bearer '+app.state.testing_identity.token
    assert client.post(base+'/report').json() == {'ready':True}
    info = client.get(base+'/report-location').json()
    report = Path(info['path'])
    assert report.parent == folder and report.name == 'report-'+checksum(report.read_bytes())[:24]+'.html'
    assert info['report_sha256'] == checksum(report.read_bytes())
    html = report.read_text('utf-8')
    assert html.count('<h4>区域投票</h4>') == html.count('class="group" open') == 2
    assert '共 6 个区域 · 唯一胜出 3 · 平票 1 · 无有效票 2' in html
    assert 'data-vote-key' in html and str(folder) not in html
    monkeypatch.setattr(vote_archive, 'compute', forbidden)
    assert client.get(base+'/report-location').json() == info
    with ZipFile(BytesIO(client.get(base+'/export').content)) as archive:
        assert archive.read('report.html') == report.read_bytes()
        assert len([p for p in archive.namelist() if p.endswith('.html')]) == 1
        for index in range(2):
            ticket = client.get(base+f'/region-votes/{index}').json()
            data = client.get(base+f'/region-votes/{index}/export', params={'expected':ticket['key']})
            with ZipFile(BytesIO(data.content)) as vote:
                png = vote.read('whole.png')
                name = 'regions-'+checksum(png)[:24]+'.png'
                assert f'src="{name}"' in html and archive.read(name) == png
                assert ticket['key'] in html
            assert checksum(archive.read(f'{index}.npz')) == result['artifacts'][f'{index}.npz']['sha256']
    other = base.replace(sid,app.state.agent_sessions.create()['id'])
    assert Path(client.get(other+'/report-location').json()['path']).name == 'report.html'
    with ZipFile(BytesIO(client.get(other+'/export').content)) as archive:
        assert not any(name.startswith('regions-') for name in archive.namelist())
        assert b'data-vote-key' not in archive.read('report.html')
    assert all(checksum(p.read_bytes()) == digest for p,digest in before.items())
    report.write_bytes(b'changed')
    with pytest.raises(DataError):
        api.prepare_report(model,run,owner=sid)


def test_export_first_with_one_ineligible_image(actions, monkeypatch):
    _, sid, _, _, _, app = actions
    result, folder, _ = synthetic(actions)
    model, run = result['model_id'], result['run_id']
    api = app.state.agent_tools.experiment_dialogue.inference.service
    pair = vote_archive.pair
    def partial(path, result, index):
        if index == 1:
            raise DataError('REGION_VOTE_INVALID','hidden path')
        return pair(path,result,index)
    monkeypatch.setattr(vote_archive,'pair',partial)
    assert not (folder/'report.html').exists()
    with ZipFile(BytesIO(api.export(model,run,owner=sid))) as archive:
        html = archive.read('report.html').decode()
        assert '1 / 2 幅可用' in html and 'hidden path' not in html
        assert html.count('未能核实') == html.count('data-vote-key=') == 1
        assert 'src="1.png"' in html and 'src="1_input.png"' in html
        assert len([p for p in archive.namelist() if p.startswith('regions-')]) == 1
    # Newly protected input may not reuse yesterday's figure or reopen a mask.
    monkeypatch.setattr(vote_archive,'pair',pair)
    restrict(actions,'reserve')
    monkeypatch.setattr(vote_archive,'geometry',lambda *a:pytest.fail('reserved mask read'))
    monkeypatch.setattr(vote_archive,'verified_items',lambda *a:pytest.fail('stale vote read'))
    with ZipFile(BytesIO(api.export(model,run,owner=sid))) as archive:
        html = archive.read('report.html').decode()
        assert '区域投票暂不可用' in html and 'data-vote-key' not in html
        assert not any(p.startswith('regions-') for p in archive.namelist())
