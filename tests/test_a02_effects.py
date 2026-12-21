"""A02-2. Real v2 workflow, isolated SQLite and scripted native calls."""
import json
from threading import RLock
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent.agent import llm, workflow
from spectrumagent.agent.effects import Effect, decide_group
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.data import DataError
from test_experiment_conversation import application, enable_kit, machine_for, tool, workspace
from test_project_scopes import divided
from test_regression_plan import prepared

DRAFT = "preprocess.draft_get"
PAGE = "workspace.current"
TASK = "annotations.task"
TRAIN = "modeling.training_task"
CLASSIFY = "modeling.classification_task"
SAVE = "workspace.save_annotation"
CANCEL = "experiments.draft_cancel"
TEXT = "请核对当前工作区。"
END = llm.ChatResult(content="已核对。", finish_reason="stop")
NEW = {"new_plan": True}


def proposal(*calls):
    first, *rest = calls
    reply = tool(*first)
    for entry in rest:
        reply.tool_calls.extend(tool(*entry).tool_calls)
    return reply


def machine(app, *replies, sid=None):
    sid = sid or app.state.agent_sessions.create()["id"]
    model = Mock(spec=["chat"])
    model.chat.side_effect = [*replies, END]
    m = machine_for(app, sid, model)
    m.tools.invoke = Mock(wraps=m.tools.invoke)
    return m


def run(m, **message):
    events = list(m.message(**(message or {"content": TEXT})))
    with connect_database(m.store.database) as db:
        assert not db.execute("SELECT id FROM agent_round WHERE session_id=? AND status='running'",
                              (m.session_id,)).fetchall(), events
    return events


def summaries(m, name):
    return [json.loads(s["result_summary"]) for s in m.store.steps(m.session_id)
            if s["tool"] == name and s["status"] == "ok"]


def drafts(m):
    with connect_database(m.store.database) as db:
        ids = [r[0] for r in db.execute("SELECT draft_id FROM recipe_draft WHERE owner_session_id=? ORDER BY rowid",
                                       (m.session_id,))]
        row = db.execute("SELECT draft_id FROM recipe_current_draft WHERE owner_session_id=?", (m.session_id,)).fetchone()
    return ids, row[0] if row else None


def recipes(app):
    return [app.state.preprocess_runner.recipes.create(code, code, None, {"steps": []})
            for code in ("first", "second")]


def count(m, name):
    return sum(args.args[0] == name for args in m.tools.invoke.call_args_list)


@pytest.mark.parametrize("pages", [
    [{}, {"offset": 32}], [{}, {"limit": 16}, {"offset": 0, "limit": 32}],
    [{}, {"offset": 0}, {"limit": 32}],
])
def test_page_defaults_and_limit(application, pages, monkeypatch):
    # Every requested page must have a successor for the cursor delta to measure its size.
    monkeypatch.setattr("spectrumagent.preprocess.current.CurrentWorkspace.members", lambda self: [
        dict(cube_id=f"cube-{i}", status="need_annotation", run_id=None) for i in range(65)])
    m = machine(application, proposal(*[(PAGE, args) for args in pages]))
    events = run(m)
    stopped = pages[-1] == {"limit": 32}
    assert events[-1][0] == ("error" if stopped else "done"), events
    if stopped:
        assert events[-1][1]["code"] == "AGENT_NO_PROGRESS"
    got = summaries(m, PAGE)
    assert len(got) == count(m, PAGE) == len(pages) - int(stopped)
    assert [(s["offset"], s["next_offset"] - s["offset"]) for s in got] == [
        (a.get("offset", 0), a.get("limit", 32)) for a in pages[:len(got)]]


def test_empty_workspace_has_no_next_page(application):
    m = machine(application, proposal((PAGE, {})))
    assert run(m)[-1][0] == "done"
    page, = summaries(m, PAGE)
    assert page["sample_count"] == 0 and page["truncated"] is False
    assert page["next_offset"] is None


