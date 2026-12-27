"""Project-scoped diagnostics and a tool receipt with aggregate facts only."""
import base64
import csv
from io import StringIO
import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.experiments import data_profile as profile
from test_csv_primary_store import application, csv_env, commit, external, mapping, workspace
from test_csv_unified_workflow import publish
from test_experiment_conversation import ChatResult, ScriptedModel, enable_kit, machine_for, tool
from test_workspace_training import imported

CARD = 'experiments.data_profile_presentation'
TOOL = 'experiments.data_profile'
WAVES = [1010., 1020., 1030., 1040.]


def receipt(events, name=CARD):
    return next(data['result_summary'] for event, data in events if event=='step' and data['tool']==name)


def spectra():
    centers = np.array([[1.,2.,3.,4.],[1.06,2.01,3.,4.03],[2.,8.,3.,1.]])
    variants = np.array([[-.02,-.01,0,.01], [.04,.01,0,-.01],
                         [-.04,-.001,0,-.05], [.02,.001,0,.05]])
    return np.concatenate([center + variants for center in centers]), ['A']*4+['B']*4+['C']*4


def publish_profile(env, tmp_path, X, labels):
    features = ['a','b','c','d']
    settings = mapping(target='classification' if labels is not None else 'none')
    settings['feature_columns'] = features
    settings['axis'].update(axis_kind='wavelength', feature_count=4, wavelengths=WAVES, wavelength_unit='nm')
    out = StringIO(newline='')
    writer = csv.writer(out)
    writer.writerow(features + (['y'] if labels is not None else []))
    for i, row in enumerate(X):
        values = [None if np.isnan(value) else value for value in row]
        writer.writerow(values + ([labels[i]] if labels is not None else []))
    body = external(env, tmp_path, raw=out.getvalue().encode(), config=settings)
    table = commit(env, body)['dataset']['id']
    return table, body.source.path


def data_service(app):
    return app.state.agent_tools.experiment_dialogue.data_profiles


def send(app, owner, model=None, **kwargs):
    return list(machine_for(app, owner, model or ScriptedModel()).message(**kwargs))


def test_project_csv_profile_identifies_regression_table_and_unit(csv_env, tmp_path):
    app, _, caller = csv_env
    table = publish(csv_env, tmp_path, kind='regression', group='source', target_unit='%')
    service = data_service(app)
    result = service.run(caller.session_id, 'project_csv', table)
    report = service.summary(caller.session_id, result['profile_id'])
    assert report['source_table_id'] == table and '%' in report['source_note']
    assert report['target_distribution']['n'] == 48 and not report['classes']
    html = service.export_report(caller.session_id, result['profile_id']).decode('utf-8')
    assert '连续目标单位 %' in html and '每类上限' not in html and '各类均值' not in html


def test_multiclass_project_csv_matches_distances_and_bands(csv_env, tmp_path):
    app, worker, caller = csv_env
    service = data_service(app)
    X, y = spectra()
    table, source = publish_profile(csv_env, tmp_path, X, y)
    from pathlib import Path
    original = Path(source).read_bytes()
    result = service.run(caller.session_id, 'project_csv', table)
    report = service.summary(caller.session_id, result['profile_id'])
    assert report['wavelength_range_nm'] == [WAVES[0], WAVES[-1]] and report['sg_ready']
    assert report['total_count'] == report['valid_count'] == 12
    assert all(row['count'] == row['selected_count'] == 4 for row in report['classes'])
    A, B, C = X.reshape(3, 4, 4)
    means = [group.mean(axis=0) for group in (A,B,C)]
    cosine = np.dot(*means[:2])/(np.linalg.norm(means[0])*np.linalg.norm(means[1]))
    expected = {'sam_deg':float(np.degrees(np.arccos(cosine))), 'cosine':1-cosine,
                'euclidean':float(np.linalg.norm(means[0]-means[1]))}
    for key,value in expected.items():
        row = report['distances'][key]
        assert row['between'][0][1] == pytest.approx(value, abs=1e-10)
        assert row['between'][0][0] == 0
        assert row['closest']['first'] == 'A' and row['closest']['second'] == 'B'
        assert row['separability'][0][1] == pytest.approx(value/((row['within'][0]['std']+row['within'][1]['std'])/2))
    np.testing.assert_allclose(profile.distance('sam_deg', A, means[1]),
                               profile.distance('sam_deg', 3*A, 8*means[1]), atol=1e-10)
    assert report['top_bands'][0]['position'] == 1020.
    assert all(row['position'] != 1030. for row in report['top_bands'])
    assert any(row['first_band'] < row['last_band'] for row in report['high_score_ranges'])
    assert report['preprocessing_comparison'] is None and report['plots'] == list(profile.PLOTS[:2])
    for name in report['plots']:
        image = base64.b64decode(service.plot(caller.session_id,result['profile_id'],name)['png_base64'])
        assert image[:8] == b'\x89PNG\r\n\x1a\n' and len(image) > 1000
    assert Path(source).read_bytes() == original
    assert not list((worker.store.root()/'cache'/'csv-v3').glob(table))


