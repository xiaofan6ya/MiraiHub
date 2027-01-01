"""issue #225 会话被撤（Session has been revoked）修复回归。

覆盖三处根因：
1. `converter.CredentialManager._refresh` 刷新 token 后必须保留 `device` /
   `deviceId` / `deviceName` / `qimei36` / `umid` / `deviceSource`，且 `AccountSession`
   再次构造不会重新随机生成新设备号。
2. 手机号 auth-v2 登录 `GET /auth-v2/realms/copilot/signin/phone/login` 带
   `device=True`（发 `X-Device-Id`）；入库时档案与 JWT `device_id` 对齐。
3. `session_presence`：
   - `heartbeat` 请求头不带 `X-Device-Id` / `X-Channel-Device-Id` / `X-Device-Name`
     / `X-Device-Token`（官方白名单只有 report / auth/state / signin login）；
   - `report` 带 `X-Device-Id` 且取 JWT `device_id` 优先；
   - 心跳池在 report 或 heartbeat 401 后停表该号（同 token 不再撞上游）；
   - 同设备指纹只换 AT 时不重复 report。
"""
from __future__ import annotations

import base64
import json
import time

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


_DEV_A = "3829cac5-5a28-4211-8d5d-f6558a44000d"
_DEV_B = "aaaaaaaa-1111-4222-8333-444444444444"


def _jwt(payload: dict) -> str:
    def enc(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc(payload)}.sig"


@pytest.fixture()
def sqlite_env(tmp_path, monkeypatch):
    from admin.models import Base

    db_file = tmp_path / "revoke_fix.db"
    engine = create_engine(f"sqlite:///{db_file}",
                           connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("admin.db.SessionLocal", factory)
    monkeypatch.setattr("admin.db.SchedulerSessionLocal", factory)
    yield engine, factory
    engine.dispose()


def _sample_doc(device_id: str = _DEV_A) -> dict:
    now_ms = int(time.time() * 1000)
    return {
        "account": {"uid": "u-734", "nickname": "xiaofan"},
        "auth": {
            "accessToken": _jwt({"sub": "u-734", "device_id": device_id,
                                 "iat": now_ms // 1000, "exp": now_ms // 1000 + 3600}),
            "refreshToken": "rt-old",
            "expiresIn": 3600,
            "refreshExpiresIn": 86400,
            "tokenType": "Bearer",
            "domain": "www.workbuddy.cn",
            "device": {"deviceId": device_id, "deviceName": "PC-14IKELV",
                       "qimei36": "q" * 36, "umid": "u" * 32, "source": "generated"},
            "deviceId": device_id,
            "deviceName": "PC-14IKELV",
            "qimei36": "q" * 36,
            "umid": "u" * 32,
            "deviceSource": "generated",
        },
    }


# ---------------------------------------------------------------------------
# 1. refresh 保留设备档案
# ---------------------------------------------------------------------------

def test_refresh_preserves_device_profile(sqlite_env, monkeypatch):
    import converter
    from admin.platform.workbuddy.core.backend import AccountSession
    from admin.platform.workbuddy.core import device_id as dev

    doc = _sample_doc(_DEV_A)
    payload = {
        "accessToken": _jwt({"sub": "u-734", "device_id": _DEV_A}),
        "refreshToken": "rt-new",
        "expiresIn": 2419200, "refreshExpiresIn": 2591999,
        "tokenType": "Bearer",
    }
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"code": 0, "data": payload}))
    orig_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs.pop("trust_env", None)
        return orig_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(converter.httpx, "Client", _mock_client)
    cm = converter.CredentialManager.from_json(json.dumps(doc))
    cm.force_refresh()
    new_auth = cm._session()["auth"]
    assert new_auth["refreshToken"] == "rt-new"
    assert new_auth["deviceId"] == _DEV_A
    assert new_auth["qimei36"] == "q" * 36
    assert new_auth["umid"] == "u" * 32
    assert dev.profile_of(new_auth)["deviceId"] == _DEV_A

    # AccountSession 二次构造不应触发「补齐设备档案」或改 deviceId
    sess = AccountSession(cm.export_json())
    prof = dev.profile_of(sess.cm._session())
    assert prof["deviceId"] == _DEV_A
    assert sess._device_backfilled is False


