"""Run explicitly in the child only. Every recorded request is synthetic."""
import copy
import json
import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from spectrumagent.agent import llm, workflow
from spectrumagent.agent.execution import RequestCancelled, RequestControl
from spectrumagent.agent.state import AgentStore
from test_a01_admission import card
from test_experiment_conversation import application, config_for, machine_for, tool, workspace
from test_project_storage import make_project


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from spectrumagent.agent.open_access import MAX_TOOL_CALLS, OPEN_ACCESS
    assert OPEN_ACCESS == (os.environ["SPECTRUMAGENT_OPEN_ACCESS"] == "1")
    assert workflow.MAX_TOOL_CALLS == MAX_TOOL_CALLS == (256 if OPEN_ACCESS else 32)
    monkeypatch.setenv("SPECTRUMAGENT_PERMANENT_ROOT", str(tmp_path / "settings"))
    monkeypatch.setattr(llm, "_credentials", llm._Credentials())


def marker():
    return "fixture_" + uuid4().hex


def configure(database, enabled=True):
    llm.write_settings(database, llm.LLMSettings(
        base_url="https://mock.invalid/v1", model="mock", egress_enabled=enabled, max_tokens="256"))


def send(client, mode, messages, tools):
    if mode == "controlled":
        return client.chat_cancellable(messages, tools, RequestControl(str(uuid4())))
    return client.chat(messages, tools, stream=mode == "stream")


def last_call(client, status, error, http=None):
    with connect_database(client.database) as db:
        rows = db.execute("SELECT status,error,http_status FROM llm_call WHERE id=?",
                          (client.last_audit_id,)).fetchall()
    assert [tuple(r) for r in rows] == [(status, error, http)]


def assert_private(values, *markers):
    # Do not put the offending content in assertion diagnostics.
    if any(token in str(values) for token in markers):
        pytest.fail("synthetic value crossed the boundary", pytrace=False)


def history(args):
    return dict(role="assistant", content=None, tool_calls=[
        dict(id="original", type="function", function=dict(
            name="datasets.list", arguments=json.dumps(args) if not isinstance(args, str) else args))])


def schema():
    return [dict(type="function", function=dict(
        name="tools.enable_kit", description="开启套件", parameters=dict(
            type="object", properties={"kit": {"type": "string", "enum": ["admin"]}},
            additionalProperties=False))),
        dict(type="function", function=dict(name="settings.llm_set", description="API Key 字段说明",
            parameters=dict(type="object", properties={
                "api_key": dict(anyOf=[{"type": "string", "maxLength": 2000}, {"type": "null"}],
                                default=None),
                "version": dict(type="string", pattern=r"^\d+$")},
                additionalProperties=False)))]


MODES = ["sync", "stream", "controlled"]


