"""G1 gateway: OpenAI-compatible HTTP, egress backstop, content-free audit.

Callers must rebuild context from the TASK-07 §2.3 whitelist (ids, class codes,
metric numbers and tool names). This deny scan is a fallback, not the primary
boundary. Tool/context construction belongs to 12.2, outside this module.
"""
from abc import ABC, abstractmethod
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import re
from time import perf_counter_ns
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from backend.database import connect_database
from .egress import DENY_TEXT as _DENY_TEXT, ReplyPreview, blocked
from spectrumagent.data import DataError
from .migrations import SETTING_KEYS
from .execution import RequestCancelled


# HTTPX logs the complete provider URL at INFO. Keep the content-free llm_call
# audit and leave logging for concurrent local HTTP clients unchanged.
_model_request = ContextVar("spectrumagent_model_request", default=False)
logging.getLogger("httpx").addFilter(lambda record: not _model_request.get())


@dataclass(repr=False)
class _Credentials:
    key: str = field(default="", repr=False)


# Process memory only. Never serialize this container or include it in logs.
# The encrypted-at-rest copy lives in credential_store and is restored once at
# engine startup by api/settings.py; this container stays the sole runtime holder.
_credentials = _Credentials()


def set_api_key(key: str) -> None:
    _credentials.key = key


def has_api_key() -> bool:
    return bool(_credentials.key)


class LLMSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    base_url: StrictStr = ""
    model: StrictStr = ""
    temperature: StrictStr = ""
    max_tokens: StrictStr = ""
    timeout_ms: StrictStr = ""
    egress_enabled: bool = True

    @field_validator("egress_enabled", mode="before")
    @classmethod
    def egress_switch(cls, value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value in {"1", "0"}:
            return value == "1"
        raise ValueError("egress_enabled must be a boolean or the string 1/0")

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value):
        if value:
            try:
                url = httpx.URL(value)
            except httpx.InvalidURL:
                raise ValueError("invalid HTTP(S) base URL") from None
            if (url.scheme not in {"http", "https"} or not url.host
                    or url.userinfo or "?" in value or "#" in value):
                raise ValueError("URL must be an HTTP(S) base without credentials/query/fragment")
        return value

    @field_validator("temperature", "max_tokens", "timeout_ms", mode="before")
    @classmethod
    def numeric_setting(cls, value, info):
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError("numeric setting or empty string required")
        if value == "":
            return value
        text = str(value)
        if info.field_name == "temperature":
            if not math.isfinite(float(text)):
                raise ValueError("finite temperature required")
        elif int(text) <= 0:
            raise ValueError("positive integer required")
        return text


def read_settings(database: Path) -> LLMSettings:
    with connect_database(database) as db:
        values = dict(db.execute("SELECT key,value FROM llm_settings"))
    return LLMSettings(**{key: values[key] for key in SETTING_KEYS})


def _write_database(database: Path, settings: LLMSettings) -> None:
    with connect_database(database) as db:
        db.executemany("UPDATE llm_settings SET value=? WHERE key=?",
                       [(("1" if value else "0") if key == "egress_enabled" else value, key)
                        for key, value in settings.model_dump().items()])


def write_settings(database: Path, settings: LLMSettings, *, permanent_root: Path | None = None) -> None:
    """Publish settings to the session DB and snapshot them to the permanent root.

    Persisting first keeps the same guarantee as the API key: a successful save
    means the configuration really survives a restart. The local settings API
    uses this function for both panel and desktop command saves.
    """
    from . import settings_store
    root = permanent_root or settings_store.root_from_database(database)
    settings_store.save(root, settings.model_dump())
    _write_database(database, settings)