def test_workspace_sampling_reads_only_saved_labels(csv_env, tmp_path, monkeypatch):
    app, _, _ = csv_env
    folder = tmp_path/'envi'
    folder.mkdir()
    sid, base, _ = imported(app, folder, count=2, prepare_training=False)
    service = data_service(app)
    before = base._read(sid)
    monkeypatch.setattr(profile,'CAP',7)
    one = service.summary(sid, service.run(sid,'workspace_annotations')['profile_id'])
    two = service.summary(sid, service.run(sid,'workspace_annotations')['profile_id'])
    assert one['source_kind']=='workspace_annotations' and one['sampled'] and one['seed']==42
    assert one['cap_per_class']==7 and one['valid_count']>14
    assert {row['selected_count'] for row in one['classes']}=={7}
    assert all(row['valid_count']>7 for row in one['classes'])
    for key in ('classes','quality','distances','top_bands'):
        assert one[key]==two[key]
    assert base._read(sid)==before


@pytest.mark.parametrize('labels', [None,['A','A','A','A']])
def test_unlabelled_and_single_class_csv_keeps_missing_and_zero_counts(csv_env,tmp_path,labels):
    app, _, caller = csv_env
    X = np.array([[1.,2.,3.,4.],[0.,0.,0.,0.],[1.,np.nan,2.,3.],[3.,3.,3.,3.]])
    table,_ = publish_profile(csv_env,tmp_path,X,labels)
    service = data_service(app)
    report = service.summary(caller.session_id,service.run(caller.session_id,'project_csv',table)['profile_id'])
    assert report['valid_count']==3 and report['total_count']==4
    assert report['quality']==dict(nan_rows=1,inf_rows=0,zero_variance_rows=2,all_zero_rows=1,small_norm_rows=1)
    assert report['plots']==['mean_curves.png'] and report['distances']=={} and report['top_bands']==[]
    assert '无标签或单类' in report['distance_note']
    # Canonical CSV rejects infinities; a native spectral array can still contain them.
    source = profile.ProfileInput('synthetic',4,None,[(np.array([[1.,2.,3.,np.inf]]),None)],'')
    inf = profile.analyze(source)[0]
    assert inf['quality']['inf_rows']==1 and inf['valid_count']==0


def test_active_draft_profile_never_reads_holdout(csv_env, tmp_path, monkeypatch):
    from test_single_loop_agent import seeded
    from pathlib import Path

    app, _, _ = csv_env
    owner, base, config, _ = seeded(app,tmp_path)
    holdout = Path(config['test']['paths'][0])
    before = base._read(owner)
    load = np.load

    def checked(path,*args,**kwargs):
        assert not isinstance(path,(str,Path)) or Path(path)!=holdout
        return load(path,*args,**kwargs)

    monkeypatch.setattr(np,'load',checked)
    service = data_service(app)
    table = publish(csv_env, tmp_path)
    result = service.run(owner)
    assert result['source_kind']=='active_draft' and base._read(owner)==before
    assert service.run(owner, 'active_draft')['source_kind'] == 'active_draft'
    assert service.run(owner, table_id=table)['source_kind'] == 'project_csv'
    assert base.confirmation(owner) is None and base.tasks.latest(owner) is None


def test_draft_comparison_metrics_artifacts_and_private_receipt(csv_env,tmp_path,monkeypatch):
    from hashlib import sha256
    from pathlib import Path
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from test_single_loop_agent import seeded

    app, worker, caller = csv_env
    owner, base, config, _ = seeded(app, tmp_path)
    steps = [dict(op='band_aggregate', mode='count', target_bands=3), dict(op='snv')]
    base.update(owner, DraftUpdate(expected_revision=1, preprocessing=steps))
    path = Path(config['train']['paths'][0])
    with np.load(path) as archive:
        X, y = archive['X'], archive['y']
    load = np.load
    def guarded(path, *args, **kwargs):
        assert not isinstance(path, (str,Path)) or Path(path) != Path(config['test']['paths'][0])
        return load(path,*args,**kwargs)
    monkeypatch.setattr(np, 'load', guarded)
    model = ScriptedModel(tool(TOOL, {'source_kind':'active_draft'}), ChatResult(content='已完成训练侧对比。', finish_reason='stop'))
    events = send(app,owner,model,content='查看当前草稿预处理前后的数据分布')
    identifier = receipt(events)['profile_id']
    service = data_service(app)
    report = service.summary(owner, identifier)
    comp = report['preprocessing_comparison']
    assert comp['available'] and comp['output_axis_kind']=='wavelength' and comp['output_feature_count']==3
    assert comp['output_wavelength_range_nm']==[1105.,1135.] and 'SNV' in comp['pipeline_label']
    binned = X.reshape(len(X),3,3).mean(axis=2)
    transformed = (binned-binned.mean(axis=1,keepdims=True))/binned.std(axis=1,ddof=1,keepdims=True)
    for key, stat in comp['metrics'].items():
        pair, = stat['pairs']
        assert (pair['first'],pair['second'])==('A','B')
        ratios = []
        for tag, values in [('before', X),('after', transformed)]:
            A,B = (values[y==k] for k in (1,2))
            a,b = A.mean(axis=0),B.mean(axis=0)
            value = profile.distance(key, a[None,:], b)[0]
            ratio = value / np.mean([profile.distance(key,A,a).std(),profile.distance(key,B,b).std()])
            assert pair[tag+'_distance']==pytest.approx(value)
            assert pair[tag+'_ratio']==pytest.approx(ratio)
            assert stat['mean_separability_'+tag]==pytest.approx(ratio)
            ratios.append(ratio)
        change = ratios[1]-ratios[0]
        assert pair['delta_ratio']==pytest.approx(change) and pair['relative_change']==pytest.approx(change/ratios[0])
        assert stat['delta_mean_separability']==pytest.approx(change)
    with connect_database(worker.database) as db:
        digests = json.loads(db.execute('SELECT digests_json FROM data_profile_run WHERE profile_id=?',(identifier,)).fetchone()[0])
        steps = [row[0] for row in db.execute('SELECT result_summary FROM agent_step WHERE session_id=?',(owner,))]
    messages = model.requests[-1][0]
    facts = json.loads(next(json.loads(m['content'])['facts_json'] for m in messages if m['role']=='tool'))
    assert facts['preprocessing_comparison']['metrics']==comp['metrics']
    assert 'processed' not in facts['preprocessing_comparison']
    assert any('delta_mean_separability' in step for step in steps)
    for outbound in (json.dumps(messages),json.dumps(steps)):
        for forbidden in (str(path), path.name, str(X[0,0]), 'png_base64', 'data:image', 'iVBORw0KGgo'):
            assert forbidden not in outbound
    assert report['plots']==list(profile.PLOTS)
    other = app.state.agent_sessions.create(project_id=projects.Projects(worker.database).create('foreign')['id'])['id']
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        for name in report['plots']:
            suffix = f'/data-profiles/{identifier}/plots/{name}'
            response = client.get(f'/api/v1/agent/sessions/{owner}'+suffix)
            raw = base64.b64decode(response.json()['png_base64'])
            assert raw.startswith(b'\x89PNG\r\n\x1a\n') and sha256(raw).hexdigest()==digests[name]
            for sid in (caller.session_id, other):
                assert client.get(f'/api/v1/agent/sessions/{sid}'+suffix).status_code in (403,404)


