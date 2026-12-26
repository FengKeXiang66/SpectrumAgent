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
    p['app'].state.agent_sessions.activate(sid)
    step_plan.wait(plans.database, sid, record)
    model = ScriptedModel(tool('steps.change', dict(action='advance', step=2)))
    events = request_events(machine_for(p['app'], sid, model), content='下一步')
    assert events[-1][0] == 'clarify' and len(model.requests) == 1, events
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

    callbacks = []

    def change(document):
        result = prepare(document)
        callbacks.append(mode)
        # Each change commits via an independent connection before the claim.
        if mode in ('cancel', 'recreate'):
            step_plan.prepare(plans.database, sid, '取消逐步计划')
        if mode in ('add', 'replace', 'recreate'):
            step_plan.prepare(plans.database, sid, ALLOW)
        if mode == 'advance':
            assert step_plan.wait(plans.database, sid, old)
            step_plan.prepare(plans.database, sid, '下一步')
        return result

    monkeypatch.setattr(plans, '_prepare', change)
    for mode in ('add', 'replace', 'cancel', 'recreate', 'advance'):
        if mode == 'recreate':
            step_plan.prepare(plans.database, sid, ALLOW)
        old = step_plan.read(plans.database, sid)
        with pytest.raises(DataError) as error:
            plans.execute(sid, args)
        assert error.value.code == 'PLAN_STEP_BOUNDARY', mode
        latest = step_plan.read(plans.database, sid)
        assert callbacks.pop() == mode and not callbacks
        assert latest != old, mode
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


def request_events(machine, **body):
    from test_a01_recheck import begin
    return list(begin(machine, **body))


def propose_check(p, name, arguments):
    """Only a real, scoped discovery round can make this numerical tool resumable."""
    model = ScriptedModel(tool('tools.enable_kit', {'kit': 'regression'}), tool(name, arguments))
    machine = machine_for(p['app'], p['sid'], model)
    before = runs(p)
    events = request_events(machine, content='请执行回归训练，先让我核对。')
    assert events[-1][0] == 'human_check', events
    assert name in {t['function']['name'] for t in model.requests[-1][1]}
    assert events[-1][1]['tool'] == name and before == runs(p)
    return events[-1][1]['check_id']


def card(store, sid, kind, name='datasets.list', arguments=None):
    calls = [dict(id='call', name=name, arguments=arguments or {})]
    if kind == 'plan':
        return store.new_round(sid, '计划', calls, 'plan_check')['id']
    row = store.new_round(sid, '人工核对', calls)
    return store.add_step(row, name, arguments or {}, 'human_check_pending', {}, 0, tool_call_id='call')['id']


def state(store, sid):
    with connect_database(store.database) as db:
        # Allow appended, finished text replies only. Compare every original
        # card and all executable calls, step results, approvals and task rows.
        rounds = db.execute("""SELECT * FROM agent_round WHERE session_id=?
            AND (calls_json <> '[]' OR status <> 'done') ORDER BY rowid""", (sid,)).fetchall()
        return (rounds,) + tuple(db.execute(f'SELECT * FROM {table} WHERE session_id=? ORDER BY rowid',
                                            (sid,)).fetchall() for table in (
            'agent_step', 'agent_plan_action', 'agent_step_plan', 'experiment_confirmation',
            'experiment_task', 'study_task', 'experiment_inference_task', 'configuration_draft',
            'experiment_dialogue', 'inference_draft'))


def local_only(events, model, invoke):
    assert [kind for kind, _ in events] == ['clarify'], events
    reply = events[0][1]
    assert reply['question'] and reply['reply_status'] == 'needs_input'
    assert 'private' not in str(events) and 'arguments' not in str(events)
    assert not model.requests
    invoke.assert_not_called()


