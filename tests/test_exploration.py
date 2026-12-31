"""Offline tests. The gateway is a real OpenAICompatibleClient with a mock transport."""
import csv
import json
from pathlib import Path
import sys
from threading import Timer
import time

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from spectrumagent import projects
from spectrumagent.agent import llm
from spectrumagent.agent.execution import RequestControl, RequestCancelled
from spectrumagent.exploration import privacy, sandbox, snapshot
from spectrumagent.exploration.schemas import Start
from spectrumagent.exploration.runner import Explorer
from spectrumagent.exploration.store import Store
from spectrumagent.data import DataError
from spectrumagent.experiments.csv_training import prepare_from_csv, split_csv
from test_csv_unified_workflow import publish
from test_csv_primary_store import application, csv_env, workspace
from test_data_profile import spectra, publish_profile
from test_single_loop_agent import seeded


def test_training_only(csv_env, tmp_path, monkeypatch):
    app, _, _ = csv_env
    session, dialogue, config, _ = seeded(app, tmp_path)
    before = dialogue._read(session)
    load = np.load
    holdout = Path(config['test']['paths'][0])

    def checked(path, *args, **kwargs):
        assert not isinstance(path, (str, Path)) or Path(path) != holdout
        return load(path, *args, **kwargs)
    monkeypatch.setattr(np, 'load', checked)
    path = app.state.csv_intake.store.root() / 'dev.csv'
    profile = snapshot.build(dialogue, Start(session_id=session), path, 'run', lambda:None)
    with path.open() as stream:
        rows = list(csv.DictReader(stream))
    with load(config['train']['paths'][0]) as train:
        expected = train[config['train']['spectra_key']]
    assert len(rows) == profile['n_samples'] == len(expected)
    np.testing.assert_allclose(np.array([list(row.values())[4:] for row in rows], float), expected)
    baseline = profile['baseline']
    assert baseline['model']['kind'] == 'plsda'
    assert config['model'].items() <= baseline['model'].items()
    assert [op['op'] for op in baseline['preprocessing']] == [op['op'] for op in config['preprocessing']]
    assert baseline['axis'] == {'kind':'archive', 'role':'train'}
    assert set(baseline) == {'model', 'preprocessing', 'extraction', 'axis'}
    assert tmp_path.name not in json.dumps(profile)
    assert dialogue._read(session) == before


def test_reserved_csv_never_enters_snapshot(csv_env, tmp_path):
    app, worker, caller = csv_env
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='sample')
    X = worker.store.read(table).X
    prepare_from_csv(base, worker.paths, caller.session_id, table)
    split_csv(base, worker.paths, caller.session_id, test_numbers=[2,4])
    path = worker.store.root() / 'dev.csv'
    with pytest.raises((DataError, snapshot.SourceError)):
        snapshot.build(base, Start(table_id=table), path, 'test', lambda:None)
    assert not path.exists() and not path.with_suffix('.npz').exists()
    profile = snapshot.build(base, Start(session_id=caller.session_id, cv_folds=5), path, 'test', lambda:None)
    assert profile['n_splits'] == 4 and '请求 5 折' in profile['fold_warning']
    data = np.loadtxt(path, delimiter=',', skiprows=1)
    np.testing.assert_allclose(data[:,4:], np.delete(X, np.r_[8:16,24:32], axis=0))
    with np.load(path.with_suffix('.npz')) as archive:
        np.testing.assert_array_equal(archive['X'], np.delete(X, np.r_[8:16,24:32], axis=0).astype(np.float32))
        np.testing.assert_array_equal(archive['fold_id'], data[:,3])
    # Immutable reservations survive explicit cancellation.
    assert base.cancel(caller.session_id)
    with pytest.raises(snapshot.SourceError, match='受保护'):
        snapshot.table_data(base, table)
    assert len(set(data[:,2])) == 4
    for group in set(data[:,2]):
        assert len(set(data[data[:,2] == group,3])) == 1


def test_workspace_region_holdout(csv_env, tmp_path):
    from test_workspace_training import imported
    from spectrumagent.experiments.workspace_training import split
    from spectrumagent.experiments.inputs import load_input

    app, worker, _ = csv_env
    sid, dialogue, _ = imported(app, tmp_path, count=2)
    from spectrumagent.agent.experiment_context import draft_metadata
    from spectrumagent.agent.model_facts import fact
    compact = draft_metadata(dialogue, sid, compact=True, workspace=False)
    mapping = compact['image_split']['classes_by_number']
    assert set(mapping) == {'1', '2'} and len({names[0] for names in mapping.values()}) == 2
    assert all(name.startswith('类别') for names in mapping.values() for name in names)
    outbound = fact('experiment.facts', {'experiment_draft':compact})
    assert outbound['experiment_draft']['image_split']['classes_by_number'] == mapping
    assert 'classes_by_number' not in draft_metadata(dialogue, sid, compact=True, workspace=True)['image_split']
    split(dialogue, sid, region_test_fraction=.5)
    config = dialogue._config(dialogue._read(sid))
    path = worker.store.root() / 'dev.csv'
    profile = snapshot.build(dialogue, Start(session_id=sid), path, 'test', lambda:None)
    data = np.loadtxt(path, delimiter=',', skiprows=1)
    expected = load_input(config.train, config.wavelengths_nm, config.classes)
    held = load_input(config.test, config.wavelengths_nm, config.classes)
    np.testing.assert_allclose(data[:,4:], expected.X)
    assert not set(map(tuple, data[:,4:])).intersection(map(tuple, held.X))
    assert profile['fold_warning'] and profile['n_groups']==2