@pytest.mark.parametrize('op', ['pca', 'snv'])
def test_draft_component_axis_and_degenerate_pipeline(csv_env,tmp_path,op):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from test_single_loop_agent import seeded

    app, _, _ = csv_env
    owner, base, config, _ = seeded(app,tmp_path)
    step = dict(op='pca',n_components=2) if op=='pca' else dict(op='snv')
    if op=='snv':
        path = config['train']['paths'][0]
        with np.load(path) as archive:
            fields = dict(archive)
        fields['X'][0,:] = 1.
        np.savez(path, **fields)
    base.update(owner, DraftUpdate(expected_revision=1, preprocessing=[step]))
    service = data_service(app)
    report = service.summary(owner, service.run(owner,'active_draft')['profile_id'])
    comp = report['preprocessing_comparison']
    if op=='pca':
        assert comp['available'] and comp['output_axis_kind']=='component' and comp['output_feature_count']==2
        assert comp['output_wavelength_range_nm'] is None and report['plots']==list(profile.PLOTS)
    else:
        assert not comp['available'] and '零方差' in comp['reason'] and comp['pipeline_label']=='SNV'
        assert report['quality']['zero_variance_rows']==1 and report['plots']==list(profile.PLOTS[:2])
    for name in report['plots']:
        assert service.file(owner, report['profile_id'], name).startswith(b'\x89PNG')


@pytest.mark.parametrize('source', ['envi', 'csv', 'mat'])
def test_other_training_sources_use_draft_pipeline(csv_env,tmp_path,source):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.experiments.csv_training import prepare_from_csv

    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    if source=='envi':
        from spectrumagent.experiments.workspace_training import prepare
        owner, base, _ = imported(app, tmp_path, count=2, prepare_training=False)
        registry = app.state.dataset_registry
        prepare(base, registry, app.state.annotation_sessions, owner,
                [row['id'] for row in registry.catalog()['datasets']])
    elif source=='csv':
        prepare_from_csv(base,worker.paths,owner,publish(csv_env,tmp_path))
    else:
        from test_mat_import import WAVES as mat_waves, archive_input, spectra as mat_spectra, write_mat
        path = tmp_path/'train.mat'
        X, y = mat_spectra(42)
        write_mat(path,'mat_v73',X=X,y=y,axis=mat_waves[None,:]/1000)
        train = archive_input(path)
        train.pop('paths')
        base.capture(owner,f'"{path}"')
        base.update(owner,DraftUpdate(expected_revision=0,train={**train,'source_refs':['S1']},
                                     classes=[dict(label=1,name='PE'),dict(label=2,name='纸📄')],
                                     axis=dict(kind='archive',role='train')))
    base.update(owner,DraftUpdate(expected_revision=base._read(owner)['revision'],preprocessing=[dict(op='l2')]))
    service = data_service(app)
    report = service.summary(owner,service.run(owner,'active_draft')['profile_id'])
    assert report['preprocessing_comparison']['available']
    assert report['preprocessing_comparison']['pipeline_label']=='L2 归一化'
    assert report['plots']==list(profile.PLOTS)


def test_comparison_aligns_names_when_centers_disappear():
    before = dict(within=[dict(name=n) for n in ('B','C','A')],
                  between=[[0,7,5],[7,0,3],[5,3,0]],separability=[[None,3,0],[3,None,1],[0,1,None]])
    after = dict(within=[dict(name=n) for n in ('A','B')],between=[[0,8],[8,0]],separability=[[None,2],[2,None]])
    stat = profile.compare_distances(before,after,['A','B','C'])
    ab,ac,bc = stat['pairs']
    assert ab==dict(first='A',second='B',before_distance=5,after_distance=8,before_ratio=0,after_ratio=2,
                    delta_ratio=2,relative_change=None)
    assert ac['before_distance']==3 and bc['before_distance']==7
    assert ac['after_ratio'] is bc['delta_ratio'] is None
    assert stat['mean_separability_before']==pytest.approx(4/3) and stat['mean_separability_after']==2


