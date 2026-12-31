"""Marvis tools 打包/拆包 (ported from try2223/magpie-marvis-2api v0.5.14).

2026-12-31 upstream rejects >=3 tools with 403 4100406.  Keep one core tool
native and pack the rest into a single `invoke_mcp_tool` function; unpack
tool calls in non-stream and stream responses, and rewrite tool history.
"""
from __future__ import annotations

import codecs
import json

PACKED_TOOL_NAME = "invoke_mcp_tool"
PACK_THRESHOLD = 3
CORE_HINTS = (
    "exec_command", "shell_execute", "shell", "bash", "run_command",
    "execute_command", "terminal", "read", "file_read", "read_file", "view",
    "view_file", "edit", "file_edit", "edit_file", "apply_patch", "write",
    "file_write", "write_file", "grep", "ripgrep", "glob", "search", "find",
    "list_dir",
)


def with_object_type(schema):
    if not isinstance(schema, dict):
        if isinstance(schema, list):
            changed = False
            out = []
            for x in schema:
                y = with_object_type(x)
                out.append(y)
                if y is not x:
                    changed = True
            return out if changed else schema
        return schema
    changed = False
    out = dict(schema)
    if isinstance(out.get("properties"), dict) and not out.get("type"):
        out["type"] = "object"
        changed = True
    for key in ("properties", "patternProperties"):
        mp = out.get(key)
        if isinstance(mp, dict):
            nxt = {}
            c = False
            for name, child in mp.items():
                y = with_object_type(child)
                nxt[name] = y
                if y is not child:
                    c = True
            if c:
                out[key] = nxt
                changed = True
    for key in ("items", "additionalProperties", "not", "if", "then", "else"):
        if isinstance(out.get(key), dict):
            y = with_object_type(out[key])
            if y is not out[key]:
                out[key] = y
                changed = True
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if isinstance(out.get(key), list):
            y = with_object_type(out[key])
            if y is not out[key]:
                out[key] = y
                changed = True
    return out if changed else schema


def normalize_tools(tools):
    if not isinstance(tools, list):
        return tools
    changed = False
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue
        fn = tool.get("function")
        if not isinstance(fn, dict) or not fn.get("parameters"):
            out.append(tool)
            continue
        params = with_object_type(fn["parameters"])
        if params is fn["parameters"]:
            out.append(tool)
        else:
            changed = True
            nt = dict(tool)
            nf = dict(fn)
            nf["parameters"] = params
            nt["function"] = nf
            out.append(nt)
    return out if changed else tools


def _fn_of(tool):
    if not isinstance(tool, dict):
        return None
    fn = tool.get("function")
    if not isinstance(fn, dict):
        fn = tool
    name = fn.get("name")
    if not isinstance(name, str) or not name:
        return None
    return fn


def pick_native_tool(tools):
    if not isinstance(tools, list) or not tools:
        return -1
    names = []
    for t in tools:
        fn = _fn_of(t)
        names.append(str(fn.get("name") or "").lower() if fn else "")
    for hint in CORE_HINTS:
        for i, n in enumerate(names):
            if n == hint:
                return i
    for i, n in enumerate(names):
        if n:
            return i
    return -1


def pack_tools(tools):
    if not isinstance(tools, list) or len(tools) < PACK_THRESHOLD:
        return {"tools": tools, "packed": False, "native_name": "", "packed_names": []}
    native_idx = pick_native_tool(tools)
    if native_idx < 0:
        return {"tools": tools, "packed": False, "native_name": "", "packed_names": []}
    native = tools[native_idx]
    native_fn = _fn_of(native)
    native_name = str(native_fn.get("name") or "") if native_fn else ""
    rest = [t for i, t in enumerate(tools) if i != native_idx]
    sections = []
    names = []
    for t in rest:
        fn = _fn_of(t)
        if not fn:
            continue
        name = str(fn.get("name") or "")
        if not name:
            continue
        names.append(name)
        try:
            schema = json.dumps(fn.get("parameters", fn.get("input_schema", {})),
                                ensure_ascii=False, separators=(",", ":"))
        except Exception:
            schema = "{}"
        desc = str(fn.get("description") or "").strip()
        sections.append("### %s\n%s\nparameters: %s" % (name, desc, schema))
    if not names:
        return {"tools": tools, "packed": False, "native_name": native_name, "packed_names": []}
    description = (
        "统一工具入口。可用的分工具如下——用 tool_name 选工具，arguments 按它下面的 parameters 填写：\n\n"
        + "\n\n".join(sections)
    )
    packed_tool = {
        "type": "function",
        "function": {
            "name": PACKED_TOOL_NAME,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {
                        "type": "string", "enum": names,
                        "description": "要调用的分工具名，必须是上方列表里的一个",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "调用该分工具的参数对象，按对应 parameters 填写",
                        "additionalProperties": True,
                    },
                },
                "required": ["tool_name", "arguments"],
            },
        },
    }
    return {"tools": [native, packed_tool], "packed": True,
            "native_name": native_name, "packed_names": names}


