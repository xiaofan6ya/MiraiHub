"""FreeCode 客户端形态对齐的回归测试（2026-12-29）。

对照官方客户端 44.9.3 的 `runtime.mjs`，本轮补齐的差异点：

    1. `x-freecode-resumable` **恒发**（与 gzip 无关）—— 客户端
       `if(resumable) requestHeaders["x-freecode-resumable"]="1"`；
    2. `freecode_attempt` + resume 三头**只在压成功时**出现，且三者同进同出；
    3. 子代理 / utility 请求**不带** attempt、resume 三头、resumable；
    4. `created_at_ms` 用 **DPoP 校准时钟**（客户端 `Math.trunc(dpopNow())`）；
    5. 停止推理（DELETE resume）的 accept 是 `application/json`
       （客户端的 DELETE 只带 `x-freecode-resume-id`）；
    6. 流式路径把上游真实响应头交出去（准入协议下取自「头帧」）；
    7. 准入帧超长 → 报错（客户端是 throw，不是降级）；
    8. account-turn 续租（`action=renew`）与释放共用同一形状；
    9. chat / responses 的非流式转换后仍保留上游信号键。
"""
from __future__ import annotations

import gzip
import json
import types

import pytest


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, status_code=200, headers=None, content=b"", text=""):
        self.status_code = int(status_code)
        self.headers = dict(headers or {})
        self.content = content
        self.text = text or content.decode("utf-8", "replace")


@pytest.fixture(autouse=True)
def _reset_capabilities():
    from admin.platform.freecode.core import capabilities

    capabilities.Capabilities.reset()
    yield
    capabilities.Capabilities.reset()


@pytest.fixture(autouse=True)
def _no_dpop(monkeypatch):
    """DPoP 签名需要真私钥；这里只测头形状，不测密码学。"""
    from admin.platform.freecode.core import protocol

    monkeypatch.setattr(protocol, "dpop_proof",
                        lambda *a, **k: "dpop-proof")


def _jwk():
    return {"kty": "EC", "crv": "P-256", "d": "x", "x": "y", "y": "z"}