def test_reuse_profile_bands_is_limited_to_original_session_and_active_draft(csv_env, tmp_path, monkeypatch):
    app, worker, caller = csv_env
    sid = caller.session_id
    dialogue = app.state.agent_tools.experiment_dialogue
    table, _ = publish_profile(csv_env, tmp_path, *spectra())
    events = send(app, sid, ScriptedModel(tool(TOOL, {'source_kind': 'project_csv', 'table_id': table}),
                  ChatResult(content='已完成。', finish_reason='stop')), content='查看差异波段')
    summary = receipt(events)
    assert set(summary) == {'profile_id', 'source_kind', 'total_count', 'valid_count'}
    report = data_service(app).summary(sid, summary['profile_id'])
    waves = [row['position'] for row in report['top_bands'][:2]]
    assert len(waves) == 2

    def reuse(owner):
        from test_train_only_and_region_inference import _send_authorized
        app.state.agent_sessions.activate(owner)
        return _send_authorized(
            app, monkeypatch, owner, '用刚才前两个差异波段建方案', '确认写入波段选择',
            enable_kit('experiment', 'draft'), tool('experiments.reuse_bands', {
                'source': 'diff_bands', 'source_id': summary['profile_id'], 'top_n': 2}))

    missing = reuse(sid)
    assert '还没有活跃训练方案' in missing[-1].get('question', ''), missing
    other = app.state.agent_sessions.create(project_id=caller.project_id)['id']
    for owner in (sid, other):
        send(app, owner, ui_action={'kind': 'csv_start_training', 'table_id': table})
    previous = dialogue._read(other)
    denied = reuse(other)
    assert any(e.get('tool') == 'experiments.reuse_bands' and e['result_summary'].get('error') == 'RESOURCE_NOT_FOUND' for e in denied), denied
    assert not any(e.get('tool') == 'experiments.draft_presentation' for e in denied)
    assert dialogue._read(other) == previous
    events = reuse(sid)
    assert any(e.get('tool') == 'experiments.draft_presentation' and e['result_summary']['draft_changed'] for e in events), events
    assert dialogue._read(sid)['document']['preprocessing'][-1] == {
        'op': 'band_select', 'method': 'explicit', 'wavelengths_nm': waves, 'tolerance_nm': 1.0}
    assert dialogue.tasks.latest(sid) is None


def test_scoped_http_summary_plot_and_local_action(csv_env,tmp_path):
    app,worker,caller = csv_env
    X,y = spectra()
    table,_ = publish_profile(csv_env,tmp_path,X,y)
    model = ScriptedModel()
    events = send(app,caller.session_id,model,ui_action={'kind':'data_profile_run','source_kind':'project_csv','table_id':table})
    identifier = receipt(events)['profile_id']
    assert not model.requests and events[-1][0]=='done'
    assert set(receipt(events)) == {'profile_id', 'source_kind', 'total_count', 'valid_count'}
    same = app.state.agent_sessions.create(project_id=caller.project_id)['id']
    foreign = projects.Projects(worker.database).create('foreign')['id']
    foreign_sid = app.state.agent_sessions.create(project_id=foreign)['id']
    prefix = '/api/v1/agent/sessions'
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        url = f'{prefix}/{caller.session_id}/data-profiles/{identifier}'
        assert client.get(url).json()['total_count']==12
        assert client.get(url+'/plots/mean_curves.png').json()['name']=='mean_curves.png'
        for sid in (same,foreign_sid):
            other = f'{prefix}/{sid}/data-profiles/{identifier}'
            for path in (other,other+'/plots/mean_curves.png'):
                assert client.get(path).status_code in (403,404)
        assert client.get(url+'/plots/summary.json').status_code==404
        assert client.get(url+'/plots/%2E%2E%2Fsummary.json').status_code==404


