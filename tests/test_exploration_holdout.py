"""Real Windows containers, synthetic data and a recording offline model gateway."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import time

from fastapi.testclient import TestClient
import httpx
import numpy as np
import pytest

from spectrumagent.agent import llm
from spectrumagent.data import DataError
from spectrumagent.experiments.csv_training import prepare_from_csv, split_csv
from spectrumagent.exploration import holdout, report, snapshot
from backend.database import connect_database
from spectrumagent.exploration.schemas import Start
from spectrumagent.sample_set import SnapshotStore
from test_csv_unified_workflow import application, workspace, csv_env, publish


def test_only_explicit_split_draft(csv_env, tmp_path):
    app, worker, caller = csv_env
    table = publish(csv_env, tmp_path, group='sample')
    assert Start(table_id=table).evaluate_holdout is False
    for invalid in (dict(table_id=table, evaluate_holdout=True),
                    dict(session_id=caller.session_id, evaluate_holdout=1)):
        with pytest.raises(ValueError):
            Start(**invalid)
    base = app.state.agent_tools.experiment_dialogue
    prepare_from_csv(base, worker.paths, caller.session_id, table)
    with pytest.raises(DataError, match='留出'):
        app.state.explorer.start(Start(session_id=caller.session_id, evaluate_holdout=True))
    assert not holdout.eligible(dict(active=True, run_status='idle', document=dict(test={'kind':'npz'},test_usage='none')))


def test_scores_and_output_contract():
    labels = {'1':'红波旁','2':'铁皮卡'}
    y = np.array([1,1,2,2])
    def score(values):
        return holdout.score(json.dumps([dict(name='预测', y_pred=values)]), y, labels)[0]
    row = score([1,2,2,2])
    assert row['recall'] == [.5,1.] and row['confusion'] == [[1,1],[0,2]]
    assert row['accuracy'] == row['balanced_accuracy'] == .75
    assert row['macro_f1'] == pytest.approx((2/3+.8)/2)
    html = report.holdout_section(dict(status='succeeded', n=4, test_usage='independent_test', candidates=[row]), labels)
    assert '红波旁' in html and '铁皮卡' in html and '50.00%' in html
    for invalid in ([1], [1,2,3,2], [1,2,2,float('nan')], [1,2,True,1], [[1],[2],[2],[1]]):
        with pytest.raises(ValueError):
            score(invalid)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows AppContainer')
@pytest.mark.parametrize('case',['classification','regression','missing','failure','unverified'])
def test_after_finish_once(csv_env, tmp_path, monkeypatch, case):
    app, worker, caller = csv_env
    sid = caller.session_id
    base = app.state.agent_tools.experiment_dialogue
    kind = 'regression' if case == 'regression' else 'classification'
    if kind == 'classification':
        import test_csv_unified_workflow as fixtures
        external = fixtures.external
        def chinese(*args, raw, **kw):
            return external(*args, raw=raw.replace(b',PET,', ',铁皮卡,'.encode()).replace(b',PE,', ',红波旁,'.encode()), **kw)
        monkeypatch.setattr(fixtures, 'external', chinese)
    table = publish(csv_env, tmp_path, group='sample', kind=kind)
    source = worker.store.read(table).X
    prepare_from_csv(base, worker.paths, sid, table)
    split_csv(base, worker.paths, sid, test_numbers=[2,4])
    original = base._read(sid)
    key = 'mock-only-private-credential'
    monkeypatch.setattr(llm._credentials, 'key', key)
    monkeypatch.setattr(llm, 'read_settings', lambda _:llm.LLMSettings(base_url='https://mock.invalid', model='mock'))
    events, bodies = [], []
    read = SnapshotStore.read
    def track(store, receipt):
        if receipt.identity.role == 'test':
            events.append('read')
        return read(store, receipt)
    monkeypatch.setattr(SnapshotStore, 'read', track)
    evaluator = """
def evaluate_candidates(X_train, y_train, X_test, wavelengths_nm):
    import numpy as np
    assert len(X_train)==32 and X_test.shape == (16,len(wavelengths_nm))
    assert np.load('test.npz').files == ['X']
    for path in ['dev.npz','test.npz','work/evaluate.py','step.py','work/other']:
        try:
            open(path,'ab')
            raise AssertionError('writable')
        except PermissionError:
            pass
    from sklearn.dummy import DummyRegressor
    model = DummyRegressor(strategy='constant', constant=1).fit(X_train, y_train)
    return [dict(name='固定方案',y_pred=model.predict(X_test))]
"""
    if case=='failure':
        evaluator = 'def evaluate_candidates(*args): raise RuntimeError("private-" + "failure" + str(args[2][0,0]))'
    script = """
