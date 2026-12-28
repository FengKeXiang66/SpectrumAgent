"""Real HTTP adapter, synthetic SSE and isolated request leases only."""
import asyncio
import json
import threading
import time
from uuid import uuid4

import httpx
import pytest

from test_csv_chat_destination import application, workspace, csv_env, prepared, counts, summaries, LINK
from test_model_planning import stream, owner
from backend.database import connect_database
from spectrumagent.agent import llm
from spectrumagent.agent.execution import RequestCancelled, RequestControl
from spectrumagent.agent.session_history import SessionHistory


def frame(finish=None, **delta):
    return b'data: ' + json.dumps(dict(choices=[dict(index=0, delta=delta, finish_reason=finish)])).encode() + b'\n\n'


END = b'data: [DONE]\n\n'


def tool(name, args, index=0):
    return dict(index=index, id='call', function=dict(name=name, arguments=args))


class Chunks(httpx.AsyncByteStream):
    def __init__(self, parts, delay=0):
        self.parts, self.delay = parts, delay
        self.closed = threading.Event()

    async def __aiter__(self):
        for part in self.parts:
            if isinstance(part, float):
                await asyncio.sleep(part)
                continue
            await asyncio.sleep(self.delay)
            yield part

    async def aclose(self):
        self.closed.set()


def gateway(database, handler, sid=None):
    llm._write_database(database, llm.LLMSettings(base_url='https://mock.invalid', model='test'))
    return llm.OpenAICompatibleClient(database, transport=httpx.MockTransport(handler), session_id=sid)


def test_early_content_and_complete_tools(application, workspace):
    chunks = Chunks([frame(reasoning_content='内部标记'), frame(content=''),
                     *[frame(content='正文') for _ in range(20)],
                     frame(tool_calls=[tool('look', '{"x":')]),
                     frame('tool_calls', tool_calls=[dict(index=0, id='2', function=dict(name='up', arguments='1}'))]),
                     b'data: {"choices":[],"usage":{"total_tokens":20}}\n\n', END], .04)

    def handler(request):
        body = json.loads(request.content)
        assert body['stream'] and body['stream_options']['include_usage']
        return httpx.Response(200, stream=chunks)

    seen = []
    reply = gateway(workspace.database, handler).chat_cancellable(
        [], [], RequestControl('test'), on_delta=lambda text: seen.append((text, time.monotonic())))
    assert time.monotonic() - seen[0][1] > .2 and chunks.closed.is_set()
    assert [text for text, _ in seen] == ['正文'] * 20
    assert reply.reasoning_content == '内部标记' and reply.usage.total_tokens == 20
    assert reply.tool_calls == [llm.ToolCall(id='call2', name='lookup', arguments_json='{"x":1}')]


@pytest.mark.parametrize('stage', ['headers', 'first', 'gap', 'continuous'])
def test_cancel_in_flight(application, workspace, stage):
    control = RequestControl('test')
    entered = threading.Event()
    closed = threading.Event()
    chunks = Chunks(([5.] if stage == 'first' else [frame(content='开始'), 5.] if stage == 'gap'
                     else [frame(content='继续')] * 500), .01)

    async def handler(request):
        entered.set()
        if stage == 'headers':
            try:
                await asyncio.sleep(5)
            finally:
                closed.set()
        return httpx.Response(200, stream=chunks)

    times = []

    def cancel():
        if entered.wait(2):
            time.sleep(.1)
            times.append(time.monotonic())
            control.cancel()

    thread = threading.Thread(target=cancel)
    thread.start()
    with pytest.raises(RequestCancelled):
        gateway(workspace.database, handler).chat_cancellable([], [], control, on_delta=lambda text: None)
    thread.join(1)
    assert time.monotonic() - times[0] < 1
    assert closed.is_set() if stage == 'headers' else chunks.closed.is_set()


@pytest.mark.parametrize('ending', [b'', END])
def test_no_partial_tool(application, workspace, ending):
    data = frame('tool_calls', tool_calls=[tool('write', '{"name":')]) + ending
    with pytest.raises(llm.LLMError) as err:
        gateway(workspace.database, lambda req: httpx.Response(200, content=data)).chat([], [], stream=True)
    assert err.value.code in {'LLM_PROTOCOL', 'LLM_TOOL_PROTOCOL'}


