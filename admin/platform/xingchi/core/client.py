"""星驰公益站（xingchiapi.com）上游客户端。

## 与其它平台的差别

1. **鉴权就是 Bearer key**（`sk-...`），不是设备码/扫码。
2. **站点已停用 `/v1/chat/completions`**，只放 `/v1/responses`；
   用 chat 会收到 `chat_completions_disabled`（400）。
3. **有客户端指纹校验**：不带 Codex CLI 的 UA / originator，`/v1/responses`
   会走另一条降级链路（甚至 403 `client_not_allowed`）。
4. 每个 key 绑定一个分组（`group_id`），分组决定能看到哪些模型。

## 为什么用 urllib 而不是 httpx

与 marvis 网关保持一致：`admin.server` 是单进程单 worker 的 uvicorn，
同步上游调用必须 `to_thread` 丢进工作线程，否则一条慢响应会把全网关钉住。
"""
from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
import zlib
from datetime import timezone
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import quote

BASE = "https://api.xingchiapi.com"

#: Codex 的模型目录接口要带 `client_version`；不带时 `/v1/models` 只回
#: `id` / `display_name`，上下文与思考档位不会出现。
#:
#: 目录里的关键字段：`context_window`、`max_context_window`、
#: `effective_context_window_percent`、`supported_reasoning_levels`、
#: `default_reasoning_level`。
#: 其中 `ultra` 是 Codex 客户端自己的档位，上游只认到 `max`，所以不对外公布。
CODEX_CLIENT_VERSION = (os.getenv("XINGCHI_CODEX_CLIENT_VERSION") or "0.171.0").strip()

#: 目录里不公布输出上限的模型，用厂商模型页的公开值补。
MODEL_MAX_OUTPUT = {
    "gpt-6.1-sol": 128_000,
}

#: 上游真正接受的思考档位（`ultra` 只存在于 Codex 客户端，发出去前会映射到 `max`）。
_UPSTREAM_EFFORTS = ("low", "medium", "high", "xhigh", "max")


#: 站点认这个指纹；换成普通 UA 会被 `client_not_allowed` 拦掉。
#:
#: ## 为什么 UA 的版本号必须跟 `CODEX_CLIENT_VERSION` 同源
#:
#: 2026-12-13 站点把入口规则改成「只认**最新版**官方编程客户端」，并且明确把
#: 「伪装旧版」列进拒绝名单。当时这里写死 `codex_cli_rs/0.60.0`，而目录请求
#: 带的是 `client_version=0.171.0` —— 两个版本号差了三代，站点判定为伪装版：
#:
#:     403 client_not_allowed：本站仅支持最新版官方编程客户端使用…
#:
#: 后果不是「这一条请求失败」，而是**全池 61 个号在几分钟内被熔断冷却**，
#: 对外就是 503「星驰号池无可用账号」。同一个故障会让运维误判成「号全被封了」
#: 而去批量删号建号 —— 实际上一个号都没事，只有指纹过期了。
#:
#: 所以：UA = 目录版本，单一旋钮。要跟站点对齐只改 `XINGCHI_CODEX_CLIENT_VERSION`
#: （或整体覆盖 `XINGCHI_CODEX_UA`），别再出现第二个写死的版本号。
CODEX_UA = (os.getenv("XINGCHI_CODEX_UA")
            or f"codex_cli_rs/{CODEX_CLIENT_VERSION} "
               "(Windows 10.0.26200; x86_64) vscode").strip()
CODEX_HEADERS = {
    "User-Agent": CODEX_UA,
    "originator": "codex_cli_rs",
}


#: 上游**静默**多久就判死（秒）。它限制的是「两次读之间空等多久」，不是总时长：
#: 正常的流式回答会持续吐 delta，读永远不会等满这么久。
#:
#: 为什么要有（2026-12-08 实测）：星驰的中继在静默约 180 秒后会放弃生成、
#: 回 `response.failed`（code=`stream_timeout`），但它**不保证每次都判**——
#: 同一天有一次静默 5 分钟以上仍不结束，客户端只能自己超时退出，落库就变成
#: 「耗时 5 分钟、上下行 0 token」。180 秒对齐上游自己的口径：更短会误杀长
#: 思考的安静期，更长就等于让客户端替网关判超时。
STREAM_IDLE_ENV = "XINGCHI_STREAM_IDLE_SECONDS"
STREAM_IDLE_DEFAULT = 180.0
#: 极端兜底：单次 socket 操作的上限，不允许把网关挂死在这里。
STREAM_IDLE_MAX = 600.0


