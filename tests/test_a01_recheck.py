"""A01-1R. Exercise deferred streams with local sessions and synthetic inputs."""
from contextlib import contextmanager
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent.agent import step_plan
from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.regression_plan import PREFIX
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.data import DataError
from spectrumagent.experiments import inference, study, tasks
from spectrumagent.experiments.schema import ExperimentConfig
from test_a01_admission import EXECUTE, propose_check, card, observe, reviewed, runs, seeded, spy_fit
from test_experiment_conversation import application, machine_for, ScriptedModel, tool, wait_task, workspace
from test_experiment_inference import input_file, prepare, wait
from test_experiment_study import grouped_draft
from test_regression_plan import prepared


TRAIN = '每步确认【第一步】执行回归训练【第二步】查看结果'
REVIEW = '每步确认【第一步】只审阅，不执行训练【第二步】执行回归训练'


def begin(machine, **body):
    rid = str(uuid4())
    def factory(request):
        machine.tools.request_id = request
        return machine
    return SessionHistory(machine.tools.service).execute(machine.session_id, body, factory, rid)


def assert_idle(machine):
    sid = machine.session_id
    with connect_database(machine.store.database) as db:
        for table in ('agent_round', 'agent_session_request'):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE session_id=? AND status='running'", (sid,)).fetchone()


def assert_chat_available(machine, model, invoke):
    assert_idle(machine)
    assert not model.requests
    invoke.assert_not_called()
    model.responses.append(ChatResult(content='这是一次普通问答。', finish_reason='stop'))
    events = list(begin(machine, content='什么是光谱角？'))
    assert events[-1][0] == 'done' and len(model.requests) == 1
    assert_idle(machine)


def assert_ambiguous(events):
    kind, reply = events[-1]
    assert kind == 'clarify' and reply['reply_status'] == 'needs_input', events
    assert '卡片' in reply['question'] and 'private' not in str(events)
    assert not any(kind == 'error' for kind, _ in events)


def test_no_review_at_admission_cannot_authorize_later_training(application, tmp_path):
    sid, base, _, _ = seeded(application, tmp_path)
    machine, model, invoke = observe(application, sid, offline=True)
    assert not base.confirmations(sid)
    stream = begin(machine, content='确认训练')
    first = next(stream)
    assert base.presented(sid, 'later-review')['can_run']
    target = base.confirmation(sid)
    events = [first, *stream]
    assert not base.tasks.latest(sid)
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    assert base.confirmation(sid) == target and target
    assert_chat_available(machine, model, invoke)
    assert base.confirmation(sid) == target and not base.tasks.latest(sid)


def test_optional_ui_reference_cannot_claim_later_review(application, tmp_path):
    sid, base, _, _ = seeded(application, tmp_path)
    machine, model, invoke = observe(application, sid, offline=True)
    for fields in ({}, dict(revision=base._read(sid)['revision'])):
        stream = begin(machine, ui_action=dict(kind='experiment_confirm', **fields))
        assert next(stream)[0] == 'progress'
        assert base.presented(sid, str(uuid4()))['can_run']
        target = base.confirmation(sid)
        events = list(stream)
        assert not base.tasks.latest(sid) and base.confirmation(sid) == target
        assert events[-1][1]['code'] == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    assert_chat_available(machine, model, invoke)