def repack_history(body, packed_names):
    names = set(packed_names or [])
    if not names or not isinstance(body, dict):
        return False
    touched = False
    msgs = body.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            calls = m.get("tool_calls")
            if isinstance(calls, list):
                for tc in calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function")
                    if not isinstance(fn, dict):
                        continue
                    orig = fn.get("name")
                    if not isinstance(orig, str) or orig not in names:
                        continue
                    try:
                        inner = json.loads(str(fn.get("arguments") or "{}"))
                    except Exception:
                        inner = {}
                    if not isinstance(inner, dict):
                        inner = {}
                    fn["name"] = PACKED_TOOL_NAME
                    fn["arguments"] = json.dumps(
                        {"tool_name": orig, "arguments": inner},
                        ensure_ascii=False, separators=(",", ":"))
                    touched = True
            content = m.get("content")
            if isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    orig = b.get("name")
                    if not isinstance(orig, str) or orig not in names:
                        continue
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    b["name"] = PACKED_TOOL_NAME
                    b["input"] = {"tool_name": orig, "arguments": inp}
                    touched = True
    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        n1 = None
        if isinstance(tc.get("function"), dict):
            n1 = tc["function"].get("name")
        if n1 is None:
            n1 = tc.get("name")
        if isinstance(n1, str) and n1 in names:
            if isinstance(tc.get("function"), dict):
                tc["function"]["name"] = PACKED_TOOL_NAME
            if isinstance(tc.get("name"), str):
                tc["name"] = PACKED_TOOL_NAME
            touched = True
    return touched


def pack_request_tools(body):
    """Mutate body in place; returns names of packed (non-native) tools."""
    if not isinstance(body, dict):
        return []
    tools = body.get("tools")
    if not isinstance(tools, list) or len(tools) < PACK_THRESHOLD:
        return []
    packed = pack_tools(tools)
    if not packed.get("packed"):
        return []
    body["tools"] = packed["tools"]
    repack_history(body, packed["packed_names"])
    return list(packed["packed_names"])


def is_packed_call(call):
    if not isinstance(call, dict):
        return False
    fn = call.get("function")
    name = fn.get("name") if isinstance(fn, dict) else call.get("name")
    return name == PACKED_TOOL_NAME


def unpack_tool_call(call):
    if not is_packed_call(call) or not isinstance(call.get("function"), dict):
        return call
    fn = call["function"]
    try:
        parsed = json.loads(str(fn.get("arguments") or ""))
    except Exception:
        return call
    if not isinstance(parsed, dict):
        return call
    tool_name = parsed.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        return call
    inner = parsed.get("arguments") if isinstance(parsed.get("arguments"), dict) else {}
    out = dict(call)
    out["function"] = dict(fn)
    out["function"]["name"] = tool_name
    out["function"]["arguments"] = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
    return out


def unpack_tool_calls_in_json(obj):
    if not isinstance(obj, dict):
        return False
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return False
    touched = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message")
        if not isinstance(msg, dict):
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for i, call in enumerate(calls):
            nxt = unpack_tool_call(call)
            if nxt is not call:
                calls[i] = nxt
                touched = True
    return touched