def test_account_session_no_device_id_jwt_stable_across_refresh(sqlite_env, monkeypatch):
    """auth-v2 短信登录的 JWT 无 device_id claim：刷新后档案里的 deviceId 也不能变。"""
    import converter
    from admin.platform.workbuddy.core.backend import AccountSession
    from admin.platform.workbuddy.core import device_id as dev

    doc = _sample_doc(_DEV_A)
    doc["auth"]["accessToken"] = _jwt({"sub": "u-734"})  # 无 device_id claim
    payload = {
        "accessToken": _jwt({"sub": "u-734"}),
        "refreshToken": "rt-new-2",
        "expiresIn": 2419200, "refreshExpiresIn": 2591999,
    }
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"code": 0, "data": payload}))
    orig_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs.pop("trust_env", None)
        return orig_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(converter.httpx, "Client", _mock_client)
    sess = AccountSession(json.dumps(doc))
    sess.cm.force_refresh()
    prof = dev.profile_of(sess.cm._session())
    assert prof["deviceId"] == _DEV_A


# ---------------------------------------------------------------------------
# 2. auth-v2 /phone/login 带设备头
# ---------------------------------------------------------------------------

def test_signin_v2_phone_login_sends_device_headers(monkeypatch):
    from admin.platform.workbuddy.core import wb_login

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    monkeypatch.setenv("ADMIN_WB_PRESENCE_LOOP", "1")
    monkeypatch.delenv("ADMIN_WB_PRESENCE_STRICT", raising=False)
    monkeypatch.setenv("WB_DEVICE_ID_ENABLED", "1")

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/phone/login"):
            seen["headers"] = dict(req.headers)
            return httpx.Response(200, json={"session_state": "signin-state-xyz"})
        return httpx.Response(200, json={})

    from admin.platform.workbuddy.core import device_id as dev
    dev_id = _DEV_A
    monkeypatch.setattr(dev, "enabled", lambda: True)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sess = wb_login.PhoneLoginSession(sid="test-sid-123", client=client)
    prof = dev.new_profile()
    prof["deviceId"] = dev_id
    sess.device_profile = prof
    ok = wb_login._start_signin_v2_session(sess)
    assert ok is True
    assert sess.signin_state == "signin-state-xyz"
    assert seen["headers"].get("x-device-id") == dev_id
    assert seen["headers"].get("x-channel-device-id") == dev_id


# ---------------------------------------------------------------------------
# 3. 登录入库设备对齐
# ---------------------------------------------------------------------------

def test_login_store_aligns_jwt_device_id(sqlite_env):
    from admin.models import Account
    from admin.platform.workbuddy.routers.login import _align_credential_device

    _, factory = sqlite_env
    db = factory()
    old = _sample_doc(_DEV_A)
    db.add(Account(platform="workbuddy", uid="u-734", name="old",
                   auth_json=json.dumps(old), status="active"))
    db.commit()

    # 场景 A：重登时 sess_profile 与旧档案一致（复用旧设备）
    sess_prof = old["auth"]["device"]
    aligned = json.loads(_align_credential_device(json.dumps(_sample_doc(_DEV_A)),
                                                  "u-734", db, sess_profile=sess_prof))
    assert aligned["auth"]["deviceId"] == _DEV_A
    assert aligned["auth"]["device"]["qimei36"] == "q" * 36

    # 场景 B：JWT device_id 与传入档案不一致 → 以 JWT 为准
    doc_b = _sample_doc(_DEV_B)
    doc_b["auth"]["accessToken"] = _jwt({"sub": "u-734", "device_id": _DEV_B})
    aligned_b = json.loads(_align_credential_device(json.dumps(doc_b), "u-734", db,
                                                    sess_profile=sess_prof))
    assert aligned_b["auth"]["deviceId"] == _DEV_B
    assert aligned_b["auth"]["device"]["deviceId"] == _DEV_B
    db.close()


# ---------------------------------------------------------------------------
# 4. session_presence 头契约与心跳池行为
# ---------------------------------------------------------------------------

