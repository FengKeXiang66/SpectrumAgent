"""Regression tests for reasoning egress false positives and LaTeX final-answer erasure."""
import json

import httpx
import pytest

from spectrumagent.agent import llm
from spectrumagent.agent.workflow_messages import CORE_PROMPT
from test_experiment_conversation import application, workspace  # noqa: F401 (pytest fixtures)
from test_model_planning import ScriptedModel, stream, owner  # noqa: F401 (pytest fixture)


def _sse_response(text):
    chunks = []
    for ch in text:
        chunks.append(b'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': ch}}]}).encode() + b'\n\n')
    chunks.append(b'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}).encode() + b'\n\n')
    chunks.append(b'data: ' + json.dumps({'choices': [], 'usage': {'prompt_tokens': 20, 'completion_tokens': len(text), 'total_tokens': 20 + len(text)}}).encode() + b'\n\n')
    chunks.append(b'data: [DONE]\n\n')
    return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=b''.join(chunks))


def test_reasoning_latex_backslash_does_not_block_next_http_call(application, monkeypatch):
    db = application.state.experiments.paths.database
    llm._write_database(db, llm.LLMSettings(base_url='https://api.siliconflow.cn/v1', model='m'))
    key = 'sk-testsecret1234567890abcdef'
    monkeypatch.setattr(llm, '_credentials', llm._Credentials(key=key))
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return _sse_response('下一条正常回答')

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(handler))
    client.chat([{'role': 'user', 'content': '先算一下'}], [], stream=True)
    reasoning = 'SNV 公式为 z = \\frac{x - \\bar{x}}{\\sigma}，其中 \\sigma 是标准差。'
    messages = [
        {'role': 'user', 'content': 'SNV 公式是什么'},
        {'role': 'assistant', 'content': None, 'reasoning_content': reasoning,
         'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'sa_tools__enable_kit', 'arguments': '{"kit":"experiment"}'}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': '{"kit":"experiment"}'},
    ]
    result = client.chat(messages, [], stream=True)
    assert result.content == '下一条正常回答'
    assert len(calls) == 2
    sent_assistant = [m for m in calls[1]['messages'] if m['role'] == 'assistant'][-1]
    assert sent_assistant['reasoning_content'] == reasoning
    assert llm.redact_reasoning(reasoning) == reasoning
    assert key not in json.dumps(calls[1])


def test_assistant_formula_history_allows_indices_but_still_inspects_arguments():
    from spectrumagent.agent.egress import blocked

    def replay(text):
        return blocked({'messages': [{'role':'assistant', 'content':text},
                                     {'role':'user', 'content':'查看当前方案'}]}, None, request=True)

    assert not replay(r'$$\bar{x}=\frac{1}{m}\sum_{i=1}^{m}x_i$$')
    assert not replay(r'$$z_i=\frac{x_i-\bar{x}}{s}=\frac{x_i-\dfrac{1}{m}\sum_{j=1}^{m}x_j}'
                      r'{\sqrt{\dfrac{1}{m-\text{ddof}}\sum_{j=1}^{m}\left(x_j-\bar{x}\right)^{2}}}$$')
    assert replay(r'目录 \private_a')
    assert not replay(r'\(\alpha_i + \beta_2 + \sum_{j=1}^{m}\text{ddof}\)')
    for value in (r'\sum_{private.csv}', r'\alpha_{/private/data}', r'\sum_{C:\private}',
                  r'\\server\share', r'\private_folder', r'\text{password=abcdef123456}'):
        assert replay('$$' + value + '$$')


def test_reasoning_preserves_math_delimiters_but_checks_command_arguments():
    formula = r'\(z = \frac{x}{\sigma}\)'
    assert llm.redact_reasoning(formula) == formula
    for text in (r'\text{private.csv}', r'\text{/private/data}', r'\\server\share'):
        assert llm.redact_reasoning(text) == '[敏感内容已隐藏]'