@pytest.mark.parametrize("name,args,limit", [(PAGE, {}, 2), (DRAFT, NEW, 1)])
def test_repeat_across_batches_but_not_new_turn(application, name, args, limit):
    kits = [enable_kit("preprocess_recipe")] if name == DRAFT else []
    m = machine(application, *kits, *[tool(name, args) for _ in range(limit + 1)], tool(name, args))
    assert run(m)[-1][1]["code"] == "AGENT_NO_PROGRESS"
    assert count(m, name) == limit
    assert run(m)[-1][0] == "done"
    assert count(m, name) == limit + 1
    assert len(drafts(m)[0]) == (2 if name == DRAFT else 0)


@pytest.mark.parametrize("first,second,seed,created", [
    ({}, {}, False, 1), (NEW, {}, False, 1), ({}, NEW, True, 1),
    ({}, NEW, False, 2), (NEW, NEW, False, 1),
])
def test_order_and_plan_approval(application, first, second, seed, created, monkeypatch):
    m = machine(application, enable_kit("preprocess_recipe"), proposal((DRAFT, first), (DRAFT, second)))
    service = application.state.preprocess_runner.drafts
    initial = [service.create(m.session_id)["draft_id"]] if seed else []
    create = Mock(wraps=service.create)
    monkeypatch.setattr(service, "create", create)
    events = run(m)
    if second == NEW and not seed and not workflow.OPEN_ACCESS:
        kind, plan = events[-1]
        assert kind == "plan" and len(plan["steps"]) == 2, events
        assert drafts(m) == ([], None) and count(m, DRAFT) == 0
        create.assert_not_called()
        events = run(m, plan_id=plan["plan_id"], action="approve")
        with pytest.raises(DataError):
            m.message(plan_id=plan["plan_id"], action="approve")
    duplicate = first == second == NEW
    assert events[-1][0] == ("error" if duplicate else "done"), events
    if duplicate:
        assert events[-1][1]["code"] == "AGENT_NO_PROGRESS"
    ids, current = drafts(m)
    assert len(ids) == len(initial) + created and current == ids[-1]
    assert create.call_count == created
    assert count(m, DRAFT) == 2 - int(duplicate)
    assert [s["draft_id"] for s in summaries(m, DRAFT)] == (ids if duplicate else [ids[0], ids[-1]])


def test_source_priority_and_explicit_old_id(application):
    a, b = [r["versions"][0]["id"] for r in recipes(application)]
    service = application.state.preprocess_runner.drafts
    sid = application.state.agent_sessions.create()["id"]
    old = service.create(sid, a)["draft_id"]
    m = machine(application, enable_kit("preprocess_recipe"), proposal(
        (DRAFT, {"source_recipe_version_id": a}), (DRAFT, {"source_recipe_version_id": b}),
        (DRAFT, {"draft_id": old, "new_plan": True, "source_recipe_version_id": b}), (DRAFT, {})), sid=sid)
    assert run(m)[-1][0] == "done"
    ids, current = drafts(m)
    assert len(ids) == 2 and ids == [old, current]
    assert [(s["draft_id"], s["source_recipe_version_id"]) for s in summaries(m, DRAFT)] == [
        (old, a), (current, b), (old, a), (current, b)]


def test_recipe_edit_and_overwrite_keep_source(application):
    recipe = recipes(application)[0]
    src = {"source_recipe_version_id": recipe["versions"][0]["id"]}
    m = machine(application, enable_kit("preprocess_recipe"),
                proposal(("workspace.recipe_edit", {"recipe_id": recipe["id"]}), (DRAFT, src)))
    assert run(m)[-1][0] == "done"
    ids, current = drafts(m)
    assert ids == [current] and summaries(m, DRAFT)[0]["draft_id"] == current
    save = dict(draft_id=current, expected_revision=1, recipe_id=recipe["id"])
    m = machine(application, proposal(("preprocess.draft_save", save), (DRAFT, src)), sid=m.session_id)
    events = list(workflow.generate(m, content="保存当前配方"))
    assert events[-1][0] == "done" and drafts(m) == (ids, current), events
    assert summaries(m, DRAFT)[-1]["revision"] == 2


