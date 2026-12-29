"""Bounded inspection of model data and local conversation records.

Only a tool's actual parameter schema can declare credential fields. JSON
inside messages, arguments, descriptions and examples is always data.
"""
import json
import re


# A slash between words, a ratio, a numeric list (e.g. 3\5\7 from Chinese IME)
# and a field followed by ':' are ordinary prose. A drive needs a separator.
# Match POSIX roots after punctuation too; block any non-numeric backslash.
_LOCATION = r"(?:路径|目录|文件夹|文件名|位置|读取|打开|导入|保存|[是为在从到])/"
_PART = r"[^/，。；、\r\n]+"
_HAN_PART = r"(?<=[\u4e00-\u9fff])/[a-z0-9_.-]+"
DENY_TEXT = re.compile(
    r"(?<![a-z0-9_])[a-z]:[\\/]|(?<!\d)\\|\\(?!\d)|(?<![\w/])/(?=[^\s/])|(?<![\w:/])//(?=\S)|(?:^|[^\w])(?:~|\.{1,2})/"
    # A Han character is a word character too. In location phrases the
    # slash starts a root, regardless of the alphabet or suffix of its tail.
    r"|(?:路径|目录|文件夹|文件名|位置)\s*(?:是|为|在|位于)/(?=\S)"
    r"|(?:本地(?:路径|目录|文件夹)|位于|来自)/(?=\S)"
    rf"|{_LOCATION}(?={_PART}/)|{_HAN_PART}/(?=[a-z0-9_.-])"
    r"|\.(?:img|hdr|mat)(?![a-z0-9_])"
    r"|[\w-]\.(?:npz|npy|csv|xlsx?|json|ya?ml|dat|raw|tiff?|txt|h5|bin|png|jpe?g|bmp|gif|webp|hdf5|envi|bil|bip|bsq)(?![a-z0-9_])"
    r"|(?<![a-z0-9_])label_map(?![a-z0-9_])", re.I)
_DRIVE = re.compile(r"(?<![a-z0-9_])[a-z]:[\\/]", re.I)
_LOCAL_FIELD = re.compile(r"(?:.*_)?(?:path|paths|directory|folder|filename|file_path|(?:本地)?(?:路径|目录|文件夹))", re.I)
_PRIVATE_DATA = re.compile(
    r"(?:.*_)?(?:review_token|preview_token|confirmation_token|restart_token|draft_token|confirmation_id|"
    r"ticket|ticket_id|review_turn|check_id|study_preview_id|split_preview_id|review_ref|receipt_ref|"
    r"control_ref|deletion_ref|base64_image|raw_image|spectral_data|sample_id|row_ids|spectral_vector|"
    r"spectra_json|operation_ref|apply_ref|apply_refs|confirmation_binding|"
    r"split_binding|control_proof|expected_sha256|spectra|spectrum_values|spectral_values|raw_spectrum|"
    r"raw_pixels|images_base64|image_data|image_base64|png_base64|pixel_values|coordinates|coords|vertices|geometry|polygon|sample_records|"
    r"sample_rows|per_sample|predictions|sample_predictions|filenames?|raw_spectra|spectral_matrix|spectrum_array)", re.I)
_RAW_TEXT = re.compile(r"data:image/|(?:^|[^\w])(?:review_token|preview_token|confirmation_token|"
                       r"restart_token|draft_token|ticket_id|study_preview_id|split_preview_id|confirmation_id)\s*[:=：]\s*\S", re.I)
_MATRIX = re.compile(r"\[\s*\[")
_CN_FIELD = r"(?:密钥|秘钥|密码|令牌|口令)"
_API_FIELD = rf"(?:(?:openai|llm|x)[\s_-]*)?api[\s_-]*(?:key|token|secret|{_CN_FIELD})"
_FIELD = (rf"(?:{_API_FIELD}|access[\s_-]*(?:token|key)|refresh[\s_-]*token|"
          r"auth[\s_-]*token|authorization|bearer[\s_-]*token|token|password|passwd|"
          rf"client[\s_-]*secret|secret(?:[\s_-]*key)?|(?:(?:openai|llm|访问|认证|刷新)[\s_-]*)?{_CN_FIELD})")