@pytest.mark.parametrize('flow', ['experiment', 'inference', 'study'])
def test_empty_or_replaced_text_target_cannot_be_used_at_submit(application, tmp_path, monkeypatch, flow):
    sid, base, config, _ = seeded(application, tmp_path)
    machine, model, invoke = observe(application, sid, offline=True)
    if flow == 'experiment':
        assert base.presented(sid, 'first')['can_run']
        change = lambda: base.presented(sid, 'same-revision-new-token')
        service, method, text = base.tasks, 'submit', '确认训练'
    elif flow == 'inference':
        trained = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
        path = input_file(tmp_path)[0]
        change = lambda: prepare(base.inference, sid, trained, path)
        service, method, text = base.inference, 'confirm', '确认推理'
    else:
        spec = dict(folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1)
        empty = list(begin(machine, content='确认探索性寻优'))
        assert empty[-1][0] == 'clarify' and not base.confirmations(sid) and not base.study.latest(sid)
        base.study.prepare_structured(sid, 'initial', spec)
        old = base.confirmation(sid, flow)
        assert old

        def change():
            base.study.cancel_preview(sid)
            base.study.prepare_structured(sid, 'later', spec)
            assert base.confirmation(sid, flow) != old
        service, method, text = base.study, 'submit', '确认探索性寻优'
    original = getattr(service, method)
    changed = []

    def replace(*args, **kwargs):
        change()
        changed.append(base.confirmation(sid, flow))
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service, method, replace)
        events = list(begin(machine, content=text))
    assert changed == [base.confirmation(sid, flow)] and changed[0]
    if flow == 'experiment':
        assert events[-1][1]['code'] == 'EXPERIMENT_CONFIRMATION_REQUIRED'
        with pytest.raises(DataError) as denied:
            base.tasks.submit(sid, text, 'turn', confirmation=None)
        assert denied.value.code == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    else:
        assert events[-1][0] == 'clarify'
    assert base.confirmations(sid) == changed
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    assert not (base.inference.read(sid) or {}).get('run_id')
    assert_chat_available(machine, model, invoke)


@pytest.mark.parametrize('outcome', ['success', 'failure', 'replace'])
def test_experiment_training_step_waits_for_success_and_ignores_repeated_receipt(
        application, tmp_path, monkeypatch, outcome):
    from threading import Event
    sid, base, _, _ = seeded(application, tmp_path)
    machine, model, invoke = observe(application, sid, offline=True)
    instruction = '每步确认【第一步】执行训练【第二步】查看结果'
    _, record = step_plan.prepare(base.database, sid, instruction)
    assert base.presented(sid, 'train')['can_run']
    original = base.run_confirmed
    entered, release = Event(), Event()

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        if outcome == 'failure':
            raise DataError('EXPERIMENT_INPUT_CHANGED', '合成输入失效')
        return original(*args, **kwargs)

    monkeypatch.setattr(base, 'run_confirmed', pause)
    try:
        events = list(begin(machine, content='确认训练'))
        assert entered.wait(10)
        assert_unfinished(events, base.database, sid, record)
        if outcome == 'replace':
            _, replacement = step_plan.prepare(base.database, sid, instruction)
    finally:
        release.set()
    task = base.tasks.latest(sid)
    status = wait_task(base.tasks, sid, task)['status']
    if outcome == 'failure':
        assert status == 'failed' and step_plan.read(base.database, sid) == record
        return
    assert status == 'succeeded'
    if outcome == 'replace':
        assert step_plan.read(base.database, sid) == replacement
        return
    assert step_plan.read(base.database, sid) == dict(record, waiting=True)
    _, fresh = step_plan.prepare(base.database, sid, instruction)
    assert_unfinished(list(begin(machine, content='确认训练')), base.database, sid, fresh)
    assert base.tasks.latest(sid) == task and not model.requests
    invoke.assert_not_called()