@pytest.mark.parametrize("wrong", ["foreign", "missing", "invalid", "unknown"])
def test_bad_group_cannot_execute_first_write(application, wrong):
    draft = application.state.preprocess_runner.drafts
    foreign = draft.create(application.state.agent_sessions.create()["id"])["draft_id"]
    args = {"draft_id": foreign if wrong == "foreign" else "absent", **NEW}
    if wrong == "invalid":
        args = {"new_plan": "true"}
    m = machine(application, enable_kit("preprocess_recipe"),
                proposal((DRAFT, NEW), ("missing.tool" if wrong == "unknown" else DRAFT, args)))
    events = run(m)
    assert drafts(m) == ([], None) and count(m, DRAFT) == 0
    if wrong == "invalid":
        assert events[-1][0] == "done" and m.llm.chat.call_count == 3
        assert m.store.steps(m.session_id)[-1]["status"] == "rejected"
    else:
        assert events[-1][1]["code"] == ("TOOL_NOT_FOUND" if wrong == "unknown" else "DRAFT_NOT_FOUND")


@pytest.mark.parametrize("foreign", [False, True])
def test_review_guide_and_scope(divided, foreign, monkeypatch):
    app, _, a, b, rows = divided
    cube = rows[b if foreign else a]["cubes"][0]
    m = machine(app, enable_kit("annotation"), enable_kit("preprocess_recipe"),
                proposal((DRAFT, NEW), (SAVE, {"cube_id": cube})), sid=rows[a]["sid"])
    save = Mock(side_effect=AssertionError("must open review"))
    monkeypatch.setattr(app.state.annotation_sessions, "save", save)
    events = run(m)
    if foreign:
        assert events[-1][0] == "error" and count(m, DRAFT) == count(m, SAVE) == 0
    else:
        assert events[-1][0] == "done" and count(m, DRAFT) == count(m, SAVE) == 1, events
        guide, = summaries(m, SAVE)
        assert (guide["status"], guide["next_tool"]) == ("review_required", "annotations.open")
        assert "save" not in m.store.context(m.session_id).get("stages_done", [])
    save.assert_not_called()
    with connect_database(m.store.database) as db:
        assert db.execute("SELECT count(*) FROM annotation_version WHERE cube_id=?", (cube,)).fetchone()[0] == 0


@pytest.mark.parametrize("when", ["execution", "claim", "source"])
def test_reuse_never_promotes_to_create(application, when, monkeypatch):
    service = application.state.preprocess_runner.drafts
    a, b = [r["versions"][0]["id"] for r in recipes(application)]
    sid = application.state.agent_sessions.create()["id"]
    old = service.create(sid, a)["draft_id"]
    args = {"source_recipe_version_id": a}
    m = machine(application, enable_kit("preprocess_recipe"), tool(DRAFT, args), sid=sid)
    before = m.store.claim_confirmation if when == "claim" else m._execute

    def change(*pos, **kw):
        if when == "source":
            with connect_database(m.store.database) as db:
                db.execute("UPDATE recipe_draft SET source_recipe_version_id=? WHERE draft_id=?", (b, old))
        else:
            service.create(sid, b, new_plan=True)
        return before(*pos, **kw)

    if when == "claim":
        plan = pending(m, [(DRAFT, args)])
        monkeypatch.setattr(m.store, "claim_confirmation", change)
        m.llm.chat.side_effect = [END]
        events = run(m, plan_id=plan, action="approve")
    else:
        invoke = lambda *pos, **kw: change(*pos, **kw) if pos[1]["name"] == DRAFT else before(*pos, **kw)
        monkeypatch.setattr(m, "_execute", invoke)
        events = run(m)
    ids, current = drafts(m)
    if when == "source":
        assert events[-1][1]["code"] == "DRAFT_BINDING_CHANGED" and ids == [old], events
    else:
        assert ids == [old, current] and old != current
        assert events[-1][0] == "done" and summaries(m, DRAFT)[0]["draft_id"] == old, events


