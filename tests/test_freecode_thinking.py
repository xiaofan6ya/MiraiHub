"""thinking 块的双向翻译回归（2026-12-29）。

## 背景

请求侧：chat / responses 的 `reasoning` → Anthropic `thinking` 已在
gateway 层修过（`_thinking_of_reasoning`）。响应侧这一轮补齐：

    * 非流式 chat：`thinking` 块 → `message.reasoning_content`
      （G4 / DeepSeek 口径），不混进 `content`；
    * 流式 chat：`thinking_delta` → `delta.reasoning_content`；
    * 非流式 responses：`thinking` 块 → `reasoning` 项（最前）；
    * `/v1/messages` 原样透传，本来就不动。

上游实测（model=free，budget 2048）不吐 thinking block（思考在服务端
完成、只有文本出来）—— 这些翻译是给「上游某天吐思考块」以及
`gemini-neon` 这类内置思考模型兜底的，属协议正确性，不依赖当前模型行为。
"""
from __future__ import annotations

import json


# ---------------------------------------------------------------------------
# 非流式 chat
# ---------------------------------------------------------------------------
class TestAnthropicToOpenaiThinking:
    def _convert(self, content, stop_reason="end_turn"):
        from admin.platform.freecode.core import bridge

        return bridge.anthropic_to_openai({
            "id": "msg_1", "model": "free", "stop_reason": stop_reason,
            "content": content,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }, "free")

    def test_thinking_becomes_reasoning_content(self):
        out = self._convert([
            {"type": "thinking", "thinking": "先想一下。", "signature": "sig"},
            {"type": "text", "text": "答案是 4。"},
        ])
        message = out["choices"][0]["message"]
        assert message["reasoning_content"] == "先想一下。"
        assert message["content"] == "答案是 4。"

    def test_content_never_contains_thinking(self):
        """思考块绝不能混进正文 —— 客户端会把正文渲染出来。"""
        out = self._convert([
            {"type": "thinking", "thinking": " secretly "},
            {"type": "text", "text": "正文"},
        ])
        assert "secretly" not in (out["choices"][0]["message"]["content"] or "")

    def test_redacted_thinking_dropped(self):
        out = self._convert([
            {"type": "redacted_thinking", "data": "cipher"},
            {"type": "text", "text": "ok"},
        ])
        message = out["choices"][0]["message"]
        assert "reasoning_content" not in message
        assert message["content"] == "ok"

    def test_no_thinking_no_field(self):
        """没有思考块就不加字段（客户端兼容老形态）。"""
        out = self._convert([{"type": "text", "text": "hi"}])
        assert "reasoning_content" not in out["choices"][0]["message"]

    def test_thinking_with_tool_calls(self):
        out = self._convert([
            {"type": "thinking", "thinking": "查天气"},
            {"type": "tool_use", "id": "t1", "name": "get_weather",
             "input": {"city": "北京"}},
        ], stop_reason="tool_use")
        message = out["choices"][0]["message"]
        assert message["reasoning_content"] == "查天气"
        assert message["tool_calls"][0]["id"] == "t1"
        assert out["choices"][0]["finish_reason"] == "tool_calls"