def test_conversation_requests_profile_only_on_demand_and_clarifies_multiple_tables(csv_env,tmp_path):
    app,worker,caller = csv_env
    X,y = spectra()
    X[0,0] = .1234567894321
    table, path = publish_profile(csv_env,tmp_path,X,y)
    as_text = lambda value: ChatResult(content=value,finish_reason='stop')
    idle = ScriptedModel(as_text('你好。'))
    assert send(app,caller.session_id,idle,content='你好')[-1][0]=='done'
    assert TOOL in {t['function']['name'] for t in idle.requests[0][1]}
    assert len(idle.requests) == 1

    def answer(messages):
        tool_data = next(json.loads(m['content']) for m in reversed(messages) if m['role']=='tool')
        facts = json.loads(tool_data['facts_json'])
        assert facts['distances']['sam_deg']['closest']['first']=='A'
        assert 'between' not in facts['distances']['sam_deg']
        assert facts['distances']['sam_deg']['closest']['distance'] > 0
        assert len(facts['distances']['euclidean']['within']) == 3
        assert tool_data['valid_count']==12 and facts['top_bands'][0]['position']==1020.
        return as_text('按光谱角看，A 与 B 目前最接近。')

    model = ScriptedModel(enable_kit('experiment'), tool(TOOL,{}), answer)
    events = send(app,caller.session_id,model,content='帮我做数据体检，哪些类别最接近？')
    assert receipt(events)['valid_count']==12 and events[-1][0]=='done'
    assert events[-1][1]['content']=='按光谱角看，A 与 B 目前最接近。'
    with connect_database(worker.database) as db:
        steps = [row[0] for row in db.execute('SELECT result_summary FROM agent_step WHERE session_id=?',(caller.session_id,))]
    for outbound in (json.dumps(model.requests,ensure_ascii=False),json.dumps(steps,ensure_ascii=False)):
        for forbidden in (str(tmp_path),str(path),'1234567894321','png_base64','data:image','iVBORw0KGgo'):
            assert forbidden not in outbound

    second = publish(csv_env,tmp_path,seed=17)

    def choose(messages):
        tool_data = next(json.loads(m['content']) for m in reversed(messages) if m['role']=='tool')
        assert tool_data['status']=='needs_source'
        assert {row['table_id'] for row in json.loads(tool_data['candidate_tables_json'])}=={table,second}
        return as_text('项目有两张表。请指定要体检的 CSV。')

    model = ScriptedModel(enable_kit('experiment'),tool(TOOL,{}),choose)
    events = send(app,caller.session_id,model,content='看看项目里数据质量如何')
    assert '请指定' in events[-1][1]['content']
    assert all(event!='step' or data['tool']!=CARD for event,data in events)
    with connect_database(worker.database) as db:
        assert db.execute('SELECT COUNT(*) FROM data_profile_run').fetchone()[0]==1


def test_workspace_and_draft_annotation_previews_and_standalone_html_export(csv_env, tmp_path):
    from hashlib import sha256
    from io import BytesIO
    from PIL import Image
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.experiments import spatial_split

    app, worker, caller = csv_env
    folder = tmp_path / 'envi_html'
    folder.mkdir()
    sid, base, _ = imported(app, folder, count=2, prepare_training=False)
    service = data_service(app)

    # 1. Workspace annotations profile generates single-image overlay screenshots + standalone HTML report.
    ws_pid = service.run(sid, 'workspace_annotations')['profile_id']
    ws_summary = service.summary(sid, ws_pid)
    previews = ws_summary['annotation_previews']
    assert len(previews) == 2
    assert [item['file'] for item in previews] == ['annotation_001.png', 'annotation_002.png']
    assert all(item['total_annotated_pixels'] > 0 and item['total_regions'] >= 1 for item in previews)
    assert all(len(item['classes']) >= 1 and item['classes'][0]['color'].startswith('#') for item in previews)

    foreign = projects.Projects(worker.database).create('foreign_html')['id']
    foreign_sid = app.state.agent_sessions.create(project_id=foreign)['id']
    prefix = '/api/v1/agent/sessions'
    with TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token}) as client:
        for item in previews:
            resp = client.get(f'{prefix}/{sid}/data-profiles/{ws_pid}/plots/{item["file"]}')
            assert resp.status_code == 200, resp.text
            raw = base64.b64decode(resp.json()['png_base64'])
            assert raw.startswith(b'\x89PNG\r\n\x1a\n')
            with Image.open(BytesIO(raw)) as img:
                assert img.mode == 'RGB' and min(img.size) >= 4
        assert client.get(f'{prefix}/{sid}/data-profiles/{ws_pid}/plots/annotation_1.png').status_code == 404

        export_url = f'{prefix}/{sid}/data-profiles/{ws_pid}/export/report'
        exported = client.get(export_url)
        assert exported.status_code == 200
        assert exported.headers['content-type'] == 'application/octet-stream'
        html = exported.content.decode('utf-8')
        assert html.startswith('<!doctype html>')
        assert '数据分布与差异体检报告' in html
        assert 'data-annotation-previews="1"' in html
        assert '光谱角 SAM' in html and '余弦距离' in html and '欧氏距离' in html
        assert '可分性比值矩阵' in html and 'Top 差异波段' in html
        assert html.count('data:image/png;base64,') == len(ws_summary['plots']) + len(previews)
        assert str(folder) not in html
        for bad_sid in (caller.session_id, foreign_sid):
            assert client.get(f'{prefix}/{bad_sid}/data-profiles/{ws_pid}/export/report').status_code in (403, 404)

    # 2. Active ROI draft with spatial holdout + test_usage='none' + preprocessing exports both comparison & holdout overlays.
    from spectrumagent.experiments import workspace_training
    with connect_database(base.database) as db:
        cubes = workspace_training.confirmed_cube_ids(db)
    workspace_training.prepare(base, app.state.dataset_registry, app.state.annotation_sessions, sid, cubes)
    base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'], test_usage='none',
                                 preprocessing=[{'op': 'snv'}]))
    app.state.agent_sessions.activate(sid)
    send(app, sid, ScriptedModel(tool('experiments.workspace_split', {
        'spatial': dict(axis='vertical', basis='image', position=0.5, test_side='after'),
    })), content='按原图纵向50%空间划分，右侧留出')
    card = spatial_split.latest(base, sid, base._read(sid)['revision'])
    workspace_training.split(base, sid, spatial_id=card['spatial_id'])
    draft_pid = service.run(sid, 'active_draft')['profile_id']
    draft_summary = service.summary(sid, draft_pid)
    assert len(draft_summary['annotation_previews']) == 2
    assert all(item['held_out_regions'] > 0 and '虚线浅灰区' in item.get('note', '')
               for item in draft_summary['annotation_previews'])
    draft_html = service.export_report(sid, draft_pid).decode('utf-8')
    assert '预处理前后对比' in draft_html
    assert '虚线浅灰区：留出未参与本次体检' in draft_html
    assert draft_html.count('data:image/png;base64,') == len(draft_summary['plots']) + len(draft_summary['annotation_previews'])

    # 3. Pure project CSV profile exports HTML cleanly without annotation screenshots; legacy summary without key still exports.
    X, y = spectra()
    table, _ = publish_profile(csv_env, tmp_path, X, y)
    csv_pid = service.run(caller.session_id, 'project_csv', table)['profile_id']
    csv_summary = service.summary(caller.session_id, csv_pid)
    assert csv_summary['annotation_previews'] == []
    csv_html = service.export_report(caller.session_id, csv_pid).decode('utf-8')
    assert '无对应的原图标注截图' in csv_html and csv_html.count('data:image/png;base64,') == len(csv_summary['plots'])

    # Simulate legacy summary.json without annotation_previews key + updated digest.
    profile_folder = service.folder(caller.project_id, csv_pid)
    legacy = dict(csv_summary)
    legacy.pop('annotation_previews', None)
    legacy.pop('annotation_preview_note', None)
    summary_path = profile_folder / 'summary.json'
    summary_path.write_text(json.dumps(legacy, ensure_ascii=False), encoding='utf-8')
    with connect_database(worker.database) as db:
        digests = json.loads(db.execute('SELECT digests_json FROM data_profile_run WHERE profile_id=?', (csv_pid,)).fetchone()[0])
        digests['summary.json'] = sha256(summary_path.read_bytes()).hexdigest()
        db.execute('UPDATE data_profile_run SET digests_json=? WHERE profile_id=?', (json.dumps(digests), csv_pid))
    assert '当前体检未附带原图标注截图' in service.export_report(caller.session_id, csv_pid).decode('utf-8')


