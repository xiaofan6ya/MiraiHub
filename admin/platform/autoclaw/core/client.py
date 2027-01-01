"""AutoClaw 上游 HTTP 客户端：对话（Anthropic Messages）/ 目录 / 配额 / 点数 / 续期。

## 与 MiniMax / Loomy 客户端的差别

* 对话上游是 **Anthropic Messages 协议**，所以这里没有 OpenAI 形态的
  `request_json` 转换，只有「透传 + 状态码判错」；
* 账号面（目录 / 配额 / 点数 / 续期）走**信封响应**
  `{"code":0|非0,"data":…,"msg":…}`，HTTP 200 也可能是失败 —— 必须解信封，
  不能只看状态码；
* 对话面用 `X-Authorization` 而不是 `Authorization`（见 `endpoints` 顶部注释），
  且必须带 `X-Request-Model`；
* 上游会把凭证拼进 401 响应体，`detail` 一律脱敏后再落日志。

## 错误分类（`kind`）怎么用

| kind | 触发 | 上层动作 |
|---|---|---|
| `auth` | 401/403 凭证被拒 | 冷却 15 分钟 + 尝试续期 |
| `quota` | 402 / 409001（未绑定 MaaS） / 配额条目耗尽 | 冷却 30 分钟，不打熔断 |
| `policy` | 406 空体（账号侧模型网关不可用） | **不冷却**，原样回给调用方 |
| `rate` | 429 | 冷却 60 秒 |
| `model` | 400「非法模型」/ 404 | 请求侧问题，不换号重试 |
| `network` | 连接/超时 | 冷却 30 秒 |
| `upstream` | 其余 5xx | 换号重试 |
"""
from __future__ import annotations

import json
import logging
import re
import time

import httpx

from admin.platform.autoclaw.core import endpoints

logger = logging.getLogger("admin.platform.autoclaw.client")

# read=600s：帧间隔上限（上游思考静默期不能被掐断）
TIMEOUT = httpx.Timeout(connect=15.0, read=600.0, write=60.0, pool=15.0)
SHORT_TIMEOUT = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)


class UpstreamError(Exception):
    """上游业务/传输错误（带分类，供冷却与哨兵使用）。"""

    def __init__(self, message: str, *, status: int = 0, kind: str = "upstream",
                 code=None, payload=None, detail: str = "",
                 anthropic_style: bool = False):
        super().__init__(message)
        self.message = message
        self.status = int(status or 0)
        self.kind = kind
        self.code = code
        self.payload = payload
        self.detail = detail
        self.anthropic_style = anthropic_style

    @property
    def retryable(self) -> bool:
        return self.kind in ("rate", "upstream", "network")

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status,
                "kind": self.kind, "code": self.code}


def _redact(text: str, limit: int = 400) -> str:
    """把可能承载凭证的片段打码（Bearer / JWT / refresh_token）。"""
    value = re.sub(r"(Bearer\s+)\S+", r"\1***", str(text or ""))
    value = re.sub(r"(eyJ[A-Za-z0-9_\-]{8,})\.[A-Za-z0-9_\-.]{8,}",
                   "***JWT***", value)
    value = re.sub(r'("(?:access|refresh)_?[Tt]oken"\s*:\s*")[^"]+', r"\1***",
                   value)
    return value[:limit]


def _classify(status: int, text: str) -> tuple[str, str]:
    """(kind, 给人看的说明)。按状态码优先，再用正文关键词兜底。"""
    low = str(text or "").lower()
    if status in (401, 403):
        return "auth", ("凭证无效或已过期（上游 %d）：请在 AutoClaw 客户端重新登录，"
                        "再「扫描本机」导入" % status)
    if status == 402:
        return "quota", "账号额度不足（上游 402）"
    if status == 409:
        return "quota", "账号状态异常（上游 409）"
    if status == 429:
        return "rate", "上游限流，请稍后重试（429）"
    if status == 406:
        # 2026-12-31 真机实测：同账号同 token，客户端原生请求 200、网关转发 406，
        # 差异在请求体特征（max_tokens<10000 / 无 AutoClaw 首行 / 被拦身份句）。
        # 转发前已由 gateway._prepare_autoclaw_body() 补齐，这里仍归 policy。
        return "policy", ("上游拒绝该账号的模型请求（406）：请求体未通过网关校验"
                          "（system 身份句 / max_tokens 阈值），"
                          "或该模型未对本号开通；请在 AutoClaw 客户端完成 MaaS 注册后重试")
    if status == 404:
        return "model", "上游路径或模型不存在（404）"
    if "非法模型" in text or "invalid model" in low or "model_not_found" in low:
        return "model", "上游不认这个模型 id（%s）" % (text or "").strip()[:80]
    if "invalid token" in low or "token expired" in low:
        return "auth", "凭证无效或已过期（上游 401）"
    if "quota" in low or "insufficient" in low or "额度" in text:
        return "quota", "账号额度不足"
    if "rate limit" in low or "too many requests" in low:
        return "rate", "上游限流"
    return "upstream", "上游错误（HTTP %d）" % status