def pending(m, entries, *, legacy=False):
    calls = [dict(id=str(uuid4()), name=n, arguments=a) for n, a in entries]
    bindings = None if legacy else decide_group(m.tools, calls).bindings
    return m.store.new_round(m.session_id, TEXT, calls, "plan_check", draft_bindings=bindings)["id"]


@pytest.mark.parametrize("action", ["reject", "approve", "skip", "rollback"])
def test_plan_slicing_and_replay(application, action):
    m = machine(application)
    pid = pending(m, [(DRAFT, NEW), (DRAFT, {})])
    body = dict(plan_id=pid, action=action)
    if action != "approve":
        body["reason"] = "已核对"
    if action in ("skip", "rollback"):
        body["step_ref"] = 2
    if action == "rollback":
        assert run(m, **body)[-1][1]["code"] == "DRAFT_BINDING_CHANGED"
        assert drafts(m) == ([], None)
        assert run(m, plan_id=pid, action="reject", reason="重新确认")[-1][0] == "done"
        return
    sid, rid = m.session_id, str(uuid4())
    service = application.state.agent_sessions
    factory = Mock(return_value=m)
    first = list(SessionHistory(service).execute(sid, body, factory, rid))
    assert first[-1][0] == "done", first
    replay = list(SessionHistory(service).execute(sid, body, factory, rid))
    assert replay[-1][0] == "done" and factory.call_count == 1
    assert len(drafts(m)[0]) == int(action != "reject")
    assert count(m, DRAFT) == {"approve": 2, "reject": 0, "skip": 1}[action]
    assert not m.store.pending(sid)
    with pytest.raises(DataError):
        m.message(plan_id=pid, action="approve")
    assert "draft_bindings_json" not in json.dumps(first + replay)
    row, = m.store.turn_rounds(sid, pid)
    assert row["status"] == "done" and row["draft_bindings_json"]
    assert all(set(c) == {"id", "name", "arguments"} for c in json.loads(row["calls_json"]))
    assert "draft_bindings_json" not in json.dumps(m._round_messages(row))


def test_legacy_pending_and_completed_writes(application):
    m = machine(application, tool(PAGE, {"offset": -1}), tool(DRAFT, NEW))
    old = pending(m, [(DRAFT, {})], legacy=True)
    assert run(m, plan_id=old, action="approve")[-1][1]["code"] == "DRAFT_BINDING_CHANGED"
    assert run(m, plan_id=old, action="reject", reason="过期")[-1][0] == "done"
    assert drafts(m) == ([], None)
    made = application.state.preprocess_runner.drafts.create(m.session_id)
    prior = m.store.new_round(m.session_id, TEXT, [dict(id="old", name=DRAFT, arguments={})])
    m.store.add_step(prior, DRAFT, {}, "ok", {"draft_id": made["draft_id"]}, 1)
    m.store.round_status(prior["id"], "done")
    plan = m.store.new_round(m.session_id, TEXT, [dict(id="page", name=PAGE, arguments={})],
                             "plan_check", turn_id=prior["id"])
    events = run(m, plan_id=plan["id"], action="approve")
    assert events[-1][0] == "clarify" and m.llm.chat.call_count == 1
    assert count(m, DRAFT) == 0 and drafts(m) == ([made["draft_id"]], made["draft_id"])


def task_service(m, task):
    sid = m.session_id
    m.tools.request_id = str(uuid4())
    tasks = m.tools.tasks = Mock()
    tasks.context.return_value = []
    tasks.receipts = {task: {"owner_session_id": sid, "owner_boot_id": m.tools.service.boot_id,
                             "grant": {"session_id": sid, "cube_ids": ["original"], "operations": ["prepare"]}}}
    tasks.view.return_value = tasks.cancel.return_value = dict(task_id=task, counts={"ready": 1})
    tasks.retry.return_value = {"task_id": str(uuid4()), "task_status": "queued"}
    return tasks