def stream_idle_seconds() -> float:
    """静默判死阈值。坏值/越界值一律退回默认 —— 配置写错不能把网关变成秒断。"""
    raw = (os.environ.get(STREAM_IDLE_ENV) or "").strip()
    if not raw:
        return STREAM_IDLE_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return STREAM_IDLE_DEFAULT
    if not (5.0 <= value <= STREAM_IDLE_MAX):
        return STREAM_IDLE_DEFAULT
    return value


class UpstreamError(Exception):
    """上游明确返回的错误（带状态码与响应体）。"""

    def __init__(self, status: int, body: str, *, url: str = "", retry_after=None,
                 body_incomplete: bool = False):
        super().__init__(f"upstream {status}")
        self.status = status
        self.body = body
        self.body_incomplete = body_incomplete
        self.url = url
        self.retry_after = (str(retry_after)[:128]
                            if isinstance(retry_after, (str, int, float))
                            and not isinstance(retry_after, bool) else None)

    def json(self) -> dict:
        try:
            return json.loads(self.body)
        except Exception:  # noqa: BLE001
            return {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """请求只发往指定端点。不要解析 Location、重发请求或转发请求头。"""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _opener(proxy: str = "") -> urllib.request.OpenerDirector:
    """只使用调用方显式指定的代理，保留证书链和主机名校验，不跟随重定向。

    HTTPS 建连时间受 `ADMIN_UPSTREAM_CONNECT_TIMEOUT` 限制（默认 10 秒，
    设为 0 则沿用调用方超时）。建连后恢复调用方指定的读写超时。
    """
    from admin.networking import upstream_http

    # 复用证书信任库和建连超时。每个响应仍独占 socket，网关取消时可单独中断。
    return upstream_http.build_opener(False, _NoRedirect(), proxy=proxy)


def open_stream(path: str, body: dict, key: str, *, timeout: float | None = None,
                proxy: str = ""):
    """发起流式请求，返回原始 HTTPResponse（调用方负责关闭）。

    `timeout` 是**单次 socket 操作**的上限，也就是「上游多久没动静算超时」。
    不传就用 `stream_idle_seconds()`（默认 180 秒）。传 600 那种「总时长」
    语义的旧值没有意义：一个正常吐字十分钟的回答，每次读都是毫秒级返回。
    """
    data = _encode_json(body)
    req = urllib.request.Request(BASE + path, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    # http.client 默认发送 Accept-Encoding: identity。原始流必须可直接 read1()，
    # 不在此层预读、解压或等待完整事件。
    resp = _open(req, timeout=stream_idle_seconds() if timeout is None else timeout, proxy=proxy)
    try:
        headers = getattr(resp, "headers", None)
        media = _media_type(headers)
        if (media not in ("", "text/event-stream", "application/json")
                or _encoding(headers) != "identity"):
            raise ValueError
        # 只留本地流处理所需字段。HTTPResponse 已独立记录长度及分块传输状态。
        safe = http.client.HTTPMessage()
        if media:
            safe["Content-Type"] = media
        retry = _retry_after(headers)
        if retry:
            safe["Retry-After"] = retry
        resp.headers = safe
        return resp
    except ValueError:
        resp.close()
        raise UpstreamError(502, "") from None


def post_json(path: str, body: dict, key: str, *, timeout: float = 120.0,
              proxy: str = "") -> dict:
    data = _encode_json(body)
    req = urllib.request.Request(BASE + path, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("Accept-Encoding", "gzip")
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    with _open(req, timeout=timeout, proxy=proxy) as resp:
        return _read_json(resp)


def _get_json(path: str, key: str, *, timeout: float = 30.0,
              proxy: str = "") -> dict:
    """带 Codex 指纹的 GET，返回解析后的 JSON 对象。"""
    req = urllib.request.Request(BASE + path, method="GET")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Accept", "application/json")
    req.add_header("Accept-Encoding", "gzip")
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    with _open(req, timeout=timeout, proxy=proxy) as resp:
        payload = _read_json(resp)
    return payload if isinstance(payload, dict) else {}


# 网关最多解析 16,384 个字符的错误 JSON。按 UTF-8 每字符最多 4 字节留足空间。
_MAX_ERROR_BYTES = 64 * 1024
_MAX_JSON_BYTES = 16 * 1024 * 1024


def _single_header(headers, name: str) -> str:
    if not headers:
        return ""
    values = [v for k, v in headers.items() if k.lower() == name]
    if len(values) > 1:
        raise ValueError
    return values[0].strip() if values else ""


def _retry_after(headers) -> str | None:
    """保留秒数或规范化后的 HTTP 日期，忽略重复、过长或畸形的值。"""
    try:
        value = _single_header(headers, "retry-after")
        if not value or len(value) > 128 or not value.isascii() or not value.isprintable():
            return None
        if value.isdecimal():
            return value
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return format_datetime(date.astimezone(timezone.utc), usegmt=True)
    except (TypeError, ValueError, OverflowError):
        return None


def _media_type(headers) -> str:
    media = _single_header(headers, "content-type").partition(";")[0].strip().lower()
    if media.startswith("application/") and media.endswith("+json"):
        return "application/json"
    return media


def _encoding(headers) -> str:
    return _single_header(headers, "content-encoding").lower() or "identity"


def _read_body(resp, headers, limit: int) -> bytes:
    """分别限制线上字节与解压后字节。只接受单层、单成员且校验完整的 gzip。"""
    encoding = _encoding(headers)
    # HTTPResponse.read(n) 在 Content-Length 未读满时也可能只返回前缀。
    length = getattr(resp, "length", None)
    if encoding not in ("identity", "gzip") or (length is not None and length > limit):
        raise ValueError
    data = resp.read(limit + 1)
    if len(data) > limit or (length is not None and len(data) != length):
        raise ValueError
    if encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        data = decoder.decompress(data, limit + 1)
        if len(data) > limit or not decoder.eof or decoder.unused_data:
            raise ValueError
    return data


def _read_json(resp):
    try:
        if _media_type(resp.headers) not in ("", "application/json"):
            raise ValueError
        return json.loads(_read_body(resp, resp.headers, _MAX_JSON_BYTES).decode("utf-8"))
    except TimeoutError:
        raise UpstreamError(504, "") from None
    except (OSError, ValueError, RecursionError, zlib.error, http.client.HTTPException):
        raise UpstreamError(502, "") from None


def _open(req: urllib.request.Request, *, timeout: float, proxy: str):
    """成功响应由调用方关闭。错误响应在此关闭，超长或不完整的正文不参与分类。"""
    try:
        return _opener(proxy).open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        with exc:
            body, incomplete = "", False
            if exc.code >= 400:
                try:
                    body = _read_body(exc.fp, exc.headers, _MAX_ERROR_BYTES).decode("utf-8")
                except (OSError, ValueError, zlib.error, http.client.HTTPException):
                    incomplete = True
            raise UpstreamError(exc.code, body, url=req.full_url, body_incomplete=incomplete,
                                retry_after=_retry_after(exc.headers)) from None


def _encode_json(body: dict) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def catalog_models(payload: dict) -> list[dict]:
    """Codex 目录 → 标准 `/v1/models` 行，并把能力字段压成 model_configs 认的键。

    **不直接透传 65 KB 的 `model_messages`**：那是 Codex 的提示词工程，
    对网关客户端没有意义。只保留上下文、模态、工具、思考档位。
    """
    rows: list[dict] = []
    for item in payload.get("models") or []:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("id") or "").strip()
        if not slug:
            continue
        display = str(item.get("display_name") or slug).strip() or slug
        ctx = item.get("context_window")
        max_ctx = item.get("max_context_window")
        try:
            ctx = int(ctx or 0)
        except (TypeError, ValueError):
            ctx = 0
        try:
            max_ctx = int(max_ctx or 0)
        except (TypeError, ValueError):
            max_ctx = 0
        modalities = [str(x).strip().lower() for x in (item.get("input_modalities") or [])
                      if str(x).strip()]
        efforts: list[str] = []
        for level in item.get("supported_reasoning_levels") or []:
            effort = (str(level.get("effort") or "") if isinstance(level, dict)
                      else str(level or "")).strip().lower()
            if effort in _UPSTREAM_EFFORTS and effort not in efforts:
                efforts.append(effort)
        # 统一按由低到高的顺序输出，前端/客户端的选择器才稳定。
        efforts = [level for level in _UPSTREAM_EFFORTS if level in efforts]

        row: dict = {
            "id": slug,
            "object": "model",
            "created": int(item.get("created") or 0),
            "owned_by": "openai",
            "name": display,
            "display_name": display,
            "description": str(item.get("description") or ""),
            "inputModalities": modalities,
            "supportsImages": "image" in modalities,
            "supportsToolCall": True,
        }
        if ctx:
            row["contextWindow"] = ctx
            row["maxInputTokens"] = ctx
        if max_ctx:
            # 仅作审计/展示：真正对客户端公布的窗口是 context_window。
            row["maxContextWindow"] = max_ctx
        output = int(MODEL_MAX_OUTPUT.get(slug.lower()) or 0)
        if output:
            row["maxTokens"] = output
            row["maxOutputTokens"] = output
        if efforts:
            row["supportsReasoning"] = True
            row["onlyReasoning"] = True
            row["reasoning"] = {
                "supportedEfforts": efforts,
                # 网关默认给最高档；上游目录自己的默认值在 upstreamDefaultEffort 里。
                "defaultEffort": efforts[-1],
                "upstreamDefaultEffort": str(item.get("default_reasoning_level") or ""),
                "canDisableThinking": False,
            }
        rows.append(row)
    return rows


def list_models(key: str, *, timeout: float = 30.0, proxy: str = "") -> list[dict]:
    """模型清单。优先读 Codex 目录（带上下文/思考档位），失败再退回普通接口。"""
    request_options = {"timeout": timeout}
    if proxy:
        request_options["proxy"] = proxy
    payload: dict = {}
    if CODEX_CLIENT_VERSION:
        try:
            payload = _get_json(
                "/v1/models?client_version=" + quote(CODEX_CLIENT_VERSION),
                key, **request_options,
            )
        except UpstreamError as exc:
            if exc.status not in (400, 404, 405, 422):
                raise
            payload = {}
    if isinstance(payload.get("models"), list):
        return catalog_models(payload)
    plain = payload if isinstance(payload.get("data"), list) else _get_json(
        "/v1/models", key, **request_options)
    return plain.get("data") or []


def _header_value(headers, name: str) -> str:
    """Read one header from Starlette Headers or a plain case-sensitive dict."""
    if headers is None:
        return ""
    value = None
    try:
        value = headers.get(name)
    except Exception:  # noqa: BLE001
        value = None
    if value is None:
        try:
            wanted = name.lower()
            for key, item in headers.items():
                if str(key).lower() == wanted:
                    value = item
                    break
        except Exception:  # noqa: BLE001
            value = None
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:  # noqa: BLE001
        return ""


def _turn_metadata_object(headers, body: dict) -> dict:
    """Prefer the real inbound Desktop metadata; fall back to client_metadata."""
    client_meta = body.get("client_metadata") if isinstance(body.get("client_metadata"), dict) else {}
    raw = _header_value(headers, "x-codex-turn-metadata")
    if not raw:
        raw = str(client_meta.get("x-codex-turn-metadata") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def child_scope(headers, body: dict) -> str:
    """Partition a parent's local state by a bounded, explicit child identity.

    Only a digest is retained. Never derive the child from message text,
    a turn id, or a role shared by all children.
    """
    import hashlib
    body = body if isinstance(body, dict) else {}
    meta = _turn_metadata_object(headers, body)
    cm = body.get("client_metadata")
    cm = cm if isinstance(cm, dict) else {}

    def value(raw):
        if isinstance(raw, str) and 0 < len(raw) <= 4096 and raw.isprintable():
            return raw.strip()
        return ""

    def fields(name, aliases=()):
        values = [_header_value(headers, h) for h in aliases]
        values.extend(obj.get(name) for obj in (meta, cm, body))
        return list(dict.fromkeys(v for raw in values if (v := value(raw))))

    agent = fields("agent_id", ("x-codex-agent-id", "x-agent-id"))
    child = fields("subagent_id", ("x-codex-subagent-id", "x-subagent-id"))
    child += fields("child_session_id", ("x-child-session-id",))
    path = [v for v in fields("agent_name") if v.startswith("/root/") and len(v) > 6]
    parent = fields("parent_thread_id", ("x-codex-parent-thread-id", "x-parent-thread-id"))
    parent += fields("parent_session_id", ("x-parent-session-id",))
    thread = fields("thread_id", ("thread-id", "thread_id", "x-thread-id"))
    session = fields("session_id", ("session-id", "x-session-id", "x-conversation-id", "session_id"))
    if not (child or path or parent or agent):
        return ""
    if not (session or thread or parent or child or agent):
        return ""
    raw = json.dumps([session, thread, parent, child, agent, path],
                     ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("ascii")).hexdigest()
