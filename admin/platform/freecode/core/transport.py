"""FreeCode 上游的 HTTP 传输层：基于 curl_cffi（BoringSSL + Chromium TLS 指纹）。

## 为什么必须换掉 httpx

2026-12-27 在线上服务器（Python 3.11.13 / OpenSSL 1.1.1k）实测：

    httpx（OpenSSL 1.1.1k）        → 120 秒后 `_ssl.c:999: The handshake operation timed out`
    curl_cffi（BoringSSL）         → 1~2.5 秒拿到 HTTP 响应

同一台机器、同一账号、同一份请求头，唯一差异是 TLS 栈。上游在 TLS 层就把
OpenSSL 1.1.1k 的 ClientHello 拦掉了（不返回任何 HTTP 响应，直接不完成握手），
所以任何「在 HTTP 层调头/调参」的修复都不可能生效 —— 连接根本建立不起来。

## 为什么用 `impersonate=chrome136`

桌面端推理由 `resources/engine/opencode.exe`（Bun + BoringSSL）发出，
Bun 的 TLS 栈与 Chromium 同源。curl_cffi 的 `impersonate` 复刻的是完整
ClientHello（JA3/JA4、扩展顺序、ALPN、密码套件顺序），这是目前唯一能在
Python 侧稳定复现「像浏览器/Bun 发出的握手」的手段。

实测三个档位（chrome136 / chrome142 / 纯 BoringSSL 默认）全部能拿到 HTTP 响应，
其中 chrome136 最接近 Bun 2.5.1 内置的 Chromium 基线，作为默认值。

## 为什么强制 HTTP/1.1

上游对 `POST /api/workspace/inference/v1/messages` 的支持路径是 HTTP/1.1
（实测 HTTP/2 会走另一条判定，返回同样的 403）。用 `CurlHttpVersion.V1_1`
显式钉住，避免 curl 自己协商到 h2。

## 为什么必须关掉 curl_cffi 的浏览器默认头（`default_headers=False`）

`impersonate=chrome136` 会顺手注入一整套 **Chromium 浏览器**的默认头。
2026-12-27 在本地裸 TCP 回显服务器上抓到的云端真实请求头：

    POST /api/workspace/inference/v1/messages HTTP/1.1
    Host: 8.134.221.243
    sec-ch-ua: "Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"
    sec-ch-ua-mobile: ?0
    sec-ch-ua-platform: "macOS"          ← 与 x-freecode-platform: win32 矛盾
    Upgrade-Insecure-Requests: 1
    user-agent: opencode/latest/2.5.1/cli
    accept: application/json
    Sec-Fetch-Site: none
    Sec-Fetch-Mode: navigate             ← 声称这是浏览器顶层导航
    Sec-Fetch-User: ?1
    Sec-Fetch-Dest: document             ← 声称目标是个文档，不是 XHR
    Accept-Encoding: identity
    Accept-Language: en-US,en;q=0.9
    x-freecode-version: ...

而客户端的推理请求是 **Bun（undici）** 发出的，Bun 一个浏览器头都不带。
两处硬伤：

  1. `sec-ch-ua-platform: "macOS"` 与 `x-freecode-platform: win32` **自相矛盾**
     —— 同一份报文里平台声明打架，是最容易被规则命中的异常特征。
  2. `Sec-Fetch-Dest: document` + `Sec-Fetch-Mode: navigate` +
     `Upgrade-Insecure-Requests: 1` 描述的是「浏览器在导航到一个网页」，
     而这条请求带着 `authorization: DPoP` 和 JSON body 打 API。

浏览器头对「通过上游门禁」没有任何帮助（门禁只看 `x-freecode-conversation`），
纯粹是把自己暴露成一个「浏览器在伪装成 CLI」的请求。故一律关掉。

## 为什么自己复刻 Bun 的头形状

Bun 在线上发出的请求头有两个可复刻的确定规律（本地实测，见
`capture_20261227/probe_bun_target.py`）：

  1. **大小写规范化**：已知标准头写成 Title-Case（`Accept`、`Content-Type`、
     `User-Agent`、`Authorization`…），未知头原样保留小写（`dpop`、
     `x-freecode-*`）。
  2. **排序**：按**规范化后**的头名做 ASCII 排序（大小写敏感），所以
     标准头全在前、`dpop` 在 `User-Agent` 之后、`x-freecode-*` 在最后。

`bake()` 就是把这两条规律实现出来，让云端发出的**用户头块与客户端逐字节
一致**（顺序与大小写都一致）。

## 连接复用

`curl_cffi.Session` 是长连接池，进程内共享一个实例即可复用 TCP + TLS 会话。
它**线程安全**（内部每次请求独立 handle），网关的 `asyncio.to_thread` 场景可以共用。

⚠️ `curl_cffi` 的 `Session` 不能跨进程 fork 后复用（fork 后句柄失效）。
网关是单进程多线程，不涉及 fork，正常使用即可。
"""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger("admin.platform.freecode.transport")