@pytest.mark.parametrize("action", ["get", "cancel", "retry_failed", "continue_remaining"])
def test_task_controls_keep_parent_and_request(application, action):
    task = str(uuid4())
    args = dict(task_id=task)
    m = machine(application, enable_kit("annotation"),
                proposal((TASK, args), (TASK, dict(args, action=action))))
    tasks = task_service(m, task)
    events = run(m)
    assert events[-1][0] == "done" and len(summaries(m, TASK)) == 2, events
    sid = m.session_id
    assert tasks.view.call_args_list == [call(sid, task)] * (1 if action == "cancel" else 2)
    assert tasks.cancel.call_args_list == ([call(sid, task)] if action == "cancel" else [])
    if action in ("retry_failed", "continue_remaining"):
        tasks.retry.assert_called_once_with(sid, task, m.tools.request_id, tasks.receipts[task]["grant"],
                                            "failed" if action == "retry_failed" else "remaining")
    else:
        tasks.retry.assert_not_called()
    assert "operation_authorization" not in m.store.context(sid)


@pytest.mark.parametrize("foreign", [True, False])
def test_task_controls_plan_and_invalid_grant(application, foreign):
    task = str(uuid4())
    args = dict(task_id=task, action="cancel")
    m = machine(application, enable_kit("annotation"), proposal((TASK, args), (TASK, args)))
    tasks = task_service(m, task)
    if foreign:
        tasks.receipts[task]["grant"]["session_id"] = str(uuid4())
    events = run(m)
    if foreign:
        assert events[-1][1]["code"] == "OPERATION_NOT_AUTHORIZED"
        tasks.cancel.assert_not_called()
    elif workflow.OPEN_ACCESS:
        assert events[-1][1]["code"] == "AGENT_NO_PROGRESS"
        tasks.cancel.assert_called_once_with(m.session_id, task)
    else:
        assert events[-1][0] == "plan"
        tasks.cancel.assert_not_called()
        assert run(m, plan_id=events[-1][1]["plan_id"], action="reject", reason="停止")[-1][0] == "done"
        tasks.cancel.assert_not_called()


@pytest.mark.parametrize("action", ["get", "events", "cancel", "continue"])
def test_training_task_dispatch(application, monkeypatch, action):
    job = str(uuid4())
    args = {"job_id": job}
    second = dict(args, action=action, after=3 if action == "events" else 0)
    m = machine(application, enable_kit("regression"), proposal((TRAIN, args), (TRAIN, second)))
    jobs = Mock(boot_id="boot")
    jobs.status.return_value = jobs.cancel.return_value = jobs.resume.return_value = dict(
        job_id=job, cube_ids=[], status="running")
    jobs.events.return_value = dict(events=[], cursor=3)
    monkeypatch.setattr(m.tools.base.modeling, "jobs", lambda: jobs)
    events = run(m)
    assert events[-1][0] == "done" and len(summaries(m, TRAIN)) == 2, events
    assert all(c == call(job, owner=m.session_id) for c in jobs.status.call_args_list)
    assert jobs.events.call_args_list == ([call(job, 3, 50, owner=m.session_id)] if action == "events" else [])
    assert jobs.cancel.call_args_list == ([call(job, owner=m.session_id)] if action == "cancel" else [])
    assert jobs.resume.call_count == int(action == "continue")
    if action == "continue":
        assert jobs.resume.call_args.args[0] == job and jobs.resume.call_args.args[1]
        assert jobs.resume.call_args.kwargs == {"owner": m.session_id}
    else:
        assert "last_training_job_id" not in m.store.context(m.session_id)
    checked = m.tools.validate(TRAIN, second).model_dump()
    assert m.tools.resolve(TRAIN).policy.effect(checked).writes == (action in {"cancel", "continue"})


def test_training_control_unused_cursor_cannot_repeat(application, monkeypatch):
    args = {"job_id": str(uuid4()), "action": "cancel"}
    m = machine(application, enable_kit("regression"), tool(TRAIN, args), tool(TRAIN, dict(args, after=8)))
    jobs = Mock()
    jobs.status.return_value = jobs.cancel.return_value = dict(job_id=args["job_id"], cube_ids=[], status="running")
    monkeypatch.setattr(m.tools.base.modeling, "jobs", lambda: jobs)
    assert run(m)[-1][1]["code"] == "AGENT_NO_PROGRESS"
    jobs.cancel.assert_called_once_with(args["job_id"], owner=m.session_id)