@pytest.mark.parametrize("mode", MODES)
def test_checked_wire_and_late_injection(application, mode, monkeypatch):
    db = application.state.experiments.paths.database
    sid = application.state.agent_sessions.create()["id"]
    configure(db)
    auth, token = marker(), marker()
    llm.set_api_key(auth)
    sent = []

    def respond(request):
        if request.headers.get("authorization") != "Bearer " + auth:
            pytest.fail("missing controlled header", pytrace=False)
        body = json.loads(request.content)
        assert_private(body, auth, token)
        sent.append(body)
        call = dict(id="response", type="function", function=dict(
            name="sa_tools__enable_kit", arguments='{"kit":"admin"}'))
        if mode == "stream":
            data = {"choices": [dict(index=0, delta=dict(tool_calls=[dict(call, index=0)]),
                                     finish_reason="tool_calls")]}
            return httpx.Response(200, text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [
            dict(message=dict(content=None, tool_calls=[call]), finish_reason="tool_calls")]})

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond), session_id=sid)
    prose = "NPZ/MAT 和 S/I，kind:'csv'；PE/PET、分类/回归；进度 1/3。S1 / I2"
    args = {"expected_revision": 7, "source_refs": ["S1", "I2"]}
    messages = [dict(role="system", content=prose), dict(role="user", content="核对历史"),
                dict(history(args), reasoning_content="核对 S1/I2"),
                dict(role="tool", tool_call_id="original", content='{"count":3}'),
                dict(role="assistant", content="已核对"), dict(role="user", content="展开管理")]
    tools = schema()
    original = copy.deepcopy((messages, tools))
    result = send(client, mode, messages, tools)
    assert (messages, tools) == original
    assert len(sent) == 1
    body = sent[0]
    assert body["stream"] == (mode == "stream") and body["max_tokens"] == 256
    assert body["messages"][0]["content"] == prose
    assert body["messages"][2]["reasoning_content"] == "核对 S1/I2"
    saved = body["messages"][2]["tool_calls"][0]
    assert saved["function"]["name"] == "sa_datasets__list"
    assert json.loads(saved["function"]["arguments"]) == args
    assert body["messages"][3]["tool_call_id"] == saved["id"] == "original"
    assert body["tools"][1]["function"]["parameters"] == tools[1]["function"]["parameters"]
    assert [c.name for c in result.tool_calls] == ["tools.enable_kit"]
    assert result.tool_calls[0].id == "response"
    last_call(client, "ok", None, 200)

    # Local confirmation may use a ticket. Raw history must never send it.
    unsafe = copy.deepcopy(messages)
    unsafe[2].update(history(dict(args, review_token="business-ref")))
    before = copy.deepcopy(unsafe)
    with pytest.raises(llm.LLMError) as blocked:
        send(client, mode, unsafe, tools)
    assert blocked.value.code == "EGRESS_BLOCKED"
    assert_private((str(blocked.value), blocked.value.as_dict()), auth, token, "business-ref")
    assert unsafe == before and (messages, tools) == original and len(sent) == 1
    last_call(client, "blocked", "EGRESS_BLOCKED")

    wire = llm._workflow_wire
    mapped = []

    def inject(*args):
        m, t, reverse = wire(*args)
        mapped.append(1)
        t[0]["function"]["description"] += json.dumps({"api_key": token})
        return m, t, reverse

    monkeypatch.setattr(llm, "_workflow_wire", inject)
    for enabled, code in [(True, "EGRESS_BLOCKED"), (False, "LLM_EGRESS_DISABLED")]:
        configure(db, enabled)
        with pytest.raises(llm.LLMError) as caught:
            send(client, mode, messages if enabled else [dict(role="user", content=[[1]])], tools)
        assert caught.value.code == code
        assert_private(caught.value.as_dict(), auth, token)
        last_call(client, "blocked", code)
    assert mapped == [1] and len(sent) == 1
    with connect_database(db) as conn:
        calls = conn.execute("SELECT * FROM llm_call WHERE session_id=?", (sid,)).fetchall()
        # One successful exchange, raw ticket, post-mapping injection, disabled egress.
        assert len(calls) == 4
        assert_private([tuple(r) for r in calls], auth, token, prose, "business-ref")


