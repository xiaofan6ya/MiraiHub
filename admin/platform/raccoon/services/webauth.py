"""小浣熊扫码授权（免客户端 / 免滑块 / 免短信）。

## 协议（逆向 web 登录页 `/_next/static/chunks` 实测）

官方登录页的「小程序扫码登录」走 IAM 服务：

    POST https://xiaohuanxiong.com/api/iam/v1/auth/mp/qrcode
         {}  ->  {code:"OK", data:{qrcode_code, scan_path:"/login/mp",
                                    expires_in:300, poll_interval:2}}
    POST /api/iam/v1/auth/mp/qrcode/login  {qrcode_code}
         ->  {status: pending|logging|canceled|success,
              access_token?, token_type?:"bearer"}   # success 时携带
    PUT  /api/iam/v1/auth/mp/qrcode  {qrcode_code, status:"canceled"}

二维码内容（照抄官方前端 `5348` chunk 的构造函数）：

    https://xiaohuanxiong.com/login/mp?code=<qrcode_code>&appname=<brand>&source=platform

用户用微信 / 商汤小浣熊 App 扫码并在手机上确认 —— **滑块与验证码都由
官方体系在手机端处理**，网页端没有任何反爬环节，也不需要客户端。
轮询到 `success` 即拿到 IAM JWT（与客户端 auth.json 同形态），直接入库。

## 会话管理

`begin` 创建会话（内存表 + 过期清理），返回 `auth_id` 给前端；
前端轮询 `poll(auth_id)`；`cancel` 显式取消。扫码成功后**立刻入库**
（复用 services.accounts.import_record 的幂等逻辑），轮询会返回入库结果。
"""
from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from admin.platform.raccoon.core import endpoints

logger = logging.getLogger("admin.platform.raccoon.webauth")

PLATFORM = "raccoon"
#: 扫码内容里的品牌名（官方登录页 chunk `6428` 的 brand 值）
BRAND = "商汤小浣熊"
IAM_BASE = "https://xiaohuanxiong.com/api/iam/v1"
SITE_ORIGIN = "https://xiaohuanxiong.com"
TIMEOUT_S = 15.0

#: 会话上限（防内存膨胀）；过期的由下一次 begin/poll 顺带清理
_MAX_SESSIONS = 200
_sessions: dict[str, dict] = {}
_lock = threading.Lock()


def _cleanup_locked(now: float) -> None:
    stale = [k for k, v in _sessions.items() if v.get("expires_at", 0) < now - 60]
    for k in stale:
        _sessions.pop(k, None)
    overflow = len(_sessions) - _MAX_SESSIONS
    if overflow > 0:
        for k in sorted(_sessions, key=lambda k: _sessions[k].get("created_at", 0))[:overflow]:
            _sessions.pop(k, None)


def _iam_request(method: str, path: str, body: dict | None = None) -> dict:
    """调官方 IAM 接口（信封 `{code:"OK", data:...}`，失败抛 RuntimeError）。"""
    data = None if body is None else json_dumps(body).encode("utf-8")
    req = urllib.request.Request(IAM_BASE + path, data=data, method=method.upper())
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("Origin", SITE_ORIGIN)
    req.add_header("Referer", SITE_ORIGIN + "/login")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            payload = json_loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError("IAM HTTP %s %s" % (exc.code, detail)) from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("IAM 网络错误（%s）" % type(exc).__name__) from exc
    if not isinstance(payload, dict) or payload.get("code") != "OK":
        raise RuntimeError("IAM 业务错误：%s" % (payload.get("message") or payload.get("code")))
    return payload.get("data") or {}


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


def json_loads(text: str):
    import json
    return json.loads(text)


