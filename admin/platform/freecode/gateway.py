"""FreeCode `/v1/*` 转发（供 dispatch.py 调用）。

## 协议栈：上游只有一套 = Anthropic Messages

    /v1/messages            → 原样透传（body 只补 model 归一与 max_tokens）
    /v1/chat/completions    → bridge 翻译成 Anthropic，回来再翻成 OpenAI
    /v1/responses           → 翻译成 Anthropic，回来拼 Responses 结构
    /v1/messages/count_tokens → 本地估算（上游没有）
    /v1/models              → 本地目录（上游模型目录要登录态，不值得每次拉）
    /v1/balance             → 槽位状态

## 鉴权 / 选号 / 记账

统一走 `admin.platform.shared`：`authenticate()`、`select_account()`、
`lease/release`、`note_success/note_failure`、`record_usage()`。
**不要自己写一份** —— 否则用量日志里看不到这个平台。

## 流式为什么直接交 async 生成器给 StreamingResponse

`http_shared.async_stream()` 桥的是**同步**迭代器（丢进工作线程）。我们上游是
`httpx.AsyncClient` 的异步流，再绕回线程只会多一层拷贝，所以这里直接返回
异步生成器；Starlette 原生支持 async `body_iterator`。代价是没有自动心跳
（`ping`），但 Anthropic 协议在生成前就会发 `message_start`，TTFT 不会空转。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import shared
from admin.platform.freecode.core import bridge, client, endpoints
from admin.platform.freecode.core import signals
from admin.platform.freecode.services import accounts as fa

logger = logging.getLogger("admin.platform.freecode.gateway")

PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

PUBLIC = endpoints.PLATFORM
MAX_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# 请求解析
# ---------------------------------------------------------------------------
async def _body_of(request) -> dict:
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _public(request) -> str:
    return shared.public_platform_of(request, PUBLIC)


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or ""


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _echo_model(request, body: dict) -> str:
    return str(request.scope.get("_wb_requested_model")
               or body.get("model") or "")


def _fail(exc: client.UpstreamError) -> JSONResponse:
    logger.warning("FreeCode 上游失败 kind=%s status=%s msg=%s detail=%s",
                   exc.kind, exc.status, str(exc.message)[:200],
                   str(exc.detail)[:600])
    return shared.upstream_error_response(exc, platform=PUBLIC)


# ---------------------------------------------------------------------------
# 选号 + 单次调用
# ---------------------------------------------------------------------------
#: FreeCode 账号的默认并发上限（**不跟随全局 `ADMIN_POOL_MAX_IN_FLIGHT`**）。
#:
#: 全局值（线上 3）是给「一个号能同时打几条上游」的保守估计。FreeCode
#: 的上游有自己的 run 槽位，实测 `limit` 是 4（也会变，见过 2 和 4），
#: 并且满了会自己回 429 `All runs are busy` —— 本地再套一个更小的闸门
#: 只会把「排队」变成「503 没有可用账号」。
#:
#: 取 8 作为本地安全上限（高于见过的所有上游槽位，纯防雪崩）：
#: 真正的并发由上游槽位决定，本地只兜「账号被无限并发打穿」的极端情况。
DEFAULT_MAX_IN_FLIGHT = 8


def _limit_for_account(account) -> int:
    """FreeCode 账号的并发上限。

    优先级：账号自己配的 `max_in_flight`（控制台可改）> `DEFAULT_MAX_IN_FLIGHT`。
    **刻意不读 `POOL.max_in_flight`** —— 那是全域值，对 FreeCode 偏紧。
    """
    own = getattr(account, "max_in_flight", None)
    try:
        value = int(own) if own is not None else 0
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else DEFAULT_MAX_IN_FLIGHT


def _lease(account) -> bool:
    """按 FreeCode 自己的上限占并发位（绕过全局闸门）。"""
    try:
        from admin.routing.pool import POOL

        return POOL.inflight.acquire(POOL.key_for(account),
                                     _limit_for_account(account))
    except Exception:  # noqa: BLE001 - 拿不到闸门就放行，由上游限流兜底
        logger.debug("FreeCode 并发闸门不可用，本次放行", exc_info=True)
        return True


def _pick(db, request, key, model: str, realm: str, exclude: set[int]):
    """选号 —— **不让全局并发闸门把号过滤掉**。

    ## 为什么要 `ignore_capacity=True`

    `ADMIN_POOL_MAX_IN_FLIGHT` 是全域保守值（线上是 3），本来是给
    「一个号同时能打几条上游」用的。但 FreeCode 的上游有自己的 run 槽位
    （`account-slots/status` 的 `limit`，实测 4~10），并且**它会自己回
    429 `All runs are busy`** 告诉我们满了。

    用全局 3 卡 FreeCode 会出两个问题：
      1. 本地先拦掉第 4~N 路，报 503「没有可用账号」；上游明明还有空位。
         调用方看到的是「服务不可用」，不是「排队」。
      2. 上游真实槽位（4）比本地闸门（3）宽，等于白白浪费 1/4 的并发。

    `ignore_capacity=True` 让 `select_account` 照常返回最闲的号（哪怕在途
    已满），由本文件的 `_wait_for_lease` 排队、由上游 429 兜底。
    `admin/platform/shared.select_account` 的文档里写得很清楚：
    「对 CodeArts 这种只有 1 个号、并发靠排队的平台，置 True 就先返回
    最闲的那个，由调用方的 lease() 失败分支去排队」—— FreeCode 同理。

    ## 为什么还要 `expire_all()`

    并发下最怕读到 identity map 里的陈旧对象：别的线程刚写了
    cool_until / status，这里若命中旧副本就会把坏号当成好号。
    `expire_all()` 让下一次查询强制从库里取最新值。
    """
    try:
        db.expire_all()
    except Exception:  # noqa: BLE001 - 会话已关闭等情况下忽略
        pass
    return shared.select_account(
        db, storage=PUBLIC, realm=realm, key=key, model=model,
        exclude_ids=exclude, ignore_capacity=True)


def _busy_account(db, request, key, model: str, realm: str, exclude: set[int]):
    """找一个「存在但并发位满」的账号（用于排队等待，而不是直接判无号）。

    `shared.select_account` 会按 `POOL.available()` 把在途已满的号滤掉，
    于是单号池 + 并发 > 闸门时，它直接返回 `None` —— 调用方看到的是
    「没有可用账号」(503)，真正原因只是「这个号刚好满着」。

    这里绕过在途过滤，只判断「这个号在不在、活不活」。找到就返回它，
    让调用方去 `_wait_for_lease()` 排队；等不到再如实报无号。
    """
    try:
        rows = shared.accounts_for_model(
            db, storage=PUBLIC, realm=realm, key=key, model=model) \
            if hasattr(shared, "accounts_for_model") else None
    except Exception:  # noqa: BLE001 - 拿不到候选就走原逻辑
        rows = None
    if not rows:
        # 退化路径：直接问号池里的活跃号（不看模型/Key 过滤）。
        # 单号池场景下这一步就够用；多号池仍由 select_account 正常分流。
        try:
            from admin.models import Account

            rows = (db.query(Account)
                      .filter(Account.platform == PUBLIC,
                              Account.status == "active")
                      .all())
        except Exception:  # noqa: BLE001
            return None
    for row in rows or ():
        if int(getattr(row, "id", 0) or 0) in exclude:
            continue
        return row
    return None


def _cool_seconds(kind: str) -> int:
    """冷却口径按「这个号还能不能自愈」分档。

    `device` 是上游按设备/账号判的（不是这条请求的问题）—— 冷却长一点，
    否则换着号连续试只会把设备信誉继续打薄。

    ## 与客户端的差别

    客户端 `fundedCatalogDenied` 把 4xx（除 408/425/429）一律当「目录被拒」
    并且**不重试**；429 它会按 `retry_after_seconds` 等。网关这里对齐：
    429 有上游给的秒数就用它，没有才按 60 秒。

    ## `too_large` / `model_unavailable` 为什么冷却 0

    这两个都是**请求侧**的问题（上下文超长 / 该模型走不通这条线路），
    跟账号健康状况无关。给账号记一次冷却会把好号一起拖下水，
    还会让号池误以为"这批号都不行"。它们只该原样报给调用方。

    ## `slot_busy` 为什么只冷却 5 秒

    上游 `All runs are busy` 是**账号级 run 槽位占满**
    （`account-slots/status` 的 `active >= limit`），不是号坏了、也不是
    请求太多。槽位通常几秒内就随回复结束释放，所以：
      * 冷却给个位数秒，让号池在下一拍重新可用；
      * 换号在这里没意义（槽位是账号自己的），所以不 exclude；
      * 走 `_SLOT_BUSY_RETRY` 的秒级重试，而不是直接失败。
    """
    if kind in ("auth", "device"):
        return 900
    if kind == "quota":
        return 300
    if kind == "rate_limit":
        return 60
    if kind == "slot_busy":
        return 5
    # `conversation`：上游回 `desktop_client_required`，真实原因是请求没带
    # `x-freecode-conversation`（实测矩阵见 `client.CONVERSATION_HEADER`）。
    # 这跟账号健康状况无关 —— 换号、冷却、续签都不会让它变好。给 0 冷却，
    # 由 `_attempt` 补上 conversation 后立刻重放一次。
    return 0


#: `slot_busy` 时网关内的短重试：`(次数, 首次等待秒数)`。
#: 上游槽位释放通常是「一次回复结束」的量级，几百毫秒到几秒。
#: 超过这个次数还没空位才把 429 透给调用方。
_SLOT_BUSY_RETRY = (3, 1.5)

#: 账号租赁位被占满时的等待：`(轮次, 单轮等待秒数)`。
#:
#: `shared.lease()` 是**网关自己的并发闸门**（`POOL.inflight`），与上游
#: 槽位是两件事：前者是「同时打这个号几条」，后者是「上游允许多少 run」。
#: 闸门被占满时正确反应是**排队等一下**，不是把这个号判死 ——
#: 单号池里判死就等于整条链路 503。
_LEASE_WAIT = (6, 0.5)

#: 上游 **RPM 限流**（`model_rate_limited`）的记忆窗口。
#:
#: ## 这是 429 的主要来源（实测）
#:
#: 上游对免费档有每分钟请求数限制，打满时回：
#:
#:     {"code": "model_rate_limited",
#:      "message": "You are sending requests faster than Free Code allows.
#:                  Try again in 47 seconds.",
#:      "retry_after_seconds": 47}
#:
#: 注意它和「槽位满」(`All runs are busy`) 是**两件不同的事**：
#:   * 槽位满：几秒内释放，短退避重试有效；
#:   * RPM 限流：要等几十秒，重试只会继续失败，还会把窗口越打越死。
#:
#: 所以本地要**记住限流窗口**：一旦收到 429 + `retry_after_seconds`，
#: 在这个时间点之前直接拒绝（快速失败，不浪费一次上游往返），
#: 过了窗口再放行。这样调用方拿到的是准确的「等 N 秒」，
#: 而不是每个请求都真打一次上游、把配额继续推高。
_RATE_WINDOW: dict = {"until": 0.0, "retry_after": 0, "at": 0.0}
_RATE_LOCK = threading.Lock()


def _rate_window_left() -> float:
    """上游限流窗口还剩多少秒（0 = 已过）。"""
    with _RATE_LOCK:
        left = float(_RATE_WINDOW.get("until") or 0.0) - time.time()
        if left <= 0:
            _RATE_WINDOW["until"] = 0.0
            _RATE_WINDOW["retry_after"] = 0
            return 0.0
        return left


def _remember_rate_limit(retry_after: int) -> None:
    """记下上游给的限流窗口（取最大值，避免被更短的覆盖）。"""
    if retry_after <= 0:
        return
    with _RATE_LOCK:
        until = time.time() + retry_after
        if until > float(_RATE_WINDOW.get("until") or 0.0):
            _RATE_WINDOW.update({"until": until, "retry_after": retry_after,
                                 "at": time.time()})
            logger.warning("FreeCode 上游限流 %ds，窗口内快速失败", retry_after)


def _wait_for_lease(account, *, rounds: int = None,
                    interval: float = None) -> bool:
    """等账号并发位腾出来。返回 True = 已经把位占上了。

    只做固定间隔的短等待（默认 6 轮 × 0.5 秒 = 3 秒上限）：
      * 上游一次回复通常在秒级完成，3 秒足够覆盖大部分排队；
      * 再久就该让调用方自己重试（返回 429/503 比挂住连接更好）。
    """
    rounds = _LEASE_WAIT[0] if rounds is None else rounds
    interval = _LEASE_WAIT[1] if interval is None else interval
    for _index in range(rounds):
        time.sleep(interval)
        if _lease(account):
            return True
    return False


def _cool_from_error(exc: client.UpstreamError) -> int:
    """优先用上游 `retry_after_seconds` / `Retry-After`，否则按 kind 兜底。"""
    base = _cool_seconds(exc.kind)
    detail = str(getattr(exc, "detail", "") or "")
    if not detail:
        return base
    try:
        payload = json.loads(detail)
    except (ValueError, TypeError):
        return base
    if not isinstance(payload, dict):
        return base
    for key in ("retry_after_seconds", "retryAfterSeconds"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return max(base, min(int(value), 3600))
    return base


def _retry_after_of(exc: client.UpstreamError) -> int:
    """只取上游明确给出的 `retry_after_seconds`（不做 kind 兜底）。

    与 `_cool_from_error` 的区别：后者还要考虑「账号该冷却多久」，
    这里只关心「上游让我等多久」—— 用于限流窗口记忆，兜底值会污染窗口。
    """
    detail = str(getattr(exc, "detail", "") or "")
    if not detail:
        return 0
    try:
        payload = json.loads(detail)
    except (ValueError, TypeError):
        return 0
    if not isinstance(payload, dict):
        return 0
    for key in ("retry_after_seconds", "retryAfterSeconds"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and 0 < value <= 3600:
            return int(value)
    return 0


def _analytics_subject(account, data: dict) -> str:
    """`x-freecode-analytics-subject` 的值：上游账号 id。

    客户端在有登录主体时必带这个头（见 `client._infer_headers`）。网关
    一直没带 —— 于是在上游眼里，这些请求是「有 DPoP 但无主体的匿名流量」，
    恰是限流时最先被一刀切的那一类。

    uid 形如 `fc:<profile.id>`（`fa.adopt_profile` 写进去的），
    取不到就退回空串（头不带，行为与本改动前一致）。
    """
    uid = str(getattr(account, "uid", "") or "")
    if uid.startswith("fc:"):
        return uid[3:]
    profile = data.get("profile") if isinstance(data, dict) else None
    if isinstance(profile, dict):
        return str(profile.get("id") or "")
    return ""


#: 上游模型带「思考」能力，思考会占用 `max_tokens` 预算。
#: 实测（2026-12-27，真号，同一句「只回复两个字：可以」各发 4 次）：
#:
#:     max_tokens=64，不传 thinking   → 3/4 成功，失败那次
#:                                      stop_reason=max_tokens、output=64、正文为空
#:     max_tokens=64，thinking=disabled → 4/4 成功
#:     max_tokens=1024                 → 2/2 成功
#:
#: 结论：预算太小时思考会把 token 吃光，正文一个字都留不下。
#: 这不是号的问题，也不是网关的 bug —— 但**对外表现为随机失败**，
#: 下游只会看到「偶尔返回空」。
#:
#: 处理：调用方给的 `max_tokens` 小于这个下限时，抬到下限。
#: 只抬不降 —— 给的大值一律尊重，长输出的语义不变。
MIN_MAX_TOKENS = 512


def _messages_with_slot_retry(payload: dict, token: str, jwk: dict, install: str,
                              identity: str, subject: str,
                              conversation: str = "",
                              sub_context: dict | None = None) -> dict:
    """非流式推理，遇 `slot_busy` 做秒级退避重试。

    ## 为什么值得重试

    上游 `All runs are busy` = 账号的 run 槽位被占满（`active >= limit`）。
    槽位随「上一次回复结束」释放，通常是几百毫秒到几秒的量级。
    不重试就直接 429 给调用方，等于把「等一两秒就好」变成用户可见的失败 ——
    工具调用场景（一次对话发 2~3 个请求）尤其容易撞上。

    `slot_busy` 之外的错误一律不重试：那是真的账号/请求问题。

    `conversation` 传下游透传来的会话 id；空则由 `client.messages` 自己派生
    （不能为空 —— 缺了上游直接 403 `desktop_client_required`）。
    """
    attempts = _SLOT_BUSY_RETRY[0]
    wait = _SLOT_BUSY_RETRY[1]
    for attempt in range(attempts + 1):
        try:
            return client.messages(payload, token, jwk, installation_id=install,
                                   identity=identity, subject=subject,
                                   conversation_id=conversation,
                                   **(sub_context or {}))
        except client.UpstreamError as exc:
            if exc.kind != "slot_busy" or attempt >= attempts:
                raise
            logger.info("FreeCode 槽位占满，%.1fs 后重试（%d/%d）",
                        wait, attempt + 1, attempts)
            time.sleep(wait)
            wait *= 2
    raise RuntimeError("unreachable")  # pragma: no cover


#: 下游可能用来传会话 id 的请求头（小写）。按优先级取第一个非空的。
#:
#: ## 为什么要从下游取
#:
#: 客户端把 `x-freecode-conversation` 当成「一个聊天窗口的身份」：同一个
#: 窗口内的多轮请求共用同一个 id，上游据此做多轮归因与限流分桶。网关如果
#: 每个请求都自己造一个新 id，同一条对话在上游眼里就是无数个一次性会话 ——
#: 这既是异常特征，也会让「会话级」限流退化成整个账号一起挨。
#:
#: 所以先看下游有没有显式给：Anthropic 客户端会带 `x-freecode-conversation`
#: （透传时），OpenAI 客户端常见的是 `x-conversation-id` / `conversation_id`。
_CONVERSATION_HEADER_CANDIDATES = (
    "x-freecode-conversation",
    "x-conversation-id",
    "conversation-id",
    "x-session-id",
    "session-id",
)


def _conversation_of(request) -> str:
    """从下游请求头里取会话 id（取不到返回空串，交给 client 派生）。"""
    try:
        headers = getattr(request, "headers", None) or {}
    except Exception:  # noqa: BLE001
        return ""
    for name in _CONVERSATION_HEADER_CANDIDATES:
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001
            continue
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _prompt_of(request) -> str:
    """从下游请求头里取 turn / prompt id（客户端 `x-freecode-prompt-id` 同口径）。

    取不到就返回空串 —— 客户端在「不知道 promptId」时**不发**这个头，
    所以这里也不许自造随机值（自造 UUID 是最刺眼的报文差异之一）。

    ## ⚠️ 这个 id **不会**转发给上游

    客户端只在**本地**用它（funded-prompt 计数、回执窗口计算），
    relay 段从头到尾没有把它写进发给上游的头里（2026-12-27 核对
    `runtime.mjs` 确认：写=0 处、读=2 处）。所以网关也**不转发** ——
    上游从来没有从真实客户端收到过这个头。
    """
    try:
        headers = getattr(request, "headers", None) or {}
    except Exception:  # noqa: BLE001
        return ""
    for name in ("x-freecode-prompt-id", "x-prompt-id", "prompt-id"):
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001
            continue
        text = str(value or "").strip()
        if text:
            return text
    return ""


#: 下游可能带来的「子代理」信息请求头（小写）。
#:
#: ## 为什么只留这一个
#:
#: 真实桌面端的形状是「1 主代理 + N 子代理」，子代理由
#: `x-freecode-subagent` 标识。客户端 relay 的转发规则是（2026-12-27
#: 逐处核对 `runtime.mjs` 的 relay 段确认）：
#:
#:   * `x-freecode-subagent` —— **转发**（条件：子代理 id 等于会话 id）
#:   * `x-freecode-engine-session` —— **不转发**，只在本地做「子代理 id 是否
#:     等于会话 id」的比较
#:   * `x-freecode-engine-prompt` —— **不转发**，是 `turns.begin()` 的函数参数
#:   * `x-freecode-account-turn` —— 转发的是 relay **自己向上游申领到的
#:     slot**（`step.slot`），下游给的原始值只用于查租约
#:   * `x-freecode-account-turn-kind` —— 只在 compaction 场景发字面量
#:     `"compaction"`，从不发 `"primary"`
#:
#: 网关没有上游的 turn 租约体系，拿不到真实 slot —— 把下游给的任意值当
#: slot 发上去，等于向上游报一个它从未签发过的槽位号，比不发更糟。
#: 所以这四个头一律**不在上游请求里出现**（下游带了也只是被忽略）。
#:
#: 取不到就**不发**（客户端同样是「没有就不发」），不自造。
_SUBAGENT_HEADERS = (
    ("subagent", ("x-freecode-subagent", "x-subagent")),
)


def _subagent_context(request) -> dict:
    """从下游请求头提取子代理 / turn 上下文（缺项不补）。"""
    result: dict = {}
    try:
        headers = getattr(request, "headers", None) or {}
    except Exception:  # noqa: BLE001
        return result
    for key, names in _SUBAGENT_HEADERS:
        for name in names:
            try:
                value = headers.get(name)
            except Exception:  # noqa: BLE001
                continue
            text = str(value or "").strip()
            if text:
                result[key] = text
                break
    if headers is not None:
        try:
            utility = headers.get("x-freecode-utility-model-request")
        except Exception:  # noqa: BLE001
            utility = None
        if str(utility or "").strip() == "1":
            result["utility_model"] = True
    return result


def _raise_max_tokens(payload: dict) -> None:
    """把 `max_tokens` 抬到 `MIN_MAX_TOKENS` 下限（原地修改）。

    三个入口（messages / chat / responses）最终都会进 `_attempt`，
    在这里统一处理，避免「只修了一个入口」。只抬不降：调用方给的大值
    原样保留，长输出语义不变。
    """
    try:
        current = int(payload.get("max_tokens") or 0)
    except (TypeError, ValueError):
        current = 0
    if current <= 0:
        # 缺省值交给 bridge 的默认常量，但也别低于下限
        payload["max_tokens"] = max(bridge.DEFAULT_MAX_TOKENS, MIN_MAX_TOKENS)
        return
    if current < MIN_MAX_TOKENS:
        payload["max_tokens"] = MIN_MAX_TOKENS


def _anthropic_body(body: dict, *, stream: bool) -> dict:
    """`/v1/messages` 请求体：归一并补 `max_tokens`（上游必填）。

    ## 为什么要把过小的 `max_tokens` 抬到 `MIN_MAX_TOKENS`

    上游模型的思考过程计入 `max_tokens`。调用方传 64 这种小值时，思考可能
    把预算耗尽，返回 `stop_reason=max_tokens` 且 `content` 为空 —— 实测
    4 次里坏 1 次。抬到 512 之后稳定出正文（见 `MIN_MAX_TOKENS` 的实测表）。

    抬预算是安全的：`max_tokens` 是**上限**不是目标，模型正常结束
    （`end_turn`）时不会真的用满。
    """
    payload = dict(body or {})
    payload["model"] = endpoints.canonical_model(payload.get("model"))
    requested = payload.get("max_tokens") or payload.get("max_completion_tokens")
    try:
        budget = int(requested or 0)
    except (TypeError, ValueError):
        budget = 0
    payload["max_tokens"] = budget if budget > 0 else bridge.DEFAULT_MAX_TOKENS
    payload.pop("max_completion_tokens", None)
    payload["stream"] = bool(stream)
    return payload


def _responses_to_anthropic(body: dict) -> dict:
    """OpenAI Responses 请求 → Anthropic 请求。

    Responses 的 `input` 既可以是字符串，也可以是 item 列表（message /
    function_call / function_call_output）。这里只映射对话部分，工具调用按
    OpenAI 的 tool_calls 形状塞回去，让 `bridge.openai_to_anthropic` 统一处理。
    """
    messages: list[dict] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})
    raw = body.get("input")
    if isinstance(raw, str):
        messages.append({"role": "user", "content": raw})
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "message")
            if kind == "function_call_output":
                messages.append({"role": "tool",
                                 "tool_call_id": str(item.get("call_id") or ""),
                                 "content": str(item.get("output") or "")})
            elif kind == "function_call":
                messages.append({"role": "assistant", "content": "",
                                 "tool_calls": [{"id": str(item.get("call_id") or ""),
                                                 "type": "function",
                                                 "function": {
                                                     "name": str(item.get("name") or ""),
                                                     "arguments": str(item.get("arguments") or "{}")}}]})
            else:
                role = str(item.get("role") or "user")
                content = item.get("content")
                messages.append({"role": role,
                                 "content": content if isinstance(content, (str, list)) else ""})
    converted = bridge.openai_to_anthropic({
        "messages": messages,
        "model": body.get("model"),
        "max_tokens": body.get("max_output_tokens") or body.get("max_tokens"),
        "temperature": body.get("temperature"),
        "tools": [({"type": "function",
                    "function": {"name": (t or {}).get("name"),
                                 "description": (t or {}).get("description"),
                                 "parameters": (t or {}).get("parameters")}})
                   for t in (body.get("tools") or []) if isinstance(t, dict)],
    })
    converted.pop("_dropped", None)
    return converted


def _anthropic_to_responses(data: dict, model: str) -> dict:
    """Anthropic 消息体 → OpenAI Responses 结构（够客户端解析即可）。"""
    output: list[dict] = []
    texts: list[str] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
    if texts:
        output.append({"type": "message", "id": "msg_%s" % (data.get("id") or ""),
                       "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": "".join(texts),
                                    "annotations": []}]})
    usage = bridge.usage_of_anthropic(data.get("usage") or {})
    return {
        "id": str(data.get("id") or "resp_%d" % int(time.time() * 1000)),
        "object": "response",
        "created_at": int(time.time()),
        "model": model or str(data.get("model") or ""),
        "status": "completed",
        "output": output,
        "output_text": "".join(texts),
        "usage": {"input_tokens": usage["prompt_tokens"],
                  "output_tokens": usage["completion_tokens"],
                  "total_tokens": usage["total_tokens"]},
    }


def _attempt(db, request, key, body: dict, realm: str, kind: str, *, stream: bool = False):
    """选号 → 上游调用 → 成功计数。返回 `(payload, account, started)`。

    `payload` 已是**对外协议**的形状（chat 是 OpenAI、messages 是 Anthropic、
    responses 是 Responses）。流式只做建连前的准备，真正读流在 `_stream`.

    ## 为什么要接收外部传来的 `db`

    调用方（`_forward` / `_stream`）在建连前后都要用同一个 session 做
    `authenticate` / `release` / `commit`。所以 session 由调用方持有。

    ⚠️ **本函数跑在 `asyncio.to_thread` 的工作线程里**，而 SQLAlchemy
    `Session` 不是线程安全的。并发时多个工作线程共用同一个 session，
    读到的可能是别的线程的未提交状态，`select_account` 于是返回 `None` ——
    对外表现就是「并发一高就 503 没有可用账号」（实测 8 路并发里 5 个）。
    """
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    echoed = _echo_model(request, body)
    # 下游透传的会话 id（没有就空，交给 `client.conversation_for` 派生一个
    # 稳定的）。这个头是上游判定「桌面 relay 转发」的硬条件，绝不能为空。
    conversation = _conversation_of(request)
    prompt_id = _prompt_of(request)
    # 子代理 / 引擎会话 / turn 上下文（下游没带就没有，不自造）。
    sub_context = _subagent_context(request)
    # 桌面端自己也会轮换令牌：别人的新令牌一发，我们手里的 access 立刻作废（401
    # Sign in to continue）。这种 401 强制续签一次就能救回来，不该直接判号死掉。
    auth_retried: set[int] = set()
    # 每账号只尝试一次设备登记（登记本身很轻，但失败时别在同一次请求里空转）
    device_registered: set[int] = set()
    # `conversation`（403 desktop_client_required）：补一次就够。
    # 首次请求已经带了 conversation 还回这个错，说明不是「缺会话归属」，
    # 补第二次没有任何意义 —— 直接透出，避免把同一个错打三遍。
    conversation_retried = False
    # 上游限流窗口内直接快速失败：不占用号、不打上游、不让配额继续恶化。
    # 窗口来自上游自己的 `retry_after_seconds`（见 `_remember_rate_limit`）。
    rate_left = _rate_window_left()
    if rate_left > 0:
        raise shared.PlatformRejected(
            429,
            "FreeCode 上游限流中，请 %.0f 秒后重试" % rate_left,
            kind="rate_limit", code="model_rate_limited",
            headers={"Retry-After": str(int(rate_left) + 1)})
    for _ in range(MAX_ATTEMPTS):
        account = _pick(db, request, key, model, realm, exclude)
        leased = False
        if account is None:
            # 选不到号分两种情况，处理完全不同：
            #   1. 真的没有可用号（号池空 / 全在冷却）→ 应当报无号；
            #   2. 号还在，只是并发位被占满 → 应当**排队等一下**。
            # `select_account` 会把情况 2 也当成 None，于是单号池并发时
            # 直接变 503「没有可用账号」（实测并发 8 路里 6 个）。
            # 这里反查一次「存在但忙」的号，等它的位。
            busy = _busy_account(db, request, key, model, realm, exclude)
            if busy is not None and _wait_for_lease(busy):
                account = busy
                leased = True
            else:
                break
        if not leased and not _lease(account):
            # ## 账号在途已满时不能直接判死
            #
            # `_lease` 失败说明**这个号的并发位已被别的请求占着**，不是号坏了。
            # 旧实现立刻 `exclude` 并换号 —— 单号池时 `_pick` 随即返回 None，
            # 直接回 503 `no_available_account`。
            #
            # 这里改成：**短暂排队等位**；`_wait_for_lease` 成功时已经把位占上
            # （内部调过 `_lease`），不会重复计数。
            if not _wait_for_lease(account):
                exclude.add(int(account.id or 0))
                continue
        started = time.perf_counter()
        # 异常分支要用到这几项（设备登记重放），在 try 之前就绑定成空值，
        # 避免 except 里读到未绑定的局部变量。
        token = ""
        jwk: dict = {}
        install = ""
        identity = ""
        subject = ""
        try:
            data = fa.ensure_token(db, account)
            token = str(data.get("access_token") or "")
            jwk = data.get("dpop_jwk") or {}
            install = str(data.get("installation_id") or "")
            identity = str(data.get("identity") or "")
            subject = _analytics_subject(account, data)
            if kind == "messages":
                payload = _anthropic_body(body, stream=stream)
            elif kind == "responses":
                payload = _responses_to_anthropic(body)
            else:
                payload = bridge.openai_to_anthropic(body)
                dropped = payload.pop("_dropped", None)
                if dropped:
                    logger.info("FreeCode /chat/completions 丢弃无对应字段：%s",
                                ", ".join(dropped))
            # 三条路径统一抬 `max_tokens` 下限：上游模型的思考计入这个预算，
            # 调用方传 64 这类小值时会被思考吃光、正文为空（`stop_reason=max_tokens`）。
            # 见 `MIN_MAX_TOKENS` 的实测记录。
            _raise_max_tokens(payload)
            if stream:
                payload["stream"] = True
                return ("stream", payload, account, started,
                        token, jwk, install, identity, echoed, subject,
                        conversation, prompt_id, sub_context)
            raw = _messages_with_slot_retry(
                payload, token, jwk, install, identity, subject,
                conversation=conversation, sub_context=sub_context)
            shared.note_success(account)
            if kind == "messages":
                raw["model"] = echoed or str(raw.get("model") or "")
                return raw, account, started
            if kind == "responses":
                return _anthropic_to_responses(raw, echoed), account, started
            return bridge.anthropic_to_openai(raw, echoed), account, started
        except shared.PlatformRejected:
            shared.release(account)
            raise
        except client.UpstreamError as exc:
            shared.release(account)
            # 上游 RPM 限流（`model_rate_limited`）要**记住窗口**：
            # 它给的 `retry_after_seconds` 是几十秒量级，重试只会继续失败，
            # 还会把这个窗口越推越远。记下来让后续请求快速失败。
            if exc.kind == "rate_limit":
                _remember_rate_limit(_retry_after_of(exc))
            # `device_verification_required` = 这台设备还没在上游登记过。
            # 客户端遇到它不会换号，而是用**同一份机器身份**打一次
            # `get-session` 完成登记再重放（见 client.register_device）。
            # 换号重试在这里毫无意义：身份没登记，换多少个号都是同一个 403。
            if (exc.kind == "device"
                    and int(account.id or 0) not in device_registered):
                device_registered.add(int(account.id or 0))
                try:
                    if client.register_device(token, jwk, installation_id=install,
                                              identity=identity):
                        logger.info("FreeCode 设备未登记 → 用同一身份登记后重放 acc=%s",
                                    account.id)
                        continue
                except Exception:  # noqa: BLE001 - 登记失败就走原来的错误路径
                    logger.debug("FreeCode 设备登记异常 acc=%s", account.id,
                                 exc_info=True)
            # `slot_busy` 不进 `note_failure`：它记的是「这个号不能用了」，
            # 而槽位占满只是「这一秒满了」。记进去会让控制台把好号显示成
            # 出错状态，还会叠冷却。`_messages_with_slot_retry` 已经做过
            # 秒级退避，到这一步仍满就如实透出 429，让调用方自己重试。
            # `conversation` 同理：它说的是「这条请求缺会话归属」，
            # 与账号健康无关，记进去同样会把好号标坏。
            if exc.kind not in ("slot_busy", "conversation"):
                shared.note_failure(
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=model, public_platform=PUBLIC,
                    cool_seconds=_cool_from_error(exc))
            last_error = exc
            # `desktop_client_required` 的真实原因是缺 `x-freecode-conversation`
            # （实测矩阵见 `client.CONVERSATION_HEADER`）。这里补一个派生值再
            # 重放一次 —— 只补一次，第二次还失败说明不是这个原因。
            if exc.kind == "conversation" and not conversation_retried:
                conversation_retried = True
                fallback = client.conversation_for(payload, installation_id=install,
                                                   hint=conversation)
                if fallback != conversation:
                    logger.info("FreeCode 缺会话归属 → 补 conversation 后重放 acc=%s",
                                account.id)
                    conversation = fallback
                    continue
            if exc.kind == "auth" and int(account.id or 0) not in auth_retried:
                auth_retried.add(int(account.id or 0))
                if fa.refresh_account(db, account, force=True).get("ok"):
                    logger.info("FreeCode 上游 401（多半是客户端抢先轮换了令牌）："
                                "强制续签后重试 acc=%s", account.id)
                    continue
            # `request` = 上游判定这条请求本身有问题（400/422），换号重试
            # 只会把别的号也打一遍同样的错，直接透出给调用方。
            # `too_large`（413）与 `model_unavailable`（路由/地区不通）同理：
            # 换个号发同一份超长上下文、同一个不通的模型，结果完全一样。
            # `slot_busy`（All runs are busy）是**账号自己的 run 槽位**占满，
            # 换号对同一个账号没意义；已经在上面的 `_messages_with_slot_retry`
            # 做过秒级退避，到这里还满就只能如实告诉调用方稍后重试。
            # `conversation`（缺会话归属）换号同样无用 —— 补过头还是 403，
            # 说明不是这个原因，如实透出。
            # `rate_limit` 与 `upstream` 换个号还有机会，继续轮。
            if exc.kind in ("auth", "device", "quota", "request",
                            "too_large", "model_unavailable", "slot_busy",
                            "conversation", "desktop_required"):
                break
            exclude.add(int(account.id or 0))
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("FreeCode 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))
    if last_error is not None:
        raise last_error
    # 走到这里说明整轮循环都没拿到号，且没有任何上游错误。
    # 打一条带诊断字段的日志：并发问题只能靠这些现场信息定位。
    try:
        from admin.models import Account as _Acc

        rows = (db.query(_Acc)
                  .filter(_Acc.platform == PUBLIC, _Acc.status == "active")
                  .all())
        logger.warning(
            "FreeCode 无可用账号 | model=%s exclude=%s active=%d "
            "ids=%s inflight=%s sticky_key=%s",
            model, sorted(exclude), len(rows),
            [int(r.id) for r in rows],
            {str(getattr(r, "id", 0)): _inflight_of(r) for r in rows},
            _sticky_of(request))
    except Exception:  # noqa: BLE001 - 诊断日志不能影响主流程
        logger.warning("FreeCode 无可用账号 | model=%s exclude=%s（诊断信息读取失败）",
                       model, sorted(exclude))
    raise shared.PlatformRejected(
        503, "FreeCode 没有可用账号（先在控制台「导入本机登录态」或扫码授权）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _inflight_of(account) -> int:
    """该账号当前在途请求数（诊断用）。"""
    try:
        from admin.routing.pool import POOL

        return POOL.inflight.count(POOL.key_for(account))
    except Exception:  # noqa: BLE001
        return -1


def _sticky_of(request) -> str:
    """会话粘性键（诊断用）。"""
    try:
        scope = getattr(request, "scope", {}) or {}
        return str(scope.get("_wb_sticky_key") or "")[:24]
    except Exception:  # noqa: BLE001
        return ""


def _bill(key, account, model: str, usage: dict | None, *, request,
          started=None, error: str = "", body: dict | None = None) -> None:
    try:
        from admin.db import SessionLocal

        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        with SessionLocal() as db:
            shared.record_usage(
                db, key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage or {},
                public_platform=PUBLIC, storage=PUBLIC,
                error_kind=error, client_ip=_client_ip(request),
                use_case="freecode-chat", seq=1,
                ttfb_ms=elapsed, latency_ms=elapsed,
                reasoning_effort=shared.reasoning_effort_of(body or {}))
    except Exception:  # noqa: BLE001
        logger.exception("FreeCode 记账失败")


def _force_refresh(db, account) -> dict:
    """强制续签一次并返回新的 `{token, jwk, install, identity}`（失败给空 dict）。"""
    try:
        if not fa.refresh_account(db, account, force=True).get("ok"):
            return {}
        data = fa.load(account)
    except Exception:  # noqa: BLE001 - 续签失败就走原来的错误路径
        logger.debug("FreeCode 强制续签失败 acc=%s", getattr(account, "id", ""),
                     exc_info=True)
        return {}
    return {
        "token": str(data.get("access_token") or ""),
        "jwk": data.get("dpop_jwk") or {},
        "install": str(data.get("installation_id") or ""),
        "identity": str(data.get("identity") or ""),
        "subject": _analytics_subject(account, data),
    }


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------
def _sse(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


def _sse_event(name: str, payload: dict) -> bytes:
    return (b"event: " + str(name).encode() + b"\n"
            + b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n")


async def _stream(body: dict, request, kind: str):
    """真流式：边读上游边发，收尾补终帧 + 记账。"""
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    key = shared.authenticate(db, request, platform=_public(request))
    model = str(body.get("model") or "")
    usage: dict = {}
    started = time.perf_counter()
    try:
        prepared = await asyncio.to_thread(
            _attempt, db, request, key, body, realm, kind, stream=True)
    except shared.PlatformRejected:
        db.close()
        raise
    except client.UpstreamError as exc:
        db.close()
        return _fail(exc)
    # `_attempt` 的流式返回约定是 13 元组（末位是子代理上下文 dict）；
    # 宽容解包是为了让「老形状」的调用方/测试替身也能跑
    # （末尾几项缺省为空 = 不发对应头 / 由 client 派生）。
    fields = tuple(prepared) + ("", "", "", {})
    (_, payload, account, started, token, jwk, install, identity, echoed,
     subject, conversation, prompt_id, sub_context) = fields[:13]

    async def generator():
        error = ""
        # chat 与 responses 都需要「Anthropic 事件 → OpenAI chunk」这层翻译：
        #   * chat     直接用 chunk 拼 OpenAI SSE；
        #   * responses 交给 protocol_bridge.responses_stream_relay 再翻成
        #              完整合规的 Responses 事件流（见下方说明）。
        translator = (bridge.AnthropicToOpenAiStream(echoed)
                      if kind in ("chat", "responses") else None)
        state = {"token": token, "jwk": jwk, "install": install,
                 "identity": identity, "subject": subject,
                 "conversation": conversation, "prompt_id": prompt_id,
                 "sub_context": sub_context,
                 "emitted": 0}
        try:
            # ## 流式重连预算按「错误类型」分别记，不是一个总次数
            #
            # 旧实现是 `for _reconnect in range(2)`：一个总预算。只要先撞上
            # 一次 429（`slot_busy`）就把预算用光，之后即使遇到 401 需要续签、
            # 或遇到缺 conversation 需要补头，也没有机会再重连了 —— 表现就是
            # 客户端只看到 `All runs are busy` 或空流，而这两种其实都能自愈。
            #
            # 现在每类错误各有独立预算：
            #   slot_busy   → 最多 3 次，指数退避 1.5s / 3s / 6s
            #   auth        → 最多 1 次（强制续签）
            #   conversation→ 最多 1 次（补头）
            # 总尝试次数上限同时兜住，防极端情况下无限重连。
            budget = {"slot_busy": 3, "auth": 1, "conversation": 1}
            wait = _SLOT_BUSY_RETRY[1]
            for _attempt in range(len(budget) * 2 + 2):
                try:
                    async for name, data in client.stream_messages(
                            payload, state["token"], state["jwk"],
                            installation_id=state["install"],
                            identity=state["identity"],
                            subject=state["subject"],
                            conversation_id=state["conversation"],
                            **(state.get("sub_context") or {})):
                        state["emitted"] += 1
                        if name == "message_start":
                            usage.update(((data or {}).get("message") or {})
                                         .get("usage") or {})
                        elif name == "message_delta":
                            usage.update((data or {}).get("usage") or {})
                        if kind == "messages":
                            # 上游对 muse-ember 也把 message.model 写成 "free"
                            # （路由 id 就是 free）。客户端按这个字段显示模型名，
                            # 不改会让人以为请求被降级了。
                            if name == "message_start" and isinstance(data, dict):
                                message = data.get("message")
                                if isinstance(message, dict):
                                    message["model"] = echoed or model
                            yield _sse_event(name, data)
                        elif kind == "chat":
                            for chunk in translator.feed(name, data):
                                yield _sse(chunk)
                        else:
                            # ## Responses：先把 Anthropic 事件翻成 OpenAI chunk
                            #
                            # 旧实现只发 `response.output_text.delta`，而 Responses
                            # 协议要求每个 delta 之前必须先声明它属于哪个 item
                            # （`response.output_item.added` + `content_part.added`）。
                            # 缺了声明，客户端收到 delta 时找不到对应 item，直接报
                            # `item_id not found` 并中断流 —— 这正是「网关 200、
                            # 客户端仍报错」的原因（日志里表现为 `由=client_gone`）。
                            #
                            # 这里先把 Anthropic 事件翻成 OpenAI chunk（与 /chat 同一
                            # 套状态机，reasoning / text / tool_calls 全覆盖），再由
                            # 外层 `responses_stream_relay` 统一组装成完整事件流。
                            for chunk in translator.feed(name, data):
                                yield _sse(chunk)
                    break
                except client.UpstreamError as exc:
                    # ## 429 `All runs are busy` = 账号 run 槽位占满
                    #
                    # 这是本轮最关键的补充：流式路径此前**完全没有** slot_busy
                    # 重试（只有非流式 `_messages_with_slot_retry` 有）。于是上游
                    # 槽位一旦被占满，流式请求立刻失败，客户端只看到
                    # `All runs are busy. Wait for a reply to finish or stop one
                    # to keep going.` —— 而这恰恰是几秒内就能自愈的情况。
                    #
                    # 槽位上限实测 4（`account-slots/status.limit`），1 主 + 3 子
                    # 代理正好压满；任何一个子代理先结束，槽位就空出来。
                    if exc.kind == "slot_busy" and budget["slot_busy"] > 0:
                        # 只在还没给客户端吐过任何字节时重试 —— 已经发出的 SSE
                        # 帧不能撤回，重连会让客户端看到重复内容。
                        if state["emitted"]:
                            raise
                        budget["slot_busy"] -= 1
                        logger.info("FreeCode 流式槽位占满，%.1fs 后重试（剩 %d 次）"
                                    " acc=%s", wait, budget["slot_busy"], account.id)
                        await asyncio.sleep(wait)
                        wait = min(wait * 2, 12.0)
                        continue
                    # 还没发过任何字节时，401 多半是客户端抢先轮换了令牌：
                    # 强制续签一次，用同一账号重连，客户端完全看不到这次抖动。
                    if (exc.kind == "auth" and budget["auth"] > 0
                            and not state["emitted"]):
                        budget["auth"] -= 1
                        fresh = await asyncio.to_thread(_force_refresh, db, account)
                        if fresh:
                            state.update(fresh)
                            logger.info("FreeCode 流式 401：强制续签后重连一次 acc=%s",
                                        account.id)
                            continue
                    # 403 `desktop_client_required` = 这次流式请求没带会话归属。
                    # 流式路径在 `_attempt` 里只做建连准备、没真正发请求，所以
                    # 这个 403 出现在这里（而不是 `_attempt` 的 except 里）。
                    # 补一个派生 conversation 后重连一次。
                    if (exc.kind == "conversation" and budget["conversation"] > 0
                            and not state["emitted"]):
                        budget["conversation"] -= 1
                        fallback = client.conversation_for(
                            payload, installation_id=state["install"],
                            hint=state["conversation"])
                        if fallback != state["conversation"]:
                            state["conversation"] = fallback
                            logger.info("FreeCode 流式缺会话归属 → 补 conversation "
                                        "后重连 acc=%s", account.id)
                            continue
                    raise
            if kind == "chat":
                yield b"data: [DONE]\n\n"
            elif kind == "responses":
                # 这里的 `generator()` 只产出 OpenAI chunk 形态的 SSE；
                # Responses 的完整事件流由外层 `responses_stream_relay` 组装，
                # 所以这里**不再**补 `response.completed` —— 由 relay 统一发，
                # 重复发会让客户端收到两个终止事件。
                yield b"data: [DONE]\n\n"
        except client.UpstreamError as exc:
            error = exc.kind or "upstream_error"
            logger.warning("FreeCode 流内失败 kind=%s status=%s code=%s msg=%s",
                           exc.kind, exc.status, exc.code,
                           str(exc.message)[:200])
            if kind in ("chat", "responses"):
                # `responses_stream_relay` 认 chunk 里的 `error` 字段，据此发
                # `response.failed`（带完整 error 体）。所以这里必须把上游的
                # 真实 code / message 放进 error 对象，而不是只塞一句泛化文案 ——
                # 客户端才能区分「槽位占满稍后重试」与「账号真坏了」。
                #
                # 特别注意 `slot_busy`：经过上面的退避仍失败时，说明槽位被
                # 长时间占着（例如客户端自己挂着未结束的 run）。这时如实告诉
                # 调用方「等一会儿」比谎称内部错误有用得多。
                yield _sse({
                    "error": {
                        "message": exc.message or "上游失败",
                        "type": "upstream_error",
                        "code": exc.code or exc.kind or "upstream_error",
                        "status": exc.status,
                    }
                })
                yield b"data: [DONE]\n\n"
        except Exception as exc:  # noqa: BLE001 - 客户端断开等
            error = error or "stream_aborted"
            logger.warning("FreeCode 流出错：%s", str(exc)[:200], exc_info=True)
            if kind in ("chat", "responses"):
                yield _sse({
                    "error": {
                        "message": "流被中断：%s" % str(exc)[:200],
                        "type": "stream_error",
                        "code": "stream_aborted",
                    }
                })
                yield b"data: [DONE]\n\n"
        finally:
            try:
                shared.release(account)
                if not error:
                    shared.note_success(account)
                db.commit()
            except Exception:  # noqa: BLE001
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.to_thread(
                _bill, key, account, echoed or model,
                bridge.usage_of_anthropic(usage),
                request=request, started=started, error=error, body=body)
            db.close()

    if kind == "responses":
        # 复用全局唯一的 Responses 流式组装器：它负责
        # `output_item.added` / `content_part.added` / `function_call` 全套事件，
        # 以及 reasoning → message → function_call 的项顺序与终止帧。
        #
        # ⚠️ `responses_stream_relay(inner, ...)` 的 `inner` 必须是**带
        # `body_iterator` 的 StreamingResponse**（它内部 `async for piece in
        # inner.body_iterator`）。直接传裸 async generator 会抛
        # `AttributeError: 'async_generator' object has no attribute
        # 'body_iterator'` —— 而该异常发生在响应头已发出之后，客户端只会
        # 看到「200 然后流空空地结束」，日志里才有一条 ERROR。
        # 所以这里先用 StreamingResponse 包一层再交给它。
        from admin.platform import protocol_bridge

        inner = StreamingResponse(
            generator(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return protocol_bridge.responses_stream_relay(
            inner, echoed or model, prefix="freecode")

    return StreamingResponse(
        generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------------
# 非流式
# ---------------------------------------------------------------------------
async def _forward(body: dict, request, kind: str) -> JSONResponse:
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            payload, account, started = await asyncio.to_thread(
                _attempt, db, request, key, body, realm, kind)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)
        shared.release(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        usage = (payload.get("usage") if isinstance(payload, dict) else None) or {}
        # 取出上游响应信号（request-id / trace-id / should-retry …），
        # 并从响应体里剥掉那个特殊键 —— 它不能出现在 Anthropic 消息体里。
        upstream_signals = {}
        if isinstance(payload, dict):
            upstream_signals = payload.pop(client.SIGNALS_KEY, None) or {}
        if kind == "chat":
            usage = usage
        elif kind == "messages":
            usage = bridge.usage_of_anthropic(usage)
        await asyncio.to_thread(
            _bill, key, account, _echo_model(request, body) or str(body.get("model") or ""),
            usage, request=request, started=started, body=body)
        # 透传客户端 relay 会透传的那三个头（runtime.mjs @1759074）。
        extra_headers = signals.passthrough(upstream_signals)
        if extra_headers:
            return JSONResponse(payload, headers=extra_headers)
        return JSONResponse(payload)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 六个入口
# ---------------------------------------------------------------------------
async def chat_completions(request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _stream(body, request, "chat")
    return await _forward(body, request, "chat")


async def messages(request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _stream(body, request, "messages")
    return await _forward(body, request, "messages")


async def responses(request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _stream(body, request, "responses")
    return await _forward(body, request, "responses")


async def count_tokens(request):
    body = await _body_of(request)
    return JSONResponse({"input_tokens": bridge.count_tokens(body)})


async def list_models(request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=_public(request))
        from admin.platform.freecode import platform_gateway as pg

        # 同时给 display_name 与 name：模型同步用 name 写 note、用 display_name
        # 写上游元数据；少一个控制台就只剩裸 id（free）。
        #
        # ## id 用**可读模型名**，同时用 `model_id` 保留上游裸 id
        #
        # 上游 `free` 是内部代号，直接对外等于让用户对着 `free` 猜它是什么。
        # 网关其余平台一律 `可读名-平台id`（`deepseek-v4.1-flash-workbuddy`），
        # 这里对齐成 `deepseek-v4.1-flash-1214-freecode`。
        #
        # ## 为什么 `model_id` 必须是上游裸 id `free`（而不是可读名）
        #
        # 同步器按 `(platform, model_id)` 写 `model_configs`。dispatch 选平台时
        # 有一条「**精确登记者优先**」规则（`_exact_declarers`）：模型名精确
        # 登记在哪个平台，就优先留在那里，不被只靠归一别名匹配到的别家抢走。
        #
        # 如果把可读名 `deepseek-v4.1-flash-1214` 写进 `model_id`，它同时
        # 精确登记在 bohrium / trae-cn / trae-intl，裸名调用就会被那几个平台
        # 抢走（实测落到 workbuddy，回 `SOLO HTTP 403`）。
        #
        # 存上游裸 `free` 则只有 freecode 精确登记它，归属唯一；对外仍发可读名，
        # 用户按 `deepseek-v4.1-flash-1214-freecode` 或带 `X-Platform` 调用。
        #
        # 为什么 limit 要给**两套字段名**
        #
        # 同步链路是：本函数 → `_normalize_catalog`（全量透传）→
        # `model_metadata.metadata(m)` 提取上下文/输出上限。而
        # `model_metadata.py` 只认 WorkBuddy 的命名：
        #
        #     "context_window":     model.get("maxInputTokens")
        #     "max_output_tokens":  model.get("maxOutputTokens")
        #
        # 只发 `context_window` / `max_output_tokens` 时 `metadata()` 取不到值
        # → `model_configs.upstream_metadata` 里没有上限 → 外部 Key 的
        # `/v1/models` 看到 `contextWindow: null`。两套命名都发才能保证任一层都读到。
        data = []
        for item in pg.live_models(db):
            upstream_id = item["id"]
            readable = endpoints.readable_model_id(upstream_id)
            context = item.get("context")
            output = item.get("max_output")
            data.append({
                # 对外调用名（用户看到、也能直接拿来调用）
                "id": readable,
                # 库里的 model_id（归属判定用上游裸 id，保证 exact-declarer 唯一）
                "model_id": upstream_id,
                "object": "model",
                "owned_by": PUBLIC,
                "name": item["name"],
                "display_name": item["name"],
                # 网关标准命名
                "context_window": context,
                "max_output_tokens": output,
                # model_metadata.py 实际读取的命名
                "maxInputTokens": context,
                "maxOutputTokens": output,
            })
        return JSONResponse({"object": "list", "data": data})


async def balance(request):
    """/v1/balance —— 槽位状态（不是美元；FreeCode 免费档按槽位限流）。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=_public(request))
        realm = _realm(request)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "reachable": False,
                                 "balance": 0, "note": "号池没有可用账号"},
                                status_code=503)
        stage: dict = {}
        try:
            data = await asyncio.to_thread(fa.ensure_token, db, account)
            slots = await asyncio.to_thread(
                client.account_slots, str(data.get("access_token") or ""),
                data.get("dpop_jwk") or {},
                installation_id=str(data.get("installation_id") or ""),
                identity=str(data.get("identity") or ""))
            stage = slots
        except Exception as exc:  # noqa: BLE001
            logger.debug("FreeCode 余额查询失败", exc_info=True)
            stage = {}
    return JSONResponse({"platform": PUBLIC, "realm": realm, "reachable": True,
                         "balance": 0, "unit": "slots", "slots": stage,
                         "note": "免费模型按账号槽位 + 时间窗限流"})


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（必须 async）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "FreeCode 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