def no_decision(events, model, invoke, text):
    if not model.requests:
        local_only(events, model, invoke)
    else:
        assert len(model.requests) == 1 and events[-1][0] == 'done', events
        assert any(m['role'] == 'user' and m['content'] == text for m in model.requests[0][0])
        assert events[-1][1]['content'] == '请指定对象。'
        invoke.assert_not_called()
    assert not any(k in ('step', 'human_check', 'plan', 'error') for k, _ in events)


def short_turn(app, sid, text):
    machine, model, invoke = observe(app, sid)
    model.responses.append(ChatResult(content='请指定对象。', finish_reason='stop'))
    events = request_events(machine, content=text)
    no_decision(events, model, invoke, text)
    return events


def reject(kind, ref):
    return dict(plan_id=ref, action='reject', reason='明确拒绝') if kind == 'plan' else dict(check_id=ref, decision='reject')


class OfflineModel(ScriptedModel):
    """Exercise the legacy offline admission path with a spy for accidental calls."""
    def __bool__(self):
        return False


def observe(app, sid, *, offline=False):
    model = OfflineModel() if offline else ScriptedModel()
    machine = machine_for(app, sid, model)
    machine.tools.invoke = Mock(wraps=machine.tools.invoke)
    return machine, model, machine.tools.invoke


@pytest.mark.parametrize('order', [('plan', 'check'), ('check', 'plan'), ('plan', 'plan'), ('check', 'check')])
def test_all_short_decisions_are_local_and_do_not_consume_cards(application, order):
    service = application.state.agent_sessions
    sid, store = service.create()['id'], service.store
    service.activate(sid)
    refs = [card(store, sid, kind) for kind in order]
    assert store.pending(sid) and len(store.pending_candidates(sid)) == 2
    before = state(store, sid)
    for text in ('确认', '请确认执行！', '好', '继续', '拒绝', '取消', '同意', '批准执行', '不要保存', '停止',
                 '是', '保存这一版', '可以执行', '先别执行'):
        events = short_turn(application, sid, text)
        if text == '确认':
            assert all(ref[:8] in str(events) for ref in refs)
        assert state(store, sid) == before
    choose = dict(plan_id=refs[1], action='approve') if order[1] == 'plan' else dict(check_id=refs[1], decision='approve')
    model = ScriptedModel(ChatResult(content='已读取。', finish_reason='stop'))
    target = machine_for(application, sid, model)
    events = request_events(target, **choose)
    if order[1] == 'check':
        # datasets.list no longer needs a human check. An old fabricated
        # check cannot stand in for one. A real numerical success follows below.
        assert events[-1][1]['code'] == 'INVALID_REQUEST', events
        assert len(store.pending_candidates(sid)) == 2
        assert request_events(target, **reject('check', refs[1]))[-1][0] == 'done'
    else:
        assert [e['tool'] for k, e in events if k == 'step' and e['status'] == 'ok'] == ['datasets.list'], events
    remaining, = store.pending_candidates(sid)
    assert (remaining['check_id'] or remaining['id']) == refs[0]
    with pytest.raises(DataError):
        machine_for(application, sid, model).message(**choose)
    assert request_events(target, **reject(order[0], refs[0]))[-1][0] == 'done'
    assert not store.pending(sid)


