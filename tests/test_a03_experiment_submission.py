"""A03-2. Local claims and real asynchronous receipts on synthetic NPZ."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent import projects
from spectrumagent.agent import step_plan
from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.experiments import study, tasks
from test_a01_admission import card, observe
from test_a01_recheck import assert_idle, begin
from test_experiment_conversation import workspace
from test_experiment_study import grouped_draft

SPEC = dict(folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1)
ACTION = {'experiment': '执行训练', 'study': '启动寻优'}
TEXT = {'experiment': '确认训练', 'study': '确认寻优'}
MODULE = {'experiment': tasks, 'study': study}


@pytest.fixture
def application(workspace):
    # The conversation fixture waits only for success, failure or cancellation.
    # This suite also exercises startup recovery while a worker is paused.
    app = create_app(workspace, EngineIdentity())
    yield app
    d = app.state.agent_tools.experiment_dialogue
    assert not d.service.lock.locked()
    assert not d.study.active
    assert all(row['status'] in tasks.TERMINAL for row in d.tasks.rows.values())
    with connect_database(d.database) as db:
        for table in ('agent_round', 'agent_session_request', 'experiment_task', 'study_task'):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE status IN ('running', 'queued')").fetchone()


def prepare(app, path, flow, *, offline=False):
    d, sid, *_ = grouped_draft(app, path)
    if flow == 'experiment':
        assert d.presented(sid, str(uuid4()))['can_run']
        target = d.confirmation(sid, flow)
        button = dict(kind='experiment_confirm', revision=target[1], review_token=target[2])
    else:
        d.study.prepare_structured(sid, str(uuid4()), SPEC)
        target = d.confirmation(sid, flow)
        button = dict(kind='study_confirm', study_preview_id=target[2])
    m, model, invoke = observe(app, sid, offline=offline)
    return d, sid, m, target, dict(ui_action=button)


def plan(d, sid, command):
    return step_plan.prepare(d.database, sid, f'每步确认【第一步】{command}【第二步】报告结果')[1]


def task_rows(d, sid):
    with connect_database(d.database) as db:
        return db.execute("""SELECT task_id,status FROM experiment_task WHERE session_id=?
            UNION ALL SELECT study_id,status FROM study_task WHERE session_id=?""", (sid, sid)).fetchall()


def settled(d, sid):
    deadline = monotonic() + 30
    while d.service.lock.locked() and monotonic() < deadline:
        sleep(.02)
    assert d.service.lock.acquire(blocking=False)
    d.service.lock.release()
    assert not d.tasks.active(sid) and not d.study.has_active(sid)
    row, = task_rows(d, sid)
    return row


def no_write(d, sid, m, target, expected, files):
    assert not task_rows(d, sid)
    assert not d.service.lock.locked()
    assert d.confirmation(sid, target[0]) == target
    assert step_plan.read(d.database, sid) == expected
    assert set(d.service.root.rglob('*')) == files
    assert not m.llm.requests and not m.tools.invoke.called
    assert_idle(m)


@pytest.mark.parametrize('flow', ACTION)
def test_online_text_cannot_consume_valid_review(application, tmp_path, flow):
    d, sid, machine, target, _ = prepare(application, tmp_path, flow)
    assert target
    machine.llm.responses.append(ChatResult(content='请在核对卡操作。', finish_reason='stop'))
    events = list(begin(machine, content=TEXT[flow]))
    assert events[-1][0] in ('done', 'clarify'), events
    assert not task_rows(d, sid) and d.confirmation(sid, flow) == target
    assert not machine.tools.invoke.called
    assert_idle(machine)


@pytest.mark.parametrize('flow', ACTION)
def test_directives(flow):
    allow = (['正式训练', '执行训练', '确认训练', '开始训练', '训练并测试', '请现在按当前方案执行训练。']
             if flow == 'experiment' else
             ['发起寻优', '执行寻优', '启动寻优', '开始寻优', '运行寻优', '发起寻优，实物评分，一图一物，折数3，潜变量1-2。'])
    def record(title):
        return dict(document=dict(steps=[title, ACTION[flow]]), step=0, waiting=False)
    for title in allow:
        assert step_plan.execution_step(record(title)) == flow
        step_plan.validate_execution(record(title), flow)
    for title in ['禁止{}', '先不要{}', '“{}”是什么意思', '稍后{}', '如何{}', '{}吗', '{}？',
                  '如果审阅通过，{}', '{}，等我确认', '查看{}结果', '仅审阅', '准备{}的预览', '取消{}']:
        with pytest.raises(DataError) as error:
            step_plan.validate_execution(record(title.format(ACTION[flow])), flow)
        assert error.value.code == 'PLAN_STEP_BOUNDARY'


@pytest.mark.parametrize('flow', ACTION)
@pytest.mark.parametrize('button', [False, True])
def test_negative_review_cross_action_and_waiting(application, tmp_path, monkeypatch, flow, button):
    d, sid, m, target, action = prepare(application, tmp_path, flow, offline=not button)
    files = set(d.service.root.rglob('*'))
    start = Mock(side_effect=AssertionError('no thread'))
    monkeypatch.setattr(MODULE[flow], 'Thread', start)
    for title in ['禁止' + ACTION[flow], '仅审阅，准备预览', '是否可以' + ACTION[flow] + '？',
                  '如果条件满足，' + ACTION[flow], '下一步' + ACTION[flow],
                  ACTION['experiment' if flow == 'study' else 'study'], ACTION[flow]]:
        expected = plan(d, sid, title)
        if title == ACTION[flow]:
            assert step_plan.wait(d.database, sid, expected)
            expected['waiting'] = True
        events = list(begin(m, **(action if button else dict(content=TEXT[flow]))))
        assert events[-1][0] == 'clarify' and events[-1][1]['reply_status'] == 'needs_input', events
        assert not step_plan.permission(expected, flow).allowed
        no_write(d, sid, m, target, expected, files)
    start.assert_not_called()


@pytest.mark.parametrize('flow', ACTION)
@pytest.mark.parametrize('when', ['accepted', 'claim'])
@pytest.mark.parametrize('change', ['recreate', 'add', 'remove', 'advance', 'waiting', 'switch', 'archive'])
def test_deferred_and_transaction_interleaving(application, tmp_path, monkeypatch, flow, when, change):
    d, sid, m, target, action = prepare(application, tmp_path, flow, offline=when == 'claim')
    service = projects.Projects(d.database)
    current = projects.session_project(d.database, sid)
    other = service.create('临时项目')['id']
    original = plan(d, sid, ACTION[flow]) if change != 'add' else None
    files = set(d.service.root.rglob('*'))
    stream = begin(m, **(action if when == 'accepted' else dict(content=TEXT[flow])))
    changed = []

    def alter():
        if change in ('remove', 'recreate'):
            step_plan.prepare(d.database, sid, '取消逐步计划')
        if change in ('add', 'recreate'):
            plan(d, sid, ACTION[flow])
        if change in ('advance', 'waiting'):
            step_plan.wait(d.database, sid, original)
        if change == 'advance':
            step_plan.prepare(d.database, sid, '下一步')
        if change == 'switch':
            service.select(other)
        if change == 'archive':
            with connect_database(d.database) as db:
                db.execute("INSERT INTO agent_session_archive VALUES(?, 'fixture')", (sid,))
        changed.append(step_plan.read(d.database, sid))

    @contextmanager
    def traced(*args, **kwargs):
        with connect_database(*args, **kwargs) as db:
            def interleave(sql):
                if sql.strip().upper() == 'BEGIN IMMEDIATE' and not changed:
                    alter()
            db.set_trace_callback(interleave)
            yield db

    try:
        if when == 'accepted':
            alter()
        else:
            monkeypatch.setattr(MODULE[flow], 'connect_database', traced)
        events = list(stream)
    finally:
        service.select(current)
    expected, = changed
    if change == 'recreate':
        assert original['revision'] == expected['revision']
        assert original['document']['plan_id'] != expected['document']['plan_id']
    if change in ('switch', 'archive'):
        assert events[-1][0] in ('error', 'clarify')
    else:
        assert events[-1][1]['code'] == 'PLAN_STEP_BOUNDARY'
    no_write(d, sid, m, target, expected, files)


@pytest.mark.parametrize('flow', ACTION)
@pytest.mark.parametrize('button', [False, True])
@pytest.mark.parametrize('planned', [False, True])
def test_success_history_and_old_receipts(application, tmp_path, flow, button, planned):
    d, sid, m, target, action = prepare(application, tmp_path, flow, offline=True)
    expected = plan(d, sid, ACTION[flow]) if planned else None
    history = SessionHistory(m.tools.service)
    rid = str(uuid4())
    body = action if button else dict(content=TEXT[flow])
    stream = history.execute(sid, body, lambda _: m, rid)
    with pytest.raises(DataError) as busy:
        begin(m, **body)
    assert busy.value.code == 'SESSION_BUSY'
    events = list(stream)
    assert events[-1][0] == 'done' and 'step_plan' not in events[-1][1]
    identifier, status = settled(d, sid)
    assert status == 'succeeded' and not d.confirmation(sid, flow)
    assert step_plan.read(d.database, sid) == (dict(expected, waiting=True) if planned else None)
    fresh = plan(d, sid, '只审阅')
    never = Mock(side_effect=AssertionError('replayed request executed'))
    assert list(history.execute(sid, body, never, rid)) == [e for e in events if e[0] != 'progress']
    with pytest.raises(DataError) as conflict:
        history.execute(sid, dict(content='不同请求'), never, rid)
    assert conflict.value.code == 'REQUEST_ID_CONFLICT'
    never.assert_not_called()
    previous = list(begin(m, **action))
    if flow == 'experiment':
        assert previous[-1][0] == 'done'
        assert [p['result_summary']['experiment_task_id'] for k, p in previous if k == 'step'] == [identifier]
    else:
        assert previous[-1][0] == 'clarify'
    query = list(begin(m, content=TEXT[flow]))
    if flow == 'experiment':
        assert [p['result_summary']['experiment_task_id'] for k, p in query if k == 'step'] == [identifier]
        reopened = tasks.ExperimentTasks(d).view(sid, identifier)
        assert '_review_turn' not in reopened and '_project' not in reopened
    else:
        assert query[-1][0] == 'clarify' and identifier == target[2]
        reopened = study.StudyService(d).status(sid, identifier)
    assert reopened['status'] == 'succeeded'
    assert task_rows(d, sid) == [(identifier, status)]
    assert step_plan.read(d.database, sid) == fresh
    assert_idle(m)
    assert not m.llm.requests and not m.tools.invoke.called


@pytest.mark.parametrize('flow', ACTION)
@pytest.mark.parametrize('outcome', ['success', 'replace', 'switch', 'failure', 'cancel', 'interrupt'])
def test_completion_belongs_to_one_live_task(application, tmp_path, monkeypatch, flow, outcome):
    d, sid, m, target, action = prepare(application, tmp_path, flow)
    service = projects.Projects(d.database)
    current = projects.session_project(d.database, sid)
    other = service.create('切换目标')['id']
    expected = plan(d, sid, ACTION[flow])
    entered, release = Event(), Event()
    obj, method = (d, 'run_confirmed') if flow == 'experiment' else (study, 'evaluate')
    original = getattr(obj, method)

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(40)
        if outcome == 'failure':
            raise DataError('TEST_FAILURE', '合成失败')
        return original(*args, **kwargs)

    spy = Mock(side_effect=paused)
    monkeypatch.setattr(obj, method, spy)
    try:
        events = list(begin(m, **action))
        assert entered.wait(15)
        assert 'step_plan' not in events[-1][1] and '进入下一步' not in str(events)
        assert step_plan.read(d.database, sid) == expected
        (identifier, status), = task_rows(d, sid)
        assert status in ('queued', 'running')
        if outcome == 'replace':
            expected = plan(d, sid, ACTION[flow])
        if outcome == 'switch':
            service.select(other)
        if outcome == 'cancel':
            (d.tasks if flow == 'experiment' else d.study).cancel(sid, identifier)
        if outcome == 'interrupt':
            # Simulate the startup writer settling the task before a late callback.
            from spectrumagent import execution_owner
            fresh = tasks.ExperimentTasks(d) if flow == 'experiment' else study.StudyService(d)
            fresh.recover()
            assert task_rows(d, sid)[0][1] in ('running', 'queued')
            with monkeypatch.context() as restart:
                restart.setattr(tasks if flow == 'experiment' else execution_owner, 'may_be_active', lambda _: False)
                fresh.recover()
            assert task_rows(d, sid) == [(identifier, 'interrupted')]
    finally:
        release.set()
    try:
        status = {'failure': 'failed', 'interrupt': 'interrupted', 'cancel': 'cancelled'}.get(outcome, 'succeeded')
        assert settled(d, sid) == (identifier, status)
    finally:
        service.select(current)
    if flow == 'study':
        assert study.StudyService(d).status(sid, identifier)['status'] == status
    else:
        assert tasks.ExperimentTasks(d).view(sid, identifier)['status'] == status
    if outcome in ('success', 'switch'):
        expected['waiting'] = True
    assert step_plan.read(d.database, sid) == expected
    if outcome in ('failure', 'interrupt', 'cancel'):
        for _ in range(2):
            m.llm.responses.append(ChatResult(content='请先核对原任务。', finish_reason='stop'))
            events = list(begin(m, content='下一步'))
            assert 'step_plan' not in events[-1][1] and step_plan.read(d.database, sid) == expected
        assert task_rows(d, sid) == [(identifier, status)]
    spy.assert_called_once()
    assert_idle(m)


@pytest.mark.parametrize('flow', ACTION)
def test_two_independent_services_race_one_review(application, tmp_path, monkeypatch, flow):
    d, sid, m, target, _ = prepare(application, tmp_path, flow)
    expected = plan(d, sid, ACTION[flow])
    if flow == 'experiment':
        services = [d.tasks, tasks.ExperimentTasks(d)]
        obj, name = d, 'run_confirmed'
    else:
        services = [d.study, study.StudyService(d)]
        obj, name = study, 'evaluate'
    compute = Mock(wraps=getattr(obj, name))
    monkeypatch.setattr(obj, name, compute)
    barrier = Barrier(2)
    def submit(service):
        barrier.wait(15)
        try:
            if flow == 'experiment':
                return service.submit_action(sid, 'approved', revision=target[1], review_token=target[2])['task_id']
            return service.submit_action(sid, 'approved', target[2])['study_id']
        except DataError as error:
            assert error.code in ('EXPERIMENT_DRAFT_CONFLICT', 'EXPERIMENT_BUSY', 'EXPERIMENT_CONFIRMATION_REQUIRED', 'STUDY_CONFIRMATION_REQUIRED')
            return None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, services))
    assert results.count(None) == 1
    identifier, status = settled(d, sid)
    assert identifier in results and status == 'succeeded'
    compute.assert_called_once()
    # Standalone submissions have no authority to complete a chat instruction.
    assert step_plan.read(d.database, sid) == expected
    assert not d.confirmation(sid, flow)
    assert_idle(m)


@pytest.mark.parametrize('flow', ACTION)
def test_only_explicit_confirmation_can_choose_between_cards(application, tmp_path, flow):
    d, sid, m, target, action = prepare(application, tmp_path, flow, offline=True)
    expected = plan(d, sid, ACTION[flow])
    other = card(m.store, sid, 'plan')
    files = set(d.service.root.rglob('*'))
    for text in ('确认', '确认执行'):
        assert list(begin(m, content=text))[-1][0] == 'clarify'
        no_write(d, sid, m, target, expected, files)
    assert list(begin(m, **action))[-1][0] == 'done'
    assert settled(d, sid)[1] == 'succeeded'
    assert step_plan.read(d.database, sid) == dict(expected, waiting=True)
    assert m.store.pending(sid)[0]['id'] == other
    assert_idle(m)


@pytest.mark.parametrize('flow', ACTION)
def test_replaced_target_and_missing_button_reference(application, tmp_path, flow):
    d, sid, m, target, action = prepare(application, tmp_path, flow)
    expected = plan(d, sid, ACTION[flow])
    if flow == 'experiment':
        action = dict(ui_action=dict(kind='experiment_confirm'))
    pending = begin(m, **action)
    if flow == 'experiment':
        assert d.presented(sid, str(uuid4()))['can_run']
    else:
        assert d.study.cancel_preview(sid)
        d.study.prepare_structured(sid, str(uuid4()), SPEC)
    changed = d.confirmation(sid, flow)
    assert changed[2] != target[2]
    files = set(d.service.root.rglob('*'))
    assert list(pending)[-1][0] in ('error', 'clarify')
    no_write(d, sid, m, changed, expected, files)
    if flow == 'experiment':
        assert list(begin(m, **action))[-1][1]['code'] == 'EXPERIMENT_CONFIRMATION_REQUIRED'
        no_write(d, sid, m, changed, expected, files)
        exact = dict(kind='experiment_confirm', revision=changed[1], review_token=changed[2])
        assert list(begin(m, ui_action=exact))[-1][0] == 'done'
        assert settled(d, sid)[1] == 'succeeded'


def test_exploratory_text_and_preview_ownership(application, tmp_path):
    d, sid, *_ = grouped_draft(application, tmp_path)
    d.update(sid, DraftUpdate(expected_revision=1, train={'kind': 'npz', 'groups_key': None}))
    d.study.prepare_structured(sid, str(uuid4()), SPEC)
    target = d.confirmation(sid, 'study')
    expected = plan(d, sid, '执行寻优')
    m, *_ = observe(application, sid, offline=True)
    files = set(d.service.root.rglob('*'))
    for text in ('确认执行', '确认寻优'):
        assert '确认探索性寻优' in list(begin(m, content=text))[-1][1]['question']
        no_write(d, sid, m, target, expected, files)
    assert list(begin(m, content='确认探索性寻优'))[-1][0] == 'done'
    assert settled(d, sid) == (target[2], 'succeeded')
    assert step_plan.read(d.database, sid) == dict(expected, waiting=True)
    assert_idle(m)


def test_unindexed_study_preview_is_not_reclaimed(application, tmp_path):
    d, sid, m, target, action = prepare(application, tmp_path, 'study')
    files = set(d.service.root.rglob('*'))
    pending = begin(m, **action)
    with connect_database(d.database) as db:
        db.execute("DELETE FROM project_resource WHERE kind='study' AND resource_id=?", (target[2],))
    assert list(pending)[-1][0] == 'clarify'
    with connect_database(d.database) as db:
        assert not projects.owned(db, 'study', target[2])
    no_write(d, sid, m, target, None, files)


@pytest.mark.parametrize('flow', ACTION)
def test_cancelled_request_at_claim_releases_reservation(application, tmp_path, monkeypatch, flow):
    d, sid, m, target, action = prepare(application, tmp_path, flow)
    expected = plan(d, sid, ACTION[flow])
    files = set(d.service.root.rglob('*'))
    pending = begin(m, **action)
    @contextmanager
    def traced(*args, **kwargs):
        with connect_database(*args, **kwargs) as db:
            db.set_trace_callback(lambda sql: m.control.cancel() if sql == 'BEGIN IMMEDIATE' else None)
            yield db
    monkeypatch.setattr(MODULE[flow], 'connect_database', traced)
    events = list(pending)
    assert events[-1][1]['code'] == 'REQUEST_INTERRUPTED'
    no_write(d, sid, m, target, expected, files)


@pytest.mark.parametrize('flow', ACTION)
def test_disconnect_after_acceptance_never_resubmits(application, tmp_path, flow):
    d, sid, m, target, action = prepare(application, tmp_path, flow)
    history = SessionHistory(m.tools.service)
    rid = str(uuid4())
    pending = history.execute(sid, action, lambda _: m, rid)
    for kind, payload in pending:
        if kind == 'step':
            break
    assert kind == 'step' and payload['status'] == 'ok'
    pending.close()
    row = settled(d, sid)
    assert row[1] == 'succeeded'
    expected = plan(d, sid, ACTION[flow])
    replay = list(history.execute(sid, action, lambda _: pytest.fail('resubmitted'), rid))
    if flow == 'experiment':
        assert replay[0][1]['result_summary']['experiment_task_id'] == row[0]
        assert replay[0][1]['result_summary']['status'] == 'succeeded'
    else:
        assert replay[-1][1]['code'] == 'REQUEST_INTERRUPTED'
    assert task_rows(d, sid) == [row] and step_plan.read(d.database, sid) == expected
    assert_idle(m)


def test_study_start_failure_persists_failed_receipt(application, tmp_path, monkeypatch):
    d, sid, m, target, action = prepare(application, tmp_path, 'study')
    expected = plan(d, sid, '运行寻优')
    monkeypatch.setattr(study, 'Thread', Mock(side_effect=RuntimeError('fixture')))
    assert list(begin(m, **action))[-1][0] == 'error'
    assert settled(d, sid) == (target[2], 'failed')
    assert study.StudyService(d).status(sid, target[2])['status'] == 'failed'
    assert step_plan.read(d.database, sid) == expected
    assert_idle(m)


def test_study_unpublished_terminal_is_not_success(application, tmp_path, monkeypatch):
    d, sid, m, target, action = prepare(application, tmp_path, 'study')
    expected = plan(d, sid, '发起寻优')
    write = study.write_json
    def fail_once(path, document):
        if path.name == 'status.json' and document['status'] == 'succeeded':
            raise OSError('fixture')
        return write(path, document)
    monkeypatch.setattr(study, 'write_json', fail_once)
    list(begin(m, **action))
    assert settled(d, sid) == (target[2], 'interrupted')
    assert d.study.status(sid, target[2])['status'] == 'interrupted'
    assert step_plan.read(d.database, sid) == expected
    assert_idle(m)


@pytest.mark.parametrize('flow', ACTION)
def test_bound_chat_answer_does_not_finish_execution(application, tmp_path, flow):
    d, sid, m, target, action = prepare(application, tmp_path, flow)
    for title, waiting in [(ACTION[flow], False), ('解释光谱角', True)]:
        expected = plan(d, sid, title)
        answer = ChatResult(content='光谱角比较两条光谱的方向。', finish_reason='stop')
        m.llm.responses.append(answer)
        aside = list(begin(m, content='什么是光谱角？'))
        assert aside[-1][0] == 'done' and step_plan.read(d.database, sid) == expected
        m.llm.responses.append(answer)
        events = list(begin(m, content=title if waiting else '再解释一次光谱角。'))
        assert events[-1][0] == 'done'
        assert ('step_plan' in events[-1][1]) == waiting
        assert step_plan.read(d.database, sid) == dict(expected, waiting=waiting)
        assert d.confirmation(sid, flow) == target and not task_rows(d, sid)
    assert_idle(m)


@pytest.mark.parametrize('flow', ACTION)
def test_bound_interrupted_request_cannot_submit(application, tmp_path, flow):
    d, sid, m, target, action = prepare(application, tmp_path, flow)
    expected = plan(d, sid, ACTION[flow])
    files = set(d.service.root.rglob('*'))
    stream = begin(m, **action)
    # Equivalent to closing an old lease during startup, with its iterator delayed.
    SessionHistory(m.tools.service).finish(sid, m.request_id, 'interrupted', False)
    assert list(stream)[-1][0] in ('error', 'clarify')
    no_write(d, sid, m, target, expected, files)


@pytest.mark.parametrize('flow', ACTION)
def test_bound_legacy_work_scope(application, tmp_path, monkeypatch, flow):
    from spectrumagent.agent.state import AgentStore
    from test_data_intake import source

    d = application.state.agent_tools.experiment_dialogue
    images, _ = source(tmp_path, 1)
    member = str(application.state.dataset_registry.import_path(str(images)).datasets[0].id)
    base = AgentStore(d.database).create_session()['id']
    legacy = str(uuid4())
    with connect_database(d.database) as db:
        db.execute("""INSERT INTO agent_session(id,title,skill_version_id,created_at,updated_at,project_id)
            SELECT ?,title,skill_version_id,created_at,updated_at,project_id FROM agent_session WHERE id=?""",
            (legacy, base))
        db.execute("""INSERT INTO agent_session_scope
            (session_id,scope_kind,dataset_version_ref,version_content_hash,member_count)
            VALUES (?,'dataset_version',?,?,1)""", (legacy, str(uuid4()), 'a' * 64))
        db.execute('INSERT INTO agent_session_member VALUES(?,1,?,?)', (legacy, member, 'b' * 64))
    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, 'create_session', lambda self: {'id': legacy})
        d, sid, m, target, action = prepare(application, tmp_path, flow)
    assert m.tools.work and sid == legacy
    expected = plan(d, sid, ACTION[flow])
    assert list(begin(m, **action))[-1][0] == 'done'
    assert settled(d, sid)[1] == 'succeeded'
    assert step_plan.read(d.database, sid) == dict(expected, waiting=True)
    assert_idle(m)


def test_bound_old_training_receipt_needs_exact_review(application, tmp_path):
    d, sid, m, target, action = prepare(application, tmp_path, 'experiment', offline=True)
    assert list(begin(m, **action))[-1][0] == 'done'
    identifier, status = settled(d, sid)
    assert status == 'succeeded'
    expected = plan(d, sid, '正式训练')
    with connect_database(d.database) as db:
        db.execute('UPDATE experiment_dialogue SET review_turn=? WHERE session_id=?', (str(uuid4()), sid))
    assert d.tasks.reviewed_task(sid) is None
    events = list(begin(m, content='确认训练'))
    assert events[-1][1]['code'] == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    assert task_rows(d, sid) == [(identifier, status)]
    assert step_plan.read(d.database, sid) == expected
    assert_idle(m)


def test_bound_preview_alone_cannot_release_study(application, tmp_path):
    d, sid, *_ = grouped_draft(application, tmp_path)
    m, *_ = observe(application, sid)
    expected = plan(d, sid, '发起寻优')
    events = list(begin(m, ui_action=dict(kind='study_auto_start', revision=1, folds=2)))
    assert any(k == 'step' and p['tool'] == 'experiments.study_preview' for k, p in events)
    assert d.confirmation(sid, 'study') and not task_rows(d, sid)
    assert step_plan.read(d.database, sid) == expected
    assert 'step_plan' not in events[-1][1]
    assert_idle(m)