def begin() -> dict:
    """创建扫码授权会话。返回前端渲染所需的一切。"""
    data = _iam_request("POST", "/auth/mp/qrcode", {})
    qrcode_code = str(data.get("qrcode_code") or "")
    scan_path = str(data.get("scan_path") or "/login/mp")
    expires_in = int(data.get("expires_in") or 300)
    poll_interval = max(1, int(data.get("poll_interval") or 2))
    if not qrcode_code:
        raise RuntimeError("官方未返回 qrcode_code")
    # 二维码内容照抄官方前端：站点 origin + scan_path + code/appname/source
    qr_value = "%s%s?code=%s&appname=%s&source=platform" % (
        SITE_ORIGIN, scan_path, qrcode_code, urllib_parse_quote(BRAND))
    auth_id = "raccoon-auth-%d-%s" % (int(time.time() * 1000), qrcode_code[-8:])
    # 同源 SVG 地址：管理台抽屉用 <img src> 渲染二维码，前端 `authStateOf`
    # 只认 qr_image 这类图片字段，不认原始内容 `qr_value`；缺这个字段时
    # 抽屉永远停在「正在生成二维码…」（2026-12-19 实测）。
    qr_image = "/api/raccoon/auth/qr.svg?auth_id=%s" % urllib_parse_quote(auth_id)
    now = time.time()
    with _lock:
        _cleanup_locked(now)
        _sessions[auth_id] = {
            "auth_id": auth_id,
            "qrcode_code": qrcode_code,
            "qr_value": qr_value,
            "qr_image": qr_image,
            "created_at": now,
            "expires_at": now + expires_in,
            "poll_interval": poll_interval,
            "status": "pending",
            "account": None,
        }
    return {
        "auth_id": auth_id,
        "qr_value": qr_value,
        "qr_image": qr_image,
        "ready": True,
        "expires_in": expires_in,
        "poll_interval": poll_interval,
        "status": "pending",
    }


def _web_auth_request(path: str, token: str, body: dict | None = None) -> dict:
    """调官方 web auth 接口（信封 `{code:<数字>, data:...}`，与 IAM v1 不同）。

    返回整个 payload（不拆 data —— `iam/confirm` 的成功判定要看 `code==0`），
    HTTP/解析失败抛 RuntimeError。`path` 形如 `/iam/confirm`。
    """
    base = SITE_ORIGIN + "/api/web/auth/v1"
    data = (json_dumps(body) if body is not None else "{}").encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", "Bearer " + str(token or ""))
    req.add_header("Origin", SITE_ORIGIN)
    req.add_header("Referer", SITE_ORIGIN + "/login")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            payload = json_loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError("web/auth HTTP %s %s" % (exc.code, detail)) from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("web/auth 网络错误（%s）" % type(exc).__name__) from exc
    if not isinstance(payload, dict):
        raise RuntimeError("web/auth 响应不是对象")
    return payload


def iam_confirm(token: str) -> bool:
    """补 IAM 确认（官方客户端收到 200901 时自动做的那一步）。

    ## 协议出处

    官方客户端 `accountRequests.js`：业务接口返回 `code==200901` 且票据是
    IAM 会话时，先 `POST /api/web/auth/v1/iam/confirm`（body `{}`、Bearer
    扫码票），成功（信封 `code===0`）后**重试原接口**。wb2api 原来漏了这步，
    扫码成功但目录探活 200901 → 只能提示用户「去客户端登录一次」。

    返回确认是否成功（失败只记日志，交由调用方决定是否重试/报错）。
    """
    try:
        payload = _web_auth_request("/iam/confirm", token, {})
    except RuntimeError as exc:
        logger.warning("IAM 确认请求失败：%s", exc)
        return False
    code = payload.get("code")
    if code in (0, "0"):
        return True
    logger.warning("IAM 确认被拒绝：code=%s message=%s",
                   code, payload.get("message"))
    return False


