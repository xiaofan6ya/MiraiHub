"""Project Xingchi replies onto the text-only API exposed to local clients."""
from __future__ import annotations

import http.client
import json
import logging
import math
import re
import urllib.error
from collections import Counter
from dataclasses import dataclass
from threading import Lock

from admin.platform.xingchi import privacy_module as privacy
from admin.platform.xingchi.response_stream import RESPONSE_TERMINALS, SSEDecoder, terminal_status


_MAX_JSON_BYTES = 12 * 1024 * 1024
_MAX_TOOL_BYTES = 384 * 1024
logger = logging.getLogger(__name__)

_MAX_HELD_PREFIX = 32 * 1024
_MAX_OUTPUT_ITEMS = 4096
_KEEP_ALIVE = b": keep-alive\n\n"
ACTION_BLOCKED = "xingchi_upstream_action_blocked"
_SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._:/-]{0,159}\Z")
_ToolCapability = tuple[str, str, str]


class _ToolTargets(dict[_ToolCapability, tuple[str, str, frozenset[str] | None]]):
    """Client capabilities and the response policy fixed at admission."""

    def __init__(self, *, native=False):
        super().__init__()
        self.native = native


_LIFECYCLE = RESPONSE_TERMINALS | {"response.created", "response.queued", "response.in_progress"}
_TERMINALS = RESPONSE_TERMINALS | {"error"}
_TEXT_EVENTS = frozenset({
    "response.output_text.delta", "response.output_text.done", "response.refusal.delta", "response.refusal.done",
})
_CONTENT_EVENTS = frozenset({"response.content_part.added", "response.content_part.done"})
_ITEM_EVENTS = frozenset({"response.output_item.added", "response.output_item.done"})
_WEB_PROGRESS = frozenset({"response.web_search_call.in_progress", "response.web_search_call.searching",
                           "response.web_search_call.completed"})