@pytest.mark.parametrize("mode", MODES)
def test_raw_structures_all_roles_and_limits(application, mode):
    db = application.state.experiments.paths.database
    configure(db)
    token, auth = marker(), marker()
    llm.set_api_key(auth)
    sent = []

    def respond(request):
        sent.append(1)
        raise AssertionError("unexpected HTTP")

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    private = {"api_key": token}
    escaped = json.dumps(private).replace("api_key", r"\u0061pi_key")
    path = "D:\\private folder\\" + token + ".hdr"
    cases = [([dict(role=role, content="NPZ/MAT；" + escaped)], [])
             for role in ("user", "system", "assistant", "tool")]
    for data in [path, r"\\server\share" + "\\" + token, f"/tmp/{token}", f"“C:/{token}”",
                 f"输入：/Users/{token}，继续", token + ".csv", f"../{token}", "label_map",
                 {"path": "samples/" + token}, r'"D:\temp' + token + '"', "//server/" + token,
                 json.dumps({"facts": [json.dumps(private)]}), json.dumps(escaped),
                 {"properties": {"api_key": {"type": "string", "default": token}}},
                 {"Authorization": "Bearer " + token}, "设置 API KEY 为 " + token, auth,
                 "嵌入 " + json.dumps([1, [2, 3]]), {"data": [[1, 2], [3, 4]]},
                 json.dumps({"grid": [[1]]}), {"layers": "[" * 60 + "]" * 60},
                 '{"k":' * 53 + "0" + "}" * 53, "x" * (4 * 1024 * 1024 + 1)]:
        cases.append(([dict(role="system", content=data)], []))
    for args in [private, {"x": escaped}, {"data": [1, [2]]}, {"source": path},
                 '{"api_key":"' + token + '","api_key":null}', '{"broken":']:
        cases.append(([history(args)], []))
    for role in ("assistant", "user"):
        cases.append(([dict(role=role, content=path + " [[1, 2]]")], []))
    # Raw paths in reasoning must fail closed before transport.
    for text in [path, r"\\server\share" + "\\" + token, "/tmp/" + token, escaped, auth, "Bearer " + token]:
        cases.append(([dict(history({}), reasoning_content=text)], []))
    for field, value in [("description", path), ("description", escaped), ("default", token),
                         ("examples", [token]), ("example", token)]:
        tools = schema()
        tools[1]["function"]["parameters"]["properties"]["api_key"][field] = value
        cases.append(([dict(role="user", content="核对")], tools))
    for index, (messages, tools) in enumerate(cases):
        with pytest.raises(llm.LLMError) as caught:
            send(client, mode, messages, tools)
        assert caught.value.code == "EGRESS_BLOCKED", index
        assert_private(caught.value.as_dict(), auth, token)
        last_call(client, "blocked", "EGRESS_BLOCKED")
    assert not sent
    with connect_database(db) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call").fetchone()[0] == len(cases)
        assert_private([tuple(row) for row in conn.execute("SELECT * FROM llm_call")], auth, token)


def test_real_kits_preserve_schema_and_references(application, monkeypatch):
    from spectrumagent.agent.tool_catalog import KIT_MEMBERS

    db = application.state.experiments.paths.database
    configure(db)
    native = []
    wire = llm._workflow_wire

    def record(messages, tools, available_names):
        native.append(copy.deepcopy(tools))
        return wire(messages, tools, available_names)

    monkeypatch.setattr(llm, "_workflow_wire", record)
    for kit in [None, *sorted(KIT_MEMBERS)]:
        sid = application.state.agent_sessions.create()["id"]
        application.state.agent_sessions.activate(sid)
        calls = []
        native.clear()

        def respond(request):
            payload = json.loads(request.content)
            calls.append(payload)
            if kit and len(calls) == 1:
                reply = dict(content=None, tool_calls=[dict(id="expand", type="function",
                    function=dict(name="sa_tools__enable_kit", arguments=json.dumps({"kit": kit})))])
                finish = "tool_calls"
            else:
                reply, finish = dict(content="完成"), "stop"
            return httpx.Response(200, json={"choices": [dict(message=reply, finish_reason=finish)]})

        client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond), session_id=sid)
        from test_model_planning import stream
        events = list(stream(application, sid, {"content": "你好"}, client, str(uuid4())))
        assert events[-1][0] == "done" and len(calls) == (2 if kit else 1)
        assert len(native) == len(calls)
        expected = native[-1]
        if kit == "steps":
            from spectrumagent.agent import step_plan
            assert not KIT_MEMBERS[kit]
            assert step_plan.TOOL == "steps.change"
            from spectrumagent.agent.tool_catalog import compact_schema
            for expanded, offered in enumerate(native):
                definition = step_plan.definition(None, expanded=bool(expanded))["function"]
                actual_step, = [t["function"] for t in offered if t["function"]["name"] == step_plan.TOOL]
                assert actual_step["parameters"] == compact_schema(definition["parameters"])
                assert ("later" in actual_step["parameters"]["properties"]) == bool(expanded)
        elif kit:
            assert {t["function"]["name"] for t in expected} & KIT_MEMBERS[kit]
        actual = calls[-1]["tools"]
        assert len(actual) == len(expected) > 0
        for original, mapped in zip(expected, actual):
            name = original["function"]["name"]
            assert mapped["function"]["name"] == "sa_" + name.replace(".", "__")
            assert mapped["function"]["parameters"] == original["function"]["parameters"]
        if kit:
            messages = calls[-1]["messages"]
            assert any(row.get("tool_call_id") == "expand" for row in messages)
            assert any(row.get("tool_calls", [{}])[0].get("id") == "expand" for row in messages)
        if kit == "admin":
            names = {t["function"]["name"] for t in actual}
            assert {"sa_settings__llm_get", "sa_projects__paths_get", "sa_datasets__delete_preview",
                    "sa_datasets__import"} <= names
            assert not names & {"sa_settings__llm_set", "sa_projects__paths_set", "sa_datasets__delete"}
            assert all("api_key" not in t["function"]["parameters"]["properties"] for t in actual)