def poll(db, auth_id: str) -> dict:
    """轮询扫码状态；`success` 时直接入库并返回账号摘要。"""
    with _lock:
        sess = _sessions.get(auth_id)
        if sess is None:
            return {"status": "expired", "done": False}
        if sess["status"] in ("done", "canceled", "expired"):
            return _public(sess)
        if sess["expires_at"] < time.time():
            sess["status"] = "expired"
            return _public(sess)
        qrcode_code = sess["qrcode_code"]
    try:
        data = _iam_request("POST", "/auth/mp/qrcode/login", {"qrcode_code": qrcode_code})
    except RuntimeError as exc:
        logger.warning("扫码轮询失败 auth_id=%s: %s", auth_id, exc)
        with _lock:
            sess = _sessions.get(auth_id)
            if sess is not None:
                sess["error"] = str(exc)
        return _public(_sessions.get(auth_id, {"status": "pending"}))

    status = str((data or {}).get("status") or "pending")

    # ⚠️ 先只做「读 + 状态机判定」，把网络与 DB 全部放到锁**外**。
    #
    # 旧实现从 `with _lock:` 一路包住 confirm / fetch_models / import_record
    # / db.commit —— 那些都是网络往返（confirm 一次 + 目录一次，最坏再重试
    # 一次）加上一次 SQLite 提交。后果：
    #
    #   * 多个授权会话（用户点了重开、或同时开两个平台）会**互相串行**，
    #     后到的那个必须等前一个把上游往返全跑完；
    #   * 更糟的是 `cancel` / `begin` 也要拿这把锁 —— 于是「用户在等扫码结果」
    #     期间，界面上点「取消/重开」会一直转圈，看起来就是「卡住不动」。
    #
    # 所以这里改成：锁内只拿 token 与标记「正在办理」，所有 IO 在锁外做，
    # 结果再回锁内一次性写入。
    token = ""
    if status == "success":
        token = str(data.get("access_token") or "")
        with _lock:
            sess = _sessions.get(auth_id)
            if sess is None:
                return {"status": "expired", "done": False}
            # 并发轮询去重：已有一次接力在跑时，直接返回当前状态，
            # 不让两次 poll 同时去 confirm/入库（那会重复建号 + 打上游）。
            if sess.get("relaying"):
                return _public(sess)
            sess["relaying"] = True
    else:
        with _lock:
            sess = _sessions.get(auth_id)
            if sess is None:
                return {"status": "expired", "done": False}
            if status in ("logging", "pending", "canceled"):
                sess["status"] = status
        return _public(_sessions.get(auth_id, {"status": "pending"}))

    # ---------------- 以下是锁外段：可以做网络与 DB ----------------
    result: dict = {"status": "failed", "error": "接力中断"}
    try:
        result = _relay_success(db, auth_id, token)
    except Exception as exc:  # noqa: BLE001 - 接力异常必须落到会话里，不能冒出 500
        logger.warning("扫码接力异常 auth_id=%s: %s", auth_id, type(exc).__name__)
        result = {"status": "failed",
                  "error": "授权接力失败（%s），请重试或改用扫描本机"
                           % type(exc).__name__}
    finally:
        with _lock:
            sess = _sessions.get(auth_id)
            if sess is not None:
                sess.pop("relaying", None)
                if isinstance(result, dict):
                    # 把接力结论一次性写回（status / account / warning / error）
                    sess.update({k: v for k, v in result.items()
                                 if k in ("status", "account", "warning",
                                          "error", "confirm_required")})
    with _lock:
        return _public(_sessions.get(auth_id, {"status": "failed"}))


def _relay_success(db, auth_id: str, token: str) -> dict:
    """扫码成功后的**官方授权接力**（锁外执行，返回要写回会话的字段）。

    照 WorkBuddy / Bohrium 的形态：服务端自己把该走的握手走完，用户只需
    在手机上点「确认」，控制台这边**自动**变成已完成（前端轮询到 `done`
    就关抽屉并刷新账号列表，无需用户回电脑再点任何东西）。

    三步：
      1. 无条件补 `iam/confirm`（官方客户端在 200901 时做的那一步，幂等）；
      2. 用目录接口验活（最便宜的可用性判据）；
      3. 凭证结构合法就**入库**；验活失败只降级成 warning，不判死。

    ## 为什么第 3 步不按「验活成功」判入库

    「此刻能不能列目录」受上游灰度 / 会话握手影响，会变；而「有合法
    sub/exp」不会变。判死等于让用户白扫一次 —— 这跟 `sync_quota` 里
    「积分接口 403 不等于凭证失效」是同一条口径。
    """
    from admin.platform.raccoon.core import client as raccoon_client
    from admin.platform.raccoon.services import accounts as raccoon_accounts

    if not token:
        return {"status": "failed", "error": "官方返回 success 但没有 access_token"}

    # ---- 1) 无条件补 IAM 确认 ----
    confirmed = iam_confirm(token)
    logger.info("扫码接力 auth_id=%s iam_confirm=%s", auth_id, confirmed)

    # ---- 2) 目录验活（确认没落地时再补一次）----
    models: list | None = None
    verify_error: Exception | None = None
    try:
        models = raccoon_client.fetch_models(token, "cn", None)
    except raccoon_client.UpstreamError as exc:
        verify_error = exc
        if getattr(exc, "kind", "") == "confirm" and not confirmed:
            if iam_confirm(token):
                try:
                    models = raccoon_client.fetch_models(token, "cn", None)
                    verify_error = None
                except raccoon_client.UpstreamError as retry_exc:
                    verify_error = retry_exc
    except Exception:  # noqa: BLE001 - 意外异常按「未能验活」处理
        verify_error = None

    # ---- 3) 凭证结构合法就入库 ----
    claims = _jwt_claims(token)
    uid = str(claims.get("sub") or "")
    exp = claims.get("exp")
    if not uid:
        return {"status": "failed",
                "error": "官方返回的凭证里没有 sub（不是有效的 IAM 会话）"}

    record = {"token": token, "uid": uid,
              "expiresAt": int(exp * 1000) if isinstance(exp, (int, float)) and exp else None,
              "source": "webauth"}
    try:
        raccoon_accounts.import_record(db, record)
        db.commit()
    except ValueError as exc:
        return {"status": "failed", "error": "凭证入库失败：%s" % exc}

    acc_name = "小浣熊 " + (uid[-4:] if len(uid) >= 4 else "auth")
    if models:
        logger.info("扫码接力完成 auth_id=%s 模型数=%d", auth_id, len(models))
        return {"status": "done", "account": {"uid": uid, "name": acc_name}}

    # 降级：已入库，但这次会话暂时不能列目录
    logger.warning("扫码接力降级 auth_id=%s iam_confirm=%s err=%s",
                   auth_id, confirmed,
                   getattr(verify_error, "kind", "-") if verify_error else "-")
    detail = ""
    if verify_error is not None:
        detail = "（%s）" % str(getattr(verify_error, "message", "") or "")[:80]
    return {
        "status": "done",
        "account": {"uid": uid, "name": acc_name},
        "warning": (
            "凭证已入库，但这个扫码会话暂时还不能列模型目录%s。"
            "账号已经保存，后台会自动重试；若对话提示「会话不可用」，"
            "请回小浣熊客户端登录一次后改用「扫描本机」。" % detail),
    }


