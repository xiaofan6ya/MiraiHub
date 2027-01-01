"""issue #225 追加问题回归（2026-12-31）。

覆盖 v2.2.0 核对出的五个缺口：
1. `KEEPALIVE_ROTATE_MIN_HOURS` 真有消费点：排程距上次轮换不足 12h 只做只读探活，
   不调用 `refresh_credentials`；手动保活仍强制真刷。
2. `schedule_claim.try_claim` 对死主持有的未过期租约立即回收；跨机 / 解析失败保守视为活着。
3. `HeartbeatLoop` 之外有真正运行的心跳池 `start_pool` / `pool_tick` / `stop_pool`，
   且服务启动、关闭钩子都接线。
4. 导入账号（手动添加 / 批量导入 / 重认证）会触发设备会话上报。
5. `converter.py` 全部 `httpx.Client` / `AsyncClient` 显式传 `trust_env`，默认 False。
"""
from __future__ import annotations

import base64
import json
import os
import socket
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


_JWT_DEVICE = "6b29c1a4-2f7e-4c3d-9a1b-0e5d8c7b6a52"


def _jwt(payload: dict) -> str:
    def enc(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc(payload)}.sig"


@pytest.fixture()
def sqlite_env(tmp_path, monkeypatch):
    from admin.models import Base

    db_file = tmp_path / "t225.db"
    engine = create_engine(f"sqlite:///{db_file}",
                           connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("admin.db.SessionLocal", factory)
    monkeypatch.setattr("admin.db.SchedulerSessionLocal", factory)
    yield engine, factory
    engine.dispose()


# ---------------------------------------------------------------------------
# 1. KEEPALIVE_ROTATE_MIN_HOURS 消费点
# ---------------------------------------------------------------------------

def _cred(age_hours: float, *, expires_days: float = 28.0) -> str:
    now = time.time()
    return json.dumps({"auth": {
        "accessToken": _jwt({"iat": int(now - age_hours * 3600),
                             "exp": int(now + expires_days * 86400),
                             "sub": "u-225", "device_id": _JWT_DEVICE}),
        "refreshToken": "rt-225",
        "expiresAt": int(now + expires_days * 86400),
        "lastRefreshTime": int((now - age_hours * 3600) * 1000),
    }})


def test_keepalive_rotation_gate_probe_only_before_12h(sqlite_env, monkeypatch):
    from contextlib import contextmanager

    from admin import maintenance
    from admin import scheduler as sch
    from admin.accounts import credential_refresh as cr
    from admin.models import Account, Schedule

    engine, factory = sqlite_env
    monkeypatch.setattr("admin.config.settings.KEEPALIVE_SPREAD_MINUTES", 0, raising=False)
    monkeypatch.setattr("admin.config.settings.KEEPALIVE_ROTATE_MIN_HOURS", 12, raising=False)

    @contextmanager
    def slot(_a, _db, wait_seconds=30):
        yield None

    monkeypatch.setattr(maintenance, "token_slot", slot)
    monkeypatch.setattr(maintenance, "_reason", lambda _a: None)

    db = factory()
    try:
        fresh = Account(platform="workbuddy", name="fresh", uid="u-fresh",
                        auth_json=_cred(2.0), status="active")
        old = Account(platform="workbuddy", name="old", uid="u-old",
                      auth_json=_cred(15.0), status="active")
        db.add_all([fresh, old])
        db.commit()

        refreshed_ids = []
        probe_ids = []

        def fake_refresh(_db, acc, *, force=False, within_seconds=0.0, **kw):
            refreshed_ids.append((acc.id, force))
            return cr.RefreshOutcome(verdict=cr.VERDICT_ALIVE, rotated=True,
                                     auth_json=acc.auth_json)

        def fake_probe(_db, acc, _auth):
            probe_ids.append(acc.id)
            return cr.RefreshOutcome(verdict=cr.VERDICT_ALIVE, auth_json=acc.auth_json)

        monkeypatch.setattr(cr, "refresh_credentials", fake_refresh)
        monkeypatch.setattr(sch, "_probe_keepalive_readonly", fake_probe)

        sched = Schedule(name="保活", task="keepalive_tokens", enabled=1,
                         interval_minutes=240, platform="workbuddy")
        result = sch.run_keepalive_tokens(db, schedule=sched)
        # 2h 的号只探活不刷 RT；15h 的号正常轮换。
        assert probe_ids == [fresh.id]
        assert refreshed_ids == [(old.id, False)]
        assert result["refreshed"] == 1
        outcomes = {row["account_id"]: row["outcome"] for row in result["accounts"]} \
            if result["accounts"] and "account_id" in result["accounts"][0] else {}
        if outcomes:
            assert outcomes[fresh.id] == "probe_only"

        # 手动保活不受门控限制：两个号都真刷。
        refreshed_ids.clear()
        probe_ids.clear()
        manual = sch.run_keepalive_tokens(db, schedule=None)
        assert probe_ids == []
        assert sorted(i for i, force in refreshed_ids) == sorted([fresh.id, old.id])
        assert all(force for _i, force in refreshed_ids)
        assert manual["refreshed"] == 2
    finally:
        db.close()


def test_probe_session_readonly_never_refreshes_and_classifies(sqlite_env, monkeypatch):
    import httpx

    from admin.accounts import credential_refresh as cr
    from admin.models import Account

    _engine, factory = sqlite_env
    db = factory()
    try:
        acc = Account(platform="workbuddy", name="a", uid="u-ro",
                      auth_json=_cred(2.0), status="active")
        db.add(acc)
        db.commit()

        responses = [
            httpx.Response(200, json={"code": 0, "data": {}}),
            httpx.Response(401, json={"code": 12153, "msg": "Session has been revoked"}),
            httpx.Response(401, text='<html>401 Authorization Required openresty</html>'),
            httpx.Response(429, text='{"code":6004,"msg":"频率限制"}'),
        ]
        sent = []

        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, **kw):
                sent.append((url, kw))
                return responses.pop(0)

        monkeypatch.setattr(httpx, "Client", FakeClient)
        # 若探活函数走了会刷新的路径，force_refresh 会立刻报错。
        monkeypatch.setattr("converter.CredentialManager.force_refresh",
                            lambda self: (_ for _ in ()).throw(AssertionError("只读探活触发刷新")))

        r1 = cr.probe_session_readonly(db, acc)
        r2 = cr.probe_session_readonly(db, acc)
        r3 = cr.probe_session_readonly(db, acc)
        r4 = cr.probe_session_readonly(db, acc)
        assert r1.verdict == cr.VERDICT_ALIVE
        assert r2.verdict == cr.VERDICT_DEAD
        assert r3.verdict == cr.VERDICT_INCONCLUSIVE
        assert r4.verdict == cr.VERDICT_INCONCLUSIVE
        assert len(sent) == 4  # 没有任何一次 /token/refresh
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. schedule_claim 死主回收
# ---------------------------------------------------------------------------