_ALIAS = rf"[（(]\s*(?:key|token|{_API_FIELD}|{_CN_FIELD})\s*[）)]"
_SECRET_FIELD = re.compile(rf"{_FIELD}(?:\s*{_ALIAS})?", re.I)
# Keep the identifier boundary for English names (review_token, max_tokens).
# A Chinese label can also immediately follow the name of a service.
_ASSIGNMENT = re.compile(
    rf"""(?:(?<![a-z0-9_]){_FIELD}|{_CN_FIELD})["'”’」』】`]?\s*"""
    rf"(?:{_ALIAS}\s*)?"
    r"(?:(?P<explicit>的?值|设置|设)\s*)?(?P<link>[:=：＝]|是|为|is\b)\s*", re.I)
_SECRET_TEXT = re.compile(
    rf"""(?:(?<![a-z0-9_]){_API_FIELD}|{_CN_FIELD}|[我你]的\s*token)["'”’」』】`]?\s+["'“‘「『`]?[a-z0-9_-]{{6,}}"""
    r"|(?<![a-z0-9_])(?:bearer\s+\S+|sk-[a-z0-9_-]{8,})"
    r"|https?://[^/:\s]+:[^/\s]+@", re.I)
_EMPTY_VALUE = re.compile(r"""(?:null|""|'')(?=$|[\s,;，；。}\]])""", re.I)
# Match only the clause immediately after a copula. Keep definitions
# bounded, with a descriptive prefix and a technical noun or purpose.
_CLAUSE_END = r"(?=[ \t]*(?:$|[\r\n，。；！？,;!?]|\.(?:\s|$)))"
_QUESTION = (r"(?:什么|啥)(?:意思|含义|用途|作用|东西|概念|用的)?|[做干]什么用?的|"
             r"(?:怎么|如何)(?:用|使用|计算|计费|获取|配置)(?:的)?|"
             r"(?:否|不是)(?:必需|必须|必填|需要|必要|收费|区分大小写)(?:的)?")
_DEFINITION = (r"(?:一[种个段串]|用于|用来|指|调用|访问|大?(?:语言)?模型|文本|身份|认证|验证|服务端|接口|API)"
               r"(?:[\u3400-\u9fff \t]|API){0,64}"
               r"(?:凭据|凭证|密钥|令牌|标识符?|单位|单元|片段|字符串|认证|鉴权|验证|验证身份|认证身份)(?:的)?")
_CONCEPT = re.compile(rf"(?:{_QUESTION}|{_DEFINITION}){_CLAUSE_END}", re.I)
_EN_CONCEPT = re.compile(
    r"an? (?:authentication |access |basic )?(?:credential|identifier|key|unit of text|text unit)"
    + _CLAUSE_END, re.I)
_ESCAPES = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')
_EMBEDDED = re.compile(r'[\[{]\s*(?:"|[{\[\d-])')
_SCHEMA_CHILDREN = {"items", "additionalProperties", "not", "contains", "if", "then", "else"}
_SCHEMA_LISTS = {"anyOf", "oneOf", "allOf", "prefixItems"}


def _has_secret(text):
    if _SECRET_TEXT.search(text):
        return True
    for match in _ASSIGNMENT.finditer(text):
        start = match.end()
        if start == len(text) or _EMPTY_VALUE.match(text, start):
            continue
        if not match["explicit"]:
            link = match["link"].lower()
            if link in ("是", "为") and _CONCEPT.match(text, start):
                continue
            if link == "is" and _EN_CONCEPT.match(text, start):
                continue
        return True
    return False