@pytest.mark.parametrize('kind', ['plan', 'check'])
def test_single_card_and_request_replay_cannot_authorize_a_new_card(application, kind, request):
    service = application.state.agent_sessions
    store = service.store
    if kind == 'plan':
        sid = service.create()['id']
        ref = card(store, sid, kind)
    else:
        p = request.getfixturevalue('prepared')
        sid = p['sid']
        ref = propose_check(p, EXECUTE, reviewed(p).model_dump())
    other = service.create()['id']
    card(store, other, 'plan')
    with pytest.raises(DataError):
        store.preflight(other, **({'plan_id': ref} if kind == 'plan' else {'check_id': ref}))
    service.activate(sid)
    model = ScriptedModel(ChatResult(content='已读取。', finish_reason='stop'))
    machine = machine_for(application, sid, model)
    machine.tools.invoke = Mock(wraps=machine.tools.invoke)
    before = state(store, sid)
    short_turn(application, sid, '确认')
    assert state(store, sid) == before
    body = dict(plan_id=ref, action='approve') if kind == 'plan' else dict(check_id=ref, decision='approve')
    rid = machine.tools.request_id = str(uuid4())
    result = list(SessionHistory(service).execute(sid, body, lambda _: machine, rid))
    assert any(k == 'step' and p['status'] == 'ok' for k, p in result)
    assert machine.tools.invoke.call_count == 1 and not store.pending(sid), result
    if kind == 'check':
        assert runs(p) == [read(p)['run_id']]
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
def test_delayed_short_reply_rechecks_target_at_claim(application, change, text, tmp_path):
    service = application.state.agent_sessions
    sid, store = service.create()['id'], service.store
    from test_a01_recheck import begin
    if change == 'domain':
        sid, base, _, _ = seeded(application, tmp_path)
    service.activate(sid)
    if change == 'next_check':
        calls = [dict(id=i, name='datasets.list', arguments={}) for i in ('first', 'next')]
        batch = store.new_round(sid, '两次核对', calls)
        ref = store.add_step(batch, 'datasets.list', {}, 'human_check_pending', {}, 0, tool_call_id='first')['id']
    else:
        ref = card(store, sid, 'check')
    machine, model, invoke = observe(application, sid)
    model.responses.append(ChatResult(content='请指定对象。', finish_reason='stop'))
    delayed = begin(machine, content=text)
    if change == 'domain':
        assert base.presented(sid, str(uuid4()))['can_run'] and base.confirmation(sid)
    elif change == 'next_check':
        # A single round can pause for two successive human checks.
        row, step = store.preflight(sid, check_id=ref)
        with connect_database(store.database) as db:
            db.execute('BEGIN IMMEDIATE')
            store._pending_in(db, sid, (row, step), None)
            assert db.execute("""UPDATE agent_round SET status='running'
                              WHERE id=? AND session_id=? AND status='human_check'""", (row['id'], sid)).rowcount == 1
            store._finish_step_in(db, step, 'ok', {}, 0)
            second = store.add_step_in(db, row, 'datasets.list', {}, 'human_check_pending', {}, 0, 'next')
        assert store.pending(sid)[1] == second['id'] != ref
    else:
        if change == 'replace':
            list(machine_for(application, sid, ScriptedModel()).message(check_id=ref, decision='reject'))
        card(store, sid, 'plan')
    before = state(store, sid)
    no_decision(list(delayed), model, invoke, text)
    assert state(store, sid) == before


@pytest.mark.parametrize('flow', ['experiment', 'inference', 'study'])
def test_mixed_domain_and_generic_never_delegate(application, flow, tmp_path):
    from test_experiment_inference import prepare, input_file
    from spectrumagent.experiments.schema import ExperimentConfig
    sid, base, config, _ = seeded(application, tmp_path)
    store = application.state.agent_sessions.store
    ref = card(store, sid, 'plan')
    if flow == 'experiment':
        assert base.presented(sid, str(uuid4()))['can_run']
    elif flow == 'study':
        base.study.prepare_structured(sid, str(uuid4()), dict(
            folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1))
    else:
        trained = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
        prepare(base.inference, sid, trained, input_file(tmp_path)[0])
    token = base.confirmation(sid, flow)
    assert token
    before = state(store, sid)
    for text in ('确认', '确认执行', '好', '继续', '拒绝', '取消'):
        events = short_turn(application, sid, text)
        assert state(store, sid) == before
    machine = machine_for(application, sid, ScriptedModel())
    assert request_events(machine, **reject('plan', ref))[-1][0] == 'done'
    assert base.confirmation(sid) == token and not store.pending(sid)