async def unpack_tool_stream(source):
    """Async generator wrapper: unpack invoke_mcp_tool SSE calls.

    Buffers tool_call deltas until finish_reason / [DONE] / EOF, then emits
    complete unpacked calls. Non-tool frames and text frames pass unchanged.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""
    buffers = {}
    chunk_id = ""

    def sse(payload):
        return "data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n"

    def buf_of(ci):
        m = buffers.get(ci)
        if m is None:
            m = {}
            buffers[ci] = m
        return m

    def flush_choice(ci):
        m = buffers.get(ci)
        if not m:
            return []
        calls = []
        for idx, rec in sorted(m.items()):
            name = rec["name"]
            args = rec["arguments"]
            if name == PACKED_TOOL_NAME:
                unpacked = unpack_tool_call({"id": rec["id"], "type": rec["type"],
                                              "function": {"name": name, "arguments": args}})
                ufn = unpacked.get("function") if isinstance(unpacked, dict) else None
                if isinstance(ufn, dict) and ufn.get("name") != name:
                    name = ufn.get("name")
                    args = ufn.get("arguments")
            calls.append({
                "index": idx,
                "id": rec["id"] or "",
                "type": rec["type"] or "function",
                "function": {"name": name, "arguments": args},
            })
        m.clear()
        if not calls:
            return []
        return [sse({
            "id": chunk_id or "chatcmpl-tool-unpacked",
            "object": "chat.completion.chunk",
            "choices": [{"index": ci, "delta": {"tool_calls": calls},
                         "finish_reason": None}],
        })]

    def flush_all():
        out = []
        for ci in list(buffers.keys()):
            out.extend(flush_choice(ci))
        return out

    def handle_frame(frame):
        nonlocal chunk_id
        lines = [ln.rstrip("\r") for ln in frame.split("\n")]
        data_idx = -1
        for i, ln in enumerate(lines):
            if ln.startswith("data:"):
                data_idx = i
                break
        if data_idx < 0:
            return frame + "\n\n"
        payload = lines[data_idx][5:].strip()
        if payload == "[DONE]":
            return "".join(flush_all()) + frame + "\n\n"
        try:
            obj = json.loads(payload)
        except Exception:
            return frame + "\n\n"
        if isinstance(obj, dict) and obj.get("id"):
            chunk_id = str(obj.get("id"))
        choices = obj.get("choices") if isinstance(obj, dict) else None
        if not isinstance(choices, list):
            return frame + "\n\n"
        out = []
        saw_tools = False
        for c in choices:
            if not isinstance(c, dict):
                continue
            ci = c.get("index") if isinstance(c.get("index"), int) else 0
            d = c.get("delta")
            if isinstance(d, dict) and isinstance(d.get("tool_calls"), list):
                saw_tools = True
                b = buf_of(ci)
                for tc in d["tool_calls"]:
                    if not isinstance(tc, dict):
                        continue
                    ti = tc.get("index") if isinstance(tc.get("index"), int) else 0
                    rec = b.get(ti)
                    if rec is None:
                        rec = {"id": "", "type": "function", "name": "", "arguments": ""}
                        b[ti] = rec
                    if tc.get("id"):
                        rec["id"] = str(tc["id"])
                    if tc.get("type"):
                        rec["type"] = str(tc["type"])
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        if isinstance(fn.get("name"), str) and fn["name"]:
                            rec["name"] = rec["name"] or fn["name"]
                        if isinstance(fn.get("arguments"), str):
                            rec["arguments"] += fn["arguments"]
                d.pop("tool_calls", None)
            if c.get("finish_reason") is not None:
                out.extend(flush_choice(ci))
        if not saw_tools:
            return "".join(out) + frame + "\n\n"
        cleaned = "data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        # preserve other lines? upstream frames have only data line; emit cleaned
        return "".join(out) + cleaned + "\n\n"

    async for chunk in source:
        if isinstance(chunk, str):
            text = chunk
        elif isinstance(chunk, (bytes, bytearray)):
            text = decoder.decode(bytes(chunk), final=False)
        else:
            continue
        pending += text
        while True:
            idx = pending.find("\n\n")
            if idx < 0:
                break
            frame = pending[:idx]
            pending = pending[idx + 2:]
            out = handle_frame(frame)
            if out:
                yield out.encode("utf-8")
    pending += decoder.decode(b"", final=True)
    if pending:
        idx = pending.find("\n\n")
        if idx >= 0:
            out = handle_frame(pending[:idx]) + pending[idx:]
        else:
            out = handle_frame(pending)
        if out:
            yield out.encode("utf-8")
    tail = "".join(flush_all())
    if tail:
        yield tail.encode("utf-8")
