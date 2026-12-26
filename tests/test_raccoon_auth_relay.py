"""小浣熊「官方授权接力」回归测试（2026-12-26）。

## 锁的是什么

旧实现是**被动**接力：扫码成功后先探目录，只有恰好命中 `200901` 才补
`iam/confirm`。两个真实失败面：

  ① 上游换个判据（403 / 空目录 / 别的业务码）→ 接力完全不触发，直接 failed；
  ② 补了确认仍不可用 → 也判 failed，而凭证其实**是有效的**（有合法 sub/exp）。

用户看到的是「扫码成功但授权不可用」，扫一次白费。

现在照 WorkBuddy / Bohrium 的官方接力形态：
  * 扫码成功后**总是**先补一次 iam/confirm（幂等，好票返回 code:0）；
  * 凭证结构合法就**入库**，验活失败只降级成 done + warning；
  * 只有「没 token / 没有 sub / 入库失败」才判 failed。
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault(
    "ADMIN_DATABASE_URL",
    "sqlite:///" + str(Path(os.environ.get("TEMP", "/tmp"))
                       / "raccoon_relay_test.db"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.raccoon.core import client  # noqa: E402
from admin.platform.raccoon.services import webauth  # noqa: E402


def _fake_jwt(sub: str = "pu-test-1234", exp: int = 1800000000) -> str:
    """构造一个结构合法（三段、payload 可解）的假 IAM token。"""
    import base64

    def b64(obj) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return "%s.%s.%s" % (
        b64({"alg": "HS256", "typ": "JWT"}),
        b64({"iss": "xiaohuanxiong.com/iam", "sub": sub, "exp": exp}),
        "sig")


class _Sess(dict):
    """最小会话对象：真实会话就是 dict（`_sessions[auth_id]`）。

    继承 dict 而不是手写代理 —— 生产代码会对它做 `get` / `[]=` / `pop` /
    `update`，用 dict 才与线上语义一致（手写代理会漏方法，测试假阳性）。
    """

    def __init__(self):
        super().__init__({
            "auth_id": "t1", "qrcode_code": "qr-x", "qr_value": "v",
            "qr_image": "/api/raccoon/auth/qr.svg?auth_id=t1",
            "created_at": 0, "expires_at": 10 ** 12, "poll_interval": 2,
            "status": "pending", "account": None,
        })


def _run_poll(token: str, *, confirm_ret: bool = True,
              models: list | None = None,
              models_exc: Exception | None = None,
              import_exc: Exception | None = None):
    """跑一次 webauth.poll 的成功分支，返回 (公开结果, sess, 调用记录)。"""
    sess = _Sess()
    calls = {"confirm": 0, "fetch": 0, "import": 0}

    def fake_iam_request(method, path, body=None):
        if path.endswith("/qrcode/login"):
            return {"status": "success", "access_token": token}
        return {}

    def fake_confirm(tok):
        calls["confirm"] += 1
        return confirm_ret

    def fake_fetch(tok, realm, account_id):
        calls["fetch"] += 1
        if models_exc is not None:
            raise models_exc
        return models if models is not None else [{"name": "m1"}]

    def fake_import(db, record):
        calls["import"] += 1
        if import_exc is not None:
            raise import_exc
        return (object(), True)

    fake_mod = mock.MagicMock()
    fake_mod.import_record = fake_import

    with mock.patch.object(webauth, "_iam_request", fake_iam_request), \
         mock.patch.object(webauth, "iam_confirm", fake_confirm), \
         mock.patch.object(webauth, "_sessions", {"t1": sess}), \
         mock.patch.object(client, "fetch_models", fake_fetch), \
         mock.patch("admin.platform.raccoon.services.accounts.import_record",
                    fake_import):
        out = webauth.poll(mock.MagicMock(), "t1")
    return out, sess, calls


class IamConfirmAlwaysCalledTests(unittest.TestCase):
    def test_confirm_called_even_when_directory_works(self):
        """目录一次就通，也**必须**先补确认（旧实现会跳过这一步）。"""
        out, sess, calls = _run_poll(_fake_jwt())
        self.assertEqual(calls["confirm"], 1,
                         "扫码成功后必须无条件补 iam/confirm")
        self.assertEqual(out["status"], "done")

    def test_confirm_called_before_directory_probe(self):
        """顺序：先确认、再验活。顺序反了就等于仍在被动补救。"""
        order = []
        sess = _Sess()

        def fake_iam_request(method, path, body=None):
            return {"status": "success", "access_token": _fake_jwt()}

        def fake_confirm(tok):
            order.append("confirm")
            return True

        def fake_fetch(tok, realm, account_id):
            order.append("fetch")
            return [{"name": "m1"}]

        with mock.patch.object(webauth, "_iam_request", fake_iam_request), \
             mock.patch.object(webauth, "iam_confirm", fake_confirm), \
             mock.patch.object(webauth, "_sessions", {"t1": sess}), \
             mock.patch.object(client, "fetch_models", fake_fetch), \
             mock.patch("admin.platform.raccoon.services.accounts.import_record",
                        lambda db, r: (object(), True)):
            webauth.poll(mock.MagicMock(), "t1")
        self.assertEqual(order, ["confirm", "fetch"])


class DegradeInsteadOfFailTests(unittest.TestCase):
    def test_directory_failure_still_stores_credential(self):
        """验活失败不再判 failed：凭证入库，status=done + warning。"""
        exc = client.UpstreamError("目录炸了", kind="upstream", status=500)
        out, sess, calls = _run_poll(_fake_jwt(), models_exc=exc)
        self.assertEqual(calls["import"], 1, "凭证必须仍然入库")
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["done"])
        self.assertTrue(out.get("warning"), "降级必须带 warning 说明")
        self.assertFalse(out.get("confirm_required"))

    def test_confirm_rejected_but_valid_token_still_stored(self):
        """确认被拒（confirm=False）但 token 结构合法 → 仍然入库。"""
        exc = client.UpstreamError("会话不可用", kind="confirm", status=400)
        out, sess, calls = _run_poll(_fake_jwt(), confirm_ret=False,
                                     models_exc=exc)
        self.assertEqual(calls["import"], 1)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out.get("warning"))

    def test_ok_path_has_no_warning(self):
        out, sess, calls = _run_poll(_fake_jwt(), models=[{"name": "m1"}])
        self.assertEqual(out["status"], "done")
        self.assertIsNone(out.get("warning"))


class StillFailsWhenTrulyBrokenTests(unittest.TestCase):
    def test_no_sub_in_token_is_failed(self):
        """结构不合法（没有 sub）必须判 failed —— 那是真的没凭证。"""
        bad = "aaa.bbb.ccc"      # payload 不可解 → 无 sub
        out, sess, calls = _run_poll(bad)
        self.assertEqual(out["status"], "failed")
        self.assertEqual(calls["import"], 0, "无 sub 时不该入库")

    def test_missing_access_token_is_failed(self):
        sess = _Sess()

        def fake_iam_request(method, path, body=None):
            return {"status": "success"}      # 没有 access_token

        with mock.patch.object(webauth, "_iam_request", fake_iam_request), \
             mock.patch.object(webauth, "iam_confirm", lambda t: True), \
             mock.patch.object(webauth, "_sessions", {"t1": sess}):
            out = webauth.poll(mock.MagicMock(), "t1")
        self.assertEqual(out["status"], "failed")

    def test_import_error_is_failed(self):
        out, sess, calls = _run_poll(
            _fake_jwt(), import_exc=ValueError("uid 不一致"))
        self.assertEqual(out["status"], "failed")
        self.assertIn("入库失败", str(out.get("error") or ""))


class PublicAuthSurfaceTests(unittest.TestCase):
    """聚合层：done + warning 必须透出，且不能被判成 failed。"""

    def test_public_auth_passes_through_warning(self):
        from admin.platform.raccoon import public_auth

        fake = {"status": "done", "done": True,
                "account": {"uid": "u1", "name": "小浣熊 1234"},
                "warning": "已入库但暂时不能列目录"}
        with mock.patch.object(public_auth.webauth, "poll", return_value=fake), \
             mock.patch.object(public_auth, "_sanitize_and_consume",
                               lambda *a, **k: None):
            out = public_auth.poll("s1", mock.MagicMock(), {"data": {"inner": "t1"}})
        self.assertEqual(out["status"], "done")
        self.assertTrue(out.get("degraded"))
        self.assertIn("入库", out.get("warning") or "")

    def test_public_auth_confirm_without_done_is_failure(self):
        from admin.platform.raccoon import public_auth

        fake = {"status": "failed", "done": False, "confirm_required": True}
        with mock.patch.object(public_auth.webauth, "poll", return_value=fake):
            out = public_auth.poll("s1", mock.MagicMock(), {"data": {"inner": "t1"}})
        self.assertEqual(out["status"], "failed")


class SeamlessFlowTests(unittest.TestCase):
    """「无感」判据：手机确认后，控制台**下一次轮询**就该拿到 done。

    前端（`AddAccountDrawer`）在抽屉打开时就 `onBeginAuth()`，随后每
    `poll_interval` 秒调一次 `pollAuthOnce()`；一旦 `authStateOf()` 判出
    `authorized` 就自动关抽屉并刷新账号列表。所以「无感」= 服务端
    **第一次**返回 done 时就带上完整结论，不能让用户回电脑再点一次。
    """

    def test_single_poll_returns_done_with_account(self):
        """一次 poll 直接 done，且 account 里有 uid/name（前端据此判已授权）。"""
        out, sess, calls = _run_poll(_fake_jwt(sub="pu-abc12345"))
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["done"])
        acct = out.get("account") or {}
        self.assertEqual(acct.get("uid"), "pu-abc12345")
        self.assertTrue(acct.get("name"), "done 时必须带账号名，前端用它显示")

    def test_done_payload_satisfies_frontend_authorized_rule(self):
        """复刻前端 `authStateOf`：`done` 或 accountId 任一成立即 authorized。"""
        out, sess, calls = _run_poll(_fake_jwt())
        raw_status = str(out.get("status") or "").lower()
        account_id = int((out.get("account") or {}).get("id") or 0)
        authorized = (raw_status in ("authorized", "done", "success",
                                     "completed") or bool(account_id))
        self.assertTrue(authorized,
                        "前端必须能从 poll 结果判出 authorized（否则抽屉不关）")

    def test_degraded_still_returns_done_so_frontend_closes(self):
        """降级也必须 done —— 否则前端停在等待态、用户以为没成功。"""
        exc = client.UpstreamError("目录暂不可用", kind="upstream", status=500)
        out, sess, calls = _run_poll(_fake_jwt(), models_exc=exc)
        raw_status = str(out.get("status") or "").lower()
        self.assertIn(raw_status, ("done", "authorized", "success", "completed"))
        self.assertTrue(out.get("warning"), "降级要说明原因，但不该拦着前端收尾")

    def test_second_poll_is_idempotent_done(self):
        """已经 done 的会话再 poll 仍返回 done（前端可能多轮询一次）。"""
        sess = _Sess()
        sess["status"] = "done"
        sess["account"] = {"uid": "u1", "name": "小浣熊 0001"}
        with mock.patch.object(webauth, "_sessions", {"t1": sess}):
            out = webauth.poll(mock.MagicMock(), "t1")
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["done"])


class LockNotHeldDuringIOTests(unittest.TestCase):
    """接力过程在网络 IO 期间不能持有全局锁。

    旧实现从 `with _lock:` 一路包住 confirm + 目录 + 入库；后果是多个授权
    会话互相串行，且 `cancel` / `begin` 也因为抢不到锁而「点了没反应」。
    """

    def test_lock_is_released_during_relay(self):
        """在一次 poll 的接力过程中，另一个线程必须能拿到锁。"""
        import threading
        import time as _time

        sess = _Sess()
        acquired = {"ok": False}

        def fake_iam_request(method, path, body=None):
            if path.endswith("/qrcode/login"):
                return {"status": "success", "access_token": _fake_jwt()}
            return {}

        def slow_confirm(tok):
            # 接力过程中尝试从**另一个线程**拿锁；拿得到就说明没死锁
            def worker():
                got = webauth._lock.acquire(timeout=1.0)
                acquired["ok"] = bool(got)
                if got:
                    webauth._lock.release()

            t = threading.Thread(target=worker)
            t.start()
            t.join()
            return True

        with mock.patch.object(webauth, "_iam_request", fake_iam_request), \
             mock.patch.object(webauth, "iam_confirm", slow_confirm), \
             mock.patch.object(webauth, "_sessions", {"t1": sess}), \
             mock.patch.object(client, "fetch_models",
                               lambda *a, **k: [{"name": "m1"}]), \
             mock.patch("admin.platform.raccoon.services.accounts.import_record",
                        lambda db, r: (object(), True)):
            webauth.poll(mock.MagicMock(), "t1")

        self.assertTrue(acquired["ok"],
                        "接力期间锁被持有 → 其它授权会话/取消操作会被卡住")


if __name__ == "__main__":
    unittest.main()