def test_hidden_classification_protocol(application, monkeypatch):
    from spectrumagent.modeling import classification_operations
    base = application.state.agent_tools
    assert CLASSIFY in base.hidden_names
    assert all(t["function"]["name"] != CLASSIFY for t in workflow.request_tools(base.snapshot(), {"regression"}))
    ops = Mock()
    task, evaluation = str(uuid4()), str(uuid4())
    ops.tasks.lock = RLock()
    ops.tasks.jobs = {task: {"targets": []}}
    ops.store.get.return_value = {"cubes": []}
    row = dict(task_id=task, evaluation_id=evaluation, status="running", kind="inference", total=1, counts={},
               summary=dict(total_pixels=1, valid_pixels=1, accepted=1, rejected=0, out_of_domain=0))
    ops.tasks.status.return_value = ops.tasks.cancel.return_value = ops.tasks.retry.return_value = row
    monkeypatch.setattr(classification_operations, "operations_for", lambda *a: ops)
    for action in ("get", "cancel", "retry"):
        args = dict(task_id=task, evaluation_id=evaluation)
        if action != "get":
            args["action"] = action
        validated = base.validate(CLASSIFY, args)
        effect = base.resolve(CLASSIFY).policy.effect(validated.model_dump())
        assert effect is (Effect.READ if action == "get" else Effect.CONTROL)
        result = base.modeling.invoke(CLASSIFY, validated)
        assert result["task_id"] == task
    ops.tasks.cancel.assert_called_once_with(task)
    ops.tasks.retry.assert_called_once_with(task)
    assert ops.tasks.status.call_args_list.count(call(task)) == 1
    with pytest.raises(DataError) as exc:
        base.modeling.invoke(CLASSIFY, base.validate(CLASSIFY, dict(args, evaluation_id=str(uuid4()))))
    assert exc.value.code == "SESSION_SCOPE_MISMATCH" and ops.tasks.retry.call_count == 1


@pytest.mark.parametrize("before", ["page", "reuse", "create", "task", "cancel"])
def test_only_queries_permit_one_parameter_correction(application, before):
    task = str(uuid4())
    queries = {"page": (PAGE, {}), "create": (DRAFT, {}), "reuse": (DRAFT, {}),
               "task": (TASK, {"task_id": task}), "cancel": (TASK, {"task_id": task, "action": "cancel"})}
    name, args = queries[before]
    m = machine(application, enable_kit("preprocess_recipe" if name == DRAFT else "annotation"),
                tool(name, args), tool(PAGE, {"offset": -1}), tool(PAGE, {"offset": 9}))
    if before == "reuse":
        application.state.preprocess_runner.drafts.create(m.session_id)
    if name == TASK:
        task_service(m, task)
    events = run(m)
    allow = before in ("page", "reuse", "task")
    assert events[-1][0] == ("done" if allow else "clarify"), events
    assert (9 in [s["offset"] for s in summaries(m, PAGE)]) == allow
    assert sum(s["status"] == "rejected" for s in m.store.steps(m.session_id)) == 1
    assert len(drafts(m)[0]) == int(name == DRAFT)