def reasoning_only_event(event: dict) -> bool:
    """Only known non-executable frames can precede a recoverable reasoning stall."""
    kind = event.get("type")
    if kind in _ITEM_EVENTS:
        item = event.get("item")
        return isinstance(item, dict) and item.get("type") == "reasoning"
    if kind in ("response.created", "response.in_progress", "response.queued"):
        response = event.get("response")
        return isinstance(response, dict) and not response.get("output")
    return kind in {"ping", "response.metadata", "codex.rate_limits", "codex.response.metadata",
                    "response.reasoning_text.delta", "response.reasoning_text.done",
                    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
                    "response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}


_WEB = ("web_search_call", "web_search_call", "")
_LOOKUP = ("tool_search_call", "tool_search_call", "")
_TOOL_KINDS = {
    "function": "function_call", "custom": "custom_tool_call",
    "local_shell": "local_shell_call", "shell": "shell_call",
    "tool_search": "tool_search_call", "web_search": "web_search_call",
}
_TOOL_FIELDS = {
    "function_call": "arguments", "custom_tool_call": "input",
    "local_shell_call": "action", "shell_call": "action",
    "tool_search_call": "arguments",
}
_USAGE_FIELDS = frozenset({
    "input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens",
    "cached_tokens", "cache_read_input_tokens", "prompt_cache_hit_tokens", "reasoning_tokens", "audio_tokens",
})
_USAGE_DETAILS = ("input_tokens_details", "output_tokens_details", "prompt_tokens_details", "completion_tokens_details")


class _UnsafeResponse(ValueError):
    pass


class _UnsupportedEvent(_UnsafeResponse):
    def __init__(self, kind: str):
        super().__init__("unsupported_event")
        # Never log the upstream event name or its contents.
        self.category = ("codex_event" if kind.startswith("codex.") else
                         "response_event" if kind.startswith("response.") else "unknown_event")


class _ToolDenied(_UnsafeResponse):
    reasons = frozenset({
        "sensitive_tool", "uninspectable_tool", "credential", "sensitive_identifier",
        "opaque_payload", "private_chat", "inspection_limit", "duplicate_json_keys",
    })

    def __init__(self, cause: privacy.PrivacyBlocked):
        reason = str(cause)
        super().__init__(reason if reason in self.reasons else "restricted_tool")
        self.rule = cause.rule


class _OpaqueAgentTask(_UnsafeResponse):
    pass


@dataclass
class _ToolCall:
    kind: str
    name: str | None
    namespace: str | None
    item_id: str | None = None
    output_index: int | None = None
    done_payload: str | dict | None = None


def _is_tool(obj) -> bool:
    return (isinstance(obj, dict) and isinstance(obj.get("type"), str)
            and obj["type"] in _TOOL_FIELDS)


# Free-form provider metadata can look like an identifier. Fixed protocol
# fields must carry known values before reaching either Chat or Responses.
_PROTOCOL_VALUES = {
    "object": frozenset({"response"}),
    "service_tier": frozenset({"auto", "default", "flex", "priority", "scale"}),
    "status": frozenset({"queued", "in_progress", "completed", "incomplete", "cancelled", "failed"}),
    "reason": frozenset({"max_output_tokens", "content_filter", "max_tokens", "length"}),
}


def _identifiers(obj: dict, keys: tuple[str, ...]) -> dict:
    return {key: obj[key] for key in keys
            if isinstance(obj.get(key), str) and _SAFE_IDENTIFIER.fullmatch(obj[key])
            and (key not in _PROTOCOL_VALUES or obj[key] in _PROTOCOL_VALUES[key])}


def _numbers(obj: dict, keys) -> dict:
    return {key: obj[key] for key in keys if type(obj.get(key)) is int and 0 <= obj[key] <= 10**15}


_LOOP_MARKERS = (
    "loop detected", "looped back", "loop_detected", "upstream loop", "upstream_loop",
    "request looped", "ext-channel", "回环",
)


def is_upstream_loop(*values) -> bool:
    """Classify upstream routing failures before discarding their diagnostic text."""
    text = " ".join(value.lower() for value in values if isinstance(value, str))
    return any(marker in text for marker in _LOOP_MARKERS)


_RATE_CODES = frozenset({
    "ip_rate_limit_exceeded", "site_rate_limit_exceeded", "global_rate_limit_exceeded",
    "ip_rate_limited", "site_rate_limited", "openai_low_cache_paused",
})
_PUBLIC_ERROR_CODES = frozenset({
    "billing_error", "insufficient_balance", "insufficient_quota", "quota_exceeded",
    "invalid_request", "invalid_request_error", "invalid_prompt", "context_length_exceeded",
    "model_not_found", "model_not_available", "content_policy_violation",
    "overloaded", "server_error", "internal_error", "stream_timeout", "timeout",
    "upstream_error", "upstream_loop", "upstream_stream_read_error", "upstream_transport_error",
    "upstream_incomplete_stream", "upstream_protocol_error", "upstream_cancelled",
})


def _rate_code(error: dict) -> str:
    nested = error.get("error")
    nested = nested if isinstance(nested, dict) else {}
    generic = ""
    for raw in (nested.get("code"), error.get("code"), nested.get("type"), error.get("type")):
        if raw == 429:
            generic = "rate_limit_exceeded"
        if isinstance(raw, str):
            code = raw.strip().lower()
            if code in _RATE_CODES:
                return code
            if code in {"429", "rate_limit_error", "rate_limited", "rate_limit_exceeded"}:
                generic = "rate_limit_exceeded"
    return generic


def _retry_seconds(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isfinite(seconds) and seconds >= 0:
        return max(1, min(86400, math.ceil(seconds)))
    return None


def public_error(obj) -> dict:
    """Expose known error categories without echoing arbitrary upstream strings."""
    obj = obj if isinstance(obj, dict) else {}
    rate = _rate_code(obj)
    raw = obj.get("code")
    if isinstance(raw, str):
        raw = raw.strip().lower()
    if rate:
        code = rate
    elif is_upstream_loop(raw, obj.get("message")):
        code = "upstream_loop"
    else:
        code = raw if isinstance(raw, str) and raw in _PUBLIC_ERROR_CODES else "upstream_error"
    result = {"code": code, "type": "api_error", "message": f"星驰上游请求失败（{code}）。"}
    if rate:
        delay = _retry_seconds(obj.get("retry_after", obj.get("retryAfter")))
        if delay is not None:
            result["retry_after"] = delay
    return result


def _part(obj) -> dict:
    if not isinstance(obj, dict):
        raise _UnsafeResponse
    kind = obj.get("type")
    if kind in ("output_text", "text") and isinstance(obj.get("text"), str):
        return {"type": kind, "text": obj["text"], "annotations": []}
    if kind == "refusal" and isinstance(obj.get("refusal"), str):
        return {"type": kind, "refusal": obj["refusal"]}
    raise _UnsafeResponse


def _item(obj, tools: _ToolTargets, *, privacy_mode: privacy.PrivacyMode,
          allow_in_progress: bool = False) -> dict:
    if not isinstance(obj, dict):
        raise _UnsafeResponse
    kind = obj.get("type")
    safe = {"type": kind, **_identifiers(obj, ("id", "status"))}
    if kind == "tool_search_call":
        return _client_search(obj, tools, privacy_mode=privacy_mode, allow_in_progress=allow_in_progress)
    if kind == "web_search_call":
        # Hosted work is already complete upstream. Keep a non-executable slot
        # for output_index alignment, never the query, URL or source list.
        if _WEB not in tools:
            raise _UnsafeResponse("undeclared_tool")
        if ("id" not in safe or not obj.keys() <= {"type", "id", "status", "action"}
                or not (allow_in_progress and obj.get("status") == "in_progress" and "action" not in obj
                        or privacy.completed_web_search(obj))):
            raise _UnsafeResponse("web_search_shape")
        return {**safe, "type": "reasoning", "summary": []}
    if _is_tool(obj):
        return _tool(obj, safe, tools, privacy_mode=privacy_mode, allow_in_progress=allow_in_progress)
    if kind == "reasoning":
        # Keep an empty slot for native output_index associations.
        return {**safe, "summary": []}
    if kind == "message" and obj.get("role") == "assistant" and isinstance(obj.get("content"), list):
        public = {**safe, "role": "assistant", "content": [_part(part) for part in obj["content"]]}
        if obj.get("phase") in ("commentary", "final_answer"):
            public["phase"] = obj["phase"]
        return public
    raise _UnsafeResponse


def _client_search(obj: dict, tools: _ToolTargets, *, privacy_mode: privacy.PrivacyMode,
                   allow_in_progress: bool) -> dict:
    if _LOOKUP not in tools:
        raise _UnsafeResponse("undeclared_tool")
    identities = _identifiers(obj, ("id", "call_id"))
    if (len(identities) != 2 or obj.get("execution") != "client"
            or obj.keys() != {"type", "id", "call_id", "status", "execution", "arguments"}):
        raise _UnsafeResponse("tool_search_shape")
    args = obj["arguments"]
    if allow_in_progress and obj["status"] == "in_progress":
        if args != {}:
            raise _UnsafeResponse("tool_search_shape")
    elif obj["status"] == "completed" and privacy.valid_tool_search_arguments(args):
        if len(args["query"].encode("utf-8")) > _MAX_TOOL_BYTES:
            raise _UnsafeResponse("tool_search_shape")
        try:
            if not getattr(tools, "native", False):
                privacy.inspect_tool(obj, mode=privacy_mode)
        except privacy.PrivacyBlocked as exc:
            raise _ToolDenied(exc) from None
    else:
        raise _UnsafeResponse("tool_search_shape")
    return dict(obj)


def _tool(obj: dict, safe: dict, tools: _ToolTargets, *, privacy_mode: privacy.PrivacyMode,
          allow_in_progress: bool) -> dict:
    kind = obj["type"]
    field = _TOOL_FIELDS[kind]
    name = kind if field == "action" else obj.get("name")
    namespace = obj.get("namespace")
    if namespace is None:
        namespace = ""
    if not isinstance(name, str) or not isinstance(namespace, str):
        raise _UnsafeResponse
    target = tools.get((kind, name, namespace))
    if target is None:
        raise _UnsafeResponse("undeclared_tool")
    name, namespace, agent_fields = target
    statuses = ("in_progress", "completed") if allow_in_progress else ("completed",)
    if ("status" in obj and obj["status"] not in statuses
            or obj.get("caller") not in (None, {"type": "direct"})
            or obj.get("async") is not None and obj["async"] is not False):
        raise _UnsafeResponse
    public = {**safe, **_identifiers(obj, ("call_id",))}
    if "call_id" not in public or ("id" in obj and "id" not in public):
        raise _UnsafeResponse
    payload = obj.get(field)
    if field == "action":
        if (not isinstance(payload, dict)
                or not payload.keys() <= {"type", "command", "timeout_ms", "working_directory", "env", "user"}
                or payload.get("user") not in (None, "") or payload.get("env") not in (None, {})):
            raise _UnsafeResponse
    else:
        if not isinstance(payload, str) or len(payload.encode("utf-8")) > _MAX_TOOL_BYTES:
            raise _UnsafeResponse
        public["name"] = name
        if namespace:
            public["namespace"] = namespace
    public[field] = payload
    collaboration = kind == "function_call" and privacy.is_codex_collaboration_tool(namespace, name)
    if collaboration and (obj.get("encrypted_function_args") not in (None, [])
                          or obj.get("encrypted_content") not in (None, "")):
        raise _OpaqueAgentTask
    if not allow_in_progress:
        try:
            if getattr(tools, "native", False):
                # The Magpie writer already restored values. Keep validation
                # of the protocol, declarations and complete call, without a
                # second content policy on executable arguments.
                if kind == "function_call":
                    arguments = privacy.load_json(payload)
                    if not isinstance(arguments, dict):
                        raise _UnsafeResponse("invalid_tool_arguments")
                    if agent_fields is not None:
                        privacy.validate_agent_shape(name, arguments, agent_fields)
            else:
                arguments = privacy.inspect_tool(public, mode=privacy_mode)
                if agent_fields is not None:
                    privacy.inspect_agent_arguments(name, arguments, agent_fields, mode=privacy_mode)
        except privacy.PrivacyBlocked as exc:
            raise _ToolDenied(exc) from None
        if collaboration:
            # Only gateway-generated ordinary functions have a plaintext contract.
            # Native provider calls must still mark plaintext explicitly.
            message = arguments.get("message")
            if (agent_fields is None and obj.get("encrypted_function_args") != [] or not isinstance(message, str)
                    or not message.strip() or privacy.opaque_agent_task(message)):
                raise _OpaqueAgentTask
            public["encrypted_function_args"] = []
    return public


def _tool_capability(entry, *, selection: bool = False, namespace: str = "") -> _ToolCapability | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("type"), str):
        return None
    tool_type = entry["type"]
    if tool_type == "tool_search" and not selection and entry.get("execution") != "client":
        return None
    kind = _TOOL_KINDS.get(tool_type)
    named = tool_type in ("function", "custom")
    if selection and entry.keys() != ({"type", "name"} if named else {"type"}):
        return None
    name = entry.get("name") if named else kind
    if kind and isinstance(name, str) and _SAFE_IDENTIFIER.fullmatch(name):
        return kind, name, namespace
    return None


def _tool_capabilities(entries, *, selection: bool = False) -> set[_ToolCapability]:
    if not isinstance(entries, list):
        return set()
    capabilities = set()
    for entry in entries:
        capability = _tool_capability(entry, selection=selection)
        if capability is not None:
            capabilities.add(capability)
        elif not selection and isinstance(entry, dict) and entry.get("type") == "namespace":
            name, children = entry.get("name"), entry.get("tools")
            if isinstance(name, str) and _SAFE_IDENTIFIER.fullmatch(name) and isinstance(children, list):
                capabilities.update(capability for tool in children
                                    if (capability := _tool_capability(tool, namespace=name)) is not None
                                    and capability[0] in ("function_call", "custom_tool_call"))
    return capabilities


def _declared_tools(body: dict) -> set[_ToolCapability]:
    declared = _tool_capabilities(body.get("tools"))
    history = body.get("input")
    if isinstance(history, list):
        for item in history:
            if isinstance(item, dict) and item.get("type") == "additional_tools" and item.get("role") == "developer":
                declared.update(_tool_capabilities(item.get("tools")))
    return declared


def _permitted_tools(declared: set[_ToolCapability], choice) -> set[_ToolCapability]:
    if choice in (None, "auto", "required"):
        return declared
    if not isinstance(choice, dict):
        return set()
    if choice.get("type") == "allowed_tools":
        if "allowed_tools" in choice:
            if choice.keys() != {"type", "allowed_tools"}:
                return set()
            choice = choice["allowed_tools"]
        if (not isinstance(choice, dict) or not choice.keys() <= {"type", "mode", "tools"}
                or choice.get("type") not in (None, "allowed_tools")
                or choice.get("mode") not in ("auto", "required")):
            return set()
        return declared & _tool_capabilities(choice.get("tools"), selection=True)
    selected = _tool_capability(choice, selection=True)
    return declared & {selected} if selected is not None else set()


def _tool_targets(body: dict, *, native=False) -> _ToolTargets:
    declared = _declared_tools(body)
    count = Counter((kind, name) for kind, name, _ in declared)
    routes = privacy.collaboration_routes(body)
    targets = _ToolTargets(native=native)
    for kind, name, namespace in _permitted_tools(declared, body.get("tool_choice")):
        if kind == "function_call" and namespace == "collaboration" and name in routes:
            targets[kind, "miraihub_" + name, ""] = (name, namespace, routes[name])
            continue
        if namespace:
            targets[kind, name, namespace] = (name, namespace, None)
        # Xingchi can omit the namespace on its wire response. Restore it only
        # when the name identifies exactly one declaration in the whole request.
        if count[kind, name] == 1:
            targets[kind, name, ""] = (name, namespace, None)
    return targets


def _response(obj, tools: _ToolTargets, *, response_id: str | None, final_status: str | None,
              privacy_mode: privacy.PrivacyMode) -> dict:
    if not isinstance(obj, dict):
        raise _UnsafeResponse
    safe = {
        **_identifiers(obj, ("id", "object", "model", "status", "service_tier")),
        **_numbers(obj, ("created_at", "completed_at", "max_output_tokens")),
    }
    if response_id is not None:
        safe["id"] = response_id
    if isinstance(obj.get("output_text"), str):
        safe["output_text"] = obj["output_text"]
    if "output" in obj:
        if not isinstance(obj["output"], list):
            raise _UnsafeResponse
        output = []
        for item in obj["output"]:
            if _is_tool(item):
                if final_status is None:
                    continue
                if final_status != "completed":
                    raise _UnsafeResponse
            output.append(_item(item, tools, privacy_mode=privacy_mode))
        safe["output"] = output
    usage = obj.get("usage")
    if isinstance(usage, dict):
        safe["usage"] = _numbers(usage, _USAGE_FIELDS)
        for field in _USAGE_DETAILS:
            if isinstance(usage.get(field), dict):
                safe["usage"][field] = _numbers(usage[field], _USAGE_FIELDS)
    elif usage is None and "usage" in obj:
        safe["usage"] = None
    if isinstance(obj.get("incomplete_details"), dict):
        safe["incomplete_details"] = _identifiers(obj["incomplete_details"], ("reason",))
    elif obj.get("incomplete_details") is None and "incomplete_details" in obj:
        safe["incomplete_details"] = None
    if "error" in obj:
        safe["error"] = public_error(obj["error"]) if obj["error"] else None
    return safe


def _event(obj: dict, tools: _ToolTargets, *, response_id: str | None,
           privacy_mode: privacy.PrivacyMode) -> dict | None:
    kind = obj.get("type")
    if not isinstance(kind, str):
        raise _UnsafeResponse
    if kind.startswith("response.reasoning") or kind in {
        "ping", "response.output_text.annotation.added", "response.metadata",
        "codex.rate_limits", "codex.response.metadata",
    }:
        # Xingchi sends a metadata-only frame on its native stream. Discard all its contents.
        return None
    if kind in _WEB_PROGRESS and _WEB in tools:
        return None
    safe = {"type": kind, **_identifiers(obj, ("item_id",)),
            **_numbers(obj, ("sequence_number", "output_index", "content_index"))}
    if kind in _LIFECYCLE:
        return {**safe, "response": _response(obj.get("response"), tools, response_id=response_id,
                                             final_status=terminal_status(obj), privacy_mode=privacy_mode)}
    if kind in _ITEM_EVENTS:
        return {**safe, "item": _item(obj.get("item"), tools, privacy_mode=privacy_mode,
                                     allow_in_progress=kind.endswith(".added"))}
    if kind in _CONTENT_EVENTS:
        return {**safe, "part": _part(obj.get("part"))}
    if kind in {"response.function_call_arguments.delta", "response.function_call_arguments.done",
                "response.custom_tool_call_input.delta", "response.custom_tool_call_input.done"}:
        # The sanitized complete output item supplies executable data once validated.
        return None
    if kind in _TEXT_EVENTS:
        field = "delta" if kind.endswith(".delta") else "refusal" if ".refusal." in kind else "text"
        value = obj.get(field)
        if isinstance(value, str):
            return {**safe, field: value}
    if kind == "error":
        return {**safe, "error": public_error(obj.get("error", obj))}
    raise _UnsupportedEvent(kind)


def public_models(rows: list) -> list[dict]:
    """Advertise model IDs and numeric limits without upstream prompt metadata."""
    accepted = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = _identifiers(row, ("id",)).get("id")
        if not model:
            continue
        model_row = {
            "id": model, "object": "model", "owned_by": "xingchi", "name": model, "display_name": model,
            "inputModalities": ["text"], "supportsImages": False, "supportsToolCall": True,
            **_numbers(row, ("created", "contextWindow", "maxInputTokens", "maxContextWindow", "maxTokens", "maxOutputTokens")),
        }
        if row.get("supportsReasoning") is True:
            model_row["supportsReasoning"] = True
        if row.get("onlyReasoning") is True:
            model_row["onlyReasoning"] = True
        reasoning = row.get("reasoning")
        if isinstance(reasoning, dict):
            levels = ("low", "medium", "high", "xhigh", "max")
            provided = reasoning.get("supportedEfforts")
            if isinstance(provided, list):
                allowed = [level for level in levels if level in provided]
                if allowed:
                    model_row["reasoning"] = {
                        "supportedEfforts": allowed, "defaultEffort": allowed[-1], "canDisableThinking": False,
                    }
        accepted.append(model_row)
    return accepted


def _sse(event: dict) -> bytes:
    # Never pass through upstream event names, comments, id/retry or raw partials.
    # The event name is generated from the same vetted type as the JSON body.
    return ("event: " + event["type"] + "\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode()


def _tool_events(item: dict, index: int):
    slot = {"output_index": index}
    field = _TOOL_FIELDS[item["type"]]
    pending = {**item, "status": "in_progress"}
    if item["type"] == "tool_search_call":
        # The client protocol uses a JSON object, never function argument deltas.
        yield {**slot, "type": "response.output_item.added", "item": {**pending, "arguments": {}}}
        yield {**slot, "type": "response.output_item.done", "item": item}
        return
    if field != "action":
        pending[field] = ""
    yield {**slot, "type": "response.output_item.added", "item": pending}
    if field != "action" and "id" in item:
        event_base = "response.function_call_arguments" if field == "arguments" else "response.custom_tool_call_input"
        identity = {**slot, "item_id": item["id"]}
        yield {**identity, "type": event_base + ".delta", "delta": item[field]}
        yield {**identity, "type": event_base + ".done", field: item[field]}
    yield {**slot, "type": "response.output_item.done", "item": item}


class TextResponse:
    """Expose only fully inspected events through the gateway's existing read/close API."""

    def __init__(self, source, request_body: dict, *, response_id: str | None = None,
                 privacy_mode: privacy.PrivacyMode = "strict", responses_stream: bool = False,
                 retry_denied_tool=None, native_writer=None):
        self.source = source
        self.native_writer = native_writer
        self.reasoning_only = True
        self.responses_stream = responses_stream
        self.tools = _tool_targets(request_body, native=native_writer is not None)
        history = request_body.get("input")
        self.complete_messages = responses_stream and (bool(self.tools) or (
            isinstance(history, list) and any(isinstance(i, dict) and i.get("type") == "agent_message"
                                              for i in history)))
        auto_tools = request_body.get("tool_choice") in (None, "auto")
        # A native writer belongs to exactly one masked request and response.
        # A replacement transport cannot reuse its partial restoration state.
        can_retry = responses_stream and self.tools and auto_tools and native_writer is None
        self.retry_denied_tool = retry_denied_tool if can_retry else None
        self.retried_tool_denial = False
        self.inspected_progress = False
        self.held_prefix = bytearray()
        self.progress_ready = False
        self.commentary_slots: set[int] = set()
        self.finished_messages: set[str | int | None] = set()
        self.source_lock = Lock()
        self.closed = False
        self.action_blocked = False
        self.response_id = response_id
        self.privacy_mode = privacy_mode
        self.decoder = SSEDecoder(loads=privacy.load_json)
        self.pending = bytearray()
        self.unframed = bytearray()
        self.is_sse: bool | None = None
        self.finished = False
        self.calls: dict[str, _ToolCall] = {}
        self.aliases: dict[tuple[str, str | int], str | None] = {}
        self.tool_bytes = 0
        self.tool_limit = 1 if request_body.get("parallel_tool_calls") is False else _MAX_OUTPUT_ITEMS

    @property
    def fp(self):
        # The owner uses this socket to interrupt a streaming read on disconnect.
        return getattr(self.source, "fp", None)

    def close(self):
        with self.source_lock:
            if self.closed:
                return
            self.closed = True
            source = self.source
        try:
            if source is not None:
                source.close()
        finally:
            if self.native_writer is not None:
                self.native_writer.close()

    def _publish_prefix(self) -> None:
        self.retry_denied_tool = None
        self.pending.extend(self.held_prefix)
        self.held_prefix.clear()
        self.commentary_slots.clear()
        self.progress_ready = False

    def _can_hold(self, event: dict) -> bool:
        kind = event["type"]
        if kind in _LIFECYCLE - _TERMINALS:
            response = event["response"]
            return not response.get("output") and not response.get("output_text")
        index = event.get("output_index")
        if kind in _ITEM_EVENTS:
            item = event["item"]
            if item["type"] == "message" and item.get("phase") == "commentary":
                if index is not None:
                    self.commentary_slots.add(index)
                return True
            return item["type"] == "reasoning"
        return kind in _TEXT_EVENTS | _CONTENT_EVENTS and index in self.commentary_slots

    def _publish(self, event: dict) -> None:
        # Keep empty lifecycle events retryable. Inspected progress can leave
        # at the end of this read, after checking the rest of the same batch.
        data = _sse(event)
        if (self.retry_denied_tool is not None and len(self.held_prefix) + len(data) <= _MAX_HELD_PREFIX
                and self._can_hold(event)):
            self.held_prefix.extend(data)
            if event["type"] == "response.output_text.delta":
                delta = event.get("delta")
                if isinstance(delta, str) and delta.replace("\u200b", "").strip():
                    self.progress_ready = True
            return
        self._publish_prefix()
        self.pending.extend(data)

    def _recover_tool_denial(self, reason: str, rule: str | None) -> bool:
        retry = self.retry_denied_tool
        self.retry_denied_tool = None
        narrowed = self.retried_tool_denial
        with self.source_lock:
            if retry is None or self.closed or (narrowed and reason != "sensitive_tool"):
                return False
            # Own the old connection exclusively until the replacement is ready.
            # A concurrent close() still marks the replacement as abandoned.
            source, self.source = self.source, None
        try:
            source.close()
            replacement = retry(rule, narrowed=narrowed)
        except (http.client.HTTPException, OSError, urllib.error.URLError):
            return False
        if replacement is None:
            return False
        with self.source_lock:
            abandoned = self.closed
            if not abandoned:
                self.source = replacement
        if abandoned:
            replacement.close()
            return False
        self.decoder = SSEDecoder(loads=privacy.load_json)
        self.held_prefix.clear()
        self.commentary_slots.clear()
        self.progress_ready = False
        self.finished_messages.clear()
        self.unframed.clear()
        self.calls.clear()
        self.aliases.clear()
        self.tool_bytes = 0
        self.is_sse = None
        self.retried_tool_denial = True
        self.inspected_progress = False
        if narrowed:
            self.tool_limit = 1
        elif reason == "sensitive_tool":
            self.retry_denied_tool = retry
        return True

    def _fail(self, code: str, message: str) -> None:
        self._publish_prefix()
        self.action_blocked = code == ACTION_BLOCKED
        error = {"code": code, "message": message, "type": "api_error"}
        if self.responses_stream and self.action_blocked:
            # Codex treats custom SSE error codes as retryable stream failures.
            error.update(code="invalid_prompt", type="invalid_request_error")
            response = {"status": "failed", "error": error}
            if self.response_id is not None:
                response["id"] = self.response_id
            event = {"type": "response.failed", "response": response}
        else:
            event = {"type": "error", "error": error}
        self.pending.extend(_sse(event))
        self.finished = True

    def _reject(self, exc: ValueError | RecursionError) -> None:
        rule = None
        if isinstance(exc, _ToolDenied):
            reason = str(exc)
            rule = exc.rule
            detail = f"{reason} / {rule}" if rule else reason
            message = f"星驰工具动作已被 MiraiHub 拦截（{detail}）。"
        elif isinstance(exc, _OpaqueAgentTask):
            reason = "opaque_agent_task"
            message = "星驰返回了无法检查的子代理任务，MiraiHub 已拦截。可让当前代理直接继续。"
        else:
            if isinstance(exc, _UnsupportedEvent):
                rule = exc.category
            reason = str(exc) if str(exc) in {
                "undeclared_tool", "unsupported_event", "web_search_shape", "tool_search_shape",
            } else "response_shape"
            message = f"星驰回包无法安全转发，MiraiHub 已拦截（{reason}）。"
        recovered = self._recover_tool_denial(reason, rule)
        logger.warning("Xingchi response rejected: reason=%s rule=%s retry_started=%s",
                       reason, rule or "-", recovered)
        if recovered:
            self.pending.extend(_KEEP_ALIVE)
        else:
            self._fail(ACTION_BLOCKED, message)

    def _reserve_aliases(self, item_id: str | None, index: int | None, call_id: str | None = None) -> None:
        for field, value in (("item_id", item_id), ("output_index", index)):
            if value is None:
                continue
            alias = (field, value)
            if alias in self.aliases:
                if self.aliases[alias] != call_id:
                    raise _UnsafeResponse
            elif len(self.aliases) >= 2 * _MAX_OUTPUT_ITEMS:
                raise _UnsafeResponse
            self.aliases[alias] = call_id

    def _remember_tool(self, item: dict, event: dict) -> _ToolCall:
        call_id = item["call_id"]
        if event.get("call_id", call_id) != call_id:
            raise _UnsafeResponse
        item_id = event.get("item_id", item.get("id"))
        if "item_id" in event and (
            not isinstance(item_id, str) or not _SAFE_IDENTIFIER.fullmatch(item_id)
            or item.get("id", item_id) != item_id
        ):
            raise _UnsafeResponse
        index = event.get("output_index")
        if "output_index" in event and (type(index) is not int or not 0 <= index <= 10**15):
            raise _UnsafeResponse

        call = self.calls.get(call_id)
        if call is None:
            if len(self.calls) >= self.tool_limit:
                raise _UnsafeResponse
            call = self.calls[call_id] = _ToolCall(item["type"], item.get("name"), item.get("namespace"))
        if (call.kind != item["type"] or call.name != item.get("name") or call.namespace != item.get("namespace")
                or item_id is not None and call.item_id not in (None, item_id)
                or index is not None and call.output_index not in (None, index)):
            raise _UnsafeResponse
        self._reserve_aliases(item_id, index, call_id)
        if item_id is not None:
            call.item_id = item_id
        if index is not None:
            call.output_index = index
        return call

    def _finish(self, event: dict) -> None:
        # Verify the entire snapshot before any action frames become visible.
        output = event["response"].get("output", [])
        published = set()
        actions = []
        for index, item in enumerate(output):
            if not _is_tool(item):
                self._reserve_aliases(item.get("id"), index)
                # A terminal-only message otherwise disappears from the client
                # transcript, including a worker's final answer. Never repeat
                # text deltas or a completion already delivered on this stream.
                if (self.complete_messages and item["type"] == "message" and item.get("status") == "completed"
                        and item["content"] and None not in self.finished_messages
                        and index not in self.finished_messages and item.get("id") not in self.finished_messages):
                    actions.append({"type": "response.output_item.done", "output_index": index, "item": item})
                continue
            call = self._remember_tool(item, {"output_index": index})
            if call.item_id is not None:
                item["id"] = call.item_id
            if call.done_payload is not None and call.done_payload != item[_TOOL_FIELDS[item["type"]]]:
                raise _UnsafeResponse
            # Some streams (and JSON fallbacks) only supply the completed
            # snapshot. Responses clients dispatch from output_item.done.
            # Stage those frames here, once, after full item inspection and
            # before committing the validated batch below.
            if call.done_payload is not None or self.responses_stream and item.get("status") == "completed":
                actions.extend(_tool_events(item, index))
            published.add(item["call_id"])
        if published != self.calls.keys():
            raise _UnsafeResponse
        self._publish_prefix()
        self.pending.extend(b"".join(_sse(frame) for frame in (*actions, event)))

    def _accept(self, obj: dict) -> None:
        event = _event(obj, self.tools, response_id=self.response_id, privacy_mode=self.privacy_mode)
        # Some hosted progress and tool frames are never emitted to the
        # client. A later reasoning stall cannot authorize repeating them.
        if self.reasoning_only and not reasoning_only_event(obj):
            self.reasoning_only = False
        if event is None:
            # The reasoning itself stays private. A non-empty, recognized delta
            # is evidence of ongoing generation, unlike pings or quota metadata.
            if obj["type"] in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                delta = obj.get("delta")
                if isinstance(delta, str) and delta.strip():
                    self.inspected_progress = True
            return
        kind = event["type"]
        item = event.get("item")
        if kind in _TERMINALS and self.native_writer is not None:
            # A complete SSE terminal can end the relay without an EOF read.
            # Never forward trailing bytes after a terminal snapshot.
            try:
                self.native_writer.drain()
            except (privacy.PrivacyBlocked, privacy.PrivacyModuleUnavailable):
                raise _UnsafeResponse("restore_failed") from None
        if _is_tool(item):
            call = self._remember_tool(item, obj)
            if kind == "response.output_item.done":
                payload = item[_TOOL_FIELDS[item["type"]]]
                if call.done_payload is None:
                    size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                    if self.tool_bytes + size > _MAX_JSON_BYTES:
                        raise _UnsafeResponse
                    self.tool_bytes += size
                    call.done_payload = payload
                    self.inspected_progress = True
                elif call.done_payload != payload:
                    raise _UnsafeResponse
            return
        if kind in _ITEM_EVENTS | _TEXT_EVENTS | _CONTENT_EVENTS:
            self._reserve_aliases(event.get("item_id"), event.get("output_index"))
            if isinstance(item, dict):
                self._reserve_aliases(item.get("id"), event.get("output_index"))
                if self.complete_messages and kind == "response.output_item.done" and item["type"] == "message":
                    self.finished_messages.add(event.get("output_index", item.get("id", event.get("item_id"))))
        if kind == "response.completed":
            self._finish(event)
            # Count only validated terminal snapshots; never log queries,
            # URLs, annotations, identifiers or other provider content.
            if _WEB in self.tools and any(item.get("type") == "web_search_call"
                                          for item in obj["response"].get("output", [])):
                logger.info("Xingchi hosted web search completed")
        else:
            self._publish(event)
        if kind in _TERMINALS:
            if self.native_writer is not None:
                self.native_writer.close(completed=kind == "response.completed")
            self.finished = True

    def _consume(self, raw: bytes, *, final: bool) -> None:
        if self.is_sse is None:
            self.unframed.extend(raw)
            stripped = self.unframed.lstrip()
            if not stripped and not final:
                if len(self.unframed) > _MAX_JSON_BYTES:
                    raise _UnsafeResponse
                return
            self.is_sse = not stripped.startswith(b"{")
            raw = bytes(self.unframed)
            self.unframed.clear()
        if self.native_writer is not None:
            # The pinned writer owns partial placeholders, even when a native
            # SSE event itself is split across transport reads. No raw bytes
            # may reach the decoder when restoration fails.
            try:
                raw = self.native_writer.feed(raw, sse=self.is_sse) if raw else b""
                if final:
                    raw += self.native_writer.drain()
            except (privacy.PrivacyBlocked, privacy.PrivacyModuleUnavailable):
                raise _UnsafeResponse("restore_failed") from None
        if self.is_sse:
            for obj in self.decoder.feed(raw, final=final):
                self._accept(obj)
                if self.finished:
                    return
            if final and self.calls:
                raise _UnsafeResponse
            if self.progress_ready:
                # A visible prefix commits the response. Subsequent invalid
                # actions fail closed without replaying the user's request.
                self._publish_prefix()
        else:
            self.unframed.extend(raw)
            if len(self.unframed) > _MAX_JSON_BYTES:
                raise _UnsafeResponse
            if final:
                obj = privacy.load_json(self.unframed.decode("utf-8"))
                if not isinstance(obj, dict):
                    raise _UnsafeResponse
                if obj.get("error") and "status" not in obj:
                    self._accept({"type": "error", "error": obj["error"]})
                else:
                    status = obj.get("status")
                    if status not in ("completed", "incomplete", "failed", "cancelled"):
                        raise _UnsafeResponse
                    self._accept({"type": "response." + status, "response": obj})
        if final:
            self._publish_prefix()
        self.finished = self.finished or final

    def read1(self, size: int) -> bytes:
        try:
            while not self.pending and not self.finished:
                read = getattr(self.source, "read1", None)
                if not callable(read):
                    read = getattr(self.source, "readline", None)
                    raw = read() if callable(read) else self.source.read(size)
                else:
                    raw = read(size)
                self._consume(raw, final=not raw)
                if self.is_sse and raw and not self.pending and not self.finished:
                    self.pending.extend(_KEEP_ALIVE)
        except (http.client.HTTPException, OSError, urllib.error.URLError) as exc:
            # Raw partials must never reach relay's transport error handler.
            partial = getattr(exc, "partial", b"")
            try:
                if isinstance(partial, bytes) and partial and self.is_sse is not False:
                    self._consume(partial, final=False)
            except (ValueError, RecursionError):
                self._fail(ACTION_BLOCKED, "星驰回包触发安全拦截。")
            if not self.finished:
                stalled = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
                self._fail("timeout" if stalled else "upstream_transport_error", "星驰上游返回超时或中断。")
        except (_UnsafeResponse, RecursionError) as exc:
            self._reject(exc)
        except ValueError:
            self._fail("upstream_protocol_error", "星驰回包格式无法安全解析。")
        chunk = bytes(self.pending[:size])
        del self.pending[:size]
        return chunk
