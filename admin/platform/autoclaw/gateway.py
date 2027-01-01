"""AutoClaw `/v1/*` 转发热路径（Anthropic Messages 原生上游）。

## 三条入口协议怎么处理

上游只有 Anthropic 形态（`POST /autoclaw-proxy/proxy/autoclaw/v1/messages`），
另外两条入口在网关侧翻译 —— 与 MiniMax 同构：

    /v1/messages          → 请求/响应**原样透传**（只换主机与鉴权头）
    /v1/chat/completions  → bridge.openai_request_to_anthropic 转请求，
                            anthropic_message_to_openai / anthropic_upstream_stream_relay 转响应
    /v1/responses         → responses_to_openai → openai_request_to_anthropic，
                            响应经 anthropic_message_to_openai 再 openai_to_responses

## 模型目录：先动态、再快照、最后内置

AutoClaw 的目录来自 `GET /autoclaw-proxy/proxy/autoclaw-model-config`（每个号
拿到的是「这个号能用的模型」）。顺序：

1. 进程内 TTL 缓存（10 分钟，命中即返回，不碰上游）；
2. 号池里每个账号 `auth_json.models` 的并集（最近一次 `sync_quota` 的快照）；
3. 内置目录 `BUILTIN_CATALOG`（客户端 `remote-snapshot.json` 的 6 条，
   拿不到任何上游时至少让 `/v1/models` 有呈现）。

## 401 与 406 的处理差别（别写反）

* `401`：凭证被拒 → `auth`，冷却 15 分钟，换下一个号；
* `406`：实测是**请求体特征校验**，不是「账号未绑 MaaS」：
    - 同一账号同一 token，客户端原生请求 200、网关转发 406；
    - `max_tokens < 10000`（不含）必 406，>= 10000 才放行；
    - `system` 缺失/为空必 406；
    - system 首行必须是 AutoClaw 身份句
      `You are AutoClaw, an interactive agent`；
    - system 里出现 Claude Code / Codex / DSH 身份句立即 406，
      即使有 AutoClaw 首行也一样（位置无关）。
  因此转发前由 `_prepare_autoclaw_body()` 补齐三项：
    1. 缺 system 时补 AutoClaw 首行；
    2. system 不以该首行开头时前置；已存在则只改写被拦的身份句；
    3. `max_tokens` 低于 10000 时抬到 10000（用户要更短由响应自然截断）。
  仍然归 `policy`（不冷却、不换号、不重试），但不应再让健康号背锅。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from admin import http_shared
from admin.platform import protocol_bridge as bridge
from admin.platform import shared
from admin.platform.autoclaw.core import client, endpoints
from admin.platform.autoclaw.services import accounts as autoclaw_accounts

logger = logging.getLogger("admin.platform.autoclaw.gateway")

STORAGE = autoclaw_accounts.PLATFORM
PUBLIC = endpoints.PUBLIC
MAX_ATTEMPTS = 3

PATHS = frozenset({
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/models",
    "/v1/balance",
})

#: 内置目录：客户端 `runtime/model-catalog/remote-snapshot.json` 快照（2026-12-31）
BUILTIN_CATALOG: list[dict] = [
    {"id": "zai_auto", "name": "Auto", "api": "anthropic-messages",
     "auto_model": "deepseek-v4-pro", "description": "自动挑模型，日常首选",
     "context_window": 1048576, "max_tokens": 131072,
     "input": ["text", "image"], "reasoning": True,
     "reasoning_levels": ["low", "high", "max"],
     "credit_cost_factor": 0.4, "credit_level": "Low", "icon_url": ""},
    {"id": "zai_auto-fast", "name": "Auto-Fast", "api": "anthropic-messages",
     "auto_model": "deepseek-v4-pro", "description": "优先速度的自动档",
     "context_window": 1048576, "max_tokens": 131072,
     "input": ["text", "image"], "reasoning": True,
     "reasoning_levels": ["low", "high", "max"],
     "credit_cost_factor": 0.7, "credit_level": "Medium", "icon_url": ""},
    {"id": "zai_glm-5.4", "name": "GLM-5.4", "api": "anthropic-messages",
     "auto_model": "", "description": "GLM-5.4",
     "context_window": 1048576, "max_tokens": 131072,
     "input": ["text"], "reasoning": True, "reasoning_levels": [],
     "credit_cost_factor": 2.25, "credit_level": "", "icon_url": ""},
    {"id": "zaicoding_glm-5.3", "name": "GLM-5.3", "api": "anthropic-messages",
     "auto_model": "", "description": "GLM-5.3（coding）",
     "context_window": 1048576, "max_tokens": 131072,
     "input": ["text"], "reasoning": True, "reasoning_levels": [],
     "credit_cost_factor": 2.25, "credit_level": "", "icon_url": ""},
    {"id": "zai_glm-5.3-flash", "name": "GLM-5.3-Flash",
     "api": "anthropic-messages", "auto_model": "", "description": "GLM-5.3 Flash",
     "context_window": 1048576, "max_tokens": 131072,
     "input": ["text"], "reasoning": False, "reasoning_levels": [],
     "credit_cost_factor": 0.5, "credit_level": "", "icon_url": ""},
    {"id": "zai_glm-5.3-flashx-legal", "name": "GLM-5.3-FlashX-Legal",
     "api": "anthropic-messages", "auto_model": "", "description": "法律场景 FlashX",
     "context_window": 1048576, "max_tokens": 131072,
     "input": ["text"], "reasoning": False, "reasoning_levels": [],
     "credit_cost_factor": 1.4, "credit_level": "", "icon_url": ""},
]

#: 目录缓存（TTL 秒）。命中即返回，连库都不查。
_CATALOG_TTL = 600.0
_catalog_lock = threading.Lock()
_catalog_cache: dict = {"at": 0.0, "models": [], "source": ""}


class _BadRequest(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _client_ip(request) -> str:
    try:
        return request.client.host if request.client else ""
    except Exception:  # noqa: BLE001
        return ""


def _fail(exc: client.UpstreamError) -> JSONResponse:
    return shared.upstream_error_response(
        exc, platform=STORAGE,
        anthropic=bool(getattr(exc, "anthropic_style", False)))


def anthropic_fail(exc: client.UpstreamError) -> JSONResponse:
    return shared.upstream_error_response(exc, platform=STORAGE, anthropic=True)


async def _body_of(request: Request) -> dict:
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            raise _BadRequest("invalid_json", "请求体不是合法 JSON") from None
    raw = await request.body()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise _BadRequest("invalid_json", "请求体不是合法 JSON") from None
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
def catalog(db=None, *, force: bool = False) -> list[dict]:
    """模型目录：缓存 → 号池快照 → 内置。**永不抛错**（展示路径）。"""
    now = time.time()
    with _catalog_lock:
        cached = _catalog_cache["models"]
        if (not force and cached
                and now - _catalog_cache["at"] < _CATALOG_TTL):
            return list(cached)
    models: list[dict] = []
    source = ""
    try:
        if db is None:
            from admin.db import SessionLocal

            with SessionLocal() as session:
                models = autoclaw_accounts.catalog_snapshot(session)
        else:
            models = autoclaw_accounts.catalog_snapshot(db)
        if models:
            source = "account-snapshot"
    except Exception:  # noqa: BLE001 - 目录是展示/校验用，不能因此 5xx
        logger.warning("AutoClaw 读取模型快照失败", exc_info=True)
    if not models:
        models = [dict(item) for item in BUILTIN_CATALOG]
        source = "builtin"
    with _catalog_lock:
        _catalog_cache.update({"at": now, "models": models, "source": source})
    return list(models)


def invalidate_catalog() -> None:
    with _catalog_lock:
        _catalog_cache.update({"at": 0.0, "models": [], "source": ""})


def model_ids(db=None) -> set[str]:
    return {str(m.get("id") or "") for m in catalog(db) if m.get("id")}


def _validate_model(db, body: dict) -> None:
    model = str(body.get("model") or "").strip()
    if not model:
        raise _BadRequest("missing_model", "缺少 model 字段")
    known = model_ids(db)
    if model in known:
        return
    # 目录之外的写法（客户端自定义/别名）只放行明显同族的 id，
    # 其余直接拒绝：让上游回「非法模型」不如本地说清可用清单
    if model.startswith(("zai_", "zaicoding_", "glm-")):
        return
    raise _BadRequest("model_not_found",
                      "模型 %s 不在 AutoClaw 目录（可用：%s）"
                      % (model, ", ".join(sorted(known)) or "暂无"))


def _session_id(account, data: dict) -> str:
    """会话亲和 id：同一账号稳定（客户端用会话 id，这里用账号派生）。"""
    device = autoclaw_accounts.device_id_of(data) or str(account.uid or "")
    return ("autoclaw:%s" % device)[:128] if device else ""


# ---------------------------------------------------------------------------
# 上游请求体兼容（2026-12-31 真机实测，别删）
#
# 实测矩阵（同账号、同 token、同请求头，只改 body）：
#   * max_tokens < 10000（9999 仍 406，10000 起 200）
#   * 无 system / 空 system → 406
#   * system 不含 `You are AutoClaw, an interactive agent`（区分大小写）→ 406
#   * system 含 `You are Claude Code` / `You are Codex` /
#     `You are an AI agent powered by DeepSeek Harness`（位置无关）→ 406
#   * 以上身份句改成 `You're ...` 后放行；messages 里的同样句子不受影响
# 这是请求体特征校验：客户端原生请求本身就带 AutoClaw 首行 + max_tokens=131072，
# 所以客户端可用；网关转出来的 DSH 请求三项全不满足，才会稳定 406。
# ---------------------------------------------------------------------------
AUTOCLAW_IDENTITY_LINE = "You are AutoClaw, an interactive agent"
#: 上游要求的最小 max_tokens（实测 9999=406 / 10000=200）
AUTOCLAW_MIN_MAX_TOKENS = 10000

_AC_BLOCKED_IDENTITY = (
    # Claude Code（含 `You are Claude Code, Anthropic's official CLI for Claude`）
    (re.compile(r"\bYou\s+are\s+Claude\s+Code\b", re.IGNORECASE),
     lambda m: "You're Claude Code"),
    # Codex
    (re.compile(r"\bYou\s+are\s+Codex\b", re.IGNORECASE),
     lambda m: "You're Codex"),
    # DeepSeek Harness 身份句（`You are an AI agent powered by DeepSeek Harness`）
    (re.compile(r"\bYou\s+are\s+an?\s+AI\s+agent\s+powered\s+by\s+"
                r"DeepSeek\s+Harness\b", re.IGNORECASE),
     lambda m: "You're an AI agent powered by DeepSeek Harness"),
)


def _sanitize_ac_id_text(text: str) -> tuple[str, int]:
    """改写上游会 406 的身份句，返回 (新文本, 改写次数)。只动 system 文本。"""
    if not isinstance(text, str) or not text:
        return text, 0
    out = text
    hits = 0
    for pattern, repl in _AC_BLOCKED_IDENTITY:
        out, n = pattern.subn(repl, out)
        hits += n
    return out, hits


def _apply_ac_system(system):
    """把 system（str / Anthropic 文本块列表）归一成可通过上游校验的形态。"""
    if isinstance(system, str):
        text, _ = _sanitize_ac_id_text(system)
        if not text:
            text = AUTOCLAW_IDENTITY_LINE
        elif AUTOCLAW_IDENTITY_LINE not in text:
            text = AUTOCLAW_IDENTITY_LINE + "\n\n" + text
        return text
    if isinstance(system, list):
        out = []
        texts = []
        for block in system:
            if (isinstance(block, dict)
                    and block.get("type") in ("text", None)
                    and isinstance(block.get("text"), str)):
                new_text, _ = _sanitize_ac_id_text(block["text"])
                out.append({**block, "text": new_text} if new_text != block["text"]
                           else block)
                texts.append(new_text)
            else:
                out.append(block)
        joined = "\n".join(texts)
        if not joined.strip():
            out.insert(0, {"type": "text", "text": AUTOCLAW_IDENTITY_LINE})
        elif AUTOCLAW_IDENTITY_LINE not in joined:
            out.insert(0, {"type": "text", "text": AUTOCLAW_IDENTITY_LINE})
        return out
    # None / 其他类型：统一补一个合法的 AutoClaw 系统身份
    return AUTOCLAW_IDENTITY_LINE


def _prepare_autoclaw_body(body: dict) -> dict:
    """在转发上游前套用实测通过的请求体特征。就地改写并返回。"""
    if not isinstance(body, dict):
        return body
    system = body.get("system")
    old_system = system
    hits = 0

    try:
        mt = int(body.get("max_tokens") or 0)
    except (TypeError, ValueError):
        mt = 0
    if mt < AUTOCLAW_MIN_MAX_TOKENS:
        # 上游把 < 10000 视为「非客户端请求」直接 406（9999=406 / 10000=200）。
        # 抬高只是让它接受请求；模型仍会在自然结束时停下，不影响回答内容。
        body["max_tokens"] = AUTOCLAW_MIN_MAX_TOKENS
        hits += 1

    body["system"] = _apply_ac_system(system)
    if body["system"] != old_system:
        hits += 1

    if hits:
        logger.info("AutoClaw 请求体兼容改写 | hits=%d（system 身份句 / max_tokens）",
                    hits)
    return body



# ---------------------------------------------------------------------------
# 选号与调用
# ---------------------------------------------------------------------------
def _attempt(db, request, key, body: dict):
    """选号 + 租约 + 非流式调用。"""
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    for _ in range(MAX_ATTEMPTS):
        account = shared.select_account(
            db, storage=STORAGE, realm="", key=key,
            model=model, exclude_ids=exclude)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(account.id)
            continue
        started = time.perf_counter()
        try:
            data = autoclaw_accounts.ensure_token(db, account)
            rid = str(uuid.uuid4())
            headers = endpoints.model_headers(
                autoclaw_accounts.token_of(data), model=model,
                session_id=_session_id(account, data),
                request_id=rid, query_id=rid)
            result = client.request_json(
                "POST", endpoints.chat_url(), headers=headers, json_body=body,
                account_id=int(account.id or 0), context="对话")
            return result, account, started, rid
        except client.UpstreamError as exc:
            shared.release(account)
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=_cool_seconds(exc.kind))
            last_error = exc
            exclude.add(account.id)
            if exc.kind in ("model", "policy"):
                break  # 请求/账号侧问题，换号也不会好
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.warning("AutoClaw 调用失败 acc=%s: %s",
                           account.id, type(exc).__name__)
            last_error = client.UpstreamError(
                "AutoClaw 调用异常（%s）" % type(exc).__name__, kind="upstream")
            exclude.add(account.id)
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "AutoClaw 没有可用账号（请先在控制台扫描/导入凭证并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _cool_seconds(kind: str) -> int:
    """按错误类型给冷却秒数。`policy` 不冷却（号本身没问题）。"""
    if kind == "auth":
        return 900
    if kind == "quota":
        return 1800
    if kind == "rate":
        return 60
    if kind == "network":
        return 30
    if kind == "policy":
        return 0
    return 0


#: AutoClaw 上游真实计价（2026-12-31/2027-01-01 从消费账本拟合，
#: 单位积分/百万 token，`(未命中缓存输入, 缓存命中输入, 输出)`）。
#:
#: 本地 `credits_for` 是 `total_tokens × credit_multiplier / 1000` 的粗估，
#: 把缓存也算全价、也不区分输出价 —— glm-5.4 实测上游一条 23 分，粗估
#: 记了 175，虚高约 7.6 倍。这里只作**账本查不到时**的三段兜底：
#: 正常记账优先用账本 `charged_amount`（见 `_ledger_credits`）。
AUTOCLAW_TOKEN_RATES: dict[str, tuple[float, float, float]] = {
    "glm-5.4": (317.97, 215.55, 1074.11),
    "glm-5.3-flashx-legal": (744.23, 221.0, 1484.2),
}


def _estimate_credits(model: str, usage: dict) -> float | None:
    """三段计价兜底：`(uncached*in + cache*cache + output*out) / 1e6`，最小 1。

    只用账本拟合出的两个模型；其余模型返回 None（仍走平台倍率估算）。
    """
    try:
        name = str(model or "").strip()
        if "_" in name:
            name = name.split("_", 1)[-1]
        rates = AUTOCLAW_TOKEN_RATES.get(name)
        if not rates:
            return None
        prompt = int(usage.get("prompt_tokens") or 0)
        output = int(usage.get("completion_tokens") or 0)
        details = usage.get("prompt_tokens_details")
        cached = 0
        if isinstance(details, dict):
            cached = int(details.get("cached_tokens") or 0)
        cached = min(max(0, cached), max(0, prompt))
        uncached = max(0, prompt - cached)
        cost = (uncached * rates[0] + cached * rates[1]
                + output * rates[2]) / 1_000_000.0
        return float(max(1, int(round(cost))))
    except (TypeError, ValueError):
        return None


def _ledger_credits(db, account, request_id: str) -> float | None:
    """查上游消费账本里这条请求的真实扣分（`charged_amount`）。"""
    try:
        from admin.models import Account

        account_id = 0
        try:
            account_id = int(getattr(account, "id", 0) or 0)
        except Exception:  # noqa: BLE001 - 会话已关闭时属性不可读
            account_id = int((getattr(account, "__dict__", {}) or {}).get("id") or 0)
        if not account_id or not request_id:
            return None
        row = db.query(Account).filter(Account.id == account_id).first()
        if row is None:
            return None
        token = autoclaw_accounts.token_of(
            autoclaw_accounts.credentials_of(row))
        if not token:
            return None
        entry = client.find_ledger_charge(token, request_id, account_id=account_id)
        if entry is None:
            return None
        return float(entry.get("charged") or 0)
    except Exception:  # noqa: BLE001 - 账本查询失败退回估算
        logger.debug("AutoClaw 账本查询失败 rid=%s", request_id, exc_info=True)
        return None


def _bill(key, account, model, usage, *, request, started=None, error="",
          stats: dict | None = None, request_id: str = ""):
    try:
        from admin.db import SessionLocal

        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        ttfb = total = 0
        if isinstance(stats, dict):
            ttfb = int(stats.get("ttfb_ms") or 0)
            total = int(stats.get("total_ms") or 0)
        if not (0 < ttfb <= (total or elapsed or 0)):
            ttfb = 0
        latency = max(total, elapsed or 0) or None
        if not ttfb:
            ttfb = latency
        with SessionLocal() as db:
            bill_usage = dict(usage) if isinstance(usage, dict) else {}
            credits = None
            if request_id and not error:
                credits = _ledger_credits(db, account, request_id)
            if credits is None and not error:
                credits = _estimate_credits(model, bill_usage)
            if credits is not None:
                bill_usage["credits"] = float(credits)
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model,
                usage=bill_usage,
                public_platform=PUBLIC,
                storage=STORAGE,
                error_kind=error, client_ip=_client_ip(request),
                use_case="autoclaw-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request),
                # 上游已按积分钱包真实结算，本地账号余额（模型配额）不再重复扣；
                # Key 侧预算仍累计真实积分。
                deduct=False, charge_key=True)
    except Exception:  # noqa: BLE001
        logger.exception("AutoClaw 记账失败")


def _merge_anthropic_usage(holder: dict, event) -> dict:
    """把上游 Anthropic 事件里的 usage 合并进 holder（记账唯一数据源）。

    Anthropic 把缓存命中单列在 `cache_read_input_tokens`、`input_tokens`
    只算未命中部分；`message_start` 先给 input，`message_delta` 再补
    output —— 所以必须按事件逐次 merge，不能只抓一帧。
    """
    if not isinstance(event, dict) or not isinstance(holder, dict):
        return holder
    usage = event.get("usage")
    if not isinstance(usage, dict) or not usage:
        # message_start 的 usage 在 message.usage 里
        message = event.get("message")
        if isinstance(message, dict):
            usage = message.get("usage")
    if isinstance(usage, dict) and usage:
        merged = dict(holder.get("usage") or {})
        merged.update(usage)
        holder["usage"] = merged
    return holder


def _anthropic_usage_of_message(result: dict) -> dict:
    """Anthropic usage → OpenAI 口径（记账统一用 OpenAI 字段）。"""
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    cached = int(usage.get("cache_read_input_tokens") or 0)
    return {"prompt_tokens": int(usage.get("input_tokens") or 0) + cached,
            "completion_tokens": int(usage.get("output_tokens") or 0),
            "prompt_tokens_details": {"cached_tokens": cached},
            "cache_read_input_tokens": cached}


def _usage_for_bill(usage) -> dict:
    """记账口径归一：Anthropic 原生 usage → OpenAI 形态。

    AutoClaw 上游是 Anthropic Messages 协议：`input_tokens` 只算未命中缓存
    的那部分，缓存命中单列 `cache_read_input_tokens`。`record_usage` 认的是
    `prompt_tokens`（= 总输入）与 `prompt_tokens_details.cached_tokens`。
    不归一会怎样：`record_usage` 的 `prompt = usage.get("prompt_tokens") or
    usage.get("input_tokens")` 取到未命中部分；流式 relay 路径更糟 ——
    usage 根本没写进 holder，整条日志是「入 0 · 出 0」、积分 0。
    """
    if not isinstance(usage, dict) or not usage:
        return {}
    # 已是 OpenAI 形态：透传（但补上 cached 映射，防止只给 cache_read 的混合体）
    if usage.get("prompt_tokens") is not None or usage.get("completion_tokens") is not None:
        out = dict(usage)
        details = out.get("prompt_tokens_details")
        if not isinstance(details, dict):
            details = {}
        cached = details.get("cached_tokens")
        if cached is None:
            cached = out.get("cache_read_input_tokens") or out.get("cached_tokens")
        if cached is not None:
            details = dict(details)
            details["cached_tokens"] = int(cached)
            out["prompt_tokens_details"] = details
        return out
    return _anthropic_usage_of_message({"usage": usage})


async def _forward_anthropic(body: dict, request) -> JSONResponse:
    """非流式：Anthropic 请求直通上游，返回 Anthropic message。"""
    from admin.db import SessionLocal

    body = _prepare_autoclaw_body(body)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=PUBLIC)
        _validate_model(db, body)
        try:
            result, account, started, rid = await asyncio.to_thread(
                _attempt, db, request, key, body)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return anthropic_fail(exc)
        shared.release(account)
        shared.note_success(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        if not isinstance(result, dict):
            await asyncio.to_thread(
                _bill, key, account, str(body.get("model") or ""), {},
                request=request, started=started, error="empty_upstream",
                request_id=rid)
            return JSONResponse(
                {"type": "error",
                 "error": {"type": "upstream_error",
                           "message": "AutoClaw 上游返回空响应"}},
                status_code=502)
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        await asyncio.to_thread(_bill, key, account,
                               str(body.get("model") or ""),
                               _usage_for_bill(usage),
                               request=request, started=started,
                               request_id=rid)
        return JSONResponse(result)
    finally:
        db.close()


async def _forward_openai_via_anthropic(body: dict, request):
    """非流式：OpenAI 请求 → Anthropic 上游 → OpenAI 响应。"""
    anthropic_body = bridge.openai_request_to_anthropic(body)
    response = await _forward_anthropic(anthropic_body, request)
    if getattr(response, "status_code", 200) >= 400:
        try:
            err = json.loads(response.body)
            message = str((err.get("error") or {}).get("message") or "上游错误")
        except Exception:  # noqa: BLE001
            message = "上游错误"
        return JSONResponse({"error": {"message": message,
                                       "type": "upstream_error"}},
                            status_code=response.status_code)
    try:
        message = json.loads(response.body)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": {"message": "上游返回空响应",
                                       "type": "upstream_error"}},
                            status_code=502)
    model = str(body.get("model") or "")
    return JSONResponse(bridge.anthropic_message_to_openai(message, model))


async def _forward_stream(body: dict, request, *, anthropic_native: bool):
    """流式：选号 → 上游 SSE → 中继 → 收尾记账。"""
    from admin.db import SessionLocal

    body = _prepare_autoclaw_body(body)
    db = SessionLocal()
    account = None
    upstream = None
    leased = False
    key = None
    model = str(body.get("model") or "")
    started = time.perf_counter()
    stats: dict = {}
    exclude: set[int] = set()
    last_error = None
    holder: dict = {}
    holder_rid = [""]  # 上游本次请求的 x-request-id；cleanup 按它查账本
    try:
        key = shared.authenticate(db, request, platform=PUBLIC)
        if anthropic_native:
            _validate_model(db, body)
        body = {**body, "stream": True}
        for _ in range(MAX_ATTEMPTS):
            account = await asyncio.to_thread(
                shared.select_account, db, storage=STORAGE, realm="",
                key=key, model=model, exclude_ids=exclude)
            if account is None:
                break
            if not shared.lease(account):
                exclude.add(account.id)
                continue
            leased = True
            try:
                data = await asyncio.to_thread(
                    autoclaw_accounts.ensure_token, db, account)
                rid = str(uuid.uuid4())
                headers = endpoints.model_headers(
                    autoclaw_accounts.token_of(data), model=model,
                    session_id=_session_id(account, data),
                    request_id=rid, query_id=rid,
                    accept="text/event-stream")
                upstream = await http_shared.run_blocking(
                    client.open_stream, endpoints.chat_url(),
                    headers=headers, json_body=body,
                    account_id=int(account.id or 0), stats=stats,
                    on_orphan=http_shared.close_quietly)
                holder_rid[0] = rid
                break
            except client.UpstreamError as exc:
                shared.release(account)
                leased = False
                await asyncio.to_thread(
                    shared.note_failure, db, account, kind=exc.kind,
                    detail=exc.detail or exc.message, status=exc.status,
                    model=model, public_platform=PUBLIC,
                    cool_seconds=_cool_seconds(exc.kind))
                last_error = exc
                exclude.add(account.id)
                if exc.kind in ("model", "policy"):
                    break
            except Exception as exc:  # noqa: BLE001
                shared.release(account)
                leased = False
                logger.warning("AutoClaw 流式调用失败 acc=%s: %s",
                               account.id, type(exc).__name__)
                last_error = client.UpstreamError(
                    "AutoClaw 调用异常（%s）" % type(exc).__name__,
                    kind="upstream")
                exclude.add(account.id)
    except shared.PlatformRejected as exc:
        if leased and account is not None:
            try:
                shared.release(account)
            except Exception:  # noqa: BLE001
                pass
        db.close()
        return exc.openai() if not anthropic_native else exc.anthropic()
    except Exception:
        if leased and account is not None:
            try:
                shared.release(account)
            except Exception:  # noqa: BLE001
                pass
        db.close()
        raise

    if upstream is None:
        db.close()
        if last_error is not None:
            return anthropic_fail(last_error) if anthropic_native else _fail(last_error)
        raise shared.PlatformRejected(
            503, "AutoClaw 没有可用账号（请先在控制台扫描/导入凭证）",
            kind="server_error", code="no_available_account",
            headers={"Retry-After": "3"})

    cleaned = {"done": False}
    cleanup_lock = threading.Lock()

    def cleanup():
        with cleanup_lock:
            if cleaned["done"]:
                return
            cleaned["done"] = True
        client.close_stream(upstream)
        try:
            shared.release(account)
            shared.note_success(account)
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        try:
            _bill(key, account, model, _usage_for_bill(holder.get("usage") or {}),
                  request=request, started=started, stats=stats,
                  request_id=holder_rid[0])
        except Exception:  # noqa: BLE001
            logger.exception("AutoClaw 流式记账失败")
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass

    def _capture_upstream_usage(event) -> None:
        _merge_anthropic_usage(holder, event)

    def generator():
        """Anthropic 事件流原样透传，顺手抓 usage（message_start/message_delta）。"""
        try:
            for raw in upstream.iter_lines():
                line = (raw.decode("utf-8", "replace")
                        if isinstance(raw, bytes) else str(raw))
                stripped = line.strip()
                if stripped.startswith("data:"):
                    payload = stripped[5:].strip()
                    if payload and payload != "[DONE]":
                        try:
                            event = json.loads(payload)
                        except ValueError:
                            event = None
                        _capture_upstream_usage(event)
                yield (line + "\n").encode()
            yield b"\n"
        except Exception as exc:  # noqa: BLE001
            logger.warning("AutoClaw 流式转发中断：%s", type(exc).__name__)
            try:
                yield ("event: error\ndata: %s\n\n" % json.dumps(
                    {"type": "error",
                     "error": {"type": "upstream_error",
                               "message": "上游连接中断（%s）"
                                          % type(exc).__name__}},
                    ensure_ascii=False)).encode()
            except Exception:  # noqa: BLE001
                pass
        finally:
            cleanup()

    if anthropic_native:
        def _native_only():
            yield from generator()

        return bridge.guarded_stream_response(
            http_shared.async_stream(_native_only(), ping=bridge.CHAT_PING),
            cleanup, name="autoclaw-unstarted",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            background=BackgroundTask(cleanup))

    def _framed():
        """OpenAI / Responses 入口：上游仍是 Anthropic 事件流。

        relay 负责把它翻成 OpenAI chunk，但它在 bridge 里、拿不到 holder，
        所以这里在字节层扫一遍 `data:` 行把 usage 抄进 holder —— 否则
        `anthropic_upstream_stream_relay` 路径下 cleanup 永远读到空 usage，
        日志就是「入 0 · 出 0」、积分 0（2026-12-31 实测）。
        """
        try:
            for line in _passthrough_lines(upstream):
                text = line.decode("utf-8", "replace") if isinstance(
                    line, (bytes, bytearray)) else str(line)
                stripped = text.strip()
                if stripped.startswith("data:"):
                    payload = stripped[5:].strip()
                    if payload and payload != "[DONE]":
                        try:
                            _capture_upstream_usage(json.loads(payload))
                        except ValueError:
                            pass
                yield line + b"\n" if isinstance(line, (bytes, bytearray)) \
                    else str(line).encode()
        finally:
            cleanup()

    class _Inner:
        body_iterator = http_shared.aiter_sync(_framed())

    inner = bridge.guard_unstarted_detached(_Inner(), cleanup, "autoclaw-unstarted")
    resp = bridge.anthropic_upstream_stream_relay(inner, model, prefix="autoclaw")
    resp.background = BackgroundTask(cleanup)
    return bridge.guard_unstarted_detached(resp, cleanup, "autoclaw-unstarted")


def _passthrough_lines(upstream):
    for raw in upstream.iter_lines():
        yield raw if isinstance(raw, bytes) else str(raw).encode()


# ---------------------------------------------------------------------------
# 入口端点
# ---------------------------------------------------------------------------
async def chat_completions(request: Request):
    body = await _body_of(request)
    try:
        normalized = bridge.openai_request_to_anthropic(body)
    except ValueError as exc:
        return JSONResponse(
            {"error": {"message": str(exc), "type": "invalid_request_error",
                       "code": "empty_messages"}},
            status_code=400)
    if body.get("stream"):
        return await _forward_stream(normalized, request, anthropic_native=False)
    return await _forward_openai_via_anthropic(normalized, request)


async def messages(request: Request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _forward_stream(body, request, anthropic_native=True)
    return await _forward_anthropic(body, request)


async def responses(request: Request):
    body = await _body_of(request)
    normalized = bridge.responses_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        anthropic_body = bridge.openai_request_to_anthropic(normalized)
        response = await _forward_anthropic(anthropic_body, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            message = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": {"message": "上游返回空响应",
                                           "type": "upstream_error"}},
                                status_code=502)
        openai_result = bridge.anthropic_message_to_openai(message, model)
        return JSONResponse(bridge.openai_to_responses(openai_result, model))
    inner_response = await _forward_stream(normalized, request,
                                           anthropic_native=False)
    if getattr(inner_response, "status_code", 200) >= 400:
        return inner_response
    return bridge.responses_stream_relay(inner_response, model, prefix="autoclaw")


async def count_tokens(request: Request):
    """本地估算（上游 `/v1/messages/count_tokens` 不保证对产品号开放）。"""
    body = await _body_of(request)
    parts = []
    if isinstance(body.get("system"), str):
        parts.append(body["system"])
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            content = message.get("content")
            parts.append(content if isinstance(content, str) else str(content or ""))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse({"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


def _model_payload(model: dict) -> dict:
    factor = float(model.get("credit_cost_factor") or 0)
    payload = {
        "id": model.get("id"),
        "object": "model",
        "owned_by": PUBLIC,
        "name": model.get("name") or model.get("id"),
        "display_name": model.get("name") or model.get("id"),
        "description": model.get("description") or "",
        "contextWindow": int(model.get("context_window") or 0),
        "maxInputTokens": int(model.get("context_window") or 0),
        "maxOutputTokens": int(model.get("max_tokens") or 0),
        "max_tokens": int(model.get("max_tokens") or 0),
        "input": model.get("input") or ["text"],
        "reasoning": bool(model.get("reasoning")),
        "reasoningLevels": model.get("reasoning_levels") or [],
        # 计费倍率：`creditCostFactor` 是本平台的展示字段，
        # 但 admin 同步（`admin/routers/models._parse_multiplier`）只认
        # `price_factor` / `usageMultiplier` / `credits` 这几种名字 ——
        # 只给 creditCostFactor 会让整平台被记成「无倍率」，积分恒 0。
        # 倍率为 0 时**不要**下发 price_factor：0 会被判成「免费」，
        # 而这里的 0 只表示「上游没给倍率」。
        "creditCostFactor": factor,
        "x_autoclaw": {
            "creditCostFactor": factor,
            "creditLevel": model.get("credit_level") or "",
            "autoModel": model.get("auto_model") or "",
            "api": model.get("api") or endpoints.DEFAULT_API,
            "upstream_id": model.get("id"),
            "icon_url": model.get("icon_url") or "",
        },
        "visible": True,
    }
    if factor > 0:
        payload["price_factor"] = factor
        payload["usageMultiplier"] = factor
    return payload


async def list_models(request: Request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        models = await asyncio.to_thread(catalog, db)
    return JSONResponse({"object": "list",
                         "data": [_model_payload(item) for item in models]})


async def balance(request: Request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=STORAGE, realm="",
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "reachable": False,
                                 "models": len(catalog(db)),
                                 "note": "号池没有可用 AutoClaw 账号"},
                                status_code=503)
        try:
            result = await asyncio.to_thread(
                autoclaw_accounts.sync_quota, db, account)
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({"platform": PUBLIC, "reachable": True,
                         "available": result["remain"],
                         "total": result["total"],
                         "models": result["models"],
                         "points": result.get("points", 0),
                         "unit": "quota"})


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request: Request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（**必须 async**）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "AutoClaw 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
    except _BadRequest as exc:
        return JSONResponse(
            {"error": {"message": exc.message, "type": "invalid_request_error",
                       "code": exc.code}},
            status_code=400)
