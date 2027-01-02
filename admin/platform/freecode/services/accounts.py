"""freecode 账号服务：凭证存取、续签、本机导入、设备码登录。

## 凭证形状（存 `accounts.auth_json`）

    {
      "refresh_token": "fc_rt_…",        # 唯一长期凭证；每次刷新都会轮换
      "access_token": "eyJ…",            # 短期（expires_in ≈ 3600s），只作缓存
      "expires_at": 1767...,             # access 到期 Unix 秒
      "dpop_jwk": {"kty":"EC","crv":"P-256","x":…,"y":…,"d":…},
      "installation_id": "h1_…",         # x-freecode-installation 头
      "identity": "<base64url>",         # x-freecode-machine-identity 头
      "scope": "openid profile …",
      "issued_at": 1767...
    }

## 为什么每次刷新都要回写客户端 session.json

freecode 的 refresh_token 是**一次性轮换**的：我们刷新拿到新 token 之后，
客户端手里那个就废了 —— 它下次刷新会 401，用户看到「登录已失效」。
所以刷新成功后，只要本机还有 freecode 的登录态（同一个 installation），
就把新 token 用同一把 OSCrypt 密钥加密写回去（先备份 `.bak-miraihub`）。
写不进去只是告警：网关自己能用就行，别因为客户端文件被占用就整条链断掉。
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from admin.models import Account
from admin.platform.shared import PlatformRejected

from ..core import client, endpoints, paths, protocol

logger = logging.getLogger("admin.platform.freecode.accounts")

#: access 到期前多久就续（秒）
REFRESH_AHEAD_SECONDS = 300
#: 续签失败后的退避秒数
REFRESH_FAIL_BACKOFF = 120

_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()
#: 设备码会话（device_code → 状态）。单 worker 部署，进程内即可：
#: 重启丢了重来一次授权就行；多 worker 才会需要跨进程（当前不是）。
_PENDING: dict[str, dict] = {}
#: 设备码最长活多久（上游给 900s，这里是硬上限）
_PENDING_TTL = 900
#: 结束（done/failed）之后再留多久：控制台的 GET 与公开注册页可能同时
#: 轮询同一枚码，谁后到都得拿到同一份结果，而不是「已过期」。
_PENDING_KEEP = 300
_PENDING_LOCK = threading.Lock()
#: 同一时刻只跑一个「CDP 自动确认」（每次要起一个真浏览器，并发会把机器拖死）
_CONFIRM_BUSY = threading.Lock()


def _lock_for(account_id: int) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _locks[account_id] = lock
        return lock


# ---------------------------------------------------------------------------
# 凭证读写
# ---------------------------------------------------------------------------
def load(account: Account) -> dict:
    """读账号凭证。坏 JSON 当空凭证，不炸整条链。"""
    try:
        data = json.loads(account.auth_json or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save(db, account: Account, data: dict) -> None:
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = _utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - 并发写冲突交给上层重读
        db.rollback()
        raise


def _utcnow():
    import datetime

    return datetime.datetime.utcnow()


def expires_at_of(data: dict) -> float:
    try:
        return float(data.get("expires_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def needs_refresh(data: dict, *, ahead: int = REFRESH_AHEAD_SECONDS) -> bool:
    if not data.get("access_token"):
        return True
    return expires_at_of(data) - ahead <= time.time()


def usable(data: dict) -> bool:
    """有没有资格去上游：只要能刷新就算可用（access 过期可以续）。"""
    return bool(data.get("refresh_token") and data.get("dpop_jwk"))


def account_key_of(account: Account) -> str:
    """设备/冷却用的稳定键：同一 installation 视为同一设备。"""
    data = load(account)
    return str(data.get("installation_id") or account.uid or ("acc:%s" % account.id))


def _new_identity(installation_id: str) -> str:
    """按 installation id 派生机器身份（= 一台设备一个身份）。

    客户端的 `x-freecode-machine-identity` 来自**本机硬件**，所以同一台机器
    上的所有账号共享一个身份、不同的机器互不相同。服务端没有真机，于是用
    installation id 作种子确定性派生 —— 语义与客户端一致：
    同 installation → 同身份，不同 installation → 不同身份。

    ⚠️ 旧实现没传 seed，导致**所有账号共用同一个身份**（上游眼里是一台
    机器），与 `core/protocol.py: machine_identity()` 的文档自相矛盾。
    """
    try:
        return protocol.machine_identity(seed=installation_id)
    except Exception:  # noqa: BLE001 - 取不到就留空，头里不带
        logger.warning("FreeCode 机器身份生成失败，本次不带 machine-identity", exc_info=True)
        return ""


# ---------------------------------------------------------------------------
# 续签
# ---------------------------------------------------------------------------
def refresh_account(db, account: Account, *, force: bool = True) -> dict:
    """用 refresh_token 换 access。**不抛**，返回 `{ok, reason, ...}`。

    失败写 `last_err_msg`，并在 `refresh_failed_at` 上做退避；调用方决定
    是继续用旧票还是报错。
    """
    data = load(account)
    if not usable(data):
        return {"ok": False, "reason": "no_credential",
                "error": "账号缺少 refresh_token 或 DPoP 私钥，请重新导入 / 重新授权"}
    if not force and not needs_refresh(data):
        return {"ok": True, "reason": "fresh", "expires_at": expires_at_of(data)}
    lock = _lock_for(int(account.id or 0))
    with lock:
        # 拿锁后重读：并发里可能别人已经续过
        db.refresh(account)
        current = load(account)
        if not force and not needs_refresh(current):
            return {"ok": True, "reason": "fresh", "expires_at": expires_at_of(current)}
        try:
            payload = client.refresh(
                str(current.get("refresh_token") or ""),
                current.get("dpop_jwk") or {},
                installation_id=str(current.get("installation_id") or ""),
                identity=str(current.get("identity") or ""))
        except client.UpstreamError as exc:
            logger.warning("FreeCode 续签失败 acc=%s：%s", account.id, exc.message)
            current["refresh_failed_at"] = time.time()
            current["refresh_err"] = exc.message[:200]
            if exc.kind == "auth":
                current["refresh_dead"] = 1
            try:
                save(db, account, current)
            except Exception:  # noqa: BLE001 - 落库失败不影响返回
                logger.debug("续签失败状态落库失败 acc=%s", account.id, exc_info=True)
            return {"ok": False, "reason": exc.kind, "fatal": exc.kind == "auth",
                    "error": exc.message}
        except Exception as exc:  # noqa: BLE001 - 网络/协议异常一律当失败
            logger.warning("FreeCode 续签异常 acc=%s：%s", account.id, exc, exc_info=True)
            return {"ok": False, "reason": "exception", "error": str(exc)}
        updated = dict(current)
        updated["access_token"] = str(payload.get("access_token") or "")
        new_refresh = str(payload.get("refresh_token") or "")
        if new_refresh:
            updated["refresh_token"] = new_refresh
        try:
            ttl = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            ttl = 3600
        updated["expires_at"] = time.time() + ttl
        updated["issued_at"] = time.time()
        updated.pop("refresh_failed_at", None)
        updated.pop("refresh_err", None)
        updated.pop("refresh_dead", None)
        if payload.get("scope"):
            updated["scope"] = str(payload.get("scope"))
        save(db, account, updated)
        _sync_app_session(updated, previous_refresh=str(current.get("refresh_token") or ""))
        logger.info("FreeCode 续签成功 acc=%s ttl=%ss", account.id, ttl)
        return {"ok": True, "reason": "refreshed", "expires_at": updated["expires_at"]}


def ensure_token(db, account: Account, *, force: bool = False) -> dict:
    """保证 `access_token` 可用；续不上且旧票未过期就沿用旧票。

    旧票真的过期了才抛 401 —— 这一点和 marvis 一致：宁可用快过期的票试一次，
    也别提前把号判死。
    """
    data = load(account)
    if not usable(data):
        raise PlatformRejected(401, "FreeCode 账号缺少登录凭证，请重新导入或扫码授权",
                               kind="auth", code="freecode_no_credential")
    if not force and not needs_refresh(data):
        return data
    if data.get("refresh_dead"):
        raise PlatformRejected(401, "FreeCode 账号的 refresh_token 已失效，请重新登录",
                               kind="auth", code="freecode_refresh_dead")
    result = refresh_account(db, account, force=force)
    data = load(account)
    if result.get("ok"):
        return data
    if expires_at_of(data) > time.time() + 5:
        logger.warning("FreeCode 续签未成功 acc=%s，本次沿用旧票：%s",
                       account.id, result.get("error"))
        return data
    raise PlatformRejected(401, "FreeCode 登录已过期，请重新授权：%s"
                           % (result.get("error") or "续签失败"),
                           kind="auth", code="freecode_refresh_failed")


# ---------------------------------------------------------------------------
# 回写客户端登录态（尽力而为）
# ---------------------------------------------------------------------------
def _sync_app_session(data: dict, previous_refresh: str = "") -> None:
    """把轮换后的 refresh_token 写回 freecode 自己的 session.json。

    **必须先比对**：桌面端自己也会续签并轮换，如果它已经写了更新的 token，
    我们再拿旧值覆盖就会把它踢下线。只有文件里还是「我们刚用过的那一枚」才写回。
    """
    try:
        session_path = paths.session_file()
        if not session_path.exists():
            return
        local_state = paths.local_state_file()
        if not local_state.exists():
            return
        key = protocol.oscrypt_key(local_state.read_text(encoding="utf-8"))
        if not key:
            return
        if previous_refresh:
            current_blob = str((json.loads(session_path.read_text(encoding="utf-8")) or {})
                               .get("protectedSessionToken") or "")
            if current_blob:
                try:
                    plain_now = protocol.oscrypt_decrypt(current_blob, key)
                    if isinstance(plain_now, bytes):
                        plain_now = plain_now.decode("utf-8", "replace")
                    text_now = plain_now[5:] if plain_now.startswith("fcv3:") else plain_now
                    token_now = str((json.loads(text_now) or {}).get("refreshToken") or "")
                except Exception:  # noqa: BLE001 - 解不开就当没变化，照旧写回
                    token_now = ""
                if token_now and token_now != previous_refresh:
                    logger.debug("freecode 客户端已自行轮换令牌，跳过回写以免顶掉它的登录")
                    return
        plain = "fcv3:" + json.dumps({
            "refreshToken": data.get("refresh_token"),
            "dpopPrivateJwk": data.get("dpop_jwk"),
        }, ensure_ascii=False, separators=(",", ":"))
        blob = protocol.oscrypt_encrypt(plain, key)
        raw = json.loads(session_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        raw["protectedSessionToken"] = blob
        backup = session_path.with_suffix(".json.bak-miraihub")
        if not backup.exists():
            backup.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        session_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 客户端文件被动过也不影响网关
        logger.debug("回写 freecode 客户端登录态失败", exc_info=True)


# ---------------------------------------------------------------------------
# 本机导入
# ---------------------------------------------------------------------------
def read_local_session() -> dict | None:
    """读本机 freecode 登录态 → `{refresh_token, dpop_jwk}`；没有返回 None。"""
    session_path = paths.session_file()
    if not session_path.exists():
        return None
    local_state = paths.local_state_file()
    if not local_state.exists():
        return None
    raw = json.loads(session_path.read_text(encoding="utf-8"))
    blob = str((raw or {}).get("protectedSessionToken") or "")
    if not blob:
        return None
    key = protocol.oscrypt_key(local_state.read_text(encoding="utf-8"))
    if not key:
        raise PlatformRejected(400, "读不到 freecode 的 OSCrypt 密钥（Local State 不完整）",
                               code="freecode_no_oskey")
    try:
        plain = protocol.oscrypt_decrypt(blob, key)
    except RuntimeError as exc:
        raise PlatformRejected(400, "freecode 登录态解密失败：%s" % exc,
                               code="freecode_decrypt_failed") from None
    if not plain:
        raise PlatformRejected(400, "freecode 登录态解密失败（密钥不匹配）",
                               code="freecode_decrypt_failed")
    if isinstance(plain, bytes):
        plain = plain.decode("utf-8", "replace")
    text = plain[5:] if plain.startswith("fcv3:") else plain
    try:
        payload = json.loads(text)
    except ValueError:
        raise PlatformRejected(400, "freecode 登录态格式不认识",
                               code="freecode_bad_session") from None
    refresh_token = str((payload or {}).get("refreshToken") or "")
    jwk = (payload or {}).get("dpopPrivateJwk") or {}
    if not refresh_token or not jwk:
        raise PlatformRejected(400, "freecode 登录态里缺 refreshToken / dpopPrivateJwk",
                               code="freecode_bad_session")
    return {"refresh_token": refresh_token, "dpop_jwk": jwk}


def installation_id_of(seed: str = "") -> str:
    """installation id（`x-freecode-installation` 头）。

    ## 客户端的语义

    客户端的 installation id 是**每台机器一个**：安装时生成
    `h1_<64 位小写 hex>`，持久化在 `installation.json` 里，之后不变
    （客户端的校验正则 `INSTALLATION_ID=/^h1_[a-f0-9]{64}$/`）。

    ## 云端为什么要按账号派生

    云端没有「一台机器」的概念 —— 每个 FreeCode 账号背后都是**一台不同的
    桌面机**（导入的登录态来自各自的本机安装；设备码登录也应当像一台新机器）。
    所以这里按账号派生：

      * 同一账号 → 恒得同一个 id（与客户端「安装后不变」一致）；
      * 不同账号 → 互不相同（= 不同设备）。

    ## 为什么不能全服一个

    上游按 `x-freecode-installation` + `x-freecode-machine-identity` 归因设备。
    全服共用一个 id 意味着「几十个号在它眼里是同一台机器」—— 这是
    「一个号出事、整批一起 403」的直接成因（与 `core/protocol.py`
    `machine_identity()` 的文档说的是同一件事）。

    ## 格式

    严格按客户端的 `h1_` + **64 位**小写 hex。旧实现只给 32 位，
    与客户端正则不匹配（上游按格式判断时会当成非法值）。
    """
    try:
        path = paths.installation_file()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            value = str((data or {}).get("installationId") or "")
            if value:
                return value
    except Exception:  # noqa: BLE001 - 缺了就用派生值兜底
        logger.debug("读 freecode installation.json 失败", exc_info=True)
    material = str(seed or "").strip() or "default"
    digest = hashlib.sha256(
        ("miraihub:freecode:%s" % material).encode("utf-8")).hexdigest()
    return "h1_" + digest


def credential_from_local(refresh_token: str, jwk: dict, *,
                          installation_id: str = "") -> dict:
    """组装一份账号凭证。

    ## installation_id 的取值优先级

    1. **显式传入的**（设备码登录时 `pending["installation_id"]` —— 那个 id 在
       `start_device_login` 里生成，并**已经用于** `/api/auth/device/code` 与
       `/api/auth/oauth2/token` 两次请求的头。凭证里必须沿用同一个值，
       否则「设备码阶段用的设备」和「之后推理用的设备」不是同一台，
       上游的设备归因会断裂）。
    2. 客户端真实的 `installation.json`（本机导入场景 —— 客户端用它登录，
       云端也必须用它，才与客户端在这台机器上的身份一致）。
    3. 按 refresh_token 派生（兜底，保证每个账号至少是「一台不同的机器」）。
    """
    install = str(installation_id or "").strip()
    if not install:
        install = installation_id_of(seed=str(refresh_token or ""))
    return {
        "refresh_token": str(refresh_token),
        "dpop_jwk": jwk,
        "installation_id": install,
        "identity": _new_identity(install),
        "issued_at": time.time(),
    }


def profile_uid(profile: dict) -> str:
    """上游账号唯一键：`fc:<profile.id>`。取不到返回空串。"""
    pid = str((profile or {}).get("id") or "").strip()
    return ("fc:" + pid) if pid else ""


def adopt_profile(db, account, data: dict | None = None):
    """用上游 `profile.id` 归并同号多行（同一个号登录两次会产生两行）。

    我们的历史 uid 是 `fc:<refresh_token 的 sha256>` —— 每次设备码授权都会拿到
    新的 refresh_token，于是同一个上游账号被当成新号。这里拿 access token 问一次
    `/api/workspace/profile`，改成稳定的 `fc:<profile.id>`；如果已有同 uid 的行，
    把新凭证并进旧行并删掉新行，返回存活的那一行。拿不到 profile 就原样返回。
    """
    data = data if isinstance(data, dict) and data else load(account)
    token = str(data.get("access_token") or "")
    jwk = data.get("dpop_jwk") or {}
    if not token or not isinstance(jwk, dict) or not jwk:
        return account
    try:
        profile = client.account_profile(
            token, jwk, installation_id=str(data.get("installation_id") or ""),
            identity=str(data.get("identity") or ""))
    except Exception:  # noqa: BLE001 - 归并是锦上添花，不能拖垮导入
        logger.debug("FreeCode 读取 profile 失败 acc=%s", account.id, exc_info=True)
        return account
    uid = profile_uid(profile)
    if not uid or uid == account.uid:
        return account
    other = (db.query(Account)
             .filter(Account.platform == endpoints.PLATFORM, Account.uid == uid,
                     Account.id != account.id)
             .order_by(Account.id.asc()).first())
    if other is not None:
        merged = {**load(other), **data, "refresh_dead": 0}
        save(db, other, merged)
        # **只补空名，不改已有名字**：归并是「同一个号登录了两次」，不是
        # 「给已有账号改名」。以前会拿新行的名字盖上去，用户就莫名看到
        # 「FreeCode」变成「FreeCode（本机）」。
        if not str(other.name or "").strip() and account.name:
            other.name = account.name
        db.delete(account)
        db.commit()
        logger.info("FreeCode 去重：%s 与 %s 是同一个上游账号（%s），保留 %s",
                    account.id, other.id, uid, other.id)
        return other
    old = account.uid
    account.uid = uid
    db.commit()
    logger.info("FreeCode 账号 %s 的 uid 改为上游 profile.id：%s → %s",
                account.id, old, uid)
    return account

#: 各条入库路径建号时用的默认名；用户没改过才允许被上游昵称覆盖
DEFAULT_NAMES = ("", "FreeCode", "FreeCode（本机）")


def rename_from_profile(db, account, profile: dict) -> str:
    """用上游昵称当账号名（只覆盖默认名，用户改过的不动）。

    为什么入库后必须改名：`/workspace/bootstrap` 里有 `name` / `email`，
    而列表页只显示 `name + uid`。不给的话永远是一行「FreeCode + fc:…」，
    几十个号根本分不清谁是谁（2026-12-28 现场）。
    """
    current = str(account.name or "").strip()
    if current not in DEFAULT_NAMES:
        return current
    name = str((profile or {}).get("name") or "").strip()
    if not name:
        email = str((profile or {}).get("email") or "").strip()
        name = email.split("@")[0] if email else ""
    if not name or name == current:
        return current
    account.name = name[:120]
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - 改名失败不影响凭证
        db.rollback()
        logger.debug("FreeCode 账号改名失败 acc=%s", getattr(account, "id", ""),
                     exc_info=True)
        return current
    logger.info("FreeCode 账号 %s 用上游昵称命名：%s", account.id, account.name)
    return account.name


def normalize_web_cookie(value: str) -> str:
    """接受裸 token 或整条 Cookie，统一成 `name=value`。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if "=" not in text:
        return "__Secure-freecode.session_token=" + text
    return text