def test_regression_table(csv_env, tmp_path):
    app, worker, _ = csv_env
    table = publish(csv_env, tmp_path, kind='regression', group='source')
    path = worker.store.root() / 'dev.csv'
    profile = snapshot.build(app.state.agent_tools.experiment_dialogue, Start(table_id=table), path, 'test', lambda:None)
    assert profile['task_type']=='regression' and profile['distribution']['max']==47
    assert profile['n_groups']==6 and profile['n_splits']==3
    from spectrumagent.exploration.runner import PROMPT, TOOLS, encode
    caps = profile['builtin_capabilities']
    assert set(caps['models']) == {'plsr', 'svr', 'rfr'}
    assert caps['models']['svr']['kernel'] == ['linear', 'rbf']
    assert {'savgol', 'snv', 'band_select'} <= set(caps['preprocessing'])
    assert caps['preprocessing']['band_select']['method'] == ['vip', 'spa', 'explicit']
    assert not llm._egress_blocked(profile)
    wire = lambda item: dict(tools=TOOLS, messages=[
        dict(role='system', content=PROMPT),
        dict(role='user', content=encode(dict(profile=item, goal='', budget=30))),
    ])
    assert not privacy.unsafe_request(wire(profile), 'mock-key')
    cls_caps = snapshot.builtin_capabilities('classification')
    assert cls_caps['models']['lda'] == {'solver': 'lsqr', 'shrinkage': 'auto'}
    assert cls_caps['models']['svm']['kernel'] == ['linear', 'rbf']
    assert 'C' in cls_caps['models']['svm'] and 'gamma' in cls_caps['models']['svm']
    assert 'n_components' in cls_caps['preprocessing']['pca']
    assert not llm._egress_blocked(cls_caps)
    assert not privacy.unsafe_request(wire(dict(profile, task_type='classification', builtin_capabilities=cls_caps)), 'mock-key')
    data = np.loadtxt(path, delimiter=',', skiprows=1)
    np.testing.assert_array_equal(data[:,1], np.arange(48))