def test_second_real_review_after_progress_and_explicit_retry(application, tmp_path):
    sid, base, config, _ = seeded(application, tmp_path)
    trained = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    path, *_ = input_file(tmp_path)
    assert base.presented(sid, 'training-review')['can_run']
    machine, model, invoke = observe(application, sid, offline=True)
    stream = begin(machine, content='确认执行')
    assert next(stream)[0] == 'progress'
    prepare(base.inference, sid, trained, path)
    both = base.confirmations(sid)
    assert len(both) == 2
    events = list(stream)
    assert not base.tasks.latest(sid) and not base.inference.read(sid)['run_id']
    assert_ambiguous(events)
    assert base.confirmations(sid) == both
    assert_chat_available(machine, model, invoke)
    assert base.confirmations(sid) == both
    explicit, model, invoke = observe(application, sid, offline=True)
    assert list(begin(explicit, content='确认训练'))[-1][0] == 'done'
    identifier = base.tasks.latest(sid)
    assert wait_task(base.tasks, sid, identifier)['status'] == 'succeeded'
    repeated = list(begin(explicit, content='确认训练'))
    assert [v['result_summary']['experiment_task_id'] for k, v in repeated if k == 'step'] == [identifier]
    assert base.confirmations(sid) == [both[1]] and not base.inference.read(sid)['run_id']
    with connect_database(base.database) as db:
        assert db.execute('SELECT COUNT(*) FROM experiment_task WHERE session_id=?', (sid,)).fetchone()[0] == 1
    assert not model.requests
    invoke.assert_not_called()


@pytest.mark.parametrize('flow', ['experiment', 'inference', 'study'])
def test_generic_competitor_at_domain_transaction(application, tmp_path, monkeypatch, flow):
    if flow == 'study':
        base, sid, *_ = grouped_draft(application, tmp_path)
        base.study.prepare_structured(sid, 'preview', dict(
            folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1))
        module = study
    else:
        sid, base, config, _ = seeded(application, tmp_path)
        if flow == 'inference':
            trained = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
            prepare(base.inference, sid, trained, input_file(tmp_path)[0])
            module = inference
        else:
            assert base.presented(sid, str(uuid4()))['can_run']
            module = tasks
    target = base.confirmation(sid)
    assert target[0] == flow
    machine, model, invoke = observe(application, sid, offline=True)
    store = machine.store
    other = str(uuid4())
    calls = json.dumps([dict(id='private', name='datasets.list', arguments={})])
    opened, checked = [], []
    original = store.pending_candidates

    def candidates(owner, db=None):
        if db is not None and db.in_transaction and opened:
            checked.append(db)
        return original(owner, db)

    @contextmanager
    def synchronized(*args, **kwargs):
        with connect_database(*args, **kwargs) as db:
            # SQLite traces BEGIN before acquiring the lock. Commit a second
            # candidate on another connection after entering the domain API.
            def trace(sql):
                if not opened and sql == 'BEGIN IMMEDIATE':
                    # Seed a pending row directly. SessionHistory would serialize
                    # a second chat request while the first one is running.
                    with connect_database(store.database) as writer:
                        writer.execute("""INSERT INTO agent_round
                            (id,session_id,seq,user_message,calls_json,status,created_at,turn_id)
                            SELECT ?,?,MAX(seq)+1,'另一计划',?,'plan_check',MAX(created_at),?
                            FROM agent_round WHERE session_id=?""", (other, sid, calls, other, sid))
                    opened.append(db)
            db.set_trace_callback(trace)
            yield db

    with monkeypatch.context() as patch:
        patch.setattr(store, 'pending_candidates', candidates)
        stream = begin(machine, content='确认执行')
        patch.setattr(module, 'connect_database', synchronized)
        events = list(stream)  # No dependency on a progress event.
    assert len(opened) == 1 and checked == opened
    assert_ambiguous(events)
    assert base.confirmations(sid) == [target]
    assert [row['id'] for row in original(sid)] == [other]
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    assert not (base.inference.read(sid) or {}).get('run_id')
    assert not base.service.lock.locked()
    assert_chat_available(machine, model, invoke)
    if flow == 'inference':
        action = dict(kind='inference_confirm', revision=target[1], review_token=target[2])
        assert list(begin(machine, ui_action=action))[-1][0] == 'done'
        run = base.inference.read(sid)['run_id']
        assert wait(base.inference.service, trained, run)['status'] == 'succeeded'
        assert [row['id'] for row in original(sid)] == [other]
        assert not base.confirmations(sid)
        with connect_database(base.database) as db:
            assert db.execute('SELECT run_id FROM experiment_inference_task WHERE session_id=?', (sid,)).fetchall() == [(run,)]


