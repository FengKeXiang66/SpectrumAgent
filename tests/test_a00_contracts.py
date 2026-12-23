"""A00 business contracts. Deliberately red on outstanding A01/A02 defects."""
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent.agent import annotation_dialogue, step_plan
from spectrumagent.agent.scope import ScopedToolRegistry
from spectrumagent.agent.tool_context import owner_session
from spectrumagent.data import DataError
from test_data_intake import source
from test_experiment_conversation import application, workspace, ScriptedModel, tool
from test_preprocessing_editor import client_session
from test_regression_plan import prepared, read, save, submit


def test_regression_form_and_tool_obey_step(prepared):
    p = prepared
    assert save(p)["reply_status"] == "replied"
    assert submit(p, "review")["reply_status"] == "replied"
    plan = read(p)
    assert plan["status"] == "reviewed" and plan["review_digest"]
    db_path, sid = p["plans"].database, p["sid"]
    step_plan.prepare(db_path, sid, "每步确认【第一步】只保存草稿，不执行训练【第二步】确认训练")
    before = step_plan.read(db_path, sid)
    assert before["step"] == 0
    state = p["app"].state
    scoped = ScopedToolRegistry(state.agent_tools, state.agent_sessions, sid)
    args = dict(expected_revision=plan["revision"], review_digest=plan["review_digest"])
    with pytest.raises(DataError) as denied:
        scoped.preflight_group([dict(name="modeling.regression_plan_execute", arguments=args)])
    assert denied.value.code == "PLAN_STEP_BOUNDARY"
    with connect_database(db_path) as db:
        assert db.execute("SELECT count(*) FROM training_run").fetchone()[0] == 0
    reply = submit(p, "execute", revision=plan["revision"], review_digest=plan["review_digest"])
    with connect_database(db_path) as db:
        count = db.execute("SELECT count(*) FROM training_run").fetchone()[0]
        status, summary = db.execute("SELECT status,result_summary FROM agent_step WHERE session_id=? "
                                     "AND tool='modeling.regression_form' ORDER BY rowid DESC LIMIT 1",
                                     (sid,)).fetchone()
    assert step_plan.read(db_path, sid)["step"] == 0
    assert (count, read(p)["status"], status, json.loads(summary).get("error"), reply["reply_status"]) == (
        0, "reviewed", "error", denied.value.code, "needs_input")


def test_draft_get_creates_reuses_and_reads(application):
    state = application.state
    sid = state.agent_sessions.create()["id"]
    name = "preprocess.draft_get"

    def get(**arguments):
        return state.agent_tools.invoke(name, arguments)["draft_id"]

    token = owner_session.set(sid)
    try:
        first = get()
        assert get() == first
        second = get(new_plan=True)
        assert second != first
        assert get(draft_id=first) == first
        assert get() == second
        with connect_database(state.experiments.paths.database) as db:
            assert db.execute("SELECT count(*) FROM recipe_draft WHERE owner_session_id=?", (sid,)).fetchone()[0] == 2
    finally:
        owner_session.reset(token)


def test_save_annotation_only_guides(application, tmp_path, monkeypatch):
    state = application.state
    images, _ = source(tmp_path, 1)
    cube = str(state.dataset_registry.import_path(str(images/"plastic0.hdr")).datasets[0].id)
    save_call = Mock(side_effect=AssertionError("Assistant cannot save"))
    monkeypatch.setattr(state.annotation_sessions, "save", save_call)
    result = state.agent_tools.invoke("workspace.save_annotation", {"cube_id": cube})
    assert (result["status"], result["next_tool"]) == ("review_required", "annotations.open")
    save_call.assert_not_called()
    with connect_database(state.experiments.paths.database) as db:
        assert db.execute("SELECT count(*) FROM annotation_version WHERE cube_id=?", (cube,)).fetchone()[0] == 0


