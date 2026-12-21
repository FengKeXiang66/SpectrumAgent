"""Draft effects across plan slices, human checks and request replays."""
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent.agent import workflow
from spectrumagent.agent.effects import decide_group
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.tools import recipe_drafts
from test_a02_effects import (
    DRAFT, END, PAGE, application, count, drafts, enable_kit, machine, proposal,
    recipes, run, summaries, workspace,
)

UPDATE = "preprocess.draft_update"
SAVE = "preprocess.draft_save"
TEXT = "修改当前草稿名称，保存到指定配方并查看该配方草稿。"


def get(source, **options):
    return DRAFT, dict(source_recipe_version_id=source, **options)


@pytest.fixture
def pair(application):
    first, second = recipes(application)
    return first["versions"][0]["id"], second["versions"][0]["id"], second["id"]


def change(old, pair):
    _, b, recipe = pair
    return [(UPDATE, dict(draft_id=old, expected_revision=1, name="工作区方案")),
            (SAVE, dict(draft_id=old, expected_revision=2, recipe_id=recipe)), get(b)]


def card(m, entries, status="plan_check", **options):
    m.tools.user_content = TEXT
    calls = [dict(id=str(uuid4()), name=name, arguments=args) for name, args in entries]
    group = decide_group(m.tools, calls)
    row = m.store.new_round(m.session_id, TEXT, calls, status, draft_bindings=group.bindings, **options)
    return row, group


