"""Inspect only exploration's Python and terminal fields with their own syntax."""
import ast
import io
import json
import re
import tokenize

from spectrumagent.agent.egress import blocked
from spectrumagent.agent.llm import sensitive

PATH = re.compile(r"""(?i)(?:(?<![a-z0-9_])[a-z]:[\\/]|\\\\|(?<![\w)\]/])/(?!/|\s|$)|(?<=[)\]])/(?=[\w.-]+/)|(?<![\w)\]])//(?=[^\d\s]))[^"'\r\n]*""")
FILES = re.compile(r'(?i)(?<![\w.-])(?:\./)?(dev\.(?:npz|csv)|step\.py)\b')
# Accept sandbox paths and single filename components used with WORK_DIR.
ASSET = r"[\w*-]+(?:\.(?!hdr\b|img\b|raw\b|bsq\b|bil\b|bip\b|envi\b|dat\b)[\w-]+)*\.(?:html|json|np[yz]|png|py)"
WORK_FILE = re.compile(r"(?i)(?<![\w./\\:-])(?:\./)?work/(?:[\w-]+/)*" + ASSET + r"(?![\w./\\])")
LEAF = re.compile(ASSET, re.I)
PNG_PREFIX = re.compile(r"data:image/png;base64,(?![A-Za-z0-9+/=])", re.I)
LABEL_SEPARATOR = re.compile(r"(?<=[\u4e00-\u9fff])/(?=[A-Z][A-Z0-9_-]*(?:/|\b))")
HEADER = re.compile(r"""(?i)row_id[\s,;'"|]+target[\s,;'"|]+group_id[\s,;'"|]+fold_id""")
NUMBER = re.compile(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?')
HIDDEN = '[敏感行已隐藏]'
OMITTED = '[已省略原始数据]'


def dense(text):
    # A wrapped vector is still one row. A new summary line starts a fresh budget.
    count = depth = 0
    for line in text.splitlines():
        count += len(NUMBER.findall(line))
        if count > 40:
            return True
        depth = max(0, depth + line.count('[') - line.count(']'))
        if not depth:
            count = 0
    return False


def normalize_markup(text):
    # Inspect the comment body and reject actual PNG bytes; only the syntax is public.
    text = text.replace('/*', ' ').replace('*/', ' ')
    return LABEL_SEPARATOR.sub(' ', PNG_PREFIX.sub('png-prefix', text))


def protected(text):
    # Keep the common detector for credentials, ENVI files and private fields.
    # Normalize small matrix brackets and sandbox-local filenames for inspection only.
    check = normalize_markup(WORK_FILE.sub('asset', FILES.sub('asset', text)))
    if LEAF.fullmatch(check):
        check = 'asset'
    check = re.sub(r'(?i)\b[\w-]+\.npy\b', 'array', check)
    if PATH.search(check):
        return True
    check = check.replace('[', '(').replace(']', ')')
    check = re.sub(r'(?<=[)\]])/(?=\w)|//(?=\d)', ' ', check)
    return sensitive(text) or blocked(check, None)


def safe_code(code):
    if dense(code) or HEADER.search(code) or sensitive(code) or re.search(r'(?i)(?<![a-z0-9_])[a-z]:[\\/]|\\\\', code):
        return False
    # Python's parser distinguishes division from a pathname in a literal,
    # including escapes, implicit concatenation and the fixed parts of f-strings.
    try:
        for node in ast.walk(ast.parse(code)):
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
                value = node.value
                if isinstance(value, bytes):
                    value = value.decode('utf-8', 'replace')
                # Static HTML closing tags and the SVG namespace are not host filenames.
                markup = re.sub(r'</[a-zA-Z][\w:-]*\s*>', ' ', value)
                markup = markup.replace('http://www.w3.org/2000/svg', 'svg').replace('/>', '>')
                if protected(markup) or HEADER.search(value) or dense(value):
                    return False
        for token in tokenize.generate_tokens(io.StringIO(code).readline):
            if token.type == tokenize.COMMENT and protected(token.string):
                return False
    except (ValueError, SyntaxError, tokenize.TokenError, RecursionError):
        return False
    return True


def redact(text):
    def replacement(match):
        return '<sandbox>' if 'spectrum-step-' in match[0] else '<env>'

    lines = text.splitlines()
    result = []
    depth = 0
    start = 0
    count = 0
    raw_table = False
    for line in lines[:200]:
        if HEADER.search(line):
            result.append(OMITTED)
            raw_table = True
            continue
        if raw_table and (not line.strip() or line.lstrip()[0] in '0123456789+-[\'"'):
            continue
        raw_table = False
        if not depth:
            start, count = len(result), 0
        count += len(NUMBER.findall(line))
        depth = max(0, depth + line.count('[') - line.count(']'))
        if count > 40 or (count > 16 and not NUMBER.sub('', line).strip(' ,\t')):
            result[start:] = [OMITTED]
            continue
        line = FILES.sub(lambda m: '<script>' if m[1].lower() == 'step.py' else '<dev_data>', line)
        line = WORK_FILE.sub(lambda m: m[0].removeprefix('./'), line)
        if PATH.search(normalize_markup(line)):
            line = PATH.sub(replacement, normalize_markup(line))
        result.append(HIDDEN if protected(line) else line)
    if len(lines) > 200:
        result.append('…[输出已截断]')
    return '\n'.join(result)


def unsafe_request(payload, key):
    # Check credentials against the exact wire body. Only replace verified fields
    # in the second inspection pass, never in the body sent to the gateway.
    if blocked(payload, key, paths=False, arrays=False, request=True):
        return True
    try:
        if not payload.get('tools') or any(t['function']['name'] not in ('run_python', 'finish')
                                           for t in payload['tools']):
            return True
        messages = []
        scripts = set()
        for item in payload['messages']:
            msg = dict(item)
            if item.get('role') == 'system':
                msg['content'] = WORK_FILE.sub('asset', item['content'])
            calls = item.get('tool_calls')
            if item.get('role') == 'assistant' and calls and len(calls) == 1:
                call = calls[0]
                fn = call['function']
                if fn['name'] == 'run_python':
                    args = json.loads(fn['arguments'])
                    if 'code' in args:
                        if not safe_code(args['code']):
                            return True
                        args['code'] = '<script>'
                        msg['tool_calls'] = [dict(call, function=dict(fn, arguments=json.dumps(args, ensure_ascii=False)))]
                    scripts.add(call['id'])
            if item.get('role') == 'tool' and item['tool_call_id'] in scripts and item['content'].startswith('{'):
                output = json.loads(item['content'])
                for field in ('stdout', 'stderr'):
                    text = output[field]
                    if dense(text) or HEADER.search(text) or any(protected(line) for line in text.splitlines()):
                        return True
                    output[field] = '<checked>'
                msg['content'] = json.dumps(output)
            messages.append(msg)
        return blocked(dict(payload, messages=messages), key, request=True)
    except (KeyError, TypeError, ValueError, RecursionError, AttributeError):
        return True
