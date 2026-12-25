"""Content-free, local estimates. No provider tokenizer, persistent hashes or raw samples."""
from collections import Counter
import json

from .llm import _json


def estimate(text):
    # Roughly four ASCII bytes or one CJK character per token.
    size = len(text.encode('utf-8', errors='replace'))
    return (size + (size - len(text)) // 2 + 3) // 4


def inputs(request, tools, *, previous=None):
    parts = Counter()
    seen = set()
    duplicates = repeated = 0
    for kind, msg in zip(request.categories, request.messages, strict=True):
        content = msg.get('content') or ''
        if kind == 'facts':
            fields = json.loads(content)
            for key, value in fields.items():
                group = {'experiment_draft': 'training', 'inference_draft': 'inference'}.get(key, 'project')
                field = _json({key: value})
                parts[group] += estimate(field)
                fingerprint = hash(field)
                if fingerprint in seen:
                    duplicates += estimate(field)
                elif previous is not None and fingerprint in previous:
                    repeated += estimate(field)
                seen.add(fingerprint)
        elif msg['role'] == 'tool':
            parts['historical_results' if kind == 'history' else 'results'] += estimate(content)
        else:
            parts[kind] += estimate(content)
        if msg.get('tool_calls'):
            parts['historical_calls' if kind == 'history' else 'calls'] += estimate(_json(msg['tool_calls']))
        if msg.get('reasoning_content'):
            parts['reasoning'] += estimate(msg['reasoning_content'])
        if content and msg['role'] == 'tool':
            fingerprint = hash(content)
            if fingerprint in seen:
                duplicates += estimate(content)
            elif previous is not None and fingerprint in previous:
                repeated += estimate(content)
            seen.add(fingerprint)
    if previous is not None:
        previous.update(seen)
    for tool in tools:
        fn = tool['function']
        parts['schema'] += estimate(_json(fn['parameters']))
        parts['definitions'] += estimate(_json({k:v for k,v in fn.items() if k != 'parameters'}))
    total = estimate(_json(dict(messages=request.messages, tools=tools)))
    parts['framing'] = total - sum(parts.values())
    return dict(input_estimate=total, parts=dict(parts), repeated_payload_estimate=duplicates,
                repeated_across_rounds=repeated, rules_by_block=dict(getattr(request, 'rule_sizes', {})),
                followup_feedback=int('correction' in request.blocks))


def outputs(reply):
    return dict(output_estimate=estimate((reply.content or '') + (reply.reasoning_content or '')) +
                sum(estimate(c.name + c.arguments_json) for c in reply.tool_calls or ()),
                tool_requests=len(reply.tool_calls or ()))