def test_bound_paths_stay_local_across_turns(application, tmp_path):
    db = application.state.experiments.paths.database
    configure(db)
    sid = application.state.agent_sessions.create()["id"]
    application.state.agent_sessions.activate(sid)
    token = marker()
    directory = tmp_path / token
    directory.mkdir()
    config = config_for(directory)
    train, test = [config[part]["paths"][0] for part in ("train", "test")]
    requests = []

    def respond(request):
        assert_private(request.content, token)
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if len(requests) == 1:
            call = dict(name="sa_experiments__input_inspect", arguments='{"source_ref":"S1"}')
            reply = dict(content=None, tool_calls=[dict(id="bind", type="function", function=call)])
            finish = "tool_calls"
        else:
            reply, finish = dict(content="完成"), "stop"
        return httpx.Response(200, json={"choices": [dict(message=reply, finish_reason=finish)]})

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond), session_id=sid)
    machine = machine_for(application, sid, client)
    for text in (f'创建数值分类实验。训练 "{train}"，测试 "{test}"', "再核对一下当前信息"):
        assert list(machine.message(content=text))[-1][0] == "done"
    assert len(requests) == 3
    assert any(m["role"] == "user" and
               "训练 同一输入源（推理引用 I1；实验引用 S1），测试 同一输入源（推理引用 I2；实验引用 S2）" in m["content"]
               for m in requests[1])
    assert any(m.get("tool_call_id") == "bind" for m in requests[2])
    dialogue = application.state.agent_tools.experiment_dialogue
    sources = dialogue._read(sid)["sources"]
    if sources != {"S1": train, "S2": test}:
        pytest.fail("local binding changed", pytrace=False)


def test_user_paths_and_reasoning_copy_only(application):
    db = application.state.experiments.paths.database
    configure(db)
    token = marker()
    path = "D:\\some folder\\" + token + ".npz"
    messages = [dict(role="user", content=f"请读取“{path}”，使用 S1"), dict(role="assistant", content=path, reasoning_content=path)]
    original = copy.deepcopy(messages)
    calls = []

    def respond(request):
        assert_private(request.content, token)
        calls.append(json.loads(request.content))
        reply = dict(content="完成", reasoning_content=json.dumps({"api_key": token}))
        return httpx.Response(200, json={"choices": [dict(message=reply, finish_reason="stop")]})

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    with pytest.raises(llm.LLMError) as caught:
        client.chat(messages, [])
    assert caught.value.code == "EGRESS_BLOCKED" and not calls
    assert messages == original

    # Normal replay redacts the entire sensitive field before calling the client.
    messages[1]["reasoning_content"] = llm.redact_reasoning(path)
    original = copy.deepcopy(messages)
    result = client.chat(messages, [])
    assert messages == original and len(calls) == 1
    assert "S1" in calls[0]["messages"][0]["content"]
    assert calls[0]["messages"][1]["reasoning_content"] == "[敏感内容已隐藏]"
    assert calls[0]["messages"][1]["content"] == "本地输入源"
    assert result.reasoning_content and "隐藏" in result.reasoning_content
    assert_private(result.reasoning_content, token)
    assert llm.redact_reasoning("API Key 字段与 S/I") == "API Key 字段与 S/I"
    assert_private(llm.redact_reasoning("api_key=" + token), token)