# ---------------------------------------------------------------------------
# 流式 chat
# ---------------------------------------------------------------------------
class TestStreamThinking:
    def _feed_all(self):
        from admin.platform.freecode.core import bridge

        tr = bridge.AnthropicToOpenAiStream("free")
        events = [
            ("message_start", {"message": {"model": "free", "usage": {
                "input_tokens": 10, "output_tokens": 1}}}),
            ("content_block_start", {"index": 0, "content_block": {
                "type": "thinking", "thinking": ""}}),
            ("content_block_delta", {"index": 0, "delta": {
                "type": "thinking_delta", "thinking": "想一步。"}}),
            ("content_block_delta", {"index": 0, "delta": {
                "type": "thinking_delta", "thinking": "再想一步。"}}),
            ("content_block_stop", {"index": 0}),
            ("content_block_start", {"index": 1, "content_block": {
                "type": "text", "text": ""}}),
            ("content_block_delta", {"index": 1, "delta": {
                "type": "text_delta", "text": "正文"}}),
            ("content_block_stop", {"index": 1}),
            ("message_delta", {"delta": {"stop_reason": "end_turn"},
                               "usage": {"output_tokens": 5}}),
            ("message_stop", {}),
        ]
        chunks = []
        for name, data in events:
            chunks.extend(tr.feed(name, data))
        chunks.extend(tr.finish())
        return chunks

    def test_thinking_delta_to_reasoning_content(self):
        chunks = self._feed_all()
        reasoning = "".join(
            c["choices"][0]["delta"].get("reasoning_content") or ""
            for c in chunks if c.get("choices"))
        assert reasoning == "想一步。再想一步。"

    def test_reasoning_not_in_content(self):
        chunks = self._feed_all()
        content = "".join(
            c["choices"][0]["delta"].get("content") or ""
            for c in chunks if c.get("choices"))
        assert content == "正文"
        assert "想" not in content

    def test_role_chunk_still_first(self):
        chunks = self._feed_all()
        first = chunks[0]["choices"][0]["delta"]
        assert first.get("role") == "assistant"

    def test_finish_and_usage_intact(self):
        chunks = self._feed_all()
        final = [c for c in chunks
                 if c.get("choices") and c["choices"][0].get("finish_reason")]
        assert final and final[0]["choices"][0]["finish_reason"] == "stop"
        # usage 口径是 OpenAI 的 prompt/completion（不是 Anthropic 的 input/output）
        assert final[0]["usage"]["completion_tokens"] == 5

    def test_signature_delta_ignored(self):
        """`signature_delta` 不是给客户端看的，不产出任何块。"""
        from admin.platform.freecode.core import bridge

        tr = bridge.AnthropicToOpenAiStream("free")
        tr.feed("message_start", {"message": {"usage": {}}})
        tr.feed("content_block_start", {"index": 0,
                                        "content_block": {"type": "thinking"}})
        out = tr.feed("content_block_delta", {"index": 0, "delta": {
            "type": "signature_delta", "signature": "abc"}})
        assert out == []


# ---------------------------------------------------------------------------
# 非流式 responses
# ---------------------------------------------------------------------------
class TestAnthropicToResponsesThinking:
    def _convert(self, content):
        from admin.platform.freecode import gateway

        return gateway._anthropic_to_responses({
            "id": "msg_x", "model": "free", "content": content,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }, "free")

    def test_thinking_becomes_reasoning_item_first(self):
        out = self._convert([
            {"type": "thinking", "thinking": "想想。"},
            {"type": "text", "text": "答。"},
{"type": "tool_use", "id": "t1", "name": "f", "input": {}},
        ])
        types = [i["type"] for i in out["output"]]
        assert types == ["reasoning", "message", "function_call"]
        assert out["output"][0]["summary"][0]["text"] == "想想。"

    def test_no_thinking_no_reasoning_item(self):
        out = self._convert([{"type": "text", "text": "hi"}])
        assert [i["type"] for i in out["output"]] == ["message"]

    def test_output_text_excludes_thinking(self):
        out = self._convert([
            {"type": "thinking", "thinking": "内幕"},
            {"type": "text", "text": "正文"},
        ])
        assert out["output_text"] == "正文"


# ---------------------------------------------------------------------------
# 请求侧：reasoning → thinking（gateway 层，回归保护）
# ---------------------------------------------------------------------------
class TestReasoningToThinking:
    def test_effort_medium_maps_budget(self):
        from admin.platform.freecode import gateway

        out = gateway._responses_to_anthropic({
            "model": "free", "input": "hi",
            "reasoning": {"effort": "medium"},
        })
        assert out["thinking"] == {"type": "enabled", "budget_tokens": 2048}

    def test_small_max_tokens_clamps(self):
        from admin.platform.freecode import gateway

        out = gateway._responses_to_anthropic({
            "model": "free", "input": "hi", "max_output_tokens": 1500,
            "reasoning": {"effort": "high"},
        })
        assert out["thinking"] == {"type": "enabled", "budget_tokens": 1499}

    def test_no_reasoning_no_thinking(self):
        from admin.platform.freecode import gateway

        out = gateway._responses_to_anthropic({"model": "free", "input": "hi"})
        assert "thinking" not in out

    def test_budget_floor(self):
        from admin.platform.freecode import gateway

        out = gateway._responses_to_anthropic({
            "model": "free", "input": "hi", "max_output_tokens": 1100,
            "reasoning": {"effort": "low"},
        })
        assert out["thinking"] == {"type": "enabled", "budget_tokens": 1024}

    def test_json_roundtrip_of_thinking_block(self):
        """thinking 块在 Anthropic 请求体里可序列化（上游 400 回归）。"""
        from admin.platform.freecode import gateway

        out = gateway._responses_to_anthropic({
            "model": "free", "input": "hi",
            "reasoning": {"effort": "high"},
        })
        assert json.dumps(out["thinking"]) == '{"type": "enabled", "budget_tokens": 4096}'