def _distinct(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("ambiguous object")
        result[name] = value
    return result


_DECODER = json.JSONDecoder(object_pairs_hook=_distinct)


# Strip TeX tokens only, never their arguments or path components.
# A control word can end immediately before a closing math delimiter.
_USER_MATH = re.compile(r"\\(?:frac|sqrt|bar|sum|sigma|alpha|beta|mu|theta|left|right|mathrm|mathbf|log|exp|times|cdot)\b")
_LATEX_COMMAND = re.compile(
    r"(?<![\\\w])\\[A-Za-z]{2,}(?![\w/]|\\(?![)\]]))|(?<!\\)\\[()[\]{}%,;! ]")
_MATH_DELIMITER = re.compile(r'(?<!\\)(?:\$\$? | \\[()[\]])', re.X)
_INDEXED_COMMAND = re.compile(r'(?<![\\\w])\\[A-Za-z]{2,}(?=_(?:\{|[a-zA-Z0-9](?!\w)))')


def _tex_literal(text, replacement):
    # A subscript can also look like a folder name. Only recognize indexed
    # commands inside paired math delimiters. Inspect the entire index as data.
    if '_' in text and '\\' in text:
        pieces, offset, closing = [], 0, None
        for delimiter in _MATH_DELIMITER.finditer(text):
            token = delimiter.group()
            if closing is None:
                closing = {'$':'$', '$$':'$$', r'\(':r'\)', r'\[':r'\]'}.get(token)
                start = delimiter.end()
            elif token == closing:
                pieces.append(text[offset:start])
                pieces.append(_INDEXED_COMMAND.sub(replacement, text[start:delimiter.start()]))
                offset, closing = delimiter.start(), None
        if pieces:
            text = ''.join(pieces) + text[offset:]
    return _LATEX_COMMAND.sub(replacement, text)


class _Inspection:
    # Count decoded strings too. Each decode costs at least the input length.
    chars = 4 * 1024 * 1024
    nodes = 100_000

    def __init__(self, key, paths, arrays):
        self.key, self.paths, self.arrays = key, paths, arrays

    def text(self, text, depth, *, pattern=False, reasoning=False):
        self.chars -= len(text)
        if self.chars < 0 or depth > 48 or self.key and self.key in text:
            return True
        if self.arrays and (_MATRIX.search(text) or _RAW_TEXT.search(text)):
            return True
        if self.paths and _DRIVE.search(text):
            # In quoted user prose a Windows separator can look like a JSON
            # control escape (for example a tab). Check before decoding too.
            return True
        stripped = text.strip()
        if stripped.startswith(("{", "[", '"')) and stripped.endswith(("}", "]", '"')):
            try:
                decoded = _DECODER.decode(stripped)
            except json.JSONDecodeError:
                # Prompts may contain pseudo-code or JSON embedded in prose.
                pass
            else:
                return self.visit(decoded, depth + 1)
        if _has_secret(text):
            return True
        # Mixed prose and JSON. Advance over complete spans and charge failed
        # attempts too, so a sequence of unmatched brackets cannot cost O(n²).
        offset = 0
        while match := _EMBEDDED.search(text, offset):
            try:
                decoded, offset = _DECODER.raw_decode(text, match.start())
            except json.JSONDecodeError:
                self.chars -= len(text) - match.start()
                if self.chars < 0:
                    return True
                offset = match.end()
            else:
                if self.visit(decoded, depth + 1):
                    return True
        if reasoning == 'math':
            # Remove only recognized math control tokens, never their arguments.
            literal = _USER_MATH.sub(' ', text)
            return self.paths and bool(DENY_TEXT.search(literal))
        if reasoning:
            # Ignore TeX control sequences only in the path check. Raw separators,
            # network paths, absolute paths and file names still require protection.
            literal = _tex_literal(text, " ")
            return self.paths and bool(DENY_TEXT.search(literal))
        if self.paths:
            # A schema regex can use e.g. \d or \. but is still checked for
            # credentials, examples and path literals.
            literal = re.sub(r"\\(?:[dDsSwW.]|x[0-9a-fA-F]{2})", "", text) if pattern else text
            if DENY_TEXT.search(literal):
                return True
        if "\\" in text and not pattern:
            unescaped = _ESCAPES.sub(lambda m: json.loads('"' + m[0] + '"'), text)
            if unescaped != text:
                return self.text(unescaped, depth + 1)
        return False

    def visit(self, data, depth=0, *, kind="", private=False):
        self.nodes -= 1
        if self.nodes < 0 or depth > 48:
            return True
        if isinstance(data, str):
            return self.text(data, depth, pattern=kind == "pattern", reasoning="math" if kind == "math" else kind == "reasoning")
        if isinstance(data, (list, tuple)):
            if self.arrays and len(data) > 16 and all(type(v) in (float, int) for v in data):
                # Integer step enums and ordinal selections are not spectra.
                if any(type(v) is float for v in data) or len(data) > 128 and kind != 'branches':
                    return True
            child = {"tools": "tool", "branches": "schema", "messages": "message",
                     "calls": "call_item"}.get(kind, "")
            return any((self.arrays and isinstance(v, (list, tuple)))
                       or self.visit(v, depth + 1, kind=child, private=private) for v in data)
        if not isinstance(data, dict):
            return data is not None and type(data) not in (int, float, bool)
        if self.arrays and any(all(type(data.get(k)) in (float, int) for k in pair)
                               for pair in (('x', 'y'), ('row', 'col'))):
            return True
        for name, value in data.items():
            if not isinstance(name, str) or self.text(name, depth, pattern=kind == "patternProperties"):
                return True
            child = ""
            if kind == "request" and name == "tools":
                child = "tools"
            elif kind == "request" and name == "messages":
                child = "messages"
            elif kind == "message" and name == "tool_calls":
                child = "calls"
            elif kind == "call_item" and name == "function":
                child = "call"
            elif kind == "call" and name == "arguments" and isinstance(value, str):
                # A saved tool argument string must decode unambiguously.
                if len(value) > self.chars or not isinstance(_DECODER.decode(value), dict):
                    return True
            elif (kind == "message" and data.get("role") == "user" and name == "content"
                  and isinstance(value, str) and _USER_MATH.search(value)):
                child = "math"
            elif (kind == "message" and data.get("role") == "assistant"
                  and name in ("content", "reasoning_content") and isinstance(value, str)):
                # Assistant-authored natural language (may contain LaTeX formulas)
                # is replayed to the model; keys, matrices and drive paths stay checked.
                child = "reasoning"
            elif kind == "tool" and name == "function":
                child = "function"
            elif kind == "function" and name == "parameters":
                child = "schema"
            elif kind == "schema":
                if name in {"properties", "$defs", "definitions"}:
                    child = "properties"
                elif name == "patternProperties":
                    # Each key is a regex and each value is a subschema.
                    child = "patternProperties"
                elif name in _SCHEMA_CHILDREN:
                    child = "schema"
                elif name in _SCHEMA_LISTS:
                    child = "branches"
                elif name == "pattern":
                    child = "pattern"
            elif kind in {"properties", "patternProperties"}:
                child = "schema"
            if self.arrays and name == 'reasoning_content' and (kind != 'message' or data.get('role') != 'assistant'):
                return True
            sensitive = bool(_SECRET_FIELD.fullmatch(name.strip()))
            present = value is not None and value != ""
            declaration = kind == "properties" and isinstance(value, dict) and bool(
                value.keys() & {"type", "anyOf", "oneOf", "allOf", "$ref"})
            confidential = bool(_PRIVATE_DATA.fullmatch(name.strip()))
            if self.arrays and present and not declaration and (
                    confidential or name == 'image' and type(value) not in (bool, int)):
                return True
            if self.arrays and name in ('images', 'pixels', 'samples', 'sample_ids', 'spectrum', 'records') and isinstance(value, list):
                return True
            if sensitive and present and not declaration:
                return True
            if self.paths and _LOCAL_FIELD.fullmatch(name) and not declaration:
                # In an explicit location field even a relative directory
                # such as "samples/train" isn't an abbreviation.
                entries = value if isinstance(value, (tuple, list)) else (value,)
                if any(isinstance(v, str) and "/" in v for v in entries):
                    return True
            if private and present and name in {"default", "const", "enum", "example", "examples", "value"}:
                return True
            if self.visit(value, depth + 1, kind=child, private=private or sensitive or confidential):
                return True
        return False


def blocked(value, key, *, paths=True, arrays=True, request=False):
    try:
        return _Inspection(key, paths, arrays).visit(value, kind="request" if request else "")
    except (RecursionError, ValueError, OverflowError):
        return True


# A completed record can be inspected recursively. A prefix cannot. Defer
# structural data, paths, credential fields and provider markup to final
# validation. Never resume inside the value of a suspected private field.
_DEFER = re.compile(
    r"[\\{]|(?<![a-z0-9_])(?:bearer|sk-|https?:)|[0-9a-f]{8}-"
    r"|<\s*[^\s\d.=+\-\u4e00-\u9fff]|\[(?![\s\w.,，、+-]*(?:\]|\Z))", re.I)
# Hold plain bracketed labels until closed. Quotes, nested structures and
# path delimiters still defer the entire value to full response validation.
# Use the same left context as DENY_TEXT, even when it was already displayed.
_OPEN = re.compile(
    rf"(?:{_LOCATION}{_PART}|{_HAN_PART}/?|/|<\s*|\[[^\]]*|(?<![a-z0-9_])[a-z]:"
    r"|(?<![a-z0-9_.~-])[a-z0-9_.~-]+)\Z", re.I)


class ReplyPreview:
    def __init__(self, emit, key, filenames=()):
        self.emit = emit
        self.private = tuple(s.casefold() for s in (key, *filenames) if s)
        self.key = key
        self.pending = ''
        self.context = ''
        self.formula_pending = False

    def finish(self):
        # The last open word is releasable only after full response validation.
        if self.emit and self.formula_pending:
            # A command and a path have indistinguishable prefixes. Only
            # release complete, short mathematical text after all checks.
            sample = self.context + self.pending
            literal = _tex_literal(sample, 'x')
            if (literal == sample or not re.fullmatch(r'[a-zA-Z0-9_{}^+*=().,，。、“”‘’$\s\-]+', literal)
                    or _SECRET_FIELD.search(sample) or _DEFER.search(literal.replace('{', ''))
                    or any(s in sample.casefold() for s in self.private)
                    or blocked({'messages': [{'role': 'assistant', 'content': sample}]}, self.key, request=True)):
                self.emit = None
        if self.emit and self.pending:
            self.emit(self.pending)
            self.pending = ''

    def feed(self, text):
        # A provider may deliver an entire answer in a single network read.
        for start in range(0, len(text), 200):
            if not self.emit:
                break
            self._append(text[start:start+200])

    def _append(self, text):
        self.pending += text
        sample = self.context + self.pending
        if '\\' in self.pending and len(self.pending) <= 8192:
            self.formula_pending = True
            return
        folded = sample.casefold()
        if (len(self.pending) > 8192 or _DEFER.search(sample) or _SECRET_FIELD.search(sample)
                or blocked(sample, self.key) or any(s in folded for s in self.private)):
            self.emit = None
            return
        # Keep open identifiers (including drive letters and sk- prefixes)
        # and every possible prefix of the actual credential / source names.
        tail = _OPEN.search(sample)
        end = max(0, tail.start()-len(self.context)) if tail else len(self.pending)
        for value in self.private:
            for size in range(min(len(self.pending), len(value)-1), 0, -1):
                if value.startswith(self.pending[-size:].casefold()):
                    end = min(end, len(self.pending)-size)
                    break
        if end:
            visible, self.pending = self.pending[:end], self.pending[end:]
            # A rolling window can cut 136/161 at the slash. Never reclassify
            # an already checked separator as a new absolute root.
            self.context = (self.context + visible)[-128:].lstrip('/')
            self.emit(visible)