@pytest.mark.parametrize("first", ["page", "reuse", "create", "scope", "reverse"])
def test_ordered_mixed_groups(application, first):
    head = {"page": (PAGE, {}), "reuse": (DRAFT, {}), "create": (DRAFT, {}),
            "scope": ("annotations.status_batch", {"scope": "project"}), "reverse": (CANCEL, {})}
    tail = {"scope": (DRAFT, NEW), "reverse": (PAGE, {})}
    m = machine(application, enable_kit("preprocess_recipe"), enable_kit("annotation"),
                proposal(head[first], tail.get(first, (CANCEL, {}))))
    if first == "reuse":
        application.state.preprocess_runner.drafts.create(m.session_id)
    events = run(m)
    allowed = first in ("page", "reuse")
    if allowed:
        assert events[-1][0] == "done" and count(m, head[first][0]) == count(m, CANCEL) == 1, events
    else:
        assert events[-1][1]["code"] == ("OPERATION_NOT_AUTHORIZED" if first == "scope"
                                         else "EXPERIMENT_TOOL_PROTOCOL"), events
        assert count(m, head[first][0]) == count(m, CANCEL) == count(m, DRAFT) == 0
    assert len(drafts(m)[0]) == int(first == "reuse")


def test_read_error_stops_dependent_write(application):
    m = machine(application, enable_kit("preprocess_recipe"), proposal((PAGE, {}), (DRAFT, NEW)))
    original = type(m.tools).invoke.__get__(m.tools)

    def missing(name, args):
        if name == PAGE:
            raise DataError("EXPERIMENT_SOURCE_INVALID", "不可读")
        return original(name, args)

    m.tools.invoke.side_effect = missing
    events = run(m)
    assert events[-1][0] == "done"
    assert count(m, PAGE) == 1 and count(m, DRAFT) == 0 and drafts(m) == ([], None)
    assert m.store.steps(m.session_id)[-1]["status"] == "error"


def test_projection_failure_after_commit(application, monkeypatch):
    from spectrumagent.agent.tools import recipe_drafts
    m = machine(application, enable_kit("preprocess_recipe"), tool(DRAFT, NEW), tool(DRAFT, NEW))
    monkeypatch.setattr(recipe_drafts, "summary", Mock(side_effect=ValueError("private")))
    events = run(m)
    assert events[-1][1]["code"] == "TOOL_RESULT_INVALID" and "private" not in str(events)
    assert count(m, DRAFT) == len(drafts(m)[0]) == 1
    step = m.store.steps(m.session_id)[-1]
    assert step["status"] == "error" and json.loads(step["result_summary"]) == {
        "error": "TOOL_RESULT_INVALID", "handler_completed": True, "effects_rolled_back": False}


def test_approval_still_needs_numerical_check(prepared, monkeypatch):
    p = prepared
    args = dict(preprocess_run_ids=p["runs"], target_schema_id=p["schema"], cv_folds=2, n_components=1)
    m = machine(p["app"], sid=p["sid"])
    fit = Mock()
    monkeypatch.setattr(p["app"].state.training_runs, "regress", fit)
    pid = pending(m, [(DRAFT, NEW), ("modeling.regress", args), (DRAFT, {})])
    events = run(m, plan_id=pid, action="approve")
    assert events[-1][0] == "human_check" and events[-1][1]["tool"] == "modeling.regress", events
    assert count(m, DRAFT) == len(drafts(m)[0]) == 1
    assert run(m, check_id=events[-1][1]["check_id"], decision="reject")[-1][0] == "done"
    fit.assert_not_called()
    assert count(m, DRAFT) == 1 and not m.store.pending(m.session_id)


def test_human_resume_pairs_only_executed_calls(application):
    m = machine(application)
    calls = [dict(id="make", name=DRAFT, arguments=NEW),
             dict(id="human", name=PAGE, arguments={}), dict(id="reuse", name=DRAFT, arguments={})]
    group = decide_group(m.tools, calls)
    row = m.store.new_round(m.session_id, TEXT, calls, draft_bindings=group.bindings)
    step, error = m._execute(row, calls[0], binding=group.binding(0, []))
    assert not error
    made = json.loads(step["result_summary"])["draft_id"]
    m.store.add_step(row, "experiments.data_profile_presentation", {}, "ok", {"total_count": 1}, 1)
    card = m.store.add_step(row, PAGE, {}, "human_check_pending", {}, 0, tool_call_id="human")
    later = application.state.preprocess_runner.drafts.create(m.session_id, new_plan=True)
    resumed = machine(application, sid=m.session_id)
    events = run(resumed, check_id=card["id"], decision="approve")
    assert events[-1][0] == "done" and count(resumed, PAGE) == count(resumed, DRAFT) == 1, events
    assert summaries(resumed, DRAFT)[-1]["draft_id"] == made
    assert drafts(resumed) == ([made, later["draft_id"]], later["draft_id"])
    with pytest.raises(DataError):
        resumed.message(check_id=card["id"], decision="approve")