import os
assert not os.path.exists('test.npz')
open(REPORT_HTML,'w',encoding='utf8').write('<p>开发集结果</p>')
"""
    if case!='missing':
        script += "open('work/evaluate.py','w',encoding='utf8').write(" + repr(evaluator) + ")"
    def respond(request):
        bodies.append(request.content.decode())
        first = len(bodies)==1
        name = 'run_python' if first else 'finish'
        events.append(name)
        args = dict(purpose='冻结方案',code=script) if first else dict(summary='完成',verified=case!='unverified',highlights=[])
        call = dict(id='call'+str(len(bodies)),type='function',function=dict(name=name,arguments=json.dumps(args)))
        return httpx.Response(200,json=dict(choices=[dict(message=dict(content=None,tool_calls=[call]),
                               finish_reason='tool_calls')],usage=dict(total_tokens=12)))
    app.state.explorer.client = lambda db, **kw:llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond), **kw)
    url = '/api/exploration'
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        res = client.post(url+'/start',json=dict(session_id=sid,evaluate_holdout=True,max_steps=5,
                                                  draft_revision=original['revision']))
        assert res.status_code==200, res.text
        detail = url+'/'+res.json()['run_id']
        deadline = time.monotonic()+120
        while time.monotonic()<deadline:
            state = client.get(detail).json()
            if state['status'] not in ('queued','running'):
                break
            time.sleep(.2)
        assert state['status']=='succeeded', (state['error'],events)
        skipped = case in ('missing', 'unverified')
        assert events == ['run_python','finish']+([] if skipped else ['read'])
        for body in bodies:
            assert 'evaluate_candidates' in body and 'balanced_accuracy' not in body
            assert all(term not in body for term in (str(source[8,0]),key,'private-failure','local_label_map','铁皮卡','红波旁'))
        location = client.get(detail+'/report-location').json()
        root = Path(location['exploration_root']) / state['run_id']
        data = (root/'report.html').read_bytes()
        assert sha256(data).hexdigest()==state['report_sha256']==location['report_sha256']
        assert not list(root.rglob('test.npz'))
        html = data.decode()
        assert '开发集结果' in html and '本机单次盲测' in html
        with connect_database(base.database) as db:
            row = db.execute('SELECT verified FROM csv_preprocess_use WHERE operation=?',
                             ('evaluation:' + state['run_id'],)).fetchone()
        assert (row is None) if skipped else row[0]==1
        result = state['holdout']
        if case=='unverified':
            assert result['status']=='skipped' and '未读取留出集' in html
            return
        if case in ('failure','missing'):
            assert result['status']=='failed' and '盲测未完成' in html
            assert 'private-failure' not in json.dumps(result)
            return
        assert result['status']=='succeeded',result
        assert result['dev_sha256']==sha256((root/'sandbox'/'dev.npz').read_bytes()).hexdigest()
        assert result['n']==16
        top = result['candidates'][0]
        if kind=='classification':
            assert top['accuracy']==top['balanced_accuracy']==.5 and top['confusion']==[[8,0],[8,0]]
            assert '红波旁' in html and '铁皮卡' in html and '召回率' in html
        else:
            truth = np.r_[8:16,24:32]
            assert top['rmse']==pytest.approx(np.mean((truth-1)**2)**.5)
            assert top['mae']==np.mean(truth-1)
            assert top['r2']==pytest.approx(1-np.sum((truth-1)**2)/np.sum((truth-truth.mean())**2))
        assert base._read(sid)['revision']==original['revision']


def test_workspace_uses_frozen_region_split_and_records_access(csv_env, tmp_path):
    from test_workspace_training import imported
    from spectrumagent.experiments.workspace_training import split
    from spectrumagent.experiments.inputs import load_input
    app, worker, _ = csv_env
    sid, dialogue, _ = imported(app, tmp_path, count=2)
    split(dialogue, sid, region_test_fraction=.5)
    record = dialogue._read(sid)
    config = dialogue._config(record)
    path = worker.store.root() / 'dev.npz'
    state = dict(run_id='probe',session_id=sid,local_label_map={})
    state['profile'] = snapshot.build(dialogue, Start(session_id=sid), path, 'probe', lambda:None,
                                      state['local_label_map'])
    with np.load(path) as archive:
        axis = archive['wavelengths_nm']
        with pytest.raises(ValueError,match='stale'):
            holdout.load_test(dialogue, dict(record, revision=0), state, axis, lambda:None)
        X,y,usage = holdout.load_test(dialogue, record, state, axis, lambda:None)
        expected = load_input(config.test, config.wavelengths_nm, config.classes)
        np.testing.assert_array_equal(X,expected.X.astype(np.float32))
        assert len(X)==len(y) and not set(map(tuple, X)).intersection(map(tuple,archive['X']))
    with connect_database(dialogue.database) as db:
        assert {r[0] for r in db.execute("SELECT purpose FROM workspace_data_use WHERE run_id='probe'")} == {'profile',usage}