@pytest.mark.parametrize('pieces,private', [
    (['sk-', 'very', 'private123'], 'very'),
    (['E', ':', '\\sec', 'ret\\data.csv'], 'sec'),
    (['路径为/', 'home/ali', 'ce/data'], 'home'),
    (['API ', 'Key', ' 为 ', 'violet'], 'violet'),
    (['{"pass', 'word":"', 'orange', '"}'], 'orange'),
    (['cred', 'ential-value'], 'cred'),
])
def test_split_private_values_never_preview(application, workspace, monkeypatch, pieces, private):
    monkeypatch.setattr(llm._credentials, 'key', 'credential-value')
    data = b''.join(frame(content=s) for s in ['已核对。', *pieces]) + frame('stop') + END
    seen = []
    try:
        gateway(workspace.database, lambda req: httpx.Response(200, content=data)).chat(
            [], [], stream=True, on_delta=seen.append)
    except llm.LLMError as error:
        assert error.code == 'EGRESS_BLOCKED'
    assert ''.join(seen).startswith('已核对。')
    assert private not in ''.join(seen)


def test_four_rounds_and_replay(prepared):
    app, base, sid, _, b = prepared
    note = '本轮先保存新的回归方案并核对数据来源和模型。'
    calls = [
        frame('tool_calls', tool_calls=[tool('sa_experiments__tables_list', '{}')], reasoning_content='内部标记'),
        frame('tool_calls', tool_calls=[tool('sa_experiments__csv_training_prepare',
                                           json.dumps(dict(table_id=b, destination='new')))], content=note),
        frame('tool_calls', tool_calls=[tool('sa_experiments__draft_update', '{"preprocessing":["snv"]}')]),
        frame('stop', content='核对完成。'),
    ]
    seen = []

    def handler(request):
        data = json.loads(request.content)
        assert data['stream']
        seen.append('内部标记' in str(data['messages']))
        return httpx.Response(200, content=calls[len(seen)-1] + END)

    client = gateway(base.database, handler, sid)
    rid = str(uuid4())
    before = counts(base)

    def send():
        return list(stream(app, sid, dict(content='保留分类方案，另建回归方案加 SNV'), client, rid, reply_stream=True))

    events = send()
    assert [p['state'] for k, p in events if k == 'round_state'] == ['process']*3 + ['answer']
    assert [p['seq'] for k, p in events if k == 'round_state'] == [1, 2, 3, 4]
    assert seen[0] is False and seen[1]
    assert events[-1][1]['content'] == '核对完成。'
    target = summaries(events, LINK)[-1]['target_session_id']
    assert note in str(SessionHistory(app.state.agent_sessions).page(target))
    assert base._read(target)['revision'] == 2
    saved = counts(base)
    assert saved == (before[0]+1, before[1]+1, 0, 0, 0)
    persisted = [e for e in events if e[0] not in ('reply_delta', 'round_state', 'progress')]
    assert any(payload.get('model_activity') is True for _, payload in persisted)
    assert send() == send() == persisted
    assert len(seen) == 4 and saved == counts(base)
    with connect_database(base.database) as db:
        rows = db.execute('SELECT kind,payload_json FROM agent_session_event WHERE request_id=? ORDER BY seq', (rid,)).fetchall()
        assert '内部标记' not in str(events) + ''.join(db.iterdump())
    assert [(k, json.loads(p)) for k, p in rows[1:]] == persisted
    assert [k for k, _ in rows].count('done') == 1


@pytest.mark.parametrize('n', [0, 1, 20, 1000])
def test_stable_journal_keys(application, workspace, owner, n):
    class Machine:
        tools = object()

        def message(self, **kwargs):
            yield 'progress', {'phase': 'model'}
            for i in range(n):
                yield 'reply_delta', dict(seq=1, text=str(i))
            if n:
                yield 'round_state', dict(seq=1, state='process')
            yield 'step', dict(tool='experiments.tables_list', seq=1, status='ok', result_summary={})
            yield 'progress', {'phase': 'model'}
            yield 'done', dict(content='结果', step_count=1)

    rid = '00a59e47-f20e-4a76-a8bb-0661954a7516'
    lease = SessionHistory(application.state.agent_sessions)
    events = list(lease.execute(owner, dict(content='查表'), lambda _: Machine(), rid, reply_stream=True))
    assert sum(k == 'reply_delta' for k, _ in events) == n
    with connect_database(workspace.database) as db:
        rows = db.execute('SELECT kind,source_key FROM agent_session_event WHERE request_id=? ORDER BY seq', (rid,))
        assert list(rows) == [('user', rid+':input'), ('step', rid+':1'), ('done', rid+':3')]


def test_lease_close_stops_silent_stream(application, workspace, owner):
    chunks = Chunks([frame(content='开始'), 5., END])
    client = gateway(workspace.database, lambda r: httpx.Response(200, stream=chunks), owner)
    events = stream(application, owner, dict(content='说明光谱'), client, str(uuid4()), reply_stream=True)
    assert next(events)[0] == 'progress'
    assert next(events)[0] == 'reply_delta'
    events.close()
    assert chunks.closed.is_set()
    assert not any(t.name == 'assistant-model' for t in threading.enumerate())