@pytest.mark.parametrize(("action", "operation"), [
    ("get", "view"), ("cancel", "cancel"), ("retry_failed", "failed"), ("continue_remaining", "remaining"),
])
def test_annotation_task_dispatch(application, action, operation):
    state = application.state
    sid = state.agent_sessions.create()["id"]
    state.agent_sessions.activate(sid)
    tasks = Mock(spec=["view", "cancel", "retry", "receipts", "context"])
    task, request = str(uuid4()), str(uuid4())
    tasks.receipts = {task: {"grant": {"session_id": sid}}}
    tasks.view.return_value = tasks.cancel.return_value = dict(task_id=task, counts={"ok": 1})
    scoped = ScopedToolRegistry(state.agent_tools, state.agent_sessions, sid, tasks=tasks, request_id=request)
    tasks.context.return_value = [{"task_id": task}]
    scoped.user_content = {"get":"查看准备任务", "cancel":"取消准备任务",
                           "retry_failed":"重试失败项", "continue_remaining":"继续未完成项"}[action]
    scoped.invoke("annotations.task", dict(task_id=task, action=action))
    if action == "cancel":
        tasks.cancel.assert_called_once_with(sid, task)
        tasks.view.assert_not_called()
    else:
        tasks.cancel.assert_not_called()
        tasks.view.assert_called_once_with(sid, task)
    if action in {"get", "cancel"}:
        tasks.retry.assert_not_called()
    else:
        tasks.retry.assert_called_once_with(sid, task, request, tasks.receipts[task]["grant"], operation)


@pytest.mark.parametrize(("name", "arguments", "read_only"), [
    ("workspace.current", {"offset": 32}, True),
    ("workspace.save_annotation", {"cube_id": "sample"}, True),
    ("preprocess.draft_get", {"draft_id": "existing"}, True),
    ("preprocess.draft_get", {"new_plan": True}, False),
    ("annotations.task", {"task_id": "task", "action": "get"}, True),
    ("annotations.task", {"task_id": "task", "action": "cancel"}, False),
    ("annotations.task", {"task_id": "task", "action": "retry_failed"}, False),
    ("annotations.task", {"task_id": "task", "action": "continue_remaining"}, False),
], ids=["page", "save-guide", "existing", "new", "get", "cancel", "retry", "continue"])
def test_loop_write_count_matches_effect(application, name, arguments, read_only):
    tools = application.state.agent_tools
    validated = tools.validate(name, arguments).model_dump(mode="json")
    effect = tools.resolve(name).policy.effect(validated)
    assert (not effect.writes) == read_only, (name, arguments)


@pytest.mark.parametrize("scenario", ["confirm", "cancel", "expire", "switch", "online"])
def test_label_preview_needs_live_user(application, scenario):
    state = application.state
    client, sid = client_session(application)
    service = state.agent_sessions
    service.activate(sid)
    if scenario == "online":
        model = ScriptedModel(tool("labels.plan", {"names": ["PE", "PET"]}))
        state.agent_llm_factory = lambda owner: model
    else:
        state.agent_llm_factory = lambda owner: None

    def send(text, request=None, *, expected="replied"):
        response = client.post(f"/api/v1/agent/sessions/{sid}/messages",
                               json=dict(content=text, request_id=request or str(uuid4())))
        assert response.status_code == 200, response.text
        rows = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert rows[-1]["reply_status"] == expected, rows
        return rows

    def labels():
        with connect_database(service.database) as db:
            return db.execute("SELECT name FROM label ORDER BY name").fetchall()

    send("创建标签：PE、PET", expected="needs_confirmation")
    card = annotation_dialogue.session_state(service, sid).card
    assert card["kind"] == "labels" and labels() == []
    ref = card["review_ref"]
    confirm = "确认创建标签 #"+ref
    if scenario == "cancel":
        send("取消当前方案 #"+ref)
    elif scenario == "expire":
        service.annotation_dialogue[sid].pending.expires = 0
    elif scenario == "switch":
        service.activate(service.create()["id"])
        service.activate(sid)
    else:
        if scenario == "online":
            assert len(model.requests) == 1
        request = str(uuid4())
        send(confirm, request)
        assert labels() == [("PE",), ("PET",)]
        send(confirm, request)
        send(confirm)
        assert labels() == [("PE",), ("PET",)]
        return
    rows = send(confirm)
    assert any(row.get("status") == "error" and row["tool"] == "annotation.review" for row in rows)
    assert labels() == []


def test_ambiguous_text_cannot_choose_between_generic_cards(application):
    from test_experiment_conversation import machine_for
    from spectrumagent.agent.llm import ChatResult

    service = application.state.agent_sessions
    sid = service.create()["id"]
    store = service.store
    # Use harmless reads so even an incorrect approval cannot start work.
    calls = [dict(id="read", name="datasets.list", arguments={})]
    plan = store.new_round(sid, "核对计划", calls, "plan_check")
    human = store.new_round(sid, "另一个任务", calls)
    store.add_step(human, "datasets.list", {}, "human_check_pending", {}, 0, tool_call_id="read")
    model = ScriptedModel(ChatResult(content="请选择具体卡片。", finish_reason="stop"))
    events = list(machine_for(application, sid, model).message(content="确认"))
    assert events[-1][0] != "error", events
    with connect_database(service.database) as db:
        statuses = dict(db.execute("SELECT id,status FROM agent_round WHERE session_id=?", (sid,)))
    assert (statuses[plan["id"]], statuses[human["id"]]) == ("plan_check", "human_check")
    assert not any(k == "step" and v["status"] == "ok" for k, v in events)