def cancel(auth_id: str) -> dict:
    with _lock:
        sess = _sessions.pop(auth_id, None)
    if sess is None:
        return {"canceled": False}
    try:
        _iam_request("PUT", "/auth/mp/qrcode",
                     {"qrcode_code": sess["qrcode_code"], "status": "canceled"})
    except Exception:  # noqa: BLE001 - 取消失败不影响本地状态清理
        pass
    return {"canceled": True}


def qr_svg(qr_value: str) -> str:
    """二维码内容 → SVG 字符串。

    ## 依赖缺失必须说清楚（issue #25「商汤二维码不显示」）

    `qrcode` 是纯 Python 包，但历史上**只写进了 `requirements.txt`**：
    · 桌面 EXE 走 `requirements-desktop-lock.txt`（锁文件里没有它）
      → 打出来的 exe 里 `import qrcode` 直接 ImportError；
    · 安卓 APK 走 `android/requirements.txt`（同样没有）
      → 手机上二维码永远是空白。
    两处依赖都已补上。这里再兜一层：缺库时抛一个**带安装命令**的错误，
    而不是让前端只看到一句「渲染失败」。
    """
    try:
        import qrcode
        import qrcode.constants
        import qrcode.image.svg
    except ImportError as exc:  # pragma: no cover - 取决于部署环境
        raise RuntimeError(
            "缺少 qrcode 库，无法生成扫码授权二维码。"
            "请在当前运行环境执行 `pip install \"qrcode>=7.4\"`（安卓包需重新打包）后重启服务。"
            "原始错误：%s" % exc)

    img = qrcode.make(qr_value, image_factory=qrcode.image.svg.SvgPathImage,
                      border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    out = img.to_string()
    return out.decode("utf-8") if isinstance(out, bytes) else out


def qr_available() -> bool:
    """当前环境能不能渲染二维码（供 `/meta` / 诊断面板显示）。"""
    try:
        import qrcode  # noqa: F401
        import qrcode.image.svg  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def _jwt_claims(token: str) -> dict:
    import base64

    parts = str(token or "").split(".")
    if len(parts) != 3:
        return {}
    try:
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json_loads(base64.urlsafe_b64decode(pad))
        return claims if isinstance(claims, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _public(sess: dict) -> dict:
    status = sess.get("status", "pending")
    return {
        "status": status,
        "done": status == "done",
        "account": sess.get("account"),
        "error": sess.get("error"),
        # 入库成功但会话暂时验活失败时的提示（`done` + warning）。
        # 与 `error` 分开：error 表示没入库，warning 表示入库了但有保留。
        "warning": sess.get("warning"),
        # 图片地址每次轮询都带上：前端把 poll 结果 merge 进 session，缺了它
        # 会被空值覆盖（本次修复前 begin 本来就没给，抽屉占位出不来二维码）。
        "qr_image": sess.get("qr_image") or "",
        "ready": bool(sess.get("qr_image")),
        # 扫码会话缺 IAM 确认时单独标出来：前端据此提示
        # 「去客户端登录一次 / 改用扫描入库」，而不是笼统地说「授权失败」。
        "confirm_required": bool(sess.get("confirm_required")),
        "expires_in": max(0, int(sess.get("expires_at", 0) - time.time())),
        "poll_interval": sess.get("poll_interval", 2),
    }


def urllib_parse_quote(value: str) -> str:
    import urllib.parse
    return urllib.parse.quote(value, safe="")
