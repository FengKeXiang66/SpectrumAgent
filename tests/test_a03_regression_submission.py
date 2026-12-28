"""A03-1. Exercise real SQLite claims and native numerical confirmations."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent import regression_admission as admission, step_plan
from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.regression_plan import PlanPatch, PlanReview, RegressionPlans
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.data import DataError
from spectrumagent.modeling import regression, run
from test_a01_admission import EXECUTE, propose_check, card, reviewed, runs, spy_fit
from test_a01_recheck import TRAIN, assert_idle, begin, form
from test_experiment_conversation import application, workspace, machine_for, ScriptedModel, tool
from test_regression_plan import prepared, read, submit


DIRECT = 'modeling.regress'
ONLY = '每步确认【第一步】仅审阅【第二步】执行回归训练'
BOUNDARY = 'PLAN_STEP_BOUNDARY'


def direct(p):
    return dict(preprocess_run_ids=p['runs'], target_schema_id=p['schema'],
                cv_folds=2, n_components=1, max_components=1)


def machine(p, *replies):
    return machine_for(p['app'], p['sid'], ScriptedModel(*replies))


def answer():
    return ChatResult(content='已返回结果。', finish_reason='stop')


def restored(p):
    a = p['app'].state
    return RegressionPlans(a.agent_tools, a.dataset_registry, a.preprocess_runner,
                           a.annotation_sessions, a.training_runs)


def replay(history, sid, request, body, events):
    expected = [event for event in events if event[0] != 'progress']
    assert list(history.execute(sid, body, Mock(side_effect=AssertionError), request)) == expected


def test_three_entry_decisions_and_read_only_preflight(prepared, monkeypatch):
    p = prepared
    plans, sid = p['plans'], p['sid']
    args = reviewed(p)
    m = machine(p)
    before = plans._read(sid)
    fit = spy_fit(p, monkeypatch)
    prepare = Mock(wraps=plans._prepare)
    monkeypatch.setattr(plans, '_prepare', prepare)
    calls = [dict(name=DIRECT, arguments=direct(p)), dict(name=EXECUTE, arguments=args.model_dump())]
    for call in calls:
        m.tools.preflight_group([call])
        with pytest.raises(DataError) as missing:
            m.tools.invoke(call['name'], call['arguments'])
        assert missing.value.code == 'INVALID_REQUEST'
        with pytest.raises(DataError) as forged:
            m.tools.preflight_group([{**call, 'arguments': {**call['arguments'], 'confirm': True}}])
        assert forged.value.code == 'TOOL_ARGS_INVALID'
    for text in ('仅审阅', '禁止执行回归训练', '是否执行回归训练？', '稍后再执行回归训练', '回归训练方案'):
        _, record = step_plan.prepare(plans.database, sid, f'每步确认【第一步】{text}【第二步】执行回归训练')
        for call in calls:
            with pytest.raises(DataError) as denied:
                m.tools.preflight_group([call])
            assert denied.value.code == BOUNDARY
        events = list(begin(m, content=form(args)))
        assert events[0][1]['tool'] == 'modeling.regression_form'
        assert events[0][1]['result_summary']['error'] == BOUNDARY
        assert events[-1][1]['reply_status'] == 'needs_input'
        assert step_plan.read(plans.database, sid) == record
    step_plan.prepare(plans.database, sid, TRAIN)
    m.tools.preflight_group(calls)
    assert not runs(p) and plans._read(sid) == before
    prepare.assert_not_called()
    fit.assert_not_called()
    assert_idle(m)


def test_new_mixed_proposal_and_existing_check_stop_before_any_write(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    reviewed(p)
    original = plans._read(sid)
    _, record = step_plan.prepare(plans.database, sid, ONLY)
    fit = spy_fit(p, monkeypatch)
    update = tool('modeling.target_set', dict(cube_id=p['cubes'][0], schema_id=p['schema'], value=99.0))
    update.tool_calls.extend(tool(DIRECT, direct(p)).tool_calls)
    m = machine(p, update)
    invoke = Mock(wraps=m.tools.invoke)
    monkeypatch.setattr(m.tools, 'invoke', invoke)
    events = list(begin(m, content='请核对当前回归训练步骤。'))
    assert events[-1][1]['code'] == BOUNDARY
    assert not any(k in ('human_check', 'plan') for k, _ in events)
    ref = card(m.store, sid, 'check', DIRECT, direct(p))
    with pytest.raises(DataError) as denied:
        begin(m, check_id=ref, decision='approve')
    assert denied.value.code == BOUNDARY
    assert m.store.pending(sid)[1] == ref
    assert list(begin(m, check_id=ref, decision='reject'))[-1][0] == 'done'
    assert not m.store.pending(sid)
    assert not runs(p) and step_plan.read(plans.database, sid) == record and plans._read(sid) == original
    assert len(m.llm.requests) == 1
    invoke.assert_not_called()
    fit.assert_not_called()
    assert_idle(m)


@pytest.mark.parametrize('name', [DIRECT, EXECUTE])
def test_general_plan_approval_never_substitutes_for_a_check(prepared, monkeypatch, name):
    p = prepared
    args = reviewed(p)
    sid, db = p['sid'], p['plans'].database
    m = machine(p)
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(db, sid, TRAIN)
    pid = card(m.store, sid, 'plan', name, direct(p) if name == DIRECT else args.model_dump())
    events = list(begin(m, plan_id=pid, action='approve'))
    assert events[-1][0] == 'human_check' and events[-1][1]['tool'] == name
    ref = events[-1][1]['check_id']
    other = p['app'].state.agent_sessions.create()['id']
    with pytest.raises(DataError):
        begin(machine({**p, 'sid': other}), check_id=ref, decision='approve')
    assert m.store.pending(sid)[1] == ref
    assert list(begin(m, check_id=ref, decision='reject'))[-1][0] == 'done'
    assert not runs(p) and step_plan.read(db, sid) == record and read(p)['status'] == 'reviewed'
    fit.assert_not_called()
    assert_idle(m)


@pytest.mark.parametrize('timing', ['before_iteration', 'claim', 'progress'])
def test_replacement_cannot_be_borrowed(prepared, monkeypatch, timing):
    p = prepared
    m = machine(p)
    sid, db = p['sid'], p['plans'].database
    fit = spy_fit(p, monkeypatch)
    _, original = step_plan.prepare(db, sid, TRAIN)
    ref = propose_check(p, DIRECT, direct(p))
    history = SessionHistory(m.tools.service)
    body = dict(check_id=ref, decision='approve')
    request = str(uuid4())
    stream = history.execute(sid, body, lambda _: m, request)
    latest = []

    def replace():
        step_plan.prepare(db, sid, '取消逐步计划')
        latest.append(step_plan.prepare(db, sid, TRAIN)[1])

    if timing == 'claim':
        claim = m.store.claim_confirmation

        def change(*args, **kwargs):
            replace()
            return claim(*args, **kwargs)

        monkeypatch.setattr(m.store, 'claim_confirmation', change)
    else:
        if timing == 'progress':
            assert next(stream) == ('progress', dict(phase='tool', tool=DIRECT))
        replace()
    events = list(stream)
    assert events[-1][1]['code'] == BOUNDARY
    assert history.request_state(sid, request)['status'] == 'failed'
    replay(history, sid, request, body, events)
    assert latest[0]['revision'] == original['revision'] == 1
    assert latest[0]['document']['plan_id'] != original['document']['plan_id']
    if timing != 'progress':
        if timing == 'claim':
            monkeypatch.setattr(m.store, 'claim_confirmation', claim)
        assert m.store.pending(sid)[1] == ref
        assert list(begin(m, check_id=ref, decision='reject'))[-1][0] == 'done'
    assert step_plan.read(db, sid) == latest[0] and not runs(p)
    fit.assert_not_called()
    assert_idle(m)


@pytest.mark.parametrize('change', ['add', 'replace', 'wait', 'archive', 'project', 'cancel'])
def test_direct_claim_rechecks_after_preparation_in_insert_transaction(prepared, monkeypatch, change):
    p = prepared
    sid, db = p['sid'], p['plans'].database
    m = machine(p)
    if change != 'add':
        step_plan.prepare(db, sid, TRAIN)
    other = projects.Projects(db).create('临时项目')['id']
    ref = propose_check(p, DIRECT, direct(p))
    folds, check = run.plan_folds, admission.preflight_direct
    connections = []
    final = Mock(wraps=regression.final_fit)
    monkeypatch.setattr(regression, 'final_fit', final)

    def prepare(*args, **kwargs):
        result = folds(*args, **kwargs)
        # An independent connection can still write after spectral input and CV.
        if change in ('add', 'replace'):
            step_plan.prepare(db, sid, TRAIN)
        elif change == 'wait':
            step_plan.wait(db, sid, step_plan.read(db, sid))
        elif change == 'archive':
            with connect_database(db) as con:
                con.execute("INSERT INTO agent_session_archive VALUES(?, 'test')", (sid,))
        elif change == 'project':
            projects.Projects(db).select(other)
        else:
            m.control.cancel()
        return result

    def inspect(con, *args, **kwargs):
        if 'expected' in kwargs:
            assert con.in_transaction
            connections.append(con)
        return check(con, *args, **kwargs)

    available = Mock(wraps=run.assert_runs_available)
    monkeypatch.setattr(run, 'assert_runs_available', available)
    monkeypatch.setattr(run, 'plan_folds', prepare)
    monkeypatch.setattr(admission, 'preflight_direct', inspect)
    events = list(begin(m, check_id=ref, decision='approve'))
    expected = {'archive': 'SESSION_SCOPE_MISMATCH', 'project': 'SESSION_SCOPE_MISMATCH',
                'cancel': 'REQUEST_INTERRUPTED'}.get(change, BOUNDARY)
    assert events[-1][1]['code'] == expected, events
    assert connections == [available.call_args.args[0]]
    assert not runs(p)
    final.assert_not_called()
    assert step_plan.read(db, sid)['waiting'] == (change == 'wait')
    assert_idle(m)


def test_direct_native_checks_are_independent_but_same_request_only_replays(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    reviewed(p)
    before = plans._read(sid)
    fit = spy_fit(p, monkeypatch)
    history = SessionHistory(p['app'].state.agent_sessions)
    identifiers = []
    for _ in range(2):
        m = machine(p, tool(DIRECT, direct(p)))
        proposal = list(begin(m, content='请处理回归训练。'))
        assert proposal[-1][0] == 'human_check'
        assert fit.call_count == len(identifiers)
        body = dict(check_id=proposal[-1][1]['check_id'], decision='approve')
        request = str(uuid4())
        approved = machine(p, answer())
        events = list(history.execute(sid, body, lambda _: approved, request))
        result, = [v['result_summary'] for k, v in events if k == 'step' and v['tool'] == DIRECT]
        assert result['status'] == 'succeeded' and result['run_id'] not in identifiers
        identifiers.append(result['run_id'])
        replay(history, sid, request, body, events)
        with pytest.raises(DataError) as conflict:
            history.execute(sid, {**body, 'decision': 'reject'}, Mock(), request)
        assert conflict.value.code == 'REQUEST_ID_CONFLICT'
        assert set(runs(p)) == set(identifiers) and fit.call_count == len(identifiers)
        assert plans._read(sid) == before
        assert_idle(approved)
    with connect_database(plans.database) as db:
        for (params,) in db.execute('SELECT model_params FROM training_run'):
            assert 'reviewed_plan' not in json.loads(params)


def test_tool_then_form_and_concurrent_duplicate_use_one_run(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    m = machine(p, answer())
    ref = propose_check(p, EXECUTE, args.model_dump())
    stream = begin(m, check_id=ref, decision='approve')
    with pytest.raises(DataError) as busy:
        begin(machine(p), content=form(args))
    assert busy.value.code == 'SESSION_BUSY'
    assert next(stream) == ('progress', dict(phase='tool', tool=EXECUTE))
    # SessionHistory correctly serialized two messages. Race the actual
    # confirmed tool against a second domain caller on distinct connections.
    ready = Barrier(2, timeout=60)
    prepare = plans._prepare

    def synchronize(document):
        data = prepare(document)
        ready.wait()
        return data

    monkeypatch.setattr(plans, '_prepare', synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(plans.execute, sid, args)
        events = list(stream)
        receipt = future.result(timeout=60)
    run_id, = runs(p)
    assert receipt['run_id'] == run_id
    assert any(k == 'step' and e['result_summary'].get('run_id') == run_id for k, e in events)
    assert events[-1][0] == 'done'
    _, record = step_plan.prepare(plans.database, sid, ONLY)
    again = list(begin(machine(p), content=form(args)))
    assert again[0][1]['result_summary']['run_id'] == run_id
    assert again[-1][1]['reply_status'] == 'replied'
    assert step_plan.read(plans.database, sid) == record
    assert fit.call_count == 1 and read(p)['status'] == 'succeeded'
    assert_idle(m)


@pytest.mark.parametrize('entry', ['form', 'tool'])
def test_published_run_survives_projection_failure_and_restart(prepared, monkeypatch, entry):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    m = machine(p)
    _, record = step_plan.prepare(plans.database, sid, TRAIN)
    fit = spy_fit(p, monkeypatch)
    history = SessionHistory(m.tools.service)
    request = str(uuid4())
    body = (dict(content=form(args)) if entry == 'form' else
            dict(check_id=propose_check(p, EXECUTE, args.model_dump()), decision='approve'))
    missed = []

    def fail_get(identifier):
        with connect_database(plans.database) as db:
            row = db.execute('SELECT status FROM training_run WHERE id=?', (identifier,)).fetchone()
        assert row[0] == 'succeeded'
        missed.append(identifier)
        raise OSError('private')

    with monkeypatch.context() as fault:
        fault.setattr(plans.training, 'get', fail_get)
        events = list(history.execute(sid, body, lambda _: m, request))
    assert 'private' not in str(events)
    if entry == 'form':
        assert events[-1][1]['reply_status'] == 'needs_input'
    else:
        assert events[-1][0] == 'error'
    identifier, = missed
    assert plans.training.get(identifier)['status'] == 'succeeded'
    replay(history, sid, request, body, events)
    # Also recover the legacy contradictory state without a migration or
    # writing during preflight. Only this exact review can adopt the result.
    with connect_database(plans.database) as db:
        assert db.execute('SELECT status FROM agent_regression_plan').fetchone()[0] == 'succeeded'
        db.execute("UPDATE agent_regression_plan SET status='failed', error='late' WHERE session_id=?", (sid,))
    new = restored(p)
    assert new.preflight(sid, args)[0]['status'] == 'succeeded'
    with connect_database(plans.database) as db:
        assert db.execute('SELECT status FROM agent_regression_plan').fetchone()[0] == 'failed'
    view = new.view(sid)
    assert view['status'] == 'succeeded' and view['run_id'] == identifier and view['error'] is None
    again = list(begin(machine(p), content=form(args)))
    assert again[0][1]['result_summary']['run_id'] == identifier
    assert again[-1][1]['reply_status'] == 'replied'
    assert step_plan.read(plans.database, sid) == record
    assert runs(p) == [identifier] and fit.call_count == 1
    assert_idle(m)


def test_actual_fit_failure_requires_new_review_then_explicit_retry(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    m = machine(p)
    _, record = step_plan.prepare(plans.database, sid, TRAIN)
    fit = spy_fit(p, monkeypatch)
    with monkeypatch.context() as fault:
        fault.setattr(regression, 'final_fit', Mock(side_effect=ValueError('private')))
        failed = list(begin(m, content=form(args)))
    assert failed[0][1]['result_summary']['error'] == 'PLS_FIT_FAILED'
    assert failed[-1][1]['reply_status'] == 'needs_input' and 'private' not in str(failed)
    first, = runs(p)
    assert read(p)['status'] == plans.training.get(first)['status'] == 'failed'
    assert list(begin(m, content=form(args)))[-1][1]['reply_status'] == 'needs_input'
    assert step_plan.read(plans.database, sid) == record
    assert submit(p, 'review')['reply_status'] == 'replied'
    assert fit.call_count == 1 and runs(p) == [first]
    assert submit(p, 'execute', review_digest=read(p)['review_digest'])['reply_status'] == 'replied'
    assert fit.call_count == 2 and set(runs(p)) == {first, read(p)['run_id']}
    assert read(p)['status'] == 'succeeded' and step_plan.read(plans.database, sid)['waiting']
    assert_idle(m)


def test_unresolved_run_is_never_inferred_or_retrained(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    m = machine(p)
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(plans.database, sid, TRAIN)
    with monkeypatch.context() as fault:
        fault.setattr(plans.training, '_transition', Mock(side_effect=DataError('INTERRUPTED', '测试中断')))
        assert list(begin(m, content=form(args)))[-1][1]['reply_status'] == 'needs_input'
    identifier, = runs(p)
    assert plans.training.get(identifier)['status'] == 'pending'
    again = list(begin(m, content=form(args)))
    result = again[0][1]['result_summary']
    assert result['plan_status'] == 'running' and result['run_id'] == identifier
    assert 'selected_lv' not in result
    assert step_plan.read(plans.database, sid) == record
    new = restored(p)
    assert new.view(sid)['status'] == 'interrupted'
    with pytest.raises(DataError) as denied:
        new.execute(sid, args)
    assert denied.value.code == 'REGRESSION_REVIEW_REQUIRED'
    with connect_database(plans.database) as db:
        db.execute("UPDATE training_run SET status='failed' WHERE id=?", (identifier,))
    assert new.view(sid)['status'] == 'failed'
    assert runs(p) == [identifier] and fit.call_count == 1
    assert_idle(m)


def test_unrelated_non_session_success_is_not_a_plan_receipt(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    _, record = step_plan.prepare(plans.database, sid, ONLY)
    agent = spy_fit(p, monkeypatch)
    fit = Mock(wraps=regression.final_fit)
    monkeypatch.setattr(regression, 'final_fit', fit)
    response = p['client'].post('/api/v1/models/runs', json=dict(task='regression', **direct(p)))
    assert response.status_code == 200, response.text
    identifier = response.json()['run_id']
    assert response.json()['status'] == 'succeeded' and read(p)['status'] == 'reviewed'
    with connect_database(plans.database) as db:
        db.execute("UPDATE agent_regression_plan SET status='running',run_id=? WHERE session_id=?", (identifier, sid))
    with pytest.raises(DataError) as mismatch:
        plans.preflight(sid, args)
    assert mismatch.value.code == 'REGRESSION_PLAN_CONFLICT'
    m = machine(p)
    refused = list(begin(m, content=form(args)))
    assert refused[0][1]['result_summary']['error'] == 'REGRESSION_PLAN_CONFLICT'
    assert refused[-1][1]['reply_status'] == 'needs_input'
    assert step_plan.read(plans.database, sid) == record
    agent.assert_not_called()
    assert fit.call_count == 1 and runs(p) == [identifier]
    assert_idle(m)


def test_late_exception_cannot_overwrite_another_revision(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    get = plans.training.get
    fit = spy_fit(p, monkeypatch)

    def finish_then_edit(identifier):
        assert get(identifier)['status'] == 'succeeded'
        monkeypatch.setattr(plans.training, 'get', get)
        assert plans.summary(sid)['plan_status'] == 'succeeded'
        plans.update(sid, PlanPatch(expected_revision=1, seed=31))
        plans.review(sid, PlanReview(expected_revision=2))
        raise DataError('LATE_READ', '迟到的回读错误')

    monkeypatch.setattr(plans.training, 'get', finish_then_edit)
    with pytest.raises(DataError) as late:
        plans.execute(sid, args)
    assert late.value.code == 'LATE_READ'
    view = read(p)
    assert view['revision'] == 2 and view['status'] == 'reviewed' and view['run_id'] is None
    assert view['review_digest'] != args.review_digest
    assert fit.call_count == len(runs(p)) == 1


def test_form_cancelled_after_prepare_retains_review_and_closes_round(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    m = machine(p)
    prepare = plans._prepare
    before = plans._read(sid)
    fit = spy_fit(p, monkeypatch)

    def cancel(document):
        snapshot = prepare(document)
        m.control.cancel()
        return snapshot

    monkeypatch.setattr(plans, '_prepare', cancel)
    events = list(begin(m, content=form(args)))
    assert events[-1][1]['code'] == 'REQUEST_INTERRUPTED'
    assert plans._read(sid) == before and not runs(p)
    fit.assert_not_called()
    assert_idle(m)


def test_project_switch_after_admission_denies_all_three_entries(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    m = machine(p)
    before = plans._read(sid)
    original = projects.session_project(plans.database, sid)
    service = projects.Projects(plans.database)
    other = service.create('另一临时项目')['id']
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(plans.database, sid, TRAIN)
    for name in (None, EXECUTE, DIRECT):
        if name is None:
            stream = begin(m, content=form(args))
        else:
            ref = propose_check(p, name, args.model_dump() if name == EXECUTE else direct(p))
            stream = begin(m, check_id=ref, decision='approve')
        service.select(other)
        try:
            events = list(stream)
            if name is None:
                assert events[0][1]['result_summary']['error'] == 'SESSION_SCOPE_MISMATCH'
                assert events[-1][1]['reply_status'] == 'needs_input'
            else:
                assert events[-1][1]['code'] == 'SESSION_SCOPE_MISMATCH'
                assert m.store.pending(sid)[1] == ref
        finally:
            service.select(original)
        if name:
            assert list(begin(m, check_id=ref, decision='reject'))[-1][0] == 'done'
        assert plans._read(sid) == before and step_plan.read(plans.database, sid) == record
        assert_idle(m)
    fit.assert_not_called()
    assert not runs(p)


def test_tool_success_then_disconnected_form_and_request_replay(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    proposal = list(begin(machine(p, tool(EXECUTE, args.model_dump())), content='请执行已审阅的回归训练。'))
    assert proposal[-1][0] == 'human_check' and not runs(p)
    m = machine(p, answer())
    approved = list(begin(m, check_id=proposal[-1][1]['check_id'], decision='approve'))
    identifier, = runs(p)
    assert any(k == 'step' and v['result_summary'].get('run_id') == identifier for k, v in approved)
    _, record = step_plan.prepare(plans.database, sid, ONLY)
    request, body = str(uuid4()), dict(content=form(args))
    history = SessionHistory(m.tools.service)
    stream = history.execute(sid, body, lambda _: machine(p), request)
    kind, event = next(stream)
    assert kind == 'step' and event['tool'] == 'modeling.regression_form'
    assert event['result_summary']['run_id'] == identifier
    stream.close()
    assert history.request_state(sid, request)['status'] == 'interrupted'
    replayed = list(history.execute(sid, body, Mock(side_effect=AssertionError), request))
    assert replayed[-1][1]['code'] == 'REQUEST_INTERRUPTED'
    assert submit(p, 'execute', review_digest=args.review_digest)['reply_status'] == 'replied'
    assert read(p)['run_id'] == identifier and fit.call_count == 1
    assert step_plan.read(plans.database, sid) == record
    assert_idle(m)


def test_same_inputs_and_digest_cannot_transfer_another_sessions_receipt(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    identifier = plans.execute(sid, args)['run_id']
    other = {**p, 'sid': p['app'].state.agent_sessions.create()['id']}
    assert reviewed(other) == args
    with connect_database(plans.database) as db:
        db.execute("UPDATE agent_regression_plan SET status='succeeded',run_id=? WHERE session_id=?",
                   (identifier, other['sid']))
    with pytest.raises(DataError) as denied:
        plans.execute(other['sid'], args)
    assert denied.value.code == 'REGRESSION_PLAN_CONFLICT'
    assert plans.execute(sid, args)['run_id'] == identifier
    assert runs(p) == [identifier] and fit.call_count == 1
