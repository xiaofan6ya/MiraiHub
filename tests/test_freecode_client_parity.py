# -*- coding: utf-8 -*-
"""FreeCode 客户端行为一致性测试（全 mock，无网络无 DB）。

背景
----
FreeCode 上游会按**风控等级**调整策略。判定依据不只是「这一条请求放不放行」，
还包括**流量在统计维度上的分布**（UA 形态、头集合、conversation id 的格式
分布、是否声明了客户端实际不具备的能力……）。

所以网关发往上游的请求必须与官方桌面客户端 **44.9.3** 的真实行为一致。
本文件把那些「必须一致」的行为锁住，防止后续改动悄悄走形。

覆盖五块：

  1. 能力协商（capabilities）—— gzip / resume v2 的进程级标志
  2. gzip 请求体 —— 只在上游声明支持后才压
  3. resume v2 —— 头与 body 的配套关系（上游校验极严）
  4. account-turn 租约 —— 槽位的申领与释放
  5. 准入协议（inference-progress）与响应信号

参考：``FREECODE-RESUME-V2-20261228.md`` 与
``HANDOVER-freecode-header-realign-20261228.md``。
"""
from __future__ import annotations

import gzip
import json

import pytest

from admin.platform.freecode.core import capabilities, client, protocol
from admin.platform.freecode.core import signals, transport, turns


# ---------------------------------------------------------------------------
# 假上游
# ---------------------------------------------------------------------------
class _Response:
    def __init__(self, status=200, headers=None, content=b""):
        self.status_code = status
        self.headers = headers or {}
        self.content = content
        self.text = content.decode("utf-8", "replace")


@pytest.fixture
def upstream(monkeypatch):
    """拦截 transport.request，记录发出的请求，返回预置响应。"""
    sent = []
    state = {"response": _Response()}

    def _fake(method, url, *, headers=None, content=None, data=None,
              timeout=None, allow_redirects=False):
        sent.append({"method": method, "url": url,
                     "headers": dict(headers or {}), "content": content})
        return state["response"]

    monkeypatch.setattr(transport, "request", _fake)
    monkeypatch.setattr(client.transport, "request", _fake, raising=False)
    return sent, state


@pytest.fixture(autouse=True)
def _reset_caps():
    capabilities.Capabilities.reset()
    yield
    capabilities.Capabilities.reset()


def _body(sent, index=0):
    raw = sent[index]["content"]
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. 能力协商
# ---------------------------------------------------------------------------
class TestCapabilities:
    def test_starts_unsupported(self):
        caps = capabilities.Capabilities
        assert caps.request_gzip() is False
        assert caps.resume_v2() is False

    def test_request_encoding_gzip_enables_gzip_only(self):
        caps = capabilities.Capabilities
        caps.observe({"x-freecode-request-encoding": "gzip"})
        assert caps.request_gzip() is True
        assert caps.resume_v2() is False

    def test_resume_protocol_v2_enables_both(self):
        caps = capabilities.Capabilities
        caps.observe({"x-freecode-resume-protocol": "2"})
        assert caps.resume_v2() is True
        # 客户端的判定：resume v2 蕴含 gzip 支持
        assert caps.request_gzip() is True

    def test_multi_value_encoding(self):
        caps = capabilities.Capabilities
        caps.observe({"x-freecode-request-encoding": "br, gzip, deflate"})
        assert caps.request_gzip() is True

    def test_without_gzip_unsupported(self):
        caps = capabilities.Capabilities
        caps.observe({"x-freecode-request-encoding": "br"})
        assert caps.request_gzip() is False

    def test_header_name_case_insensitive(self):
        caps = capabilities.Capabilities
        caps.observe({"X-Freecode-Resume-Protocol": "2"})
        assert caps.resume_v2() is True

    def test_flags_never_regress(self):
        caps = capabilities.Capabilities
        caps.observe({"x-freecode-resume-protocol": "2"})
        caps.observe({"x-freecode-request-encoding": "br"})
        assert caps.resume_v2() is True
        assert caps.request_gzip() is True


