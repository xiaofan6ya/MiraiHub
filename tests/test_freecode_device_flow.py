# -*- coding: utf-8 -*-
"""FreeCode 设备码授权（2026-12-28 全协议化）与机器身份缓存。

## 钉的是什么

1. **不再手抄授权码**：`start` 必须回 `verification_uri_complete`
   （`…/activate?user_code=XXXX`），面板上直接打开就已填好；
2. **纯协议确认**：本机浏览器里有 freecode.sh 会话时，服务端自己去
   `POST /api/auth/device/approve` 替用户点那一下；读不到会话就如实返回 False，
   由前端回落成「打开网页」—— 不允许静默成功；
3. **轮询不在请求里打上游**：后台线程按上游 `interval` 轮，前端怎么问都是读状态，
   重复轮询拿到的是同一份结果（控制台与公开页可能同时问）；
4. **本机已登录就直接导入**：`prefer_local` 下不该去申请设备码；
5. **机器身份落盘**：冷启动不该再跑 5 个外部进程（实测 17s → 毫秒级）。
"""
from __future__ import annotations

import json
import time

import pytest

from admin.platform.freecode.core import browser, paths, protocol
from admin.platform.freecode.services import accounts as fa
from admin.platform.shared import PlatformRejected

DEVICE = "dc-test-0001"
USER_CODE = "ABCD1234"


@pytest.fixture(autouse=True)
def _clean_pending():
    fa._PENDING.clear()
    yield
    fa._PENDING.clear()


@pytest.fixture
def device_env(monkeypatch):
    """把上游、机器身份、落盘回写全部关在内存里。"""
    monkeypatch.setattr(fa, "installation_id_of",
                        lambda seed="": "h1_test")
    monkeypatch.setattr(fa, "_new_identity", lambda installation_id: "identity")
    monkeypatch.setattr(fa.protocol, "new_private_jwk", lambda: {"kty": "EC",
                                                               "crv": "P-256", "d": "x"})
    monkeypatch.setattr(fa, "_sync_app_session", lambda *a, **kw: None)
    monkeypatch.setattr(fa, "credential_from_local",
                        lambda refresh_token, jwk, **kw: {"refresh_token": refresh_token,
                                                          "dpop_jwk": jwk,
                                                          "installation_id": "h1_test",
                                                          "identity": "identity"})
    monkeypatch.setattr(fa, "adopt_profile", lambda db, account, data=None: account)
    monkeypatch.setattr(fa, "load", lambda account: {})
    monkeypatch.setattr(fa, "save", lambda db, account, data: None)
    # 入库后会顺手拉一次 bootstrap 补昵称/套餐：测试里封掉，别去打真实上游
    monkeypatch.setattr(fa.client, "account_bootstrap", lambda *a, **kw: {})
    # 默认：没有可读的浏览器会话（纯协议确认不可用）
    monkeypatch.setattr(browser, "session_cookie",
                        lambda: {"cookie": "", "reason": "单元测试没有浏览器"})
    return monkeypatch


def _fake_device_code(monkeypatch, **over):
    payload = {
        "device_code": DEVICE,
        "user_code": USER_CODE,
        "verification_uri": "https://freecode.sh/activate",
        "verification_uri_complete": "https://freecode.sh/activate?user_code=" + USER_CODE,
        "expires_in": 900,
        "interval": 5,
    }
    payload.update(over)
    monkeypatch.setattr(fa.client, "device_code", lambda **kw: dict(payload))
    return payload


# ---------------------------------------------------------------------------
# 发起授权
# ---------------------------------------------------------------------------
def test_start_returns_link_with_code_prefilled(device_env):
    """链接里已经带好授权码 —— 用户不用手抄那 8 位。"""
    _fake_device_code(device_env)
    out = fa.start_device_login({"invite_code": "REF2026ABCDE"})
    assert out["user_code"] == USER_CODE
    assert out["device_code"] == DEVICE
    # 码 + 邀请码都在链接里（referral cookie 靠 ref，登录页靠 user_code）
    assert "user_code=" + USER_CODE in out["verification_uri_complete"]
    assert "ref=REF2026ABCDE" in out["verification_uri_complete"]
    assert out["auth_url"] == out["verification_uri_complete"]
    assert out["interval"] == 5 and out["expires_in"] == 900
    assert out["status"] == "pending" and out["via"] == "device"


