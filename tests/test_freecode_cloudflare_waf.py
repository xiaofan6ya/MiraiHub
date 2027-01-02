# -*- coding: utf-8 -*-
"""FreeCode Cloudflare HTML 质询页分类与流式自愈的缺陷锁定用例。

事实来源：生产 `core/client.py::_classify` 与生产 `gateway.py::_stream`，
不在测试里复刻实现逻辑。所有用例直调生产函数。
"""
from __future__ import annotations

import asyncio
import json

from admin.platform.freecode import gateway
from admin.platform.freecode.core import client
from tests.test_freecode_platform import TestGatewayStream, _request

# 2026-12-28 22:36:13 / 22:37:44 / 22:55:54 线上诊断抓到的响应体
CF_HTML = (
    '<!DOCTYPE html>\n<!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]-->\n'
    '<!--[if IE 7]> <html class="no-js ie7 oldie" lang="en-US"> <![endif]-->\n'
    '<!--[if IE 8]> <html class="no-js ie8 oldie" lang="en-US"> <![endif]-->\n'
    '<!--[if gt IE 8]><!--> <html class="no-js" lang="en-US"> <!--<![endif]-->\n'
    '<head> <title>Attention Required! | Cloudflare</title> <meta charset="UTF-8" /> <meta\n'
    '... <h1 data-translate="block_headline">Sorry, you have been blocked</h1>\n'
    '<h2 class="cf-subheadline"><span data-translate="unable_to_access">'
    'You are unable to access</span> freecode.sh</h2>\n'
)


def _waf_error():
    kind, code, message = client._classify(403, {}, CF_HTML)
    return client.UpstreamError(message, status=403, kind=kind, code=code,
                                detail=CF_HTML[:800])


def test_classify_cloudflare_html_is_waf():
    kind, code, message = client._classify(403, {}, CF_HTML)
    assert kind == "waf", kind
    assert code == "upstream_waf_blocked", code
    assert "<!doctype" not in message.lower()
    assert "cloudflare" in message.lower()


def test_classify_real_auth_and_conversation_unchanged():
    auth_body = '{"error":{"code":"invalid_session","message":"Sign in to continue"}}'
    assert client._classify(401, {"error": {"code": "invalid_session",
                                           "message": "Sign in to continue"}},
                            auth_body)[0] == "auth"
    conv_body = '{"error":{"code":"desktop_client_required","message":"nope"}}'
    assert client._classify(403, {"error": {"code": "desktop_client_required",
                                           "message": "nope"}},
                            conv_body)[0] == "conversation"
    rate_body = '{"type":"error","error":{"type":"rate_limit_error","code":"model_rate_limited","message":"slow down"}}'
    assert client._classify(429, {"error": {"type": "rate_limit_error",
                                           "code": "model_rate_limited",
                                           "message": "slow down"}},
                            rate_body)[0] == "rate_limit"


def _setup_stream(monkeypatch, fake_stream):
    harness = TestGatewayStream()
    harness._prepare(monkeypatch, [])
    monkeypatch.setattr(client, "stream_messages", fake_stream)
    forced = []
    sleeps = []
    resets = []
    real_sleep = asyncio.sleep
    monkeypatch.setattr(gateway, "_force_refresh",
                        lambda *a, **kw: forced.append(1) or {})
    monkeypatch.setattr(client, "close_pool",
                        lambda: resets.append(1))
    monkeypatch.setattr(gateway.asyncio, "sleep",
                        lambda s: sleeps.append(s) or real_sleep(0))

    async def run():
        resp = await gateway._stream({"model": "free", "stream": True},
                                     _request(), "chat")
        return b"".join([c async for c in resp.body_iterator]).decode("utf-8")

    return asyncio.run(run()), forced, sleeps, resets


def test_waf_stream_recovers_on_one_reconnect(monkeypatch):
    """生产 `_stream`：WAF 403 后退避重连一次，第二次成功则客户端无感。"""
    calls = []

    async def flaky_stream(payload, token, jwk, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise _waf_error()
        yield ("content_block_delta",
               {"delta": {"type": "text_delta", "text": "你好"}})

    text, forced, sleeps, resets = _setup_stream(monkeypatch, flaky_stream)
    assert forced == []
    assert calls == [1, 1]
    assert sleeps == [1.5], sleeps
    assert resets == [1], resets
    assert '"content": "你好"' in text or '"text_delta"' in text
    assert "error" not in text
    assert "data: [DONE]" in text


def test_waf_stream_persistent_failure_emits_clean_error(monkeypatch):
    """生产 `_stream`：连续 WAF 403 不再续签、不再透传 HTML。"""
    calls = []

    async def always_waf(payload, token, jwk, **kw):
        calls.append(1)
        raise _waf_error()
        yield  # pragma: no cover

    text, forced, sleeps, resets = _setup_stream(monkeypatch, always_waf)
    assert forced == []
    assert calls == [1, 1, 1]
    assert sleeps == [1.5, 1.5]
    assert resets == [1, 1], resets
    assert "<!DOCTYPE" not in text
    errors = [json.loads(line[6:]) for line in text.splitlines()
              if line.startswith("data: ") and line[6:].startswith("{")
              and "error" in json.loads(line[6:])]
    assert errors, text
    assert errors[0]["error"]["code"] == "upstream_waf_blocked", errors[0]
    assert "cloudflare" in errors[0]["error"]["message"].lower(), errors[0]
