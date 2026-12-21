"""Run via test_a01_egress_recheck.py. Only disposable projects and mock HTTP."""
import json
import sqlite3
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from a01_egress_probe import assert_private, configure, history, isolated, schema
from backend.database import connect_database
from spectrumagent.agent import llm
from test_experiment_conversation import application, workspace
from test_project_storage import make_project


OK = ("ok", None, None, 200)
BLOCKED_REPLY = ("blocked", "EGRESS_BLOCKED", "response", 200)
BLOCKED_REQUEST = ("blocked", "EGRESS_BLOCKED", "configuration", None)
TERMS = "NPZ/MAT、S/I、S1/I2、分类/回归、任务/模型/分组、进度 1/3、是/否、路径/目录、文件夹/文件名、kind:'csv'"
FOLLOW = "请介绍光谱分析。"
ANSWER = "已收到。"
DEFINITION = "API Key 是调用模型服务时使用的认证凭据。"


def check_audit(db, expected, *private):
    with connect_database(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM llm_call ORDER BY rowid").fetchall()
    assert_private([tuple(row) for row in rows], *private)
    assert [(r["status"], r["error"], r["error_stage"], r["http_status"]) for r in rows] == expected


def check_records(workspace, sid, caplog, value):
    with connect_database(workspace.database) as conn:
        for table in ("agent_session", "agent_session_event", "agent_session_request",
                      "agent_round", "agent_step", "agent_plan_action", "llm_call"):
            assert_private([tuple(row) for row in conn.execute("SELECT * FROM " + table)], value)
        assert not conn.execute("SELECT 1 FROM agent_session_request WHERE status='running'").fetchone()
    root = workspace.product_root
    assert (root / "conversations" / sid / "context.json").is_file()
    for path in root.rglob("*.json"):
        assert_private(path.read_text("utf-8"), value)
    assert_private(caplog.text, value)


def session_client(application, workspace, tmp_path):
    project = make_project(application, workspace, tmp_path / "chosen")
    sid = application.state.agent_sessions.create(project_id=project)["id"]
    configure(workspace.database)
    client = TestClient(application, headers={"Authorization": "Bearer " + application.state.testing_identity.token})
    return client, sid, f"/api/v1/agent/sessions/{sid}"


def response(content):
    return httpx.Response(200, json={"choices": [dict(message=dict(content=content), finish_reason="stop")]})


@pytest.mark.parametrize("case", [
    "cn_secret", "help_key", "help_tokens", "reply_secret", "spaced_control", "legit_control",
    "help_answer", "mixed_input", "mixed_reply", "tool_reply",
])
def test_zh(application, workspace, tmp_path, caplog, case):
    client, sid, url = session_client(application, workspace, tmp_path)
    value = uuid4().hex
    question = {
        "cn_secret": "我的API密钥是" + value,
        "spaced_control": "我的 API 密钥是" + value,
        "help_key": "API Key 是什么？",
        "help_tokens": "模型中的 token 是什么意思？",
        "help_answer": "请解释一下模型服务的身份验证。",
        "legit_control": FOLLOW,
        "mixed_input": f"请说明API Key是什么？我的“API  密钥”为‘{value}’。",
    }.get(case, "请帮我了解模型设置")
    answer = {
        "reply_secret": "你的API密钥是" + value,
        "help_answer": DEFINITION,
        "mixed_reply": DEFINITION + "你的token是" + value + "，请核对？",
    }.get(case, ANSWER)
    refused = case in {"cn_secret", "spaced_control", "mixed_input"}
    unsafe_reply = case in {"reply_secret", "mixed_reply", "tool_reply"}
    blocked = refused or unsafe_reply
    sent = []

    def respond(request):
        body = json.loads(request.content)
        assert_private(body, value)
        sent.append(body["messages"])
        if case == "tool_reply" and len(sent) == 1:
            args = json.dumps({"note": "API Key 是什么？你的API密钥为" + value})
            call = dict(id="proposal", type="function", function=dict(name="sa_tools__enable_kit", arguments=args))
            message = dict(content=None, tool_calls=[call])
            return httpx.Response(200, json={"choices": [dict(message=message, finish_reason="tool_calls")]})
        return response(answer if len(sent) == 1 else ANSWER)

    application.state.agent_llm_factory = lambda s: llm.OpenAICompatibleClient(
        workspace.database, transport=httpx.MockTransport(respond), session_id=s)
    with client:
        body = dict(request_id=str(uuid4()), content=question)
        first = client.post(url + "/messages", json=body)
        page = client.get(url + "/history")
        assert first.status_code == page.status_code == 200
        assert len(sent) == int(not refused)
        replay = client.post(url + "/messages", json=body)
        conflict = client.post(url + "/messages", json=dict(body, content=question + "2"))
        assert_private((first.text, page.text, replay.text, conflict.text), value)
        assert conflict.status_code == 409 and "REQUEST_ID_CONFLICT" in conflict.text
        assert replay.status_code == 200 and replay.text == first.text
        assert len(sent) == int(not refused)
        if not refused:
            assert any(m["role"] == "user" and m["content"] == question for m in sent[0])
            assert question in page.text
        if blocked:
            assert "event: error" in first.text and "EGRESS_BLOCKED" in first.text
            assert "EGRESS_BLOCKED" in page.text and "event: done" not in first.text
            assert not application.state.agent_sessions.store.pending(sid)
            assert not application.state.agent_sessions.store.steps(sid)
        else:
            assert "event: done" in first.text and "EGRESS_BLOCKED" not in first.text
            assert answer in first.text and answer in page.text
        with connect_database(workspace.database) as conn:
            receipt = conn.execute("SELECT status, events_complete FROM agent_session_request WHERE request_id=?",
                                   (body["request_id"],)).fetchone()
            assert tuple(receipt) == ("failed" if blocked else "completed", 1)
            if refused:
                assert not conn.execute("SELECT 1 FROM agent_round WHERE session_id=?", (sid,)).fetchone()
                assert [e["kind"] for e in page.json()["events"]] == ["error"]
                assert application.state.agent_sessions.store.session(sid)["title"] == ""
        expected = [] if refused else [BLOCKED_REPLY if unsafe_reply else OK]
        check_audit(workspace.database, expected, value, question, answer)
        check_records(workspace, sid, caplog, value)
        if blocked:
            following = client.post(url + "/messages", json=dict(request_id=str(uuid4()), content=FOLLOW))
            assert_private((following.text, client.get(url + "/history").text), value)
            assert "event: done" in following.text and ANSWER in following.text
            assert len(sent) == len(expected) + 1
            assert any(m["role"] == "user" and m["content"] == FOLLOW for m in sent[-1])
            check_audit(workspace.database, expected + [OK], value, question, answer, FOLLOW, ANSWER)
    check_records(workspace, sid, caplog, value)


def test_posix_summary(application, workspace, caplog):
    db = workspace.database
    configure(db)
    value = uuid4().hex
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return response(ANSWER)

    gateway = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    paths = ["本地目录是/数据/样品/" + value, "来源位于/样本/中文尾段", "文件夹为/光谱 数据/" + value,
             "输入路径：‘/目录/样品/" + value + "’", "请从/数据/批次/" + value + "读取",
             {"本地目录": "样本/" + value}, json.dumps({"summary": "保存到/数据/原始/" + value}),
             "请读取/原始 数据/第一组/" + value, "输出目录 是/中文尾段"]
    for text in paths:
        with pytest.raises(llm.LLMError) as caught:
            gateway.chat([dict(role="system", content=text)], [])
        assert caught.value.code == "EGRESS_BLOCKED"
        assert_private(caught.value.as_dict(), value, "样品", "中文尾段")
    assert not sent
    gateway.chat([dict(role="system", content=TERMS)], [])
    assert len(sent) == 1 and sent[0]["messages"][0]["content"] == TERMS
    check_audit(db, [BLOCKED_REQUEST] * len(paths) + [OK], value, TERMS, "样品", "中文尾段")
    assert_private(caplog.text, value)


def test_fields_and_concepts():
    value = uuid4().hex
    for item in ["请解释“API 密钥”是什么？", "模型中的Token是什么意思?", "token 是模型处理文本的基本单位。",
                 "API Key 是一种用于身份认证的凭证。", "API Key 是否必需？", "token是怎么计算的？",
                 "API Key 是用于调用 API 的凭证。", "Token 是大语言模型处理文本的基本单位。",
                 "API Key 是啥？", "API Key 是不是必填的？", "An API key is a credential.",
                 "A token is a unit of text.", "token" + " " * 100_000 + "字段说明",
                 "API密钥字段、令牌与密码", "如何获取API Key？", "API Key 是什么？" + DEFINITION,
                 {"api_key": None, "API 密钥": "", "review_token": value, "max_tokens": 256}]:
        assert not llm.sensitive(item)
    for item in ["密码是短值", "APIKEY是ab", "令牌为123", "API Key 的值是模型凭据", "token=什么？",
                 "API Key:认证凭据", "密钥是‘什么’", "API密钥是" + value + "，这是什么意思？",
                 "我的「API 密钥」＝“" + value + "”", "API\t密钥设置为 " + value,
                 "密码是" + value + "；API Key 是什么？", "API Key 是什么意思" + value + "？",
                 "说明：API Key 是什么？\naccess_token=" + value, "你的LLM密钥 " + value,
                 "我的token " + value, "我的API密钥（Key）：" + value, "API Key is a credential" + value,
                 "token is a unit of text. API key=" + value, {"密钥 (API Key)": value},
                 "token 是模型的基本单位。密码为" + value, "API Key 是一种" + value + "凭证。",
                 {"API密钥": "什么"}, {"API  密钥": value}, {"访问令牌": value},
                 json.dumps({"note": "你的API密钥是" + value})]:
        assert llm.sensitive(item)
    llm.set_api_key(value)
    assert llm.sensitive("API Key 是什么？" + value)


def test_gateway_roles_schema_and_history(application, workspace):
    db = workspace.database
    configure(db)
    value = uuid4().hex
    mixed = "模型中的 token 是什么意思？你的API密钥是" + value
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return response(ANSWER)

    gateway = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    tools = schema()
    properties = tools[1]["function"]["parameters"]["properties"]
    properties["API密钥"] = dict(type="string", description=DEFINITION)
    messages = [dict(role="system", content=TERMS), dict(role="user", content="API密钥是什么？"),
                dict(role="assistant", content=DEFINITION)]
    gateway.chat(messages, tools)
    assert len(sent) == 1 and sent[0]["messages"] == messages
    assert sent[0]["tools"][1]["function"]["parameters"]["properties"] == properties
    cases = [[dict(role=role, content=mixed)] for role in ("user", "system", "assistant", "tool")]
    cases += [[history({"note": mixed})], [history({"API 密钥": value})],
              [dict(history({}), reasoning_content=mixed)]]
    for case in cases:
        with pytest.raises(llm.LLMError) as caught:
            gateway.chat(case, tools)
        assert caught.value.code == "EGRESS_BLOCKED"
    for key, item in [("default", value), ("examples", [value]), ("description", mixed)]:
        properties["API密钥"] = {"type": "string", key: item}
        with pytest.raises(llm.LLMError) as caught:
            gateway.chat(messages, tools)
        assert caught.value.code == "EGRESS_BLOCKED"
    assert len(sent) == 1
    check_audit(db, [OK] + [BLOCKED_REQUEST] * (len(cases) + 3), value, TERMS, DEFINITION)


def test_stream_joins_before_checking(application, workspace):
    db = workspace.database
    configure(db)
    value = uuid4().hex
    sent = []

    def respond(request):
        sent.append(json.loads(request.content)["stream"])
        chunks = ["你的API", "密钥是", value]
        lines = [json.dumps({"choices": [{"index": 0, "delta": {"content": part}}]}) for part in chunks]
        return httpx.Response(200, text="".join("data: " + line + "\n\n" for line in [*lines, "[DONE]"]))

    gateway = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    with pytest.raises(llm.LLMError) as caught:
        gateway.chat([dict(role="user", content="API Key 是什么？")], [], stream=True)
    assert sent == [True] and caught.value.code == "EGRESS_BLOCKED"
    assert_private(caught.value.as_dict(), value)
    check_audit(db, [BLOCKED_REPLY], value)


def test_local_exchanges(application, workspace, tmp_path, caplog):
    client, sid, url = session_client(application, workspace, tmp_path)
    value = uuid4().hex
    url += "/local-exchanges"
    with client:
        for question, answer in [("我的API密钥是" + value, value), ("查看设置", "你的API密钥是" + value),
                                 ("API Key 是什么？", DEFINITION)]:
            body = dict(request_id=str(uuid4()), user_input=question, answer=answer, view_kind="settings")
            result = client.post(url, json=body)
            repeat = client.post(url, json=body)
            conflict = client.post(url, json=dict(body, user_input=question + "2"))
            assert_private((result.text, repeat.text, conflict.text), value)
            assert result.status_code == repeat.status_code == 200 and result.json() == repeat.json()
            assert conflict.status_code == 409
            if answer == DEFINITION:
                assert question in result.text and DEFINITION in result.text
            else:
                assert result.json()["events"][-1]["payload"]["content"] == "本地命令内容已隐藏。"
    assert application.state.agent_sessions.store.session(sid)["title"] == "本地设置（内容已隐藏）"
    check_audit(workspace.database, [], value)
    check_records(workspace, sid, caplog, value)