def test_start_keeps_plain_uri_for_compat(device_env):
    """老字段 `verification_uri` 仍在（脚本/文档里还能用）。"""
    _fake_device_code(device_env)
    out = fa.start_device_login()
    assert out["verification_uri"].startswith("https://freecode.sh/activate")


def test_start_builds_complete_uri_when_upstream_omits_it(device_env):
    """上游只给 verification_uri 时自己拼一个，别让用户回到手抄。"""
    _fake_device_code(device_env, verification_uri_complete="")
    out = fa.start_device_login()
    assert out["verification_uri_complete"] == (
        "https://freecode.sh/activate?user_code=" + USER_CODE)


def test_start_prefers_local_session(device_env):
    """本机客户端已登录：直接导入，不申请设备码（纯协议、0 点击）。"""
    called = {"device": 0}
    device_env.setattr(fa.client, "device_code",
                       lambda **kw: called.__setitem__("device", called["device"] + 1))
    device_env.setattr(fa, "read_local_session",
                       lambda: {"refresh_token": "fc_rt_local", "dpop_jwk": {"kty": "EC"}})
    device_env.setattr(fa, "import_local",
                       lambda db: {"account_id": 7, "created": True, "ok": True})
    out = fa.start_device_login(None, db=object(), prefer_local=True)
    assert called["device"] == 0, "本机已登录还要申请设备码就是白让人等"
    assert out["via"] == "local" and out["status"] == "done"
    assert out["account_id"] == 7 and out["approved"] is True
    # 抽屉拿到 done 之后还会轮询一次：那条本地会话必须能答「入池成功」
    follow = fa.poll_device_login(_FakeDB(), out["device_code"])
    assert follow["ok"] is True and follow["account_id"] == 7


def test_start_falls_back_to_device_when_no_local_session(device_env):
    device_env.setattr(fa, "read_local_session", lambda: None)
    _fake_device_code(device_env)
    out = fa.start_device_login(None, db=object(), prefer_local=True)
    assert out["via"] == "device" and out["device_code"] == DEVICE


def test_browser_mode_never_imports_the_local_session(device_env):
    """默认（mode=browser）不许偷偷把本机登录态导入（2026-12-28 现场回归）。

    用户的抱怨：「点授权登录，跑出来的却是本机那个号，我要去浏览器登录。」
    所以 `prefer_local` 默认必须是 False —— 哪怕本机客户端正登着。
    """
    device_env.setattr(fa, "read_local_session",
                       lambda: {"refresh_token": "fc_rt_local", "dpop_jwk": {"kty": "EC"}})
    imported = {"n": 0}
    device_env.setattr(fa, "import_local",
                       lambda db: imported.__setitem__("n", imported["n"] + 1))
    _fake_device_code(device_env)
    out = fa.start_device_login(None, db=object())
    assert imported["n"] == 0, "点授权登录就该走浏览器，不是导本机"
    assert out["via"] == "device"
    assert out["verification_uri_complete"].endswith("user_code=" + USER_CODE)


# ---------------------------------------------------------------------------
# 纯协议确认
# ---------------------------------------------------------------------------
def test_approve_uses_browser_session(device_env):
    """有浏览器会话就替用户点确认，并记为 approved。"""
    _fake_device_code(device_env)
    fa.start_device_login()
    seen = {}
    device_env.setattr(browser, "session_cookie",
                       lambda: {"cookie": "fc.session_token=abc.def", "source": "edge"})
    device_env.setattr(fa.client, "device_code_status",
                       lambda user_code, *, cookie: seen.update(status_user=user_code,
                                                                cookie=cookie) or {})
    device_env.setattr(fa.client, "approve_device",
                       lambda user_code, *, cookie: seen.update(approved_user=user_code,
                                                                approve_cookie=cookie) or {})
    out = fa.approve_device_login(DEVICE)
    assert out["approved"] is True and out["source"] == "edge"
    assert seen["approved_user"] == USER_CODE
    assert seen["approve_cookie"] == "fc.session_token=abc.def"
    assert fa._PENDING[DEVICE]["approved"] is True


def test_approve_reports_reason_without_session(device_env):
    _fake_device_code(device_env)
    fa.start_device_login()
    out = fa.approve_device_login(DEVICE)
    assert out["approved"] is False
    assert out["reason"]