def save_web_cookie(db, account, value: str) -> dict:
    """校验并保存**网页会话 Cookie**（网页聊天通道的凭证）。"""
    from ..core import webchat

    cookie = normalize_web_cookie(value)
    if not cookie:
        raise PlatformRejected(400, "Cookie 不能为空", code="freecode_web_cookie_empty")
    info = webchat.check_cookie(cookie)
    if not info:
        raise PlatformRejected(400, "会话 Cookie 无效或已过期（请在 freecode.sh 重新登录后复制）",
                               code="freecode_web_cookie_invalid")
    data = load(account)
    data["web_cookie"] = cookie
    data["web_cookie_at"] = time.time()
    if info.get("user"):
        data["web_user"] = info["user"]
    save(db, account, data)
    logger.info("FreeCode 账号 %s 已保存网页会话 Cookie", account.id)
    return {"ok": True, "account_id": account.id,
            "expires_at": info.get("expires_at", ""),
            "user": info.get("user") or {}}


def web_session_of(account) -> dict:
    data = load(account)
    cookie = str(data.get("web_cookie") or "")
    return {"has_cookie": bool(cookie), "saved_at": float(data.get("web_cookie_at") or 0),
            "user": data.get("web_user") or {}}


def sync_profile(db, account, cred: dict | None = None) -> dict:
    """拉一次 `/workspace/bootstrap` 并落进账号：昵称 / 邮箱 / 套餐 / 套餐到期。

    入库（授权码、设备码、本机导入）后立刻调一次，**别等下一次续签** ——
    否则新号在列表里只有一个占位名，用户以为没导入成功。
    失败只是展示信息缺失，不影响凭证与推理。
    """
    data = dict(cred or load(account))
    token = str(data.get("access_token") or "")
    if not token:
        return {}
    try:
        profile = client.account_bootstrap(
            token, data.get("dpop_jwk") or {},
            installation_id=str(data.get("installation_id") or ""),
            identity=str(data.get("identity") or ""))
    except Exception as exc:  # noqa: BLE001 - 昵称/套餐是展示信息，拉不到不影响入库
        logger.debug("FreeCode profile 拉取失败 acc=%s：%s",
                     getattr(account, "id", ""), exc)
        return {}
    if not isinstance(profile, dict) or not profile:
        return {}
    data["profile"] = profile
    data["profile_at"] = time.time()
    save(db, account, data)
    rename_from_profile(db, account, profile)
    return profile