#: 复刻的浏览器基线。Bun 引擎用 BoringSSL + Chromium 的握手，这里取 Chrome 136。
IMPERSONATE = "chrome136"

#: 是否注入 Chromium 的浏览器默认头。
#:
#: **False**。原因见文件头「为什么必须关掉 curl_cffi 的浏览器默认头」。
#: 只影响 HTTP 头，不影响 TLS 指纹 —— `curl_cffi` 的 impersonate 在
#: `default_headers=False` 时依然完整复刻 ClientHello（JA3/JA4/扩展顺序）。
BROWSER_DEFAULT_HEADERS = False

#: Bun（客户端引擎的 HTTP 栈）在没有显式指定时用的 Accept-Encoding。
#:
#: 实测 curl_cffi 对 gzip / deflate / br / zstd 都能自动解压，所以这里直接
#: 与客户端对齐是安全的。
BUN_ACCEPT_ENCODING = "gzip, deflate, br, zstd"

#: Bun 的头名规范化表：**已知**标准头写成 Title-Case，未知头原样保留。
#:
#: 实测（`probe_bun_case.py`）：`accept-encoding` → `Accept-Encoding`、
#: `content-encoding` → `Content-Encoding`、`referer` → `Referer`；
#: 而 `dpop`、`x-custom-thing`、`x-freecode-*` 保持小写。
#:
#: 只收录 FreeCode 实际会发的那几个，避免把表做成通用 MIME 表 —— 表外的头
#: 一律原样透传，与 Bun 的「未知头不处理」行为一致。
_CANONICAL_NAMES = {
    "accept": "Accept",
    "accept-encoding": "Accept-Encoding",
    "authorization": "Authorization",
    "content-encoding": "Content-Encoding",
    "content-type": "Content-Type",
    "referer": "Referer",
    "user-agent": "User-Agent",
}

#: 这些头由传输层自己生成，不能进用户头块（否则会重复或覆盖错误）。
_RESERVED_NAMES = frozenset({"host", "content-length"})

#: 默认超时（秒）。与 client.INFER_TIMEOUT 对齐由调用方传入。
DEFAULT_TIMEOUT = 600.0

_SESSION_LOCK = threading.Lock()
_SESSION = None

try:
    from curl_cffi import CurlHttpVersion
    from curl_cffi import requests as _cr

    AVAILABLE = True
except Exception as _exc:  # noqa: BLE001 - 装不上也不能让整个网关起不来
    CurlHttpVersion = None
    _cr = None
    AVAILABLE = False
    # ⚠️ 这里**不降级到 httpx**。
    #
    # 2026-12-27 实测（同一台机器、同一账号、同一份请求头，唯一差异是 TLS 栈）：
    #
    #     httpx（OpenSSL 1.1.1k）  → 120381ms  _ssl.c:999: handshake operation timed out
    #     curl_cffi（BoringSSL）   →   2531ms  拿到 HTTP 响应
    #
    # 上游在 **TLS 握手阶段**就不完成协商（不是 HTTP 层的 403），所以换任何
    # HTTP 层的头都无效。降级到 httpx 的后果是「所有请求都超时」——
    # 比直接报错难查得多（表现为 slot_busy / 429 的假象）。
    #
    # 所以这里让 `session()` **直接抛 RuntimeError**：让调用方看到明确的
    # 「缺 curl_cffi」而不是一连串超时。面板/自检可以用 `available()` 提前探。
    logger.error(
        "curl_cffi 不可用（%s）：FreeCode 通道无法工作。"
        "上游在 TLS 握手阶段就拦掉 OpenSSL 1.1.1k 的 ClientHello，"
        "httpx 会 100%% 超时。请安装 curl_cffi>=0.17,<0.18。",
        type(_exc).__name__)


def available() -> bool:
    """curl_cffi 是否可用（面板/自检用）。"""
    return AVAILABLE