@pytest.mark.parametrize('implicit', [True, False])
def test_single_training_or_referenced_ui_does_not_consume_other_card(application, tmp_path, implicit):
    sid, base, _, _ = seeded(application, tmp_path)
    assert base.presented(sid, str(uuid4()))['can_run']
    _, revision, token = base.confirmation(sid)
    machine, model, invoke = observe(application, sid, offline=True)
    if implicit:
        events = list(begin(machine, content='确认执行'))
    else:
        other = card(machine.store, sid, 'plan')
        events = list(begin(machine, ui_action=dict(kind='experiment_confirm', revision=revision, review_token=token)))
        assert machine.store.pending(sid)[0]['id'] == other
    assert events[-1][0] == 'done'
    assert wait_task(base.tasks, sid, base.tasks.latest(sid))['status'] == 'succeeded'
    assert not base.confirmations(sid) and not model.requests
    invoke.assert_not_called()
    assert_idle(machine)


def test_inference_claim_rechecks_domain_competitor(application, tmp_path, monkeypatch):
    sid, base, config, _ = seeded(application, tmp_path)
    trained = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    prepare(base.inference, sid, trained, input_file(tmp_path)[0])
    machine, model, invoke = observe(application, sid, offline=True)
    target = base.confirmation(sid)
    service = base.inference.service
    submit = service.submit

    def interleave(*args, **kwargs):
        assert base.presented(sid, 'competing-train')['can_run']
        return submit(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service, 'submit', interleave)
        events = list(begin(machine, content='确认执行'))
    assert_ambiguous(events)
    training = base.confirmation(sid, 'experiment')
    assert training and base.confirmations(sid) == [training, target]
    assert not base.tasks.latest(sid) and not base.inference.read(sid)['run_id']
    assert not service.history(trained)
    assert_chat_available(machine, model, invoke)
    assert list(begin(machine, content='确认推理'))[-1][0] == 'done'
    assert wait(service, trained, base.inference.read(sid)['run_id'])['status'] == 'succeeded'
    assert base.confirmations(sid) == [training] and not base.tasks.latest(sid)


def form(args):
    return PREFIX + json.dumps(dict(action='execute', form_id=str(uuid4()), **args.model_dump()))


