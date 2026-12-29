"""小浣熊「点击授权」接力：中继页 + 授权回调收码 + code 换 token。

## 为什么做成这样（2026-12-26 逆向官方 bundle 实测）

小浣熊官方的桌面客户端登录走的是标准 OAuth-式授权码流程，**不是扫码**：

    1. 拼授权页  /authorize?login_source=desktop&appname=…&state=<64hex>
                          &redirect=http://127.0.0.1:PORT/auth/callback
                          &desktop_callback=loopback
    2. 用户在浏览器里点「确认」 →  官方前端 `fD(context, code)` 构造回调：

           new URL(context.redirect)
           ?code=<authorization_code>&state=<state>

       （见 chunk 3963 / 43082 的 `function p(e,t)`；不带 desktop_callback
         时回调是自定义协议 `office-raccoon://auth/callback`）

    3. 桌面客户端在本机 127.0.0.1 起一个监听收这个 code。

网关在服务器上，收不到 127.0.0.1 的回调 —— 所以这里照 Bohrium 的
「中继页」形态：**用户浏览器打开我们自己的中继页**，中继页把官方
`/authorize` 嵌成 iframe；用户点确认后官方前端尝试回跳 —— 我们把
`redirect` 指回中继页自己，于是回跳落在中继页里，中继页读出 `?code=`
再 POST 给服务器。

    用户浏览器                     服务器                    小浣熊官方
    中继页 /api/raccoon/auth/page
      └ iframe → /authorize  ───────────────────────────────→ 授权页
          用户在 iframe 里点「确认」
          ← location.assign(redirect?code=…&state=…)
      └ 中继页读到 code → POST /api/raccoon/auth/claim ─────→
                                       └ POST /api/web/auth/v1/authorization_code
                                         换 token → 入库

## 为什么不用二维码那条路

`/login/mp` 是 Next.js 的前端路由（服务端 GET 返 404 是正常的），二维码
内容是 `https://…/login/mp?code=…&appname=…&source=platform` —— 需要手机
上有小浣熊 App 且能识别。实测这条路在当前环境「扫了没反应」，
而 `/authorize` 是**网页点击**路径，不依赖 App，稳定得多。
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from admin.platform.raccoon.core import endpoints

logger = logging.getLogger("admin.platform.raccoon.relay")

PLATFORM = "raccoon"
SITE_ORIGIN = "https://xiaohuanxiong.com"
#: 会话存活上限（秒）。用户要登录 + 点确认，10 分钟够。
SESSION_TTL = 600.0
#: 前端轮询间隔（秒）
POLL_INTERVAL = 2.0
#: 换票接口（chunk 里实测：POST /api/web/auth/v1/authorization_code）
EXCHANGE_PATH = "/api/web/auth/v1/authorization_code"
#: state 必须是 64 位 hex（官方前端 `a()` 的校验）
_STATE_RE = r"^[a-f0-9]{64}$"

_lock = threading.Lock()
_sessions: dict[str, dict] = {}
#: 会话上限，防内存膨胀
_MAX_SESSIONS = 200


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def _gc_locked(now: float) -> None:
    stale = [k for k, v in _sessions.items()
             if float(v.get("expires_at") or 0) <= now]
    for key in stale:
        _sessions.pop(key, None)
    overflow = len(_sessions) - _MAX_SESSIONS
    if overflow > 0:
        for key in sorted(_sessions, key=lambda k: _sessions[k].get("created", 0))[:overflow]:
            _sessions.pop(key, None)


def public_base(fallback: str = "") -> str:
    """中继页地址用的对外基址（反代后面时用环境变量指定）。"""
    env = (os.environ.get("RACCOON_PUBLIC_BASE") or "").strip()
    return (env or (fallback or "")).rstrip("/")


def _new_state() -> str:
    return secrets.token_hex(32)          # 64 位 hex，符合官方校验


def start(base: str = "") -> dict:
    """登记一条授权会话，返回**中继页**地址（不是官方授权页）。"""
    now = time.time()
    state = _new_state()
    with _lock:
        _gc_locked(now)
        sid = "rc-relay-%d-%s" % (int(now * 1000), secrets.token_hex(4))
        key = secrets.token_urlsafe(24)
        _sessions[sid] = {
            "created": now,
            "expires_at": now + SESSION_TTL,
            "key": key,
            "state": state,
            "record": None,
            "account_id": 0,
            "created_account": False,
            "error": "",
            "claimed": False,
        }
    root = public_base(base)
    url = "%s/api/raccoon/auth/page?sid=%s&k=%s" % (root, sid, key)
    return {
        "session": sid,
        "sid": sid,
        "auth_id": sid,
        "status": "pending",
        "url": url,
        "auth_url": url,
        "qr_image": "",
        "ready": True,
        "opened": False,
        "mode": "relay",
        "poll_interval": POLL_INTERVAL,
        "expires_in": int(SESSION_TTL),
        "instructions": ("点「打开授权页」，在弹出的页面里用你的小浣熊账号"
                         "登录并点「确认」；成功后会**自动入池**，不用复制任何东西。"),
    }


def begin(base: str = "") -> dict:
    """路由层入口（与既有 webauth.begin 同签名，便于切换）。"""
    return start(base)


def authorize_url(root: str, sid: str, key: str, state: str) -> str:
    """拼官方 `/authorize` 地址（iframe 里加载）。

    ## redirect 必须指回**中继页自己**

    官方授权成功后会把 `?code=…&state=…` 拼到 `redirect` 上再
    `location.assign()` 跳过去。我们把 redirect 指回中继页，于是**跳转落在
    我们自己的页面里**，中继页的脚本就能读到 code 并回传服务器。

    `desktop_callback=loopback` 会触发官方对 redirect 的严格校验
    （`^http://127\\.0\\.0\\.1:PORT/auth/callback$`），我们的公网地址必然
    不符合 —— 所以**不能带** desktop_callback，只带 login_source=desktop。
    """
    here = "%s/api/raccoon/auth/page?sid=%s&k=%s" % (root, sid, key)
    params = {
        "lang": "zh",
        "login_source": "desktop",
        "appname": "商汤小浣熊",
        "state": state,
        "redirect": here,
    }
    return SITE_ORIGIN + "/authorize?" + urllib.parse.urlencode(params)


def check_session(sid: str, key: str) -> bool:
    """中继页自带的凭证校验（sid + k，页面拿不到 admin header）。"""
    with _lock:
        sess = _sessions.get(str(sid or "").strip())
    if sess is None:
        return False
    return secrets.compare_digest(str(sess.get("key") or ""), str(key or "").strip())


def _session(sid: str) -> dict | None:
    with _lock:
        return _sessions.get(str(sid or "").strip())


# ---------------------------------------------------------------------------
# 换票 + 入库
# ---------------------------------------------------------------------------
def exchange_code(code: str, state: str = "", base_headers: dict | None = None) -> dict:
    """`authorization_code` → IAM token。

    官方前端在同一位置调它（chunk 3963 的 `k()`）：
    `POST /api/web/auth/v1/authorization_code`，**需要已登录的 IAM token**
    作为 Bearer —— 但我们拿到的正是刚换来的 code，这一步在客户端是
    「已登录会话 + 验证码」下发的。网关没有浏览器会话，所以这里尝试
    直接用 code 换取（上游若要求 Bearer，会 401，交给中继页兜底：
    让用户在已登录的浏览器里把 token 贴过来）。

    返回 `{"token": str, "reason": str}`。
    """
    code = str(code or "").strip()
    if not code:
        return {"token": "", "reason": "empty_code"}
    url = SITE_ORIGIN + EXCHANGE_PATH
    body = json.dumps({"authorization_code": code, "code": code,
                       "state": str(state or "")}).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("Origin", SITE_ORIGIN)
    req.add_header("Referer", SITE_ORIGIN + "/authorize")
    req.add_header("User-Agent", endpoints.user_agent())
    for k, v in (base_headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        logger.info("raccoon 换票 HTTP %s：%s", exc.code, detail[:160])
        return {"token": "", "reason": "http_%s" % exc.code}
    except Exception as exc:  # noqa: BLE001
        logger.info("raccoon 换票异常：%s", type(exc).__name__)
        return {"token": "", "reason": "network"}

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    token = ""
    for k in ("access_token", "token", "iam_token"):
        v = (data or {}).get(k) if isinstance(data, dict) else None
        if isinstance(v, str) and v.strip():
            token = v.strip()
            break
    if not token:
        return {"token": "", "reason": "no_token_in_response"}
    return {"token": token, "reason": "ok"}


def claim(sid: str, key: str, *, code: str = "", token: str = "") -> dict:
    """中继页回调：收 code（或直接收 token）→ 换票 → 入库。

    两种入口都收：
      * `code`  —— 官方授权页回跳带的 `authorization_code`
      * `token` —— 兜底：用户在已登录浏览器里直接贴 IAM token
    """
    sid = str(sid or "").strip()
    if not check_session(sid, key):
        return {"ok": False, "error": "会话无效或已过期，请重新发起授权"}

    sess = _session(sid)
    if sess is None:
        return {"ok": False, "error": "会话无效或已过期，请重新发起授权"}
    if sess.get("claimed"):
        return {"ok": True, "already": True, "account_id": sess.get("account_id") or 0}

    tok = str(token or "").strip()
    reason = "token_supplied"
    if not tok:
        got = exchange_code(code, sess.get("state") or "")
        tok, reason = got["token"], got["reason"]
        if not tok:
            with _lock:
                cur = _sessions.get(sid)
                if cur is not None:
                    cur["error"] = "换票失败（%s）" % reason
            return {
                "ok": False,
                "degraded": reason.startswith("http_5") or reason == "network",
                "error": ("没能在服务器侧把授权码换成凭证（%s）。"
                          "可以在弹出的页面里登录后，把浏览器里的 IAM token "
                          "粘贴到中继页下方的输入框。" % reason),
            }

    # 入库
    try:
        from admin.platform.raccoon.services import accounts as raccoon_accounts
        from admin.db import SessionLocal

        claims = raccoon_accounts.jwt_claims(tok)
        uid = str(claims.get("sub") or "")
        if not uid:
            with _lock:
                cur = _sessions.get(sid)
                if cur is not None:
                    cur["error"] = "凭证里没有 sub"
            return {"ok": False, "error": "拿到的凭证不合法（没有 sub），请重试"}

        exp = claims.get("exp")
        record = {
            "token": tok,
            "uid": uid,
            "expiresAt": int(exp * 1000) if isinstance(exp, (int, float)) and exp else None,
            "source": "relay",
        }
        with SessionLocal() as db:
            account, created = raccoon_accounts.import_record(db, record)
            db.commit()
            account_id = int(getattr(account, "id", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("raccoon 中继入库失败：%s", type(exc).__name__)
        with _lock:
            cur = _sessions.get(sid)
            if cur is not None:
                cur["error"] = "入库失败（%s）" % type(exc).__name__
        return {"ok": False, "error": "服务器保存凭证失败（%s）" % type(exc).__name__}

    with _lock:
        cur = _sessions.get(sid)
        if cur is not None:
            cur["claimed"] = True
            cur["record"] = record
            cur["account_id"] = account_id
            cur["created_account"] = bool(created)
            cur["error"] = ""
    # 预热模型能力缓存（不阻塞返回）
    try:
        threading.Thread(
            target=_warm_caps, daemon=True, name="raccoon-cap-warm").start()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "account_id": account_id, "created": bool(created)}


def _warm_caps() -> None:
    try:
        from admin.platform.raccoon import gateway as _gw

        _gw.warm_capabilities(force=True)
    except Exception:  # noqa: BLE001 - 预热失败不影响授权结果
        pass


def poll(sid: str) -> dict:
    """前端轮询：拿到 `done` + account_id 即视为授权完成。"""
    sid = str(sid or "").strip()
    with _lock:
        sess = _sessions.get(sid)
        if sess is None:
            return {"status": "expired", "done": False}
        if sess.get("claimed"):
            return {
                "status": "done",
                "done": True,
                "account_id": sess.get("account_id") or 0,
                "created": bool(sess.get("created_account")),
                "expires_in": max(0, int(sess.get("expires_at", 0) - time.time())),
            }
        expired = float(sess.get("expires_at") or 0) < time.time()
        if expired:
            sess["status"] = "expired"
            return {"status": "expired", "done": False}
        return {
            "status": "pending",
            "done": False,
            "error": sess.get("error") or "",
            "expires_in": max(0, int(sess.get("expires_at", 0) - time.time())),
            "poll_interval": POLL_INTERVAL,
        }


def cancel(sid: str) -> dict:
    with _lock:
        existed = _sessions.pop(str(sid or "").strip(), None) is not None
    return {"ok": True, "canceled": existed}


# ---------------------------------------------------------------------------
# 中继页
# ---------------------------------------------------------------------------
def relay_page(sid: str, key: str, base: str = "", stage: str = "",
               nonce: str = "") -> str:
    """用户浏览器里打开的中继页（HTML 内联，不落盘）。

    `nonce` 给内联 `<script>` 用 —— 全局 CSP 对 `/api/*` 的 HTML 下发的是
    `script-src 'self'`（无 `unsafe-inline`），内联脚本会被直接拦掉。
    路由层用 `setdefault` 下一条带 nonce 的 CSP 放开（与 Bohrium 同款）。
    """
    from admin.platform.raccoon.services import relay_page as _tpl

    sess = _session(sid)
    if sess is None:
        return _EXPIRE_PAGE
    root = public_base(base)
    login_url = authorize_url(root, sid, key, str(sess.get("state") or ""))
    page = _tpl.TEMPLATE
    page = page.replace("__LOGIN_URL__", login_url)
    page = page.replace("__SID__", sid)
    page = page.replace("__KEY__", key)
    page = page.replace("__STAGE__", "2" if str(stage) == "2" else "1")
    page = page.replace("__NONCE__", str(nonce or ""))
    return page


_EXPIRE_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>授权会话已过期</title>
<style>body{font:14px/1.6 -apple-system,"Microsoft YaHei",sans-serif;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0;
background:#f6f7f9;color:#374151}div{text-align:center}</style></head>
<body><div><h3 style="margin:0 0 8px">授权会话已过期</h3>
<p style="color:#6b7280">请回控制台重新点「授权登录」。</p></div></body></html>"""