def _error_of(status: int, text: str, payload) -> UpstreamError:
    kind, shown = _classify(status, text)
    message = shown
    if status == 400 and isinstance(payload, dict):
        error = payload.get("error")
        raw = payload.get("message")
        if not raw and isinstance(error, dict):
            raw = error.get("message")
        elif not raw and isinstance(error, str):
            raw = error
        raw = str(raw or "").strip()
        if raw:
            message = "上游拒绝请求（400）：%s" % raw[:160]
    return UpstreamError(message, status=status, kind=kind,
                         code=_code_of(payload),
                         payload=payload if isinstance(payload, dict) else None,
                         detail=_redact(text),
                         anthropic_style=bool(payload
                                              and isinstance(payload.get("error"), dict)))


def _code_of(payload) -> object:
    if isinstance(payload, dict):
        for key in ("code", "errorCode", "error_code"):
            value = payload.get(key)
            if isinstance(value, (int, str)) and str(value).strip():
                return value
    return None


def _envelope(payload) -> tuple[int | None, dict | None]:
    """拆信封：返回 `(code, data)`；不是信封返回 `(None, None)`。"""
    if not isinstance(payload, dict):
        return None, None
    code = payload.get("code")
    if not isinstance(code, int):
        return None, None
    data = payload.get("data")
    return code, data if isinstance(data, dict) else None


def _parse(text: str):
    try:
        return json.loads(text) if text.strip() else None
    except ValueError:
        return None


def request_json(method: str, url: str, *, headers: dict,
                 json_body=None, params=None, account_id=None,
                 context: str = "", timeout=None, expect_envelope: bool = False):
    """账号面 JSON 请求（目录 / 配额 / 点数 / 续期）。

    `expect_envelope=True` 时要求信封 `code == 0`，否则抛 `UpstreamError`：
    这几个接口失败也是 HTTP 200，只看状态码会把 `400000 未登录`
    当成「成功拿到空列表」。
    """
    tag = "autoclaw#%s" % (account_id if account_id is not None else "-")
    from admin import http_shared

    try:
        with httpx.Client(
                follow_redirects=True,
                **http_shared.client_kwargs(
                    "autoclaw", timeout=timeout or TIMEOUT)) as client:
            resp = client.request(method, url, headers=headers, json=json_body,
                                  params=params)
    except httpx.HTTPError as exc:
        raise UpstreamError("%s 网络错误（%s）%s"
                            % (tag, type(exc).__name__,
                               (" · " + context) if context else ""),
                            kind="network", detail=_redact(str(exc))) from exc
    text = resp.text or ""
    payload = _parse(text)
    if resp.status_code >= 400:
        raise _error_of(resp.status_code, text, payload)
    if expect_envelope:
        code, data = _envelope(payload)
        if code is None:
            raise UpstreamError("%s %s 返回非信封结构（HTTP %d）"
                                % (tag, context or "接口", resp.status_code),
                                kind="upstream", detail=_redact(text))
        if code != 0:
            msg = ""
            if isinstance(payload, dict):
                msg = str(payload.get("msg") or payload.get("message") or "")
            kind = "quota" if code in (409001, 409002) else (
                "auth" if code in (400000, 400001, 400002) else "upstream")
            raise UpstreamError(
                "%s %s 失败（code=%s%s）"
                % (tag, context or "接口", code, (" · " + msg[:80]) if msg else ""),
                status=resp.status_code, kind=kind, code=code,
                payload=payload if isinstance(payload, dict) else None,
                detail=_redact(text))
        return data if data is not None else payload
    if payload is None:
        raise UpstreamError("%s 返回非 JSON（HTTP %d）" % (tag, resp.status_code),
                            kind="upstream", detail=_redact(text))
    return payload