@pytest.mark.parametrize('replan', [False, True])
def test_draft_correction_with_optional_replanning(application, tmp_path, replan):
    from test_step_dialogue import through_query, query_replies, Model
    sid, base, _, _, _ = through_query(application, tmp_path, Model(*query_replies()))
    calls = [
        frame('tool_calls', tool_calls=[tool('sa_steps__change', '{"action":"advance"}')]),
        frame('stop', content='过渡说明。'),
        frame('tool_calls', tool_calls=[tool('sa_experiments__draft_update',
                                             '{"expected_revision":4,"model":{"n_components":3}}')]),
        frame('tool_calls', tool_calls=[tool('sa_experiments__draft_update',
                                             '{"expected_revision":1,"model":{"n_components":3}}')],
              content='更新参数前先核对当前方案与修订是否一致。'),
        frame('stop', content='已核对结果。'),
    ]
    if not replan:
        calls.pop(1)
    replies = iter(calls)
    client = gateway(base.database, lambda r: httpx.Response(200, content=next(replies)+END), sid)
    rid = str(uuid4())
    events = list(stream(application, sid, dict(content='好，接着往下做。'), client, rid, reply_stream=True))
    assert [(p['seq'], p['state']) for k, p in events if k == 'round_state'] == [
        *[(i, 'process') for i in range(1, len(calls))], (len(calls), 'answer')]
    note = '更新参数前先核对当前方案与修订是否一致。'
    assert [p['text'] for k, p in events if k == 'reply_delta'] == (
        (['过渡说明。'] if replan else []) + [note, '已核对结果。'])
    with connect_database(base.database) as db:
        rows = list(db.execute('SELECT kind,payload_json FROM agent_session_event WHERE request_id=?', (rid,)))
    assert not any(k in ('reply_delta', 'round_state') for k, _ in rows)
    assert [json.loads(p) for k, p in rows if k == 'done'] == [events[-1][1]]
    assert note not in events[-1][1]['content']
    assert events[-1][0]=='done' and '过渡说明' not in events[-1][1]['content']
    assert base._read(sid)['revision']==2


def test_preview_filter_applies_before_events_and_journal(application, workspace, owner, monkeypatch):
    monkeypatch.setattr(llm._credentials, 'key', 'local-only-credential')
    for parts, private in [
        (['local-only-', 'credential'], 'local-only-'),
        (['路径为 E', ':\\private-dir', '\\data.csv。'], 'private-dir'),
        (['{"api_', 'key": "private-value', '"}'], 'private-value'),
    ]:
        wire = b''.join(frame(content=x) for x in ['安全开头。', *parts]) + frame('stop') + END
        model = gateway(workspace.database, lambda r: httpx.Response(200, content=wire), owner)
        events = list(stream(application, owner, dict(content='解释光谱'), model, str(uuid4()), reply_stream=True))
        assert any(k=='reply_delta' for k,p in events)
        with connect_database(workspace.database) as db:
            assert private not in json.dumps(events,ensure_ascii=False)+''.join(db.iterdump())
        if private!='private-dir':
            assert events[-1][0]=='error' and events[-1][1]['code']=='EGRESS_BLOCKED'


def test_stop_before_branch_creation(prepared):
    app, base, sid, _, b = prepared
    initial = counts(base), base._read(sid)
    chunks = Chunks([frame(content='先核对数据。',tool_calls=[tool('sa_experiments__csv_training_prepare',
                                                                 json.dumps(dict(table_id=b)))]),5.,END])
    model = gateway(base.database,lambda req:httpx.Response(200,stream=chunks),sid)
    events = stream(app,sid,dict(content='另建方案'),model,str(uuid4()),reply_stream=True)
    assert next(events)[0]=='progress' and next(events)[0]=='reply_delta'
    events.close()
    assert chunks.closed.is_set() and initial==(counts(base),base._read(sid))


def test_legacy_lease_does_not_negotiate_preview(application,workspace,owner):
    def handler(request):
        assert not json.loads(request.content)['stream']
        return httpx.Response(200,json=dict(choices=[dict(message=dict(content='完整答复'),finish_reason='stop')]))
    events=list(stream(application,owner,dict(content='请说明'),gateway(workspace.database,handler),str(uuid4())))
    assert [k for k,p in events]==['progress','done'] and events[-1][1]['content']=='完整答复'


