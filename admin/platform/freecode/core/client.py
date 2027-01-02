"""FreeCode 上游客户端：设备授权、令牌刷新、Messages 推理（含流式）。

## 与其它平台最大的不同：鉴权是 DPoP

平台里绝大多数上游是 `Authorization: Bearer <token>`。FreeCode 要求每条请求
带一个**单次**的 ES256 证明（`dpop` 头），并把它和 access token 的哈希绑定
（`ath`）。所以这里不能只传 token，必须带上账号自己的 DPoP 私钥。

## 传输层：curl_cffi（BoringSSL），不是 httpx

2026-12-27 线上实测：同一个账号、同一份请求头、同一台机器，

    httpx（OpenSSL 1.1.1k） → 120 秒后 `_ssl.c:999: The handshake operation timed out`
    curl_cffi（BoringSSL）  → 1~2.5 秒拿到 HTTP 响应

上游在 **TLS 握手阶段**就把 OpenSSL 1.1.1k 的 ClientHello 挡掉了（连 HTTP
响应都不返回）。所以传输层换成 `transport.py`（curl_cffi + Chromium 指纹 +
HTTP/1.1），这是唯一能让 Python 侧握手通过的方式。

## 推理门禁：`x-freecode-conversation` 非空是硬条件

实测矩阵（2026-12-27，真号，非流式 messages，minimal body）：

    surface=desktop 单独                    → 403 desktop_client_required
    conversation=<UUID> + created-at        → 200
    conversation="x"（任意非空串）           → 200
    conversation="msg_<hex>"                → 200
    conversation=""（空串）                  → 403 desktop_client_required
    只带 prompt-id、不带 conversation        → 403 desktop_client_required

结论：上游用「有没有会话归属」区分「桌面 relay 转发」与「直连脚本」，
**不校验 UUID 格式、不校验 created-at、也不看 UA 是引擎还是客户端**。
所以 `messages` / `stream_messages` 必须在缺省时自己派生一个稳定的
conversation（见 `conversation_for`），绝不能让它为空。

## 超时与重试口径

  令牌接口   15 秒（Cloudflare 后面，偶尔慢一档）
  推理请求   读超时 600 秒（长上下文 + 慢模型，客户端自己也是 600）

重试只做 1 次，且只对「连接层失败 / 502 / 503」这种幂等场景；401/403/429
一律不重试 —— 那是上游在做判定，重放只会加重风控。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import threading
import time
import uuid

import httpx
from urllib.parse import urlencode

from . import capabilities
from . import endpoints, protocol, signals, transport
from . import turns

logger = logging.getLogger("admin.platform.freecode.client")

#: 令牌接口超时（秒）
AUTH_TIMEOUT = 15.0
#: 推理读超时（秒）—— 与客户端一致
INFER_TIMEOUT = 600.0

#: 同时发往上游推理端点的最大并发请求数（超出部分在网关本地排队，不直接打上游）。
#:
#: 上游免费档自报 `account-slots/status.limit = 2`，超过槽位的突发请求会撞
#: `model_rate_limited`（429，窗口到下一分钟整点）。本地排队能把「同时 3~4 路
#: 一起撞 429」变成「前 2 路跑完自动接上第 3 路」，正常 1~2 路完全零延迟。
#: 环境变量 `FREECODE_MAX_PARALLEL=0` 可关闭此闸门。
_PARALLEL_LIMIT = max(0, int(os.environ.get("FREECODE_MAX_PARALLEL", "2") or 0))
_UPSTREAM_PARALLEL_GATE = (
    threading.BoundedSemaphore(_PARALLEL_LIMIT) if _PARALLEL_LIMIT > 0 else None)
#: 连接超时（秒）
CONNECT_TIMEOUT = 15.0
#: 客户端 `MODEL_POST_GZIP_THRESHOLD_BYTES`：请求体到 2 KiB 才压
GZIP_THRESHOLD_BYTES = 2048
#: 客户端 `accountSlotLimitsV2Header`：不带就拿不到 v2 槽位口径
SLOT_LIMITS_V2_HEADER = "x-freecode-slot-limits-v2"

#: 客户端 `accountTurnHeader`：并发请求报上自己的槽位号
ACCOUNT_TURN_HEADER = "x-freecode-account-turn"

#: 客户端 `accountTurnKindHeader`：只在 compaction 场景发 "compaction"
ACCOUNT_TURN_KIND_HEADER = "x-freecode-account-turn-kind"

#: 连接池容量。上游只有一个 origin（api.freecode.sh），令牌接口是另一个
#: （auth.freecode.sh）。默认按「同账号并发有多路」留足余量。
POOL_MAX_CONNECTIONS = 32
POOL_MAX_KEEPALIVE = 16
#: keep-alive 空闲回收（秒）。Cloudflare 侧通常 15~120 秒主动断，
#: 这里设短一点，避免取到已被对端关闭的复用连接。
POOL_KEEPALIVE_EXPIRY = 30.0

_POOL_LOCK = threading.Lock()
_ASYNC_CLIENT = None
_ASYNC_CLIENT_LOOP = None


def _limits() -> dict:
    """兼容旧调用点：返回 curl_cffi 侧用不到的占位配置（保留签名与语义说明）。"""
    return {"max_connections": POOL_MAX_CONNECTIONS,
            "max_keepalive": POOL_MAX_KEEPALIVE,
            "keepalive_expiry": POOL_KEEPALIVE_EXPIRY}


def infer_client():
    """推理用的共享同步客户端（curl_cffi Session，长连接复用）。

    ## 为什么不再每次新建

    上游在 Cloudflare 后面，每次新建都要完整 TCP + TLS 握手；而且**新连接
    的 ClientHello 会被重新判定一次**，风控打分天然更差。共享 Session 让
    TCP / TLS 会话都复用，与官方客户端的长连接形态一致。

    `curl_cffi.Session` 内部为每个请求创建独立 handle，多线程共用是安全的
    （网关在 `asyncio.to_thread` 的工作线程里调它）。
    """
    return transport.session(INFER_TIMEOUT)


def async_infer_client():
    """推理用的共享**异步**客户端（流式用）。

    ## 为什么要单独一个异步实例

    `curl_cffi.AsyncSession` 的句柄绑定事件循环：在循环 A 创建、循环 B 使用会
    抛 `Event loop is closed`。所以这里按循环记账，循环一变就重建。

    线上是单主循环，这条分支只在测试 / 多次 `asyncio.run()` 时生效。
    """
    global _ASYNC_CLIENT, _ASYNC_CLIENT_LOOP
    import asyncio

    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if _ASYNC_CLIENT is not None and _ASYNC_CLIENT_LOOP is not current:
        _ASYNC_CLIENT = None
    if _ASYNC_CLIENT is None:
        with _POOL_LOCK:
            if _ASYNC_CLIENT is None:
                from curl_cffi import CurlHttpVersion
                from curl_cffi import requests as _cr

                _ASYNC_CLIENT = _cr.AsyncSession(
                    impersonate=transport.IMPERSONATE,
                    http_version=CurlHttpVersion.V1_1,
                    timeout=INFER_TIMEOUT,
                    # 与同步会话一致：不要 Chromium 的浏览器默认头。
                    # 否则流式请求会带上 sec-ch-ua-platform: "macOS"（与
                    # x-freecode-platform: win32 矛盾）等一整套浏览器头。
                    default_headers=transport.BROWSER_DEFAULT_HEADERS,
                )
                _ASYNC_CLIENT_LOOP = current
    return _ASYNC_CLIENT


def auth_client():
    """令牌 / 元数据接口的共享客户端（同一个 curl_cffi Session）。

    与推理共用一条连接池是**故意的**：官方客户端所有请求都来自同一个进程、
    同一套 TLS 会话，分成两个池反而多出一批陌生连接。
    """
    return transport.session(AUTH_TIMEOUT)


def close_pool() -> None:
    """关掉共享客户端（进程退出 / 测试清理用）。"""
    global _ASYNC_CLIENT, _ASYNC_CLIENT_LOOP
    with _POOL_LOCK:
        _ASYNC_CLIENT, _ASYNC_CLIENT_LOOP = None, None
    transport.close()


class UpstreamError(RuntimeError):
    """上游失败。带 `status/kind/code/detail/retry_after`，网关按 `kind` 决定冷却口径。"""

    def __init__(self, message: str, *, status: int = 0, kind: str = "upstream",
                 code: str = "", detail: str = "", retry_after: int = 0) -> None:
        super().__init__(message)
        self.message = str(message or "")
        self.status = int(status or 0)
        self.kind = str(kind or "upstream")
        self.code = str(code or "")
        self.detail = str(detail or "")
        self.retry_after = int(retry_after or 0)


def _parse_retry_after(value) -> int:
    """把 `Retry-After` 头值解析成秒数（支持整数秒与 HTTP 日期）。"""
    import email.utils

    text = str(value or "").strip()
    if not text:
        return 0
    try:
        seconds = int(float(text))
        return seconds if seconds > 0 else 0
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt is None:
            return 0
        import datetime as _dt

        now = _dt.datetime.now(dt.tzinfo) if dt.tzinfo else _dt.datetime.utcnow()
        seconds = int((dt - now).total_seconds()) + 1
        return seconds if seconds > 0 else 0
    except Exception:  # noqa: BLE001
        return 0


def _headers_from_text(text: str) -> dict:
    """从头帧 JSON 字符串里解析 headers（解析失败给空 dict）。"""
    try:
        obj = json.loads(text or "")
    except ValueError:
        return {}
    if isinstance(obj, dict):
        return _headers_from_pairs(obj.get("headers"))
    return {}


def retry_after_from(headers: dict, text: str = "", body_payload: dict | None = None) -> int:
    """综合 body 的 `retry_after_seconds` 与 `Retry-After` 响应头，取上游给的等待秒数。

    准入协议下真实响应头在头帧里（含 `retry-after`），4xx 时外层 HTTP 响应头
    不一定带这个值，所以调用方应把头帧解析出的头（`meta['headers']` /
    `upstream_headers`）传进来。
    """
    payload = body_payload if isinstance(body_payload, dict) else _json_of_text(text)
    for key in ("retry_after_seconds", "retryAfterSeconds"):
        raw = payload.get(key) if isinstance(payload, dict) else None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if 0 < val <= 3600:
            return int(val) + 1
    values = {}
    try:
        for k, v in (headers or {}).items():
            values[str(k).lower()] = v
    except Exception:  # noqa: BLE001
        pass
    return min(_parse_retry_after(values.get("retry-after")), 3600)

    def __str__(self) -> str:
        return self.message


def _is_waf_challenge(text: str) -> bool:
    """识别 Cloudflare 的 HTML 质询/拦截页（非 JSON 错误体）。"""
    low = str(text or "").lower()
    return ("<!doctype html>" in low or "<html" in low) and (
        "cloudflare" in low or "attention required" in low
        or "just a moment" in low or "error 1020" in low)


def _classify(status: int, payload: dict, text: str) -> tuple[str, str, str]:
    """`(kind, code, message)` —— 把上游五花八门的错误体归一。

    ## 为什么 `code` 必须优先于 `type`

    上游 403 的真实错误体是嵌套的：

        {"type":"error",
         "error":{"type":"api_error","message":"…","code":"device_verification_required"},
         "message":"…","code":"device_verification_required"}

    内层 `error.type` 是**通用类别**（api_error），`error.code` 才是**机器可读的
    具体原因**。旧实现 `error.get("code") or error.get("type")` 在顶层 code 缺失、
    但内层 type 存在时会取到 `api_error`，于是 `device_verification_required`
    被丢掉 —— 设备登记自愈永远不会触发，表现就是「一直 403，换号也没用」。

    取码顺序：内层 error.code → 内层 error.type → 顶层 code → 顶层 error 字符串。
    """
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        # 内层 code 优先，其次才是 type（type 只是类别）
        code = str(error.get("code") or error.get("type") or "")
        message = str(error.get("message") or "")
    elif isinstance(error, str):
        # OAuth 风格错误体（{`error`: "authorization_pending"}）：字符串本身就是
        # 机器可读的 code，丢了它就没法把「等授权」与真失败区分开。
        code, message = error.strip(), error
    else:
        code = str(payload.get("code") or "") if isinstance(payload, dict) else ""
        message = (str(payload.get("message") or "") if isinstance(payload, dict)
                   else "") or (text or "")[:400]
    # 顶层 code 有时比内层更具体（上游两种形态都出现过），补一层兜底。
    if isinstance(payload, dict):
        outer = str(payload.get("code") or "").strip()
        if outer and outer != "api_error" and (not code or code == "api_error"):
            code = outer
    # 上游要求「必须用桌面客户端」：`desktop_client_required`。
    #
    # ## 真实触发条件是「没有会话归属」，不是会话类型（2026-12-27 实测推翻旧结论）
    #
    # 旧结论说「upstream 对 `session.clientType = "cli"` 收紧了推理权限」，
    # 依据是 `get-session` 返回 cli。但后续对照实验推翻了它：
    #
    #   1. 用桌面端自己的 refresh_token（浏览器 PKCE 授权得到）换出的会话，
    #      get-session 依然回 `clientType = "cli"`；
    #   2. access token 的 `client_id` / `azp` 恒为 `freecode-cli`，
    #      两条授权路径（device flow / browser PKCE）都是这个值；
    #   3. 报文矩阵里唯一能翻转结果的是 `x-freecode-conversation`：
    #      任意非空值 → 200，空串或缺失 → 403。
    #
    # 所以这里**不能**把它当「账号/会话坏了」：
    #   * 归成 auth 会触发 900 秒冷却 + 强制续签，而续签解决不了它；
    #   * 归成 device 会触发设备登记重放，同样解决不了。
    # 它属于**请求形状问题**（缺会话归属），归成 `conversation`：
    # 网关会补上 conversation 后重放一次；补了还失败才如实透出。
    if code == "desktop_client_required":
        return "conversation", code, message
    # Cloudflare 质询页不是账号鉴权失败：上游 WAF 在计算边缘直接挡掉请求，
    # 返回 403 `Attention Required! | Cloudflare` 的 HTML（2026-12-28
    # 22:36 / 22:37 两次实测，均紧跟在「401 → 强制续签 → 重连」之后）。
    # 旧实现因拿不到 JSON code，落入 `status in (401, 403) -> auth`：
    #   * 流式触发强制续签重连（新票刚签发、边缘仍在质询，重连照样 403）；
    #   * 非流式冷却账号 900s + 换号，把好号标坏；
    #   * 整页 HTML 被当 message 塞进 SSE error，客户端显示
    #     `provider_code=auth` + `<!DOCTYPE html>...`（Turn execution failed）。
    # 归成 `waf`：与凭据无关，不续签、不冷却、不换号，给客户端可读原因。
    if status in (401, 403, 429, 503) and _is_waf_challenge(text):
        return ("waf", "upstream_waf_blocked",
                "上游 Cloudflare 安全拦截（HTTP %d），请稍后重试" % status)
    if status == 429 and (not message or '"headers"' in message[:80]):
        retry = retry_after_from({}, text) or _parse_retry_after(
            _headers_from_text(text).get("retry-after"))
        if retry:
            message = ("FreeCode 请求过于频繁，请约 %d 秒后重试" % retry)
        else:
            message = "FreeCode 触发上游频率限制，请稍后重试"
    if status in (401, 403):
        kind = "auth" if "device" not in code and "verif" not in code else "device"
    elif status == 402:
        kind = "quota"
    elif status == 413:
        kind = "too_large"
    elif status == 429:
        kind = "rate_limit"
        if not code:
            code = "model_rate_limited"
    elif status >= 500:
        kind = "upstream"
    else:
        kind = "request"
    if code in ("device_verification_required",):
        kind = "device"
    # 请求体超过上游窗口：这是**调用方的上下文太长**，不是号坏了。
    # 单独归一，让网关不要冷却账号、不要换号重试（换号也一样 413）。
    if code == "model_gateway_request_too_large":
        kind = "too_large"
    # 模型路由 / 地区不可用：换号无用，属于「这个模型在这条线路走不通」。
    if code in ("unsupported_model_route", "model_gateway_region_unavailable"):
        kind = "model_unavailable"
    # 上游「run 槽位占满」——`All runs are busy. Wait for a reply to finish…`
    #
    # 这是账号级**并发槽位**耗尽（`account-slots/status` 的 active >= limit），
    # 不是请求太多被限流，也不是号坏了。两者的处置完全不同：
    #   * 冷却 60 秒 + 换号：槽位是账号级的，换成同一个号没意义；
    #     而且占满通常几秒内就释放，等 60 秒纯属浪费。
    #   * 正解：短等（`slot_busy` 走秒级退避）或直接告诉调用方稍后重试。
    #
    # 上游对这种情况会同时给三样东西，任一命中即可判定：
    #   code                = `model_account_concurrency_limited`
    #   error.type          = `rate_limit_error`
    #   message             = `All runs are busy. …`
    #   retry_after_seconds = 5（上游建议的等待秒数）
    if ("all runs are busy" in message.lower()
            or code == "model_account_concurrency_limited"
            or (status == 429 and code.endswith("_concurrency_limited"))):
        kind = "slot_busy"
    return kind, code, message


def _json_of(response) -> dict:
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 - 非 JSON 错误体也要能报出来
        return {}
    return data if isinstance(data, dict) else {}


def _json_of_text(text: str) -> dict:
    """按文本解析 JSON（准入协议剥完后走这里）。"""
    try:
        data = json.loads(text or "")
    except Exception:  # noqa: BLE001 - 非 JSON 错误体也要能报出来
        return {}
    return data if isinstance(data, dict) else {}


#: 上游「排队准入」协议的内容类型（客户端 `inferenceProgressType`）。
PROGRESS_CONTENT_TYPE = "application/vnd.freecode.inference-progress"

#: 准入帧里单行 JSON 的最大长度（客户端超过就报错）。
PROGRESS_MAX_LINE = 16384

#: SSE 单行的最大长度。
#:
#: 客户端 relay 的半帧缓冲上限是 65536（runtime.mjs @1736000 附近）：
#:
#: ```js
#: if(pending.length>65536){
#:   outgoing.write(pending.slice(0,-3));
#:   pending = pending.slice(-3);
#:   partial = true;
#: }
#: ```
#:
#: 超了它会把残帧冲出去并标记 `partial`，最终以
#: 「Model stream ended without a terminal event」失败。云端直接判协议错误
#: —— 结局等价，但不会把坏帧发给下游。
SSE_MAX_LINE = 65536

#: 客户端 `isAccountTurn` 之外的第二处 UUID v4 校验：
#: 客户端用它判断准入响应里的 `x-freecode-resume-id` 能不能用来续传
#: （runtime.mjs @1719600）。
_RESUME_ID_RE = __import__("re").compile(
    r"^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$")


def _is_progress_header(content_type: str) -> bool:
    """响应是不是「排队准入」协议。"""
    return str(content_type or "").strip().lower().startswith(
        PROGRESS_CONTENT_TYPE)


def _headers_from_pairs(pairs) -> dict:
    """准入帧里的 headers 是**数组对**：`[["k","v"],…]`。"""
    out: dict = {}
    if not isinstance(pairs, (list, tuple)):
        return out
    for item in pairs:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            out[str(item[0]).lower()] = str(item[1])
    return out


def split_progress(raw: bytes) -> tuple[dict, dict, bytes]:
    """剥掉准入帧。

    返回 `(通知, 真实响应头, 真实响应体)`：
      通知 = `{"queued": [bool, …], "fallback": [str, …]}`
      真实响应头 = `{"status": int, "content-type": str, …}`
      真实响应体 = bytes

    如果 `raw` 不是准入协议（原样返回），通知为空、头里 status 取 200。

    ## 客户端的帧格式（`readInferenceProgress` @1657112）

    每行一个 JSON，按顺序解析：

      1. `{"queued": true|false}` —— 排队通知
         客户端的 `notify(next)` 会**去重**（值不变就不重复回调），
         并且在 `finally` 里 `notify(false)` 收尾。
      2. `{"fallback": "rate_limited"|"region_unavailable"}` —— 回退通知
      3. `{"status": int, "headers": [[k,v], …]}` —— **真实响应头帧**
         `headers` 是**数组对**（不是对象）。
         客户端还会校验 `status` 必须是 200~599 的整数，否则抛
         `Invalid inference progress response`。
      4. 头帧之后的全部字节 = 真实响应体。

    ## 204 / 205 / 304 的特殊处理

    客户端（@1657112）：

    ```js
    if(status3===204||status3===205||status3===304){
      const result = new Response(null,{status:status3,headers:headers2});
      await reader.cancel();
      return result;
    }
    ```

    即：**没有响应体**，直接按状态码返回一个空 body 的 Response。
    云端必须同样处理 —— 否则会把「头帧之后没有内容」当成真实响应体，
    解析出空 JSON，报「推理响应不是 JSON」。

    ## 单行长度上限

    客户端 `if(line.length+length2>16384) throw new Error("Inference progress
    record is too large")` —— 超过 16 KiB 视为协议错误。
    """
    text = raw.decode("utf-8", "replace")
    notices: dict = {"queued": [], "fallback": []}
    offset = 0
    while True:
        cut = text.find("\n", offset)
        if cut < 0:
            break
        line = text[offset:cut].strip()
        byte_cut = len(text[:cut + 1].encode("utf-8"))
        offset = cut + 1
        if not line:
            continue
        if len(line) > PROGRESS_MAX_LINE:
            break
        try:
            record = json.loads(line)
        except ValueError:
            # 不是准入帧 → 从这里起就是真实响应体
            return notices, {"status": 200}, raw[byte_cut - len(line.encode("utf-8")) - 1:]
        if not isinstance(record, dict):
            break
        if record.get("queued") is True or record.get("queued") is False:
            notices["queued"].append(bool(record.get("queued")))
            continue
        if record.get("fallback"):
            notices["fallback"].append(str(record.get("fallback")))
            continue
        status = record.get("status")
        headers = record.get("headers")
        if isinstance(status, int) and isinstance(headers, list):
            response_headers = _headers_from_pairs(headers)
            response_headers["status"] = status
            if status in (204, 205, 304):
                # 无响应体的状态码（客户端：new Response(null, {status, headers})）
                return notices, response_headers, b""
            return notices, response_headers, raw[byte_cut:]
        break
    # 没找到头帧：整段当作真实响应体
    return notices, {"status": 200}, raw



def sync_clock(headers: dict) -> None:
    """用响应头里的服务端时间校准 DPoP 的 `iat`（上游只容忍 2 秒偏差）。

    ## 同时做**能力协商**（2026-12-28 补）

    客户端在同一个响应处理点做两件事：

    ```js
    if(!response.redirected && (origin2===apiOrigin || origin2===authOrigin)){
        const resumeProtocol = response.headers?.get?.("x-freecode-resume-protocol");
        const requestEncoding = response.headers?.get?.("x-freecode-request-encoding");
        if(resumeProtocol==="2"){ serverSupportsResumeV2=true; serverSupportsRequestGzip=true }
        else if(requestEncoding?.split(",").some(v=>v.trim().toLowerCase()==="gzip")){
            serverSupportsRequestGzip=true
        }
    }
    ```

    云端把这个逻辑放到 `sync_clock` 里 —— 两者都读响应头、都与「同一个
    上游响应」有关，合在一起最不容易漏（`sync_clock` 在所有出站请求
    拿到响应后都会调用）。

    ## 为什么 DPoP 时钟必须校准

    上游只容忍 2 秒偏差。服务器时钟与上游差超过 2 秒时，DPoP proof 的
    `iat` 会被判为过期 → 401。客户端用 `x-freecode-server-time` 响应头
    校准，云端也必须做。
    """
    capabilities.Capabilities.observe(headers)
    raw = ""
    for key, value in (headers or {}).items():
        if str(key).lower() == endpoints.SERVER_TIME_HEADER:
            raw = str(value)
            break
    if not raw:
        return
    try:
        server_ms = int(float(raw))
    except (TypeError, ValueError):
        return
    protocol.set_clock_offset_ms(server_ms - time.time() * 1000.0)


# ---------------------------------------------------------------------------
# 设备授权（没有本机登录态时用）
# ---------------------------------------------------------------------------
def device_code(*, installation_id: str = "", identity: str = "",
                dpop_jwk: dict | None = None) -> dict:
    """申请设备码：用户在浏览器里输 user_code 完成授权。

    ## 设备码请求**不带** DPoP

    客户端 `startDeviceFlow` 只发
    `{content-type, ...clientHeaders}` + `{client_id, scope, resource}`，
    没有任何 proof —— 因为此时还没有任何东西需要与公钥绑定。
    参考实现（dsh-freecode-connect `deviceflow.mjs`）注释同样写明
    「设备码请求不带 DPoP；兑换与刷新带 DPoP proof」。

    旧实现无条件给设备码请求加 `dpop` 头。多出来的 proof 无害但**是异常特征**：
    官方客户端在这个端点上从不发这个头。

    `dpop_jwk` 参数保留（调用方仍在传，且 token 兑换那一步要用同一把密钥），
    但这里不再使用。
    """
    url = endpoints.auth_origin() + endpoints.DEVICE_CODE_PATH
    body = {"client_id": endpoints.CLIENT_ID, "scope": endpoints.SCOPE,
            "resource": endpoints.api_origin()}
    # auth 路径走**客户端** UA（`FreeCode/<version>`），不是引擎 UA。
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers["content-type"] = "application/json"
    headers["accept"] = "application/json"
    try:
        response = transport.request(
            "POST", url, headers=headers,
            content=json.dumps(body, ensure_ascii=False,
                               separators=(",", ":")).encode("utf-8"),
            timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - 运输层异常统一归 upstream
        raise UpstreamError("申请设备码失败：%s" % exc, kind="upstream") from None
    sync_clock(dict(response.headers))
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "申请设备码失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:500])
    return payload


def poll_device_token(device_code_value: str, *, installation_id: str = "",
                      identity: str = "", dpop_jwk: dict | None = None) -> dict:
    """轮询设备流令牌。`authorization_pending` 会原样抛出，调用方继续轮。"""
    return _token_request({
        "grant_type": endpoints.DEVICE_GRANT,
        "device_code": str(device_code_value or ""),
        "client_id": endpoints.CLIENT_ID,
    }, dpop_jwk=dpop_jwk, installation_id=installation_id, identity=identity)


# ---------------------------------------------------------------------------
# 令牌刷新
# ---------------------------------------------------------------------------
def refresh(refresh_token: str, dpop_jwk: dict, *, installation_id: str = "",
            identity: str = "") -> dict:
    """用 refresh_token 换新 access（同时会轮换 refresh_token）。"""
    if not refresh_token:
        raise UpstreamError("账号缺少 refresh_token，请重新导入或授权登录",
                            status=401, kind="auth", code="missing_refresh_token")
    return _token_request({
        "grant_type": endpoints.REFRESH_GRANT,
        "refresh_token": str(refresh_token),
        "client_id": endpoints.CLIENT_ID,
    }, dpop_jwk=dpop_jwk, installation_id=installation_id, identity=identity)


def _token_request(form: dict, *, dpop_jwk: dict | None = None,
                   installation_id: str = "", identity: str = "") -> dict:
    url = endpoints.auth_origin() + endpoints.TOKEN_PATH
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers["content-type"] = "application/x-www-form-urlencoded"
    headers["accept"] = "application/json"
    if dpop_jwk:
        headers["dpop"] = protocol.dpop_proof(dpop_jwk, "POST", url)
    try:
        response = transport.request(
            "POST", url, headers=headers,
            content=urlencode(form).encode("utf-8"),
            timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError("令牌接口不可达：%s" % exc, kind="upstream") from None
    sync_clock(dict(response.headers))
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        if code in ("authorization_pending", "slow_down") or message in (
                "authorization_pending", "slow_down"):
            kind = "pending"
        raise UpstreamError(message or "令牌请求失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:500])
    access = str(payload.get("access_token") or "")
    if not access:
        raise UpstreamError("令牌响应里没有 access_token", status=502,
                            kind="upstream", detail=json.dumps(payload)[:300])
    payload["access_token"] = access
    return payload


# ---------------------------------------------------------------------------
# 推理（Anthropic Messages）
# ---------------------------------------------------------------------------
#: 上游判定「这是桌面 relay 转发」的唯一依据：`x-freecode-conversation` 非空。
#:
#: ## 实测证据（2026-12-27，真号，非流式 minimal body）
#:
#:     surface=desktop 单独                    → 403 desktop_client_required
#:     conversation=<UUID>                     → 200
#:     conversation="x"                        → 200
#:     conversation="msg_<hex>"                → 200
#:     conversation=""                         → 403 desktop_client_required
#:     只带 prompt-id、不带 conversation        → 403 desktop_client_required
#:
#: 所以网关自己发起的请求也必须带一个 conversation，否则每条都会 403。
CONVERSATION_HEADER = "x-freecode-conversation"
CONVERSATION_CREATED_AT_HEADER = "x-freecode-conversation-created-at"

_CONVERSATION_LOCK = threading.Lock()
#: (installation_id, 上游 body 指纹) → 派生的 conversation UUID。
#: 进程内缓存，保证同一账号 + 同一段对话在多次请求里复用它 —— 上游如果按
#: conversation 做多轮归因，每次换一个新 UUID 会让「同一段对话」看起来像
#: 无数个只发一句的一次性会话，这本身就是异常特征。
_CONVERSATION_CACHE: dict[tuple[str, str], str] = {}
_CONVERSATION_CACHE_MAX = 512

#: 引擎 session id 的字符表（`opencode.exe` @180473554）。
_SESSION_ID_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

#: 引擎的毫秒计数器（`rK` 里的 `s`）。同一毫秒内自增，保证同一毫秒生成的
#: 多个 id 前 12 位 hex 不相同 —— 这是引擎的原始行为。
_SESSION_ID_COUNTER = 0
_SESSION_ID_COUNTER_LOCK = threading.Lock()


def _make_session_id(now_ms: int) -> str:
    """生成一个形如 `ses_<12hex><14base62>` 的会话 id。

    ## 复刻的是什么

    引擎（`opencode.exe` @180473554）的 `rK(true, Date.now())`：

        let o = BigInt(now) * 0x1000n + BigInt(counter);
        let a = ~o;                                  // 按位取反
        let head = 6 个字节的 big-endian hex;         // 12 位 hex
        let tail = 14 个随机字节各取 base62 字符;      // 14 位 base62
        return "ses_" + head + tail;

    ## 为什么要连「时间戳按位取反」这种怪癖都复刻

    因为前 12 位 hex 携带了**创建时刻**。上游若做「会话创建时间 vs 当前
    时间的分布」检查，能看到：
      * 真实客户端：hex 头反解出来是一个**递增的时间戳**；
      * 旧实现（sha256 派生）：hex 头是随机的 —— 反解出来毫无意义。

    复刻之后，云端发出去的 conversation id 与真实客户端在**每一个可观测
    维度**上同构：长度、前缀、字符集、hex 头的统计分布、时间戳单调性。
    """
    global _SESSION_ID_COUNTER
    with _SESSION_ID_COUNTER_LOCK:
        _SESSION_ID_COUNTER += 1
        counter = _SESSION_ID_COUNTER
    value = (int(now_ms) * 0x1000) + counter
    value = ~value  # 按位取反（Python 的 ~ 对负数也是无限精度补码，与 JS 一致）
    raw = bytearray(6)
    for index in range(6):
        raw[index] = (value >> (40 - 8 * index)) & 0xFF
    head = raw.hex()
    rnd = os.urandom(14)
    tail = "".join(_SESSION_ID_ALPHABET[b % 62] for b in rnd)
    return "ses_" + head + tail


def conversation_for(body: dict, *, installation_id: str = "",
                     hint: str = "") -> str:
    """给一次推理请求定出 `x-freecode-conversation`。

    ## 优先级

      1. 调用方显式传入的 `hint`（网关已从下游头解析出来的会话 id）
      2. 按「installation + 对话内容指纹」确定性派生

    ## 为什么用内容指纹而不是随机 UUID

    下游（OpenAI / Anthropic 客户端）每次多轮请求都会把**整段历史**重发一遍。
    对同一段对话，其前缀消息是稳定的，所以「最后一条 user 消息 + 系统提示的
    哈希」在多轮之间会变化，但把**第一条 user 消息**纳入哈希就能稳定映射到
    同一个 conversation —— 这正是上游 relay 的行为（一个聊天窗口一个 id）。

    ## 格式：必须是 `ses_<26>`，不是 UUID（2026-12-28 修正）

    真实客户端发的 conversation 是**引擎的 session ID**，形态为：

        ses_1a2b3c4d5e6fZx8Qw3RtYuIpO

    旧实现派生的是 UUID v4：

        8a4555a4-99aa-44c9-ac80-e94def6a4af3

    两者在**每一个维度**上都不同：前缀、长度（30 vs 36）、字符集
    （base62+hex vs hex+连字符）、连字符位置。

    更要紧的是**比特级统计特征**：UUID v4 的第 13 位恒为 `4`、第 17 位恒为
    `8~b`（版本位 + 变体位），而引擎生成的是**伪随机 hex**（前 12 位 hex
    是「毫秒时间戳按位取反」后的值）。风控若对 conversation id 做格式分布
    统计（识别「一次性会话刷量」是最自然的用法），UUID 形态是一条非常
    醒目的异常特征 —— 一眼就能看出不是官方客户端。

    引擎的生成算法（`opencode.exe` @180473554）：

        var m=26, D="0123456789A-Za-z", l=0, s=0;
        function rK(n, r=Date.now()){
          if(r!==l) l=r, s=0;
          s++;
          let o = BigInt(r)*0x1000n + BigInt(s);
          let a = n ? ~o : o;
          let i = Array.from({length:6},(_,f)=>
                Number(a >> BigInt(40-8*f) & 0xffn).toString(16).padStart(2,"0")
            ).join("");
          let c = crypto.getRandomValues(new Uint8Array(m-12));
          return i + Array.from(c, p => D[p%62]).join("");
        }
        sessionID = "ses_" + rK(true)

    即：**12 位 hex**（6 字节，内含毫秒时间戳的按位取反）+ **14 位 base62**
    （14 个随机字节各取 `% 62`）。

    我们复刻这个算法（见 `_make_session_id`），但**随机部分用真随机**，
    时间戳部分用真实当前时间 —— 与真实客户端同构。
    """
    text = str(hint or "").strip()
    if text:
        return text
    key_text = _conversation_seed(body)
    cache_key = (str(installation_id or ""), key_text)
    with _CONVERSATION_LOCK:
        cached = _CONVERSATION_CACHE.get(cache_key)
        if cached:
            return cached
    # 时间戳取「本对话首次出现」的时刻，而不是每次请求都取当前时间 ——
    # 否则同一段对话的多轮请求会得到不同的 id（那正是「一次性会话」形态）。
    value = _make_session_id(conversation_created_at_of(cache_key))
    with _CONVERSATION_LOCK:
        if len(_CONVERSATION_CACHE) >= _CONVERSATION_CACHE_MAX:
            # 简单 FIFO 淘汰：对话 id 不需要长期记忆，512 条足够覆盖并发会话。
            for old in list(_CONVERSATION_CACHE)[: _CONVERSATION_CACHE_MAX // 4]:
                _CONVERSATION_CACHE.pop(old, None)
        _CONVERSATION_CACHE[cache_key] = value
    return value


def _conversation_seed(body: dict) -> str:
    """从请求体里取「这段对话的身份」：系统提示 + 第一条 user 消息。

    取不到就退回整个请求体的哈希（保证仍然稳定，不会每请求换一个 id）。
    """
    if not isinstance(body, dict):
        return json.dumps(body, ensure_ascii=False, sort_keys=True)[:2000]
    parts: list[str] = []
    system = body.get("system")
    if isinstance(system, str):
        parts.append("s:" + system)
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append("s:" + str(block.get("text") or ""))
    messages = body.get("messages")
    if isinstance(messages, list):
        for item in messages:
            if not isinstance(item, dict):
                continue
            if str(item.get("role") or "") != "user":
                continue
            content = item.get("content")
            if isinstance(content, str):
                parts.append("u:" + content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append("u:" + str(block.get("text") or ""))
            break  # 只取第一条 user 消息，多轮之间它稳定
    if not parts:
        return json.dumps(body, ensure_ascii=False, sort_keys=True)[:2000]
    return "\x00".join(parts)[:4000]


def _infer_headers(access_token: str, dpop_jwk: dict, *, installation_id: str,
                   identity: str, conversation_id: str = "",
                   resumable: bool = False,
                   subject: str = "", model: str = "",
                   subagent: str = "", utility_model: bool = False,
                   prompt_id: str = "", stream: bool = False,
                   cookie: str = "") -> dict:
    """推理请求头 —— 逐项对齐客户端 relay → authenticatedResponse → sendRequest。

    客户端在 `/api/workspace/inference/v1/messages` 上实际发的是：

        user-agent / x-freecode-version / x-freecode-platform /
        x-freecode-architecture / x-freecode-device-label / x-freecode-timezone
        x-freecode-installation / x-freecode-machine-identity
        authorization: DPoP <access>
        dpop: <proof>
        accept: application/json                     ← 流式非流式相同
        content-type: application/json
        accept-encoding: identity                    ← 模型 POST 强制
        x-freecode-surface: desktop
        x-freecode-desktop-funded-catalog: 1
        x-freecode-analytics-subject: <user id>      ← 已知账号时
        x-freecode-conversation / x-freecode-conversation-created-at
        x-freecode-subagent                          ← 子代理场景
        x-freecode-utility-model-request             ← utility 场景
        x-freecode-inference-progress: 1             ← 有队列/回退回调时
        x-freecode-resumable: 1                      ← 支持断点续传时
        x-freecode-ember-fallback-v1: 1              ← 仅 ember 模型
        x-freecode-attention: watching|visible|away  ← 客户端 rc.2045 新增

    ## 为什么**没有** `stream` 参数了（2026-12-28 修正）

    旧实现按「流式 → `accept: text/event-stream`」分流。**这是错的。**

    逐字节复核客户端 44.9.3 的 `runtime.mjs`：

      * relay 构造上游头块的 `headers2`（@1752676）里**完全没有 accept**；
      * `sendRequest`（@1682398）里 `const defaults={accept:"application/json"}`，
        再 `const authenticated={...defaults,...headers2}`。

    因为 `headers2` 没有 accept，`defaults` 恒生效 —— 客户端发往上游的推理
    POST **无论流式非流式，accept 都是 `application/json`**。

    `text/event-stream` 只出现在两个**别的**地方：

      * 客户端**读响应**时的 content-type 判断；
      * resume / probe 请求用的
        `application/vnd.freecode.inference-progress`（目标路径是
        `/api/workspace/inference/v1/resume`，不是主 POST）。

    保留 `stream` 参数反而危险：它让人以为「流式就该发 event-stream」。
    直接删掉，让类型层面就不可能再写错。

    ⚠️ `x-freecode-conversation` 是**硬条件**：不带它上游一律回
    403 `desktop_client_required`（详见 `CONVERSATION_HEADER` 的实测矩阵）。
    `conversation_id` 为空时这里会补一个由 `conversation_for()` 派生的稳定值。

    ## 为什么**不**发这五个头

    `x-freecode-prompt-id` / `x-freecode-engine-session` /
    `x-freecode-engine-prompt` / `x-freecode-account-turn` /
    `x-freecode-account-turn-kind`

    这五个头在客户端里**只被读、从不被发往上游**（2026-12-27 逐处核对
    `runtime.mjs` 的 relay 段确认）：

      * `x-freecode-prompt-id` —— 客户端只从下游引擎**读**它，用于本地
        funded-prompt 计数与回执窗口计算；relay 不转发。
      * `x-freecode-engine-session` —— 客户端用它判断「子代理 id 是否等于
        会话 id」（`child === session`），只在本地做这个比较。
      * `x-freecode-engine-prompt` —— 客户端把它当作 `turns.begin()` 的
        一个**函数参数**（用来判断 compacted 形态），不是请求头。
      * `x-freecode-account-turn` —— 客户端发的是它**自己向上游申领到的
        slot**（`headers2[accountTurns.header] = step.slot`），下游给的
        原始值只用来查租约、不会原样转发。
      * `x-freecode-account-turn-kind` —— 客户端只在 compaction 场景发
        字面量 `"compaction"`，从不发 `"primary"`。

    网关没有上游的 turn 租约体系，**拿不到真实 slot**；把下游给的任意值
    当 slot 发上去，等于向上游报一个它从未签发过的槽位号，比不发更糟。
    所以这五个头一律不发。

    ## 为什么 `ember-fallback-v1` 要按模型条件化

    客户端 relay 的代码是：

        if (emberFallback && route === "/v1/messages" && isEmber)
          headers2[emberFallback.capabilityHeader] = "1";

    `isEmber` 由**请求体里的 model** 决定。也就是说：官方客户端请求 `free`
    时**不发**这个头，只有请求 `muse-ember` 才发。恒发它，等于告诉上游
    「我不管请求什么模型，都声称自己有 ember 能力」——这是一条一眼假的特征。

    ## 为什么 `inference-progress` 要发

    客户端在有队列回调（`onAccountQueue`）或模型回退回调时恒发 `1`。
    desktop 场景这两个回调都有（`accountQueue(...)` / `onModelFallback`），
    所以真实 desktop 流量**一定带**这个头。带它上游才会走排队准入流程，
    从而在槽位满时先排队而不是立刻回 429。
    """
    # 网页通道：带浏览器会话 Cookie 时走网页头（不带 DPoP）。
    if cookie:
        return _browser_infer_headers(cookie, stream=stream,
                                      conversation_id=conversation_id,
                                      prompt_id=prompt_id)
    url = endpoints.api_origin() + endpoints.MESSAGES_PATH
    headers = protocol.client_headers(installation_id, identity=identity)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "POST", url, access_token=access_token),
        "content-type": "application/json",
        # ⚠️ `accept` 恒为 application/json —— **流式也是**。
        #
        # 客户端的 relay 段（runtime.mjs @1752676）构造 `headers2` 时**完全没有**
        # 设置 accept；最终取值来自 `sendRequest`（@1682398）的
        #     const defaults={accept:"application/json"};
        #     const authenticated={...defaults,...headers2};
        # 因为 `headers2` 里没有 accept，`defaults` 生效。
        #
        # 旧实现按「流式 → text/event-stream」分流是**错的**：
        # 真实桌面端发往上游的推理 POST（无论流式非流式）accept 都是
        # application/json。`text/event-stream` 只出现在客户端**响应侧**的
        # content-type 判断里，以及 resume/probe 请求用的
        # `application/vnd.freecode.inference-progress` —— 都不是主推理 POST。
        #
        # 这是「浏览器伪装成 CLI」之外另一条一眼假的特征：同一个端点，
        # 请求体带 `stream: true`，accept 却不是 event-stream。
        "accept": "application/json",
        # 模型 POST 上客户端强制 identity（它自己做 gzip 压请求体，
        # 不需要传输层再压一层响应）。
        "accept-encoding": "identity",
        "x-freecode-surface": "desktop",
        # 桌面 relay 在 /v1/messages 上恒发这个头。
        "x-freecode-desktop-funded-catalog": "1",
    })
    conversation = str(conversation_id or "").strip()
    if conversation:
        headers[CONVERSATION_HEADER] = conversation
        # 客户端这里是**透传**下游给的创建时间（稳定值）。我们没有下游，
        # 就按 conversation 派生一个稳定值 —— 不能每次都填当前毫秒：
        # 那会让上游看到「同一个会话每轮都在重建」，与客户端形态不符。
        headers[CONVERSATION_CREATED_AT_HEADER] = str(
            conversation_created_at(conversation))
    if resumable:
        headers["x-freecode-resumable"] = "1"
        # 客户端的 `x-freecode-resumable` 与「body 有没有压过 gzip」**无关**：
        #
        #     const resumable = directPrompt
        #       && headers2?.["x-freecode-surface"] === "desktop"
        #       && (onAccountQueue || onModelFallback);
        #     ...
        #     if(resumable) requestHeaders["x-freecode-resumable"] = "1";
        #
        # 桌面主推理路径（不是子代理、不是 utility）**恒发**这个头，哪怕 body
        # 小到没压 gzip。真正的 resume 三头才是「压成功才发」
        # （`strictPreHeaderProbe = candidateV2 && payload2.compressed`），
        # 那部分在 `_apply_resume_v2()` 里做 —— 必须等压缩结果出来才能定。
        #
        # ⚠️ 2026-12-29 修正：旧实现把 `x-freecode-resumable` 绑在
        # 「gzip 压成功」上，导致小请求（< 2 KiB）少了这个头，
        # 与客户端形态不一致（客户端小请求也发）。
    if subject:
        # 客户端 `authenticatedResponse` 在已知账号主体时带这个头
        # （`if(subject)requestHeaders["x-freecode-analytics-subject"]=subject`）。
        # 上游用它把请求归到账号维度；不带就是「匿名设备流量」，
        # 而匿名设备流量正是它做限流时最容易一刀切的那一类。
        #
        # ⚠️ 与客户端的一处**有意分歧**：真实桌面端走 relay 时并不传
        # `subject`，所以推理路径上它其实不发这个头（只在 telemetry /
        # trajectories / websocket 上发）。这里仍然发 —— 上游按账号维度
        # 归因对限流更友好，且实测带它稳定 200。
        headers["x-freecode-analytics-subject"] = str(subject)
    # `x-freecode-attention`（客户端 rc.2045 新增）。
    #
    # 客户端 relay（runtime.mjs @1237928）：
    #
    # ```js
    # try{
    #   let ke = u?.();          // readDesktopAttention() —— 桌面主进程注入
    #   (ke==="watching"||ke==="visible"||ke==="away") && (D["x-freecode-attention"]=ke)
    # }catch{}
    # ```
    #
    # 桌面实现（`desktop/attention.cjs`）：
    # ```js
    # if(!win||win.isDestroyed()) return;                      // 窗口没了才不发
    # if(!win.isVisible()||win.isMinimized()) return "away";
    # const t = powerMonitor.getSystemIdleState(180);
    # if(t==="idle"||t==="locked") return "away";
    # if(t==="active") return win.isFocused() ? "watching" : "visible";
    # ```
    # 注入条件 `me = app.isPackaged && !FREECODE_HOME && updateBuild` —— 正式
    # 安装包恒真 → **客户端在模型 POST 上总是带这个头**。
    #
    # 云端没有窗口状态，**对齐**：恒发，默认取 `watching`（= 客户端活跃形态），
    # 可用 `FREECODE_ATTENTION` 覆盖为 `visible`/`away`。
    headers["x-freecode-attention"] = endpoints.attention_state()
    # 队列准入：客户端 desktop 场景恒发（onAccountQueue 存在时）。
    headers["x-freecode-inference-progress"] = "1"
    # 子代理（1 主 + N 子）场景：客户端 relay 转发的是子代理 id 本身
    # （`if(subagent)headers2["x-freecode-subagent"]=subagent`）。
    if subagent:
        headers["x-freecode-subagent"] = str(subagent)
    if utility_model:
        headers["x-freecode-utility-model-request"] = "1"
    # ember 能力头：**只有请求 ember 模型时才带**（客户端 relay 的判定是
    # `body?.model === "muse-ember" || body?.model === "freecode/muse-ember"`）。
    if _is_ember_model(model):
        headers.update(EMBER_CAPABILITY_HEADER)
    return headers


def _is_ember_model(model: str) -> bool:
    """请求的模型是不是 ember（客户端 relay 的 `isEmber` 判定）。"""
    text = str(model or "").strip().lower()
    if not text:
        return False
    text = text.split(":")[0]
    if text.startswith("freecode/"):
        text = text[len("freecode/"):]
    return text in ("muse-ember", "ember")


#: conversation → 创建时间（毫秒）的稳定映射。
#:
#: ## 客户端的真实语义（2026-12-28 复核客户端 44.9.3）
#:
#: 引擎侧 `tui-v2/server.mjs` 的 model.request hook：
#:
#:     const { conversationId, createdAt } = await conversationRoot(sessionID);
#:     headers["x-freecode-conversation"] = conversationId;
#:     if (createdAt !== void 0)
#:         headers["x-freecode-conversation-created-at"] = String(createdAt);
#:
#: `createdAt` 是引擎 **session 的创建时刻**（`root.time.created`，毫秒），
#: 在这个 session 的整个生命周期里**恒定**；fork/继承时会取父 session 的值。
#:
#: ## 为什么不能用哈希派生
#:
#: 旧实现用 `sha256(conversation)` 取一个 30 天内的随机偏移当创建时间。那是个
#: **与真实时间线无关的伪值** —— 一个刚开的新会话可能报「20 天前创建」，
#: 而上游按「会话存活时长 / 新旧程度」做风控时，这是自相矛盾的特征。
#:
#: 正确做法是复刻客户端语义：**第一次见到这个 conversation 的时刻**就是它的
#: 创建时刻，之后一直复用。这与「引擎在 session 创建那一刻记下 time.created」
#: 完全等价。
#:
#: 边界：进程重启后缓存丢失，会重新取当前时刻。这与真实客户端略有差别
#: （真实客户端持久化 session），但**远好于**哈希伪值 —— 上游看到的是
#: 「会话创建于本次请求前不久」，而不是「20 天前」。
_CONVERSATION_CREATED_CACHE: dict[str, int] = {}
_CONVERSATION_CREATED_LOCK = threading.Lock()

#: 对话「首次出现时刻」的缓存。键是 (installation_id, 对话内容指纹)。
#:
#: 与 `_CONVERSATION_CREATED_CACHE` 分开：前者按 **conversation id** 索引
#: （下游显式给了 id 时用），后者按**对话内容**索引（我们自己派生 id 时用）。
#: 两者最终得到的是同一个时刻。
_CONVERSATION_BIRTH_CACHE: dict[tuple[str, str], int] = {}
_CONVERSATION_BIRTH_LOCK = threading.Lock()


def conversation_created_at_of(cache_key: tuple[str, str]) -> int:
    """某个对话（按内容指纹标识）的「首次出现时刻」，毫秒。

    同一段对话的多轮请求反复调用都返回同一个值。
    """
    with _CONVERSATION_BIRTH_LOCK:
        cached = _CONVERSATION_BIRTH_CACHE.get(cache_key)
        if cached:
            return cached
        value = int(time.time() * 1000)
        if len(_CONVERSATION_BIRTH_CACHE) >= _CONVERSATION_CACHE_MAX:
            for old in list(_CONVERSATION_BIRTH_CACHE)[: _CONVERSATION_CACHE_MAX // 4]:
                _CONVERSATION_BIRTH_CACHE.pop(old, None)
        _CONVERSATION_BIRTH_CACHE[cache_key] = value
        return value


def conversation_created_at(conversation: str) -> int:
    """`x-freecode-conversation-created-at` 的值（毫秒，稳定）。

    = 该 conversation **首次被本进程观察到**的时刻。

    同一个 conversation 反复调用返回同一个值；不同 conversation 互不影响。
    """
    key = str(conversation or "")
    with _CONVERSATION_CREATED_LOCK:
        cached = _CONVERSATION_CREATED_CACHE.get(key)
        if cached:
            return cached
        value = int(time.time() * 1000)
        if len(_CONVERSATION_CREATED_CACHE) >= 4096:
            # 淘汰最旧的一批（dict 保序）。用「首次见到的时间」当淘汰依据，
            # 这样留下的都是最近活跃的会话。
            for old in list(_CONVERSATION_CREATED_CACHE)[:1024]:
                _CONVERSATION_CREATED_CACHE.pop(old, None)
        _CONVERSATION_CREATED_CACHE[key] = value
        return value

def _maybe_gzip(payload: dict, headers: dict) -> tuple[bytes, dict]:
    """模型 POST 请求体压缩 —— 复刻客户端 `compressModelPostBody`。

    客户端规则：
      - 只在 `/v1/messages` POST 上做
      - **上游声明支持 gzip 才做**（`serverSupportsRequestGzip`）
      - 原始体 >= 2 KiB 才压（`MODEL_POST_GZIP_THRESHOLD_BYTES = 2048`）
      - gzip level 1（要的是快，不是最小）
      - 压完不比原始小就放弃
      - 压了才加 `content-encoding: gzip`，并删掉 content-length

    ## ⚠️ 「上游声明支持 gzip」这一条是 2026-12-28 补上的关键条件

    客户端的 `preparePayload`：

    ```js
    async function preparePayload(attemptMeta, signal){
      if(!modelPostPath || !serverSupportsRequestGzip)
        return {body, rawBody, headers, compressed:false};
      ...
    }
    ```

    `serverSupportsRequestGzip` 只在**收到上游的能力声明**后才为 true：

    ```js
    const requestEncoding = response.headers?.get?.("x-freecode-request-encoding");
    if(resumeProtocol==="2"){ serverSupportsResumeV2=true; serverSupportsRequestGzip=true }
    else if(requestEncoding?.split(",").some(v=>v.trim().toLowerCase()==="gzip")){
      serverSupportsRequestGzip=true
    }
    ```

    实测上游在 **`GET /api/auth/get-session`** 的响应里声明：

        x-freecode-request-encoding: gzip
        x-freecode-resume-protocol: 2

    **推理请求的响应里没有这两个头**。所以客户端的时序是：
    先 get-session（拿能力声明）→ 之后的推理请求才可能压 gzip。

    旧实现**无条件压缩**（一到 2 KiB 就压），等于：
      * 协议上：赌上游支持（虽然实测支持，但依赖是隐式的）；
      * 形态上：进程刚启动的第一个请求就压，而客户端此时还没协商过。

    ## 为什么值得做

    长上下文请求体动辄几百 KB，不压会让上行带宽与时延都劣化；更重要的是
    **官方客户端压、我们不压**本身就是一条可被动观测的差异。
    """
    if not capabilities.Capabilities.request_gzip():
        # 还没协商到上游的 gzip 支持 —— 与客户端一致，不压。
        raw = json.dumps(payload, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
        return raw, headers
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) < GZIP_THRESHOLD_BYTES:
        return raw, headers
    import gzip as _gzip

    compressed = _gzip.compress(raw, compresslevel=1)
    if len(compressed) >= len(raw):
        return raw, headers
    next_headers = dict(headers)
    next_headers["content-encoding"] = "gzip"
    for key in list(next_headers):
        if key.lower() == "content-length":
            next_headers.pop(key, None)
    return compressed, next_headers


def _attempt_meta(attempt_id: str, created_at_ms: int) -> dict:
    """构造 `freecode_attempt` body 字段（客户端 @1715486）。

    ```js
    const attemptMeta = candidateV2
      ? {id: attemptId, protocol: 2, created_at_ms: attemptCreatedAtMs}
      : void 0;
    ```

    字段：

      * `id`            —— `crypto.randomUUID()`
      * `protocol`      —— **数字** `2`（⚠️ 不是字符串！2026-12-28 实测：
        body 里写 `"2"` 而头齐全时，上游报 `Invalid resumable attempt
        payload`。头 `x-freecode-resume-protocol` 才是字符串 `"2"`，
        body 字段是数字 —— 两者类型不同）
      * `created_at_ms` —— `Math.trunc(dpopNow())`（DPoP 时钟的当前毫秒）

    客户端把它加在 body 的**最外层**（`{...body, freecode_attempt: attemptMeta}`），
    JSON 序列化时排在**所有原有字段之后**（对象展开顺序）。
    """
    return {"id": str(attempt_id), "protocol": 2,
            "created_at_ms": int(created_at_ms)}


def _with_attempt(payload: dict, attempt_meta: dict) -> dict:
    """给 body 加上 `freecode_attempt`（保持客户端的字段顺序：追加在末尾）。"""
    out = dict(payload or {})
    out["freecode_attempt"] = attempt_meta
    return out


def _apply_resume_v2(body: dict, headers: dict, *,
                     resumable: bool) -> tuple[bytes, dict, dict | None]:
    """resume v2 的完整形态 —— 客户端 `authenticatedResponse` 的复刻。

    返回 `(请求体字节, 请求头, attempt_meta)`。

    ## 客户端的原逻辑（runtime.mjs @1710400 起）

    ```js
    const resumable  = directPrompt && surface==="desktop"
                    && (onAccountQueue || onModelFallback);
    const candidateV2 = resumable && serverSupportsResumeV2
                    && isPlainJsonObject(body);
    const attemptId   = candidateV2 ? crypto.randomUUID() : void 0;
    const attemptCreatedAtMs = candidateV2 ? Math.trunc(dpopNow()) : void 0;
    const attemptMeta = candidateV2
        ? {id: attemptId, protocol: 2, created_at_ms: attemptCreatedAtMs}
        : void 0;

    // preparePayload：协商到 gzip 才尝试压缩
    const payload = await preparePayload(attemptMeta, signal);
    const strictPreHeaderProbe = Boolean(candidateV2 && payload.compressed);

    // 请求头
    if(resumable)         requestHeaders["x-freecode-resumable"] = "1";
    if(strictPreHeaderProbe){
      requestHeaders["x-freecode-resume-id"]         = attemptId;
      requestHeaders["x-freecode-resume-protocol"]   = "2";
      requestHeaders["x-freecode-resume-created-at"] = String(attemptCreatedAtMs);
    }

    // 请求体
    body: strictPreHeaderProbe ? payload.body
        : candidateV2          ? body          // ← 没压成功：attempt 被摘掉
        : payload.body,
    ```

    ## 三条硬规则

    1. **`candidateV2` 要求 `resumable`** —— 子代理 / utility 请求
       （客户端 relay 里 `reconnect` 为 false → `retryUnsentPrompt` 未设 →
       `directPrompt` 为 false）**没有** attempt、**没有** resume 三头、
       **没有** `x-freecode-resumable`。
    2. **attempt 与 resume 三头必须同时在/不在** —— 上游对两者的组合做严格
       校验（2026-12-28 实测）：body 有 attempt 而头缺 → 400
       `Invalid resumable attempt payload`；头有而 body 无 → 400
       `Invalid resumable attempt headers`。
    3. **没压成功就不能带 attempt** —— 客户端在 `strictPreHeaderProbe` 为假
       时把 body 换回**不带 attempt** 的原 body（上面的 `candidateV2 ? body`）。
       实测：未 gzip + 完整头 → 409 `prompt_submission_ended`。

    ## 时间戳口径

    `created_at_ms` 用 **DPoP 校准时钟**（`protocol.now_ms()`），
    对应客户端的 `Math.trunc(dpopNow())`。上游只容忍 2 秒偏差，用裸墙钟
    在服务器时钟有漂移时会与 DPoP 的 `iat` 自相矛盾。
    """
    attempt_meta = None
    payload = body
    if resumable and capabilities.Capabilities.resume_v2():
        attempt_meta = _attempt_meta(str(uuid.uuid4()), protocol.now_ms())
        payload = _with_attempt(body, attempt_meta)
    content, headers = _maybe_gzip(payload, headers)
    if attempt_meta is not None and headers.get("content-encoding") != "gzip":
        # 没压成功 → 摘掉 attempt 重算明文体（否则上游判 payload 错）。
        content, headers = _maybe_gzip(body, headers)
        attempt_meta = None
    if attempt_meta is not None:
        headers["x-freecode-resume-id"] = attempt_meta["id"]
        headers["x-freecode-resume-protocol"] = capabilities.RESUME_PROTOCOL_V2
        headers["x-freecode-resume-created-at"] = str(attempt_meta["created_at_ms"])
    return content, headers, attempt_meta


def _turn_request(action: str, access_token: str, dpop_jwk: dict, slot: str, *,
                  installation_id: str = "", identity: str = "") -> dict:
    """account-turn 租约操作（客户端 `trackAccountTurns.send`）。

    客户端（runtime.mjs @1738760）：

    ```js
    const reply = await auth.request("/api/workspace/account-slots/turn",{
      method:"POST", body:{turn:run.slot, action}, expectedUserId,
      signal:AbortSignal.timeout(5e3), headers:{"x-freecode-surface":"desktop"}});
    ```

    `action` ∈ `{"renew", "release"}`：
      * `release` —— 客户端只 `cancel()` 掉 body，不读内容；
      * `renew`   —— 客户端读 JSON，看 `active` 字段；`active === false`
        表示「这个 turn 当前没有活跃租约」，客户端据此隐藏「模型请求中」的指示。
    """
    url = endpoints.api_origin() + "/api/workspace/account-slots/turn"
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "POST", url,
                                    access_token=str(access_token)),
        "content-type": "application/json",
        "accept": "application/json",
        "x-freecode-surface": "desktop",
    })
    payload = json.dumps({"turn": str(slot), "action": str(action)})
    try:
        response = transport.request("POST", url, headers=headers,
                                     content=payload.encode("utf-8"),
                                     timeout=turns.TURN_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode 槽位%s失败（忽略）：%s", action, exc)
        return {"ok": False, "active": None, "status": 0}
    status = int(response.status_code or 0)
    active = None
    if status < 400:
        try:
            body = json.loads(response.text or "{}")
            if isinstance(body, dict) and "active" in body:
                active = bool(body.get("active"))
        except ValueError:
            active = None
    else:
        logger.debug("FreeCode 槽位%s HTTP %d（忽略）", action, status)
    return {"ok": status < 400, "active": active, "status": status}


def release_turn(access_token: str, dpop_jwk: dict, slot: str, *,
                 installation_id: str = "", identity: str = "") -> bool:
    """释放一个 account-turn 槽位（客户端 `notify(turn, "release")`）。

    ## 为什么要做

    槽位是上游按账号计数的并发配额。不释放的话，槽位会一直占着，
    直到上游的超时回收（客户端的 `touch()` 设的是 `2 * renewMs = 90s`）。
    客户端在**请求结束**时就释放了，云端也应当如此 —— 否则高频请求会把
    自己的槽位配额占满，反而触发上游的 `model_account_concurrency_limited`。

    ## 失败不致命

    释放失败只影响配额回收，不影响已经拿到的响应。所以这里吞掉异常，
    只记 debug 日志。
    """
    if not slot:
        return False
    return bool(_turn_request("release", access_token, dpop_jwk, slot,
                              installation_id=installation_id,
                              identity=identity).get("ok"))


def renew_turn(lease) -> bool:
    """续租一个 account-turn 槽位（客户端 `notify(turn, "renew")`）。

    ## 为什么云端也要续租（2026-12-29 对齐客户端）

    客户端的 `trackAccountTurns.touch()` 把租约超时设成 `2 * renewMs = 90s`，
    而**真正**的续租来自下游引擎调用本地 relay 的 `/account-turn`
    （`action:"renew"`），relay 再转发给上游：

    ```js
    await auth.request("/api/workspace/account-slots/turn",{
      method:"POST", body:{turn:run.slot, action:"renew"}, …});
    ```

    云端没有下游引擎，但**长回复会超过 90 秒**（思考型模型尤其常见）。
    超过 90 秒后上游会回收槽位，于是同一个账号的并发配额被「僵尸槽位」占满，
    后续请求开始报 `model_account_concurrency_limited`。

    所以云端自己按 45 秒（客户端的 `accountTurnRenewMs`）续租一次，
    语义与客户端一致：只要请求还在跑，槽位就一直有效。
    """
    if lease is None or not getattr(lease, "access_token", ""):
        return False
    result = _turn_request("renew", lease.access_token, lease.dpop_jwk,
                           lease.slot, installation_id=lease.installation_id,
                           identity=lease.identity)
    if result.get("active") is False:
        # 上游说这个 turn 当前没有活跃租约 —— 记一条，便于排查配额账目。
        logger.info("FreeCode 槽位续租：上游报告 turn=%s 无活跃租约", lease.slot)
    return bool(result.get("ok"))


def _renew_callback(lease) -> bool:
    """续租心跳的回调（注册到 `turns`）。"""
    return renew_turn(lease)


#: 续租心跳线程（懒启动）。
turns.set_renew_callback(_renew_callback)


def resume_probe(access_token: str, dpop_jwk: dict, resume_id: str, *,
                 installation_id: str = "", identity: str = "",
                 offset: int = 0) -> dict:
    """探测一个 resume 会话的状态（客户端 `probePreHeaderResume`）。

    客户端的形状（runtime.mjs @1707649）：

    ```js
    const headers2 = {
      accept: inferenceProgressType,          // application/vnd.freecode.inference-progress
      "accept-encoding": "identity",
      "x-freecode-resume-offset": "0",
      "x-freecode-resume-probe": "1",
      "x-freecode-resume-created-at": String(stream.createdAtMs)
    };
    ```

    判定（@1709005 / @1709312）：

    * `404` + `x-freecode-resume-state: unknown` + `x-freecode-resume-id` 匹配
      + `x-freecode-resume-protocol: 2` → **unknown**（这个 resume id 不存在）
    * `200` + content-type 是 inference-progress + `x-freecode-resume-id` 匹配
      + `x-freecode-resume-offset == "0"` → **attached**（会话还在，可以续）
    * 其它 → **failed**

    ## ⚠️ 实测修正（2026-12-28）

    上游对**不同的头组合**反应不同：

    | 头 | 结果 |
    |---|---|
    | `accept: application/vnd.freecode.inference-progress` + `x-freecode-resume-id` + `x-freecode-resume-offset: 0` | **200**，返回 `x-freecode-resume-offset: 0` |
    | 再加 `x-freecode-resume-probe: 1` | **410 Gone** |
    | 再加 `x-freecode-resume-protocol: 2` | **410 Gone** |
    | `POST` 而非 `GET` | 404 |

    即：**resume 端点只接受最小头集**（accept + resume-id + offset）。
    `x-freecode-resume-probe` / `-protocol` 是**主 POST** 用的，不能带到
    resume 端点上去。

    返回值：

        {"kind": "attached"|"unknown"|"failed", "status": int,
         "resume_id": str, "offset": str, "raw": bytes}
    """
    url = endpoints.api_origin() + "/api/workspace/inference/v1/resume"
    headers = protocol.client_headers(installation_id, identity=identity)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url,
                                    access_token=str(access_token)),
        "accept": capabilities.PROGRESS_CONTENT_TYPE,
        "accept-encoding": "identity",
        "x-freecode-resume-id": str(resume_id or ""),
        "x-freecode-resume-offset": str(int(offset or 0)),
    })
    try:
        response = transport.request("GET", url, headers=headers,
                                     timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode resume 探测失败：%s", exc)
        return {"kind": "failed", "status": 0, "resume_id": str(resume_id or ""),
                "offset": "", "raw": b""}
    sync_clock(dict(response.headers))
    rh = {str(k).lower(): str(v) for k, v in dict(response.headers).items()}
    status = int(response.status_code or 0)
    if status == 404 and rh.get("x-freecode-resume-state") == "unknown" \
            and rh.get("x-freecode-resume-id") == str(resume_id or ""):
        return {"kind": "unknown", "status": status,
                "resume_id": str(resume_id or ""), "offset": "", "raw": b""}
    if status == 200 and response.headers.get("content-type", "").startswith(
            capabilities.PROGRESS_CONTENT_TYPE) \
            and rh.get("x-freecode-resume-id") == str(resume_id or "") \
            and rh.get("x-freecode-resume-offset") == str(int(offset or 0)):
        return {"kind": "attached", "status": status,
                "resume_id": str(resume_id or ""),
                "offset": rh.get("x-freecode-resume-offset", ""),
                "raw": response.content}
    return {"kind": "failed", "status": status, "resume_id": str(resume_id or ""),
            "offset": rh.get("x-freecode-resume-offset", ""), "raw": b""}


def _resume_headers(access_token: str, dpop_jwk: dict, resume_id: str,
                    offset: int, *, installation_id: str = "",
                    identity: str = "") -> dict:
    """续传请求的头（客户端 `resumeInference` 的 `headers2` + `inferenceControl`）。

    客户端（runtime.mjs @1704284）：

    ```js
    const headers2 = {
      accept: inferenceProgressType,          // application/vnd.freecode.inference-progress
      "accept-encoding": "identity",
      "x-freecode-resume-offset": String(offset)
    };
    // inferenceControl 固定补 {"x-freecode-resume-id": stream.id, ...headers2}
    ```

    ⚠️ 续传请求**不带** `x-freecode-resume-probe` / `-created-at` ——
    那两个只在「写前探针」里出现（客户端 `probePreHeaderResume`）。
    """
    url = endpoints.api_origin() + "/api/workspace/inference/v1/resume"
    headers = protocol.client_headers(installation_id, identity=identity)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url,
                                    access_token=str(access_token)),
        "accept": capabilities.PROGRESS_CONTENT_TYPE,
        "accept-encoding": "identity",
        "x-freecode-resume-id": str(resume_id or ""),
        "x-freecode-resume-offset": str(int(offset or 0)),
    })
    return headers


def resume_offset_request(access_token: str, dpop_jwk: dict, resume_id: str, *,
                          offset: int = 0,
                          installation_id: str = "", identity: str = "") -> dict:
    """从指定字节偏移续传一个进行中的推理流（客户端 `resumeInference`）。

    客户端的形状（runtime.mjs @1704284）：

    ```js
    const headers = {
      accept: inferenceProgressType,          // application/vnd.freecode.inference-progress
      "accept-encoding": "identity",
      "x-freecode-resume-offset": String(offset)
    };
    // 由 inferenceControl 补上 {"x-freecode-resume-id": stream.id, ...headers}
    ```

    判定（@1705974）：

    * `410` → **expired**（会话已过期，不可续）
    * 非 200 / content-type 不对 / resume-id 不匹配 / offset 不匹配
      → `Invalid inference resume response`
    * 其它 → attached，返回响应体（继续读准入帧）

    ## ⚠️ 与 `resume_probe` 的区别

    * `resume_probe` —— 探测会话**是否存在**（offset 固定 0，判定三态）
    * `resume_offset_request` —— **真的**从某偏移续传（返回流）

    两者都打同一个端点 `/api/workspace/inference/v1/resume`，都是 GET。
    """
    url = endpoints.api_origin() + "/api/workspace/inference/v1/resume"
    headers = _resume_headers(access_token, dpop_jwk, resume_id, offset,
                              installation_id=installation_id, identity=identity)
    try:
        response = transport.request("GET", url, headers=headers,
                                     timeout=INFER_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode resume 续传失败：%s", exc)
        return {"kind": "failed", "status": 0, "resume_id": str(resume_id or ""),
                "offset": "", "raw": b""}
    sync_clock(dict(response.headers))
    rh = {str(k).lower(): str(v) for k, v in dict(response.headers).items()}
    status = int(response.status_code or 0)
    if status == 410:
        return {"kind": "expired", "status": status,
                "resume_id": str(resume_id or ""), "offset": "", "raw": b""}
    if status == 200 \
            and response.headers.get("content-type", "").startswith(
                capabilities.PROGRESS_CONTENT_TYPE) \
            and rh.get("x-freecode-resume-id") == str(resume_id or "") \
            and rh.get("x-freecode-resume-offset") == str(int(offset or 0)):
        return {"kind": "attached", "status": status,
                "resume_id": str(resume_id or ""),
                "offset": rh.get("x-freecode-resume-offset", ""),
                "raw": response.content}
    return {"kind": "invalid", "status": status, "resume_id": str(resume_id or ""),
            "offset": rh.get("x-freecode-resume-offset", ""), "raw": b""}


def stop_inference(access_token: str, dpop_jwk: dict, resume_id: str, *,
                   installation_id: str = "", identity: str = "") -> bool:
    """终止一个进行中的推理流（客户端 `stopInference`）。

    客户端（@1703452）：

    ```js
    const response = await inferenceControl(stream, "DELETE", deadline.signal,
                                            void 0, false, {allowRefresh:true});
    // 期望 204
    if(response.status!==204) console.warn({event:"desktop.inference_stop_failed", ...});
    ```

    超时 1.5 秒（`setTimeout(()=>deadline.abort(), 1500)`）。
    """
    if not resume_id:
        return False
    url = endpoints.api_origin() + "/api/workspace/inference/v1/resume"
    headers = protocol.client_headers(installation_id, identity=identity)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "DELETE", url,
                                    access_token=str(access_token)),
        # ⚠️ 客户端的 DELETE **不带** progress accept：
        #     stopInference → inferenceControl(stream,"DELETE",…,void 0,…)
        #     → headers = {"x-freecode-resume-id": stream.id}
        # 而 `sendRequest` 的默认值是 `accept: application/json`。
        # 旧实现写成了 progress 类型，与客户端形态不一致（2026-12-29 修正）。
        "accept": "application/json",
        "x-freecode-resume-id": str(resume_id),
    })
    try:
        response = transport.request("DELETE", url, headers=headers, timeout=1.5)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode 终止推理流失败：%s", exc)
        return False
    return int(response.status_code or 0) == 204


#: 返回体里携带上游响应信号的特殊键。
#:
#: 客户端 relay 会把 `x-freecode-trace-id` / `x-freecode-request-id` /
#: `x-should-retry` 三个头**原样透传给下游**（runtime.mjs @1759074）。
#: 云端的 `/v1/messages` 是自建协议，但透传这三个头能让下游 SDK 拿到
#: 上游的追踪 id 与重试建议。
#:
#: 用一个下划线开头的特殊键挂在返回 dict 上，而不是改函数签名 —— 因为
#: `messages()` 的返回值会被直接当作响应体发出去，多一个键就会污染
#: Anthropic 消息体。
SIGNALS_KEY = "_freecode_signals"


def _messages_raw(body: dict, access_token: str, dpop_jwk: dict, *,
                  installation_id: str = "", identity: str = "",
                  conversation_id: str = "",
                  subject: str = "", subagent: str = "",
                  utility_model: bool = False,
                  prompt_id: str = "", cookie: str = "") -> dict:
    """非流式推理。返回上游原始 JSON（Anthropic 消息体）。

    `conversation_id` 为空时会按请求体派生一个稳定值 —— **不能为空**，
    否则上游直接 403 `desktop_client_required`（见 `CONVERSATION_HEADER`）。
    """
    url = endpoints.api_origin() + endpoints.MESSAGES_PATH
    payload = dict(body or {})
    payload["stream"] = False
    conversation = conversation_for(payload, installation_id=installation_id,
                                    hint=conversation_id)
    headers = _infer_headers(access_token, dpop_jwk, installation_id=installation_id,
                             identity=identity, conversation_id=conversation,
                             subject=subject,
                             model=str(payload.get("model") or ""),
                             subagent=subagent, utility_model=utility_model,
                             resumable=not subagent and not utility_model,
                             prompt_id=prompt_id, cookie=cookie)
    # account-turn 租约：客户端在 relay 里给每个并发 turn 报上自己的 slot。
    # 云端没有下游引擎，所以自己生成一个 UUID v4 形态的 turn id（与引擎
    # `crypto.randomUUID()` 一致），并在请求结束后释放。
    lease = turns.MANAGER.acquire(access_token=access_token, dpop_jwk=dpop_jwk,
                                  installation_id=installation_id,
                                  identity=identity)
    headers[ACCOUNT_TURN_HEADER] = lease.slot
    turns.ensure_renewer()

    # ## resume v2 的完整形态（2026-12-28 服务器实测确定）
    #
    # 上游对 resume 有**严格校验**，缺任何一项都会 400。实测矩阵：
    #
    # | 形态 | 结果 |
    # |---|---|
    # | gzip body + `freecode_attempt` + 三头 + `inference-progress` + `account-turn` | **200** |
    # | 缺 `x-freecode-inference-progress` | 400 `Invalid resumable attempt headers` |
    # | 缺 `x-freecode-resumable` | 400 同上 |
    # | 缺 `x-freecode-resume-created-at` | 400 同上 |
    # | 缺 `x-freecode-resume-id` / `-protocol` | 400 同上 |
    # | body 无 `freecode_attempt`（有 resume 头） | 400 `Invalid resumable attempt payload` |
    # | body 有 `freecode_attempt`（无 resume 头） | 400 同上 |
    # | **未 gzip** + 完整头 | 409 `prompt_submission_ended` |
    #
    # 最后一条是关键：**必须 gzip**。客户端的
    # `strictPreHeaderProbe = candidateV2 && payload2.compressed` 就是这个
    # 意思 —— 只有「body 确实被压缩了」才发 resume 三头。
    #
    # 正确顺序（见 `_apply_resume_v2`）：
    #   1. 协商到 resume v2 → 先把 `freecode_attempt` 写进 body
    #   2. 压缩 body
    #   3. **压成功才**带 resume 三头（否则要把 attempt 从 body 里摘掉，
    #      否则上游报 payload 错）
    #
    # ## `attempt.id` 不能重放
    #
    # 实测同一个 `attempt.id` 再发一次 → 409 `prompt_submission_ended`
    # （"This attempt was stopped or already submitted"）。
    # 上游把 attempt id 记成「已提交」，所以**每次请求必须是全新的 id**。
    #
    # ## `x-freecode-inference-progress` 是必需项
    #
    # 客户端发 resume 时必然同时有它（`resumable` 的条件里有
    # `onAccountQueue||onModelFallback`，而那个又推出
    # `requestHeaders["x-freecode-inference-progress"]="1"`）。
    # 云端本来就恒发这个头 —— 正好对上。
    #
    # ## 子代理 / utility 请求不带 attempt 与 resume 头（2026-12-29 对齐）
    #
    # 客户端的 `resumable` 依赖 `directPrompt`，而 `directPrompt` 依赖
    # relay 设的 `retryUnsentPrompt` —— relay 只在
    # `!subagent && !headers2[utilityModelHeader]` 时才设。所以子代理与
    # utility 请求**没有** attempt、**没有** resume 三头、**没有**
    # `x-freecode-resumable`。旧实现对它们也发，是与客户端不一致的形态。
    content, headers, _attempt = _apply_resume_v2(
        payload, headers, resumable=not subagent and not utility_model)

    # 槽位生命周期。
    #
    # ## 释放时机与客户端一致
    #
    # 客户端（`runtime.mjs` @1758867）在**响应判定之后**才释放：
    #
    #     if(!admitted && response.ok && route==="/v1/messages" && ...)
    #         releaseModelRequest = activeModelRequest?.(session, ...);
    #
    # 即「响应回来 → 处理完 → 才释放槽位」。槽位在响应处理期间是**占着**的，
    # 这正是上游按账号限流时看到的事实。
    #
    # 所以这里不能在 `transport.request` 返回后立刻释放（那会比客户端早，
    # 让上游以为槽位已空，高并发下可能被判超发）；要等响应处理完再释放。
    #
    # ## 但异常路径必须兜底
    #
    # `finally` 里只做**兜底标记**，真正的释放放在响应处理之后。异常时
    # （传输层异常 / 准入帧解析异常）走兜底分支释放 —— 否则槽位会一直占着，
    # 直到上游 90 秒超时回收；高频请求下会把自己的并发配额占满，反而触发
    # 上游的 `model_account_concurrency_limited`。
    #
    # 注意：**上游侧的 `account-slots/turn` release 只在请求确实发出、
    # 上游确实占用了槽位时才有意义**。传输层异常时上游没收到过这个 turn，
    # 但多发一次 release 是幂等的（上游对不存在的 turn 回 200 `active:false`），
    # 所以统一发出去最简单，也最不容易漏。
    released = False

    def _release_lease() -> None:
        nonlocal released
        if released:
            return
        released = True
        turns.MANAGER.release(lease)
        try:
            release_turn(access_token, dpop_jwk, lease.slot,
                         installation_id=installation_id, identity=identity)
        except Exception:  # noqa: BLE001 - 释放失败不影响主流程结果
            logger.debug("FreeCode 槽位释放异常（忽略）", exc_info=True)

    try:
        try:
            response = transport.request("POST", url, headers=headers,
                                         content=content, timeout=INFER_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            raise UpstreamError("推理接口不可达：%s" % exc, kind="upstream") from None
        sync_clock(dict(response.headers))
        # 带了 `x-freecode-inference-progress` 时上游回的是「准入协议」：
        # 前面几行是排队通知，中间一行是真实响应的头帧，之后才是真实响应体。
        # 这里把准入帧剥掉，让上层拿到的仍是普通 JSON 响应。
        status = response.status_code
        text = response.text
        if _is_progress_header(response.headers.get("content-type")):
            notices, real_headers, body = split_progress(response.content)
            if notices.get("fallback"):
                logger.info("FreeCode 上游模型回退：%s", notices["fallback"])
            status = int(real_headers.get("status") or status)
            text = body.decode("utf-8", "replace")
            # 准入协议下，真实响应头在「头帧」里，不在 HTTP 响应头上。
            upstream_headers = real_headers
        else:
            real_headers = {}
            upstream_headers = dict(response.headers)
        data = _json_of_text(text)
        if status >= 400:
            # 用剥出来的 status / text，而不是外层响应的 —— 准入协议下外层恒为
            # 200，真实错误码在「真实响应头帧」里。
            kind, code, message = _classify(status, data, text)
            raise UpstreamError(message or "推理失败：HTTP %d" % status,
                                status=status, kind=kind, code=code,
                                detail=text[:800] or json.dumps(upstream_headers),
                                retry_after=retry_after_from(upstream_headers, text, data))
        if not data:
            raise UpstreamError("推理响应不是 JSON", status=502, kind="upstream",
                                detail=text[:300])
        # 响应处理完了 —— 现在释放槽位（与客户端的时机一致）。
        _release_lease()
        # 把上游响应信号挂上去（网关取出后透传给下游，见 SIGNALS_KEY）。
        if isinstance(data, dict):
            data[SIGNALS_KEY] = signals.extract(upstream_headers)
        return data
    finally:
        # 兜底：正常路径已释放（幂等），异常路径在这里释放。
        _release_lease()


async def messages_async(body: dict, access_token: str, dpop_jwk: dict, *,
                         installation_id: str = "", identity: str = "",
                         conversation_id: str = "",
                         subject: str = "",
                         prompt_id: str = "", cookie: str = "") -> dict:
    """异步非流式推理（网关注入线程池前用它，避免阻塞事件循环）。"""
    return await asyncio.to_thread(
        messages, body, access_token, dpop_jwk,
        installation_id=installation_id, identity=identity,
        conversation_id=conversation_id, subject=subject,
        prompt_id=prompt_id, cookie=cookie)


async def _resume_stream(http, access_token: str, dpop_jwk: dict, resume_id: str,
                         offset: int, *, installation_id: str = "",
                         identity: str = ""):
    """断点续传（流式）：`GET /api/workspace/inference/v1/resume`。

    与 `resume_offset_request`（同步版，给审计脚本用）的区别：
    这里**保持流式** —— 续传回来的可能还有很长一段内容，不能一次性读完。

    判定（客户端 `resumeInference` @1705974）：
      * `410` → expired（不可续）
      * 非 200 / content-type 不对 / resume-id 不匹配 / offset 不匹配
        → invalid（不可续）
      * 否则 attached

    返回新的流式响应对象；不可续时返回 None。
    """
    url = endpoints.api_origin() + "/api/workspace/inference/v1/resume"
    headers = _resume_headers(access_token, dpop_jwk, resume_id, offset,
                              installation_id=installation_id, identity=identity)
    try:
        response = await http.request("GET", url,
                                      headers=transport.bake(headers),
                                      timeout=INFER_TIMEOUT, stream=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FreeCode 断点续传请求失败：%s", exc)
        return None
    status = int(response.status_code or 0)
    rh = {str(k).lower(): str(v) for k, v in dict(response.headers).items()}
    content_type = str(response.headers.get("content-type", "") or "")
    if (status == 200
            and content_type.startswith(capabilities.PROGRESS_CONTENT_TYPE)
            and rh.get("x-freecode-resume-id") == str(resume_id)
            and rh.get("x-freecode-resume-offset") == str(int(offset))):
        return response
    logger.warning("FreeCode 断点续传响应不匹配：status=%s id=%s offset=%s",
                   status, rh.get("x-freecode-resume-id"),
                   rh.get("x-freecode-resume-offset"))
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001
        pass
    return None


async def _collect_admission_body(stream_iter, initial: str, *,
                                  timeout: float = 2.5,
                                  max_bytes: int = 65536) -> str:
    """头帧之后的 JSON 错误体可能分多个 TCP 分片到达，继续从同一个流里读齐。

    返回 JSON 文本（解析不出完整 JSON 时返回已读到的非空文本，供上层兜底）。
    """
    chunks = [initial] if initial and initial.strip() else []
    size = sum(len(c.encode("utf-8")) for c in chunks)

    def _parsed():
        text = "".join(chunks).strip()
        if not text or not text.startswith("{"):
            return None, text
        try:
            obj = json.loads(text)
        except ValueError:
            return None, text
        return obj if isinstance(obj, dict) else None, text

    obj, text = _parsed()
    if obj is not None:
        return text
    deadline = time.monotonic() + max(0.05, float(timeout))
    while size < max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            piece = await asyncio.wait_for(stream_iter.__anext__(),
                                           timeout=remaining)
        except StopAsyncIteration:
            break
        except Exception:  # noqa: BLE001 - 超时/连接结束都用已读到的内容
            break
        if not piece:
            continue
        decoded = piece.decode("utf-8", "replace")
        size += len(piece)
        chunks.append(decoded)
        obj, text = _parsed()
        if obj is not None:
            return text
    _obj, text = _parsed()
    return text


async def _diagnose_admission_error(status, line, response, *, url, headers,
                                    content, http):
    """准入头帧 4xx 只含 `{"status","headers"}` → 补一次无 progress 探测拿真实错误码。

    2026-12-29 11:21:49 线上 403：
        {"status":403,"headers":[["cache-control","no-store"],
          ["content-type","application/json"],
          ["x-freecode-request-id","mdl_a90fb8f4-..."]]}

    准入协议（`x-freecode-inference-progress: 1`）下，上游对 4xx 只回一个头帧，
    不带 JSON 错误体；直接 `_classify(status, {}, line)` 拿不到
    `desktop_client_required` 之类的机器码，落到 `status in (401,403) -> auth`：
      1. 网关触发无用的强制续签（`invalid_grant`）；
      2. 把头帧 JSON 当 message 塞进 SSE error，ZCode 显示
         `provider_code=auth` + `reason=unknown` + 原始头帧，用户无从判断。

    在这里补一次**同 body、去掉 progress 头**的 POST 读取真实错误体（4xx 在
    推理前就被拒，不消耗额度），把真实响应交给生产 `_classify`。探测失败才
    回退到保守分类：带 `x-freecode-request-id` 的应用层 403 也不再伪装成
    `auth`，而是给出可执行的重新授权提示。
    """
    kind, code, message = _classify(status, {}, line)
    if status not in (401, 403) or _is_waf_challenge(line):
        return kind, code, message
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001 - 关闭失败不影响探测
        pass
    probe_headers = {k: v for k, v in headers.items()
                     if k.lower() != "x-freecode-inference-progress"}
    probe_headers["accept"] = "application/json"
    try:
        probe = await http.request("POST", url,
                                   headers=transport.bake(probe_headers),
                                   content=content, timeout=AUTH_TIMEOUT)
        text = (await probe.acontent()).decode("utf-8", "replace")
        try:
            await probe.aclose()
        except Exception:  # noqa: BLE001
            pass
        if probe.status_code >= 400:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {}
            return _classify(probe.status_code, payload, text)
        # 探测恢复：交给网关按 slot_busy 退避重连，不误报 Cloudflare / auth
        return ("slot_busy", "upstream_transient_403",
                "上游临时拒绝（HTTP %d），请稍后重试" % status)
    except Exception as exc:  # noqa: BLE001 - 探测失败走保守回退
        logger.debug("FreeCode 准入 %d 错误体探测失败：%s", status, exc)
    pairs = []
    try:
        pairs = _headers_from_pairs(json.loads(line).get("headers"))
    except (ValueError, AttributeError, TypeError):
        pass
    if pairs.get("x-freecode-request-id"):
        return ("conversation", "upstream_403_unclassified",
                "上游拒绝本次推理（HTTP %d，请求 ID %s），请检查 FreeCode 授权状态"
                % (status, pairs["x-freecode-request-id"]))
    return kind, code, message


async def _stream_messages_raw(body: dict, access_token: str, dpop_jwk: dict, *,
                              installation_id: str = "", identity: str = "",
                              conversation_id: str = "",
                              subject: str = "", subagent: str = "",
                              utility_model: bool = False,
                              prompt_id: str = "", cookie: str = "",
                              meta: dict | None = None):
    """流式推理：逐事件 `yield (event, data)`，与上游 SSE 原样对齐。

    ## 为什么要解析成 (event, data) 而不是转发原始字节

    网关要同时服务 `/v1/messages`（原样透传）与 `/v1/chat/completions`
    （转成 OpenAI chunk）。解析一次、两种组装，好过读两遍流。

    ## 读流用 curl_cffi 的 `aiter_content`

    `curl_cffi.AsyncSession.stream()` 返回的是生成器，逐块给 bytes；这里自己
    按 `\\n` 切行（SSE 行边界不会跨 TCP 分片之外，缓冲到下一个换行即可）。
    比 `aiter_lines` 多一层手工拼装，但换来的是与同步路径同一套 TLS 栈。

    ## `meta`：把上游响应头交给调用方（2026-12-29 新增）

    客户端 relay 在**流式与非流式**都会把上游的三个头原样透传给下游：

    ```js
    const replyHeaders = {"content-type": ..., "cache-control": "no-store"};
    for(const name of ["x-freecode-trace-id", "x-freecode-request-id", "x-should-retry"]){
      const value = response.headers.get(name);
      if(value) replyHeaders[name] = value;
    }
    outgoing.writeHead(response.status, replyHeaders);
    ```

    而准入协议下「真实响应头」在**头帧**里（不在 HTTP 响应头上），
    所以这里把头帧解析出来的头写进 `meta["headers"]`；非准入协议时
    `meta["headers"]` 就是 HTTP 响应头。调用方据此设置下游响应头。
    """
    url = endpoints.api_origin() + endpoints.MESSAGES_PATH
    payload = dict(body or {})
    payload["stream"] = True
    conversation = conversation_for(payload, installation_id=installation_id,
                                    hint=conversation_id)
    headers = _infer_headers(access_token, dpop_jwk, installation_id=installation_id,
                             identity=identity, conversation_id=conversation,
                             subject=subject,
                             model=str(payload.get("model") or ""),
                             subagent=subagent, utility_model=utility_model,
                             resumable=not subagent and not utility_model,
                             prompt_id=prompt_id, cookie=cookie)
    lease = turns.MANAGER.acquire(access_token=access_token, dpop_jwk=dpop_jwk,
                                  installation_id=installation_id,
                                  identity=identity)
    headers[ACCOUNT_TURN_HEADER] = lease.slot
    turns.ensure_renewer()
    # 与同步路径完全一致的 resume v2 规则（见 `_apply_resume_v2`）：
    # 先写 attempt → 压 body → **压成功才**带三头。
    content, headers, attempt_meta = _apply_resume_v2(
        payload, headers, resumable=not subagent and not utility_model)
    http = async_infer_client()
    response = await http.request("POST", url, headers=transport.bake(headers),
                                  content=content, timeout=INFER_TIMEOUT,
                                  stream=True)
    outer_headers = dict(response.headers)
    # 客户端从**外层**准入响应头里取 `x-freecode-resume-id`，用它建立
    # 断点续传句柄（runtime.mjs @1719600）：
    #
    #     const id4 = progress.headers.get("x-freecode-resume-id");
    #     if(resumable && progress.status===200 && !progress.redirected
    #        && /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/.test(id4??""))
    #        → 建立 resume
    #
    # 只有 UUID v4 形态才建 —— 上游回显的就是我们发过去的 attempt id。
    resume_id = str(outer_headers.get("x-freecode-resume-id") or "")
    if not _RESUME_ID_RE.match(resume_id):
        resume_id = ""
    if isinstance(meta, dict):
        meta["outer_headers"] = outer_headers
        meta["resume_id"] = resume_id
        meta["attempt_id"] = (attempt_meta or {}).get("id", "")
        meta["headers"] = outer_headers
    try:
        if response.status_code >= 400:
            raw = await response.acontent()
            text = raw.decode("utf-8", "replace")
            try:
                data = json.loads(text)
            except ValueError:
                data = {}
            kind, code, message = _classify(response.status_code, data, text)
            if _is_waf_challenge(text):
                logger.warning(
                    "FreeCode Cloudflare 拦截诊断 status=%s headers=%s body=%s",
                    response.status_code,
                    {k: v for k, v in dict(response.headers).items()
                     if k.lower().startswith("cf-") or k.lower() in ("server", "retry-after")},
                    text[:12000])
            raise UpstreamError(message or "推理失败：HTTP %d" % response.status_code,
                                status=response.status_code, kind=kind, code=code,
                                detail=text[:800],
                                retry_after=retry_after_from(response.headers, text, data))
        sync_clock(dict(response.headers))
        event = ""
        buffer = ""
        # 准入协议：先剥掉排队通知帧与「真实响应头帧」，之后才是 SSE。
        # `header_seen` 为 False 时还在准入阶段，读到的行若是 JSON 就丢弃。
        header_seen = not _is_progress_header(
            response.headers.get("content-type"))
        # 已从上游流里读到的字节数 —— 断点续传时作为 `x-freecode-resume-offset`。
        # 客户端的 `resumableReader` 就是这么算的（`offset += chunk.byteLength`）。
        offset = 0
        # 续传回来的流里可能又出现一次头帧（上游重发），要跳过。
        resumed = False
        while True:
            try:
                stream_iter = response.aiter_content()
                async for chunk in stream_iter:
                    if not chunk:
                        continue
                    offset += len(chunk)
                    buffer += chunk.decode("utf-8", "replace")
                    while True:
                        cut = buffer.find("\n")
                        if cut < 0:
                            break
                        line = buffer[:cut].rstrip("\r")
                        buffer = buffer[cut + 1:]
                        if not line:
                            continue
                        if not header_seen:
                            # 准入阶段：只认 JSON 帧，遇到「头帧」就切换到 SSE 模式
                            if not line.startswith("{"):
                                continue
                            if len(line) > PROGRESS_MAX_LINE:
                                # 客户端：`if(line.length+length2>16384) throw new
                                # Error("Inference progress record is too large")`
                                # —— 直接失败，不降级。
                                raise UpstreamError(
                                    "准入帧超长（%d > %d 字节）" % (
                                        len(line), PROGRESS_MAX_LINE),
                                    status=502, kind="upstream",
                                    code="inference_progress_record_too_large")
                            try:
                                record = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(record, dict) and isinstance(
                                    record.get("status"), int) and isinstance(
                                    record.get("headers"), list):
                                header_seen = True
                                status = int(record.get("status") or 0)
                                if status < 200 or status > 599:
                                    raise UpstreamError(
                                        "准入帧状态码非法：%d" % status,
                                        status=502, kind="upstream",
                                        code="invalid_inference_progress")
                                frame_headers = _headers_from_pairs(
                                    record.get("headers"))
                                if isinstance(meta, dict):
                                    # 真实响应头在「头帧」里 —— 客户端的
                                    # replyHeaders 就是从这里取的。
                                    meta["headers"] = dict(frame_headers)
                                if status >= 400:
                                    # ## 头帧后面的字节 = 真实错误体（2026-12-29 修复）
                                    #
                                    # 准入协议下，上游对 4xx 回的是「头帧 + 紧跟的
                                    # JSON 错误体」。错误体有时跟头帧在同一个
                                    # chunk，有时分到下一个 TCP 分片才到——
                                    # 旧实现只看当前 buffer，取不到就拿头帧原文
                                    # 当 message 抛出去（ZCode 看到
                                    # `{"status":429,"headers":...}`，
                                    # `reason=unknown retryable=false`）。
                                    # 现在先从流里把错误体读齐（短超时兜底），
                                    # 拿不到才补一次无 progress 探测。
                                    body_text = await _collect_admission_body(
                                        stream_iter, buffer.strip(), timeout=2.5)
                                    buffer = ""
                                    data = None
                                    if body_text:
                                        try:
                                            parsed = json.loads(body_text)
                                        except ValueError:
                                            parsed = None
                                        if isinstance(parsed, dict) and not (
                                                isinstance(parsed.get("status"), int)
                                                and isinstance(parsed.get("headers"), list)):
                                            data = parsed
                                    retry_after = retry_after_from(
                                        frame_headers, body_text, data)
                                    if data is not None:
                                        kind, code, message = _classify(
                                            status, data, body_text)
                                        detail = body_text[:800]
                                    else:
                                        kind, code, message = await _diagnose_admission_error(
                                            status, line, response,
                                            url=url, headers=headers,
                                            content=content, http=http)
                                        detail = (body_text or line)[:800]
                                    if not retry_after:
                                        # 探测路径可能用了新的请求头，读不到原
                                        # `retry-after` 时保底用头帧里的。
                                        retry_after = retry_after_from(
                                            frame_headers, "", {})
                                    raise UpstreamError(
                                        message or "推理失败：HTTP %d" % status,
                                        status=status, kind=kind, code=code,
                                        detail=detail, retry_after=retry_after)
                                continue
                            # queued / fallback 通知，丢弃即可
                            continue
                        if resumed and line.startswith("{"):
                            # 续传流里可能重发一次头帧，跳过（不当作 SSE）。
                            try:
                                record = json.loads(line)
                            except ValueError:
                                record = None
                            if isinstance(record, dict) and isinstance(
                                    record.get("status"), int) and isinstance(
                                    record.get("headers"), list):
                                continue
                        if len(line) > SSE_MAX_LINE:
                            # 客户端 relay 的半帧缓冲上限 65536；超了它会把
                            # 残帧冲出去并标记 partial，最终以
                            # 「Model stream ended without a terminal event」失败。
                            # 云端直接判协议错误（等价结局，且不产生坏帧）。
                            raise UpstreamError(
                                "SSE 行超长（%d > %d 字节）" % (
                                    len(line), SSE_MAX_LINE),
                                status=502, kind="upstream",
                                code="model_stream_frame_too_large")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            yield ("done", {})
                            return
                        try:
                            data = json.loads(raw)
                        except ValueError:
                            continue
                        name = event or str(data.get("type") or "")
                        yield (name, data)
                        event = ""
                break
            except UpstreamError:
                raise
            except Exception as exc:  # noqa: BLE001 - 传输层异常
                # ## 断点续传（客户端 `resumableReader`）
                #
                # 客户端在读流出错时，会用**当前字节偏移**去
                # `GET /api/workspace/inference/v1/resume` 重新挂上同一个
                # 会话（resume id = 我们发过去的 attempt id），续着读。
                #
                # 这里只在「连接真的断了」时尝试（不是空闲超时）——
                # 空闲超时会打断本来正常的慢流，收益小、风险大。
                # 续传失败就把原始异常抛出去（流已经断了，不存在回退）。
                if not resume_id or offset <= 0:
                    raise
                logger.info("FreeCode 流中断，尝试断点续传 resume=%s offset=%d（%s）",
                            resume_id, offset, str(exc)[:120])
                renewed = await _resume_stream(
                    http, access_token, dpop_jwk, resume_id, offset,
                    installation_id=installation_id, identity=identity)
                if renewed is None:
                    logger.warning("FreeCode 断点续传失败：按原始异常结束")
                    raise
                # 续传成功：换上新响应体继续读。`buffer` 保留 —— 里面可能是
                # 一行没读完的残帧，客户端的 `readInferenceProgress` 也是
                # 跨重连保留这个残帧的（offset 是按**已读字节**算的）。
                #
                # 旧响应要先关掉，否则这条连接会一直挂在池子里（`finally`
                # 只会关新的那个）。
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001 - 关不掉也不影响续传
                    pass
                response = renewed
                resumed = True
                continue
    finally:
        try:
            await response.aclose()
        except Exception:  # noqa: BLE001 - 关闭失败不影响已产出的事件
            pass
        # 槽位释放：与同步路径一致 —— 流结束即释放。
        turns.MANAGER.release(lease)
        try:
            await asyncio.to_thread(
                release_turn, access_token, dpop_jwk, lease.slot,
                installation_id=installation_id, identity=identity)
        except Exception:  # noqa: BLE001
            pass


def messages(body: dict, access_token: str, dpop_jwk: dict, *,
             installation_id: str = "", identity: str = "",
             conversation_id: str = "",
             subject: str = "", subagent: str = "",
             utility_model: bool = False,
             prompt_id: str = "", cookie: str = "") -> dict:
    """非流式推理（外层套进程级并发闸门，超并发槽位的请求本地排队）。"""
    if _UPSTREAM_PARALLEL_GATE is None:
        return _messages_raw(
            body, access_token, dpop_jwk,
            installation_id=installation_id, identity=identity,
            conversation_id=conversation_id, subject=subject,
            subagent=subagent, utility_model=utility_model,
            prompt_id=prompt_id, cookie=cookie)
    with _UPSTREAM_PARALLEL_GATE:
        return _messages_raw(
            body, access_token, dpop_jwk,
            installation_id=installation_id, identity=identity,
            conversation_id=conversation_id, subject=subject,
            subagent=subagent, utility_model=utility_model,
            prompt_id=prompt_id, cookie=cookie)


async def stream_messages(body: dict, access_token: str, dpop_jwk: dict, *,
                          installation_id: str = "", identity: str = "",
                          conversation_id: str = "",
                          subject: str = "", subagent: str = "",
                          utility_model: bool = False,
                          prompt_id: str = "", cookie: str = "",
                          meta: dict | None = None):
    """流式推理（外层套进程级并发闸门；排队放工作线程，不占事件循环）。

    注意：名额在**流真正读完（或异常关闭）**时才归还，与上游槽位占用周期一致。
    """
    gate = _UPSTREAM_PARALLEL_GATE
    if gate is not None:
        await asyncio.to_thread(gate.acquire)
    acquired = gate is not None
    try:
        async for item in _stream_messages_raw(
                body, access_token, dpop_jwk,
                installation_id=installation_id, identity=identity,
                conversation_id=conversation_id, subject=subject,
                subagent=subagent, utility_model=utility_model,
                prompt_id=prompt_id, cookie=cookie, meta=meta):
            yield item
    finally:
        if acquired:
            acquired = False
            gate.release()


# ---------------------------------------------------------------------------
# 设备证明 / 遥测（客户端 rc.2045 新增）
# ---------------------------------------------------------------------------
def device_attestation(action: str, body: dict, access_token: str, dpop_jwk: dict, *,
                       subject: str = "", installation_id: str = "",
                       identity: str = "") -> dict:
    """设备证明（客户端 `deviceProof`，runtime.mjs rc.2045 @1218603）。

    客户端：

    ```js
    async function Na(Q, de, {subject: se, signal: fe}){
      if(!se || !["poll","challenge","verify","result"].includes(Q))
        throw new Lt("invalid_proof_request");
      return (await Kt("/v1/alpha/device-attestation/"+Q, {
        method:"POST", body:de, signal:fe, subject:se,
        allowRefresh:!1, retryUnauthorized:!1
      })).json();
    }
    ```

    要点：
      * 必须带 `subject`（= 账号 id），否则客户端自己就拒绝发；
      * `allowRefresh:!1` / `retryUnauthorized:!1` —— **不**自动续签、**不**重试 401；
      * 走 `authenticatedResponse` → 带 DPoP + 身份头 + `accept: application/json`。
    """
    action = str(action or "").strip()
    if action not in ("poll", "challenge", "verify", "result"):
        raise UpstreamError("设备证明动作不合法：%s" % action,
                            status=400, kind="request",
                            code="invalid_proof_request")
    if not subject:
        raise UpstreamError("设备证明需要 subject", status=400, kind="request",
                            code="invalid_proof_request")
    url = endpoints.api_origin() + endpoints.DEVICE_ATTESTATION_PATH + "/" + action
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "POST", url,
                                    access_token=str(access_token)),
        "accept": "application/json",
        "content-type": "application/json",
        "x-freecode-analytics-subject": str(subject),
    })
    payload = json.dumps(body or {}, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    try:
        response = transport.request("POST", url, headers=headers,
                                     content=payload, timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode 设备证明 %s 请求失败：%s", action, exc)
        return {}
    sync_clock(dict(response.headers))
    if response.status_code >= 400:
        logger.debug("FreeCode 设备证明 %s HTTP %d：%s", action,
                     response.status_code, response.text[:200])
        return {}
    try:
        data = json.loads(response.text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def telemetry_batch(events: list, access_token: str, dpop_jwk: dict, *,
                    subject: str = "", installation_id: str = "",
                    identity: str = "") -> dict:
    """上报遥测批次（客户端 `telemetry`，runtime.mjs rc.2045 @1218822）。

    客户端的批次体（`Ahe` 的 drain）：

    ```js
    await e.telemetry({schema_version:1, batch_id:The(), events:[...values]},{
      subject:u, signal:AbortSignal.timeout(5e3)})
    ```

    单条事件的形状（`Ahe` 的 record）：

    ```js
    {schema_version:1, event_id:uuid(), install_id:installationId, ...event}
    ```

    客户端对 `telemetry_session_unavailable` 是**吞掉**的（不重试、不报错），
    这里也一样 —— 遥测失败不影响主流程。
    """
    if not subject or not events:
        return {}
    url = endpoints.api_origin() + endpoints.TELEMETRY_PATH
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "POST", url,
                                    access_token=str(access_token)),
        "accept": "application/json",
        "content-type": "application/json",
        "x-freecode-analytics-subject": str(subject),
    })
    payload = json.dumps({
        "schema_version": 1,
        "batch_id": str(uuid.uuid4()),
        "events": list(events),
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        response = transport.request("POST", url, headers=headers,
                                     content=payload, timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode 遥测上报失败（忽略）：%s", exc)
        return {}
    if response.status_code >= 400:
        logger.debug("FreeCode 遥测 HTTP %d（忽略）", response.status_code)
        return {}
    try:
        data = json.loads(response.text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# 账号信息（额度 / 槽位）
# ---------------------------------------------------------------------------
def account_slots(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "") -> dict:
    """查询账号槽位/额度。失败不抛 —— 额度是展示数据。

    客户端在 `/api/workspace/account-slots/status` 上额外带
    `x-freecode-slot-limits-v2: 1`（`accountSlotLimitsV2Header`）——
    不带就拿不到 v2 的 limit 口径（客户端 Schema 里 limit ∈ {2,3,4,5,6,10}）。
    """
    url = endpoints.api_origin() + endpoints.SLOTS_PATH
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url, access_token=access_token),
        "accept": "application/json",
        SLOT_LIMITS_V2_HEADER: "1",
    })
    try:
        response = transport.request("GET", url, headers=headers, timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode 槽位查询失败：%s", exc)
        return {}
    sync_clock(dict(response.headers))
    if response.status_code >= 400:
        logger.debug("FreeCode 槽位查询 HTTP %d：%s", response.status_code,
                     response.text[:200])
        return {}
    return _json_of(response)

def workspace_get(path: str, access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "", timeout: float = AUTH_TIMEOUT,
                  extra_headers: dict | None = None) -> dict:
    """带 DPoP 的 Workspace GET。失败返回 {}（调用方都要能兜底）。"""
    url = endpoints.api_origin() + path
    headers = protocol.client_headers(installation_id, identity=identity,
                                      extra=extra_headers,
                                      engine_user_agent=False)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url, access_token=access_token),
        "accept": "application/json",
    })
    try:
        response = transport.request("GET", url, headers=headers, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode %s 查询失败：%s", path, exc)
        return {}
    sync_clock(dict(response.headers))
    if response.status_code >= 400:
        logger.debug("FreeCode %s HTTP %d：%s", path, response.status_code,
                     response.text[:200])
        return {}
    return _json_of(response)


def account_profile(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                    identity: str = "") -> dict:
    """账号档案。id 是上游账号唯一标识，用来做去重（同一个号登录两次）。"""
    return workspace_get(endpoints.PROFILE_PATH, access_token, dpop_jwk,
                         installation_id=installation_id, identity=identity)


def register_device(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                    identity: str = "") -> bool:
    """把当前机器身份登记到上游 —— `GET <api>/api/auth/get-session`。

    ## 为什么这一步是必须的

    推理接口（以及 side-chat / gravity-index / web-search 等，客户端
    `deviceGatedPaths` 里那一组）在设备未登记时会直接 403
    `device_verification_required`。客户端遇到这个 403 不是干等着，而是
    立刻用**同一份机器身份**打一次 `get-session` —— 那个端点既校验会话
    也完成设备登记 —— 然后重放原请求。

    ## 为什么用 **api** 域名而不是 auth 域名

    实测（2026-12-27，真号）两个 host 的行为完全不同：

        https://auth.freecode.sh/api/auth/get-session  → 401 {"error":"invalid_session"}
        https://api.freecode.sh/api/auth/get-session   → 200 {"session":…, "user":…}

    auth 域名只服务 OAuth 端点（device/code、token、revoke），会话查询与
    设备登记都在 **api** 域名上。用 auth 域名打这一步会永远 401，
    自愈逻辑等于没接上 —— 这正是「403 一直修不好」的真实原因。

    返回是否登记成功（HTTP 2xx）。失败不抛，交给调用方决定口径。
    """
    url = endpoints.api_origin() + endpoints.SESSION_PATH
    headers = protocol.client_headers(installation_id, identity=identity,
                                      engine_user_agent=False)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url, access_token=access_token),
        "accept": "application/json",
    })
    try:
        response = transport.request("GET", url, headers=headers, timeout=AUTH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        logger.debug("FreeCode 设备登记请求失败：%s", exc)
        return False
    sync_clock(dict(response.headers))
    if response.status_code >= 400:
        logger.info("FreeCode 设备登记未通过 HTTP %d：%s", response.status_code,
                    response.text[:200])
        return False
    logger.info("FreeCode 设备登记成功（installation=%s…）",
                str(installation_id or "")[:12])
    return True


def account_bootstrap(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                      identity: str = "") -> dict:
    """账号 bootstrap：返回 `user`（id/name/email/tier/expiresAt）。

    只取 `user` 段；`firstTask/projects` 与额度无关，不往凭证里塞。
    """
    payload = workspace_get(endpoints.BOOTSTRAP_PATH + "?firstTaskOnly=1",
                            access_token, dpop_jwk,
                            installation_id=installation_id, identity=identity)
    user = payload.get("user") if isinstance(payload, dict) else None
    return user if isinstance(user, dict) else {}


#: 模型目录/推理的能力头。不带它上游只回 free；带上才把 muse-ember 算作可用。
#: 注意：这只是让服务端下发/放行，真能不能推理仍由账号额度决定（gpt-astra / ergo 依旧 403）。
EMBER_CAPABILITY_HEADER = {"x-freecode-ember-fallback-v1": "1"}


def funded_models(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "") -> dict:
    """上游当前可用模型（models: id/label）。"""
    return workspace_get(endpoints.FUNDED_MODELS_PATH, access_token, dpop_jwk,
                         installation_id=installation_id, identity=identity,
                         extra_headers=EMBER_CAPABILITY_HEADER)


def account_usage(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "", today: bool = True) -> dict:
    """每日额度：`usage.today.usedRatio` + `resetsAt`。

    这是客户端 Usage 页「100% left」的数据源。槽位（account-slots）是并发数，
    两者别混：额度按 usedRatio 算百分比，槽位单独展示。
    """
    path = endpoints.USAGE_PATH + ("?view=today" if today else "")
    payload = workspace_get(path, access_token, dpop_jwk,
                            installation_id=installation_id, identity=identity)
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return usage if isinstance(usage, dict) else {}


# ============================================================================
# 网页通道（main v2.0.0 保留：浏览器会话 Cookie / 设备码确认 / PKCE 授权码）
# 这些只给 webchat/toolbridge/oauth/browser 这套网页授权链路用；
# 客户端通道（DPoP + 客户端形态）不走这里。
# ============================================================================
CLIENT_REQUIRED_CODE = "desktop_client_required"

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

def classify_public(status: int, payload: dict, text: str) -> tuple[str, str, str]:
    """`_classify` 的对外版本：把「需要桌面端」单独归一成一类。

    为什么单独一类：这条必须**不换号、不冷却、不算号的错**。
    它判的是「你不是官方客户端」，跟哪个号没关系 —— 当成 auth 错误处理的话，
    每 10 分钟会把整个号池白撞一遍，还会把好号打进熔断。
    """
    kind, code, message = _classify(status, payload, text)
    raw = str(payload.get("code") or "") if isinstance(payload, dict) else ""
    if raw == CLIENT_REQUIRED_CODE or code == CLIENT_REQUIRED_CODE:
        return ("client", CLIENT_REQUIRED_CODE,
                "上游要求官方桌面端才能推理：%s（账号与令牌都正常，"
                "额度/资料接口都能用；这条 403 判的是客户端类型）" % (message or raw))
    return kind, code, message

def exchange_authorization_code(code: str, *, redirect_uri: str, code_verifier: str,
                                installation_id: str = "", identity: str = "",
                                dpop_jwk: dict | None = None) -> dict:
    """`grant_type=authorization_code` 换票（与客户端同一套参数）。

    `redirect_uri` 必须与 authorize 那一次**完全一致**，`code_verifier` 是
    PKCE 的原始值（不是 challenge）—— 这两处写错上游只会回一句
    `invalid_grant`，看不出是哪一处。
    """
    return _token_request({
        "grant_type": "authorization_code",
        "code": str(code or ""),
        "redirect_uri": str(redirect_uri or ""),
        "code_verifier": str(code_verifier or ""),
        "client_id": endpoints.CLIENT_ID,
        "resource": endpoints.api_origin(),
    }, dpop_jwk=dpop_jwk, installation_id=installation_id, identity=identity)

def device_code_status(user_code: str, *, cookie: str) -> dict:
    """`GET /api/auth/device?user_code=` —— 网页 /activate 的「校验授权码」。

    返回 `{"user_code": "...", "status": "pending"}`；码不存在/过期时上游回 4xx。
    """
    url = endpoints.auth_origin() + endpoints.DEVICE_STATUS_PATH
    headers = {"accept": "application/json", "cookie": str(cookie or "")}
    headers.update(_browser_headers())
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
            response = http.get(url, params={"user_code": str(user_code or "")},
                                headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("查询设备码失败：%s" % exc, kind="upstream") from None
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "查询设备码失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:300])
    return payload

def approve_device(user_code: str, *, cookie: str) -> dict:
    """`POST /api/auth/device/approve` —— 网页上那一颗「Connect this computer」。

    只认浏览器会话 Cookie（`Authorization` 头一律 403）。
    """
    url = endpoints.auth_origin() + endpoints.DEVICE_APPROVE_PATH
    headers = {"accept": "application/json", "content-type": "application/json",
               "cookie": str(cookie or ""),
               "origin": "https://freecode.sh",
               "referer": "https://freecode.sh/"}
    headers.update(_browser_headers())
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
            response = http.post(url, json={"userCode": str(user_code or "")},
                                 headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("确认设备失败：%s" % exc, kind="upstream") from None
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "确认设备失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:300])
    return payload

def deny_device(user_code: str, *, cookie: str) -> dict:
    """`POST /api/auth/device/deny`（回收站：确认错了可以撤销）。"""
    url = endpoints.auth_origin() + endpoints.DEVICE_DENY_PATH
    headers = {"accept": "application/json", "content-type": "application/json",
               "cookie": str(cookie or "")}
    headers.update(_browser_headers())
    with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
        response = http.post(url, json={"userCode": str(user_code or "")},
                             headers=headers)
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "撤销确认失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code)
    return payload

def _browser_headers() -> dict:
    """网页端身份：上游对 `/api/auth/*` 的浏览器请求会看 UA/Origin。"""
    return {
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/140.0.0.0 Safari/537.36"),
        "x-freecode-client": endpoints.CLIENT_ID,
    }

def _browser_infer_headers(cookie: str, *, stream: bool = False,
                           conversation_id: str = "", prompt_id: str = "") -> dict:
    """网页端推理头：**会话 Cookie** + 浏览器身份（不带走 DPoP）。

    何时用：上游对「桌面端通道」要求官方客户端（`desktop_client_required`），
    但网页端自己还在用同一套 `/inference/v1/messages`（只是用 Cookie 鉴权）。
    手里有本机客户端/浏览器里的 `*.session_token` 时，走这条更通。
    """
    headers = {
        "cookie": str(cookie or ""),
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
        "user-agent": BROWSER_UA,
        "origin": "https://freecode.sh",
        "referer": "https://freecode.sh/",
        "x-freecode-surface": "web",
        "x-freecode-version": endpoints.CLIENT_VERSION,
        "x-freecode-platform": "win32" if sys.platform == "win32" else sys.platform,
        "x-freecode-architecture": "x64" if sys.maxsize > 2 ** 32 else "ia32",
        "x-freecode-conversation": conversation_id or str(uuid.uuid4()),
        "x-freecode-conversation-created-at": str(int(time.time() * 1000)),
        "x-freecode-prompt-id": prompt_id or str(uuid.uuid4()),
    }
    headers.update(EMBER_CAPABILITY_HEADER)
    return headers