def test_cancelled_data_profile_action_clears_running_round_and_bsq_profile_matches(csv_env, tmp_path, monkeypatch):
    from spectrumagent.agent.execution import RequestCancelled
    from spectrumagent.data.readers import open_envi
    from test_ui_actions import action as send_action

    app, worker, _ = csv_env
    folder = tmp_path / 'bsq_envi'
    folder.mkdir()
    sid, base, _ = imported(app, folder, count=2, prepare_training=False)
    service = data_service(app)
    baseline_res = service.run(sid, 'workspace_annotations')
    baseline = service.summary(sid, baseline_res['profile_id'])

    # Re-write both registered ENVI cubes into fresh BSQ files to exercise sequential BSQ extraction + 3-band preview.
    bsq_dir = tmp_path / 'bsq_converted'
    bsq_dir.mkdir()
    with connect_database(base.database) as db:
        rows = db.execute('SELECT id, payload FROM dataset_registry').fetchall()
    dtype_codes = {'uint8': 1, 'int16': 2, 'int32': 3, 'float32': 4, 'float64': 5, 'uint16': 12, 'uint32': 13}
    for idx, (cube_id, raw_payload) in enumerate(rows):
        info = json.loads(raw_payload)
        src = open_envi(info['header_path'], info['data_path'], raw=True)
        cube_data = np.asarray(src.to_numpy())
        lines, samples, bands = cube_data.shape
        code = dtype_codes[cube_data.dtype.name]
        dat_path = bsq_dir / f'cube_{idx}.dat'
        hdr_path = bsq_dir / f'cube_{idx}.hdr'
        dat_path.write_bytes(np.ascontiguousarray(cube_data.transpose(2, 0, 1)).tobytes())
        waves_str = ', '.join(str(float(w)) for w in info['wavelengths'])
        scale = float((info.get('metadata') or {}).get('scale_factor', 1.0))
        hdr_text = (
            'ENVI\n'
            f'samples = {samples}\n'
            f'lines = {lines}\n'
            f'bands = {bands}\n'
            'header offset = 0\n'
            'file type = ENVI Standard\n'
            f'data type = {code}\n'
            'interleave = bsq\n'
            'byte order = 0\n'
            f'reflectance scale factor = {scale}\n'
            'wavelength units = nm\n'
            f'wavelength = {{{waves_str}}}\n'
        )
        hdr_path.write_text(hdr_text, encoding='utf-8')
        info['header_path'] = str(hdr_path)
        info['data_path'] = str(dat_path)
        info['interleave'] = 'bsq'
        with connect_database(base.database) as db:
            db.execute('UPDATE dataset_registry SET payload=? WHERE id=?', (json.dumps(info), cube_id))
    if hasattr(app.state, 'dataset_registry') and hasattr(app.state.dataset_registry, '_cache'):
        app.state.dataset_registry._cache.clear()
    if hasattr(app.state, 'annotation_sessions') and hasattr(app.state.annotation_sessions.registry, '_cache'):
        app.state.annotation_sessions.registry._cache.clear()

    # 1. Cancelling a running data_profile_run UI action must NOT leave agent_round stuck in 'running'.
    original_run = service.run
    def cancel_mid_run(*args, **kwargs):
        raise RequestCancelled()
    monkeypatch.setattr(service, 'run', cancel_mid_run)

    with TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token}) as client:
        events = send_action(client, sid, 'data_profile_run', source_kind='workspace_annotations')
        assert any(e.get('code') in ('REQUEST_INTERRUPTED', 'REQUEST_STOPPED') for e in events), events
        with connect_database(worker.database) as db:
            running = db.execute(
                "SELECT COUNT(*) FROM agent_round WHERE session_id=? AND status='running'", (sid,)
            ).fetchone()[0]
        assert running == 0

        # 2. The very next data_profile_run in the same session succeeds cleanly on the BSQ cubes
        #    and matches the original non-BSQ baseline numerically!
        monkeypatch.setattr(service, 'run', original_run)
        ok_events = send_action(client, sid, 'data_profile_run', source_kind='workspace_annotations')
        step_evt = next(e for e in ok_events if e.get('tool') == CARD)
        pid = step_evt['result_summary']['profile_id']
        summary = service.summary(sid, pid)
        assert summary['source_kind'] == 'workspace_annotations'
        assert summary['total_count'] == baseline['total_count'] > 0
        assert summary['valid_count'] == baseline['valid_count']
        assert summary['classes'] == baseline['classes']
        for metric in ('sam_deg', 'cosine', 'euclidean'):
            assert np.allclose(summary['distances'][metric]['between'], baseline['distances'][metric]['between'])
        assert summary['top_bands'] == baseline['top_bands']
        assert len(summary['annotation_previews']) == 2
        assert 'data-annotation-previews="1"' in service.export_report(sid, pid).decode('utf-8')