def bake(headers: dict | None) -> dict:
    """把请求头整理成客户端（Bun）在线上实际发出的形状。

    ## 做了什么

      1. **大小写规范化**：已知标准头 → Title-Case（`accept` → `Accept`、
         `content-type` → `Content-Type`）；未知头原样保留（`dpop`、
         `x-freecode-*`）。这是 Bun 的行为，实测见 `probe_bun_case.py`。
      2. **排序**：按规范化后的头名做 ASCII 排序（大小写敏感）。Bun 排完是
         `Accept` → … → `User-Agent` → `dpop` → `x-freecode-*`；用规范化名
         排序才能得到这个结果（用原始小写名排序会让 `dpop` 排到
         `Authorization` 之前）。
      3. **补 Bun 的默认头**：`Accept-Encoding`（未指定时）与
         `Connection: keep-alive`。

    ## 为什么要排序

    HTTP/1.1 的请求头顺序本身就是一个被动指纹面。Bun 的顺序是确定的
    （规范名排序），云端如果按字典插入序发，同一台机器两次请求的顺序就会
    随代码改动而漂移。排序之后，头块与客户端**逐字节一致**。

    ## 边界

    `Host` / `Content-Length` 由 libcurl 自己生成，不进这个列表
    （显式塞进去会与 libcurl 生成的头重复）。libcurl 会把 `Host` 放在最前、
    `Connection` 放在最后，与 Bun 的位置不同 —— 这三个传输层头的位置无法
    通过 curl_cffi 的接口控制，属于已知且可接受的差异；**用户头块是完全
    一致的**。
    """
    source: dict[str, str] = {}
    for key, value in (headers or {}).items():
        if value is None:
            continue
        text = str(value)
        if not text:
            continue
        lowered = str(key).lower()
        if lowered in _RESERVED_NAMES:
            continue
        source[_CANONICAL_NAMES.get(lowered, str(key))] = text

    ordered = dict(sorted(source.items(), key=lambda item: item[0]))
    if not any(name.lower() == "accept-encoding" for name in ordered):
        ordered["Accept-Encoding"] = BUN_ACCEPT_ENCODING
    # Bun 在用户头块之后固定带这个头（实测）。
    ordered["Connection"] = "keep-alive"
    return ordered


def session(timeout: float = DEFAULT_TIMEOUT):
    """共享的 curl_cffi Session（HTTP/1.1 + Chromium 指纹）。

    `timeout` 只在首次创建时生效；后续调用的不同 timeout 由各自请求传入
    覆盖（`Session.request(timeout=...)`），所以这里不按 timeout 分池。
    """
    global _SESSION
    if not AVAILABLE:
        raise RuntimeError("curl_cffi 未安装：pip install curl_cffi")
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                _SESSION = _cr.Session(
                    impersonate=IMPERSONATE,
                    http_version=CurlHttpVersion.V1_1,
                    timeout=timeout,
                    default_headers=BROWSER_DEFAULT_HEADERS,
                )
                logger.info("FreeCode 传输层就绪：curl_cffi %s + %s + HTTP/1.1%s",
                            _version_of(), IMPERSONATE,
                            "" if BROWSER_DEFAULT_HEADERS else " + 无浏览器默认头")
    return _SESSION


def _version_of() -> str:
    """curl_cffi 版本号（模块上不一定有 `__version__`，从包元数据兜底）。"""
    for attr in ("__version__", "version"):
        value = getattr(_cr, attr, "")
        if value:
            return str(value)
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("curl_cffi")
    except Exception:  # noqa: BLE001 - 版本读不到不影响功能
        return "unknown"


def close() -> None:
    """关掉共享 Session（测试清理 / 进程退出）。"""
    global _SESSION
    with _SESSION_LOCK:
        current, _SESSION = _SESSION, None
    if current is not None:
        try:
            current.close()
        except Exception:  # noqa: BLE001
            pass


class Response:
    """把 curl_cffi 的响应包成 httpx 风格，让上层代码不用区分（status_code / text / headers / json）。

    ## 为什么还要包一层

    `client.py` 里已经写好了 `response.status_code` / `response.text` /
    `_json_of(response)` / `dict(response.headers)` 的取值路径。包一层比改
    几十处调用点安全，也让「日后换回 httpx」只需要改这一个文件。
    """

    __slots__ = ("status_code", "text", "headers", "content", "_raw")

    def __init__(self, raw) -> None:
        self._raw = raw
        self.status_code = int(getattr(raw, "status_code", 0) or 0)
        self.text = getattr(raw, "text", "") or ""
        self.content = getattr(raw, "content", b"") or b""
        self.headers = dict(getattr(raw, "headers", {}) or {})

    def json(self):
        import json as _json

        return _json.loads(self.text)


def request(method: str, url: str, *, headers: dict | None = None,
            content: bytes | None = None, data=None, timeout: float | None = None,
            allow_redirects: bool = False) -> Response:
    """同步请求（curl_cffi，HTTP/1.1，Chromium 指纹）。"""
    http = session(timeout or DEFAULT_TIMEOUT)
    raw = http.request(method.upper(), url, headers=bake(headers),
                       data=content if content is not None else data,
                       timeout=timeout or DEFAULT_TIMEOUT,
                       allow_redirects=allow_redirects)
    return Response(raw)
