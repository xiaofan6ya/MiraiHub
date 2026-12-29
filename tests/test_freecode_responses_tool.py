"""非流式 `/v1/responses` 的 tool_use → function_call 回归（2026-12-29）。

## 修的是什么

`_anthropic_to_responses` 旧实现**只挑 `type == "text"` 的 block**，
把 `tool_use` 全丢了。而 ZCode 走的是**非流式** `/v1/responses`，
于是它看到的永远是「纯文本、没有工具调用」—— 表现就是「调用工具问题」。

（流式走的是 `protocol_bridge.responses_stream_relay`，那条路径本来就
支持 function_call，所以只有非流式坏。）

对照：Anthropic 的 `tool_use` ↔ Responses 的 `function_call`：

    {"type":"tool_use","id":"toolu_123","name":"get_weather",
     "input":{"city":"北京"}}
        ↓
    {"type":"function_call","id":"fc_...","call_id":"toolu_123",
     "name":"get_weather","arguments":"{\\"city\\":\\"北京\\"}"}

`arguments` 必须是 **JSON 字符串**（与流式 `function_call_arguments.delta`
拼出来的值一致），不能是对象。
"""
from __future__ import annotations

import json


class TestAnthropicToResponsesToolUse:
    def _convert(self, content, model="free"):
        from admin.platform.freecode import gateway

        return gateway._anthropic_to_responses({
            "id": "msg_abc", "model": model, "content": content,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }, model)

    def test_tool_use_becomes_function_call(self):
        out = self._convert([
            {"type": "text", "text": "我来查一下。"},
            {"type": "tool_use", "id": "toolu_123", "name": "get_weather",
             "input": {"city": "北京"}},
        ])
        types = [i["type"] for i in out["output"]]
        assert "message" in types and "function_call" in types

        fc = next(i for i in out["output"] if i["type"] == "function_call")
        assert fc["call_id"] == "toolu_123"
        assert fc["name"] == "get_weather"
        assert fc["status"] == "completed"
        # arguments 必须是 JSON 字符串（不能是 dict）
        assert isinstance(fc["arguments"], str)
        assert json.loads(fc["arguments"]) == {"city": "北京"}

    def test_only_tool_use_no_text(self):
        out = self._convert([
            {"type": "tool_use", "id": "toolu_9", "name": "f",
             "input": {}},
        ])
        assert [i["type"] for i in out["output"]] == ["function_call"]

    def test_text_only_unchanged(self):
        out = self._convert([{"type": "text", "text": "hi"}])
        assert [i["type"] for i in out["output"]] == ["message"]
        assert out["output_text"] == "hi"

    def test_empty_content(self):
        out = self._convert([])
        assert out["output"] == []

    def test_missing_id_falls_back(self):
        """tool_use 没有 id 时也要能产出 function_call（自己造 call_id）。"""
        out = self._convert([
            {"type": "tool_use", "name": "f", "input": {"a": 1}},
        ])
        fc = out["output"][0]
        assert fc["type"] == "function_call"
        assert fc["call_id"].startswith("call_")
        assert json.loads(fc["arguments"]) == {"a": 1}

    def test_preserves_tool_order(self):
        out = self._convert([
            {"type": "tool_use", "id": "t1", "name": "a", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "b", "input": {}},
        ])
        names = [i["name"] for i in out["output"]
                 if i["type"] == "function_call"]
        assert names == ["a", "b"]

    def test_arguments_is_compact_json(self):
        """`arguments` 用紧凑 JSON（与流式拼出来的值同形）。"""
        out = self._convert([
            {"type": "tool_use", "id": "t1", "name": "f",
             "input": {"a": 1, "b": "x"}},
        ])
        fc = out["output"][0]
        assert fc["arguments"] == '{"a":1,"b":"x"}'