# ---------------------------------------------------------------------------
# 2. gzip 请求体
# ---------------------------------------------------------------------------
class TestGzipBody:
    def test_no_compression_before_negotiation(self):
        payload = {"model": "free",
                   "messages": [{"role": "user", "content": "x" * 4000}]}
        content, headers = client._maybe_gzip(payload, {})
        assert "content-encoding" not in headers
        assert content[:1] == b"{"

    def test_compression_after_negotiation(self):
        capabilities.Capabilities.observe(
            {"x-freecode-request-encoding": "gzip"})
        payload = {"model": "free",
                   "messages": [{"role": "user", "content": "x" * 4000}]}
        content, headers = client._maybe_gzip(payload, {})
        assert headers["content-encoding"] == "gzip"
        assert content[:2] == b"\x1f\x8b"

    def test_small_body_not_compressed(self):
        capabilities.Capabilities.observe(
            {"x-freecode-request-encoding": "gzip"})
        payload = {"model": "free",
                   "messages": [{"role": "user", "content": "短"}]}
        content, headers = client._maybe_gzip(payload, {})
        assert "content-encoding" not in headers

    def test_gzip_level_one_matches_client(self):
        """客户端用 level 1（要快不要最小）。"""
        capabilities.Capabilities.observe(
            {"x-freecode-request-encoding": "gzip"})
        payload = {"model": "free",
                   "messages": [{"role": "user", "content": "x" * 4000}]}
        content, _ = client._maybe_gzip(payload, {})
        raw = json.dumps(payload, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
        assert content == gzip.compress(raw, compresslevel=1)


# ---------------------------------------------------------------------------
# 3. resume v2
# ---------------------------------------------------------------------------
class TestResumeV2:
    """上游对 resume 的校验极严（缺一项就 400），这里锁住头与 body 的配套关系。

    实测矩阵（2026-12-28 服务器）：

    ============================================  ==========================
    形态                                            结果
    ============================================  ==========================
    gzip + attempt + 三头 + progress + turn        200
    缺 inference-progress                          400 headers 错
    缺 resumable / resume-created-at / -id        400 headers 错
    body 与头不配套                                 400 payload 错
    未 gzip + 完整头                                409
    attempt.id 重放                                 409
    ============================================  ==========================
    """

    def test_no_resume_headers_before_negotiation(self, upstream):
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        client.messages({"model": "free", "max_tokens": 8,
                         "messages": [{"role": "user", "content": "好"}]},
                        "tok", protocol.new_private_jwk(),
                        installation_id="h1_x", identity="id")
        headers = sent[0]["headers"]
        assert "x-freecode-resume-id" not in headers
        assert "x-freecode-resumable" not in headers
        assert "freecode_attempt" not in _body(sent)

    def test_resume_headers_only_when_body_compressed(self, upstream):
        """客户端条件：strictPreHeaderProbe = candidateV2 && payload2.compressed。"""
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        capabilities.Capabilities.observe(
            {"x-freecode-resume-protocol": "2"})

        # 小 body → 不压缩 → 不能带 attempt / 三头
        client.messages({"model": "free", "max_tokens": 8,
                         "messages": [{"role": "user", "content": "好"}]},
                        "tok", protocol.new_private_jwk(),
                        installation_id="h1_x", identity="id")
        headers = sent[0]["headers"]
        assert "x-freecode-resume-id" not in headers
        assert "freecode_attempt" not in _body(sent)

    def test_full_resume_shape(self, upstream):
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        capabilities.Capabilities.observe(
            {"x-freecode-resume-protocol": "2"})
        client.messages({"model": "free", "max_tokens": 8,
                         "messages": [{"role": "user",
                                       "content": "好" * 800}]},
                        "tok", protocol.new_private_jwk(),
                        installation_id="h1_x", identity="id")
        headers = sent[0]["headers"]
        payload = _body(sent)
        meta = payload["freecode_attempt"]

        # body 字段
        assert meta["id"]
        assert meta["protocol"] == 2, "protocol 必须是数字 2，字符串会报 payload 错"
        assert isinstance(meta["protocol"], int)
        assert len(str(meta["created_at_ms"])) == 13
        assert list(payload)[-1] == "freecode_attempt"

        # 头
        assert headers["x-freecode-resumable"] == "1"
        assert headers["x-freecode-resume-protocol"] == "2"
        assert headers["x-freecode-resume-id"] == meta["id"]
        assert headers["x-freecode-resume-created-at"] == str(meta["created_at_ms"])
        # 这两个是上游的必需项
        assert headers["x-freecode-inference-progress"] == "1"
        assert headers.get("x-freecode-account-turn")

    def test_attempt_id_is_fresh_per_request(self, upstream):
        """attempt.id 重放会被上游判 409（已提交）。"""
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        capabilities.Capabilities.observe(
            {"x-freecode-resume-protocol": "2"})
        payload = {"model": "free", "max_tokens": 8,
                   "messages": [{"role": "user", "content": "好" * 800}]}
        jwk = protocol.new_private_jwk()
        client.messages(payload, "tok", jwk, installation_id="h1_x",
                        identity="id")
        client.messages(payload, "tok", jwk, installation_id="h1_x",
                        identity="id")
        # sent 里混着槽位释放请求（account-slots/turn），只取推理请求
        infers = [item for item in sent
                  if item["url"].endswith("/inference/v1/messages")]
        assert len(infers) == 2
        first = _body(infers, 0)["freecode_attempt"]["id"]
        second = _body(infers, 1)["freecode_attempt"]["id"]
        assert first != second


# ---------------------------------------------------------------------------
# 4. account-turn 租约
# ---------------------------------------------------------------------------
class TestAccountTurn:
    def test_turn_id_is_uuid_v4(self):
        lease = turns.MANAGER.acquire()
        try:
            assert turns.is_account_turn(lease.slot)
        finally:
            turns.MANAGER.release(lease)

    def test_inference_carries_turn_header(self, upstream):
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        client.messages({"model": "free", "max_tokens": 8,
                         "messages": [{"role": "user", "content": "好"}]},
                        "tok", protocol.new_private_jwk(),
                        installation_id="h1_x", identity="id")
        turn = sent[0]["headers"].get("x-freecode-account-turn")
        assert turn
        assert turns.is_account_turn(turn)

    def test_released_after_request(self, upstream):
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        client.messages({"model": "free", "max_tokens": 8,
                         "messages": [{"role": "user", "content": "好"}]},
                        "tok", protocol.new_private_jwk(),
                        installation_id="h1_x", identity="id")
        assert turns.MANAGER.active_count() == 0
        # 释放动作要打到 account-slots/turn
        assert any("account-slots/turn" in item["url"] for item in sent)


# ---------------------------------------------------------------------------
# 5. 准入协议与响应信号
# ---------------------------------------------------------------------------
class TestAdmissionProtocol:
    def test_strips_header_frame(self):
        raw = (b'{"queued":false}\n{"queued":false}\n'
               b'{"status":200,"headers":[["content-type","application/json"],'
               b'["x-freecode-request-id","mdl_x"]]}\n'
               b'{"id":"msg_1","type":"message"}\n')
        notices, real, body = client.split_progress(raw)
        assert json.loads(body.decode())["id"] == "msg_1"
        assert real["x-freecode-request-id"] == "mdl_x"
        assert notices["queued"] == [False, False]

    def test_empty_body_statuses(self):
        """204/205/304 没有响应体（客户端：new Response(null, …)）。"""
        for status in (204, 205, 304):
            raw = (b'{"status":%d,"headers":[["content-type","text/plain"]]}\n'
                   % status)
            notices, real, body = client.split_progress(raw)
            assert real["status"] == status
            assert body == b""

    def test_fallback_notice(self):
        raw = (b'{"fallback":"rate_limited"}\n'
               b'{"status":200,"headers":[["content-type","application/json"]]}\n'
               b'{}')
        notices, _, _ = client.split_progress(raw)
        assert notices["fallback"] == ["rate_limited"]

    def test_plain_body_passthrough(self):
        raw = b'{"id":"msg_1","type":"message"}'
        notices, real, body = client.split_progress(raw)
        assert body == raw
        assert notices["queued"] == []


class TestResponseSignals:
    def test_extracts_upstream_signals(self):
        sig = signals.extract({
            "x-freecode-request-id": "mdl_1",
            "x-freecode-trace-id": "trc_2",
            "x-should-retry": "false",
            "x-freecode-model-tier": "free",
            "x-freecode-resume-id": "rid",
            "x-freecode-resume-offset": "0",
        })
        assert sig["request_id"] == "mdl_1"
        assert sig["trace_id"] == "trc_2"
        assert sig["should_retry"] == "false"
        assert sig["model_tier"] == "free"
        assert sig["resume_id"] == "rid"

    def test_passthrough_only_three_headers(self):
        """客户端 relay 只透传这三个（runtime.mjs @1759074）。"""
        pt = signals.passthrough({
            "x-freecode-trace-id": "trc_2",
            "x-freecode-request-id": "mdl_1",
            "x-should-retry": "false",
            "x-freecode-model-tier": "free",
        })
        assert set(pt) == {"x-freecode-trace-id",
                           "x-freecode-request-id",
                           "x-should-retry"}

    def test_passthrough_accepts_extract_output(self):
        sig = signals.extract({"x-freecode-request-id": "mdl_1",
                               "x-freecode-trace-id": "trc_2",
                               "x-should-retry": "false"})
        pt = signals.passthrough(sig)
        assert pt["x-freecode-request-id"] == "mdl_1"
        assert len(pt) == 3

    def test_messages_attaches_signals(self, upstream):
        sent, state = upstream
        state["response"] = _Response(
            200, {"content-type": "application/json",
                  "x-freecode-request-id": "mdl_zzz",
                  "x-freecode-trace-id": "trc_yyy",
                  "x-should-retry": "false"},
            json.dumps({"id": "msg_x", "type": "message"}).encode())
        result = client.messages({"model": "free", "max_tokens": 8,
                                  "messages": [{"role": "user",
                                                "content": "好"}]},
                                 "tok", protocol.new_private_jwk(),
                                 installation_id="h1_x", identity="id")
        sig = result.get(client.SIGNALS_KEY)
        assert sig and sig["request_id"] == "mdl_zzz"


# ---------------------------------------------------------------------------
# 6. 会话 id 与 UA
# ---------------------------------------------------------------------------
class TestIdentityShape:
    def test_conversation_id_shape(self):
        """客户端发的是引擎 session id：ses_<12hex><14base62>，不是 UUID。"""
        sid = client._make_session_id(1798430256837)
        assert sid.startswith("ses_")
        assert len(sid) == 30
        assert len(sid[4:16]) == 12
        assert all(c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
                   for c in sid[16:])
        assert sid != client._make_session_id(1798430256837)

    def test_accept_is_always_json(self):
        """客户端 relay 不设 accept，流式也是 application/json。"""
        headers = client._infer_headers(
            "tok", protocol.new_private_jwk(),
            installation_id="h1_x", identity="id",
            conversation_id="ses_abc")
        assert headers["accept"] == "application/json"

    def test_stream_path_also_json_accept(self):
        """_infer_headers 没有 stream 参数 —— 类型层面就不可能写错。"""
        import inspect

        params = inspect.signature(client._infer_headers).parameters
        assert "stream" not in params

    def test_engine_user_agent_on_inference(self):
        headers = protocol.client_headers("h1_x", identity="id")
        assert headers["user-agent"].startswith("opencode/latest/")

    def test_app_user_agent_on_auth_paths(self):
        """非推理路径用客户端自己的 UA。"""
        headers = protocol.client_headers("h1_x", identity="id",
                                          engine_user_agent=False)
        assert headers["user-agent"].startswith("FreeCode/")