def test_observation_sample_inplace_reservoir_and_scaled_int_exact():
    from spectrumagent.experiments.data_profile import CAP, ObservationSample

    rng = np.random.default_rng(123)
    total = CAP + 6000
    raw = rng.integers(1, 25000, size=(total, 12), dtype=np.uint16)
    raw[3] = 0
    raw[17] = 512
    labels = np.array(['A', 'B'], dtype='<U1')[rng.integers(0, 2, size=total)]
    # Compare scaled uint16 path vs pre-scaled float64 path across multiple chunks crossing CAP.
    int_sample = ObservationSample()
    flt_sample = ObservationSample()
    for pos in range(0, total, 4096):
        int_sample.add(raw[pos:pos + 4096], labels[pos:pos + 4096], scale=10000.0)
        flt_sample.add(np.divide(raw[pos:pos + 4096], 10000.0, dtype=np.float64), labels[pos:pos + 4096])
    assert (int_sample.n, int_sample.nan, int_sample.inf, int_sample.flat, int_sample.zero, int_sample.small_norm) == (
        flt_sample.n, flt_sample.nan, flt_sample.inf, flt_sample.flat, flt_sample.zero, flt_sample.small_norm
    )
    assert int_sample.zero == 1 and int_sample.flat == 2 and int_sample.small_norm == 1
    for key in ('A', 'B'):
        ir, isc = int_sample.rows[key]
        fr, fsc = flt_sample.rows[key]
        io, fo = np.argsort(isc), np.argsort(fsc)
        assert np.array_equal(isc[io], fsc[fo])
        assert np.array_equal(ir[io], fr[fo])

    # Float edge cases: NaN, +Inf, -Inf, mixed NaN+Inf, flat, zero, small-norm, None label.
    edge = np.array([
        [1.0, 2.0, 3.0],
        [np.nan, 1.0, 2.0],
        [np.inf, 1.0, 2.0],
        [np.nan, -np.inf, 0.0],
        [4.0, 4.0, 4.0],
        [0.0, 0.0, 0.0],
        [1e-15, 0.0, 0.0],
    ], dtype=np.float64)
    edge_sample = ObservationSample()
    edge_sample.add(edge, ['A', 'A', 'A', None, 'A', 'B', 'B'])
    assert (edge_sample.n, edge_sample.nan, edge_sample.inf, edge_sample.flat, edge_sample.zero, edge_sample.small_norm) == (7, 2, 2, 2, 1, 2)
    assert dict(edge_sample.counts) == {'A': 4, None: 1, 'B': 2}
    assert dict(edge_sample.valid) == {'A': 2, 'B': 2}


def test_large_catalog_replans_as_one_profile(csv_env, tmp_path):
    app, _, _ = csv_env
    owner, _, _ = imported(app, tmp_path, count=18, prepare_training=False)
    many = tool('datasets.describe', {'dataset_id': 'D1'})
    for i in range(2, 11):
        many.tool_calls.extend(tool('datasets.describe', {'dataset_id': f'D{i}'}).tool_calls)
    model = ScriptedModel(tool('datasets.list', {}), many,
                          tool(TOOL, {'source_kind': 'workspace_annotations'}),
                          ChatResult(content='体检完成。', finish_reason='stop'))
    events = send(app, owner, model, content='查看数据差异')
    assert receipt(events, 'datasets.list')['count'] == 18
    assert not any(e == 'step' and d['tool'] == 'datasets.describe' for e, d in events)
    assert receipt(events)['source_kind'] == 'workspace_annotations'
    assert TOOL in {t['function']['name'] for t in model.requests[2][1]}
    assert events[-1][0] == 'done'


