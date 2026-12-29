"""流式传输与 chat 思考参数修复回归（2026-12-29）。

覆盖本轮新修的三个问题：

    1. 流式撞上游 429 `rate_limit`（"You are sending requests faster..."）时，
       在**尚未吐出任何字节**的前提下按上游 `retry_after` 退避重连，
       不再一撞限流就给客户端发 `response.failed` 断流；
    2. 上游流正常结束但没发 `message_stop` 时，补 `translator.finish()`
       收尾 chunk，且**不伪装成正常 stop**：
         * chat     → `finish_reason="length"` + `[DONE]`；
         * responses→ 外层 `responses_stream_relay` 收到 `length` 后
                      发 `response.incomplete`（而不是假 `completed`）；
       正常收到 `message_stop` 时收尾 `finish_reason="stop"` 且只发一次；
    3. `/v1/chat/completions` 的 `reasoning_effort` / `reasoning` / `thinking`
       正确透传为 Anthropic `thinking`（此前 chat 分支完全忽略）。
"""
from __future__ import annotations

import asyncio
import json
import time
import types

import pytest

from admin.platform.freecode import gateway
from admin.platform.freecode.core import client


class _Req:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")
        self.scope = {"type": "http", "method": "POST", "headers": [],
                      "_wb_internal": True, "_wb_requested_model": "free",
                      "_wb_body": self._raw}
        self.headers = {}
        self.query_params = {}

    async def body(self):
        return self._raw


@pytest.fixture
def harness(monkeypatch):
    """替换 _attempt / stream_messages 的最小运行环境。"""
    monkeypatch.setattr(gateway, "_realm", lambda request: "")
    monkeypatch.setattr(gateway, "_client_ip", lambda request: "127.0.0.1")
    monkeypatch.setattr(gateway, "_bill", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_ensure_attestation",
                        lambda *a, **kw: None)
    monkeypatch.setattr(gateway.shared, "authenticate",
                        lambda db, request, platform="": None)
    monkeypatch.setattr(gateway.shared, "release", lambda acc: None)
    monkeypatch.setattr(gateway.shared, "note_success", lambda acc: None)

    class _Session:
        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    import admin.db as admin_db
    monkeypatch.setattr(admin_db, "SessionLocal", lambda: _Session())

    account = types.SimpleNamespace(id=7, uid="fc:u1")

    def _attempt(db, request, key, body, realm, kind, stream=False):
        payload = dict(body)
        payload["stream"] = True
        return ("stream", payload, account, 0.0, "tok", {}, "", "", "free")

    monkeypatch.setattr(gateway, "_attempt", _attempt)
    # 测试里别真的睡几秒
    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        await real_sleep(0.001)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    return account


def _install_events(monkeypatch, scripts):
    """scripts: 每次 stream_messages 调用弹出一段列表；元素是 (name, data)
    或 client.UpstreamError 实例（后者立即抛出）。"""
    calls = []

    async def fake_stream(payload, token, jwk, **kw):
        calls.append({"payload": payload, "kw": kw})
        script = scripts.pop(0)
        for item in script:
            if isinstance(item, client.UpstreamError):
                raise item
            yield item

    monkeypatch.setattr(client, "stream_messages", fake_stream)
    return calls


async def _collect(kind, body=None):
    body = body or {"model": "free", "stream": True}
    resp = await gateway._stream(body, _Req(body), kind)
    chunks = [c async for c in resp.body_iterator]
    return b"".join(chunks).decode("utf-8")


def _sse_json(text):
    out = []
    for block in text.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                out.append(json.loads(line[6:]))
    return out


# ---------------------------------------------------------------------------
# 1. 429 rate_limit 退避重试
# ---------------------------------------------------------------------------
def _rate_exc(retry_after: int = 1) -> client.UpstreamError:
    """构造 429 UpstreamError（兼容本地旧版无 retry_after 参数的形态）。"""
    exc = client.UpstreamError(
        "You are sending requests faster than Free Code allows. "
        "Try again in %d seconds." % retry_after,
        status=429, kind="rate_limit", code="model_rate_limited")
    exc.retry_after = retry_after
    return exc