def test_schedule_claim_reclaims_dead_local_owner(sqlite_env):
    from admin.jobs import schedule_claim as sc
    from admin.models import SystemSetting

    _engine, factory = sqlite_env
    key = sc.key_of(225)
    # 找一个几乎不可能存在的 pid
    dead_pid = 99999999
    db = factory()
    try:
        db.add(SystemSetting(key=key, value=json.dumps({
            "owner": f"{dead_pid}-abcdef12:1234", "pid": dead_pid,
            "host": socket.gethostname(),
            "at": time.time(), "expires": time.time() + 7200,
        })))
        db.commit()
    finally:
        db.close()

    claim = sc.try_claim(225, session_factory=factory)
    assert claim is not None, "持有者进程已死亡，租约应立即回收而不是干等 2h"
    try:
        holder = sc.holder_of(claim.value)
        assert holder["pid"] == os.getpid()
        assert holder["host"] == socket.gethostname()
        # 活着的同进程持有者不能被抢
        assert sc.try_claim(225, session_factory=factory) is None
        assert sc.current_holder(225, session_factory=factory)["pid"] == os.getpid()
    finally:
        claim.release()


def test_schedule_claim_conservative_for_remote_or_unparseable(sqlite_env):
    from admin.jobs import schedule_claim as sc
    from admin.models import SystemSetting

    _engine, factory = sqlite_env
    for sid, data in [
        (226, {"owner": "99999999-dead:beef", "host": "another-host.invalid",
               "expires": time.time() + 3600}),
        (227, {"owner": "not-a-pid-owner", "expires": time.time() + 3600}),
        (228, {"expires": time.time() + 3600}),
    ]:
        db = factory()
        try:
            db.add(SystemSetting(key=sc.key_of(sid), value=json.dumps(data)))
            db.commit()
        finally:
            db.close()
        assert sc._owner_alive(json.dumps(data)) is True
        assert sc.try_claim(sid, session_factory=factory) is None


def test_windows_pid_alive_does_not_kill_own_process():
    from admin.jobs import schedule_claim as sc

    # Windows 上 os.kill(pid, 0) 会杀掉本进程；_pid_alive 必须安全返回 True。
    assert sc._pid_alive(os.getpid()) is True
    assert sc._pid_alive(-1) is False


# ---------------------------------------------------------------------------
# 3. 心跳池真正实例化与调度
# ---------------------------------------------------------------------------

