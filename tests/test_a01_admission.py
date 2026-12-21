"""A01-1. Local SQLite, synthetic samples, scripted models only."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent import step_plan
from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.regression_plan import PlanExecute, PlanPatch, PlanReview
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.data import DataError
from spectrumagent.modeling.dataset import SampleTargets
from test_experiment_conversation import application, machine_for, ScriptedModel, tool, wait_task, workspace
from test_regression_plan import prepared, read, save, submit
from test_single_loop_agent import seeded


EXECUTE = 'modeling.regression_plan_execute'
ALLOW = '每步确认【第一步】执行回归训练【第二步】确认训练'


def reviewed(p):
    assert save(p)['reply_status'] == 'replied'
    assert submit(p, 'review')['reply_status'] == 'replied'
    view = read(p)
    assert view['status'] == 'reviewed'
    return PlanExecute(expected_revision=view['revision'], review_digest=view['review_digest'])


def runs(p):
    with connect_database(p['plans'].database) as db:
        return [r[0] for r in db.execute('SELECT id FROM training_run')]


def spy_fit(p, monkeypatch):
    service = p['plans'].training
    fit = Mock(wraps=service.regress)
    monkeypatch.setattr(service, 'regress', fit)
    return fit


def test_current_instruction_only_and_explicit_form_consent(prepared, monkeypatch):
    p = prepared
    plans, sid = p['plans'], p['sid']
    args = reviewed(p)
    before = plans._read(sid)
    scoped = machine_for(p['app'], sid, ScriptedModel()).tools
    call = dict(name=EXECUTE, arguments=args.model_dump())
    fit = spy_fit(p, monkeypatch)
    prepare = Mock(wraps=plans._prepare)
    monkeypatch.setattr(plans, '_prepare', prepare)
    for text in ('查询训练结果', '只保存回归训练方案', '仅审阅', '禁止开始训练', '是否可以执行训练？',
                 '只审阅，下一步再执行回归训练', '请核对参数，下步确认训练', '回归训练方案'):
        _, record = step_plan.prepare(plans.database, sid, f'每步确认【第一步】{text}【第二步】确认训练')
        with pytest.raises(DataError) as error:
            scoped.preflight_group([call])
        assert error.value.code == 'PLAN_STEP_BOUNDARY', text
        reply = submit(p, 'execute', revision=args.expected_revision, review_digest=args.review_digest)
        assert reply['reply_status'] == 'needs_input' and 'step_plan' not in reply
        assert '等待你确认后进入下一步' not in reply['content']
        assert step_plan.read(plans.database, sid) == record
        assert plans._read(sid) == before
        assert runs(p) == []
    fit.assert_not_called()
    prepare.assert_not_called()
    step_plan.wait(plans.database, sid, record)
    model = ScriptedModel()
    events = list(machine_for(p['app'], sid, model).message(content='下一步'))
    assert events[-1][0] == 'clarify' and not model.requests
    assert step_plan.read(plans.database, sid)['step'] == 1
    scoped.preflight_group([call])
    assert submit(p, 'execute', review_digest='0'*64)['reply_status'] == 'needs_input'
    assert not step_plan.read(plans.database, sid)['waiting']
    fit.assert_not_called()
    assert submit(p, 'execute', review_digest=args.review_digest)['reply_status'] == 'replied'
    assert step_plan.read(plans.database, sid)['waiting']
    assert runs(p) == [read(p)['run_id']]
    assert fit.call_count == 1


def test_plan_switch_in_prepare_rejects_even_identical_recreation(prepared, monkeypatch):
    p = prepared
    plans, sid = p['plans'], p['sid']
    args = reviewed(p)
    before = plans._read(sid)
    fit = spy_fit(p, monkeypatch)
    prepare = plans._prepare

    def change(document):
        result = prepare(document)
        # Each change commits via an independent connection before the claim.
        if mode in ('cancel', 'recreate'):
            step_plan.prepare(plans.database, sid, '取消逐步计划')
        if mode in ('add', 'replace', 'recreate'):
            step_plan.prepare(plans.database, sid, ALLOW)
        if mode == 'advance':
            step_plan.prepare(plans.database, sid, '下一步')
        return result

    monkeypatch.setattr(plans, '_prepare', change)
    for mode in ('add', 'replace', 'cancel', 'recreate', 'advance'):
        if mode == 'recreate':
            step_plan.prepare(plans.database, sid, ALLOW)
        if mode == 'advance':
            step_plan.wait(plans.database, sid, step_plan.read(plans.database, sid))
        old = step_plan.read(plans.database, sid)
        with pytest.raises(DataError) as error:
            plans.execute(sid, args)
        assert error.value.code == 'PLAN_STEP_BOUNDARY', mode
        latest = step_plan.read(plans.database, sid)
        assert latest != old
        if mode == 'recreate':
            assert old['revision'] == latest['revision'] == 1
            assert not step_plan.wait(plans.database, sid, old)
        assert plans._read(sid) == before and not runs(p)
    fit.assert_not_called()


def test_changed_input_review_or_revision_cannot_be_reported_as_claimed(prepared, monkeypatch):
    p = prepared
    plans, sid = p['plans'], p['sid']
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    step_plan.prepare(plans.database, sid, ALLOW)
    prepare = plans._prepare

    # Force a zero-row conditional update even though the review still exists.
    with connect_database(plans.database) as db:
        db.execute("""CREATE TRIGGER ignore_claim BEFORE UPDATE OF status ON agent_regression_plan
                      WHEN NEW.status='running' BEGIN SELECT RAISE(IGNORE); END""")
    with pytest.raises(DataError) as missed:
        plans.execute(sid, args)
    assert missed.value.code == 'REGRESSION_PLAN_CONFLICT'
    assert read(p)['status'] == 'reviewed' and not runs(p)
    with connect_database(plans.database) as db:
        db.execute('DROP TRIGGER ignore_claim')

    def change(document):
        monkeypatch.setattr(plans, '_prepare', prepare)
        result = prepare(document)
        if mode == 'edit':
            plans.update(sid, PlanPatch(expected_revision=1, seed=123))
        else:
            SampleTargets(plans.database).put(p['cubes'][0], p['schema'], 50. if mode == 'value' else 60.)
            if mode == 'review':
                plans.review(sid, PlanReview(expected_revision=1))
        return result

    for mode in ('value', 'review', 'edit'):
        monkeypatch.setattr(plans, '_prepare', change)
        with pytest.raises(DataError) as error:
            plans.execute(sid, args)
        assert error.value.code == ('REGRESSION_INPUT_CHANGED' if mode == 'value' else 'REGRESSION_PLAN_CONFLICT')
        if mode == 'value':
            assert read(p)['status'] == 'draft' and not read(p)['review_digest']
            plans.review(sid, PlanReview(expected_revision=1))
        if mode != 'edit':
            view = read(p)
            assert view['status'] == 'reviewed' and view['review_digest'] != args.review_digest
            args = PlanExecute(expected_revision=1, review_digest=view['review_digest'])
    assert read(p)['revision'] == 2 and read(p)['status'] == 'draft'
    fit.assert_not_called()
    assert not runs(p)


def test_no_plan_concurrent_confirmations_and_receipt_under_new_boundary(prepared, monkeypatch):
    p = prepared
    plans, sid = p['plans'], p['sid']
    args = reviewed(p)
    fit = spy_fit(p, monkeypatch)
    prepare, ready = plans._prepare, Barrier(2, timeout=30)
    snapshots = []

    def synchronize(document):
        result = prepare(document)
        snapshots.append(result[1])
        ready.wait()
        return result

    monkeypatch.setattr(plans, '_prepare', synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(plans.execute, sid, args) for _ in range(2)]
        receipts = [f.result(timeout=60) for f in futures]
    identifier = receipts[0]['run_id']
    assert receipts[1]['run_id'] == identifier and runs(p) == [identifier]
    assert all(r['plan_status'] in ('running', 'succeeded') for r in receipts)
    assert any(r['plan_status'] == 'succeeded' for r in receipts)
    assert any(fit.call_args.kwargs['_prepared_data'] is data for data in snapshots)
    _, record = step_plan.prepare(plans.database, sid, '每步确认【第一步】只审阅【第二步】确认训练')
    scoped = machine_for(p['app'], sid, ScriptedModel()).tools
    scoped.preflight_group([dict(name=EXECUTE, arguments=args.model_dump())])
    assert submit(p, 'execute', review_digest=args.review_digest)['reply_status'] == 'replied'
    assert read(p)['run_id'] == identifier and fit.call_count == 1
    assert step_plan.read(plans.database, sid) == record
    with pytest.raises(DataError):
        plans.execute(sid, PlanExecute(expected_revision=2, review_digest=args.review_digest))
    with pytest.raises(DataError):
        plans.execute(sid, PlanExecute(expected_revision=1, review_digest='0'*64))
    other = projects.Projects(plans.database).create('另一临时项目')['id']
    with projects.bind(other), pytest.raises(DataError):
        plans.execute(sid, args)
    assert runs(p) == [identifier]


def card(store, sid, kind, name='datasets.list', arguments=None):
    calls = [dict(id='call', name=name, arguments=arguments or {})]
    if kind == 'plan':
        return store.new_round(sid, '计划', calls, 'plan_check')['id']
    row = store.new_round(sid, '人工核对', calls)
    return store.add_step(row, name, arguments or {}, 'human_check_pending', {}, 0, tool_call_id='call')['id']


def state(store, sid):
    with connect_database(store.database) as db:
        return tuple(db.execute(f'SELECT * FROM {table} WHERE session_id=? ORDER BY rowid', (sid,)).fetchall()
                     for table in ('agent_round', 'agent_step', 'agent_plan_action', 'agent_step_plan',
                                   'experiment_confirmation', 'experiment_task', 'configuration_draft'))


def local_only(events, model, invoke):
    assert [kind for kind, _ in events] == ['clarify'], events
    reply = events[0][1]
    assert '卡片' in reply['question'] and reply['reply_status'] == 'needs_input'
    assert 'private' not in str(events) and 'arguments' not in str(events)
    assert not model.requests
    invoke.assert_not_called()


def observe(app, sid):
    model = ScriptedModel()
    machine = machine_for(app, sid, model)
    machine.tools.invoke = Mock(wraps=machine.tools.invoke)
    return machine, model, machine.tools.invoke


@pytest.mark.parametrize('order', [('plan', 'check'), ('check', 'plan'), ('plan', 'plan'), ('check', 'check')])
def test_all_short_decisions_are_local_and_do_not_consume_cards(application, order):
    service = application.state.agent_sessions
    sid, store = service.create()['id'], service.store
    refs = [card(store, sid, kind) for kind in order]
    assert store.pending(sid) and len(store.pending_candidates(sid)) == 2
    before = state(store, sid)
    for text in ('确认', '请确认执行！', '好', '继续', '拒绝', '取消', '同意', '批准执行', '不要保存', '停止',
                 '是', '保存这一版', '可以执行', '先别执行'):
        machine, model, invoke = observe(application, sid)
        local_only(list(machine.message(content=text)), model, invoke)
        assert state(store, sid) == before
    choose = dict(plan_id=refs[1], action='approve') if order[1] == 'plan' else dict(check_id=refs[1], decision='approve')
    model = ScriptedModel(ChatResult(content='已读取。', finish_reason='stop'))
    events = list(machine_for(application, sid, model).message(**choose))
    assert [e['tool'] for k, e in events if k == 'step' and e['status'] == 'ok'] == ['datasets.list']
    remaining, = store.pending_candidates(sid)
    assert (remaining['check_id'] or remaining['id']) == refs[0]
    with pytest.raises(DataError):
        machine_for(application, sid, model).message(**choose)
    assert list(machine_for(application, sid, model).message(content='拒绝'))[-1][0] == 'done'
    assert not store.pending(sid)


@pytest.mark.parametrize('kind', ['plan', 'check'])
def test_single_card_and_request_replay_cannot_authorize_a_new_card(application, kind):
    service = application.state.agent_sessions
    store, sid = service.store, service.create()['id']
    ref = card(store, sid, kind)
    other = service.create()['id']
    card(store, other, 'plan')
    with pytest.raises(DataError):
        store.preflight(other, **({'plan_id': ref} if kind == 'plan' else {'check_id': ref}))
    model = ScriptedModel(ChatResult(content='已读取。', finish_reason='stop'))
    machine = machine_for(application, sid, model)
    machine.tools.invoke = Mock(wraps=machine.tools.invoke)
    rid, body = str(uuid4()), dict(content='确认')
    result = list(SessionHistory(service).execute(sid, body, lambda _: machine, rid))
    assert any(k == 'step' and p['status'] == 'ok' for k, p in result)
    assert machine.tools.invoke.call_count == 1 and not store.pending(sid)
    card(store, sid, kind)
    before = state(store, sid)
    never = Mock(side_effect=AssertionError('Replay cannot start another machine'))
    assert list(SessionHistory(service).execute(sid, body, never, rid)) == [e for e in result if e[0] != 'progress']
    never.assert_not_called()
    assert state(store, sid) == before and store.pending(other)
    with pytest.raises(DataError) as conflict:
        SessionHistory(service).execute(sid, dict(content='拒绝'), never, rid)
    assert conflict.value.code == 'REQUEST_ID_CONFLICT'


@pytest.mark.parametrize('change', ['add', 'replace', 'domain', 'next_check'])
@pytest.mark.parametrize('text', ['确认执行', '取消'])
def test_delayed_short_reply_rechecks_target_at_claim(application, change, text):
    service = application.state.agent_sessions
    sid, store = service.create()['id'], service.store
    ref = card(store, sid, 'check')
    machine, model, invoke = observe(application, sid)
    delayed = machine.message(content=text)
    if change == 'domain':
        with connect_database(store.database) as db:
            application.state.agent_tools.experiment_dialogue.set_confirmation(db, sid, 'inference', 3, 'other')
    elif change == 'next_check':
        # A single round can pause for two successive human checks.
        row, step = store.preflight(sid, check_id=ref)
        store.claim(row['id'])
        store.finish_step(step, 'ok', {}, 0)
        store.add_step(row, 'datasets.list', {}, 'human_check_pending', {}, 0, tool_call_id='next')
    else:
        if change == 'replace':
            list(machine_for(application, sid, ScriptedModel()).message(check_id=ref, decision='reject'))
        card(store, sid, 'plan')
    before = state(store, sid)
    local_only(list(delayed), model, invoke)
    assert state(store, sid) == before


@pytest.mark.parametrize('flow', ['experiment', 'inference', 'study'])
def test_mixed_domain_and_generic_never_delegate(application, flow):
    service = application.state.agent_sessions
    base = application.state.agent_tools.experiment_dialogue
    sid, store = service.create()['id'], service.store
    ref = card(store, sid, 'plan')
    with connect_database(store.database) as db:
        base.set_confirmation(db, sid, flow, 7, 'private')
    before = state(store, sid)
    for text in ('确认', '确认执行', '好', '继续', '拒绝', '取消'):
        machine, model, invoke = observe(application, sid)
        local_only(list(machine.message(content=text)), model, invoke)
        assert state(store, sid) == before
    assert list(machine.message(plan_id=ref, action='reject', reason='取消本计划'))[-1][0] == 'done'
    assert base.confirmation(sid) == (flow, 7, 'private') and not store.pending(sid)


def test_real_experiment_and_generic_allow_chat_history_and_explicit_training(application, tmp_path):
    sid, base, _, _ = seeded(application, tmp_path)
    assert base.presented(sid, 'review')['can_run']
    store = application.state.agent_sessions.store
    card(store, sid, 'check')
    pending, token = store.pending(sid), base.confirmation(sid)
    machine, model, invoke = observe(application, sid)
    local_only(list(machine.message(content='确认执行')), model, invoke)
    assert not base.tasks.latest(sid)
    for question, calls in [('什么是光谱角？', []), ('查询历史实验结果', [tool('experiments.history_list', {})])]:
        chat = ScriptedModel(*calls, ChatResult(content='已收到查询。', finish_reason='stop'))
        events = list(machine_for(application, sid, chat).message(content=question))
        assert events[-1][0] == 'done'
        assert len(chat.requests) == 1 + len(calls)
        if calls:
            assert any(k == 'step' and p['tool'] == 'experiments.history_list' and p['status'] == 'ok'
                       for k, p in events)
        assert store.pending(sid) == pending and base.confirmation(sid) == token
    events = list(machine.message(content='确认训练'))
    assert any(k == 'step' and p['tool'] == 'experiments.run' and p['status'] == 'ok' for k, p in events)
    assert wait_task(base.tasks, sid, base.tasks.latest(sid))['status'] == 'succeeded'
    assert store.pending(sid) == pending and not base.confirmation(sid)
    assert not model.requests


def test_old_ambiguous_message_stays_ambiguous_on_replay(application):
    service = application.state.agent_sessions
    sid = service.create()['id']
    card(service.store, sid, 'check')
    plan = card(service.store, sid, 'plan')
    machine, model, invoke = observe(application, sid)
    body, rid = dict(content='确认执行'), str(uuid4())
    events = list(SessionHistory(service).execute(sid, body, lambda _: machine, rid))
    local_only(events, model, invoke)
    list(machine.message(plan_id=plan, action='reject', reason='取消计划'))
    before = state(service.store, sid)
    assert len(service.store.pending_candidates(sid)) == 1
    never = Mock(side_effect=AssertionError('Old approval was reused'))
    assert list(SessionHistory(service).execute(sid, body, never, rid)) == events
    never.assert_not_called()
    assert state(service.store, sid) == before


def test_domain_short_reply_cannot_take_later_card_or_replacement_preview(application, tmp_path):
    sid, base, _, _ = seeded(application, tmp_path)
    assert base.presented(sid, 'first')['can_run']
    machine, model, invoke = observe(application, sid)
    pending = machine.message(content='确认执行')
    plan = card(machine.store, sid, 'plan')
    before = state(machine.store, sid)
    local_only(list(pending), model, invoke)
    assert state(machine.store, sid) == before and not base.tasks.latest(sid)
    list(machine.message(plan_id=plan, action='reject', reason='取消计划'))
    spec = dict(folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1)
    base.study.prepare_structured(sid, 'preview-1', spec)
    original = base.confirmation(sid)
    pending = machine.message(content='确认探索性寻优')
    base.study.cancel_preview(sid)
    base.study.prepare_structured(sid, 'preview-2', spec)
    replacement = base.confirmation(sid)
    assert original[:2] == replacement[:2] and original != replacement
    local_only(list(pending), model, invoke)
    with pytest.raises(DataError) as stale:
        base.study.submit(sid, 'accept', '确认探索性寻优', confirmation=original)
    assert stale.value.code == 'STUDY_CONFIRMATION_REQUIRED'
    assert base.confirmation(sid) == replacement and not base.study.latest(sid)


def test_blocked_card_and_step_continuation_do_not_fall_through(application):
    service = application.state.agent_sessions
    sid, store = service.create()['id'], service.store
    _, record = step_plan.prepare(store.database, sid, ALLOW)
    step_plan.wait(store.database, sid, record)
    card(store, sid, 'check')
    machine, model, invoke = observe(application, sid)
    before = state(store, sid)
    for text in ('确认', '继续'):
        local_only(list(machine.message(content=text)), model, invoke)
        assert state(store, sid) == before
    blocked = card(store, sid, 'plan', 'workspace.save_annotation', {'cube_id': 'private'})
    before = state(store, sid)
    local_only(list(machine.message(content='确认执行')), model, invoke)
    with pytest.raises(DataError) as error:
        machine.message(plan_id=blocked, action='approve')
    assert error.value.code == 'PROJECT_RECONFIRM_REQUIRED'
    assert state(store, sid) == before


def test_regression_check_revalidates_step_and_deduplicates_review(prepared, monkeypatch):
    p = prepared
    plans, sid = p['plans'], p['sid']
    args = reviewed(p)
    store = p['app'].state.agent_sessions.store
    ref = card(store, sid, 'check', EXECUTE, args.model_dump())
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(plans.database, sid, '每步确认【第一步】只审阅【第二步】执行训练')
    machine, model, invoke = observe(p['app'], sid)
    events = list(machine.message(check_id=ref, decision='approve'))
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    assert step_plan.read(plans.database, sid) == record
    assert not model.requests and store.pending(sid)[1] == ref
    assert not runs(p) and read(p)['review_digest'] == args.review_digest
    fit.assert_not_called()
    invoke.assert_not_called()
    step_plan.prepare(plans.database, sid, ALLOW)
    model.responses.append(ChatResult(content='已训练。', finish_reason='stop'))
    events = list(machine.message(content='确认执行'))
    assert any(k == 'step' and r['tool'] == EXECUTE and r['status'] == 'ok' for k, r in events)
    assert fit.call_count == 1 and runs(p) == [read(p)['run_id']] and not store.pending(sid)