def test_stream_rate_limit_retries_before_emit(harness, monkeypatch):
    calls = _install_events(monkeypatch, [
        # 第 1 次：准入阶段就撞 429（还没给客户端吐任何字节）
        [_rate_exc(1)],
        # 第 2 次：正常流
        [
            ("message_start", {"message": {"usage": {"input_tokens": 3}}}),
            ("content_block_delta", {"delta": {"type": "text_delta",
                                               "text": "好了"}}),
            ("message_delta", {"delta": {"stop_reason": "end_turn"},
                               "usage": {"output_tokens": 2}}),
            ("message_stop", {}),
        ],
    ])
    text = asyncio.run(_collect("chat"))
    assert len(calls) == 2, calls
    assert '"content": "好了"' in text
    assert "response.failed" not in text
    assert '"error"' not in text
    assert "data: [DONE]" in text


def test_stream_rate_limit_gives_up_after_budget(harness, monkeypatch):
    exc = _rate_exc(1)
    _install_events(monkeypatch, [[exc], [exc], [exc]])
    text = asyncio.run(_collect("responses"))
    # 预算耗尽：如实发 response.failed，而不是无限重试
    assert "response.failed" in text


# ---------------------------------------------------------------------------
# 2. 终止事件与收尾
# ---------------------------------------------------------------------------
def test_chat_normal_stop_has_single_stop_finish(harness, monkeypatch):
    _install_events(monkeypatch, [[
        ("message_start", {"message": {"usage": {"input_tokens": 3}}}),
        ("content_block_delta", {"delta": {"type": "text_delta", "text": "hi"}}),
        ("message_delta", {"delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": 2}}),
        ("message_stop", {}),
    ]])
    text = asyncio.run(_collect("chat"))
    chunks = _sse_json(text)
    finishes = [c["choices"][0]["finish_reason"] for c in chunks
                if c.get("choices") and c["choices"][0].get("finish_reason")]
    assert finishes == ["stop"], finishes
    assert "data: [DONE]" in text


def test_chat_truncated_without_message_stop_marked_length(harness, monkeypatch):
    """上游没发 message_stop 就 EOF → 按截断收尾（length），不伪装成 stop。"""
    _install_events(monkeypatch, [[
        ("message_start", {"message": {"usage": {"input_tokens": 3}}}),
        ("content_block_delta", {"delta": {"type": "text_delta", "text": "半截"}}),
    ]])
    text = asyncio.run(_collect("chat"))
    chunks = _sse_json(text)
    finishes = [c["choices"][0]["finish_reason"] for c in chunks
                if c.get("choices") and c["choices"][0].get("finish_reason")]
    assert finishes == ["length"], finishes


def test_responses_truncated_emits_incomplete_not_completed(harness, monkeypatch):
    _install_events(monkeypatch, [[
        ("message_start", {"message": {"usage": {"input_tokens": 3}}}),
        ("content_block_delta", {"delta": {"type": "text_delta", "text": "半截"}}),
    ]])
    text = asyncio.run(_collect("responses"))
    assert "response.incomplete" in text
    assert "response.completed" not in text


def test_responses_normal_completed_once(harness, monkeypatch):
    _install_events(monkeypatch, [[
        ("message_start", {"message": {"usage": {"input_tokens": 3}}}),
        ("content_block_delta", {"delta": {"type": "text_delta", "text": "好"}}),
        ("message_delta", {"delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": 2}}),
        ("message_stop", {}),
    ]])
    text = asyncio.run(_collect("responses"))
    assert text.count('"type": "response.completed"') == 1
    assert "response.incomplete" not in text