def open_stream(url: str, *, headers: dict, json_body=None, account_id=None,
                stats: dict | None = None):
    """打开上游 SSE 流（Anthropic 事件流，原样字节）。调用方负责 close。"""
    tag = "autoclaw#%s" % (account_id if account_id is not None else "-")
    started = time.perf_counter()
    from admin import http_shared

    client = httpx.Client(follow_redirects=True,
                          **http_shared.client_kwargs("autoclaw", timeout=TIMEOUT))
    body = dict(json_body or {})
    body["stream"] = True
    try:
        resp = client.send(client.build_request(
            "POST", url, headers=headers, json=body), stream=True)
    except httpx.HTTPError as exc:
        client.close()
        raise UpstreamError("%s 网络错误（%s）" % (tag, type(exc).__name__),
                            kind="network", detail=_redact(str(exc))) from exc
    if resp.status_code >= 400:
        text = ""
        try:
            text = resp.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读不到错误体也要关连接
            pass
        finally:
            resp.close()
            client.close()
        raise _error_of(resp.status_code, text, _parse(text))
    if stats is not None:
        try:
            stats["ttfb_ms"] = int((time.perf_counter() - started) * 1000)
        except Exception:  # noqa: BLE001 - 统计失败不影响转发
            pass
    resp._autoclaw_client = client  # type: ignore[attr-defined]
    return resp


def close_stream(resp) -> None:
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass
    client = getattr(resp, "_autoclaw_client", None)
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 账号面：目录 / 配额 / 点数 / 续期
# ---------------------------------------------------------------------------
def fetch_catalog(token: str, *, account_id=None) -> list[dict]:
    """`GET /autoclaw-proxy/proxy/autoclaw-model-config` → 模型列表。

    返回空列表时**不能**当「这个号没有模型」处理（可能是权限/风控），
    调用方要保留上一次成功快照。
    """
    payload = request_json(
        "GET", endpoints.url(endpoints.MODEL_CONFIG_PATH),
        headers=endpoints.account_headers(token), account_id=account_id,
        context="模型目录", timeout=SHORT_TIMEOUT)
    return endpoints.catalog_from_payload(payload)


def fetch_quota(token: str, *, account_id=None) -> list[dict]:
    """`GET /autoclaw-proxy/proxy/autoclaw-model-quota` → 配额条目。"""
    payload = request_json(
        "GET", endpoints.url(endpoints.MODEL_QUOTA_PATH),
        headers=endpoints.account_headers(token), account_id=account_id,
        context="模型配额", timeout=SHORT_TIMEOUT, expect_envelope=True)
    if isinstance(payload, list):
        payload = {"code": 0, "data": payload}
    return endpoints.quota_from_payload(payload)


def fetch_points(token: str, query_id: str = "", *, account_id=None) -> dict:
    """`GET /autoclaw-proxy/proxy/autoclaw-query-points?query_id=…`。

    空 `query_id` 时上游按「没有这个 run」回 0 点；这里生成一个随机 id
    让接口返回账号维度的当前点数（实测 `{"points":0}`）。
    """
    import uuid

    qid = query_id or str(uuid.uuid4())
    payload = request_json(
        "GET", endpoints.url(endpoints.QUERY_POINTS_PATH),
        headers=endpoints.account_headers(token), params={"query_id": qid},
        account_id=account_id, context="点数查询", timeout=SHORT_TIMEOUT,
        expect_envelope=True)
    if not isinstance(payload, dict):
        return {"points": 0, "query_id": qid}
    try:
        points = int(payload.get("points") or 0)
    except (TypeError, ValueError):
        points = 0
    return {"points": points, "query_id": str(payload.get("query_id") or qid)}


def refresh_credential(refresh_token: str, device_id: str = "",
                       *, account_id=None) -> dict:
    """续期：`POST /userapi/v1/refresh`，业务码 400002 再打 `agent-refresh`。

    返回 `{"access_token": "Bearer …", "refresh_token": "Bearer …"}`。
    两个端点都不认这张 refresh 票时抛 `kind="auth"`。
    """
    body = endpoints.refresh_payload(refresh_token, device_id)
    headers = endpoints.account_headers(refresh_token)
    last: UpstreamError | None = None
    for path in (endpoints.REFRESH_PATH, endpoints.AGENT_REFRESH_PATH):
        try:
            data = request_json(
                "POST", endpoints.url(path), headers=headers, json_body=body,
                account_id=account_id, context="凭证续期",
                timeout=SHORT_TIMEOUT, expect_envelope=True)
        except UpstreamError as exc:
            last = exc
            if exc.code in (400002,):
                continue  # 需要换 agent-refresh 再试一次
            raise
        access = ""
        refresh = ""
        if isinstance(data, dict):
            access = str(data.get("access_token") or "").strip()
            refresh = str(data.get("refresh_token") or "").strip()
        if not access:
            last = UpstreamError("续期响应里没有 access_token", kind="auth",
                                 detail=_redact(json.dumps(data, ensure_ascii=False)))
            continue
        return {"access_token": access,
                "refresh_token": refresh or endpoints.bearer_of(refresh_token)}
    raise last or UpstreamError("凭证续期失败", kind="auth")