def test_presence_pool_ticks_and_uses_jwt_device(sqlite_env, monkeypatch):
    from admin.platform.workbuddy.core import session_presence as sp

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    monkeypatch.setenv("ADMIN_WB_PRESENCE_LOOP", "1")
    calls = {"report": [], "heartbeat": []}

    def fake_report(endpoint, token, *, uid="", domain="", enterprise_id="", auth=None):
        calls["report"].append((token, uid, auth))
        return {"ok": True, "status": 200}

    def fake_hb(endpoint, token, *, domain="", uid="", auth=None):
        calls["heartbeat"].append((token, uid, auth))
        return {"ok": True, "status": 200, "next_s": 120}

    monkeypatch.setattr(sp, "report", fake_report)
    monkeypatch.setattr(sp, "heartbeat", fake_hb)
    sp._POOL_STATE.clear()

    cred = json.loads(_cred(1.0))
    cred["account"] = {"uid": "u-hb", "enterpriseId": ""}
    cred["auth"]["domain"] = "www.workbuddy.cn"
    rows = [(2251, "u-hb", json.dumps(cred))]

    now = time.time()
    s1 = sp.pool_tick(now=now, rows=rows)
    assert s1["reported"] == 1 and s1["heartbeats"] == 1 and s1["failed"] == 0
    # 20 秒后不到 next_s=120，不重发心跳；report 指纹去重也不重发
    s2 = sp.pool_tick(now=now + 20, rows=rows)
    assert s2["reported"] == 0 and s2["heartbeats"] == 0
    # 130 秒后再发一次心跳，但不重复 report（指纹没变）
    s3 = sp.pool_tick(now=now + 130, rows=rows)
    assert s3["reported"] == 0 and s3["heartbeats"] == 1
    assert len(calls["report"]) == 1

    # 对齐客户端 onSession：同一身份只变 token/sessionState → 不重复 report；
    # 设备号或 enterpriseId 变了才重新 report（见 test_issue225_revoke_fix.py）。
    cred2 = json.loads(json.dumps(cred))
    cred2["auth"]["sessionState"] = "new-sess-state"
    s4 = sp.pool_tick(now=now + 131, rows=[(2251, "u-hb", json.dumps(cred2))])
    assert s4["reported"] == 0
    cred3 = json.loads(json.dumps(cred))
    cred3["account"]["enterpriseId"] = "ent-changed"
    s5 = sp.pool_tick(now=now + 132, rows=[(2251, "u-hb", json.dumps(cred3))])
    assert s5["reported"] == 1
    sp._POOL_STATE.clear()


def test_server_hooks_wire_presence_pool():
    from pathlib import Path

    src = Path("admin/server.py").read_text(encoding="utf-8")
    assert "_wb_presence.start_pool()" in src
    assert "_wb_presence.stop_pool(" in src


def test_start_pool_spawns_and_stops(monkeypatch):
    from admin.platform.workbuddy.core import session_presence as sp

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    monkeypatch.setenv("ADMIN_WB_PRESENCE_LOOP", "1")
    sp.stop_pool(timeout=0.2)
    assert sp.start_pool() is True
    assert sp.pool_running() is True
    assert sp.start_pool() is True  # 幂等
    assert sp.stop_pool(timeout=1.0) is True
    assert sp.pool_running() is False


# ---------------------------------------------------------------------------
# 4. 导入账号走设备会话上报
# ---------------------------------------------------------------------------

def test_import_paths_call_presence_report(monkeypatch):
    from pathlib import Path

    src = Path("admin/routers/accounts.py").read_text(encoding="utf-8")
    assert "def _report_wb_session_presence(" in src
    assert src.count("_report_wb_session_presence(") >= 5

    # 直接验证 notify_credential_reported 调到了 report_after_login（带 JWT device_id）
    from admin.platform.workbuddy.core import session_presence as sp

    monkeypatch.setenv("ADMIN_WB_PRESENCE", "1")
    seen = {}

    def fake_report_after_login(credential, account, *, endpoint="", auth=None):
        seen["token"] = credential.get("accessToken")
        seen["uid"] = account.get("uid")
        seen["auth"] = auth
        return {"ok": True, "status": 200}

    monkeypatch.setattr(sp, "report_after_login", fake_report_after_login)
    res = sp.notify_credential_reported(_cred(1.0), {"uid": "u-import"})
    assert res["ok"] is True
    assert seen["uid"] == "u-import"
    from admin.platform.workbuddy.core import device_id as dev

    assert dev.resolve("u-import", seen["auth"]) == _JWT_DEVICE


# ---------------------------------------------------------------------------
# 5. converter.py httpx trust_env
# ---------------------------------------------------------------------------

def test_converter_httpx_clients_pass_trust_env(monkeypatch):
    import inspect
    import re

    import converter

    src = inspect.getsource(converter)
    # 所有直接构造处要么显式写 trust_env=，要么通过 client_options 注入
    lines = [l.strip() for l in src.splitlines() if "httpx.Client(" in l or "httpx.AsyncClient(" in l]
    assert len(lines) == 9
    for line in lines:
        assert "trust_env" in line or "**client_options" in line, line
    assert "_trust_env()" in src

    monkeypatch.delenv("ADMIN_UPSTREAM_TRUST_ENV", raising=False)
    assert converter._trust_env() is False
    monkeypatch.setenv("ADMIN_UPSTREAM_TRUST_ENV", "1")
    assert converter._trust_env() is True