def test_reasoning_secret_key_and_drive_path_blocked(application, monkeypatch):
    db = application.state.experiments.paths.database
    llm._write_database(db, llm.LLMSettings(base_url='https://api.siliconflow.cn/v1', model='m'))
    key = 'sk-real-secret-key-987654321'
    monkeypatch.setattr(llm, '_credentials', llm._Credentials(key=key))
    bodies = []

    def handler(request):
        bodies.append(request.content.decode())
        return _sse_response('ok')

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(handler))
    bad_secret = [{'role': 'assistant', 'reasoning_content': f'密钥是 {key}，复述一下'}]
    with pytest.raises(llm.LLMError):
        client.chat(bad_secret, [], stream=True)
    assert not bodies, 'real API key must never leave the process'

    path_msg = [{'role': 'assistant', 'reasoning_content': r'用户提到了文件 D:\SecretLab\黄芪样本.csv，需要分析'}]
    with pytest.raises(llm.LLMError) as caught:
        client.chat(path_msg, [], stream=True)
    assert caught.value.code == 'EGRESS_BLOCKED'
    assert not bodies, 'real drive path in reasoning must be blocked before HTTP, not partially masked'

    latex_msg = [{'role': 'assistant', 'reasoning_content': r'公式 z = \frac{x - \bar{x}}{\sigma} 可直接回传'}]
    client.chat(latex_msg, [], stream=True)
    assert len(bodies) == 1 and r'\frac' in bodies[0]


def test_main_loop_latex_formula_final_answer_kept_intact(application, owner):
    formula = r'z_i = \frac{x_i - \bar{x}}{\sigma}'
    answer_text = (
        'SNV 的标准做法是对每条光谱独立计算。'
        + formula
        + '，其中分子是减去本条光谱自身均值，分母是本条光谱自身的标准差。'
        + '它的好处是削弱颗粒散射与光程差带来的整体偏移和缩放差异；'
        + '代价是样品之间原本有意义的绝对吸光强度差异会被压缩，因此若成分含量本身与峰高绝对强度相关，就要保留原始光谱作对照。'
        + '在当前方案里同时保留 raw 与 SNV 候选并做分组比较，是更稳妥的选择。'
    )
    assert len(answer_text) > 150 and '\\frac' in answer_text
    model = ScriptedModel(llm.ChatResult(content=answer_text, finish_reason='stop'))
    events = list(stream(application, owner, {'content': '解释一下 SNV 的计算方式与代价'}, model, __import__('uuid').uuid4().__str__(), reply_stream=True))
    done = [p for a, p in events if a == 'done'][-1]
    assert '本次回复包含内部状态' not in done['content']
    assert formula in done['content']
    assert done['content'].strip() == answer_text.strip()


