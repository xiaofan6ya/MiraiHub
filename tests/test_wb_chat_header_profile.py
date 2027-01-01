"""WorkBuddy 聊天头画像与 session_dead 快速失败回归测试（不碰生产库/网络）。"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from admin.platform.workbuddy.core import upstream_identity as iu
from admin.platform.workbuddy.core import qimei


class FakeSess:
    def __init__(self, doc):
        self._doc = doc

        from converter import CredentialManager
        cm = CredentialManager.__new__(CredentialManager)
        cm._lock = threading.Lock()
        cm._session = lambda: doc
        cm._validate_auth = lambda s: doc["auth"]
        cm._is_expired = lambda: False
        cm._desktop_version = lambda: "5.13.2"
        cm._cn_domain = lambda a: "www.workbuddy.cn"
        cm._apply_device_headers = CredentialManager._apply_device_headers.__get__(cm)
        self.cm = cm

    def get_headers(self, extra=None):
        with self.cm._lock:
            return self.cm._headers_from_current(extra)


class HeaderProfileTest(unittest.TestCase):
    def setUp(self):
        self.doc = {
            "account": {"uid": "u-test-1"},
            "auth": {"accessToken": "tok", "domain": "www.workbuddy.cn"},
        }

    def _build_via_proxy(self):
        from admin.routers import proxy as p
        sess = FakeSess(self.doc)
        extra = p._upstream_extra_headers(None, "conversation", account=None,
                                          conversation="conv-1", turn="turn-1")
        return p._headers_for_attempt(sess, extra)

    def test_legacy_matches_pre_d1e6b45_shape(self):
        env = {"ADMIN_WB_CHAT_HEADER_PROFILE": "legacy"}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("ADMIN_WB_QIMEI_SCOPE", None)
            with patch.object(qimei, "resolve", return_value=""):
                h = self._build_via_proxy()
        self.assertEqual(h.get("X-Private-Data"), "true")
        self.assertEqual(h.get("acp-connection-id"), "conv-1")
        self.assertEqual(h.get("X-Conversation-Message-ID"), "turn-1")
        self.assertEqual(h.get("X-Root-Request-ID"), "turn-1")
        self.assertNotIn("X-Auth-Method", h)
        self.assertNotIn("X-Userinfo", h)
        self.assertNotIn("baggage", h)
        self.assertFalse(any(k.lower().startswith("x-stainless-") for k in h))
        self.assertFalse(any(k.lower().startswith("x-client-") for k in h))

    def test_legacy_keeps_qimei_when_scope_all(self):
        env = {"ADMIN_WB_CHAT_HEADER_PROFILE": "legacy", "ADMIN_WB_QIMEI_SCOPE": "all"}
        with patch.dict(os.environ, env, clear=False):
            with patch.object(qimei, "resolve", return_value="qm36-test"):
                qh = qimei.device_headers("u-test-1")
        self.assertIn("X-Device-Id-List", qh)

    def test_legacy_explicit_qimei_login_still_honored(self):
        env = {"ADMIN_WB_CHAT_HEADER_PROFILE": "legacy", "ADMIN_WB_QIMEI_SCOPE": "login"}
        with patch.dict(os.environ, env, clear=False):
            qh = qimei.device_headers("u-test-1")
        self.assertEqual(qh, {})

    def test_official_profile_keeps_new_headers(self):
        env = {"ADMIN_WB_CHAT_HEADER_PROFILE": "official"}
        with patch.dict(os.environ, env, clear=False):
            h = self._build_via_proxy()
        self.assertEqual(h.get("X-Private-Data"), "false")
        self.assertEqual(h.get("X-Auth-Method"), "bearer")
        self.assertIn("X-Userinfo", h)
        self.assertIn("baggage", h)
        self.assertNotIn("acp-connection-id", h)
        self.assertEqual(h.get("X-Conversation-Message-ID"), h.get("X-Request-ID"))


class SessionDeadFastFailTest(unittest.TestCase):
    def test_source_contains_fast_fail_and_base_exception_log(self):
        import inspect
        from admin.routers import proxy as p
        src = inspect.getsource(p.chat_completions)
        self.assertIn('if kind == "session_dead":', src)
        self.assertIn("session_dead 后无其它立即可用候选", src)
        self.assertIn("except BaseException as exc:", src)
        self.assertIn("[chat-stream] 非普通异常退出", src)


if __name__ == "__main__":
    unittest.main()