def import_local(db) -> dict:
    """把本机 freecode 的登录态导入成账号（已存在则刷新凭证）。"""
    local = read_local_session()
    if not local:
        raise PlatformRejected(404, "本机没有找到 freecode 登录态（先在客户端登录）",
                               code="freecode_not_logged_in")
    credential = credential_from_local(local["refresh_token"], local["dpop_jwk"])
    uid = "fc:" + hashlib.sha256(credential["refresh_token"].encode()).hexdigest()[:20]
    account = db.query(Account).filter(Account.platform == endpoints.PLATFORM,
                                       Account.uid == uid).first()
    created = account is None
    if created:
        # 名字统一叫 FreeCode：以前叫「FreeCode（本机）」，而 `adopt_profile`
        # 归并同一个号时会把这个名字**盖到已有账号上** —— 用户看到的是
        # 「我的 FreeCode 怎么变成『本机』了」。来源信息在 `installation_id`
        # 与「导入本机」那条入口上，不该写进账号名。
        account = Account(platform=endpoints.PLATFORM, name="FreeCode",
                          uid=uid, status="active",
                          auth_json=json.dumps(credential, ensure_ascii=False))
        db.add(account)
        db.commit()
        db.refresh(account)
    else:
        save(db, account, {**load(account), **credential, "refresh_dead": 0})
    result = refresh_account(db, account, force=True)
    if not result.get("ok"):
        logger.warning("FreeCode 导入后首次续签失败 acc=%s：%s",
                       account.id, result.get("error"))
        # 续签失败也尽量把昵称/套餐补上（用刚导入的 access_token，如果有）
        sync_profile(db, account, credential)
    else:
        account = adopt_profile(db, account)
        sync_profile(db, account)
    return {"account_id": account.id, "created": created, "ok": bool(result.get("ok")),
            "error": result.get("error", "")}


