"""27A. Scripted calls through real session leases, no numerical submission."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent.agent import experiment_authorization as edits, step_plan, workflow
from spectrumagent.agent.effects import review_calls
from spectrumagent.agent.observations import digest
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.llm import _workflow_wire
from spectrumagent.agent.tool_catalog import ToolOffer
from spectrumagent.agent.tool_context import dispatch, experiment_inputs
from spectrumagent.agent.tool_policy import Access, Caller, DraftFact, Effect, V2_POLICIES, index_policies
from spectrumagent.agent.tools import NoArguments, ToolRegistry
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import sha256
from spectrumagent.experiments.service import write_json
from test_a02_tool_policy import assemble
from test_a03_regression_submission import DIRECT, answer, begin, direct, machine, prepared, replay, reviewed, runs
from test_csv_chat_destination import application, counts, csv_env, stream, summaries, workspace
from test_experiment_conversation import machine_for
from test_experiment_study import grouped_draft
from test_round26_receipts import create
from test_single_loop_agent import Model, say, tool


def test_closed_execution_rules(assemble):
    registry = assemble(Mock())
    snapshot = registry.snapshot()
    _, wire, reverse = _workflow_wire([], snapshot)
    assert len(reverse) == len(snapshot) == len(wire)
    assert set(reverse.values()) == set(V2_POLICIES) - registry.hidden_names
    for name, policy in V2_POLICIES.items():
        assert registry.resolve(name).policy is policy
        assert isinstance(policy.access, Access)
        assert policy.hidden == (not policy.access.callers)
        if policy.hidden or policy.numerical:
            with pytest.raises(DataError):
                policy.authorize(Caller.MODEL, {})
        if policy.numerical and not policy.hidden:
            assert policy.authorize(Caller.CONFIRM, {}) is Access.NUMERICAL
        with pytest.raises(ValueError):
            index_policies([replace(policy, access=None)])
    for access in (Access.SESSION, Access.NUMERICAL, 'edit'):
        with pytest.raises(ValueError):
            index_policies([replace(V2_POLICIES[edits.UPDATE], access=access)])
    for name in ('steps.change', 'draft.propose', 'sa_fake__tool', 'fake__tool'):
        with pytest.raises(ValueError):
            index_policies([replace(V2_POLICIES['datasets.describe'], name=name)])
    offer = ToolOffer(snapshot, {'admin', 'steps'})
    with pytest.raises(ValueError):
        offer.steps({'function': {'name': 'datasets.list'}})
    assert step_plan.TOOL not in V2_POLICIES
    for field, value in [('handler', Mock()), ('adapter', Mock()), ('policy', V2_POLICIES[edits.UPDATE])]:
        bad = ToolRegistry()
        bad._assembling = True
        bad.register('datasets.list', NoArguments, 'test', Mock())
        bad._tools['datasets.list'] = replace(bad._tools['datasets.list'], **{field: value})
        with pytest.raises(ValueError, match='conflicting binding'):
            bad._bind_v2(complete=False, require_ready=True)
        with pytest.raises(RuntimeError):
            bad.snapshot()


def test_effects_and_sources():
    preview, split = V2_POLICIES[edits.IMAGE_PREVIEW], V2_POLICIES[edits.SPLIT]
    for p, args, guard in [(preview, {'mode': 'discard'}, Access.EDIT),
                           (preview, {'mode': 'audit'}, Access.PREVIEW),
                           (split, {'spatial': {'axis': 'x'}}, Access.PREVIEW),
                           (split, {'test_numbers': [1]}, Access.EDIT)]:
        assert p.authorize(Caller.MODEL, args) is guard
        assert edits.protected(p.name, args) == (guard is Access.EDIT)
    draft = V2_POLICIES['preprocess.draft_get']
    assert draft.effect({}) is Effect.WRITE
    assert draft.effect({}, DraftFact('known', None)) is Effect.READ
    assert draft.effect({'new_plan': True}, DraftFact('known', None)) is Effect.WRITE
    for action in ('get', 'events', 'continue', 'cancel'):
        effect = V2_POLICIES['modeling.training_task'].effect({'action': action})
        assert effect is (Effect.READ if action in ('get', 'events') else Effect.CONTROL)
    for name in ('experiments.inspect', 'experiments.request_run', 'experiments.data_profile'):
        assert V2_POLICIES[name].count_as == 'read'
        for caller in (Caller.BUTTON, Caller.CONFIRM, Caller.RESUME, Caller.INTERNAL, 'model'):
            with pytest.raises(DataError):
                V2_POLICIES[name].authorize(caller, {})


def test_admin_entire_proposal_before_steps_and_discovery(csv_env, tmp_path, monkeypatch):
    app, sid, base = create(csv_env, tmp_path, ['lda'], ['raw', 'snv'])
    before = base._read(sid), counts(base)
    registry = app.state.agent_tools
    handler = Mock(wraps=registry._invoke)
    monkeypatch.setattr(registry, '_invoke', handler)
    for name in ('settings.llm_set', 'projects.paths_set', 'datasets.delete'):
        for alias in (name, 'sa_' + name.replace('.', '__')):
            for first in (None, edits.UPDATE, 'steps.change'):
                batch = tool(alias, {})
                if first:
                    batch.tool_calls[:0] = tool(first, {'name': 'blocked'} if first == edits.UPDATE
                                                else {'action': 'cancel'}).tool_calls
                model = Model(batch)
                events = list(stream(app, sid, {'content': '核对本次方案'}, model, str(uuid4())))
                assert events[-1][1]['code'] == 'LOCAL_ADMIN_REQUIRED'
                assert len(model.requests) == 1
                assert (base._read(sid), counts(base)) == before
    handler.assert_not_called()
    assert not step_plan.read(base.database, sid)
    assert not app.state.agent_sessions.store.pending(sid)


def test_dedicated_and_forged_calls_never_dispatch(csv_env, tmp_path, monkeypatch):
    app, sid, base = create(csv_env, tmp_path, ['lda'], ['raw', 'snv'])
    before = base._read(sid), counts(base)
    scoped = machine_for(app, sid, Model()).tools
    handler, modeling = Mock(), Mock()
    monkeypatch.setattr(scoped.base, '_invoke', handler)
    monkeypatch.setattr(scoped.base.modeling, 'invoke', modeling)
    for name in scoped.hidden_names | {'training_sets.list', 'unknown.tool', 'steps.change'}:
        with pytest.raises(DataError):
            scoped.preflight_group([dict(name='datasets.list', arguments={}), dict(name=name, arguments={})])
        for registry in (scoped, scoped.base):
            with pytest.raises(DataError):
                registry.invoke(name, {})
    forged = SimpleNamespace(owner=sid, edit=Mock())
    token = experiment_inputs.set(forged)
    try:
        for name, args in [(edits.UPDATE, dict(expected_revision=before[0]['revision'], name='x')),
                           (edits.ADOPT, dict(study_id=str(uuid4()), candidate_id=1)),
                           ('experiments.inspect', {}),
                           ('experiments.request_run', dict(expected_revision=1, flow='training'))]:
            for registry in (scoped, scoped.base):
                with pytest.raises(DataError):
                    registry.invoke(name, args)
            for key in ('caller', 'session_id', 'project_id', 'approved', 'review_token', 'authorized'):
                with pytest.raises(DataError):
                    scoped.validate(name, {**args, key: True})
    finally:
        experiment_inputs.reset(token)
    forged.edit.consume.assert_not_called()
    assert (base._read(sid), counts(base)) == before
    handler.assert_not_called()
    modeling.assert_not_called()


def test_dispatch_identity_and_plan_revalidation(application, monkeypatch):
    sid = application.state.agent_sessions.create()['id']
    machine = machine_for(application, sid, Model())
    tools = machine.tools
    handler = Mock(wraps=tools.base._invoke)
    monkeypatch.setattr(tools.base, '_invoke', handler)
    name = 'datasets.list'
    other = machine_for(application, application.state.agent_sessions.create()['id'], Model()).tools
    for target, operation, arguments in [(other, name, {}), (tools, 'datasets.resolve', {}),
                                          (tools, name, {'limit': 2})]:
        token = dispatch.set((target, Caller.MODEL, operation, digest(arguments)))
        try:
            with pytest.raises(DataError) as blocked:
                tools.invoke(name, {})
            assert blocked.value.code == 'OPERATION_NOT_AUTHORIZED'
        finally:
            dispatch.reset(token)
    legal = dict(id='first', name=name, arguments=tools.validated_arguments(name, {}))
    store = machine.store
    for forbidden in ('experiments.inspect', 'sa_datasets__delete'):
        calls = [legal, dict(id='second', name=forbidden, arguments={})]
        row = store.new_round(sid, '核对方案', calls, 'plan_check')
        with pytest.raises(DataError) as blocked:
            review_calls(tools, row)
        assert blocked.value.code == ('LOCAL_ADMIN_REQUIRED' if forbidden.startswith('sa_')
                                       else 'OPERATION_NOT_AUTHORIZED')
        assert store.pending(sid)
        assert list(machine.message(plan_id=row['id'], action='reject', reason='重新核对'))[-1][0] == 'done'
        assert not store.pending(sid)
    handler.assert_not_called()
    row = store.new_round(sid, '查看数据', [legal], 'plan_check')
    assert review_calls(tools, row) == [legal]
    continuation = store.preflight(sid, plan_id=row['id'])
    list(workflow.generate(machine, continuation=continuation, plan=('approve', None, None)))
    handler.assert_called_once()
    assert store.steps(sid, row['id'])[0]['status'] == 'ok'
    assert not store.pending(sid) and dispatch.get() is None


def test_only_numerical_confirmation_reaches_handler_once(prepared, monkeypatch):
    p = prepared
    reviewed(p)
    model = machine(p, tool(DIRECT, direct(p)))
    # The direct regression registration lives in tools.interactive. Stop at the
    # actual training service boundary, after direct_claim has verified the card.
    handler = Mock(side_effect=lambda **kw: dict(status='succeeded', run_id=kw['_run_id']))
    monkeypatch.setattr(p['app'].state.training_runs, 'regress', handler)
    monkeypatch.setattr(model.tools.base.modeling, 'training_summary', lambda _, row: row)
    events = list(begin(model, content='请处理回归训练。'))
    assert events[-1][0] == 'human_check'
    handler.assert_not_called()
    body = dict(check_id=events[-1][1]['check_id'], decision='approve')
    rid = str(uuid4())
    history = SessionHistory(p['app'].state.agent_sessions)
    approved = machine(p, answer())
    assert approved.tools.base is model.tools.base
    events = list(history.execute(p['sid'], body, lambda _: approved, rid))
    assert [(v['status'], v['result_summary'].get('status'), v['result_summary'].get('error'))
            for k, v in events if k == 'step' and v['tool'] == DIRECT] == [('ok', 'succeeded', None)]
    replay(history, p['sid'], rid, body, events)
    handler.assert_called_once()
    assert callable(handler.call_args.kwargs['_claim'])
    assert not runs(p) and not model.store.pending(p['sid'])


def test_review_and_replay_are_not_consent(csv_env, tmp_path, monkeypatch):
    app, sid, base = create(csv_env, tmp_path, ['lda'], ['raw', 'snv'])
    before = base._read(sid)
    review = 'experiments.request_run'
    args = dict(flow='training', expected_revision=before['revision'])
    body = dict(content='申请核对方案')
    request = str(uuid4())
    first = list(stream(app, sid, body, Model(tool(review, args)), request))
    assert summaries(first, review)[0]['submitted'] is False
    target = base.confirmation(sid, 'experiment')
    assert target and target[1] == before['revision']
    replay = Model()
    assert list(stream(app, sid, body, replay, request)) == [e for e in first if e[0] != 'progress']
    assert not replay.requests and base.confirmation(sid, 'experiment') == target
    for name in ('experiments.inspect', review):
        model = Model(tool(name, args if name == review else {}), say('已核对。'))
        original = app.state.agent_tools._invoke
        with monkeypatch.context() as patch:
            def race(item, values):
                if item.name == name:
                    base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'], name=str(uuid4())))
                return original(item, values)
            patch.setattr(app.state.agent_tools, '_invoke', race)
            events = list(stream(app, sid, body, model, str(uuid4())))
        assert not summaries(events, name)
        assert not base.confirmation(sid, 'experiment')
        args['expected_revision'] += 1
        assert base._read(sid)['revision'] == args['expected_revision']
    assert counts(base)[2:] == (0, 0, 0)


def archive(app, folder):
    """Publish a synthetic terminal archive from a real preview without submitting it."""
    base, sid, train, _ = grouped_draft(app, folder)
    app.state.agent_sessions.activate(sid)
    manager = base.study
    manager.prepare_structured(sid, str(uuid4()), dict(
        folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1))
    with connect_database(base.database) as db:
        plan = manager._active_preview(sid, db)
    key = plan['id']
    assert manager.cancel_preview(sid, expected_id=key)
    root = manager.folder(key)
    root.mkdir(parents=True)
    write_json(root / 'plan.json', plan)
    write_json(root / 'sources.json', {'input': dict(path=str(train), size=train.stat().st_size, sha256=sha256(train))})
    write_json(root / 'result.json', dict(study_id=key, best=1, evaluation_target='pixel',
               candidates=[dict(id=1, cv_f1=.5, n_components=1, preprocessing=[])]))
    write_json(root / 'status.json', dict(session_id=sid, study_id=key, status='succeeded',
               revision=plan['revision'], started_at=1., finished_at=2.,
               plan_sha256=sha256(root / 'plan.json'), result_sha256=sha256(root / 'result.json')))
    return base, sid, key, train


@pytest.mark.parametrize('button', [False, True])
def test_adopt_bound_candidate_once(application, tmp_path, button):
    base, sid, key, _ = archive(application, tmp_path)
    before = base._read(sid)
    args = dict(study_id=key, candidate_id=1)
    body = dict(ui_action=dict(kind='study_adopt', **args)) if button else dict(content='采用该候选')
    model = Model() if button else Model(tool(edits.ADOPT, args), say('已装入草稿。'))
    rid = str(uuid4())
    events = list(stream(application, sid, body, model, rid))
    receipt, = summaries(events, edits.ADOPT)
    saved = base._read(sid)
    assert saved['revision'] == before['revision'] + 1 == receipt['revision']
    assert saved['sources'] == before['sources']
    assert saved['document']['study_selection']['study_id'] == receipt['adopted_study_id'] == key
    assert saved['document']['study_selection']['candidate_id'] == receipt['adopted_candidate_id'] == 1
    assert bool(model.requests) != button
    replay = Model()
    list(stream(application, sid, body, replay, rid))
    assert not replay.requests and base._read(sid) == saved and counts(base)[2:] == (0, 0, 0)


def test_study_cannot_change_owner_source_or_revision(application, tmp_path, monkeypatch):
    base, sid, key, train = archive(application, tmp_path)
    args = dict(study_id=key, candidate_id=1)
    before = base._read(sid)

    def attempt(owner, **values):
        application.state.agent_sessions.activate(owner)
        events = list(stream(application, owner, dict(content='核对并采用候选'),
                             Model(tool(edits.ADOPT, {**args, **values}), say('核对。')), str(uuid4())))
        assert not summaries(events, edits.ADOPT)
        assert counts(base)[2:] == (0, 0, 0)

    other = application.state.agent_sessions.create()['id']
    attempt(other)
    assert not base._read(other)
    attempt(sid, candidate_id=2)
    with monkeypatch.context() as patch:
        patch.setattr(base.study, 'result', lambda *a: dict(study_id=str(uuid4()), best=1,
                      evaluation_target='pixel', candidates=[dict(id=1, cv_f1=.5, n_components=1, preprocessing=[])]))
        attempt(sid)
    assert base._read(sid) == before
    with monkeypatch.context() as patch:
        original = base.study.adopt
        def race(*a, **kw):
            base.update(sid, DraftUpdate(expected_revision=before['revision'], name='并发修改'))
            return original(*a, **kw)
        patch.setattr(base.study, 'adopt', race)
        attempt(sid)
    updated = base._read(sid)
    assert updated['revision'] == before['revision'] + 1 and updated['document']['name'] == '并发修改'
    train.write_bytes(b'changed')
    attempt(sid)
    assert base._read(sid) == updated
