"""Business and wire contracts for negotiated streaming, without external traffic."""
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from spectrumagent.agent.tool_catalog import compact_schema
from test_csv_chat_destination import application, csv_env, prepared, workspace
from test_reply_stream import END, frame, gateway, tool


@pytest.mark.parametrize('choice,values', [
    ({'const': 'auto'}, ['auto', None]),
    ({'enum': ['left', 'right']}, ['left', 'right', None]),
    ({'enum': [0, 1, None]}, [0, 1, None]),
])
def test_compact_nullable_choices(choice, values):
    schema = dict(anyOf=[choice, {'type': 'null'}], description='choice')
    assert compact_schema(schema) == dict(enum=values, description='choice')
    constrained = dict(schema, type='string')
    assert compact_schema(constrained) == constrained


@pytest.mark.parametrize('window,order', [(6, 2), (5, 5)])
def test_http_stream_correction_keeps_revision_and_partition(prepared, window, order):
    app, base, sid, _, _ = prepared
    before = base._read(sid)
    revision = before['revision']
    marker = 'private-reasoning-marker'
    answer = '[已保存] 参数已更正。'
    seen = []

    def update(w, p):
        args = dict(expected_revision=revision, replace_preprocessing=True,
                    preprocessing=[dict(op='savgol', window=w, polyorder=p, derivative=0)])
        return frame('tool_calls', reasoning_content=marker, content='正在核对。',
                     tool_calls=[tool('sa_experiments__draft_update', json.dumps(args))])

    replies = iter([update(window, order), update(7, 2), frame('stop', content=answer)])

    def handler(request):
        body = json.loads(request.content)
        assert body['stream'] is True and body['stream_options']['include_usage']
        seen.append(body['messages'])
        return httpx.Response(200, content=next(replies) + END)

    model = gateway(base.database, handler, sid)
    app.state.agent_llm_factory = lambda owner: model
    rid = str(uuid4())
    with TestClient(app) as client:
        response = client.post(f'/api/v1/agent/sessions/{sid}/messages?progress=true',
            headers={'Authorization': 'Bearer ' + app.state.testing_identity.token,
                     'X-SpectrumAgent-Reply': 'delta-v1'},
            json=dict(content='预处理换成七点二阶 SG 平滑，其他不动。', request_id=rid))
    assert response.status_code == 200 and marker not in response.text
    events = [(line.split(':', 1)[1].strip(), json.loads(data.split(':', 1)[1]))
              for line, data in zip(response.text.splitlines(), response.text.splitlines()[1:])
              if line.startswith('event:') and data.startswith('data:')]
    assert [p['state'] for k, p in events if k == 'round_state'] == ['process', 'process', 'answer']
    assert any(k == 'step' for k, _ in events)
    assert events[-1][0] == 'done'
    assert ''.join(p['text'] for k, p in events if k == 'reply_delta' and p['seq'] == 3) == answer
    assert events[-1][1]['content'] == answer and len(seen) == 3
    assert marker not in str(seen[0]) and marker in str(seen[1])
    with connect_database(base.database) as db:
        assert not db.execute("SELECT 1 FROM agent_session_event WHERE kind IN ('reply_delta','round_state')").fetchone()
        assert marker not in ''.join(db.iterdump())
    after = base._read(sid)
    assert after['revision'] == revision + 1
    assert after['document']['csv_snapshot'] == before['document']['csv_snapshot']
    receipt = json.loads(seen[1][-1]['content'])
    assert receipt['retryable'] and '窗口' in receipt['detail'] and str(window) in receipt['detail']
    assert receipt['latest_revision'] == revision and receipt['draft_changed'] is False