@pytest.mark.parametrize("case", ["change-source", "same-source", "read-write-write", "duplicate"])
def test_history_rebuild_and_replay(application, pair, case, monkeypatch):
    a, b, _ = pair
    service = application.state.preprocess_runner.drafts
    m = machine(application)
    sid = m.session_id
    old = service.create(sid, b if case == "same-source" else a)
    saving = case in {"change-source", "same-source"}
    duplicate = case == "duplicate"
    if saving:
        entries = change(old["draft_id"], pair)
    elif duplicate:
        entries = [get(b, new_plan=True)] * 2
    else:
        entries = [get(a), get(b), get(a, new_plan=False)]
    for name in ("create", "update", "save"):
        monkeypatch.setattr(service, name, Mock(wraps=getattr(service, name)))
    m.llm.chat.side_effect = [enable_kit("preprocess_recipe"), proposal(*entries), END]

    def fresh(request):
        resumed = machine(application, sid=sid)
        resumed.llm = m.llm
        resumed.tools.request_id = request
        return resumed

    history = SessionHistory(application.state.agent_sessions)
    factory = Mock(side_effect=fresh)
    body = dict(content=TEXT if saving else "请核对当前工作区。")
    rid = str(uuid4())
    events = list(history.execute(sid, body, factory, rid))
    if not workflow.OPEN_ACCESS:
        kind, plan = events[-1]
        assert kind == "plan" and len(plan["steps"]) == len(entries)
        assert service.get(sid) == old and drafts(m) == ([old["draft_id"]], old["draft_id"])
        assert service.create.call_count == service.update.call_count == service.save.call_count == 0
        body, rid = dict(plan_id=plan["plan_id"], action="approve"), str(uuid4())
        events += list(SessionHistory(application.state.agent_sessions).execute(sid, body, factory, rid))
    expected = ("error", "AGENT_NO_PROGRESS") if duplicate else ("done", None)
    assert (events[-1][0], events[-1][1].get("code")) == expected
    steps = m.store.steps(sid)
    ids, current = drafts(m)
    replay = list(history.execute(sid, body, factory, rid))
    assert (replay[-1][0], replay[-1][1].get("code")) == expected
    assert factory.call_count == (1 if workflow.OPEN_ACCESS else 2)
    assert steps == m.store.steps(sid) and drafts(m) == (ids, current)
    assert "draft_bindings_json" not in json.dumps(events + replay)
    assert not m.store.pending(sid)
    assert [(s["tool"], s["status"]) for s in steps[1:]] == [
        (name, "ok") for name, _ in (entries[:1] if duplicate else entries)]
    assert ids[0] == old["draft_id"] and current == ids[-1]
    reads = summaries(m, DRAFT)
    assert service.update.call_count == service.save.call_count == int(saving)
    assert service.create.call_count == len(ids) - 1
    if saving:
        assert ids == [current] and reads[0]["draft_id"] == current
        assert service.get(sid)["revision"] == reads[0]["revision"] == 3
        assert service.get(sid)["source_recipe_version_id"] == reads[0]["source_recipe_version_id"] == b
    else:
        assert [r["draft_id"] for r in reads] == ([current] if duplicate else ids)
        assert [service.get(sid, i)["source_recipe_version_id"] for i in ids] == (
            [a, b] if duplicate else [a, b, a])
    with connect_database(m.store.database) as db:
        for table in ("agent_round", "agent_session_request"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE session_id=? AND status='running'", (sid,)).fetchone()


@pytest.mark.parametrize("action,ref,executed", [
    ("reject", None, []), ("skip", 2, [UPDATE]), ("skip", 3, [UPDATE, SAVE]),
    ("rollback", 1, [UPDATE, SAVE, DRAFT]), ("rollback", 3, []),
])
def test_save_plan_slices(application, pair, action, ref, executed):
    m = machine(application)
    service = application.state.preprocess_runner.drafts
    a, b, _ = pair
    old = service.create(m.session_id, a)["draft_id"]
    row, _ = card(m, change(old, pair))
    events = run(m, plan_id=row["id"], action=action, step_ref=ref, reason="核对范围")
    if action == "rollback" and ref == 3:
        assert events[-1][1]["code"] == "DRAFT_BINDING_CHANGED"
        assert m.store.pending(m.session_id)[0]["id"] == row["id"]
        assert run(m, plan_id=row["id"], action="reject", reason="重新核对")[-1][0] == "done"
    else:
        assert events[-1][0] == "done", events
    assert [s["tool"] for s in m.store.steps(m.session_id)] == executed
    assert drafts(m) == ([old], old)
    draft = service.get(m.session_id)
    assert draft["source_recipe_version_id"] == (b if SAVE in executed else a)
    assert draft["revision"] == 1 + len(set(executed) & {UPDATE, SAVE})


@pytest.mark.parametrize("interference", ["pointer", "revision", "failed-save", "wrong-receipt", "after-save"])
def test_delayed_save_never_substitutes_a_draft(application, pair, interference, monkeypatch):
    m = machine(application)
    service = application.state.preprocess_runner.drafts
    sid = m.session_id
    a, b, _ = pair
    old = service.create(sid, a)["draft_id"]
    row, _ = card(m, change(old, pair))
    stream = m.message(plan_id=row["id"], action="approve")
    other = service.create(sid, b, new_plan=True)["draft_id"]
    if interference == "revision":
        service.update(sid, old, 1, metadata={"name": "外部修改"})
    elif interference == "failed-save":
        assert next(stream)[1]["tool"] == UPDATE
        service.update(sid, old, 2, metadata={"name": "外部修改"})
    elif interference == "wrong-receipt":
        save = service.save
        monkeypatch.setattr(service, "save", lambda *args, **kwargs: {
            **save(*args, **kwargs), "draft_id": other})
    elif interference == "after-save":
        assert next(stream)[1]["tool"] == UPDATE
        assert next(stream)[1]["tool"] == SAVE
        with connect_database(m.store.database) as db:
            db.execute("UPDATE recipe_draft SET source_recipe_version_id=? WHERE draft_id=?", (a, old))
    events = list(stream)
    assert drafts(m) == ([old, other], other)
    if interference == "pointer":
        assert events[-1][0] == "done" and summaries(m, DRAFT)[0]["draft_id"] == old
        assert service.get(sid, old)["revision"] == 3
    else:
        conflict = interference in {"revision", "failed-save"}
        assert not summaries(m, DRAFT) and count(m, DRAFT) == int(interference == "after-save")
        if conflict:
            assert events[-1][0] == "clarify" and events[-1][1]["task_result"] == "needs_input"
            failed = m.store.steps(sid)[-1]
            assert failed["status"] == "error" and failed["tool"] == (UPDATE if interference == "revision" else SAVE)
            result = json.loads(failed["result_summary"])
            assert result["error"] == "RECIPE_DRAFT_REVISION_CONFLICT"
            assert result["latest_revision"] == service.get(sid, old)["revision"] == (2 if interference == "revision" else 3)
            assert service.get(sid, old)["source_recipe_version_id"] == a
            assert count(m, SAVE) == int(interference == "failed-save")
        else:
            assert events[-1][0] == "error" and events[-1][1]["code"] == "DRAFT_BINDING_CHANGED"


@pytest.mark.parametrize("keep_target", [True, False])
def test_rollback_only_projects_a_save_of_the_bound_draft(application, pair, keep_target):
    m = machine(application)
    service = application.state.preprocess_runner.drafts
    a, b, recipe = pair
    other, old = [service.create(m.session_id, a, new_plan=True)["draft_id"] for _ in range(2)]
    targets = (other, old) if keep_target else (old, other)
    entries = [(SAVE, dict(draft_id=i, expected_revision=1, recipe_id=recipe)) for i in targets]
    row, _ = card(m, [*entries, get(b)])
    events = run(m, plan_id=row["id"], action="rollback", step_ref=2, reason="只执行后两项")
    assert drafts(m) == ([other, old], old) and service.get(m.session_id, other)["revision"] == 1
    if keep_target:
        assert events[-1][0] == "done" and count(m, SAVE) == 1
        assert summaries(m, DRAFT)[0]["draft_id"] == old
        assert service.get(m.session_id)["source_recipe_version_id"] == b
    else:
        assert events[-1][1]["code"] == "DRAFT_BINDING_CHANGED"
        assert count(m, SAVE) == count(m, DRAFT) == 0
        assert run(m, plan_id=row["id"], action="reject", reason="重新核对")[-1][0] == "done"


@pytest.mark.parametrize("changed", [False, True])
def test_human_resume_distinguishes_completed_read_and_save(application, pair, changed):
    m = machine(application)
    sid = m.session_id
    a, b, _ = pair
    service = application.state.preprocess_runner.drafts
    old = service.create(sid, a)["draft_id"]
    update, save, read = change(old, pair)
    row, group = card(m, [get(a), update, save, (PAGE, {}), read], "running")
    for index, call in enumerate(group.calls[:3]):
        _, error = m._execute(row, call, binding=group.binding(index, m.store.steps(sid)))
        assert not error
    pending = m.store.add_step(row, PAGE, {}, "human_check_pending", {}, 0, tool_call_id=group.calls[3]["id"])
    if changed:
        with connect_database(m.store.database) as db:
            db.execute("UPDATE recipe_draft SET source_recipe_version_id=? WHERE draft_id=?", (a, old))
    resumed = machine(application, sid=sid)
    events = run(resumed, check_id=pending["id"], decision="approve")
    assert count(resumed, SAVE) == count(resumed, UPDATE) == 0
    if changed:
        assert events[-1][1]["code"] == "DRAFT_BINDING_CHANGED"
        assert count(resumed, PAGE) == count(resumed, DRAFT) == 0
        assert run(resumed, check_id=pending["id"], decision="reject")[-1][0] == "done"
    else:
        assert events[-1][0] == "done" and count(resumed, PAGE) == count(resumed, DRAFT) == 1
        assert [s["source_recipe_version_id"] for s in summaries(m, DRAFT)] == [a, b]
    assert drafts(m) == ([old], old) and service.get(sid)["revision"] == 3


@pytest.mark.parametrize("seed,split", [(True, True), (False, True), (False, False)])
def test_same_arguments_across_batches_and_approval(application, pair, seed, split):
    a, b, _ = pair
    entries = [get(a), get(b), get(a, new_plan=False, draft_id=None)]
    replies = [proposal(entries[0]), proposal(*entries[1:])] if split else [proposal(*entries)]
    m = machine(application, enable_kit("preprocess_recipe"), *replies)
    service = application.state.preprocess_runner.drafts
    if seed:
        service.create(m.session_id, a)
    events = run(m)
    if not workflow.OPEN_ACCESS:
        assert events[-1][0] == "plan"
        assert count(m, DRAFT) == int(split) and len(drafts(m)[0]) == int(split)
        events = run(m, plan_id=events[-1][1]["plan_id"], action="approve")
    if seed:
        assert events[-1][0] == "done"
    else:
        assert events[-1][1]["code"] == "AGENT_NO_PROGRESS"
    ids, current = drafts(m)
    assert count(m, DRAFT) == len(ids) == (3 if seed else 2)
    assert current == ids[-1] and [s["draft_id"] for s in summaries(m, DRAFT)] == ids
    assert [service.get(m.session_id, i)["source_recipe_version_id"] for i in ids] == [a, b, a][:len(ids)]
    assert not m.store.pending(m.session_id)


def test_read_bound_to_a_creation_receipt_does_not_spend_a_write(application, pair):
    a, b, _ = pair
    m = machine(application)
    row, group = card(m, [get(a, new_plan=True), get(a), get(b), get(a)])
    assert group.bindings == {"0": None, "1": 0, "2": None, "3": None}
    assert run(m, plan_id=row["id"], action="approve")[-1][0] == "done"
    ids, current = drafts(m)
    assert len(ids) == 3 and current == ids[-1]
    assert [s["draft_id"] for s in summaries(m, DRAFT)] == [ids[0], *ids]


def test_projection_failure_blocks_another_write_after_resume(application, pair, monkeypatch):
    a, b, _ = pair
    m = machine(application, enable_kit("preprocess_recipe"), proposal(get(a)), proposal(get(a)))
    service = application.state.preprocess_runner.drafts
    with monkeypatch.context() as patch:
        patch.setattr(recipe_drafts, "summary", Mock(side_effect=ValueError("private")))
        events = run(m)
    assert events[-1][1]["code"] == "TOOL_RESULT_INVALID"
    assert m.llm.chat.call_count == 2 and count(m, DRAFT) == 1
    failed = m.store.steps(m.session_id)[-1]
    assert failed["status"] == "error" and json.loads(failed["result_summary"]) == {
        "error": "TOOL_RESULT_INVALID", "handler_completed": True, "effects_rolled_back": False}
    old = service.get(m.session_id)["draft_id"]
    other = service.create(m.session_id, b)["draft_id"]
    turn = m.store.steps(m.session_id)[0]["round_id"]
    resumed = machine(application, sid=m.session_id)
    row, _ = card(resumed, [get(a, new_plan=False)], turn_id=turn)
    assert run(resumed, plan_id=row["id"], action="approve")[-1][1]["code"] == "AGENT_NO_PROGRESS"
    assert count(resumed, DRAFT) == 0 and drafts(m) == ([old, other], other)


@pytest.mark.parametrize("evidence", ["legacy", "wrong-slot", "missing-result", "failed", "bound"])
def test_repeat_uses_only_proven_reads_from_original_slot(application, pair, evidence):
    a, b, _ = pair
    m = machine(application)
    sid = m.session_id
    service = application.state.preprocess_runner.drafts
    old = service.create(sid, a)["draft_id"]
    args = get(a)[1]
    calls = [dict(id="excluded", name=PAGE, arguments={}), dict(id="read", name=DRAFT, arguments=args)]
    bindings = None if evidence == "legacy" else {"0" if evidence == "wrong-slot" else "1": old}
    prior = m.store.new_round(sid, TEXT, calls, draft_bindings=bindings)
    m.store.add_plan_action(prior, "rollback", 2, "只读第二项")
    receipt = {} if evidence == "missing-result" else dict(draft_id=old, source_recipe_version_id=a)
    m.store.add_step(prior, DRAFT, args, "error" if evidence == "failed" else "ok", receipt, 0,
                     tool_call_id="read")
    m.store.round_status(prior["id"], "error" if evidence == "failed" else "done")
    other = service.create(sid, b)["draft_id"]
    row, _ = card(m, [get(a, new_plan=False)], turn_id=prior["id"])
    events = run(m, plan_id=row["id"], action="approve")
    if evidence == "bound":
        assert events[-1][0] == "done" and count(m, DRAFT) == 1
        ids, current = drafts(m)
        assert ids == [old, other, current] and service.get(sid)["source_recipe_version_id"] == a
    else:
        assert events[-1][1]["code"] == "AGENT_NO_PROGRESS"
        assert count(m, DRAFT) == 0 and drafts(m) == ([old, other], other)