def test_cancel_chat_then_replay_unfinished_business_receipt(application):
    from spectrumagent.agent.session_history import SessionHistory
    from spectrumagent.preprocess import submissions
    from test_experiment_conversation import machine_for

    service = application.state.agent_sessions
    sid = service.create()["id"]
    history = SessionHistory(service)
    rid = str(uuid4())
    body = {"content": "查询任务"}
    stream = history.execute(sid, body, lambda _: machine_for(application, sid, ScriptedModel()), rid)
    # Simulate a committed task awaiting dispatch before the SSE reply is saved.
    ref, source = submissions.conversation_submission(service.database, sid, str(uuid4()), rid)
    submission = submissions.Submission(ref, "0", sid, source)
    with connect_database(service.database) as db:
        db.execute("BEGIN IMMEDIATE")
        op, created = submissions.begin(db, submission, "preprocess.run", {"sample": "fixture"})
        assert created
    assert history.cancel(sid, rid)["cancel_requested"]
    assert list(stream)[-1][1]["code"] == "REQUEST_INTERRUPTED"
    assert history.request_state(sid, rid)["status"] == "interrupted"
    reentered = Mock(side_effect=AssertionError("Must not rerun the proposal"))
    restored = SessionHistory(service)
    for _ in range(2):
        step, end = list(restored.execute(sid, body, reentered, rid))
        assert step[0] == "step" and step[1]["operation_receipt"]
        assert step[1]["result_summary"] == dict(operation_id=op["operation_id"],
                                                status="registered", recovered=True)
        assert step[1]["status"] == "pending" and end[0] == "done"
    reentered.assert_not_called()
    with connect_database(service.database) as db:
        assert db.execute("SELECT status FROM business_operation WHERE submission_ref=?", (ref,)).fetchall() == [
            ("registered",)]
        assert db.execute("SELECT count(*) FROM agent_session_event WHERE session_id=? "
                          "AND origin='business_receipt'", (sid,)).fetchone()[0] == 1


def test_annotation_buttons_bind_live_request_and_card(application, monkeypatch):
    client, sid = client_session(application)
    service = application.state.agent_sessions
    service.activate(sid)
    application.state.agent_llm_factory = lambda owner: None

    def post(request=None, **body):
        response = client.post(f"/api/v1/agent/sessions/{sid}/messages",
                               json=dict(request_id=request or str(uuid4()), **body))
        assert response.status_code == 200, response.text
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    def card():
        return annotation_dialogue.session_state(service, sid).card

    def labels():
        with connect_database(service.database) as db:
            return db.execute("SELECT name FROM label ORDER BY name").fetchall()

    post(content="创建标签：PE、PET")
    action = dict(kind="annotation_card", operation="labels", card_ref=card()["review_ref"])
    monkeypatch.setattr(annotation_dialogue.Turn, "local_choice", lambda self: pytest.fail("parsed UI text"))
    stale = post(ui_action=dict(action, card_ref="f"*32))
    assert any(r.get("status") == "error" for r in stale) and not labels()
    # Replacing an admitted action with another one of the same display name must fail.
    from spectrumagent.agent import ui_actions
    with monkeypatch.context() as patch:
        dispatch = ui_actions.dispatch
        patch.setattr(ui_actions, "dispatch", lambda machine, _: dispatch(machine, action))
        forged = post(ui_action=dict(action, card_ref="e"*32))
        assert any(r.get("status") == "error" for r in forged) and not labels()
    request = str(uuid4())
    post(request, ui_action=action)
    assert labels() == [("PE",), ("PET",)]
    post(request, ui_action=action)
    assert labels() == [("PE",), ("PET",)]
    post(ui_action=dict(kind="annotation_catalog", operation="catalog"))
    close = dict(kind="annotation_card", operation="close", card_ref=card()["view_ref"])
    post(ui_action=dict(kind="annotation_catalog", operation="rounds"))
    post(ui_action=close)
    assert card()["kind"] == "rounds"
    post(ui_action=dict(close, card_ref=card()["view_ref"]))
    assert not card()