def test_real_experiment_and_generic_allow_chat_history_and_explicit_training(application, tmp_path):
    sid, base, _, _ = seeded(application, tmp_path)
    assert base.presented(sid, 'review')['can_run']
    store = application.state.agent_sessions.store
    card(store, sid, 'check')
    pending, token = store.pending(sid), base.confirmation(sid)
    machine, model, invoke = observe(application, sid, offline=True)
    choices = request_events(machine, content='确认执行')
    local_only(choices, model, invoke)
    assert '另有业务方案等待确认' in str(choices) and '对应卡片' in str(choices)
    assert store.pending(sid) == pending and base.confirmation(sid) == token
    assert not base.tasks.latest(sid)
    for question, calls in [('什么是光谱角？', []), ('查询历史实验结果', [tool('experiments.history_list', {})])]:
        chat = ScriptedModel(*calls, ChatResult(content='已收到查询。', finish_reason='stop'))
        events = request_events(machine_for(application, sid, chat), content=question)
        assert events[-1][0] == 'done'
        assert len(chat.requests) == 1 + len(calls)
        if calls:
            assert any(k == 'step' and p['tool'] == 'experiments.history_list' and p['status'] == 'ok'
                       for k, p in events)
        assert store.pending(sid) == pending and base.confirmation(sid) == token
    events = request_events(machine, content='确认训练')
    assert any(k == 'step' and p['tool'] == 'experiments.run' and p['status'] == 'ok' for k, p in events)
    assert wait_task(base.tasks, sid, base.tasks.latest(sid))['status'] == 'succeeded'
    assert store.pending(sid) == pending and not base.confirmation(sid)
    assert not model.requests


def test_old_ambiguous_message_stays_ambiguous_on_replay(application):
    service = application.state.agent_sessions
    sid = service.create()['id']
    card(service.store, sid, 'check')
    plan = card(service.store, sid, 'plan')
    machine, model, invoke = observe(application, sid, offline=True)
    body, rid = dict(content='确认执行'), str(uuid4())
    machine.tools.request_id = rid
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
    machine, model, invoke = observe(application, sid, offline=True)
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
    service.activate(sid)
    machine, model, invoke = observe(application, sid)
    before = state(store, sid)
    for text in ('确认', '继续'):
        short_turn(application, sid, text)
        assert state(store, sid) == before
    model.responses.append(tool('steps.change', dict(action='advance', step=2)))
    assert request_events(machine, content='继续下一项')[-1][1]['code'] == 'PLAN_BUSY'
    # Only the refused, call-free error turn may be appended.
    after = state(store, sid)
    assert after[0][:-1] == before[0] and after[1:] == before[1:]
    assert after[0][-1][3:6] == ('继续下一项', '[]', 'error')
    invoke.assert_not_called()
    machine, model, invoke = observe(application, sid, offline=True)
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
    ref = propose_check(p, EXECUTE, args.model_dump())
    fit = spy_fit(p, monkeypatch)
    _, record = step_plan.prepare(plans.database, sid, '每步确认【第一步】只审阅【第二步】执行训练')
    machine, model, invoke = observe(p['app'], sid)
    with pytest.raises(DataError) as blocked:
        request_events(machine, check_id=ref, decision='approve')
    assert blocked.value.code == 'PLAN_STEP_BOUNDARY'
    assert step_plan.read(plans.database, sid) == record
    assert not model.requests and store.pending(sid)[1] == ref
    assert not runs(p) and read(p)['review_digest'] == args.review_digest
    fit.assert_not_called()
    invoke.assert_not_called()
    step_plan.prepare(plans.database, sid, ALLOW)
    model.responses.append(ChatResult(content='已训练。', finish_reason='stop'))
    events = request_events(machine, check_id=ref, decision='approve')
    assert any(k == 'step' and r['tool'] == EXECUTE and r['status'] == 'ok' for k, r in events)
    assert fit.call_count == 1 and runs(p) == [read(p)['run_id']] and not store.pending(sid)