def test_catalog_interrupted_after_workspace_summary(csv_env):
    app, _, caller = csv_env
    app.state.agent_sessions.activate(caller.session_id)
    mixed = tool('workspace.current', {})
    mixed.tool_calls.extend(tool('datasets.list', {}).tool_calls)

    def interrupted(_):
        raise TimeoutError()

    events = send(app, caller.session_id, ScriptedModel(mixed, interrupted), content='检查已有数据')
    assert events[-1][0] == 'done', events[-1]
    answer = events[-1][1]
    assert answer['reply_status'] == 'replied'
    assert '当前项目' in answer['content'] and '未执行' in answer['content']


def test_dialogue_parameter_error_can_continue_with_actual_profile(csv_env, tmp_path):
    app, _, _ = csv_env
    owner, _, _ = imported(app, tmp_path, count=2, prepare_training=False)
    app.state.agent_sessions.activate(owner)
    mixed = tool('experiments.draft_get', {'query': {'topic': 'extraction'}})
    mixed.tool_calls.extend(tool('experiments.draft_get', {'query': {'topic': 'invalid'}}).tool_calls)
    model = ScriptedModel(mixed, tool(TOOL, {'source_kind': 'workspace_annotations', 'cap_per_class': 4000}))
    events = send(app, owner, model, content='查看取谱参数并按工作台标注每类最多取四千条做体检')
    assert any(k == 'step' and v['status'] == 'rejected' for k, v in events)
    assert data_service(app).summary(owner, receipt(events)['profile_id'])['cap_per_class'] == 4000
    assert events[-1][0] == 'done'


def test_profile_after_workspace_summary(csv_env, tmp_path):
    app, _, _ = csv_env
    owner, _, _ = imported(app, tmp_path, count=2, prepare_training=False)
    app.state.agent_sessions.activate(owner)
    model = ScriptedModel(tool('experiments.session_summary', {}), tool('workspace.current', {}),
                          tool(TOOL, {'source_kind': 'workspace_annotations', 'cap_per_class': 100000}),
                          ChatResult(content='已核对分布差异。', finish_reason='stop'))
    events = send(app, owner, model, content='核实已保存标注并分析类间差异')
    assert receipt(events)['source_kind'] == 'workspace_annotations'
    assert events[-1][0] == 'done', events[-1]
    assert len(model.requests) == 4 and events[-1][1]['task_result'] == 'observed'
    assert events[-1][1]['content'] == '已核对分布差异。'
    assert '当前会话没有待办' not in events[-1][1]['content']
    assert data_service(app).summary(owner, receipt(events)['profile_id'])['cap_per_class'] == 100000


def test_repeated_oversize_descriptions_stop_without_execution(csv_env):
    app, _, caller = csv_env
    many = tool('datasets.describe', {'dataset_id': 'D1'})
    for i in range(2, 11):
        many.tool_calls.extend(tool('datasets.describe', {'dataset_id': f'D{i}'}).tool_calls)
    model = ScriptedModel(many, many)
    events = send(app, caller.session_id, model, content='核对各图尺寸')
    assert len(model.requests) == 2
    assert not any(e == 'step' for e, _ in events)
    assert '本批未执行' in events[-1][1]['content']


def test_profile_ranking_does_not_capture_annotation_trials():
    from spectrumagent.agent.band_trials import restricted
    assert not restricted('查看差异波段')
    assert not restricted('关键波段排名')
    assert restricted('试算差异波段')
    assert restricted('关键波段阈值')
    assert restricted('查看第 10 个波段')


def test_conversation_profile_cap_per_class(csv_env, tmp_path):
    from spectrumagent.agent.tools.experiments import ProfileSamplingQuery
    from pydantic import ValidationError
    for value in [0, -1, True, 1.5, 100001]:
        with pytest.raises(ValidationError):
            ProfileSamplingQuery(cap_per_class=value)
    app, _, caller = csv_env
    owner = caller.session_id
    table, _ = publish_profile(csv_env, tmp_path, *spectra())
    for cap in (2, 100000, None):
        args = {'source_kind': 'project_csv', 'table_id': table}
        if cap == 100000:
            publish(csv_env, tmp_path, seed=17)
            args = {}
        if cap:
            args['cap_per_class'] = cap
        model = ScriptedModel(tool(TOOL, args), ChatResult(content='体检完成', finish_reason='stop'))
        events = send(app, owner, model, content='每类改成10万条' if cap == 100000 else '查看类别差异')
        assert TOOL in {t['function']['name'] for t in model.requests[0][1]}
        result = data_service(app).summary(owner, receipt(events)['profile_id'])
        assert result['source_table_id'] == table
        assert result['cap_per_class'] == (cap or 20000)
        assert result['total_count'] == result['valid_count'] == 12
        assert [r['selected_count'] for r in result['classes']] == [min(cap or 20000, 4)] * 3
        assert result['sampled'] == (cap == 2)


def test_large_profile_caps_are_per_run():
    x = np.arange(100010 * 2, dtype=float).reshape(-1, 2)
    for cap in [100000, 20000, 1]:
        reservoir = profile.ObservationSample(cap)
        for chunk in np.array_split(x, 7):
            reservoir.add(chunk, ['A'] * len(chunk))
        assert reservoir.valid['A'] == len(x)
        assert len(reservoir.rows['A'][0]) == cap
        assert len(np.unique(reservoir.rows['A'][0][:, 0])) == cap
