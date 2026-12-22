"""Explicit child pytest target for test_a00_egress.py. No real provider."""
import json
import os
from pathlib import Path

import httpx

from test_experiment_conversation import application, workspace, machine_for, enable_kit, tool
from spectrumagent.agent import llm, workflow, annotation_planner, annotation_dialogue
from spectrumagent.agent.tool_policy import KIT_NAMES

MARKER = "SYNTHETIC_A00_ONLY"


def test_collect_probes(application):
    state = application.state
    db = state.experiments.paths.database
    sessions = state.agent_sessions
    result = {}
    sent = []
    assert workflow.OPEN_ACCESS == (os.environ["SPECTRUMAGENT_OPEN_ACCESS"] == "1")

    def respond(request):
        body = json.loads(request.content)
        sent.append(body)
        message = dict(role="assistant", content="OK")
        finish = "stop"
        if any(t["function"]["name"] == "sa_labels__plan" for t in body.get("tools", [])):
            finish = "tool_calls"
            message = dict(role="assistant", tool_calls=[dict(id="plan1", type="function", function=dict(
                name="sa_labels__plan", arguments=json.dumps({"names": ["PE"]})))])
        return httpx.Response(200, json={"choices": [dict(message=message, finish_reason=finish)]})

    def client(sid):
        return llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond), session_id=sid)

    def measure(name, run):
        sent.clear()
        try:
            status = run()
        except llm.LLMError as error:
            status = error.code
        result[name] = [status, len(sent), MARKER in json.dumps(sent)]

    def greeting(kit=None):
        sid = sessions.create()["id"]
        machine = machine_for(application, sid, client(sid))
        if kit:
            # Locally supply only the first proposal. Even if cold start is
            # blocked, exercise the *real* expanded second request separately.
            chat = machine._chat
            first = True

            def expand(messages, tools, **options):
                nonlocal first
                if first:
                    first = False
                    return enable_kit(kit)
                expected = workflow.request_tools(machine.tools.snapshot(), {kit})
                assert tools == expected
                return chat(messages, tools, **options)

            machine._chat = expand
        events = list(machine.message(content="你好"))
        if kit:
            assert any(k == "step" and v["tool"] == "tools.enable_kit" and v["status"] == "ok"
                       for k, v in events), events
        event, payload = events[-1]
        return payload["code"] if event == "error" else event

    def planner():
        sid = sessions.create()["id"]
        sessions.activate(sid)
        machine = machine_for(application, sid, client(sid))
        turn = annotation_dialogue.Turn(machine, "创建标签 PE")
        turn.facts = annotation_planner.hints(turn)
        reply = machine.llm.chat([annotation_planner.preview_messages(turn), dict(role="user", content=turn.text)],
                                 annotation_planner.preview_tools(turn))
        assert reply.tool_calls[0].name == "labels.plan"
        return "ok"

    wire = client(sessions.create()["id"])

    def send(content, role="system"):
        assert wire.chat([dict(role=role, content=content)], []).content == "OK"
        return "ok"

    for enabled in (True, False):
        llm.write_settings(db, llm.LLMSettings(base_url="https://mock.invalid/v1", model="mock",
                                               egress_enabled=enabled))
        prefix = "" if enabled else "off-"
        measure(prefix+"cold", greeting)
        for kit in sorted(KIT_NAMES):
            measure(prefix+kit, lambda: greeting(kit))
        measure(prefix+"planner", planner)
        for name, text in {
            "formats": "NPZ/MAT", "refs": "S/I", "kind": "kind:'csv'",
            "path": "D:\\private\\"+MARKER+".hdr",
            "key": json.dumps({"api_key": MARKER}),
            "matrix": '{"spectra": [[1,2],[3,4]]}',
        }.items():
            measure(prefix+name, lambda: send(text))
        measure(prefix+"userpath", lambda: send("读取 D:\\private\\"+MARKER+".hdr", "user"))

    # Scripted proposals bypass HTTP only here to isolate the loop's write count.
    for name, offsets in (("pages", [0, 32]), ("repeat", [0, 0])):
        sid = sessions.create()["id"]
        batch = tool("workspace.current", {"offset": offsets[0]})
        batch.tool_calls.extend(tool("workspace.current", {"offset": offsets[1]}).tool_calls)
        answers = iter([batch, llm.ChatResult(content="OK", finish_reason="stop")])

        class Local:
            def chat(self, messages, tools):
                return next(answers)

        events = list(machine_for(application, sid, Local()).message(content="查看工作区"))
        kind, payload = events[-1]
        result[name] = [kind, payload.get("code"), [
            v["result_summary"]["offset"] for k, v in events
            if k == "step" and v["tool"] == "workspace.current" and v["status"] == "ok"]]
    Path(os.environ["A00_RESULTS"]).write_text(json.dumps(result), encoding="utf-8")