def test_provider_errors_and_cancellation(application, caplog):
    db = application.state.experiments.paths.database
    configure(db)
    token = marker()
    sent = []
    replies = iter([httpx.Response(550, text=token), httpx.Response(200, text=token),
                    httpx.ReadError(token), httpx.Response(200, json={"choices": [
                        {"message": {"content": "api_key=" + token}, "finish_reason": "stop"}]})])

    def respond(request):
        sent.append(1)
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        return response

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    for code, status, http in [("LLM_HTTP", "http_error", 550), ("LLM_HTTP", "http_error", 200),
                               ("LLM_TRANSPORT", "transport_error", None), ("EGRESS_BLOCKED", "blocked", 200)]:
        with pytest.raises(llm.LLMError) as caught:
            client.chat([dict(role="user", content="核对")], [])
        assert caught.value.code == code
        assert_private((caught.value.as_dict(), str(caught.value), caught.value.__context__), token)
        last_call(client, status, code, http)
    control = RequestControl(str(uuid4()))
    control.cancel()
    with pytest.raises(RequestCancelled):
        client.chat_cancellable([], [], control)
    assert len(sent) == 4
    last_call(client, "transport_error", "REQUEST_INTERRUPTED")
    assert_private(caplog.text, token)


def test_session_admission_model_batch_and_replay(application, workspace, tmp_path, caplog):
    db = workspace.database
    project = make_project(application, workspace, tmp_path / "chosen")
    sessions = application.state.agent_sessions
    sid = sessions.create(project_id=project)["id"]
    url = f"/api/v1/agent/sessions/{sid}"
    user, generated, third, secret = (marker() for _ in range(4))
    configure(db)
    llm.set_api_key(secret)
    attempts = []
    mixed = tool("tools.enable_kit", {"kit": "admin"})
    mixed.tool_calls.extend(tool("settings.llm_set", {"api_key": generated}).tool_calls)
    invalid = tool("datasets.list", {})
    invalid.tool_calls[0].arguments_json = '{"api_key":"' + third + '"'
    replies = iter([mixed, invalid, llm.ChatResult(content="密钥为" + third, finish_reason="stop"),
                    llm.LLMError("LLM_HTTP", "http_error", "Authorization: Bearer " + third),
                    llm.ChatResult(content="完成", finish_reason="stop")])

    class Script:
        def chat(self, messages, tools):
            attempts.append(1)
            assert_private(messages, user, generated, third, secret)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

    application.state.agent_llm_factory = lambda _: Script()
    outputs = []
    with TestClient(application, headers={"Authorization": "Bearer " + application.state.testing_identity.token}) as client:
        def submit(body):
            response = client.post(url + "/messages?progress=true", json=body)
            outputs.append(response.text)
            return response

        for text in [json.dumps({"api_key": user}), "设置 API KEY 为 " + user, secret]:
            rid = str(uuid4())
            body = dict(request_id=rid, content=text)
            rejected = submit(body)
            assert rejected.status_code == 200 and "EGRESS_BLOCKED" in rejected.text
            assert submit(body).text == rejected.text
            assert submit(dict(body, content=text + "2")).status_code == 409
        assert not attempts
        assert sessions.store.session(sid)["title"] == ""
        for i in range(4):
            body = dict(request_id=str(uuid4()), content="你好")
            rejected = submit(body)
            assert "event: error" in rejected.text and "EGRESS_BLOCKED" in rejected.text
            assert "event: plan" not in rejected.text and "event: human_check" not in rejected.text
            assert "event: error" in submit(body).text
            assert len(attempts) == i + 1
        assert not sessions.store.pending(sid)
        assert not sessions.store.steps(sid)
        good = dict(request_id=str(uuid4()), content="再核对一下")
        assert "event: done" in submit(good).text
        assert "event: done" in submit(good).text and len(attempts) == 5
        local = dict(request_id=str(uuid4()), user_input="设置 API KEY 为 " + user, answer=user)
        for _ in range(2):
            saved = client.post(url + "/local-exchanges", json=local)
            assert saved.status_code == 200
            outputs.append(saved.text)
        assert client.post(url + "/local-exchanges", json=dict(local, user_input="密钥为" + third)).status_code == 409
        outputs.append(client.get(url + "/history").text)
        card(sessions.store, sid, "plan")
        card(sessions.store, sid, "check")
        pending = sessions.store.pending_candidates(sid)
        before = sessions.store.steps(sid)
        answer = submit(dict(request_id=str(uuid4()), content="确认")).text
        # An ambiguous confirmation stays local and consumes neither card.
        assert "event: clarify" in answer and "needs_input" in answer
        assert len(pending) == 2 and pending == sessions.store.pending_candidates(sid)
        assert len(attempts) == 5 and sessions.store.steps(sid) == before
        outputs.append(client.get(url + "/history").text)
    with connect_database(db) as conn:
        for table in ("agent_session", "agent_session_event", "agent_session_request",
                      "agent_round", "agent_step", "agent_plan_action", "llm_call"):
            outputs.append([tuple(r) for r in conn.execute("SELECT * FROM " + table)])
        assert conn.execute("SELECT count(*) FROM agent_session_request WHERE status='running'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM agent_session_request WHERE status='failed' AND events_complete=1").fetchone()[0] == 7
        assert conn.execute("SELECT count(*) FROM llm_call").fetchone()[0] == 0
    projected = workspace.product_root / "conversations" / sid / "context.json"
    outputs.extend([projected.read_text("utf-8"), caplog.text])
    assert_private(outputs, user, generated, third, secret)