def test_form_binds_admission_before_first_iteration(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    before = plans._read(sid)
    machine, model, invoke = observe(p['app'], sid)
    fit = spy_fit(p, monkeypatch)
    prepare_inputs = Mock(wraps=plans._prepare)
    monkeypatch.setattr(plans, '_prepare', prepare_inputs)
    for old, new in [(REVIEW, TRAIN), (TRAIN, TRAIN), ('取消逐步计划', TRAIN), (TRAIN, '取消逐步计划')]:
        step_plan.prepare(plans.database, sid, old)
        stream = begin(machine, content=form(args))
        _, latest = step_plan.prepare(plans.database, sid, new)
        events = list(stream)
        assert runs(p) == []
        assert [(v['status'], v['result_summary']['error']) for k, v in events if k == 'step'] == [
            ('error', 'PLAN_STEP_BOUNDARY')]
        assert events[-1][0] == 'done' and events[-1][1]['reply_status'] == 'needs_input'
        assert 'step_plan' not in events[-1][1]
        assert plans._read(sid) == before
        assert step_plan.read(plans.database, sid) == latest
        assert_idle(machine)
    assert not model.requests
    invoke.assert_not_called()
    fit.assert_not_called()
    prepare_inputs.assert_not_called()


def assert_unfinished(events, db, sid, record):
    kind, reply = events[-1]
    assert kind == 'done' and 'step_plan' not in reply, events
    assert '进入下一步' not in reply['content']
    assert step_plan.read(db, sid) == record


@pytest.mark.parametrize('kind', ['plan', 'check'])
def test_explicit_approval_rechecks_plan_before_claim_and_reject_is_not_completion(prepared, monkeypatch, kind):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    before = plans._read(sid)
    machine, model, invoke = observe(p['app'], sid)
    store = machine.store
    ref = (propose_check(p, EXECUTE, args.model_dump()) if kind == 'check' else
           card(store, sid, kind, EXECUTE, args.model_dump()))
    approve = dict(plan_id=ref, action='approve') if kind == 'plan' else dict(check_id=ref, decision='approve')
    fit = spy_fit(p, monkeypatch)
    prepare_inputs = Mock(wraps=plans._prepare)
    monkeypatch.setattr(plans, '_prepare', prepare_inputs)
    for initial in (None, REVIEW, TRAIN):
        if initial:
            step_plan.prepare(plans.database, sid, initial)
        if initial == REVIEW:
            with pytest.raises(DataError) as blocked:
                begin(machine, **approve)
            assert blocked.value.code == 'PLAN_STEP_BOUNDARY'
            assert_idle(machine)
            assert not runs(p) and plans._read(sid) == before
            assert (store.pending(sid)[1] or store.pending(sid)[0]['id']) == ref
            continue
        stream = begin(machine, **approve)
        _, record = step_plan.prepare(plans.database, sid, TRAIN)
        events = list(stream)
        assert events[-1][0] == 'error' and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY', events
        pending, = store.pending_candidates(sid)
        assert (pending['check_id'] or pending['id']) == ref
        assert plans._read(sid) == before and step_plan.read(plans.database, sid) == record
        assert_idle(machine)
    other = card(store, sid, 'plan')
    reject = (dict(plan_id=ref, action='reject', reason='拒绝此计划') if kind == 'plan'
              else dict(check_id=ref, decision='reject'))
    assert_unfinished(list(begin(machine, **reject)), plans.database, sid, record)
    remaining, = store.pending_candidates(sid)
    assert remaining['id'] == other and remaining['status'] == 'plan_check'
    assert plans._read(sid) == before and not runs(p)
    assert not model.requests
    invoke.assert_not_called()
    fit.assert_not_called()
    prepare_inputs.assert_not_called()
    assert_idle(machine)


def test_approval_cannot_borrow_replacement_after_tool_progress(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    before = plans._read(sid)
    machine, model, invoke = observe(p['app'], sid)
    ref = propose_check(p, EXECUTE, args.model_dump())
    fit = spy_fit(p, monkeypatch)
    step_plan.prepare(plans.database, sid, TRAIN)
    stream = begin(machine, check_id=ref, decision='approve')
    assert next(stream) == ('progress', dict(phase='tool', tool=EXECUTE))
    _, record = step_plan.prepare(plans.database, sid, TRAIN)
    events = list(stream)
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY', events
    assert plans._read(sid) == before and step_plan.read(plans.database, sid) == record
    assert not runs(p) and not model.requests
    fit.assert_not_called()
    assert_idle(machine)


def test_only_new_success_releases_step_and_old_receipt_stays_readable(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    db = plans.database
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    p['app'].state.agent_sessions.activate(sid)
    machine, model, invoke = observe(p['app'], sid)
    step_plan.prepare(db, sid, TRAIN)
    ref = propose_check(p, EXECUTE, args.model_dump())
    model.responses.append(ChatResult(content='本次结果已返回。', finish_reason='stop'))
    events = list(begin(machine, check_id=ref, decision='approve'))
    run, = runs(p)
    assert any(k == 'step' and v['status'] == 'ok' and v['result_summary']['run_id'] == run
               for k, v in events)
    assert events[-1][1]['step_plan']['waiting'] and step_plan.read(db, sid)['waiting']
    model.responses.append(tool('steps.change', dict(action='advance', step=2)))
    model.responses.append(ChatResult(content='查看结果。', finish_reason='stop'))
    advanced = list(begin(machine, content='下一步'))
    assert advanced[-1][0] == 'done', advanced
    assert step_plan.read(db, sid)['step'] == 1
    _, fresh = step_plan.prepare(db, sid, TRAIN)
    receipt = list(begin(machine, content=form(args)))
    assert_unfinished(receipt, db, sid, fresh)
    stream = begin(machine, content=form(args))
    _, latest = step_plan.prepare(db, sid, REVIEW)
    replay = list(stream)
    assert_unfinished(replay, db, sid, latest)
    for events in (receipt, replay):
        assert events[-1][1]['reply_status'] == 'replied'
        assert [v['result_summary']['run_id'] for k, v in events if k == 'step'] == [run]
    assert runs(p) == [run] and fit.call_count == 1


def test_receipt_claimed_by_another_request_cannot_finish_this_step(prepared, monkeypatch):
    p = prepared
    sid, plans = p['sid'], p['plans']
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(plans.database, sid, TRAIN)
    machine, model, invoke = observe(p['app'], sid)
    stream = begin(machine, content=form(args))
    result = plans.execute(sid, args)
    assert result['plan_status'] == 'succeeded'
    events = list(stream)
    assert events[0][1]['result_summary']['run_id'] == result['run_id']
    assert_unfinished(events, plans.database, sid, record)
    assert runs(p) == [result['run_id']] and fit.call_count == 1
    assert not model.requests
    invoke.assert_not_called()


def test_successful_direct_regression_still_releases_training_step(prepared):
    p = prepared
    sid, db = p['sid'], p['plans'].database
    step_plan.prepare(db, sid, TRAIN)
    machine = machine_for(p['app'], sid, ScriptedModel(ChatResult(content='已返回结果。', finish_reason='stop')))
    args = dict(preprocess_run_ids=p['runs'], target_schema_id=p['schema'],
                cv_folds=2, n_components=1, max_components=1)
    old = card(machine.store, sid, 'check', 'modeling.regress', args)
    denied = list(begin(machine, check_id=old, decision='approve'))
    assert denied[-1][1]['code'] == 'TOOL_NOT_FOUND' and not runs(p)
    assert machine.store.pending(sid)[1] == old and not step_plan.read(db, sid)['waiting']
    assert list(begin(machine, check_id=old, decision='reject'))[-1][0] == 'done'
    check = propose_check(p, 'modeling.regress', args)
    events = list(begin(machine, check_id=check, decision='approve'))
    assert len(runs(p)) == 1, events
    assert events[-1][0] == 'done' and events[-1][1]['step_plan']['waiting']
    assert step_plan.read(db, sid)['waiting']


def test_reject_actual_tool_does_not_release_training_step(prepared, monkeypatch):
    p = prepared
    sid, db = p['sid'], p['plans'].database
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(db, sid, TRAIN)
    model = ScriptedModel(tool(EXECUTE, args.model_dump()))
    machine = machine_for(p['app'], sid, model)
    events = list(begin(machine, content='确认当前回归训练方案，请执行'))
    check = next(v['check_id'] for k, v in events if k == 'human_check')
    assert step_plan.read(db, sid) == record
    events = list(begin(machine, check_id=check, decision='reject'))
    assert any(k == 'step' and v['status'] == 'rejected' for k, v in events)
    assert not machine.store.pending(sid) and len(model.requests) == 1
    assert not runs(p)
    assert_unfinished(events, db, sid, record)
    for text in ('继续', '什么是交叉验证？', '下一步'):
        model.responses.append(ChatResult(content='普通答复。', finish_reason='stop'))
        assert_unfinished(list(begin(machine, content=text)), db, sid, record)
    fit.assert_not_called()
    assert not runs(p) and p['plans']._read(sid)['digest'] == args.review_digest
    assert_idle(machine)