def test_fixed_folds():
    y = np.repeat([0,1], 12)
    groups = np.repeat(np.arange(12), 2)
    pairs, k, warning = snapshot.folds(y, groups, True)
    assert k == 3 and not warning
    for train, test in pairs:
        assert not set(groups[train]) & set(groups[test])
    assert snapshot.folds(y, y, True)[2]
    pairs, k, warning = snapshot.folds(y, groups, True, 5)
    assert k == len(pairs) == 5 and not warning
    assert all(not set(groups[t]) & set(groups[v]) and set(y[v]) == {0,1} for t,v in pairs)
    pairs, k, warning = snapshot.folds(y, groups//2, True, 5)
    assert len(pairs) == k == 3 and '请求 5 折' in warning and '3 个分组' in warning
    _, k, warning = snapshot.folds(y, groups//4, False, 5)
    assert k == 3 and '请求 5 折' in warning
    _, k, warning = snapshot.folds(y[::4], y[::4], True, 5)
    assert k == 3 and '逐行分层' in warning and '请求 5 折' in warning
    for bad in (1, 11, True, '3'):
        with pytest.raises(ValueError):
            Start(session_id='00000000-0000-0000-0000-000000000001', cv_folds=bad)
    assert snapshot.folds(y, groups, False)[1] == 3
    assert '123.45' not in sandbox.redact('row_id,target,group_id,fold_id,1000,1001\n0,1,1,0,123.45,99')
    assert '123.45' not in sandbox.redact('123.45 ' * 30)


windows = pytest.mark.skipif(sys.platform!='win32', reason='Windows AppContainer')


@windows
def test_process_boundaries(tmp_path, monkeypatch):
    control = RequestControl('test')
    monkeypatch.setenv('EXPLORATION_SECRET', 'credential')
    secret = tmp_path / 'private.txt'
    secret.write_text('private')
    result = sandbox.run(None, f"""
import os
print(os.getenv('EXPLORATION_SECRET'), os.access({str(secret)!r}, os.R_OK))
print(os.getcwd())
raise ValueError('bad')
""", control)
    assert result['exit_code'] != 0
    assert 'None False' in result['stdout']
    assert '<sandbox>' in result['stderr'] and ':\\' not in result['stderr']+result['stdout']
    result = sandbox.run(None, "import subprocess,sys;subprocess.run([sys.executable,'-V'])", control)
    assert result['exit_code'] != 0
    result = sandbox.run(None, "print('x'*9000)", control)
    assert 0 < len(result['stdout'] + result['stderr']) <= 6000
    assert sandbox.run(None, 'while True: pass', control, .3)['exit_code'] == -1
    timer = Timer(.4, control.cancel)
    timer.start()
    with pytest.raises(RequestCancelled):
        sandbox.run(None, 'while True: pass', control, 8)
    timer.join()


@windows
@pytest.mark.parametrize('draft',[True, False])
def test_loop(csv_env, tmp_path, monkeypatch, draft):
    app, worker, caller = csv_env
    if draft:
        table = publish(csv_env, tmp_path, group='sample')
        withheld = str(worker.store.read(table).X[8,0])
        dialogue = app.state.agent_tools.experiment_dialogue
        prepare_from_csv(dialogue, worker.paths, caller.session_id, table)
        split_csv(dialogue, worker.paths, caller.session_id, test_numbers=[2,4])
        source, total, shape = dict(session_id=caller.session_id), 32, '(32, 98)'
    else:
        table, _ = publish_profile(csv_env, tmp_path, *spectra())
        source, total, shape = dict(table_id=table), 12, '(12, 4)'
        withheld = str(spectra()[0][0,0]) + ','

    key = 'mock-only-private-credential'
    monkeypatch.setattr(llm._credentials, 'key', key)
    monkeypatch.setattr(llm, 'read_settings', lambda _:llm.LLMSettings(base_url='https://mock.invalid', model='mock'))
    report = dict(summary='探索结果', highlights=['发现'], verified=True, html_path='work/report.html')
    requests = []

    def respond(request):
        body = request.content.decode()
        decoded = json.loads(body)
        text = str(decoded)
        assert 'local_label_map' not in body and 'PET' not in body
        assert key not in body and 'private.txt' not in body
        assert not any(part in text for part in ('spectrum-step-', 'spectrum-python-', tmp_path.name, withheld, table))
        assert all(drive not in text for drive in ('C:\\','E:\\'))
        requests.append(body)
        i = len(requests)
        args = dict(purpose='比较原谱/SNV/SG1', code="""
import numpy as np
X = np.load(DEV_NPZ)['X']
mean, std = X.mean(), X.std()
scaled = (X - mean)/std
print(scaled.shape)
import json, os
assert os.path.samefile(os.environ['TEMP'], WORK_DIR)
for name in [DEV_NPZ, DEV_CSV, 'step.py']:
    try:
        open(name,'ab')
        raise AssertionError('snapshot writable')
    except PermissionError:
        pass
# 原谱/SNV/SG1
style = '/* 对比 */'
prefix = 'data:image/png;base64,'
with open(os.path.join(WORK_DIR,'results.json'),'w') as out:
    json.dump(dict(rows=len(X)),out)
print(X.shape[0]//2, [[10, 1], [2, 12]])
print("PermissionError: 'cache.npy'")
for i in range(15):
    print('CV summary', *[0.1234]*12)
""") if i==1 else (
            dict(purpose='复核',code="""
import os
import numpy as np
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC
data = np.loadtxt('dev.csv', delimiter=',', skiprows=1)
scores = []
for fold in np.unique(data[:,3]):
    valid = data[:,3] == fold
    model = make_pipeline(StandardScaler(), SVC(kernel='linear'))
    model.fit(data[~valid,4:], data[~valid,1])
    scores.append(model.score(data[valid,4:], data[valid,1]))
import json
with open('work/results.json') as saved:
    n = json.load(saved)['rows']
assert len(data) == n
with open(REPORT_HTML,'w',encoding='utf8') as out:
    out.write(f'<html><body><h1>CV {np.mean(scores):.4f}</h1><p>共 {n} 条</p><svg viewBox="0 0 10 10"><rect height="5" width="8"/></svg></body></html>')
print('CV', np.mean(scores), os.getcwd())
""") if i==2 else report)
        call = dict(id='call'+str(i), type='function', function=dict(
            name='finish' if i==3 else 'run_python', arguments=json.dumps(args)))
        return httpx.Response(200,json=dict(choices=[dict(message=dict(content=None, tool_calls=[call]),
                              finish_reason='tool_calls')],usage=dict(total_tokens=12)))
    app.state.explorer.client = lambda db, **kw:llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond), **kw)
    url = '/api/exploration'
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        assert client.get(url,params={'table_id':table}).json()['n_samples']==(48 if draft else 12)
        if draft:
            preview = client.get(url,params=source).json()
            assert preview['n_samples']==32 and preview['n_groups']==4
        assert client.post(url+'/start',json=dict(table_id=table,user_note=key)).status_code==400
        response = client.post(url+'/start',json=dict(**source,max_steps=5,user_note='关注 PET' if draft else ''))
        assert response.status_code==200, response.text
        identifier = response.json()['run_id']
        deadline = time.monotonic()+100
        while time.monotonic()<deadline:
            record = client.get(url+'/'+identifier).json()
            if record.get('status') not in ('queued','running'):
                break
            time.sleep(.25)
        assert record.get('status')=='succeeded', record
        assert len(requests)==3 and len(record['steps'])==2 and shape in record['steps'][0]['stdout']
        assert 'CV' in record['steps'][1]['stdout'], record['steps'][1]['stderr']
        assert 'CV' in requests[-1]
        assert record['local_label_map'] and 'local_label_map' not in record['profile']
        if draft:
            assert set(record['local_label_map'].values())=={'PE','PET'}
        assert record['finish_summary']['verified'] and record['has_html']
        assert record['finish_summary']['highlights']==['发现']
        assert 'work/results.json' in requests[-1] and '类别对照' not in requests[-1]
        assert 'out.write' in requests[-1]
        history = json.loads(requests[-1])['messages']
        replay = json.loads(history[2]['tool_calls'][0]['function']['arguments'])
        assert '(X - mean)/std' in replay['code'] and '//2' in replay['code']
        assert 'os.path.join' in replay['code'] and 'data:image/png;base64,' in replay['code']
        from spectrumagent.operator_catalog import EXPERIMENT_KERNELS
        caps = json.loads(history[1]['content'])['profile']['builtin_capabilities']
        assert set(caps) == {'models', 'preprocessing'}
        assert set(caps['models']) == {'plsda', 'lda', 'svm', 'rf', 'cnn1d'}
        assert list(caps['preprocessing']) == [op.op for op in EXPERIMENT_KERNELS]
        assert caps['models']['lda'] == {'solver': 'lsqr', 'shrinkage': 'auto'}
        assert caps['models']['svm']['kernel'] == ['linear', 'rbf']
        assert ('baseline' in record['profile']) == draft
        if draft:
            assert json.loads(history[1]['content'])['profile']['baseline']['model']['kind']
        output = json.loads(history[3]['content'])['stdout']
        assert output.count('CV summary') == 15 and output.count('0.1234') == 180
        assert '[[10, 1], [2, 12]]' in output and 'PermissionError' in output
        endpoint = url+'/'+identifier+'/report-location'
        location = client.get(endpoint).json()
        assert set(location)=={'exploration_root','run_id','report_sha256'}
        path = Path(location['exploration_root']) / identifier / 'report.html'
        from hashlib import sha256
        assert sha256(path.read_bytes()).hexdigest()==location['report_sha256']==record['report_sha256']
        html = path.read_text(encoding='utf-8')
        assert '类别对照' in html and f'共 {total} 条' in html and '<svg viewBox=' in html
        assert '不代表独立测试集结果' in html
        assert client.get(url).json()[0]['run_id']==identifier
        assert Store(worker.store).read(identifier,None)==record
        path = Store(worker.store).directory(identifier) / 'sandbox' / 'dev.csv'
        assert len(path.read_text().splitlines()) == total+1
        (tmp_path/'other').mkdir()
        other = projects.Projects(worker.database).create('other',output_root=str(tmp_path/'other'))['id']
        with projects.bind(other), pytest.raises(DataError):
            Store(worker.store).read(identifier, None)
        restarted = Explorer(app.state.agent_tools.experiment_dialogue, worker.store)
        with projects.bind(other), pytest.raises(DataError):
            Store(worker.store).report_location(identifier,None)
        assert Store(restarted.csv).read(identifier, restarted.active)['finish_summary']==record['finish_summary']
        path = Store(worker.store).directory(identifier) / 'report.html'
        path.write_bytes(b'tampered')
        assert client.get(endpoint).status_code>=400
        assert client.post(url+'/'+identifier+'/cancel').json()['status']=='succeeded'
        assert client.post(url+'/start',json=dict(**source,user_note=str(tmp_path))).status_code==400