def restore_settings(database: Path, permanent_root: Path | None = None) -> bool:
    """Restore the saved model configuration into a fresh session's empty DB.

    Values explicitly configured in this session always win; a restart starts
    from the pristine defaults and therefore adopts the snapshot. Returns
    whether a snapshot was applied.
    """
    from . import settings_store
    from pydantic import ValidationError
    root = permanent_root or settings_store.root_from_database(database)
    values = settings_store.load(root)
    if values is None:
        return False
    try:
        saved = LLMSettings.model_validate(values)
    except ValidationError:
        return False
    if read_settings(database) != LLMSettings():
        return False
    _write_database(database, saved)
    return True


class ToolCall(BaseModel):
    id: str
    name: str
    arguments_json: str


class Usage(BaseModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class ChatResult(BaseModel):
    content: str | None
    reasoning_content: str | None = Field(default=None, repr=False, exclude=True)
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage | None = None
    finish_reason: str | None


class LLMError(DataError):
    def __init__(self, code: str, status: str, detail=None):
        super().__init__(code, detail or code)
        self.status = status


class LLMClient(ABC):
    @abstractmethod
    def chat(self, messages, tools, *, stream=False) -> ChatResult:
        """Return a complete result or a distinguishable, audited LLMError."""


def _json(value):
    # Reproducible prompt digest, independent of dictionary insertion order.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sensitive(value):
    """Credentials are forbidden in the local journal as well as on the wire."""
    return blocked(value, _credentials.key, paths=False, arrays=False)


def sensitive_input(body):
    # The desktop restart action calls its server-issued UUID "token".
    # Inspect its value as a business reference, keeping the original action
    # intact for request hashing, validation and the restart ownership check.
    action = body.get("ui_action")
    if isinstance(action, dict) and action.get("kind") == "inference_restart" and "token" in action:
        action = dict(action)
        token = action.pop("token")
        return sensitive(token) or sensitive({**body, "ui_action": action})
    return sensitive(body)


_PRIVATE_MESSAGE = "消息含敏感信息或无法安全检查，请移除凭据后重试"


def sensitive_error():
    return "error", {"code": "EGRESS_BLOCKED", "detail": _PRIVATE_MESSAGE}


def require_safe_record(value):
    if sensitive(value):
        raise LLMError("EGRESS_BLOCKED", "blocked", _PRIVATE_MESSAGE)


def _egress_blocked(value):
    return blocked(value, _credentials.key, request=isinstance(value, dict) and "messages" in value)


ABSOLUTE_FRAGMENT = re.compile(r"""(?i)["“‘'](?:[a-z]:[\\/]|\\\\|/(?=\S))[^"”’'\r\n]+["”’']|"""
                               r"""(?:(?<![a-z0-9_])[a-z]:[\\/]|\\\\|(?<![\w:/])/(?=\S))[^\r\n，,。；;、！？!?]+""")


def _hide_user_paths(messages):
    return [
        {**message, "content": ABSOLUTE_FRAGMENT.sub(" 本地输入源 ", message["content"])}
        if message.get("role") == "user" and isinstance(message.get("content"), str) else message
        for message in messages
    ]


def _mask_drive_paths(text):
    """Mask explicit drive-letter and UNC absolute paths (including spaces) without erasing LaTeX formulas."""
    return ABSOLUTE_FRAGMENT.sub("本地输入源", text)


def _redact_assistant_paths(messages):
    result = []
    for message in messages:
        if message.get("role") != "assistant":
            result.append(message)
            continue
        updated = dict(message)
        if isinstance(updated.get("content"), str):
            updated["content"] = _mask_drive_paths(updated["content"])
        result.append(updated)
    return result


def redact_reasoning(text: str) -> str:
    """Use the same checks as the ephemeral assistant replay field."""
    replay = {"messages": [{"role": "assistant", "reasoning_content": text}]}
    return "[敏感内容已隐藏]" if _egress_blocked(replay) else text


def check_reply(result):
    # Check the entire batch before resolving even the first tool or saving
    # excerpts of invalid arguments. Reasoning has a separate, ephemeral path.
    require_safe_record([result.content, result.finish_reason,
                         [call.model_dump() for call in result.tool_calls]])


def _parse_result(body):
    if not isinstance(body, dict) or not isinstance(body.get("choices"), list) or not body["choices"]:
        raise ValueError("invalid choices")
    choice = body["choices"][0]
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        raise ValueError("invalid message")
    message = choice["message"]
    return ChatResult(
        content=message.get("content"), reasoning_content=message.get("reasoning_content"),
        finish_reason=choice.get("finish_reason"),
        tool_calls=[ToolCall(id=call["id"], name=call["function"]["name"],
                             arguments_json=call["function"]["arguments"])
                    for call in (message.get("tool_calls") or [])],
        usage=Usage(**body["usage"]) if body.get("usage") is not None else None,
    )


def validate_tool_response(result):
    """Never execute tool-looking prose or a truncated tool response."""
    check_reply(result)
    if result.finish_reason in {"length", "max_tokens"}:
        raise LLMError("LLM_OUTPUT_TRUNCATED", "http_error", "模型输出达到长度上限，请提高输出上限后重试")
    if (re.search(r"<[^>]*(?:DSML|tool_calls?|invoke)\b", result.content or "", re.I)
            or result.finish_reason == "tool_calls" and not result.tool_calls
            or len({call.id for call in result.tool_calls}) != len(result.tool_calls)):
        raise LLMError("LLM_TOOL_PROTOCOL", "http_error", "模型未返回有效的原生工具调用，请检查模型的工具调用兼容性")


def _workflow_wire(messages, tools, available_names=()):
    """Use portable function names at the provider boundary, retain domain names locally."""
    if not any("." in tool["function"]["name"] for tool in tools or []):
        return messages, tools, {}
    def wire_name(name):
        return "sa_" + name.replace(".", "__")

    names = set(available_names) | {tool["function"]["name"] for tool in tools}
    mapping = {name: wire_name(name) for name in names}
    if len(set(mapping.values())) != len(mapping):
        raise LLMError("LLM_TOOL_PROTOCOL", "http_error")
    wire_tools = [{**tool, "function": {**tool["function"], "name": mapping[tool["function"]["name"]]}} for tool in tools]
    wire_messages = []
    for message in messages:
        item = dict(message)
        if "tool_calls" in item:
            item["tool_calls"] = [{**call, "function": {**call["function"],
                                  "name": wire_name(call["function"]["name"]) if "." in call["function"]["name"]
                                  else mapping.get(call["function"]["name"], call["function"]["name"])}}
                                 for call in item["tool_calls"]]
        wire_messages.append(item)
    return wire_messages, wire_tools, {wire: name for name, wire in mapping.items()}


async def _parse_stream(response, preview, control, record_usage):
    content, calls, finish = [], {}, None
    reasoning = []
    finished = False
    async for line in response.aiter_lines():
        if control:
            control.check()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if data == "[DONE]":
            finished = True
            break
        body = json.loads(data)
        if "error" in body:
            raise ValueError("provider stream error")
        if body.get("usage") is not None:
            record_usage(Usage(**body["usage"]))
        for choice in body.get("choices", []):
            if choice["index"] != 0:
                continue
            if finish is not None:
                raise ValueError("unexpected choice after final chunk")
            delta = choice.get("delta", {})
            if delta.get("content") is not None:
                if not isinstance(delta["content"], str):
                    raise ValueError("invalid content")
                content.append(delta["content"])
                preview.feed(delta["content"])
            if delta.get("reasoning_content") is not None:
                reasoning.append(delta["reasoning_content"])
            for call in delta.get("tool_calls") or ():
                if type(call["index"]) is not int or call["index"] < 0:
                    raise ValueError("invalid call index")
                accumulated = calls.setdefault(call["index"], {"id": "", "name": "", "arguments_json": ""})
                accumulated["id"] += call.get("id") or ""
                function = call.get("function") or {}
                accumulated["name"] += function.get("name") or ""
                accumulated["arguments_json"] += function.get("arguments") or ""
            if choice.get("finish_reason") is not None:
                finish = choice["finish_reason"]
    if not finished or sorted(calls) != list(range(len(calls))) or not (content or calls or finish):
        raise LLMError("LLM_PROTOCOL", "http_error", "未收到完整的模型回复，未执行未完成的调用。")
    return ChatResult(content="".join(content) if content else None,
                      reasoning_content="".join(reasoning) if reasoning else None,
                      tool_calls=[ToolCall(**calls[i]) for i in sorted(calls)],
                      finish_reason=finish)


class _ExplorationReplay:
    """Per-run capability for the two-tool exploration protocol only."""


class _Replay(str):
    # Only the in-memory provider response owns this provenance. JSON persistence
    # cannot recreate it, and neither the client nor audit retains the text.
    def __new__(cls, value, scope, origin, call_ids):
        obj = super().__new__(cls, value)
        obj.scope, obj.origin, obj.call_ids = scope, origin, call_ids
        return obj

    def __repr__(self):
        return '<protected>'


class OpenAICompatibleClient(LLMClient):
    def __init__(self, database: Path, *, transport: httpx.BaseTransport | None = None,
                 session_id: str | None = None, default_timeout: float | None = None):
        self.database = database
        self.transport = transport  # httpx.MockTransport injection: no tokens/network.
        self.session_id = session_id
        # Only used when timeout_ms is blank. The settings verification probe
        # supplies a bounded value so an unconfigured timeout cannot hang the UI.
        self.default_timeout = default_timeout
        self._reasoning_origin = None
        self._issuer = object()

    def chat_cancellable(self, messages, tools, control, *, available_names=(), on_delta=None, filenames=(), replay_scope=None):
        return self.chat(messages, tools, control=control, available_names=available_names,
                         stream=on_delta is not None, on_delta=on_delta, filenames=filenames, replay_scope=replay_scope)

    def chat(self, messages, tools, *, stream=False, control=None, available_names=(),
             on_delta=None, filenames=(), replay_scope=None) -> ChatResult:
        started = perf_counter_ns()
        audit_id = str(uuid4())
        self.last_audit_id = audit_id
        settings = read_settings(self.database)
        actual_model = settings.model
        address = settings.base_url
        digest = sha256(b"[]").hexdigest()
        names = []
        key = _credentials.key
        audit_model = "" if blocked(actual_model, key) else actual_model
        usage = None
        http_status, error_stage = None, None
        status, error = "http_error", "LLM_HTTP"
        request_context = _model_request.set(True)
        try:
            if not settings.egress_enabled:
                raise LLMError("LLM_EGRESS_DISABLED", "blocked")
            if (self._reasoning_origin and self._reasoning_origin != (address, actual_model)
                    and any(m.get("reasoning_content") for m in messages)):
                raise LLMError("EGRESS_BLOCKED", "blocked")
            origin = (self._issuer, address, actual_model)
            for message in messages:
                value = message.get('reasoning_content')
                if value is None:
                    continue
                if isinstance(value, _Replay):
                    ids = tuple(c.get('id') for c in message.get('tool_calls', ()))
                    if (replay_scope is None or value.scope is not replay_scope or value.origin != origin or not ids
                            or not set(ids).issubset(value.call_ids) or message.get('role') != 'assistant'):
                        raise LLMError("EGRESS_BLOCKED", "blocked")
                elif replay_scope is not None:
                    raise LLMError("EGRESS_BLOCKED", "blocked")
            original = {"messages": messages, "tools": tools}
            exploration = type(replay_scope) is _ExplorationReplay
            if exploration:
                from spectrumagent.exploration.privacy import unsafe_request
            if blocked(original, key, paths=False, arrays=not exploration, request=True):
                raise LLMError("EGRESS_BLOCKED", "blocked")
            messages = _redact_assistant_paths(_hide_user_paths(messages))
            prepared = {"messages": messages, "tools": tools}
            unsafe = unsafe_request(prepared, key) if exploration else blocked(prepared, key, request=True)
            if unsafe:
                raise LLMError("EGRESS_BLOCKED", "blocked")
            names = [tool["function"]["name"] for tool in (tools or [])]
            audit_messages = [{k: v for k, v in message.items() if k != "reasoning_content"}
                              for message in messages]
            digest = sha256(_json(audit_messages).encode("utf-8")).hexdigest()
            if not address or not actual_model:
                raise LLMError("LLM_NOT_CONFIGURED", "http_error")
            if blocked(address, key, paths=False, arrays=False):
                raise LLMError("EGRESS_BLOCKED", "blocked")
            endpoint = address.rstrip("/") + "/chat/completions"
            def protocol(items):
                return [(index, m.get('role'), tuple(c.get('id') for c in m.get('tool_calls') or ()),
                         m['reasoning_content']) for index, m in enumerate(items) if 'reasoning_content' in m]

            expected = protocol(messages)
            wire_messages, wire_tools, reverse_names = _workflow_wire(messages, tools, available_names)
            payload = {"model": actual_model, "messages": wire_messages, "stream": stream}
            if wire_tools:
                payload["tools"] = wire_tools
            if settings.temperature != "":
                payload["temperature"] = float(settings.temperature)
            if settings.max_tokens != "":
                payload["max_tokens"] = int(settings.max_tokens)
            if stream:
                payload["stream_options"] = {"include_usage": True}
            # Freeze one body for all transports. Inspect the exact JSON after
            # name mapping, schema expansion and insertion of settings.
            try:
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
                decoded = json.loads(body)
                unsafe = unsafe_request(decoded, key) if exploration else blocked(decoded, key, request=True)
                if not unsafe:
                    unsafe = protocol(decoded['messages']) != expected
            except (TypeError, ValueError, RecursionError, OverflowError):
                unsafe = True
            if unsafe:
                raise LLMError("EGRESS_BLOCKED", "blocked")
            # Empty timeout is explicitly unconfigured, not an invented number.
            # A caller may supply a bounded default for its own probe request.
            timeout = (int(settings.timeout_ms) / 1000 if settings.timeout_ms != ""
                       else self.default_timeout)
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = "Bearer " + key
            if control is not None or stream:
                preview = ReplyPreview(on_delta, key, filenames) if stream else None
                bounded_timeout = timeout if timeout is not None else 300

                def record_usage(value):
                    # A disconnect after the usage frame must not erase the audit.
                    nonlocal usage
                    usage = value

                async def request():
                    nonlocal http_status
                    async with httpx.AsyncClient(transport=self.transport, timeout=bounded_timeout, trust_env=False,
                                                 follow_redirects=False) as client:
                        if control:
                            control.check_goal()
                        async with client.stream("POST", endpoint, content=body, headers=headers) as response:
                            http_status = response.status_code
                            if preview and response.is_success:
                                return await _parse_stream(response, preview, control, record_usage)
                            await response.aread()
                            response.raise_for_status()
                            return _parse_result(response.json())
                async def bounded_request():
                    operation = control.wait_for(request()) if control else request()
                    return await operation if stream else await asyncio.wait_for(operation, timeout=bounded_timeout)
                result = asyncio.run(bounded_request())
            else:
                with httpx.Client(transport=self.transport, timeout=timeout, trust_env=False,
                              follow_redirects=False) as client:
                    from backend.database import write_guard
                    if binding := write_guard.get():
                        binding.check()
                    response = client.post(endpoint, content=body, headers=headers)
                    http_status = response.status_code
                    response.raise_for_status()
                    result = _parse_result(response.json())
            result.tool_calls = [call.model_copy(update={"name": reverse_names.get(call.name, call.name)}) for call in result.tool_calls]
            # A provider can bill a response even when tool protocol checks fail.
            if stream:
                result.usage = usage
            else:
                usage = result.usage
            validate_tool_response(result)
            if stream and result.tool_calls:
                for call in result.tool_calls:
                    try:
                        valid = isinstance(json.loads(call.arguments_json), dict)
                    except ValueError:
                        valid = False
                    if not (valid and call.id.strip() and call.name.strip() and result.finish_reason == "tool_calls"):
                        raise LLMError("LLM_TOOL_PROTOCOL", "http_error", "模型工具调用不完整，未执行。")
            if stream:
                preview.finish()
            if result.reasoning_content is not None:
                self._reasoning_origin = (address, actual_model)
                result.reasoning_content = _Replay(redact_reasoning(result.reasoning_content), replay_scope,
                                                   origin, tuple(c.id for c in result.tool_calls))
            status, error = "ok", None
            return result
        except RequestCancelled:
            status, error, error_stage = 'transport_error', 'REQUEST_INTERRUPTED', 'transport'
            raise
        except (TimeoutError, httpx.TimeoutException):
            status, error, error_stage = 'transport_error', 'LLM_TRANSPORT', 'transport'
            failure = LLMError(error, status, '模型请求超时，请重试')
        except LLMError as exc:
            status, error = exc.status, exc.code
            error_stage = ("protocol" if exc.code in {"LLM_PROTOCOL", "LLM_TOOL_PROTOCOL", "LLM_OUTPUT_TRUNCATED"}
                           else "response" if http_status is not None else "configuration")
            raise
        except httpx.TransportError:
            status, error = "transport_error", "LLM_TRANSPORT"
            error_stage = "transport"
            failure = LLMError(error, status)
        except httpx.HTTPStatusError as exc:
            status, error, error_stage = "http_error", "LLM_HTTP", "http"
            try:
                err_body = exc.response.json().get("error") if exc.response is not None else None
                if isinstance(err_body, dict):
                    raw_msg = str(err_body.get("message") or "").lower()
                    hint = (
                        "missing_reasoning_content" if "reasoning_content" in raw_msg else
                        "tool_call_mismatch" if "tool_call" in raw_msg else
                        "invalid_role_sequence" if "role" in raw_msg else
                        "invalid_request" if http_status == 400 else ""
                    )
                    import structlog
                    structlog.get_logger().warning(
                        "llm_http_rejected",
                        http_status=http_status,
                        hint=hint,
                    )
            except Exception:
                pass
            explanation = ("模型服务鉴权失败，请检查密钥" if http_status in {401, 403} else
                           "模型服务限流，请稍后重试" if http_status == 429 else
                           "模型服务暂时不可用" if http_status is not None and http_status >= 500 else
                           "模型服务拒绝请求，请检查模型与工具调用配置")
            failure = LLMError(error, status, f"{explanation}（HTTP {http_status}）")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError,
                RecursionError, OverflowError):
            # Never persist provider bodies, exception text, messages or headers.
            status, error = "http_error", "LLM_PROTOCOL" if stream else "LLM_HTTP"
            error_stage = "response"
            failure = LLMError(error, status, "模型响应格式不符合工具调用接口，请检查服务兼容性")
        finally:
            _model_request.reset(request_context)
            elapsed = (perf_counter_ns() - started) // 1_000_000
            from backend.database import guarded_by
            with guarded_by(None), connect_database(self.database) as db:
                db.execute("INSERT INTO llm_call "
                           "(id,session_id,model,prompt_sha256,tool_names,prompt_tokens,completion_tokens,"
                           "total_tokens,latency_ms,status,error,created_at,http_status,error_stage) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (audit_id, self.session_id, audit_model, digest,
                            _json(names) if names else None,
                            usage.prompt_tokens if usage else None,
                            usage.completion_tokens if usage else None,
                            usage.total_tokens if usage else None,
                            elapsed, status, error, datetime.now(timezone.utc).isoformat(), http_status, error_stage))
        # Raise outside the handler. Even "from None" retains the provider
        # exception (and potentially its body or headers) in __context__.
        raise failure