def test_assistant_formula_note_in_multiturn_does_not_block_but_tool_path_does(application, monkeypatch):
    db = application.state.experiments.paths.database
    llm._write_database(db, llm.LLMSettings(base_url='https://api.siliconflow.cn/v1', model='m'))
    key = 'sk-multiturn-secret-abcdef12345'
    monkeypatch.setattr(llm, '_credentials', llm._Credentials(key=key))
    bodies = []

    def handler(request):
        bodies.append(request.content.decode())
        return _sse_response('收到，下一步已完成。')

    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(handler))
    msgs = [
        {'role': 'user', 'content': '先查一下方案摘要'},
        {'role': 'assistant', 'content': r'方案里涉及 z=\frac{x-\bar{x}}{\sigma}，先核对摘要。',
         'reasoning_content': r'先想公式 \sigma 与 \alpha',
         'tool_calls': [{'id': 'c9', 'type': 'function', 'function': {'name': 'sa_experiments__session_summary', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'c9', 'content': '{"pending_count":1}'},
    ]
    result = client.chat(msgs, [], stream=True)
    assert result.content == '收到，下一步已完成。' and len(bodies) == 1

    # User and tool messages keep strict path scanning unchanged.
    for role, extra in (('user', {}), ('tool', {'tool_call_id': 'c1'})):
        leak = {'role': role, 'content': r'本机路径在 D:\SecretFolder\data.csv', **extra}
        assert llm.blocked({'messages': [leak], 'tools': []}, key, request=True), f'{role} path must stay blocked'


@pytest.mark.parametrize('formula', [r'“\bar{x}”', r'“\frac{x-\bar{x}}{\sigma}”', r'\frac{x-\bar{x}}{\sigma}'])
def test_formula_mixed_paths_and_replay(application, owner, monkeypatch, formula):
    db = application.state.experiments.paths.database
    settings = llm.LLMSettings(base_url='https://mock.invalid/v1', model='mock')
    llm._write_database(db, settings)
    paths = [r'D:\Secret Lab\a.csv', r'\\server\Secret Lab\a', '/tmp/Secret/a']
    text = formula + '，' + '，'.join('“' + path + '”' for path in paths)
    events = list(stream(application, owner, {'content': '解释公式'},
                         ScriptedModel(llm.ChatResult(content=text, finish_reason='stop')),
                         str(__import__('uuid').uuid4()), reply_stream=True))
    final = events[-1][1]['content']
    assert formula in final and 'Secret' not in str(events)
    sent = []
    def respond(request):
        sent.append(json.loads(request.content)['messages'])
        return _sse_response(formula)
    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    preview = []
    msgs = [dict(role='assistant', content=text, reasoning_content=formula,
                 tool_calls=[dict(id='a', type='function', function=dict(name='datasets.list', arguments='{}'))]),
            dict(role='tool', tool_call_id='a', content='{}')]
    assert client.chat(msgs, [], stream=True, on_delta=preview.append).content == formula
    assert formula in ''.join(preview)
    assert 'Secret' not in str(sent) and 'Secret' not in ''.join(preview)
    from spectrumagent.agent.egress import ReplyPreview
    for value in (text, r'\bar{D:\Secret\a}', r'\bar{api_key=Secret}', r'\bar{[[1,2],[3,4]]}'):
        chunks = []
        check = ReplyPreview(chunks.append, '')
        for char in value:
            check.feed(char)
        check.finish()
        assert 'Secret' not in ''.join(chunks) and '[[' not in ''.join(chunks)
    assert sent[0][0]['reasoning_content'] == llm.redact_reasoning(formula) == formula
    assert formula in sent[0][0]['content']
    for path in paths + ['api_key=private_marker', '[[1,2],[3,4]]']:
        for raw in (path, '“' + path + '”', r'\bar{' + path + '}'):
            with pytest.raises(llm.LLMError) as err:
                client.chat([dict(role='assistant', reasoning_content=raw)], [])
            assert err.value.code == 'EGRESS_BLOCKED' and len(sent) == 1


def test_provider_change_blocks_private_replay(application):
    db = application.state.experiments.paths.database
    calls = []
    def respond(request):
        calls.append(1)
        return httpx.Response(200, json={'choices': [dict(message=dict(content='ok', reasoning_content='x'),
                                                         finish_reason='stop')]})
    client = llm.OpenAICompatibleClient(db, transport=httpx.MockTransport(respond))
    llm._write_database(db, llm.LLMSettings(base_url='https://a.invalid', model='m'))
    reply = client.chat([], [])
    llm._write_database(db, llm.LLMSettings(base_url='https://b.invalid', model='m'))
    with pytest.raises(llm.LLMError) as err:
        client.chat([dict(role='assistant', reasoning_content=reply.reasoning_content)], [])
    assert err.value.code == 'EGRESS_BLOCKED' and len(calls) == 1


def test_core_prompt_forbids_unreceipted_modification_claims():
    assert '回执' in CORE_PROMPT and '修订' in CORE_PROMPT