@windows
def test_cancel_via_api(csv_env, tmp_path, monkeypatch):
    app, _, _ = csv_env
    table, _ = publish_profile(csv_env, tmp_path, *spectra())
    monkeypatch.setattr(llm, 'read_settings', lambda _:llm.LLMSettings(base_url='https://mock.invalid', model='mock'))

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def chat_cancellable(self, messages, tools, control, **kwargs):
            call = llm.ToolCall(id='slow', name='run_python', arguments_json=json.dumps(
                dict(purpose='测试停止', code='import time; time.sleep(55)')))
            return llm.ChatResult(content=None, tool_calls=[call], finish_reason='tool_calls')

    app.state.explorer.client = Model
    url = '/api/exploration'
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        task = client.post(url+'/start', json=dict(table_id=table)).json()
        detail = url+'/'+task['run_id']
        deadline = time.monotonic()+50
        while time.monotonic()<deadline:
            record = client.get(detail).json()
            if record['steps'] or record['status'] not in ('queued','running'):
                break
            time.sleep(.15)
        assert record['status']=='running' and record['steps'], record
        assert client.post(url+'/start', json=dict(table_id=table)).json()['error']=='EXPLORATION_BUSY'
        time.sleep(.5)
        assert client.post(detail+'/cancel').status_code==200
        deadline = time.monotonic()+6
        while time.monotonic()<deadline:
            state = client.get(detail).json()
            if state['status']=='cancelled':
                break
            time.sleep(.1)
        assert state['status']=='cancelled' and state['finish_summary'] is None and not state['has_html']
        assert state['steps'][0]['stderr']=='已停止执行。'


