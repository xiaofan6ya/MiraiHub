"""conversation id 形态校验（2026-12-29 修 403 `desktop_client_required`）。

## 背景

真实客户端发的 `x-freecode-conversation` 是**引擎的 session id**：

    ses_1a2b3c4d5e6fZx8Qw3RtYuIpO      （ses_ + 26 位 [0-9A-Za-z]）

而下游（ZCode 等）会带各自风格的会话头（`x-session-id: abc123`、
`conversation-id: xyz`、UUID 形态的 `x-conversation-id`）。
**原样透传给上游一律 403 `desktop_client_required`** —— 2026-12-29 实测：

    no header                  -> 200
    x-session-id: abc123       -> 403
    session-id: abc123         -> 403
    conversation-id: xyz       -> 403
    x-conversation-id: <uuid>  -> 403

所以网关必须**先校验**，不合法的丢弃，交给 `client.conversation_for()` 派生。
"""
from __future__ import annotations

import types

import pytest

SES_ID = "ses_1a2b3c4d5e6fZx8Qw3RtYuIpOx"  # ses_ + 26 位 [0-9A-Za-z]


class TestValidConversationId:
    def test_accepts_engine_session_id(self):
        from admin.platform.freecode import gateway

        assert gateway._valid_conversation_id(SES_ID) is True

    def test_rejects_free_text(self):
        from admin.platform.freecode import gateway

        for bad in ("abc123", "xyz", "hello world", "", "ses_short",
                    "ses_" + "x" * 25, "ses_" + "x" * 27):
            assert gateway._valid_conversation_id(bad) is False, bad

    def test_rejects_uuid(self):
        """UUID 形态不是客户端会发的 conversation id。"""
        from admin.platform.freecode import gateway

        assert gateway._valid_conversation_id(
            "8a4555a4-99aa-44c9-ac80-e94def6a4af3") is False

    def test_accepts_msg_id(self):
        from admin.platform.freecode import gateway

        assert gateway._valid_conversation_id("msg_abc123") is True
        assert gateway._valid_conversation_id("msg_a-b_c") is True
        assert gateway._valid_conversation_id("msg_") is False

    def test_rejects_oversized(self):
        from admin.platform.freecode import gateway

        assert gateway._valid_conversation_id("x" * 500) is False


class TestConversationHeaderGuard:
    def _req(self, headers):
        return types.SimpleNamespace(headers=headers)

    def test_passes_through_engine_session_id(self):
        from admin.platform.freecode import gateway

        req = self._req({"x-freecode-conversation": SES_ID})
        assert gateway._conversation_of(req) == SES_ID

    def test_drops_bad_session_id(self):
        """下游发来的 `x-session-id: abc123` 必须被丢弃（否则 403）。"""
        from admin.platform.freecode import gateway

        req = self._req({"x-session-id": "abc123"})
        assert gateway._conversation_of(req) == ""

    def test_drops_uuid_conversation_id(self):
        from admin.platform.freecode import gateway

        req = self._req({"x-conversation-id":
                         "8a4555a4-99aa-44c9-ac80-e94def6a4af3"})
        assert gateway._conversation_of(req) == ""

    def test_prefers_x_freecode_conversation(self):
        """`x-freecode-conversation` 排在最前，且合法就用它。"""
        from admin.platform.freecode import gateway

        req = self._req({"x-freecode-conversation": SES_ID,
                         "x-session-id": "abc123"})
        assert gateway._conversation_of(req) == SES_ID

    def test_falls_through_to_later_valid_header(self):
        """第一个候选非法 → 继续看后面的候选（不能因为第一个坏就放弃）。"""
        from admin.platform.freecode import gateway

        req = self._req({"x-freecode-conversation": "bad",
                         "x-session-id": SES_ID})
        assert gateway._conversation_of(req) == SES_ID

    def test_empty_when_no_header(self):
        from admin.platform.freecode import gateway

        assert gateway._conversation_of(self._req({})) == ""