def test_delayed_creation_will_not_consume_new_current(application):
    m = machine(application)
    plan = pending(m, [(DRAFT, {}), (DRAFT, NEW)])
    other = application.state.preprocess_runner.drafts.create(m.session_id)["draft_id"]
    resumed = machine(application, sid=m.session_id)
    events = run(resumed, plan_id=plan, action="approve")
    assert events[-1][1]["code"] == "DRAFT_BINDING_CHANGED" and count(resumed, DRAFT) == 1
    assert drafts(resumed) == ([other], other)
    assert resumed.store.steps(m.session_id)[0]["status"] == "error"


def test_permission_revoked_before_task_dispatch(application, monkeypatch):
    task = str(uuid4())
    m = machine(application, enable_kit("annotation"), tool(TASK, dict(task_id=task, action="retry_failed")))
    tasks = task_service(m, task)
    before = m._execute

    def revoke(row, item, **kwargs):
        if item["name"] == TASK:
            tasks.receipts[task]["grant"]["status"] = "revoked"
        return before(row, item, **kwargs)

    monkeypatch.setattr(m, "_execute", revoke)
    events = run(m)
    assert events[-1][1]["code"] == "OPERATION_NOT_AUTHORIZED"
    tasks.retry.assert_not_called()


def test_unknown_write_outcome_cannot_trigger_model_retry(application):
    m = machine(application, enable_kit("preprocess_recipe"), tool(DRAFT, NEW), tool(DRAFT, NEW))
    original = type(m.tools).invoke.__get__(m.tools)

    def lose_result(name, args):
        value = original(name, args)
        if name == DRAFT:
            raise DataError("EXPERIMENT_SOURCE_INVALID", "未知")
        return value

    m.tools.invoke.side_effect = lose_result
    events = run(m)
    assert events[-1][1]["code"] == "EXPERIMENT_SOURCE_INVALID" and m.llm.chat.call_count == 2
    assert len(drafts(m)[0]) == count(m, DRAFT) == 1 and m.store.steps(m.session_id)[-1]["status"] == "error"


def test_legacy_read_counts_defaults_before_human_approval(application):
    m = machine(application, tool(PAGE, {"limit": 32}))
    row = m.store.new_round(m.session_id, TEXT, [dict(id="old", name=PAGE, arguments={})])
    m.store.add_step(row, PAGE, {}, "ok", {"offset": 0}, 0)
    m.store.round_status(row["id"], "done")
    current = m.store.new_round(m.session_id, TEXT, [dict(id="next", name=PAGE, arguments={"offset": 0})],
                                turn_id=row["id"])
    pending_step = m.store.add_step(current, PAGE, {"offset": 0}, "human_check_pending", {}, 0, tool_call_id="next")
    events = run(m, check_id=pending_step["id"], decision="approve")
    assert events[-1][1]["code"] == "AGENT_NO_PROGRESS"
    assert len(summaries(m, PAGE)) == 2 and count(m, PAGE) == 1


def test_forged_read_flag_rejects_entire_group(application):
    m = machine(application, enable_kit("preprocess_recipe"),
                proposal((DRAFT, NEW), (DRAFT, {"effect": "read", "new_plan": True})))
    events = run(m)
    assert events[-1][0] == "done" and count(m, DRAFT) == 0
    step = m.store.steps(m.session_id)[-1]
    assert step["status"] == "rejected" and json.loads(step["result_summary"])["error"] == "TOOL_ARGS_INVALID"
    assert set(json.loads(step["arguments_json"])) == {"_raw_bytes", "_raw_sha256"}
    assert drafts(m) == ([], None)