def test_empty_script_does_not_run_or_become_replay_example(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from spectrumagent.exploration.runner import explore, replay_arguments, Script

    assert 'code' not in json.loads(replay_arguments(Script(code="print('/home/private')", purpose='核对')))
    state = dict(profile={}, user_note='', max_steps=6, steps=[], has_html=False)
    class Client:
        def chat_cancellable(self, messages, tools, control, **kwargs):
            step = state['step_index']
            if step > 1:
                assert any('真实可执行' in msg['content'] for msg in messages[-2:])
                assert not any(m['role']=='assistant' for m in messages)
            assert step <= 3
            args = dict(purpose='尝试', code=['# nothing', '   ', '"placeholder"\npass\n...'][step-1])
            call = llm.ToolCall(id='empty', name='run_python', arguments_json=json.dumps(args))
            return llm.ChatResult(content=None, tool_calls=[call], finish_reason='tool_calls')

    monkeypatch.setattr(sandbox, 'run', lambda *_: pytest.fail('empty script reached sandbox'))
    explore(state, SimpleNamespace(save=lambda _: None), tmp_path, Client(), RequestControl('test'), time.monotonic()+90)
    assert not state['steps'] and state['step_index'] == 3
    assert '空脚本' in state['error'] and not state['finish_summary']['verified']


def test_output_privacy(monkeypatch):
    monkeypatch.setattr(llm._credentials, 'key', 'mock-only-private-credential')
    matrix = '[[10, 1], [2, 12]]'
    lines = ['good', r'File "E:\host\step.py"', r'C:\private\file.txt', '/home/me/secret',
             'PermissionError: dev.npz', 'dev.csv', 'step.py', 'raw_scene.hdr', 'raw_scene.bsq',
             'mock-only-private-credential', 'api_key=abcdef', '0.321 ' * 42,
             '[0.12, ' + '0.654, ' * 20 + '\n' + '0.654, ' * 21 + '0.12]', matrix,
             '(X - mean)/std //2', 'end']
    output = sandbox.redact('\n'.join(lines))
    for item in ('good', '<env>', '<script>', '<dev_data>', 'PermissionError', matrix, '(X - mean)/std //2', 'end'):
        assert item in output
    for item in ('host', 'private', '/home', 'raw_scene', 'credential', 'abcdef', '0.321', '0.654', 'dev.csv', 'dev.npz'):
        assert item not in output
    assert sandbox.redact('"row_id","target","group_id","fold_id"\n0,1,2,0,1.232\nCV 0.8').splitlines()==[privacy.OMITTED, 'CV 0.8']
    assert 'tail' not in sandbox.redact('line\n'*201 + 'tail')
    assert not privacy.safe_code('print("api_" "key=private")')
    assert privacy.safe_code('Z = (X - mean) /std\ny = n //k')
    assert privacy.safe_code(r'print("groups:\n", (X - mean)/std, m//2, [[1,2],[3,4]])')
    for code in ('print(f"/home/{name}")', r"open('C:\private\file')", 'print("/home/test")', "print('scene.hdr')",
                 'print("api_key=abcdef")', 'print([' + '1.0001,'*41 + '2])'):
        assert not privacy.safe_code(code)


def test_gateway_rechecks_terminal_fields_and_script():
    from spectrumagent.exploration.runner import TOOLS, encode

    def payload(code, output):
        fn = dict(name='run_python', arguments=encode(dict(purpose='分析', code=code)))
        return dict(tools=TOOLS, messages=[
            dict(role='assistant', tool_calls=[dict(id='step1', type='function', function=fn)]),
            dict(role='tool', tool_call_id='step1', content=encode(dict(stdout=output, stderr='')))])

    code = 'print((X-mean)/std, n//2, [[1,2],[2,3]])'
    key = 'private-credential-for-tests'
    safe = payload(code, 'summary [[1,2],[2,3]]')
    assert llm._egress_blocked(safe) and not privacy.unsafe_request(safe, key)
    for item in ('work/common.py', './work/common.py', '原谱/SNV/SG1', 'data:image/png;base64,', '/* 标题 */'):
        assert not privacy.unsafe_request(payload(f'# {item}\nprint({item!r})', item), key)
    for forbidden in ('data:image/png;base64,iVBORw0KGgo=', '/* /home/user/file */', 'work/scene.hdr.json',
                      key, 'password=private', r'E:\host\secret', 'C:/private', '/home/user/file', 'image.hdr',
                      'row_id,target,group_id,fold_id', ' '.join(['0.10002']*42)):
        assert privacy.unsafe_request(payload(code, forbidden), key)
        assert privacy.unsafe_request(payload(f'print({forbidden!r})', 'summary'), key)


@windows
def test_large_snapshot_staged_once(csv_env, monkeypatch):
    from spectrumagent.exploration import windows
    from zipfile import ZipFile, ZIP_STORED
    import os

    _, worker, _ = csv_env
    path = worker.store.root() / 'dev.npz'
    X = np.arange(6000*128).reshape(6000,128)
    monkeypatch.setattr(snapshot, 'table_data', lambda *_: (
        X, np.arange(6000)%2, np.arange(128)+900, 'classification', np.arange(6000)//2, {0:'甲',1:'乙'}))
    source = Start(table_id='12345678-1234-1234-1234-123456789012')
    labels = {}
    profile = snapshot.build(None, source, path, 'run', lambda:None, labels)
    assert labels == {'1':'甲','2':'乙'} and 'local_label_map' not in profile
    assert not path.with_suffix('.csv').exists()
    with ZipFile(path) as archive:
        assert all(entry.compress_type==ZIP_STORED for entry in archive.infolist())
    with np.load(path) as data:
        assert set(data.files)=={'X','y','fold_id','group_id','wavelengths_nm','row_id'}
        assert data['X'].dtype==np.float32
        np.testing.assert_array_equal(X, data['X'])
    control = RequestControl('test')
    windows.runtime()
    copies = []
    copy = windows.shutil.copyfile

    def track(src, dest, **kw):
        copies.append(src)
        return copy(src,dest,**kw)
    monkeypatch.setattr(windows.shutil, 'copyfile', track)
    with sandbox.prepare(path, control) as work:
        for _ in range(2):
            log = sandbox.run(work, """import numpy as np, os
print(np.load(DEV_NPZ)['X'].shape, os.environ['MKL_NUM_THREADS'])
try:
    open(DEV_NPZ, 'wb')
except PermissionError:
    print('readonly')
""", control)
            assert log['exit_code']==0 and 'readonly' in log['stdout']
            assert f'(6000, 128) {min(4,os.cpu_count() or 2)}' in log['stdout']
    assert copies == [path]


def test_active_and_discarded_holds(csv_env, tmp_path):
    from backend.database import connect_database
    app, worker, caller = csv_env
    dialogue = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='sample')
    prepare_from_csv(dialogue, worker.paths, caller.session_id, table)
    with connect_database(dialogue.database) as db:
        db.execute("""UPDATE experiment_dialogue SET document_json=json_set(document_json,
            '$.test',json('{}'),'$.test_usage','independent_test',
            '$.csv_selection.test_table_id',?) WHERE session_id=?""", (table, caller.session_id))
    with pytest.raises(snapshot.SourceError, match='修订'):
        snapshot.table_data(dialogue, table)
    assert dialogue.cancel(caller.session_id)
    assert len(snapshot.table_data(dialogue, table)[0]) == 48
    with connect_database(dialogue.database) as db:
        db.execute('UPDATE experiment_dialogue SET active=1 WHERE session_id=?', (caller.session_id,))
        db.execute('INSERT INTO agent_session_archive(session_id,archived_at) VALUES(?,CURRENT_TIMESTAMP)', (caller.session_id,))
    assert len(snapshot.table_data(dialogue, table)[0]) == 48


@pytest.mark.parametrize("blind", [False, True])
def test_report_grace_after_last_experiment(csv_env, tmp_path, monkeypatch, blind):
    from spectrumagent.exploration.runner import explore
    from uuid import uuid4
    _, worker, _ = csv_env
    store = Store(worker.store)
    state = dict(run_id=str(uuid4()), profile={}, user_note='', max_steps=6, has_html=False,
                 evaluate_holdout=blind, steps=[], status='running')
    store.directory(state['run_id']).mkdir(parents=True)
    work = tmp_path/'work'
    work.mkdir()
    calls = []

    def run(path, code, control, timeout):
        if code == 'review()':
            (work/'results.json').write_text('[]')
        elif code == 'write_html()':
            assert (work/'results.json').exists()
            (work/'report.html').write_text('<p>CV</p>')
        elif code == 'freeze()':
            (work/'evaluate.py').write_text('def evaluate_candidates(*args): return []')
        return dict(exit_code=0, stdout='', stderr='', duration_ms=15)
    monkeypatch.setattr(sandbox, 'run', run)

    class Client:
        def chat_cancellable(self, messages, tools, control, **kwargs):
            step = state['step_index']
            calls.append(step)
            assert not privacy.unsafe_request(dict(messages=messages, tools=tools), 'mock-exploration-key')
            names = [t['function']['name'] for t in tools]
            if step == 3:
                assert '全量复核' in messages[-1]['content']
            if step == 8 + int(blind):
                assert names == ['finish'] and state['phase'] == 'finish'
                name, args = 'finish', dict(summary='完成', verified=True, highlights=[])
            else:
                assert 'run_python' in names
                if step > 6:
                    assert 'work/results.json' in messages[0]['content'] and names == ['run_python']
                    assert '实测结果记录' in messages[-1]['content']
                code = {6:'review()',7:'write_html()',8:'freeze()'}.get(step, 'compare()')
                name, args = 'run_python', dict(code=code, purpose='验证')
            call = llm.ToolCall(id=str(step), name=name, arguments_json=json.dumps(args))
            return llm.ChatResult(content=None, tool_calls=[call], finish_reason='tool_calls')

    assert explore(state, store, tmp_path, Client(), RequestControl('test'), time.monotonic()+90)
    assert calls == list(range(1,9+int(blind)))
    assert state['has_html'] and state['finish_summary']['verified']
    assert state['steps'][5]['code']=='review()' and state['steps'][6]['code']=='write_html()'


def test_no_candidate_report(csv_env, tmp_path):
    from spectrumagent.exploration.runner import explore
    from uuid import uuid4
    _, worker, _ = csv_env
    store = Store(worker.store)
    state = dict(run_id=str(uuid4()), profile=dict(task_type='classification'), user_note='', max_steps=5, has_html=False,
                 steps=[], status='running')
    store.directory(state['run_id']).mkdir(parents=True)

    class Client:
        def chat_cancellable(self, messages, tools, control, **kwargs):
            if state['step_index']==4:
                assert 'REPORT_HTML' in messages[-1]['content']
            if state['step_index']==8:
                assert [t['function']['name'] for t in tools]==['finish']
            args = dict(summary='未取得实测 CV', verified=False, highlights=['预算耗尽'])
            call = llm.ToolCall(id='empty', name='finish', arguments_json=json.dumps(args))
            return llm.ChatResult(content=None, tool_calls=[call], finish_reason='tool_calls')

    explore(state, store, tmp_path, Client(), RequestControl('test'), time.monotonic()+90)
    assert state['step_index']==8 and not state['has_html'] and state['error']
    state['status']='failed'
    store.save(state)
    report = store.read(state['run_id'], None)['finish_summary']
    assert not report['verified'] and report['summary']=='未取得实测 CV'


@windows
def test_stale_runtime_cleanup(tmp_path, monkeypatch):
    import os
    import subprocess
    from spectrumagent.exploration import windows
    monkeypatch.setattr(windows, 'local_root', lambda: tmp_path)
    owner = subprocess.Popen([sys.executable, '-c', 'pass'], creationflags=subprocess.CREATE_NO_WINDOW)
    owner.wait(timeout=10)
    live = tmp_path / f'spectrum-python-v11-{os.getpid()}-12345678'
    stale = tmp_path / f'spectrum-python-v11-{owner.pid}-abcdefgh'
    legacy = tmp_path / 'spectrum-python-abcdefgh'
    unrelated = tmp_path / 'spectrum-python-12345678'
    for path in (live, stale, legacy, unrelated):
        path.mkdir()
    for item in ('Lib', 'DLLs'):
        (legacy / item).mkdir()
    for item in ('python.exe', 'python3.dll'):
        (legacy / item).touch()
    windows.cleanup_abandoned()
    assert live.exists() and legacy.exists() and unrelated.exists() and not stale.exists()
    os.utime(legacy, (1000000000, 1000000000))
    windows.cleanup_abandoned()
    assert not legacy.exists() and live.exists() and unrelated.exists()


def test_work_files_and_report_validation(csv_env, tmp_path):
    from spectrumagent.exploration.schemas import Finish
    from spectrumagent.exploration.report import publish, InvalidReport, LIMIT
    from spectrumagent.exploration.runner import salvage
    from uuid import uuid4

    _, worker, _ = csv_env
    store = Store(worker.store)
    state = dict(run_id=str(uuid4()), has_html=False, local_label_map={'1':'A <b>&'},
                 profile=dict(fold_warning='同图 <风险>'))
    store.directory(state['run_id']).mkdir(parents=True)
    scratch = tmp_path / 'work'
    scratch.mkdir()
    path = scratch / 'report.html'
    assert privacy.safe_code('print(\'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10"/></svg>\')')
    for f in ('work/results.json','./work/common.py','work/report.html','./work/cache.npz','work/model.npy','work/plot.png'):
        assert privacy.safe_code(f"open('{f}', 'w')")
        assert 'work/' in sandbox.redact(f)
    for f in ('work/image.hdr','work/../private.json',r'E:\work\results.json','/home/work/cache.npz'):
        assert not privacy.safe_code(f'open({f!r})')
    with pytest.raises(ValueError):
        Finish(summary='test',highlights=[],verified=False,html_path='../state.json')
    with pytest.raises(InvalidReport):
        publish(store,state,tmp_path,'../state.json')
    for bad in [b'\xff',b'x'*(LIMIT+1),b'<script>alert(1)</script>',b'<img src="https://host/a.png">',
                b'<meta http-equiv="refresh" content="1"><iframe src="file://host">',b'<a href="https://outside">link</a>',b'<style>@import "a"</style>']:
        path.write_bytes(bad)
        with pytest.raises(InvalidReport):
            publish(store,state,tmp_path,'work/report.html')
    path.write_text('<a href="#cv">目录</a><p id="cv">CV</p>', encoding='utf-8')
    salvage(state,store,tmp_path,'预算到期')
    assert state['has_html'] and not state['finish_summary']['verified']
    html = (store.directory(state['run_id']) / 'report.html').read_text(encoding='utf-8')
    assert '<a href="#cv">目录</a>' in html
    assert 'A &lt;b&gt;&amp;' in html and '同图 &lt;风险&gt;' in html and "default-src 'none'" in html


def test_llm_timeout_retry_and_error_detail(csv_env, tmp_path, monkeypatch):
    from spectrumagent.exploration import runner
    from spectrumagent.agent.llm import LLMError
    from types import SimpleNamespace
    from uuid import uuid4

    _, worker, _ = csv_env
    assert runner.LLM_TIMEOUT == 300

    # httpx.ReadTimeout must surface a timeout detail while staying LLM_TRANSPORT.
    monkeypatch.setattr(llm, 'read_settings', lambda _: llm.LLMSettings(base_url='https://mock.invalid', model='mock'))
    def raise_timeout(request):
        raise httpx.ReadTimeout('timed out', request=request)
    client = llm.OpenAICompatibleClient(worker.database, transport=httpx.MockTransport(raise_timeout), default_timeout=runner.LLM_TIMEOUT)
    with pytest.raises(LLMError) as exc:
        client.chat_cancellable([dict(role='user', content='hi')], [], RequestControl('timeout-test'))
    assert exc.value.code == 'LLM_TRANSPORT' and '超时' in exc.value.payload.detail
    assert runner._llm_error_message(exc.value) == '模型请求超时，请重试（LLM_TRANSPORT）'
    assert '连接中断' in runner._llm_error_message(LLMError('LLM_TRANSPORT', 'transport_error'))
    assert '外发安全拦截' in runner._llm_error_message(LLMError('EGRESS_BLOCKED', 'blocked'))
    assert 'HTTP 429' in runner._llm_error_message(LLMError('LLM_HTTP', 'http_error', '模型服务限流，请稍后重试（HTTP 429）'))

    # Transient transport / 429 errors retry and recover without losing the run.
    monkeypatch.setattr(runner, 'LLM_RETRY_DELAYS', (0.01, 0.01))
    store = Store(worker.store)
    state = dict(run_id=str(uuid4()), profile={}, user_note='', max_steps=5, has_html=False, steps=[], status='running')
    store.directory(state['run_id']).mkdir(parents=True)
    (tmp_path / 'work').mkdir()
    (tmp_path / 'work' / 'report.html').write_text('<p>CV</p>', encoding='utf-8')
    attempts = []

    class FlakyClient:
        def chat_cancellable(self, messages, tools, control, **kwargs):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise LLMError('LLM_TRANSPORT', 'transport_error', '模型请求超时，请重试')
            if len(attempts) == 2:
                raise LLMError('LLM_HTTP', 'http_error', '模型服务限流，请稍后重试（HTTP 429）')
            if state['step_index'] == 1:
                call = llm.ToolCall(id='c1', name='run_python', arguments_json=json.dumps(dict(purpose='测试', code='x=1')))
            else:
                call = llm.ToolCall(id='c2', name='finish', arguments_json=json.dumps(dict(summary='完成', verified=True, highlights=[])))
            return llm.ChatResult(content=None, tool_calls=[call], finish_reason='tool_calls')

    monkeypatch.setattr(sandbox, 'run', lambda *_: dict(exit_code=0, stdout='ok', stderr='', duration_ms=10))
    assert runner.explore(state, store, tmp_path, FlakyClient(), RequestControl('retry-ok'), time.monotonic() + 60)
    assert len(attempts) == 4 and state['has_html'] and state['finish_summary']['verified']

    # Non-retryable errors fail immediately without retry.
    non_retry_calls = []
    class BlockedClient:
        def chat_cancellable(self, *args, **kwargs):
            non_retry_calls.append(1)
            raise LLMError('EGRESS_BLOCKED', 'blocked')
    with pytest.raises(LLMError) as blocked_exc:
        runner._chat_with_retry(BlockedClient(), [], [], RequestControl('no-retry'), None, time.monotonic() + 60)
    assert blocked_exc.value.code == 'EGRESS_BLOCKED' and len(non_retry_calls) == 1

    # Cancellation interrupts retry backoff immediately.
    monkeypatch.setattr(runner, 'LLM_RETRY_DELAYS', (5.0,))
    cancel_ctrl = RequestControl('cancel-retry')
    class SlowRetryClient:
        def chat_cancellable(self, *args, **kwargs):
            Timer(0.05, cancel_ctrl.cancel).start()
            raise LLMError('LLM_TRANSPORT', 'transport_error', '模型请求超时，请重试')
    started = time.monotonic()
    with pytest.raises(RequestCancelled):
        runner._chat_with_retry(SlowRetryClient(), [], [], cancel_ctrl, None, time.monotonic() + 60)
    assert time.monotonic() - started < 1.0