def probe_chat(token: str, model: str, *, account_id=None,
               session_id: str = endpoints.PROBE_SESSION_ID) -> dict:
    """一次最小对话（健康检查用）：`max_tokens=8`，非流式。"""
    headers = endpoints.model_headers(token, model=model, session_id=session_id)
    return request_json(
        "POST", endpoints.chat_url(), headers=headers,
        json_body={"model": model, "max_tokens": 8,
                   "messages": [{"role": "user", "content": "ping"}]},
        account_id=account_id, context="对话探活", timeout=SHORT_TIMEOUT)


# ---------------------------------------------------------------------------
# 每日签到 / 积分钱包 / 积分到期（2026-12-31 实测）
#
# 端点都在 `autoglm-api.z.ai`，鉴权用账号面 `Authorization: Bearer`（不是
# 对话面的 X-Authorization）。响应是信封 `{code, data, msg}`，HTTP 200 也
# 可能是业务失败 —— 一律 `request_json(..., expect_envelope=True)`。
# ---------------------------------------------------------------------------
def fetch_checkin_card(token: str, *, account_id=None) -> dict:
    """`GET /asset-operation/api/v2/checkin/card` → 今日签到卡（信封 data）。"""
    return request_json(
        "GET", endpoints.url(endpoints.CHECKIN_CARD_PATH),
        headers=endpoints.account_headers(token), account_id=account_id,
        context="签到卡", timeout=SHORT_TIMEOUT, expect_envelope=True)


def claim_checkin(token: str, *, client_request_id: str, account_id=None) -> dict:
    """`POST /asset-operation/api/v2/checkin/claim` → 领取结果。

    `client_request_id` 是幂等键（客户端每次点领取都会生成 uuid），
    重复提交同一天同一个 key 会拿回 `already_claimed`。
    """
    import uuid as _uuid

    cid = str(client_request_id or _uuid.uuid4())
    return request_json(
        "POST", endpoints.url(endpoints.CHECKIN_CLAIM_PATH),
        headers=endpoints.account_headers(token),
        json_body={"client_request_id": cid}, account_id=account_id,
        context="签到领取", timeout=SHORT_TIMEOUT, expect_envelope=True)


def fetch_points_expiring(token: str, *, account_id=None) -> dict:
    """`GET /agent-assetmgr/api/v1/points/expiring` → 到期汇总。"""
    return request_json(
        "GET", endpoints.url(endpoints.POINTS_EXPIRING_PATH),
        headers=endpoints.account_headers(token), params={"biz_app_id": "autoclaw"},
        account_id=account_id, context="积分到期", timeout=SHORT_TIMEOUT,
        expect_envelope=True)


def fetch_points_expiring_instances(token: str, *, window_seconds: int = 604800,
                                    account_id=None) -> dict:
    """`GET .../points/expiring-instances` → 逐包到期明细（含过期时间）。

    客户端用 7 天窗口（604800s）；这里默认给全量窗口（30 天）方便面板
    展示，但接口接受任意 window_seconds。
    """
    return request_json(
        "GET", endpoints.url(endpoints.POINTS_EXPIRING_INSTANCES_PATH),
        headers=endpoints.account_headers(token),
        params={"biz_app_id": "autoclaw",
                "window_seconds": str(int(window_seconds or 2592000)),
                "page_size": "100"},
        account_id=account_id, context="积分到期明细", timeout=SHORT_TIMEOUT,
        expect_envelope=True)


def fetch_wallet(token: str, *, account_id=None) -> dict:
    """`GET /agent-assetmgr/api/v2/wallets` → 钱包总览。"""
    return request_json(
        "GET", endpoints.url(endpoints.WALLET_PATH),
        headers=endpoints.account_headers(token), params={"biz_app_id": "autoclaw"},
        account_id=account_id, context="积分钱包", timeout=SHORT_TIMEOUT,
        expect_envelope=True)