def test_heartbeat_headers_have_no_device_fields(monkeypatch):
    from admin.platform.workbuddy.core import session_presence as sp

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    captured = {}

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, **kw):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return httpx.Response(200, json={"data": {"next_heartbeat_seconds": 45}})

    monkeypatch.setattr(sp, "_client", lambda: _FakeClient())
    monkeypatch.setattr(sp, "_device_token_header", lambda: {"X-Device-Token": "tok-xyz"})

    res = sp.heartbeat("https://copilot.tencent.com", "AT-1",
                       domain="www.workbuddy.cn", uid="u-734",
                       auth=_sample_doc(_DEV_A))
    assert res["ok"] and res["next_s"] == 45
    h = {k.lower(): v for k, v in captured["headers"].items()}
    assert h["authorization"] == "Bearer AT-1"
    assert h["x-domain"] == "www.workbuddy.cn"
    for bad in ("x-device-id", "x-channel-device-id", "x-device-name",
                "x-device-token", "x-device-id-list"):
        assert bad not in h, f"heartbeat 不应携带 {bad}"

    # report 必须带 X-Device-Id 且等于 JWT device_id
    res_rep = sp.report("https://copilot.tencent.com", "AT-1",
                        uid="u-734", domain="www.workbuddy.cn",
                        auth=_sample_doc(_DEV_B))
    # _DEV_B 是第二次 report（不同设备指纹）
    assert res_rep["ok"] is True
    h_rep = {k.lower(): v for k, v in captured["headers"].items()}
    assert h_rep["x-device-id"] == _DEV_B
    assert h_rep["x-channel-device-id"] == _DEV_B


def test_pool_stops_on_401_and_resumes_only_after_token_change(monkeypatch):
    from admin.platform.workbuddy.core import session_presence as sp

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    monkeypatch.setenv("ADMIN_WB_PRESENCE_LOOP", "1")
    sp._POOL_STATE.clear()
    sp._reported.clear()
    calls = {"report": 0, "hb": 0}
    hb_status = {"code": 401}

    monkeypatch.setattr(sp, "report", lambda *a, **kw: (
        calls.__setitem__("report", calls["report"] + 1) or {"ok": True, "status": 200}))

    def fake_hb(*a, **kw):
        calls["hb"] += 1
        if hb_status["code"] == 200:
            return {"ok": True, "status": 200, "next_s": 60}
        return {"ok": False, "status": hb_status["code"], "next_s": 30}

    monkeypatch.setattr(sp, "heartbeat", fake_hb)
    doc = _sample_doc(_DEV_A)
    rows = [(734, "u-734", json.dumps(doc))]

    t0 = time.time()
    s1 = sp.pool_tick(now=t0, rows=rows)
    assert s1["heartbeats"] == 1 and calls["hb"] == 1
    # 401 后同 token 多次推进都不再发心跳
    for step in (10, 60, 600):
        sp.pool_tick(now=t0 + step, rows=rows)
    assert calls["hb"] == 1, "401 停表后同 token 不应继续发心跳"

    # 换了新 AT（重登/刷新）→ 自动恢复，且不重复 report（设备指纹未变）
    doc2 = _sample_doc(_DEV_A)
    doc2["auth"]["accessToken"] = _jwt({"sub": "u-734", "device_id": _DEV_A, "jti": "new"})
    hb_status["code"] = 200
    s2 = sp.pool_tick(now=t0 + 610, rows=[(734, "u-734", json.dumps(doc2))])
    assert calls["hb"] == 2
    assert calls["report"] == 1, "同设备同账号只换 token 不应重跑 report"
    assert s2["heartbeats"] == 1
    sp._POOL_STATE.clear()


def test_pool_stops_on_report_401(monkeypatch):
    from admin.platform.workbuddy.core import session_presence as sp

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    sp._POOL_STATE.clear()
    calls = {"hb": 0}
    monkeypatch.setattr(sp, "report", lambda *a, **kw: {"ok": False, "status": 401})
    monkeypatch.setattr(sp, "heartbeat", lambda *a, **kw: (
        calls.__setitem__("hb", calls["hb"] + 1) or {"ok": True, "status": 200}))

    doc = _sample_doc(_DEV_A)
    t0 = time.time()
    sp.pool_tick(now=t0, rows=[(734, "u-734", json.dumps(doc))])
    sp.pool_tick(now=t0 + 30, rows=[(734, "u-734", json.dumps(doc))])
    assert calls["hb"] == 0, "report 401 时不应继续打 heartbeat"
    sp._POOL_STATE.clear()
