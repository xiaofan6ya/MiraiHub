# -*- coding: utf-8 -*-
"""准入头帧 4xx 无错误体 → 误归类为 auth 的缺陷锁定用例（2026-12-29 11:21）。

事实来源：生产 `core/client.py::stream_messages` 与生产 `_classify`。
线上报错摘要里的 403 是准入头帧：
    {"status":403,"headers":[["cache-control","no-store"],
      ["content-type","application/json"],
      ["x-freecode-request-id","mdl_a90fb8f4-0611-4f11-b1e4-bd9f9ca00849"]]}
不带 `code`；旧实现直接 `_classify(status, {}, line)` → `kind=auth`，
网关随后强制续签（invalid_grant）并把头帧 JSON 当文案吐给 ZCode，
客户端显示 `provider_code=auth` + `reason=unknown`。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from admin.platform.freecode import gateway
from admin.platform.freecode.core import client
from tests.test_freecode_platform import TestGatewayStream, _request

# 保存生产函数引用（TestGatewayStream._prepare 会把它换成替身）
_REAL_STREAM = client.stream_messages

# 2026-12-29 11:21:49 线上日志逐字记录
FRAME_403 = json.dumps({
    "status": 403,
    "headers": [
        ["cache-control", "no-store"],
        ["content-type", "application/json"],
        ["x-freecode-request-id", "mdl_a90fb8f4-0611-4f11-b1e4-bd9f9ca00849"],
    ],
}, separators=(",", ":"))

# 同日 11:23 生产 client 直连（不带 progress 头）拿到的真实上游错误体
REAL_BODY_403 = json.dumps({
    "type": "error",
    "error": {
        "type": "api_error",
        "message": "Open the latest Freecode Desktop app and sign in to continue.",
    },
    "message": "Open the latest Freecode Desktop app and sign in to continue.",
    "code": "desktop_client_required",
})


class _FakeResponse:
    def __init__(self, status, headers, body):
        self.status_code = status
        self.headers = headers
        self._body = body.encode("utf-8")
        self.closed = False

    async def acontent(self):
        return self._body

    @property
    def text(self):
        return self._body.decode("utf-8", "replace")

    async def aiter_content(self):
        yield self._body

    async def aclose(self):
        self.closed = True


class _FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, method, url, *, headers, content, **kw):
        self.calls.append({"method": method, "url": url, "headers": dict(headers),
                           "content": content})
        return self.responses.pop(0)


def _run_stream(monkeypatch, responses):
    http = _FakeHttp(responses)
    jwk = client.protocol.new_private_jwk()
    monkeypatch.setattr(client, "async_infer_client", lambda: http)
    monkeypatch.setattr(client, "release_turn", lambda *a, **kw: None)

    async def go():
        body = {"model": "free", "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}
        gen = client.stream_messages(body, "access-token", jwk,
                                     installation_id="h1_" + "0" * 64,
                                     identity="ident")
        async for _ in gen:
            pass

    with pytest.raises(client.UpstreamError) as ei:
        asyncio.run(go())
    return ei.value, http


def test_admission_403_diagnoses_real_upstream_code(monkeypatch):
    """生产 stream_messages：准入 403 头帧 → 补一次无 progress 探测 → 真实 code。"""
    first = _FakeResponse(
        200,
        {"content-type": "application/vnd.freecode.inference-progress"},
        FRAME_403 + "\n")
    probe = _FakeResponse(403, {"content-type": "application/json"}, REAL_BODY_403)
    exc, http = _run_stream(monkeypatch, [first, probe])

    assert len(http.calls) == 2, http.calls
    h0 = {k.lower(): v for k, v in http.calls[0]["headers"].items()}
    h1 = {k.lower(): v for k, v in http.calls[1]["headers"].items()}
    assert "x-freecode-inference-progress" in h0
    assert "x-freecode-inference-progress" not in h1
    assert http.calls[1]["content"] == http.calls[0]["content"]
    assert exc.code == "desktop_client_required", exc
    assert exc.kind != "auth", exc.kind
    assert "sign in" in exc.message.lower(), exc.message
    assert "x-freecode-request-id" not in exc.message, exc.message


def test_admission_403_cloudflare_html_never_diagnosed(monkeypatch):
    """Cloudflare HTML 走外层 403 分支，不进入准入探测。"""
    html = "<!DOCTYPE html><html><title>Attention Required! | Cloudflare</title></html>"
    resp = _FakeResponse(403, {"server": "cloudflare", "cf-ray": "abc-SEA"}, html)
    exc, http = _run_stream(monkeypatch, [resp])
    assert len(http.calls) == 1, http.calls
    assert exc.code == "upstream_waf_blocked", exc
    assert exc.kind == "waf", exc.kind


def test_gateway_stream_surfaces_real_code_without_force_refresh(monkeypatch):
    """生产 `_stream` + 生产 `stream_messages`：客户端拿到真实码，不再 auth 续签。"""
    harness = TestGatewayStream()
    harness._prepare(monkeypatch, [])
    jwk = client.protocol.new_private_jwk()
    monkeypatch.setattr(gateway, "_attempt",
                        lambda db, request, key, body, realm, kind, stream=False:
                        ("stream", {"model": "m"}, type("_A", (), {"id": 105})(),
                         0.0, "tok", jwk, "h1_" + "0" * 64, "ident", "free"))
    # 网关对 `conversation` 类错误会补一次 conversation 重连（budget=1），
    # 所以是两轮「准入 403 头帧 + 无 progress 探测」。
    responses = []
    for _ in range(2):
        responses.append(_FakeResponse(
            200,
            {"content-type": "application/vnd.freecode.inference-progress"},
            FRAME_403 + "\n"))
        responses.append(_FakeResponse(
            403, {"content-type": "application/json"}, REAL_BODY_403))
    http = _FakeHttp(responses)
    monkeypatch.setattr(client, "stream_messages", _REAL_STREAM)
    monkeypatch.setattr(client, "async_infer_client", lambda: http)
    monkeypatch.setattr(client, "release_turn", lambda *a, **kw: None)
    forced = []
    monkeypatch.setattr(gateway, "_force_refresh",
                        lambda *a, **kw: forced.append(1) or {})

    async def run():
        resp = await gateway._stream({"model": "free", "stream": True},
                                     _request(), "chat")
        return b"".join([c async for c in resp.body_iterator]).decode("utf-8")

    text = asyncio.run(run())
    assert forced == [], forced
    assert len(http.calls) == 4, http.calls
    assert "desktop_client_required" in text, text
    assert "sign in" in text.lower(), text
    assert "x-freecode-request-id" not in text, text