def fetch_credits_summary(token: str, *, account_id=None) -> dict:
    """`GET /agent-assetmgr/api/v2/wallets/credits/summary` → 积分总览。"""
    return request_json(
        "GET", endpoints.url(endpoints.CREDITS_SUMMARY_PATH),
        headers=endpoints.account_headers(token), params={"biz_app_id": "autoclaw"},
        account_id=account_id, context="积分总览", timeout=SHORT_TIMEOUT,
        expect_envelope=True)


def _parse_token_usage(text) -> dict:
    """账本 `token_usage` 串 `input_tokens:71050, output_tokens:6767, cache_tokens:69760`。"""
    raw = str(text or "")
    out = {"input_tokens": 0, "output_tokens": 0, "cache_tokens": 0}
    for name, value in re.findall(r"(\w+_tokens)\s*:\s*(\d+)", raw):
        if name in out:
            out[name] = int(value)
    return out


def fetch_ledger(token: str, *, page_size: int = 50, cursor: str = "",
                 flow_direction: str = "expense", account_id=None) -> dict:
    """`GET /agent-assetmgr/api/v1/ledgers_std` → 积分流水（真实扣费）。

    上游每条消费流水形如::

        {"amount": -23, "mutation_type": "debit", "occurred_at": "...",
         "metadata": {"charged_amount": "23", "original_cost": "23",
                      "model": "glm-5.4", "request_id": "<chat 的 x-request-id>",
                      "token_usage": "input_tokens:71050, output_tokens:6767, cache_tokens:69760"}}

    `metadata.charged_amount` 才是上游真实扣分；本地按倍率估算的和它差一个
    数量级（glm-5.4 实测 23 vs 175），记账要以这里为准。
    """
    params = {
        "asset_type": "point",
        "wallet_type": "all",
        "page_size": str(int(page_size or 50)),
        "flow_direction": flow_direction,
    }
    if cursor:
        params["cursor"] = cursor
    data = request_json(
        "GET", endpoints.url(endpoints.LEDGER_PATH),
        headers=endpoints.account_headers(token), params=params,
        account_id=account_id, context="积分流水", timeout=SHORT_TIMEOUT,
        expect_envelope=True)
    if not isinstance(data, dict):
        return {"entries": [], "next_cursor": ""}
    entries = []
    for item in data.get("entries") or []:
        entry = item.get("entry") if isinstance(item, dict) else None
        if not isinstance(entry, dict):
            entry = item if isinstance(item, dict) else None
        if not isinstance(entry, dict):
            continue
        meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        tokens = _parse_token_usage(meta.get("token_usage"))
        try:
            amount = float(entry.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        charged = meta.get("charged_amount")
        try:
            charged_val = abs(float(charged)) if charged is not None else abs(amount)
        except (TypeError, ValueError):
            charged_val = abs(amount)
        entries.append({
            "id": str(entry.get("id") or ""),
            "occurred_at": str(entry.get("occurred_at") or ""),
            "amount": amount,
            "charged": charged_val,
            "original_cost": meta.get("original_cost"),
            "model": str(meta.get("model") or meta.get("usage_model") or ""),
            "request_id": str(meta.get("request_id") or meta.get("query_id") or ""),
            "usage_id": str(meta.get("usage_id") or ""),
            "usage_model": str(meta.get("usage_model") or ""),
            "input_tokens": tokens["input_tokens"],
            "output_tokens": tokens["output_tokens"],
            "cache_tokens": tokens["cache_tokens"],
            "description": str(meta.get("description") or entry.get("description") or ""),
        })
    nxt = data.get("next_page_token") or data.get("next_cursor") or ""
    return {"entries": entries, "next_cursor": str(nxt or "")}


def find_ledger_charge(token: str, request_id: str, *, attempts: int = 4,
                       delay: float = 0.2, page_size: int = 30,
                       account_id=None) -> dict | None:
    """按 chat 的 `x-request-id` 在最新消费流水里找这条请求的真实扣分。

    流水是异步落账：流式请求通常收尾即出现，非流式偶有延迟；找不到就返回
    None，由调用方退回三段计价估算。查询失败不抛（记账失败不能影响回答）。
    """
    rid = str(request_id or "").strip()
    if not rid:
        return None
    for attempt in range(max(1, int(attempts or 1))):
        try:
            page = fetch_ledger(token, page_size=page_size, account_id=account_id)
        except Exception:  # noqa: BLE001
            return None
        for entry in page.get("entries") or []:
            if entry.get("request_id") == rid:
                return entry
        if attempt + 1 < attempts:
            time.sleep(max(0.0, float(delay or 0)))
    return None