def test_approve_is_never_silent_about_failure(device_env):
    """上游 403（令牌不是会话）时必须如实失败，不能报成功。"""
    _fake_device_code(device_env)
    fa.start_device_login()
    device_env.setattr(browser, "session_cookie",
                       lambda: {"cookie": "x=1", "source": "chrome"})

    def boom(user_code, *, cookie):
        raise fa.client.UpstreamError("unauthorized", status=403, kind="auth")

    device_env.setattr(fa.client, "approve_device", boom)
    out = fa.approve_device_login(DEVICE)
    assert out["approved"] is False


def test_console_begin_declares_browser_mode():
    """控制台「授权登录」走**授权码 + PKCE**（有回调，不需要确认按钮）。"""
    from admin.platform import auth_flows

    flow = auth_flows.FLOWS["freecode"]
    assert flow["begin"]["path"] == "/api/freecode/oauth/start"
    assert flow["poll"]["path"] == "/api/freecode/oauth/status"
    assert flow["poll"]["query"] == {"state": "session.state"}
    assert auth_flows.method_keys(flow) == ["authorize", "manual", "import"]


def test_pkce_pair_shape():
    """verifier/challenge 必须满足 RFC 7636 的形状（上游严格校验 S256）。"""
    from admin.platform.freecode.core import oauth

    verifier, challenge = oauth.pkce_pair()
    assert 43 <= len(verifier) <= 128
    assert len(challenge) == 43, "base64url(sha256) 去 padding 后正好 43 字符"
    assert all(ch.isalnum() or ch in "-_" for ch in challenge)
    again = oauth.pkce_pair(verifier)[1]
    assert again == challenge, "同一个 verifier 必须算出同一个 challenge"