def test_bridge_propagates_base_exception_and_inherits_context():
    from contextvars import ContextVar
    marker = ContextVar('project')
    marker.set('synthetic')
    control = RequestControl('lease')
    signal = RequestCancelled()

    def producer(emit):
        assert marker.get() == 'synthetic'
        emit('字'*401)
        raise signal

    events = control.stream_model(producer)
    assert [len(next(events)[1]['text']) for _ in range(3)] == [200, 200, 1]
    with pytest.raises(RequestCancelled) as error:
        next(events)
    assert error.value is signal


def test_cancel_during_blocked_next_returns_promptly():
    started = threading.Event()
    control = RequestControl('lease')

    async def wait():
        started.set()
        await asyncio.sleep(5)

    events = control.stream_model(lambda emit: asyncio.run(control.wait_for(wait())))
    def consume():
        with pytest.raises(RequestCancelled):
            next(events)
    thread = threading.Thread(target=consume)
    thread.start()
    assert started.wait(1)
    control.cancel()
    thread.join(.2)
    assert not thread.is_alive() and not any(t.name=='assistant-model' for t in threading.enumerate())

@pytest.mark.parametrize('ending', [b'', b'data: invalid\n\n', END])
def test_usage_audited_even_if_stream_fails(application, workspace, ending):
    wire = (frame('stop', content='正文') +
            b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n' + ending)
    model = gateway(workspace.database, lambda r: httpx.Response(200, content=wire))
    if ending == END:
        assert model.chat([], [], stream=True).usage.total_tokens == 5
    else:
        with pytest.raises(llm.LLMError) as error:
            model.chat([], [], stream=True)
        assert error.value.code == 'LLM_PROTOCOL'
    with connect_database(workspace.database) as db:
        assert db.execute('SELECT prompt_tokens,completion_tokens,total_tokens FROM llm_call WHERE id=?',
                          (model.last_audit_id,)).fetchone() == (3, 2, 5)


def test_interleaved_stream_calls(application, workspace):
    first = tool('read', '{"x":')
    second = dict(tool('list', '{"y":', 1), id='other')
    wire = (frame(content='先检查。') + frame(tool_calls=[second, first]) +
            frame(tool_calls=[dict(index=0, function=dict(arguments='1'))]) +
            frame('tool_calls', tool_calls=[dict(index=1, function=dict(arguments='2}')),
                                            dict(index=0, function=dict(arguments='}'))]) + END)
    seen = []
    reply = gateway(workspace.database, lambda r: httpx.Response(200, content=wire)).chat(
        [], [], stream=True, on_delta=seen.append)
    assert seen == ['先检查。'] and reply.reasoning_content is None
    assert [(c.id, c.name, json.loads(c.arguments_json)) for c in reply.tool_calls] == [
        ('call', 'read', {'x': 1}), ('other', 'list', {'y': 2})]


def test_close_with_saturated_queue():
    control = RequestControl('slow')
    writing = threading.Event()
    released = threading.Event()

    def producer(emit):
        try:
            emit('先到。')
            writing.set()
            for _ in range(10000):
                emit('字' * 200)
        finally:
            released.set()

    events = control.stream_model(producer)
    assert next(events)[1]['text'].startswith('先到。')
    assert writing.wait(1) and not released.wait(.05)
    events.close()
    assert released.wait(.5)
    assert not any(t.name == 'assistant-model' for t in threading.enumerate())


def test_disconnect_after_save_audits_usage_without_repeating_write(prepared):
    app, base, sid, _, table = prepared
    rid = str(uuid4())
    before = counts(base)
    original = base._read(sid)
    responses = [
        frame('tool_calls', tool_calls=[tool('sa_experiments__csv_training_prepare',
                                             json.dumps(dict(table_id=table, destination='new')))]) + END,
        frame('tool_calls', tool_calls=[tool('sa_experiments__draft_update', '{"name":"未完成"}')]) +
        b'data: {"choices":[],"usage":{"total_tokens":31}}\n\n',
    ]
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=responses[len(calls)-1])

    client = gateway(base.database, handler, sid)

    def send():
        return list(stream(app, sid, dict(content='保留分类方案，另建回归方案'), client, rid, reply_stream=True))

    events = send()
    assert not summaries(events, 'experiments.draft_update')
    with connect_database(base.database) as db:
        assert db.execute('SELECT error,total_tokens FROM llm_call WHERE id=?',
                          (client.last_audit_id,)).fetchone() == ('LLM_PROTOCOL', 31)
        target, = db.execute('SELECT session_id FROM experiment_dialogue WHERE session_id<>?', (sid,)).fetchone()
    assert base._read(target)['revision'] == 1
    send()
    assert len(calls) == 2 and counts(base) == (before[0]+1, before[1]+1, 0, 0, 0)
    assert base._read(sid) == original and base._read(target)['revision'] == 1
