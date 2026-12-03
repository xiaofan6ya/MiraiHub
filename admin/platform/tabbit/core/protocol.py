"""Text projection and explicitly emulated tool calling for Tabbit's web API."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Iterator

from .client import UpstreamError


_ROLES = {"system": "System", "developer": "Developer", "user": "User", "assistant": "Assistant", "tool": "Tool"}
_TOOL_TAG = re.compile(r"</?tool_call\b", re.IGNORECASE)


def _reject_constant(value):
    raise ValueError("Tool arguments must contain finite JSON values")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON keys are not valid tool arguments")
        result[key] = value
    return result


_DECODER = json.JSONDecoder(parse_constant=_reject_constant, object_pairs_hook=_unique_object)


def _json_object(value):
    if isinstance(value, str):
        value = _DECODER.decode(value)
    if not isinstance(value, dict):
        raise ValueError("Tool arguments must be a JSON object")
    # Also reject non-finite numbers in decoded exponents and supplied dictionaries.
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("Tool arguments must be valid JSON") from exc
    return value


def validate_tools(tools=None) -> dict:
    """Validate OpenAI function declarations and return their name index."""
    if tools is None:
        return {}
    if not isinstance(tools, list):
        raise ValueError("Tabbit tools must be an array of function declarations")
    declared = {}
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise ValueError("Tabbit only supports emulated function tools")
        function = tool.get("function")
        if not isinstance(function, dict):
            raise ValueError("Tool function declaration is missing")
        name = function.get("name")
        if not isinstance(name, str) or not name.strip() or name in declared:
            raise ValueError("Tool names must be nonempty and unique")
        if not isinstance(function.get("parameters", {}), dict):
            raise ValueError("Tool parameters must be a JSON schema object")
        try:
            json.dumps(tool, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("Tool declarations must be valid JSON") from exc
        declared[name] = function
    return declared


def validate_tool_choice(tools=None, tool_choice=None) -> str:
    """Return auto/required/none or the explicitly selected function name."""
    declared = validate_tools(tools)
    if tool_choice is None:
        return "auto" if declared else "none"
    if isinstance(tool_choice, str) and tool_choice in ("auto", "none", "required"):
        if tool_choice == "required" and not declared:
            raise ValueError("tool_choice=required requires declared tools")
        return tool_choice if declared else "none"
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        function = tool_choice.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and name in declared:
            return name
    raise ValueError("tool_choice must be auto, required, none or a declared function")


def _text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in ("text", "input_text", "output_text"):
                raise ValueError("Tabbit only supports text; image, audio and file parts are unsupported")
            if not isinstance(part.get("text"), str):
                raise ValueError("Message text parts must contain text")
            parts.append(part["text"])
        return "\n".join(parts)
    raise ValueError("Tabbit message content must be text or text parts")


def messages_to_prompt(messages, *, tools=None, tool_choice=None) -> str:
    declared = validate_tools(tools)
    choice = validate_tool_choice(tools, tool_choice)
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a nonempty array")
    sections = []
    for message in messages:
        if (not isinstance(message, dict) or not isinstance(message.get("role"), str)
                or message["role"] not in _ROLES):
            raise ValueError("Tabbit supports system, developer, user, assistant and tool messages")
        role = message["role"]
        heading = _ROLES[role]
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise ValueError("Tool results must include tool_call_id")
            heading = "Tool Result " + call_id
        if message.get("name"):
            heading += " " + str(message["name"])
        sections.append("[" + heading + "]\n" + _text(message.get("content")))
        calls = message.get("tool_calls", [])
        if not isinstance(calls, list) or (calls and role != "assistant"):
            raise ValueError("Only assistant messages can contain tool_calls arrays")
        for call in calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                raise ValueError("Assistant tool history must contain function calls")
            function = call.get("function")
            if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"]:
                raise ValueError("Assistant tool history is missing its function name")
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise ValueError("Assistant tool history is missing its call ID")
            arguments = _json_object(function.get("arguments"))
            payload = {"name": function["name"], "arguments": arguments}
            sections.append("[Assistant Tool Call " + call_id + "]\n<tool_call>" +
                            json.dumps(payload, ensure_ascii=False, allow_nan=False) + "</tool_call>")
    if declared:
        named_choice = isinstance(tool_choice, dict)
        instructions = {"none": "Do not call any tool; answer using text only.",
                        "auto": "Call a tool only when useful, otherwise answer normally.",
                        "required": "You must output at least one declared tool call; wait for its result."}
        instruction = ("You must call only " + choice + "; wait for its result."
                       if named_choice else instructions[choice])
        sections.append(
            "[Emulated function tools]\n"
            "Tabbit has no native function execution. These calls are emulated through text; "
            "the client executes validated calls and returns tool results. Never invent a result.\n"
            "Declared tools: " + json.dumps(tools, ensure_ascii=False, allow_nan=False) + "\n"
            "Tool choice: " + choice + ".\n"
            "For each call output exactly <tool_call>{\"name\":\"declared_name\",\"arguments\":{}}</tool_call>. "
            "Arguments must be a JSON object matching the declared parameter schema. "
            "Use one complete pair of tags per call, including parallel calls. "
            "Do not put calls inside Markdown code fences.\n" +
            instruction)
    return "\n\n".join(sections)


def messages_to_delta_prompt(messages, *, tools=None, tool_choice=None) -> str:
    """Prompt for an existing Tabbit room: system/tools + only the new turn."""
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a nonempty array")
    keep, last_assistant, assistant_tool_calls = [], -1, []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise ValueError("Tabbit message must be an object")
        if message.get("role") in ("system", "developer"):
            keep.append(message)
        elif message.get("role") == "assistant":
            last_assistant = index
            assistant_tool_calls = message.get("tool_calls") or []
    mapping = []
    for call in assistant_tool_calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise ValueError("Assistant tool history must contain function calls")
        call_id = call.get("id")
        function = call["function"]
        if not isinstance(call_id, str) or not call_id or not isinstance(function.get("name"), str):
            raise ValueError("Assistant tool history is missing its call mapping")
        arguments = _json_object(function.get("arguments"))
        mapping.append({"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function", "function": {
                "name": function["name"],
                "arguments": json.dumps(arguments, ensure_ascii=False, allow_nan=False)}}]})
    tail = [m for m in messages[last_assistant + 1:]
            if isinstance(m, dict) and m.get("role") in ("user", "tool")]
    if not tail:
        tail = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"][-1:]
    if not tail:
        raise ValueError("messages 中缺少新的 user 消息或工具结果")
    return messages_to_prompt(keep + mapping + tail, tools=tools, tool_choice=tool_choice)


def _extract_calls(text, declared):
    calls, prose, position = [], [], 0
    while True:
        match = _TOOL_TAG.search(text, position)
        if match is None:
            prose.append(text[position:])
            break
        start = match.start()
        if not text.startswith("<tool_call>", start):
            raise ValueError("Tool call tags are unmatched or malformed")
        prose.append(text[position:start])
        payload_start = start + len("<tool_call>")
        while payload_start < len(text) and text[payload_start].isspace():
            payload_start += 1
        payload, end = _DECODER.raw_decode(text, payload_start)
        if not isinstance(payload, dict):
            raise ValueError("A tool call must be a JSON object")
        while end < len(text) and text[end].isspace():
            end += 1
        if not text.startswith("</tool_call>", end):
            raise ValueError("Tool call is missing its matching closing tag")
        name = payload.get("name")
        if not isinstance(name, str) or name not in declared:
            raise ValueError("Upstream requested an undeclared tool")
        if not isinstance(payload.get("arguments"), dict):
            raise ValueError("Upstream tool arguments must be a JSON object, not encoded text")
        arguments = _json_object(payload["arguments"])
        calls.append({"id": "call_" + uuid.uuid4().hex, "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments, ensure_ascii=False, allow_nan=False)}})
        position = end + len("</tool_call>")
    return calls, "".join(prose)


def parse_tool_calls(text, tools) -> list:
    """Extract complete validated calls; no declarations means ordinary text."""
    declared = validate_tools(tools)
    if not isinstance(text, str):
        raise ValueError("Tool output must be text")
    return _extract_calls(text, declared)[0] if declared else []


def translate_events(source: Iterable[dict], *, tools=None, tool_choice=None) -> Iterator[dict]:
    declared = validate_tools(tools)
    choice = validate_tool_choice(tools, tool_choice)
    named_choice = isinstance(tool_choice, dict)
    use_tools = bool(declared) and (choice != "none" or named_choice)
    buffered = []
    iterator = iter(source)
    try:
        for item in iterator:
            if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
                raise UpstreamError("invalid_event", "Tabbit 返回无效事件")
            event, data = item.get("event"), item["data"]
            if event == "error" or data.get("error"):
                raise UpstreamError("tabbit_event", "Tabbit 返回业务错误")
            if event == "message_chunk":
                delta = {}
                for key in ("content", "reasoning_content"):
                    value = data.get(key)
                    if value is not None and not isinstance(value, str):
                        raise UpstreamError("invalid_event", "Tabbit 返回非文本消息")
                    if value:
                        delta[key] = value
                if use_tools:
                    buffered.append(delta.pop("content", ""))
                if delta:
                    yield {"event": "message_chunk", "data": delta}
            elif event == "usage":
                yield {"event": "usage", "data": data}
            elif event == "finish":
                if data.get("finish_reason") not in (None, "", "stop"):
                    raise UpstreamError("incomplete_finish", "Tabbit 未正常完成输出")
                if use_tools:
                    try:
                        calls, prose = _extract_calls("".join(buffered), declared)
                        if choice == "required" and not named_choice and not calls:
                            raise ValueError("Required tool call was not produced")
                        if named_choice and (
                                not calls or any(call["function"]["name"] != choice for call in calls)):
                            raise ValueError("Selected tool was not called")
                    except (ValueError, TypeError, RecursionError) as exc:
                        raise UpstreamError("invalid_tool_call", "Tabbit 工具输出未遵守声明的调用格式") from exc
                    if prose:
                        yield {"event": "message_chunk", "data": {"content": prose}}
                    if calls:
                        yield {"event": "tool_calls", "data": {"tool_calls": calls}}
                else:
                    calls = []
                yield {"event": "finish", "data": {"finish_reason": "tool_calls" if calls else "stop"}}
                return
            else:
                raise UpstreamError("invalid_event", "Tabbit 返回未知事件")
        raise UpstreamError("truncated_stream", "Tabbit 事件流未正常结束")
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError("stream_error", "Tabbit 对话事件流中断") from exc
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