def _fake_gzip(monkeypatch, client):
    """替换 `_maybe_gzip`：保留真实阈值/level 语义，但不做真压缩。"""
    def fake(payload, headers):
        raw = json.dumps(payload, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
        if len(raw) < client.GZIP_THRESHOLD_BYTES:
            return raw, headers
        blob = gzip.compress(raw, compresslevel=1)
        if len(blob) >= len(raw):
            return raw, headers
        out = dict(headers)
        out["content-encoding"] = "gzip"
        return blob, out

    monkeypatch.setattr(client, "_maybe_gzip", fake)


def _capture_messages(monkeypatch, client, body, **kwargs):
    """跑一次 `messages()`，截获真正发出去的请求头与请求体。"""
    captured = {}

    def fake_request(method, url, **kw):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = dict(kw.get("headers") or {})
        captured["content"] = kw.get("content") or b""
        return _FakeResponse(200, {"content-type": "application/json"},
                             b'{"id":"msg_1","type":"message","content":[],"usage":{}}')

    monkeypatch.setattr(client.transport, "request", fake_request)
    monkeypatch.setattr(client, "release_turn", lambda *a, **k: True)
    monkeypatch.setattr(client.turns.MANAGER, "acquire",
                        lambda **k: client.turns.TurnLease())
    monkeypatch.setattr(client.turns.MANAGER, "release", lambda lease: None)
    client.messages(body, "tok", _jwk(), **kwargs)
    return captured


# ---------------------------------------------------------------------------
# 1~4：resume v2 的形态
# ---------------------------------------------------------------------------
class TestResumeV2Shape:
    def test_resumable_header_present_on_main_path(self, monkeypatch):
        """`x-freecode-resumable` 与 gzip 无关 —— 小请求也要发。

        客户端：`if(resumable) requestHeaders["x-freecode-resumable"]="1"`，
        `resumable` 只看 surface / onAccountQueue，不看压缩结果。
        """
        from admin.platform.freecode.core import client

        headers = client._infer_headers("tok", _jwk(), installation_id="h1_x",
                                        identity="id", resumable=True)
        assert headers["x-freecode-resumable"] == "1"

    def test_resumable_header_absent_for_subagent(self, monkeypatch):
        """子代理 / utility：客户端的 `resumable` 为 false → 不发这个头。"""
        from admin.platform.freecode.core import client

        headers = client._infer_headers("tok", _jwk(), installation_id="h1_x",
                                        identity="id", resumable=False,
                                        subagent="child-1")
        assert "x-freecode-resumable" not in headers
        assert headers["x-freecode-subagent"] == "child-1"

    def test_small_body_has_no_attempt_and_no_resume_headers(self, monkeypatch):
        """小请求压不动 → 没有 attempt、没有 resume 三头，但仍有 resumable。"""
        from admin.platform.freecode.core import client

        caps = client.capabilities.Capabilities
        caps.supports_request_gzip = True
        caps.supports_resume_v2 = True
        _fake_gzip(monkeypatch, client)
        small = {"model": "free",
                 "messages": [{"role": "user", "content": "hi"}]}
        got = _capture_messages(monkeypatch, client, small)
        assert got["headers"]["x-freecode-resumable"] == "1"
        assert "x-freecode-resume-id" not in got["headers"]
        assert "x-freecode-resume-protocol" not in got["headers"]
        assert "x-freecode-resume-created-at" not in got["headers"]
        assert b"freecode_attempt" not in got["content"]

    def test_large_body_gets_attempt_and_resume_headers(self, monkeypatch):
        """压成功 → attempt + 三头同时出现（上游对两者组合做严格校验）。"""
        from admin.platform.freecode.core import client

        caps = client.capabilities.Capabilities
        caps.supports_request_gzip = True
        caps.supports_resume_v2 = True
        _fake_gzip(monkeypatch, client)
        big = {"model": "free",
               "messages": [{"role": "user", "content": "x" * 5000}]}
        got = _capture_messages(monkeypatch, client, big)
        assert got["headers"].get("content-encoding") == "gzip"
        assert got["headers"]["x-freecode-resume-protocol"] == "2"
        assert got["headers"]["x-freecode-resume-id"]
        assert got["headers"]["x-freecode-resume-created-at"]
        blob = gzip.decompress(got["content"])
        attempt = json.loads(blob.decode("utf-8"))["freecode_attempt"]
        assert attempt["id"] == got["headers"]["x-freecode-resume-id"]
        assert attempt["protocol"] == 2
        assert isinstance(attempt["protocol"], int)
        assert str(attempt["created_at_ms"]) == \
            got["headers"]["x-freecode-resume-created-at"]

    def test_no_attempt_without_resume_v2(self, monkeypatch):
        """没协商到 resume v2 → 没有 attempt、没有三头。"""
        from admin.platform.freecode.core import client

        _fake_gzip(monkeypatch, client)
        big = {"model": "free",
               "messages": [{"role": "user", "content": "x" * 5000}]}
        got = _capture_messages(monkeypatch, client, big)
        assert "x-freecode-resume-id" not in got["headers"]
        assert b"freecode_attempt" not in got["content"]

    def test_subagent_request_has_no_attempt(self, monkeypatch):
        """子代理请求：客户端不发 attempt / resume 三头 / resumable。"""
        from admin.platform.freecode.core import client

        caps = client.capabilities.Capabilities
        caps.supports_request_gzip = True
        caps.supports_resume_v2 = True
        _fake_gzip(monkeypatch, client)
        big = {"model": "free",
               "messages": [{"role": "user", "content": "x" * 5000}]}
        got = _capture_messages(monkeypatch, client, big, subagent="child-1")
        assert "x-freecode-resumable" not in got["headers"]
        assert "x-freecode-resume-id" not in got["headers"]
        assert b"freecode_attempt" not in got["content"]

    def test_attempt_created_at_uses_calibrated_clock(self, monkeypatch):
        """`created_at_ms` 用 DPoP 校准时钟（客户端 `Math.trunc(dpopNow())`）。"""
        import time as _time

        from admin.platform.freecode.core import client, protocol

        caps = client.capabilities.Capabilities
        caps.supports_request_gzip = True
        caps.supports_resume_v2 = True
        _fake_gzip(monkeypatch, client)
        protocol.set_clock_offset_ms(60_000.0)
        try:
            big = {"model": "free",
                   "messages": [{"role": "user", "content": "x" * 5000}]}
            got = _capture_messages(monkeypatch, client, big)
        finally:
            protocol.set_clock_offset_ms(0.0)
        created = int(got["headers"]["x-freecode-resume-created-at"])
        assert created >= int(_time.time() * 1000) + 50_000


# ---------------------------------------------------------------------------
# 5：停止推理的 accept
# ---------------------------------------------------------------------------
class TestStopInferenceHeaders:
    def test_delete_uses_plain_json_accept(self, monkeypatch):
        """客户端的 DELETE 只带 `x-freecode-resume-id`，accept 是默认值。

        `sendRequest` 的默认值是 `accept: application/json`；客户端的
        `stopInference` → `inferenceControl(..., void 0, ...)` 不覆盖 accept。
        """
        from admin.platform.freecode.core import client

        seen = {}

        def fake_request(method, url, **kwargs):
            seen["method"] = method
            seen["headers"] = kwargs.get("headers") or {}
            return _FakeResponse(204)

        monkeypatch.setattr(client.transport, "request", fake_request)
        assert client.stop_inference("tok", _jwk(), "abc") is True
        assert seen["method"] == "DELETE"
        assert seen["headers"]["accept"] == "application/json"
        assert seen["headers"]["x-freecode-resume-id"] == "abc"


# ---------------------------------------------------------------------------
# 6~7：流式路径
# ---------------------------------------------------------------------------
class TestStreamingMeta:
    def test_meta_headers_from_progress_frame(self, monkeypatch):
        """准入协议下真实响应头取自「头帧」（客户端 replyHeaders 的来源）。"""
        import asyncio

        from admin.platform.freecode.core import client

        frame = json.dumps({
            "status": 200,
            "headers": [["content-type", "text/event-stream"],
                        ["x-freecode-request-id", "mdl_1"],
                        ["x-freecode-trace-id", "trc_1"],
                        ["x-should-retry", "false"]],
        }) + "\n"
        sse = ("event: message_start\n"
               "data: {\"type\":\"message_start\",\"message\":{}}\n\n")

        class _AsyncResponse:
            status_code = 200
            headers = {"content-type": "application/vnd.freecode.inference-progress"}

            async def aiter_content(self):
                yield (frame + sse).encode("utf-8")

            async def aclose(self):
                return None

        class _FakeAsyncClient:
            async def request(self, *args, **kwargs):
                return _AsyncResponse()

        monkeypatch.setattr(client, "async_infer_client", lambda: _FakeAsyncClient())
        monkeypatch.setattr(client, "release_turn", lambda *a, **k: True)
        monkeypatch.setattr(client.turns.MANAGER, "acquire",
                            lambda **k: client.turns.TurnLease())
        monkeypatch.setattr(client.turns.MANAGER, "release", lambda lease: None)

        meta = {}
        events = []

        async def _run():
            async for name, _data in client.stream_messages(
                    {"model": "free", "messages": []}, "tok", _jwk(), meta=meta):
                events.append(name)

        asyncio.run(_run())

        assert events == ["message_start"]
        assert meta["headers"]["x-freecode-request-id"] == "mdl_1"
        assert meta["headers"]["x-should-retry"] == "false"

    def test_progress_frame_too_large_raises(self, monkeypatch):
        """准入帧超长 → 报错（客户端是 throw，不是降级）。"""
        import asyncio

        from admin.platform.freecode.core import client

        huge = json.dumps({"status": 200,
                           "headers": [["x-a", "y" * 20000]]}) + "\n"

        class _AsyncResponse:
            status_code = 200
            headers = {"content-type": "application/vnd.freecode.inference-progress"}

            async def aiter_content(self):
                yield huge.encode("utf-8")

            async def aclose(self):
                return None

        class _FakeAsyncClient:
            async def request(self, *args, **kwargs):
                return _AsyncResponse()

        monkeypatch.setattr(client, "async_infer_client", lambda: _FakeAsyncClient())
        monkeypatch.setattr(client, "release_turn", lambda *a, **k: True)
        monkeypatch.setattr(client.turns.MANAGER, "acquire",
                            lambda **k: client.turns.TurnLease())
        monkeypatch.setattr(client.turns.MANAGER, "release", lambda lease: None)

        async def _run():
            async for _ in client.stream_messages(
                    {"model": "free", "messages": []}, "tok", _jwk()):
                pass

        with pytest.raises(client.UpstreamError) as err:
            asyncio.run(_run())
        assert err.value.code == "inference_progress_record_too_large"

    def test_admission_error_body_is_classified(self, monkeypatch):
        """头帧 403 + 紧跟的真实错误体 —— 必须按错误体分类，不能退到「授权状态」。

        实测上游对该形态的回法（模型路由不可用）：

            {"status":403,"headers":[[...]]}
            {"type":"error","error":{...},"code":"unsupported_model_route"}

        旧实现只拿头帧去分类 → 空 body → kind=conversation +
        「请检查 FreeCode 授权状态」，真实原因被埋掉。
        """
        import asyncio

        from admin.platform.freecode.core import client

        head = json.dumps({
            "status": 403,
            "headers": [["content-type", "application/json"],
                        ["x-freecode-request-id", "mdl_e77d3a71"]],
        }) + "\n"
        err_body = json.dumps({
            "type": "error",
            "error": {"type": "api_error",
                      "message": "This model is not available on your account."},
            "code": "unsupported_model_route",
        }) + "\n"

        class _AsyncResponse:
            status_code = 200
            headers = {"content-type": "application/vnd.freecode.inference-progress"}

            async def aiter_content(self):
                yield (head + err_body).encode("utf-8")

            async def aclose(self):
                return None

        class _FakeAsyncClient:
            async def request(self, *args, **kwargs):
                return _AsyncResponse()

        monkeypatch.setattr(client, "async_infer_client", lambda: _FakeAsyncClient())
        monkeypatch.setattr(client, "release_turn", lambda *a, **k: True)
        monkeypatch.setattr(client.turns.MANAGER, "acquire",
                            lambda **k: client.turns.TurnLease())
        monkeypatch.setattr(client.turns.MANAGER, "release", lambda lease: None)

        async def _run():
            async for _ in client.stream_messages(
                    {"model": "free", "messages": []}, "tok", _jwk()):
                pass

        with pytest.raises(client.UpstreamError) as err:
            asyncio.run(_run())
        assert err.value.code == "unsupported_model_route"
        assert err.value.kind == "model_unavailable"
        # 绝不应该是误导性的「请检查授权状态」
        assert "授权状态" not in str(err.value.message)


# ---------------------------------------------------------------------------
# 8：account-turn 续租 / 释放
# ---------------------------------------------------------------------------
class TestTurnActions:
    @pytest.mark.parametrize("action", ["renew", "release"])
    def test_turn_request_shape(self, monkeypatch, action):
        from admin.platform.freecode.core import client

        seen = {}

        def fake_request(method, url, **kwargs):
            seen["method"] = method
            seen["url"] = url
            seen["headers"] = kwargs.get("headers") or {}
            seen["body"] = json.loads((kwargs.get("content") or b"").decode())
            return _FakeResponse(200, {"content-type": "application/json"},
                                 b'{"active":true}')

        monkeypatch.setattr(client.transport, "request", fake_request)
        result = client._turn_request(action, "tok", _jwk(), "slot-1")
        assert seen["method"] == "POST"
        assert seen["url"].endswith("/api/workspace/account-slots/turn")
        assert seen["body"] == {"turn": "slot-1", "action": action}
        assert seen["headers"]["x-freecode-surface"] == "desktop"
        assert result["ok"] is True
        assert result["active"] is True

    def test_lease_due_for_renew(self):
        from admin.platform.freecode.core import turns

        lease = turns.TurnLease(access_token="tok")
        assert lease.due_for_renew() is False
        lease._renewed_at -= (turns.RENEW_MS / 1000.0) + 1
        assert lease.due_for_renew() is True
        lease.release()
        assert lease.due_for_renew() is False


# ---------------------------------------------------------------------------
# 9：协议转换后仍保留上游信号
# ---------------------------------------------------------------------------
class TestSignalSurvivesConversion:
    def test_chat_conversion_keeps_signals(self, monkeypatch):
        """chat 的非流式转换后仍要带上游信号（否则透传不到下游）。"""
        from admin.platform.freecode import gateway

        raw = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "free",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

        def fake_slot_retry(payload, *args, **kwargs):
            out = dict(raw)
            out["_freecode_signals"] = {"request_id": "mdl_1"}
            return out

        monkeypatch.setattr(gateway, "_messages_with_slot_retry",
                            fake_slot_retry)

        class _Account:
            id = 1

        class _DB:
            def query(self, *a, **k):
                return self

            def filter(self, *a, **k):
                return self

            def first(self):
                return _Account()

            def commit(self):
                pass

        request = types.SimpleNamespace(headers={}, scope={})
        monkeypatch.setattr(gateway, "_pick", lambda *a, **k: _Account())
        monkeypatch.setattr(gateway, "_lease", lambda acc: True)
        monkeypatch.setattr(gateway.shared, "note_success", lambda acc: None)
        monkeypatch.setattr(gateway.fa, "ensure_token", lambda db, acc: {
            "access_token": "tok", "dpop_jwk": _jwk(),
            "installation_id": "h1_x", "identity": "id"})

        payload, _account, _started = gateway._attempt(
            _DB(), request, "key",
            {"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            "x", "chat")
        assert payload.get("_freecode_signals") == {"request_id": "mdl_1"}