def test_authorize_url_carries_every_required_param():
    from urllib.parse import parse_qs, urlparse

    from admin.platform.freecode.core import oauth

    url, verifier = oauth.authorize_url("http://127.0.0.1:8790/callback",
                                        state="st-123")
    assert url.startswith("https://auth.freecode.sh/api/auth/oauth2/authorize?")
    query = parse_qs(urlparse(url).query)
    assert query["client_id"] == ["freecode-cli"]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == ["http://127.0.0.1:8790/callback"]
    assert query["state"] == ["st-123"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert "freecode:inference" in query["scope"][0]
    assert query["resource"] == ["https://api.freecode.sh"]
    assert verifier and verifier != query["code_challenge"][0]


def test_issuer_check_accepts_auth_host():
    from admin.platform.freecode.core import oauth

    assert oauth.verify_issuer("https://auth.freecode.sh/api/auth")
    assert oauth.verify_issuer("")
    assert not oauth.verify_issuer("https://evil.example.com/api/auth")


def test_auto_confirm_is_off_by_default():
    """默认必须用**用户自己的浏览器**（open 打开），不许服务端起窗口。

    2026-12-28 现场：把 CDP 自动确认设成默认，用户点了「授权登录」看到的却是
    一个干净的 Edge 窗口（没有他的书签/登录态），当场就问「为什么要唤起浏览器」。
    """
    from admin.platform.freecode.routers import accounts as fc_router

    body = fc_router.DeviceStartBody()
    assert body.mode == "browser"
    assert body.auto_confirm is False


# ---------------------------------------------------------------------------
# CDP 自动确认（「connect and continue」由服务端点掉）
# ---------------------------------------------------------------------------
def test_auto_confirm_is_skipped_without_a_browser(device_env, monkeypatch):
    """本机没有 Chromium 时不许起线程，直接让调用方回落到开网页。"""
    from admin.platform.freecode.core import confirm as confirm_mod

    monkeypatch.setattr(confirm_mod, "find_browser", lambda: "")
    _fake_device_code(device_env)
    fa.start_device_login()
    assert fa.begin_auto_confirm(DEVICE) is False
    assert not fa._PENDING[DEVICE].get("confirm")


def test_auto_confirm_runs_in_background(device_env, monkeypatch):
    """有浏览器就接：起后台线程，状态先落成 starting（HTTP 立刻返回）。"""
    from admin.platform.freecode.core import confirm as confirm_mod

    monkeypatch.setattr(confirm_mod, "find_browser", lambda: "C:/fake/msedge.exe")
    seen = {}

    def fake_confirm(url, *, on_phase=None):
        seen["url"] = url
        if on_phase:
            on_phase("clicked")
        return {"ok": True, "cookie": "fc.session_token=abc.def", "login": False}

    monkeypatch.setattr(confirm_mod, "confirm", fake_confirm)
    approved = {}
    monkeypatch.setattr(fa, "_http_approve",
                        lambda entry, cookie: approved.update(cookie=cookie) or True)
    _fake_device_code(device_env)
    fa.start_device_login()
    assert fa.begin_auto_confirm(DEVICE) is True
    # 线程可能已经跑完（fake 是瞬时的），这里只要求「被接下了」
    assert fa._PENDING[DEVICE]["confirm"] in ("starting", "clicked", "done")
    # 等后台线程跑完（它很短）
    for _ in range(40):
        if fa._PENDING[DEVICE].get("confirm") == "done":
            break
        time.sleep(0.05)
    assert fa._PENDING[DEVICE]["confirm"] == "done"
    assert fa._PENDING[DEVICE]["approved"] is True
    assert approved["cookie"] == "fc.session_token=abc.def"
    assert seen["url"].startswith("https://freecode.sh/activate")
    assert not fa._CONFIRM_BUSY.locked(), "确认线程结束必须放锁，否则下一次永远接不了"


def test_auto_confirm_reports_failure_reason(device_env, monkeypatch):
    from admin.platform.freecode.core import confirm as confirm_mod

    monkeypatch.setattr(confirm_mod, "find_browser", lambda: "C:/fake/msedge.exe")
    monkeypatch.setattr(confirm_mod, "confirm",
                        lambda url, *, on_phase=None: {"ok": False, "reason": "登录超时"})
    _fake_device_code(device_env)
    fa.start_device_login()
    assert fa.begin_auto_confirm(DEVICE) is True
    for _ in range(40):
        if fa._PENDING[DEVICE].get("confirm") == "failed":
            break
        time.sleep(0.05)
    view = fa.login_status(DEVICE)
    assert view["confirm"] == "failed"
    assert view["approve_reason"] == "登录超时"
    assert view["message"], "失败也要给用户一句能看懂的话"


def test_auto_confirm_only_one_at_a_time(device_env, monkeypatch):
    """并发点两次授权：第二次不许再起一个浏览器，交给调用方开网页。"""
    from admin.platform.freecode.core import confirm as confirm_mod

    monkeypatch.setattr(confirm_mod, "find_browser", lambda: "C:/fake/msedge.exe")
    release = {"done": False}

    def slow_confirm(url, *, on_phase=None):
        while not release["done"]:
            time.sleep(0.02)
        return {"ok": False, "reason": "测试"}

    monkeypatch.setattr(confirm_mod, "confirm", slow_confirm)
    _fake_device_code(device_env)
    fa.start_device_login()
    assert fa.begin_auto_confirm(DEVICE) is True
    assert fa.begin_auto_confirm(DEVICE) is False
    release["done"] = True
    for _ in range(40):
        if not fa._CONFIRM_BUSY.locked():
            break
        time.sleep(0.05)
    assert not fa._CONFIRM_BUSY.locked()


def test_status_maps_confirm_phase_to_a_readable_hint(device_env, monkeypatch):
    _fake_device_code(device_env)
    fa.start_device_login()
    fa._update_pending(DEVICE, confirm="login")
    view = fa.login_status(DEVICE)
    assert view["confirm"] == "login"
    assert "登录" in view["message"]


# ---------------------------------------------------------------------------
# 授权码 + PKCE（回环回调）
# ---------------------------------------------------------------------------
def test_code_login_starts_pending(device_env):
    from admin.platform.freecode.services import accounts as fa_mod

    fa_mod._CODE_PENDING.clear()
    started = fa_mod.start_code_login("http://127.0.0.1:8790/callback")
    assert started["flow"] == "code" and started["status"] == "pending"
    assert started["redirect_uri"] == "http://127.0.0.1:8790/callback"
    assert "127.0.0.1%3A8790%2Fcallback" in started["auth_url"]
    view = fa_mod.code_login_status(started["state"])
    assert view["status"] == "pending"
    assert "回调" in view["message"]


def test_code_login_exchanges_and_creates_account(device_env):
    """回调换票 → 建号 → 状态翻 done（同一 state 再来一次是幂等）。"""
    from admin.platform.freecode.services import accounts as fa_mod

    fa_mod._CODE_PENDING.clear()
    started = fa_mod.start_code_login("http://127.0.0.1:8790/callback")
    seen = {}

    def fake_exchange(code, *, redirect_uri, code_verifier, **kw):
        seen.update(code=code, redirect_uri=redirect_uri, verifier=code_verifier)
        return {"refresh_token": "fc_rt_code", "access_token": "at_code",
                "expires_in": 3600, "scope": "openid"}

    device_env.setattr(fa_mod.client, "exchange_authorization_code", fake_exchange)
    db = _FakeDB()
    out = fa_mod.finish_code_login(db, state=started["state"], code="the-code",
                                   iss="https://auth.freecode.sh/api/auth")
    assert out["ok"] is True and out["account_id"] == 11
    assert seen["code"] == "the-code"
    assert seen["redirect_uri"] == "http://127.0.0.1:8790/callback"
    assert seen["verifier"], "必须带 PKCE verifier 去换票"
    view = fa_mod.code_login_status(started["state"], db)
    assert view["status"] == "done" and view["account_id"] == 11

    # 回调可能被浏览器重放（刷新页面）：不许建第二个号
    again = fa_mod.finish_code_login(db, state=started["state"], code="the-code")
    assert again.get("repeat") is True and again["account_id"] == 11
    assert len(db.added) == 1


def test_code_login_rejects_unknown_state_and_bad_issuer(device_env):
    from admin.platform.freecode.services import accounts as fa_mod

    fa_mod._CODE_PENDING.clear()
    assert fa_mod.finish_code_login(_FakeDB(), state="nope", code="x")["ok"] is False
    started = fa_mod.start_code_login("http://127.0.0.1:8790/callback")
    bad = fa_mod.finish_code_login(_FakeDB(), state=started["state"], code="x",
                                   iss="https://evil.example.com")
    assert bad["ok"] is False and "iss" in str(bad.get("reason"))


def test_code_login_reports_exchange_failure(device_env):
    from admin.platform.freecode.services import accounts as fa_mod

    fa_mod._CODE_PENDING.clear()
    started = fa_mod.start_code_login("http://127.0.0.1:8790/callback")

    def boom(code, **kw):
        raise fa_mod.client.UpstreamError("invalid_grant", status=400, kind="request")

    device_env.setattr(fa_mod.client, "exchange_authorization_code", boom)
    out = fa_mod.finish_code_login(_FakeDB(), state=started["state"], code="bad")
    assert out["ok"] is False
    assert fa_mod.code_login_status(started["state"])["status"] == "failed"


def test_callback_page_escapes_message():
    from admin.platform.freecode.routers import accounts as fa_router

    response = fa_router._callback_page(False, "<script>alert(1)</script>")
    page = response.body.decode("utf-8")
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page
    # 统一版式：来自共用渲染器（`admin/platform/callback_page.py`）
    assert 'data-miraihub-callback="v1"' in page
    assert "FreeCode" in page


def test_http_approve_treats_already_approved_as_success(device_env):
    """点完页面之后上游往往已经是 approved：再 approve 会 400，不能算失败。"""
    _fake_device_code(device_env)
    fa.start_device_login()
    entry = fa._PENDING[DEVICE]
    device_env.setattr(fa.client, "device_code_status",
                       lambda user_code, *, cookie: {"status": "approved"})
    device_env.setattr(fa.client, "approve_device",
                       lambda user_code, *, cookie: (_ for _ in ()).throw(
                           AssertionError("已经是 approved 就不该再 POST")))
    assert fa._http_approve(entry, "fc.session_token=abc") is True


# ---------------------------------------------------------------------------
# 轮询 / 落库
# ---------------------------------------------------------------------------
class _FakeQuery:
    def __init__(self, account):
        self.account = account

    def filter(self, *a, **kw):
        return self

    def first(self):
        return self.account


class _FakeDB:
    """够 `_create_from_token` 用：没有同 uid 的号 → 建一条。"""

    def __init__(self):
        self.added = []
        self.commits = 0

    def query(self, *a):
        return _FakeQuery(None)

    def add(self, obj):
        self.added.append(obj)
        obj.id = 11

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass

    def rollback(self):
        pass


def test_poll_is_pending_until_token_then_creates_once(device_env):
    """pending → done 只建一次号；重复轮询返回同一份结果。"""
    _fake_device_code(device_env)
    fa.start_device_login()
    assert fa.poll_device_login(_FakeDB(), DEVICE)["pending"] is True

    # 后台线程拿到票（这里直接落到终态，不真等 5 秒）
    fa._finish(DEVICE, "done", token={"refresh_token": "fc_rt_new",
                                      "access_token": "at", "expires_in": 3600})
    db = _FakeDB()
    first = fa.poll_device_login(db, DEVICE)
    second = fa.poll_device_login(db, DEVICE)
    assert first["ok"] is True and first["account_id"] == 11
    assert second == first
    assert db.commits == 1, "同一枚设备码不能建两次号"
    assert len(db.added) == 1


def test_poll_reports_failed_state(device_env):
    _fake_device_code(device_env)
    fa.start_device_login()
    fa._finish(DEVICE, "failed", error="用户拒绝授权", code="access_denied")
    with pytest.raises(PlatformRejected) as exc:
        fa.poll_device_login(_FakeDB(), DEVICE)
    assert "拒绝" in str(exc.value)


def test_unknown_device_code_is_a_clear_error(device_env):
    with pytest.raises(PlatformRejected) as exc:
        fa.poll_device_login(_FakeDB(), "nope")
    assert str(getattr(exc.value, "code", "")) == "freecode_no_pending"


def test_status_view_carries_links_and_state(device_env):
    _fake_device_code(device_env)
    fa.start_device_login()
    view = fa.login_status(DEVICE)
    assert view["status"] == "pending"
    assert view["user_code"] == USER_CODE
    assert view["auth_url"].endswith("user_code=" + USER_CODE)
    assert view["interval"] == 5


def test_status_view_of_done_session_exposes_account(device_env):
    _fake_device_code(device_env)
    fa.start_device_login()
    fa._finish(DEVICE, "done", token={"refresh_token": "fc_rt_done",
                                      "access_token": "at", "expires_in": 3600})
    view = fa.login_status(DEVICE, _FakeDB())
    assert view["status"] == "done"
    assert view["account_id"] == 11


def test_cancel_marks_session_failed(device_env):
    _fake_device_code(device_env)
    fa.start_device_login()
    assert fa.cancel_device_login(DEVICE) is True
    assert fa._PENDING[DEVICE]["status"] == "failed"
    assert fa.cancel_device_login("missing") is False


def test_pending_store_is_bounded(device_env):
    """长时间开着页面也不能把内存堆起来（只留最近 20 条）。"""
    for index in range(25):
        fa._store_pending("dc-%02d" % index, {"created": time.time() - index,
                                              "status": "failed",
                                              "finished_at": time.time()})
    assert len(fa._PENDING) <= 20


# ---------------------------------------------------------------------------
# 机器身份落盘
# ---------------------------------------------------------------------------
def test_identity_matches_client_normalization():
    """身份必须按客户端的 `M3e/D3e/Ile/ii` 归一，否则指纹对不上。

    2026-12-28 现场：我们以前把 `system_shape` 算成 `cpu.brand`，
    `nodeVersion` 写死 v22.20.0（客户端是 v24.22.0），serial 也没过滤占位串，
    于是上游看到的是「另一台设备」—— 这正是 `desktop_client_required` 的成因之一。
    """
    from admin.platform.freecode.core import protocol

    raw = {
        "machineId": "  GUID-1  ",
        "system": {"manufacturer": "ACME", "model": "X1",
                   "serial": "System Serial Number",
                   "uuid": "03000200-0400-0500-0006-000700080009"},
        "cpu": {"manufacturer": "Intel", "brand": "i9", "cores": "8",
                "physicalCores": 8},
        "os": {"platform": "win32", "distro": "Windows_NT 10", "arch": "x64",
               "hostname": "host-a"},
        "runtime": {"nodeVersion": "v24.22.0", "platform": "win32", "arch": "x64",
                    "shell": "cmd.exe", "cpuCount": 8, "memoryBucketGiB": 32},
        "network": {"macAddresses": ["AA:BB:CC:DD:EE:FF", "00:00:00:00:00:00"],
                    "interfaceCount": 2},
    }
    norm = protocol.normalize_snapshot(raw)
    assert norm["machineId"] == "GUID-1"
    assert norm["system"]["serial"] == "", "占位序列号必须被清掉"
    assert norm["system"]["uuid"] == "", "一眼假的 UUID 必须被清掉"
    assert norm["cpu"] == {"manufacturer": "Intel", "brand": "i9",
                           "cores": 8, "physicalCores": 8}
    assert norm["network"]["macAddresses"] == ["AA:BB:CC:DD:EE:FF"], "全零 MAC 要剔除"
    assert norm["runtime"]["nodeVersion"] == "v24.22.0"


def test_system_shape_hashes_the_whole_cpu_object():
    """`system_shape` 用的是 cpu **整个对象**（客户端 `QC({... cpu: t.cpu})`）。"""
    from admin.platform.freecode.core import protocol

    base = {
        "machineId": "g", "system": {"manufacturer": "m", "model": "x",
                                     "serial": "", "uuid": ""},
        "cpu": {"manufacturer": "Intel", "brand": "i9", "cores": 8, "physicalCores": 8},
        "os": {"platform": "win32", "distro": "d", "arch": "x64", "hostname": "h"},
        "runtime": {"nodeVersion": "v24.22.0", "platform": "win32", "arch": "x64",
                    "shell": "cmd.exe", "cpuCount": 8, "memoryBucketGiB": 32},
        "network": {"macAddresses": [], "interfaceCount": 0},
    }
    same_brand = {**base, "cpu": {**base["cpu"], "cores": 4, "physicalCores": 4}}
    a = protocol.normalize_snapshot(base)
    b = protocol.normalize_snapshot(same_brand)
    shape_a = protocol.stable_json({"cpu": a["cpu"]})
    shape_b = protocol.stable_json({"cpu": b["cpu"]})
    assert shape_a != shape_b, "核数变了指纹就该变（只取 brand 会漏掉这个区别）"


def test_identity_is_cached_on_disk(tmp_path, monkeypatch):
    cache = tmp_path / "identity.json"
    monkeypatch.setattr(paths, "identity_cache_file", lambda: cache)
    # 生产上可能放着「客户端真身」覆盖文件；这里要测的是**重算+落盘**，先关掉它
    monkeypatch.setattr(protocol, "_read_identity_override", lambda: "")
    snapshot = {
        "machineId": "guid-1",
        "system": {"manufacturer": "ACME", "model": "X1", "serial": "S1", "uuid": "U1"},
        "cpu": {"manufacturer": "Intel", "brand": "i9", "cores": 8, "physicalCores": 8},
        "os": {"platform": "win32", "distro": "Windows_NT 10", "arch": "x64",
               "hostname": "host-a"},
        "runtime": {"memoryBucketGiB": 32},
        "network": {"macAddresses": ["aa:bb:cc:dd:ee:ff"], "interfaceCount": 1},
    }
    monkeypatch.setattr(protocol, "machine_snapshot", lambda: snapshot)
    protocol.reset_identity_cache()
    first = protocol.machine_identity(refresh=True)
    assert cache.is_file()
    assert json.loads(cache.read_text(encoding="utf-8"))["identity"] == first

    # 换一个进程（清内存缓存）→ 直接读盘，**不再探测硬件**
    protocol.reset_identity_cache()

    def _no_probe():
        raise AssertionError("落盘之后冷启动不该再探测硬件")

    monkeypatch.setattr(protocol, "machine_snapshot", _no_probe)
    assert protocol.machine_identity() == first


def test_corrupted_identity_cache_is_recomputed(tmp_path, monkeypatch):
    cache = tmp_path / "identity.json"
    monkeypatch.setattr(protocol, "_read_identity_override", lambda: "")
    cache.write_text('{"identity": "not-a-real-identity", "at": 1}', encoding="utf-8")
    monkeypatch.setattr(paths, "identity_cache_file", lambda: cache)
    monkeypatch.setattr(protocol, "machine_snapshot", lambda: {
        "machineId": "guid-2",
        "system": {"manufacturer": "ACME", "model": "X1", "serial": "S1", "uuid": "U1"},
        "cpu": {"manufacturer": "Intel", "brand": "i9", "cores": 8, "physicalCores": 8},
        "os": {"platform": "win32", "distro": "Windows_NT 10", "arch": "x64",
               "hostname": "host-b"},
        "runtime": {"memoryBucketGiB": 16},
        "network": {"macAddresses": [], "interfaceCount": 0},
    })
    protocol.reset_identity_cache()
    value = protocol.machine_identity()
    assert value and value != "not-a-real-identity"
    assert json.loads(cache.read_text(encoding="utf-8"))["identity"] == value