# ---------------------------------------------------------------------------
# 3. chat 请求侧思考参数透传（走真实 _attempt 映射，只替换最底层 client.messages）
# ---------------------------------------------------------------------------
@pytest.fixture
def nonstream_harness(monkeypatch):
    monkeypatch.setattr(gateway, "_realm", lambda request: "")
    monkeypatch.setattr(gateway, "_client_ip", lambda request: "127.0.0.1")
    monkeypatch.setattr(gateway, "_bill", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_ensure_attestation", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_lease", lambda acc: True)
    monkeypatch.setattr(gateway, "_rate_window_left", lambda: 0.0)
    monkeypatch.setattr(gateway.fa, "ensure_token", lambda db, acc: {
        "access_token": "tok", "dpop_jwk": {}, "installation_id": "",
        "identity": "", "profile": {"id": "u1"}})
    monkeypatch.setattr(gateway.shared, "authenticate",
                        lambda db, request, platform="": None)
    monkeypatch.setattr(gateway.shared, "release", lambda acc: None)
    monkeypatch.setattr(gateway.shared, "note_success", lambda acc: None)

    class _Session:
        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    import admin.db as admin_db
    monkeypatch.setattr(admin_db, "SessionLocal", lambda: _Session())
    account = types.SimpleNamespace(id=7, uid="fc:u1")
    monkeypatch.setattr(gateway, "_pick", lambda *a, **kw: account)

    captured = []

    def fake_messages(payload, *a, **kw):
        captured.append(payload)
        return {"id": "msg_1", "model": "free", "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 5, "output_tokens": 2}}

    monkeypatch.setattr(client, "messages", fake_messages)
    return captured


def _post_chat(body: dict):
    body = {**body, "stream": False}
    req = _Req(body)
    resp = asyncio.run(gateway.chat_completions(req))
    return json.loads(resp.body.decode("utf-8"))


def test_chat_reasoning_effort_maps_to_thinking(nonstream_harness):
    _post_chat({"model": "free", "max_tokens": 8192, "reasoning_effort": "low",
                "messages": [{"role": "user", "content": "hi"}]})
    assert nonstream_harness[0].get("thinking") == {
        "type": "enabled", "budget_tokens": 1024}


def test_chat_reasoning_object_maps_to_thinking(nonstream_harness):
    _post_chat({"model": "free", "max_tokens": 8192,
                "reasoning": {"effort": "medium"},
                "messages": [{"role": "user", "content": "hi"}]})
    assert nonstream_harness[0].get("thinking") == {
        "type": "enabled", "budget_tokens": 2048}


def test_chat_explicit_thinking_passthrough(nonstream_harness):
    _post_chat({"model": "free", "max_tokens": 8192,
                "thinking": {"type": "enabled", "budget_tokens": 2048},
                "messages": [{"role": "user", "content": "hi"}]})
    assert nonstream_harness[0].get("thinking") == {
        "type": "enabled", "budget_tokens": 2048}


def test_chat_thinking_disabled_passthrough(nonstream_harness):
    _post_chat({"model": "free", "max_tokens": 8192,
                "thinking": {"type": "disabled"},
                "messages": [{"role": "user", "content": "hi"}]})
    assert nonstream_harness[0].get("thinking") == {"type": "disabled"}


def test_chat_no_reasoning_no_thinking(nonstream_harness):
    _post_chat({"model": "free", "max_tokens": 8192,
                "messages": [{"role": "user", "content": "hi"}]})
    assert "thinking" not in nonstream_harness[0]


# ---------------------------------------------------------------------------
# 4. 限流窗口解析与非流式限流退避（真机根因：文案 52s vs 头 retry-after 1s）
# ---------------------------------------------------------------------------
def test_retry_delay_prefers_message_over_header():
    exc = _rate_exc(1)
    exc.message = "You are sending requests faster than Free Code allows. Try again in 52 seconds."
    exc.retry_after = 1
    assert gateway._retry_delay_of(exc) == 52.0


def test_retry_delay_picks_largest_window():
    exc = _rate_exc(1)
    exc.message = "Try again in 20 seconds. Try again in 31 seconds."
    assert gateway._retry_delay_of(exc) == 31.0


def test_retry_delay_falls_back_to_header():
    exc = _rate_exc(7)
    exc.message = "rate limited"
    exc.retry_after = 7
    assert gateway._retry_delay_of(exc, 2.0) == 7.0


def test_nonstream_rate_limit_retries_without_account_cooldown(
        nonstream_harness, monkeypatch):
    """非流式撞 429：在 `_messages_with_slot_retry` 内按文案窗口退避重试，
    不记 60s 冷却、不 exclude 号。"""
    good = {"id": "msg_1", "model": "free", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 5, "output_tokens": 2}}
    # 覆盖 nonstream_harness 的 client.messages：第 1 次抛 429（文案 12s，
    # 头 1s），第 2 次正常返回
    seq = [
        client.UpstreamError("Try again in 12 seconds.", status=429,
                             kind="rate_limit"),
        good,
    ]
    seq[0].retry_after = 1
    calls = []

    def flaky(*a, **kw):
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(client, "messages", flaky)
    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    noted_failure = []
    monkeypatch.setattr(gateway.shared, "note_failure",
                        lambda *a, **kw: noted_failure.append(kw))

    out = _post_chat({"model": "free", "max_tokens": 8192,
                      "messages": [{"role": "user", "content": "hi"}]})
    assert out["choices"][0]["message"]["content"] == "ok"
    # 按文案 12s（+0.5）等，而不是头的 1s
    assert slept and abs(slept[0] - 12.5) < 0.01, slept
    assert noted_failure == [], noted_failure
