# -*- coding: utf-8 -*-
"""`core/tool_pack` 的打包/还原往返锁定。

上游 4100406 在 tools >= 3 时触发，所以网关把多余工具塞进 `invoke_mcp_tool`。
这套改写在**出站请求**与**入站响应**两侧都动数据，任何一侧错位都会让客户端
收到"未知工具"，而错误只表现为"模型不调工具了"，很难定位。这里锁住四件事：
"""
import asyncio
import json

import pytest

from admin.platform.marvis.core import tool_pack as tp


def _tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "do %s" % name,
            "parameters": {"type": "object", "properties": {}},
        },
    }


def test_under_threshold_is_untouched():
    tools = [_tool("a"), _tool("b")]
    packed = tp.pack_tools(tools)
    assert packed["packed"] is False
    assert packed["tools"] is tools          # 同一个对象，零复制


def test_threshold_packs_into_native_plus_alias():
    tools = [_tool("a"), _tool("b"), _tool("c")]
    packed = tp.pack_tools(tools)
    assert packed["packed"] is True
    assert len(packed["tools"]) == 2
    names = [t["function"]["name"] for t in packed["tools"]]
    assert tp.PACKED_TOOL_NAME in names
    alias = next(t for t in packed["tools"] if t["function"]["name"] == tp.PACKED_TOOL_NAME)
    assert sorted(alias["function"]["parameters"]["properties"]["tool_name"]["enum"]) == sorted(
        packed["packed_names"])
    assert len(packed["packed_names"]) == 2


def test_schemas_are_normalized_to_object_type():
    tools = [{"type": "function", "function": {"name": "x", "parameters": {"properties": {}}}}]
    out = tp.normalize_tools(tools)
    assert out[0]["function"]["parameters"]["type"] == "object"


def test_history_and_tool_choice_are_rewritten_keeping_call_id():
    body = {
        "tools": [_tool("a"), _tool("b"), _tool("c")],
        "messages": [
            {"role": "assistant", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "b", "arguments": json.dumps({"q": 1})}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ],
        "tool_choice": {"type": "function", "function": {"name": "b"}},
    }
    packed = tp.pack_request_tools(body)
    assert packed
    call = body["messages"][0]["tool_calls"][0]
    assert call["id"] == "call_1"                       # 结果仍能对上这条调用
    assert call["function"]["name"] == tp.PACKED_TOOL_NAME
    wrapped = json.loads(call["function"]["arguments"])
    assert wrapped == {"tool_name": "b", "arguments": {"q": 1}}
    assert body["tool_choice"]["function"]["name"] == tp.PACKED_TOOL_NAME


def test_pack_is_idempotent():
    body = {"tools": [_tool("a"), _tool("b"), _tool("c")], "messages": []}
    first = tp.pack_request_tools(body)
    second = tp.pack_request_tools(body)                # 二次调用不再套一层
    assert first and second == []
    assert len(body["tools"]) == 2


def test_unpack_non_stream_restores_name_and_arguments():
    resp = {"choices": [{"message": {"tool_calls": [
        {"id": "call_1", "type": "function",
         "function": {"name": tp.PACKED_TOOL_NAME,
                      "arguments": json.dumps({"tool_name": "b", "arguments": {"q": 1}})}}]}}]}
    assert tp.unpack_tool_calls_in_json(resp) is True
    call = resp["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "b"
    assert json.loads(call["function"]["arguments"]) == {"q": 1}
    assert call["id"] == "call_1"


def test_unpack_leaves_plain_calls_alone():
    resp = {"choices": [{"message": {"tool_calls": [
        {"id": "c", "type": "function",
         "function": {"name": "b", "arguments": "{}"}}]}}]}
    assert tp.unpack_tool_calls_in_json(resp) is False


def test_stream_unpack_buffers_split_arguments():
    """真实 SSE 里 arguments 会跨帧切开，必须缓冲到 finish 再发整块。"""
    frag1 = '{"tool_name":"b","argu'
    frag2 = 'ments":{"q":1}}'
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": tp.PACKED_TOOL_NAME, "arguments": frag1}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": frag2}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    src = ["data: " + json.dumps(f) + "\n\n" for f in frames] + ["data: [DONE]\n\n"]

    async def gen():
        for s in src:
            yield s

    async def _run():
        buf = ""
        async for piece in tp.unpack_tool_stream(gen()):
            buf += piece if isinstance(piece, str) else piece.decode()
        return buf

    out = asyncio.run(_run())

    assert tp.PACKED_TOOL_NAME not in out          # 已还原成原工具名
    assert '"b"' in out
    assert "call_1" in out
    payloads = [json.loads(l[6:]) for l in out.splitlines()
                if l.startswith("data: ") and l[6:].strip() not in ("[DONE]", "")]
    calls = [c for p in payloads for ch in (p.get("choices") or [])
             for c in ((ch.get("delta") or {}).get("tool_calls") or [])]
    assert calls and calls[0]["function"]["name"] == "b"
    assert json.loads(calls[0]["function"]["arguments"]) == {"q": 1}