# ---------------------------------------------------------------------------
# 设备码登录（没有本机客户端时用）
# ---------------------------------------------------------------------------
def _with_referral(url: str, code: str) -> str:
    """给授权页 URL 拼上 `ref`，让网页端种下 referral cookie。"""
    if not url or not code:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k != "ref"]
    query.append(("ref", code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def start_device_login(invite=None, *, db=None, prefer_local: bool = False,
                       auto_approve: bool = True) -> dict:
    """发起**浏览器**设备授权（`prefer_local=False` 时的唯一路径）。

    默认就是浏览器授权 —— 控制台那颗「授权登录」按钮点下去，是要去浏览器登录，
    不是要把本机客户端里那个号导进来（那是「导入本机」，走 `local_login`）。
    只在调用方显式要 `prefer_local=True`（`mode=auto`，脚本/批量场景）时，
    才先看本机有没有登录态。

    浏览器这条路本身还分两级：
      · 浏览器里已经有 freecode.sh 会话 → 服务端**直接替用户点确认**
        （`approve`，纯协议），用户什么都不用做；
      · 没有会话 → 给出 `verification_uri_complete`（码已在链接里，不用手抄）
        + `ref`，服务端顺手把浏览器打开，用户在页面上点一下
        「Connect this computer」，剩下全部由后台轮询完成。

    `invite` 可以是平台设置 dict 或邀请码/链接字符串；能解析出 12 位码时，
    授权页会带上 `?ref=…`，新号在浏览器里注册时由上游 referral intake
    记录邀请关系。解析不到就按普通的授权页走。
    """
    from . import invite as invite_service

    if prefer_local and db is not None:
        local = _try_local_import(db)
        if local is not None:
            return local

    ref = invite_service.referral_code(invite)
    # 每次设备码登录 = 一台「新机器」：installation id 按 device code 派生，
    # 登录完成后随凭证一起落库，之后这个账号恒定用它。
    installation_id = installation_id_of(seed="device:%s" % uuid.uuid4().hex)
    identity = _new_identity(installation_id)
    jwk = protocol.new_private_jwk()
    payload = client.device_code(installation_id=installation_id, identity=identity,
                                 dpop_jwk=jwk)
    device_code_value = str(payload.get("device_code") or "")
    if not device_code_value:
        raise PlatformRejected(502, "上游没有返回 device_code", code="freecode_device_code")
    try:
        interval = max(2, int(payload.get("interval") or 5))
    except (TypeError, ValueError):
        interval = 5
    try:
        expires_in = int(payload.get("expires_in") or 600)
    except (TypeError, ValueError):
        expires_in = 600
    user_code = str(payload.get("user_code") or "")
    verification_uri = _with_referral(
        str(payload.get("verification_uri") or payload.get("verification_url") or ""), ref)
    complete = _with_referral(
        str(payload.get("verification_uri_complete") or ""), ref) or _with_code(
        verification_uri, user_code)
    now = time.time()
    _store_pending(device_code_value, {
        "jwk": jwk, "created": now, "deadline": now + min(expires_in, _PENDING_TTL),
        "installation_id": installation_id, "identity": identity,
        "user_code": user_code, "interval": interval, "expires_in": expires_in,
        "verification_uri": verification_uri, "verification_uri_complete": complete,
        "status": "pending", "token": None, "result": None, "error": "", "code": "",
        "approved": False, "approved_via": "", "watcher": False,
        # 协议确认成功后用它把后台线程立刻叫醒，不用干等一个 interval
        "wake": threading.Event(),
    })
    # 后台按上游要求的 interval 轮询：前端怎么问都是读状态，不会打太密
    # （打太密上游会回 slow_down，等于自己给自己减速）。
    _ensure_watcher(device_code_value)
    # 网页端已登录就**直接协议确认**，把「点一下」也省掉。
    # ⚠ 公开注册页（visitor 自己的浏览器）必须传 auto_approve=False：
    # 那里用的是**服务端这台机器**的浏览器会话，替访客点确认等于把
    # 运维自己的订阅号绑进访客的账号里。
    approved = (approve_device_login(device_code_value) if auto_approve
                else {"approved": False, "reason": "公开入口不自动确认"})
    return {
        "via": "device",
        "status": "pending",
        "device_code": device_code_value,
        "user_code": user_code,
        "verification_uri": verification_uri,
        "verification_uri_complete": complete,
        "auth_url": complete or verification_uri,
        "expires_in": expires_in,
        "interval": interval,
        "approved": bool(approved.get("approved")),
        "approve_reason": str(approved.get("reason") or ""),
    }


def _with_code(url: str, user_code: str) -> str:
    """没有 `verification_uri_complete` 时自己拼一个（码预填，免手抄）。"""
    if not url or not user_code:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k != "user_code"]
    query.insert(0, ("user_code", user_code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def _try_local_import(db) -> dict | None:
    """本机有登录态就直接导入；没有返回 None（调用方回落设备码）。"""
    if read_local_session() is None:
        return None
    return local_login(db)


def local_login(db) -> dict:
    """把本机登录态导入成账号，并返回一条**已完成**的授权会话。

    返回里的 `device_code` 是本地造的一条「已完成」记录：控制台抽屉拿到
    `status: done` 之后仍会按原流程轮询一次状态，这条记录让那次轮询拿到
    「入池成功」而不是「缺少 device_code」—— 前端一行不用改。
    """
    try:
        result = import_local(db)
    except PlatformRejected as exc:
        if str(getattr(exc, "code", "")) == "freecode_not_logged_in":
            raise PlatformRejected(
                404, "本机没有找到 freecode 登录态（先在客户端登录）",
                code="freecode_not_logged_in") from None
        raise
    code = "local-" + hashlib.sha256(
        ("%s:%s" % (result.get("account_id"), time.time())).encode()).hexdigest()[:16]
    account_id = result.get("account_id")
    created = bool(result.get("created"))
    _store_pending(code, {
        "jwk": {}, "created": time.time(), "deadline": time.time(),
        "installation_id": "", "identity": "", "user_code": "", "interval": 1,
        "expires_in": 0, "verification_uri": "", "verification_uri_complete": "",
        "status": "done", "finished_at": time.time(), "token": None,
        "result": {"account_id": account_id, "created": created},
        "error": "", "code": "", "approved": True, "approved_via": "local",
        "watcher": True,
    })
    return {
        "via": "local",
        "status": "done",
        "ok": bool(result.get("ok")),
        "device_code": code,
        "account_id": account_id,
        "created": created,
        "user_code": "",
        "verification_uri": "",
        "verification_uri_complete": "",
        "auth_url": "",
        "expires_in": 0,
        "interval": 1,
        "approved": True,
        "approve_reason": "本机客户端已登录，直接导入了它的凭证",
        "message": "已直接导入本机登录态（没有打开浏览器）",
    }


def _store_pending(device_code_value: str, entry: dict) -> None:
    with _PENDING_LOCK:
        _PENDING[device_code_value] = entry
        _prune_pending_locked()


def _prune_pending_locked() -> None:
    """只留最近 20 条 + 丢掉结束超过 `_PENDING_KEEP` 的（调用方持锁）。"""
    now = time.time()
    for key in [k for k, v in _PENDING.items()
                if v.get("status") != "pending"
                and now - float(v.get("finished_at") or v.get("created") or 0) > _PENDING_KEEP]:
        _PENDING.pop(key, None)
    if len(_PENDING) > 20:
        for key in sorted(_PENDING, key=lambda k: _PENDING[k].get("created") or 0)[:-20]:
            _PENDING.pop(key, None)


def _update_pending(device_code_value: str, **changes) -> dict | None:
    with _PENDING_LOCK:
        entry = _PENDING.get(device_code_value)
        if entry is None:
            return None
        entry.update(changes)
        return entry


def _ensure_watcher(device_code_value: str) -> None:
    """每个设备码起一个后台轮询线程（幂等）。"""
    with _PENDING_LOCK:
        entry = _PENDING.get(device_code_value)
        if entry is None or entry.get("watcher") or entry.get("status") != "pending":
            return
        entry["watcher"] = True
    threading.Thread(target=_watch_device, args=(device_code_value,),
                     name="fc-device-%s" % str(device_code_value)[:6],
                     daemon=True).start()


def _watch_device(device_code_value: str) -> None:
    """按上游 `interval` 轮询令牌，直到 done / failed / 过期。"""
    while True:
        entry = _PENDING.get(device_code_value)
        if entry is None or entry.get("status") != "pending":
            return
        if time.time() >= float(entry.get("deadline") or 0):
            _finish(device_code_value, "failed", error="设备码已超过 15 分钟，请重新发起授权",
                    code="freecode_pending_expired")
            return
        _sleep_until_next(entry)
        if _PENDING.get(device_code_value, {}).get("status") != "pending":
            return
        try:
            payload = client.poll_device_token(
                device_code_value, installation_id=str(entry.get("installation_id") or ""),
                identity=str(entry.get("identity") or ""), dpop_jwk=entry.get("jwk"))
        except client.UpstreamError as exc:
            if exc.kind == "pending":
                continue
            _finish(device_code_value, "failed",
                    error=exc.message or "设备码授权失败",
                    code=exc.code or "freecode_device_poll")
            return
        except Exception as exc:  # noqa: BLE001 - 网络抖动下一拍还能成功
            logger.debug("FreeCode 设备码轮询异常（继续等）", exc_info=True)
            continue
        _finish(device_code_value, "done", token=payload)
        return


def _sleep_until_next(entry: dict) -> None:
    """等下一拍；`approve` 成功后会被立刻叫醒（不等满一个 interval）。"""
    interval = max(2, int(entry.get("interval") or 5))
    wake = entry.get("wake")
    if isinstance(wake, threading.Event):
        wake.wait(interval)
        wake.clear()
        return
    time.sleep(interval)


def _finish(device_code_value: str, status: str, **changes) -> None:
    _update_pending(device_code_value, status=status, finished_at=time.time(), **changes)


def poll_device_login(db, device_code_value: str) -> dict:
    """读一次状态（**不直接打上游**，由后台线程负责）。

    pending → `{ok: False, pending: True}`；拿到票 → 当场建号并返回结果。
    重复调用是幂等的：同一个设备码只建一次号，之后返回同一份结果 ——
    控制台 GET 与公开注册页可能同时轮询同一枚码。
    """
    code = str(device_code_value or "")
    entry = _PENDING.get(code)
    if not entry:
        raise PlatformRejected(400, "设备码已过期，请重新发起授权", code="freecode_no_pending")
    if entry.get("status") == "failed":
        raise PlatformRejected(400, entry.get("error") or "设备码授权失败",
                               code=entry.get("code") or "freecode_device_failed")
    if entry.get("status") != "done":
        _ensure_watcher(code)
        return {"ok": False, "pending": True, "reason": "authorization_pending"}
    result = entry.get("result")
    if not result:
        result = _create_from_token(db, code, entry)
        _update_pending(code, result=result)
    return {"ok": True, "pending": False, **result}


def _credential_of(payload: dict, jwk: dict) -> dict:
    """令牌响应 → 落库用的凭证（设备码与授权码两条路共用）。"""
    credential = credential_from_local(str(payload.get("refresh_token") or ""), jwk or {})
    credential["access_token"] = str(payload.get("access_token") or "")
    try:
        ttl = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        ttl = 3600
    credential["expires_at"] = time.time() + ttl
    if payload.get("scope"):
        credential["scope"] = str(payload.get("scope"))
    return credential


def _store_account(db, credential: dict) -> tuple[Account, bool]:
    """按 refresh_token 派生的 uid 建号/更新，返回 `(account, created)`。"""
    uid = "fc:" + hashlib.sha256(credential["refresh_token"].encode()).hexdigest()[:20]
    account = db.query(Account).filter(Account.platform == endpoints.PLATFORM,
                                       Account.uid == uid).first()
    created = account is None
    if created:
        account = Account(platform=endpoints.PLATFORM, name="FreeCode", uid=uid,
                          status="active",
                          auth_json=json.dumps(credential, ensure_ascii=False))
        db.add(account)
        db.commit()
        db.refresh(account)
    else:
        save(db, account, {**load(account), **credential, "refresh_dead": 0})
    _sync_app_session(credential)
    account = adopt_profile(db, account, credential)
    # 入库当刻就把昵称/套餐/到期拉回来：否则列表里只有一行「FreeCode + fc:…」
    sync_profile(db, account, credential)
    return account, created


def _create_from_token(db, device_code_value: str, entry: dict) -> dict:
    """把轮询到的令牌落成账号（同一设备码只落一次）。"""
    with _PENDING_LOCK:
        current = _PENDING.get(device_code_value) or {}
        if current.get("result"):
            return dict(current["result"])
        payload = entry.get("token") or {}
        credential = _credential_of(payload, entry.get("jwk") or {})
        account, created = _store_account(db, credential)
        result = {"account_id": account.id, "created": created}
        stored = _PENDING.get(device_code_value)
        if stored is not None:
            stored["result"] = result
        return result


def approve_device_login(device_code_value: str) -> dict:
    """**纯协议确认**：拿本机浏览器里现有的 freecode.sh 会话，替用户点确认。

    上游那一步（`POST /api/auth/device/approve`）只认浏览器会话 Cookie ——
    DPoP 访问令牌一律 403（2026-12-28 实测）。所以这里去读本机 Chromium
    配置里的会话 Cookie；读不到（浏览器常驻独占、从未登录过）就如实返回
    `approved: False` + 原因，由调用方回落到「打开网页点一下」。
    """
    code = str(device_code_value or "")
    entry = _PENDING.get(code)
    if not entry:
        return {"approved": False, "reason": "授权会话已失效，请重新发起"}
    if entry.get("status") == "done":
        return {"approved": True, "reason": "授权已完成"}
    from ..core import browser

    found = browser.session_cookie()
    if not found.get("cookie"):
        return {"approved": False,
                "reason": str(found.get("reason") or "没有可用的浏览器会话")}
    user_code = str(entry.get("user_code") or "")
    try:
        client.device_code_status(user_code, cookie=found["cookie"])
        client.approve_device(user_code, cookie=found["cookie"])
    except client.UpstreamError as exc:
        logger.info("FreeCode 协议确认失败（回落网页）：%s", exc)
        return {"approved": False, "source": found.get("source", ""),
                "reason": exc.message or "协议确认失败"}
    _update_pending(code, approved=True, approved_via=found.get("source", ""))
    # 叫醒后台线程：确认已经发生，没必要再等一个 interval 才拿票
    wake = (entry or {}).get("wake")
    if isinstance(wake, threading.Event):
        wake.set()
    logger.info("FreeCode 设备码已用协议确认（来源=%s）", found.get("source"))
    return {"approved": True, "source": found.get("source", ""),
            "reason": "已用本机浏览器会话协议确认"}


# ---------------------------------------------------------------------------
# 授权码 + PKCE（回环回调）—— 控制台「授权登录」现在走这条
# ---------------------------------------------------------------------------
#: `state` → 授权会话。与设备码那套分开存：两边的生命周期语义不一样
#: （这里 code 是一次性的，换票成功即完成）。
_CODE_PENDING: dict[str, dict] = {}
_CODE_TTL = 600
_CODE_KEEP = 300
_CODE_LOCK = threading.Lock()


def _prune_code_locked() -> None:
    now = time.time()
    for key in [k for k, v in _CODE_PENDING.items()
                if now - float(v.get("created") or 0) > _CODE_TTL + _CODE_KEEP]:
        _CODE_PENDING.pop(key, None)


def start_code_login(redirect_uri: str) -> dict:
    """发起授权码流程：返回 authorize 链接（PKCE + 回环回调）。

    `redirect_uri` 必须是**这台机器**能收到请求的地址（`http://127.0.0.1:<port>/callback`）——
    浏览器登录完会 302 到它，code 就从那里回到我们手里，全程不需要任何人点确认。
    """
    from ..core import oauth

    target = str(redirect_uri or "").strip()
    if not target:
        raise PlatformRejected(400, "缺少 redirect_uri（回调地址）",
                               code="freecode_no_redirect")
    state = secrets.token_urlsafe(32)
    url, verifier = oauth.authorize_url(target, state=state)
    with _CODE_LOCK:
        _CODE_PENDING[state] = {
            "state": state, "verifier": verifier, "redirect_uri": target,
            "created": time.time(), "status": "pending", "account_id": None,
            "error": "", "code": "",
        }
        _prune_code_locked()
    return {
        "flow": "code",
        "status": "pending",
        "state": state,
        "redirect_uri": target,
        "auth_url": url,
        "expires_in": oauth.LINK_TTL,
        "interval": 2,
        "message": "已在浏览器打开授权页；登录并同意后由回调自动完成",
    }


def code_login_status(state_value: str, db=None) -> dict:
    """控制台轮询用：pending / done / failed。"""
    entry = _CODE_PENDING.get(str(state_value or ""))
    if not entry:
        return {"status": "failed", "state": str(state_value or ""),
                "message": "授权会话已失效，请重新发起",
                "code": "freecode_no_code_state"}
    view = {"status": entry.get("status") or "pending",
            "state": entry["state"], "redirect_uri": entry["redirect_uri"]}
    if view["status"] == "done":
        view.update({"account_id": entry.get("account_id"),
                     "created": bool(entry.get("created")),
                     "message": "授权完成，账号已入池"})
        if db is not None:
            view["account"] = {"name": _account_name(db, entry.get("account_id"))}
    elif view["status"] == "failed":
        view["message"] = entry.get("error") or "授权失败"
    else:
        view["message"] = "等待浏览器回调（登录并同意后自动完成）"
    return view


def finish_code_login(db, *, state: str, code: str, iss: str = "") -> dict:
    """回环回调里调用：换票并建号。**幂等**（同一 state 只换一次票）。"""
    from ..core import oauth

    entry = _CODE_PENDING.get(str(state or ""))
    if not entry:
        return {"ok": False, "reason": "授权会话已失效（state 对不上），请重新发起授权"}
    if entry.get("status") == "done":
        return {"ok": True, "account_id": entry.get("account_id"), "created": False,
                "repeat": True}
    if not oauth.verify_issuer(iss):
        entry.update(status="failed", error="iss 不是受信任的授权服务")
        return {"ok": False, "reason": "iss 不是受信任的授权服务"}
    if not str(code or "").strip():
        entry.update(status="failed", error="回调里没有 code（授权被拒绝或已过期）")
        return {"ok": False, "reason": "回调里没有 code（授权被拒绝或已过期）"}
    installation_id = installation_id_of()
    identity = _new_identity(installation_id)
    jwk = protocol.new_private_jwk()
    try:
        payload = client.exchange_authorization_code(
            code, redirect_uri=str(entry.get("redirect_uri") or ""),
            code_verifier=str(entry.get("verifier") or ""),
            installation_id=installation_id, identity=identity, dpop_jwk=jwk)
    except client.UpstreamError as exc:
        entry.update(status="failed", error=exc.message or "换票失败")
        logger.warning("FreeCode 授权码换票失败：%s", exc)
        return {"ok": False, "reason": exc.message or "换票失败"}
    credential = _credential_of(payload, jwk)
    account, created = _store_account(db, credential)
    entry.update(status="done", account_id=account.id, code=str(code),
                 created=created, finished_at=time.time())
    logger.info("FreeCode 授权码登录成功 acc=%s created=%s", account.id, created)
    return {"ok": True, "account_id": account.id, "created": created,
            "account": account}


# ---------------------------------------------------------------------------
# CDP 自动确认（用户浏览器读不到时，用我们自己养的会话）
# ---------------------------------------------------------------------------
def _http_approve(entry: dict, cookie: str) -> bool:
    """拿一枚浏览器会话 Cookie 去把设备码确认掉（幂等）。"""
    user_code = str(entry.get("user_code") or "")
    if not user_code or not cookie:
        return False
    try:
        status = client.device_code_status(user_code, cookie=cookie)
    except client.UpstreamError:
        status = {}
    if str((status or {}).get("status") or "").lower() in (
            "approved", "consumed", "complete", "completed"):
        return True
    try:
        client.approve_device(user_code, cookie=cookie)
        return True
    except client.UpstreamError as exc:
        logger.info("FreeCode Cookie 确认失败：%s", exc)
        return False


def begin_auto_confirm(device_code_value: str, url: str = "") -> bool:
    """开始一次 CDP 自动确认（后台线程，不阻塞 HTTP 请求）。

    返回 False 表示**这次没接**：已经有别的确认在跑、本机没有 Chromium、
    或者没有可用的授权链接 —— 调用方据此回落到「打开用户自己的浏览器」。
    """
    code = str(device_code_value or "")
    entry = _PENDING.get(code)
    if not entry or entry.get("status") != "pending":
        return False
    target = str(url or entry.get("verification_uri_complete")
                 or entry.get("verification_uri") or "")
    if not target:
        return False
    try:
        from ..core import confirm as confirm_mod

        if not confirm_mod.find_browser():
            return False
    except Exception:  # noqa: BLE001 - 探测失败就当没有
        logger.debug("FreeCode 探测浏览器失败", exc_info=True)
        return False
    if not _CONFIRM_BUSY.acquire(blocking=False):
        logger.info("FreeCode 已有一次自动确认在跑，本次改为打开网页")
        return False
    _update_pending(code, confirm="starting")
    threading.Thread(target=_auto_confirm, args=(code, target),
                     name="fc-confirm-%s" % code[:6], daemon=True).start()
    return True


def _auto_confirm(device_code_value: str, url: str) -> None:
    """后台：起浏览器 → 必要时等登录 → 点确认 → 用读到的 Cookie 走 HTTP 确认。"""
    code = str(device_code_value or "")
    try:
        from ..core import confirm as confirm_mod

        result = confirm_mod.confirm(
            url, on_phase=lambda phase: _update_pending(code, confirm=phase))
    except Exception as exc:  # noqa: BLE001 - 任何异常都要落成可读状态
        logger.warning("FreeCode 自动确认线程失败：%s", exc, exc_info=True)
        result = {"ok": False, "reason": str(exc) or exc.__class__.__name__}
    finally:
        _CONFIRM_BUSY.release()
    entry = _PENDING.get(code) or {}
    if result.get("ok"):
        cookie = str(result.get("cookie") or "")
        if cookie:
            _http_approve(entry, cookie)
        _update_pending(code, confirm="done", approved=True,
                        approved_via="browser-session")
        wake = entry.get("wake")
        if isinstance(wake, threading.Event):
            wake.set()
        logger.info("FreeCode 自动确认完成（login=%s）", bool(result.get("login")))
        return
    reason = str(result.get("reason") or "自动确认失败")
    _update_pending(code, confirm="failed", confirm_error=reason)
    logger.info("FreeCode 自动确认未完成：%s", reason)


def browser_session() -> dict:
    """我们自己的浏览器会话状态（`bound` = profile 里有可用会话）。"""
    from ..core import confirm as confirm_mod

    found = confirm_mod.profile_session()
    return {"bound": bool(found.get("cookie")),
            "profile": str(confirm_mod.profile_dir()),
            "reason": str(found.get("reason") or "")}


def clear_browser_session() -> dict:
    """解绑（删掉持久 profile；下次授权会要求重新登录一次）。"""
    from ..core import confirm as confirm_mod

    return {"cleared": confirm_mod.clear_profile()}


#: 自动确认各阶段的展示文案（下发给控制台当 `message`）
_CONFIRM_HINT = {
    "starting": "正在用浏览器会话自动确认…",
    "opened": "已打开确认页，正在自动点击…",
    "rendering": "确认页加载中…",
    "waiting": "等待确认页…",
    "login": "首次需要这边弹出的窗口里登录一次（只需一次，之后全程自动）",
    "relogin": "浏览器会话已过期，需要在这个窗口重新登录一次",
    "clicked": "已自动点确认，等上游发票…",
    "done": "已自动确认",
    "failed": "自动确认没成功，请在浏览器里点一下「connect and continue」",
}


def login_status(device_code_value: str, db=None) -> dict:
    """控制台/公开页轮询用的完整视图（带链接、授权码、状态）。"""
    code = str(device_code_value or "")
    entry = _PENDING.get(code)
    if not entry:
        return {"status": "failed", "message": "授权会话已失效，请重新发起",
                "code": "freecode_no_pending"}
    view = {
        "status": "pending",
        "user_code": str(entry.get("user_code") or ""),
        "verification_uri": str(entry.get("verification_uri") or ""),
        "verification_uri_complete": str(entry.get("verification_uri_complete") or ""),
        "auth_url": str(entry.get("verification_uri_complete")
                        or entry.get("verification_uri") or ""),
        "interval": int(entry.get("interval") or 5),
        "expires_in": int(entry.get("expires_in") or 0),
        "approved": bool(entry.get("approved")),
        "approved_via": str(entry.get("approved_via") or ""),
        "confirm": str(entry.get("confirm") or ""),
        "approve_reason": str(entry.get("confirm_error") or ""),
    }
    # 自动确认的进度直接当 `message` 下发：抽屉那行「状态 · 消息」原样显示，
    # 用户能看到「正在自动点」「首次要登录一次」这些实时信息（前端不用改）。
    hint = _CONFIRM_HINT.get(str(entry.get("confirm") or ""))
    if hint and not entry.get("approved"):
        view["message"] = hint
    if entry.get("status") == "failed":
        view.update({"status": "failed", "message": entry.get("error") or "授权失败",
                     "code": entry.get("code") or ""})
        return view
    if entry.get("status") != "done":
        return view
    view["status"] = "done"
    if db is not None:
        try:
            result = poll_device_login(db, code)
        except PlatformRejected as exc:
            view.update({"status": "failed", "message": str(getattr(exc, "message", exc))})
            return view
        view.update({"account_id": result.get("account_id"),
                     "created": bool(result.get("created")),
                     "account": {"name": _account_name(db, result.get("account_id"))}})
    return view


def _account_name(db, account_id) -> str:
    try:
        account = db.query(Account).filter(Account.id == int(account_id or 0)).first()
        return str(getattr(account, "name", "") or "")
    except Exception:  # noqa: BLE001 - 名字只用于展示
        return ""


def pending_of(device_code_value: str) -> dict:
    """本地查一次设备码状态（**不碰上游**）：控制台 GET status 的兜底。"""
    pending = _PENDING.get(str(device_code_value or ""))
    if not pending:
        return {"ok": False, "pending": False, "expired": True}
    age = max(0.0, time.time() - float(pending.get("created") or 0))
    return {"ok": True, "pending": pending.get("status") == "pending", "age": int(age),
            "installation_id": pending.get("installation_id", ""),
            "status": pending.get("status") or "pending"}


def cancel_device_login(device_code_value: str) -> bool:
    """丢掉一个待授权设备码（上游没有撤销接口，只能本地丢弃）。"""
    code = str(device_code_value or "")
    entry = _PENDING.get(code)
    if entry is None:
        return False
    entry["status"] = "failed"
    entry["error"] = "已取消授权"
    entry["code"] = "freecode_cancelled"
    entry["finished_at"] = time.time()
    return True


def make_pkce_pair() -> tuple[str, str]:
    """给未来的授权码流程留的占位（当前只用设备码）。"""
    verifier = secrets.token_urlsafe(48)
    return verifier, protocol.b64u(hashlib.sha256(verifier.encode()).digest())