def test_legacy_replay_goes_through_gateway(application):
    db = application.state.experiments.paths.database
    sid = application.state.agent_sessions.create()["id"]
    application.state.agent_sessions.activate(sid)
    configure(db)
    token = marker()
    store = AgentStore(db)
    with pytest.raises(llm.LLMError):
        store.new_round(sid, "历史", [{"name": "settings.llm_set", "arguments": {"api_key": token}}])
    row = store.new_round(sid, "历史", [])
    with pytest.raises(llm.LLMError):
        store.add_step(row, "settings.llm_set", {"api_key": token}, "human_check_pending", {}, 0)
    store.round_status(row["id"], "done")
    with connect_database(db) as conn:
        # Represent a pre-upgrade journal with its original unmodified input.
        conn.execute("INSERT INTO agent_session_event(session_id,seq,kind,payload_json,created_at,origin,source_key) "
                     "VALUES (?,1,'user',?,'2026-01-01','legacy_projection','legacy:input')",
                     (sid, json.dumps({"content": json.dumps({"api_key": token})})))
    sent = []
    def respond(request):
        assert_private(request.content, token)
        sent.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [dict(message=dict(content="完成"), finish_reason="stop")]})

    client = llm.OpenAICompatibleClient(db, session_id=sid, transport=httpx.MockTransport(respond))
    events = list(machine_for(application, sid, client).message(content="你好"))
    assert events[-1][0] == "done" and "完成" in str(events[-1])
    assert len(sent) == 1 and "该条历史消息含未外发内容，已跳过" in str(sent[0])
    assert sent[0][-1] == dict(role="user", content="你好")
    last_call(client, "ok", None, 200)
    with pytest.raises(llm.LLMError) as exc:
        client.chat([dict(role="user", content=json.dumps({"api_key": token}))], [])
    assert exc.value.code == "EGRESS_BLOCKED" and len(sent) == 1
    last_call(client, "blocked", "EGRESS_BLOCKED")
    with connect_database(db) as conn:
        audit = [tuple(r) for r in conn.execute("SELECT * FROM llm_call")]
        new = [tuple(r) for r in conn.execute("SELECT * FROM agent_session_event WHERE seq>1")]
    assert_private((events, audit, new, sent), token)
