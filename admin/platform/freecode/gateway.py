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
import re
import threading
import time
import uuid

from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import shared
from admin.platform.freecode.core import attestation, bridge, client, endpoints
from admin.platform.freecode.core import signals, toolbridge, webchat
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
    # `waf` 是边缘质询而非账号故障，给 0 冷却（调用方稍后重试即可）。
    if kind == "waf":
        return 0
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


_TRY_AGAIN_RE = re.compile(r"try again in (\d+)\s*second", re.IGNORECASE)


def _retry_delay_of(exc: client.UpstreamError, fallback: float = 1.5) -> float:
    """解析上游真实限流窗口秒数（2026-12-29 修）。

    ## 为什么必须看 message 文本

    上游 429 有两种信号**不一致**：
      * 头帧里的 HTTP 头 `retry-after`：常是 **1**（客户端把它当短退避）；
      * message 文案：`Try again in 52 seconds.` —— 这才是真实限流窗口。
    真机日志实测 `retry_after=1` 时退避 1s / 5s / 20s 重试三次**全撞在同一个
    窗口里**，最终流内失败断流。所以优先级：
      1. message / detail 里的 `Try again in N seconds`（取最大值）；
      2. `detail` JSON 里的 `retry_after_seconds`；
      3. `exc.retry_after`（头帧 / HTTP 头解析值）；
      4. `fallback`。
    """
    best = 0.0
    texts = (str(getattr(exc, "message", "") or ""),
             str(getattr(exc, "detail", "") or ""))
    for text in texts:
        for match in _TRY_AGAIN_RE.finditer(text or ""):
            try:
                sec = float(match.group(1))
            except ValueError:
                continue
            if 0 < sec <= 3600 and sec > best:
                best = sec
    if best:
        return best
    explicit = _retry_after_of(exc)
    if explicit:
        return float(explicit)
    try:
        hdr_retry = float(getattr(exc, "retry_after", 0) or 0)
    except (TypeError, ValueError):
        hdr_retry = 0.0
    if 0 < hdr_retry <= 3600:
        return max(hdr_retry, fallback)
    return max(float(fallback or 1.5), 1.0)


#: 流式限流退避累计等待预算（秒）。上游 429 窗口常在 20~55s，预算 150s 足够
#: 覆盖 2~3 次窗口而不把请求无限挂住；总时长同时受外层 HTTP 超时约束。
_RATE_RETRY_TOTAL_BUDGET = 150.0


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
    # 2026-12-29 补：`rate_limit`（"You are sending requests faster…"）与
    # `slot_busy` 一样属于「等窗口过去就能好」的错误，但窗口比槽位长
    # （实测文案 30~53s），所以用独立的累计时间预算（90s），不占用
    # slot_busy 的 3 次次数。窗口秒数取 message 文案而非头 `retry-after: 1`。
    rate_budget_sec = 90.0
    slot_attempt = 0
    while True:
        try:
            return client.messages(payload, token, jwk, installation_id=install,
                                   identity=identity, subject=subject,
                                   conversation_id=conversation,
                                   **(sub_context or {}))
        except client.UpstreamError as exc:
            if exc.kind == "rate_limit" and rate_budget_sec > 1.0:
                delay = min(_retry_delay_of(exc, wait) + 0.5, rate_budget_sec)
                rate_budget_sec -= delay
                logger.info("FreeCode 上游频率限制，%.1fs 后重试（限流预算剩 %.0fs）",
                            delay, rate_budget_sec)
                time.sleep(delay)
                continue
            if exc.kind != "slot_busy" or slot_attempt >= attempts:
                raise
            slot_attempt += 1
            logger.info("FreeCode 槽位占满，%.1fs 后重试（%d/%d）",
                        wait, slot_attempt, attempts)
            time.sleep(wait)
            wait *= 2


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

#: 上游可接受的 conversation id 形态（与引擎的 `ses_<26>` 一致）。
#:
#: ## 为什么必须校验（2026-12-29 实测）
#:
#: 真实客户端发的 `x-freecode-conversation` 是**引擎的 session id**：
#:
#:     ses_1a2b3c4d5e6fZx8Qw3RtYuIpO
#:
#: 而下游（ZCode / OpenAI SDK 等）会带各自风格的会话头
#: （`x-session-id: abc123`、`conversation-id: xyz`、或 UUID 形态的
#: `x-conversation-id`）。**原样透传给上游一律 403 `desktop_client_required`**
#: （2026-12-29 逐条实测：5 种形态 4 种 403，只有不带头 200）。
#:
#: 所以网关必须**先校验**：不合法的直接丢弃，让 `client.conversation_for()`
#: 按对话内容派生一个 `ses_<26>` 形态的稳定 id —— 那才是客户端形态。
#:
#: 合法形态（与引擎 `rK()` 的输出一致）：
#:   `ses_` + 26 个字符（12 hex + 14 base62，字符集 `0-9A-Za-z`）。
#: 也接受客户端自己传的 `msg_...` / 裸 UUID（旧实测矩阵里这两种上游也收），
#: 但**必须**是客户端会发的形状。
_CONVERSATION_ID_CANDIDATES = (
    ("ses_", 30),
    ("msg_", 40),
)


def _valid_conversation_id(text: str) -> bool:
    """下游传来的 conversation id 是否**像客户端会发的**。

    客户端只会发两种：
      * 引擎 session id —— `ses_` + 26 位 `[0-9A-Za-z]`（总长 30）；
      * `msg_<hex-or-dash>`（实测上游也接受，见 `conversation_for` 的矩阵）。

    其余一律视为「不是客户端形态」，丢弃后自己派生。
    """
    value = str(text or "").strip()
    if not value:
        return False
    if value.startswith("ses_"):
        rest = value[4:]
        return len(rest) == 26 and rest.isalnum()
    if value.startswith("msg_"):
        rest = value[4:]
        return 0 < len(rest) <= 100 and all(
            c.isalnum() or c in "_-" for c in rest)
    return False


def _conversation_of(request) -> str:
    """从下游请求头里取会话 id（取不到 / 形态不对 → 返回空串交给 client 派生）。"""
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
        if not text:
            continue
        if _valid_conversation_id(text):
            return text
        # 形态不对：**丢弃**（原样透传会被上游 403 `desktop_client_required`）。
        logger.debug("FreeCode 丢弃非客户端形态的会话头 %s=%r",
                     name, text[:60])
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
    # `reasoning` → Anthropic `thinking`（2026-12-29 修）。
    #
    # 旧实现**完全丢弃** `reasoning`：ZCode 发的 `reasoning: {effort:"medium"}`
    # 到上游变成「没有 thinking」→ 模型不思考 → 表现就是「思考标签没有」。
    #
    # 映射（Anthropic 的硬约束是 budget_tokens ≥ 1024 且 < max_tokens）：
    #   effort low    → budget 1024
    #   effort medium → budget 2048
    #   effort high   → budget 4096
    # max_tokens 不够大时按 `max_tokens // 2` 夹取（仍不足 1024 就不发）。
    thinking = _thinking_of_reasoning(body.get("reasoning"),
                                      converted.get("max_tokens"))
    if thinking:
        converted["thinking"] = thinking
    return converted


#: Responses 的 `reasoning.effort` → Anthropic `thinking.budget_tokens`。
_REASONING_BUDGETS = {
    "minimal": 1024,
    "low": 1024,
    "medium": 2048,
    "high": 4096,
    "xhigh": 8192,
}


def _thinking_of_reasoning(reasoning, max_tokens) -> dict | None:
    """`{"effort": ...}` / 字符串 / 数字 → Anthropic `thinking` 块。

    Anthropic 的约束（与上游实测）：
      * `budget_tokens` 必须是 **≥ 1024**；
      * 必须 **严格小于** `max_tokens`（否则 400）；
      * `type` 只能是 `enabled`。

    拿到不合理的值就返回 None（= 不发这个字段，与不带 thinking 的旧行为一致）。
    """
    if reasoning is None:
        return None
    effort = ""
    if isinstance(reasoning, dict):
        effort = str(reasoning.get("effort") or "").strip().lower()
        if not effort and reasoning.get("max_tokens"):
            try:
                budget = int(reasoning.get("max_tokens") or 0)
            except (TypeError, ValueError):
                budget = 0
            effort = "custom" if budget > 0 else ""
    elif isinstance(reasoning, str):
        effort = reasoning.strip().lower()
    elif isinstance(reasoning, bool):
        effort = "medium" if reasoning else ""
    if not effort:
        return None

    try:
        limit = int(max_tokens or 0)
    except (TypeError, ValueError):
        limit = 0
    bucket = dict(_REASONING_BUDGETS).get(effort)
    if bucket is None and effort == "custom":
        bucket = int((reasoning or {}).get("max_tokens") or 0) \
            if isinstance(reasoning, dict) else 0
    if not bucket or bucket < 1024:
        return None
    # budget 必须严格小于 max_tokens
    if limit > 0 and bucket >= limit:
        bucket = limit - 1
    if bucket < 1024:
        return None
    return {"type": "enabled", "budget_tokens": int(bucket)}


def _anthropic_to_responses(data: dict, model: str) -> dict:
    """Anthropic 消息体 → OpenAI Responses 结构。

    ## 必须支持 tool_use（2026-12-29 修）

    旧实现只挑 `type == "text"` 的 block，**完全丢掉 `tool_use`**。
    后果：非流式 `/v1/responses`（ZCode 走的就是这个入口）拿不到
    `function_call`，表现为「模型不调用工具」。

    Anthropic 的 `tool_use` 与 Responses 的 `function_call` 是一一对应的：

        Anthropic: {"type":"tool_use","id":"toolu_xxx","name":"get_weather",
                    "input":{"city":"北京"}}
        Responses: {"type":"function_call","id":"fc_xxx","call_id":"toolu_xxx",
                    "name":"get_weather","arguments":"{\\"city\\":\\"北京\\"}"}

    `arguments` 是 **JSON 字符串**（不是对象）—— 与流式路径
    `response.function_call_arguments.delta` 拼出来的值一致。
    """
    output: list[dict] = []
    texts: list[str] = []
    reasoning: list[str] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
        elif block.get("type") == "thinking":
            reasoning.append(str(block.get("thinking") or ""))
    # reasoning 项在最前（与官方 Responses 事件顺序一致；流式路径
    # `responses_stream_relay` 同样是 reasoning → message → function_call）。
    if reasoning:
        output.append({
            "type": "reasoning", "id": "rs_%s" % (data.get("id") or ""),
            "summary": [{"type": "summary_text",
                         "text": "".join(reasoning)}],
        })
    if texts:
        output.append({"type": "message", "id": "msg_%s" % (data.get("id") or ""),
                       "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": "".join(texts),
                                    "annotations": []}]})
    # tool_use → function_call（顺序与 upstream 的 content block 一致）
    for block in data.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        tool_id = str(block.get("id") or "")
        raw_input = block.get("input")
        try:
            arguments = json.dumps(raw_input if raw_input is not None else {},
                                   ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            arguments = "{}"
        output.append({
            "type": "function_call",
            "id": "fc_%s" % (tool_id or uuid.uuid4().hex[:16]),
            "call_id": tool_id or ("call_%s" % uuid.uuid4().hex[:16]),
            "name": str(block.get("name") or ""),
            "arguments": arguments,
            "status": "completed",
        })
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


#: 浏览器通道的会话 Cookie 缓存（读本机 Chromium 配置里的 freecode.sh 会话）。
#:
#: 为什么需要这条通道：上游把「桌面端」推理锁在官方客户端上
#: （403 desktop_client_required），但网页端自己还在用同一个
#: `/inference/v1/messages` —— 只是用**会话 Cookie**鉴权
#: （无 Cookie 回 `401 Sign in to continue.`，2026-12-28 实测）。
#: 桌面客户端/浏览器常驻时 Cookie 库是独占的，读不到就退回原逻辑。
_COOKIE_STATE = {"value": "", "at": 0.0}
COOKIE_TTL = 600.0


def _browser_cookie(force: bool = False) -> str:
    """本机可用的 freecode.sh 会话 Cookie（读不到就是空串，不抛）。"""
    now = time.time()
    if not force and _COOKIE_STATE["value"] \
            and now - float(_COOKIE_STATE["at"] or 0) < COOKIE_TTL:
        return str(_COOKIE_STATE["value"])
    value = ""
    try:
        from admin.platform.freecode.core import browser as fc_browser

        found = fc_browser.session_cookie()
        value = str(found.get("cookie") or "")
        if not value:
            logger.debug("FreeCode 没有可用的浏览器会话：%s", found.get("reason"))
    except Exception:  # noqa: BLE001 - 读 Cookie 失败只是没有这条通道
        logger.debug("FreeCode 读取浏览器会话失败", exc_info=True)
    _COOKIE_STATE.update({"value": value, "at": now})
    return value


def _forget_cookie() -> None:
    _COOKIE_STATE.update({"value": "", "at": 0.0})


def _web_prompt_text(payload: dict) -> str:
    """把 Anthropic 请求体压成一段纯文本（网页通道只收 text）。

    带 tools 时 `_attempt` 已经用 `toolbridge.build_prompt()` 构造好并塞进
    `_web_prompt`（含 `<<<RELAY>>>` 协议说明 + 别名表），直接用它。
    """
    prepared = payload.get("_web_prompt")
    if isinstance(prepared, str) and prepared.strip():
        return prepared
    parts: list[str] = []
    system = payload.get("system")
    if isinstance(system, str) and system.strip():
        parts.append(system.strip())
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("text"):
                parts.append(str(block["text"]).strip())
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")
        if isinstance(content, str):
            text = content
        else:
            text = "".join(str(block.get("text") or "")
                           for block in content or []
                           if isinstance(block, dict) and block.get("type") == "text")
        if text.strip():
            parts.append("%s: %s" % (role, text.strip()))
    return "\n\n".join(parts).strip()


def _web_anthropic(result: dict, payload: dict, echoed: str) -> dict:
    """webchat 的结果 → Anthropic Messages 形状（后续再折算成 chat/responses）。

    正文里若有 `<<<RELAY>>>` 指令块，摘出来转成 `tool_use` —— 这样后续的
    `bridge.anthropic_to_openai` 就能把它变成标准的 `tool_calls`。
    """
    usage = result.get("usage") or {}
    alias_to_orig = _alias_map(payload)
    clean, calls = toolbridge.parse_tool_calls(str(result.get("text") or ""),
                                               alias_to_orig)
    content: list[dict] = []
    reasoning = str(result.get("reasoning") or "")
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    if clean:
        content.append({"type": "text", "text": clean})
    for call in calls:
        try:
            args = json.loads(call["function"]["arguments"] or "{}")
        except ValueError:
            args = {}
        content.append({"type": "tool_use", "id": call["id"],
                        "name": call["function"]["name"],
                        "input": args if isinstance(args, dict) else {}})
    if not content:
        content.append({"type": "text", "text": ""})
    return {
        "id": str(result.get("message_id") or ("msg_" + uuid.uuid4().hex)),
        "type": "message", "role": "assistant",
        "model": echoed or str(payload.get("model") or ""),
        "content": content,
        "stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0),
                  "output_tokens": int(usage.get("completion_tokens") or 0)},
    }


def _alias_map(payload: dict) -> dict[str, str]:
    """从 payload 里取「别名 → 原名」表（`_attempt` 构造 prompt 时挂上去的）。"""
    reverse = payload.get("_tool_aliases")
    if isinstance(reverse, dict):
        return {str(k): str(v) for k, v in reverse.items()}
    return {}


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
            cookie = _browser_cookie()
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
                # chat 请求侧思考参数（2026-12-29 补齐，与 responses 对齐）：
                # 显式 `thinking` 对象直接透传；`reasoning` / `reasoning_effort`
                # 走 `_thinking_of_reasoning`（支持字符串档位）。旧实现两者都
                # 静默忽略 → 下游传 reasoning_effort 到上游变成没思考。
                raw_thinking = body.get("thinking")
                if isinstance(raw_thinking, dict) and raw_thinking.get("type"):
                    payload["thinking"] = raw_thinking
                else:
                    thinking = _thinking_of_reasoning(
                        body.get("reasoning")
                        if body.get("reasoning") is not None
                        else body.get("reasoning_effort"),
                        payload.get("max_tokens"))
                    if thinking:
                        payload["thinking"] = thinking
            # 三条路径统一抬 `max_tokens` 下限：上游模型的思考计入这个预算，
            # 调用方传 64 这类小值时会被思考吃光、正文为空（`stop_reason=max_tokens`）。
            # 见 `MIN_MAX_TOKENS` 的实测记录。
            _raise_max_tokens(payload)
            # 网页通道（main v2.0.0 保留）：账号带 web_cookie 时走
            # Cookie + /prompt + WebSocket，工具调用靠纯文本 `<<<RELAY>>>`。
            web_cookie = str(data.get("web_cookie") or "")
            if web_cookie:
                prompt_text, orig_to_alias = toolbridge.build_prompt(payload)
                payload["_web_prompt"] = prompt_text
                payload["_tool_aliases"] = {alias: orig
                                            for orig, alias in orig_to_alias.items()}
                if len(prompt_text) > webchat.MAX_PROMPT_CHARS:
                    logger.warning(
                        "FreeCode 网页通道 prompt 超长（%d > %d），将按段落分片；"
                        "带工具时上下文会被截断", len(prompt_text),
                        webchat.MAX_PROMPT_CHARS)
                if stream:
                    payload["stream"] = True
                    return ("web", payload, account, started, "", {}, "", "",
                            echoed, web_cookie)
                wants_tools = bool(payload.get("tools")) and str(
                    (payload.get("tool_choice") or {}).get("type") or "auto") != "none"
                tries = 3 if wants_tools else 1
                raw = None
                for round_index in range(tries):
                    result = webchat.chat(web_cookie, _web_prompt_text(payload),
                                          model=str(payload.get("model") or "free"))
                    _clean, calls = toolbridge.parse_tool_calls(
                        str(result.get("text") or ""), _alias_map(payload))
                    if calls or round_index + 1 >= tries:
                        raw = _web_anthropic(result, payload, echoed)
                        if wants_tools and not calls:
                            logger.info(
                                "FreeCode 重试 %d 次仍未拿到中继指令，按纯文本返回", tries)
                        break
                    logger.info("FreeCode 第 %d 次没拿到中继指令，重试", round_index + 1)
                shared.note_success(account)
                _ensure_attestation(account, token, jwk, install, identity, subject)
                upstream_signals = raw.pop(client.SIGNALS_KEY, None) or {}
                if kind == "messages":
                    raw["model"] = echoed or str(raw.get("model") or "")
                    out = raw
                elif kind == "responses":
                    out = _anthropic_to_responses(raw, echoed)
                else:
                    out = bridge.anthropic_to_openai(raw, echoed)
                if upstream_signals and isinstance(out, dict):
                    out[client.SIGNALS_KEY] = upstream_signals
                return out, account, started
            if stream:
                payload["stream"] = True
                return ("stream", payload, account, started,
                        token, jwk, install, identity, echoed, subject,
                        conversation, prompt_id, sub_context)
            raw = _messages_with_slot_retry(
                payload, token, jwk, install, identity, subject,
                conversation=conversation, sub_context=sub_context)
            shared.note_success(account)
            _ensure_attestation(account, token, jwk, install, identity, subject)
            # 上游响应信号（request-id / trace-id / should-retry …）挂在一个
            # 特殊键上；协议转换（chat / responses）会把它丢掉，所以转换后
            # **再挂回去**，由 `_forward` 取出并透传给下游 ——
            # 客户端 relay 在非流式也是这么透传的（runtime.mjs @1759074）。
            upstream_signals = raw.pop(client.SIGNALS_KEY, None) or {}
            if kind == "messages":
                raw["model"] = echoed or str(raw.get("model") or "")
                out = raw
            elif kind == "responses":
                out = _anthropic_to_responses(raw, echoed)
            else:
                out = bridge.anthropic_to_openai(raw, echoed)
            if upstream_signals and isinstance(out, dict):
                out[client.SIGNALS_KEY] = upstream_signals
            return out, account, started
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
            # ## `rate_limit`（上游频率限制）处理（2026-12-29 修）
            #
            # 可恢复的限流已在 `_messages_with_slot_retry` 里按真实窗口退避
            # 重试完毕；走到这里的说明超过 90s 退避预算仍在限流，如实把 429
            # 透给调用方（不再记 60s 账号冷却、不再 exclude 换号 → 避免单号池
            # 下一步 `_pick` 返回 None 报 503「没有可用账号」）。
            if exc.kind == "rate_limit":
                last_error = exc
                break
            # `slot_busy` 不进 `note_failure`：它记的是「这个号不能用了」，
            # 而槽位占满只是「这一秒满了」。记进去会让控制台把好号显示成
            # 出错状态，还会叠冷却。`_messages_with_slot_retry` 已经做过
            # 秒级退避，到这一步仍满就如实透出 429，让调用方自己重试。
            # `conversation` 同理：它说的是「这条请求缺会话归属」，
            # 与账号健康无关，记进去同样会把好号标坏。
            if exc.kind == "client":
                # 上游要求官方桌面端。如果这次带的正是浏览器 Cookie，说明
                # 会话可能过期了 —— 清缓存，下一拍重读本机配置。
                _forget_cookie()
                # 判的是**客户端类型**，跟这个号无关。
                # 不冷却、不记错、不换号 —— 换号只会把整个池子白撞一遍。
                shared.note_failure(
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=model, public_platform=PUBLIC,
                    cool_seconds=0, count_error=False)
                last_error = exc
                break
            if exc.kind not in ("slot_busy", "conversation", "waf"):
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
                            "conversation", "desktop_required", "waf"):
                break
            exclude.add(int(account.id or 0))
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("FreeCode 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))
    if last_error is not None:
        if last_error.kind == "client":
            raise shared.PlatformRejected(
                403, last_error.message, kind="client",
                code=client.CLIENT_REQUIRED_CODE,
                headers={"X-MiraiHub-Hint": "desktop-client-required"})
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


# ---------------------------------------------------------------------------
# 设备证明（客户端 rc.2045 的后台流程）
# ---------------------------------------------------------------------------
def _ensure_attestation(account, token: str, jwk: dict, install: str,
                        identity: str, subject: str) -> None:
    """账号跑通之后，确保它的设备证明循环在跑。

    ## 客户端的对应

    客户端在**登录之后**启动证明循环（`vW` 返回的 `(owner, directory) => …`
    由桌面主进程在登录时调用；`current(owner)` 用 `analyticsSubjectMatches`
    判断「还是不是这个用户」）。云端没有「登录」这个时刻 —— 最接近的是
    「这个账号第一次跑通了一次推理」。

    ## 为什么放在这里而不是定时器里

    * 证明循环要**活的凭证**（access token 1 小时过期），定时器里还得现取；
    * 挂在请求路径上，凭证天然是新鲜的（刚 `ensure_token` 过）；
    * `AttestationManager.ensure()` 内部是幂等的（同一 owner 不会重复起线程），
      所以每次请求调一次几乎没有成本。

    ## 为什么失败不影响主流程

    客户端把证明当**后台旁路**：`catch{S="failed"}`，失败只记一条遥测。
    云端同理 —— 这里任何异常都吞掉。
    """
    try:
        if not subject:
            return
        context = attestation.build_context(
            subject, token, jwk, installation_id=install, identity=identity)
        attestation.MANAGER.ensure(str(account.uid or account.id), context)
    except Exception as exc:  # noqa: BLE001 - 证明是旁路，绝不影响推理
        logger.debug("FreeCode 启动设备证明失败（忽略）：%s", exc)


#: 上游错误码 → Anthropic 错误类型。
#:
#: 客户端 relay 的错误体用的是这一套（runtime.mjs @1759200 附近）：
#:
#: ```js
#: type: status3===429 ? "rate_limit_error"
#:     : status3===529 ? "overloaded_error"
#:     : final       ? "invalid_request_error"
#:     :              "api_error"
#: ```
#:
#: `final` 命中的是客户端的 `FINAL` 正则（不可重试的那批错误码）。
_FINAL_ERROR_CODES = frozenset({
    "model_gateway_rejected_request",
    "model_gateway_continuation_unsupported",
    "model_gateway_request_too_large",
    "model_gateway_output_limit",
    "model_gateway_content_refused",
    "model_gateway_authentication_failed",
    "model_gateway_region_unavailable",
    "request_too_large",
    "payload_too_large",
    "client_update_required",
    "account_blocked",
    "vpn_blocked",
    "authentication_required",
    "invalid_session",
    "unauthenticated",
    "device_revoked",
    "device_verification_required",
    "registered_account_required",
    "unsupported_model_route",
    "model_promo_credit_exhausted",
    "model_openai_credit_exhausted",
    "model_budget_exhausted",
    "model_user_daily_budget_exhausted",
    "model_global_daily_budget_exhausted",
    "model_token_budget_exhausted",
    "model_spend_budget_exhausted",
})


def _anthropic_error_type(exc) -> str:
    """上游错误 → Anthropic 错误类型（客户端的映射口径）。"""
    status = int(getattr(exc, "status", 0) or 0)
    code = str(getattr(exc, "code", "") or "")
    if status == 429:
        return "rate_limit_error"
    if status == 529:
        return "overloaded_error"
    if code in _FINAL_ERROR_CODES:
        return "invalid_request_error"
    return "api_error"


class _PrimedStream:
    """把异步生成器的「第一次产出」提前取出来。

    ## 为什么需要它

    ASGI 的响应头（`http.response.start`）一定**先于**响应体发出，所以
    「上游响应头 → 下游响应头」这件事必须在开始迭代 body 之前完成。
    而上游的响应头（准入协议下是「头帧」里的真实响应头）只有在真正跑起来
    读流之后才知道。

    于是：先把生成器 `asend(None)` 预热一次 → 拿到第一个产出 + 上游响应头 →
    再构造 `StreamingResponse` → 迭代时先把预热取到的那个产出吐出去，
    然后接着迭代原生成器。

    预热过程中抛出的异常**不在这里抛**，而是留到迭代时再抛 —— 这样
    「200 + 空流」的老行为不变（错误帧仍由生成器自己产出）。
    """

    __slots__ = ("_gen", "_first", "_error")

    def __init__(self, gen, first=None, error=None) -> None:
        self._gen = gen
        self._first = first
        self._error = error

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._error is not None:
            error, self._error = self._error, None
            raise error
        if self._first is not None:
            item, self._first = self._first, None
            return item
        return await self._gen.__anext__()
async def _web_stream_events(payload: dict, cookie: str, kind: str,
                             echoed: str, model: str):
    """网页通道**真流式**：上游 `delta` 帧一到就转发，不再等整段生成完。

    实测上游每 ~200ms 推一个 `{"type":"delta","part":"text","text":…}`，首帧
    （从 `/prompt` 算起）4~11 秒 —— 那 4~11 秒是云端 agent 注入 ~9.8k tokens
    系统提示的 prefill 成本，绕不过去；能省掉的是「生成完再吐」那一段。

    `part == "reasoning"` 的帧映射成 OpenAI 的 `reasoning_content` /
    Anthropic 的 `thinking_delta`；`free` 模型实测不产生，留通道给别的模型。
    """
    loop = asyncio.get_running_loop()
    fallback_id = "msg_" + uuid.uuid4().hex
    alias_map = _alias_map(payload)
    wants_tools = bool(payload.get("tools")) and str(
        (payload.get("tool_choice") or {}).get("type") or "auto") != "none"
    translator = bridge.AnthropicToOpenAiStream(echoed) if kind == "chat" else None

    def frames(name: str, data: dict):
        """统一出口：Anthropic 事件 → 三种对外协议。"""
        if kind == "messages":
            return [_sse_event(name, data)]
        if kind == "chat":
            return [_sse(chunk) for chunk in translator.feed(name, data)]
        # Responses：只翻译文本增量，reasoning 没有对应的官方事件
        delta = data.get("delta") or {}
        if name == "content_block_delta" and delta.get("type") == "text_delta":
            return [_sse({"type": "response.output_text.delta",
                          "delta": delta.get("text", "")})]
        if name == "message_start":
            return [_sse({"type": "response.created", "response": {
                "id": fallback_id, "object": "response", "status": "in_progress"}})]
        return []

    def opening() -> list:
        """开场帧。**延迟到决定要发内容时才发** —— 重试时客户端不能看到两份开场。"""
        return (frames("message_start", {
                    "type": "message_start", "message": {
                        "id": fallback_id, "type": "message", "role": "assistant",
                        "model": echoed or model,
                        "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": 0, "output_tokens": 0}}})
                + frames("content_block_start", {
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""}}))

    def emit_text(text: str) -> list:
        return frames("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text}})

    # 带工具时上游约 50% 概率不走中继（改说「我无法访问你磁盘」）。这里在
    # **还没往客户端发任何东西之前**先缓冲一段，确认不是拒绝再开始发 ——
    # 判定失败就整轮重来，客户端感知不到。
    tries = 3 if wants_tools else 1
    relay = toolbridge.RelayFilter()
    result: dict = {}
    opened = False
    carried = ""
    reason_parts: list[str] = []

    for round_index in range(tries):
        queue: "asyncio.Queue" = asyncio.Queue()
        box: dict = {}

        def on_delta(chunk: str, part: str, _q=queue) -> None:
            loop.call_soon_threadsafe(_q.put_nowait, (part, chunk))

        def worker(_q=queue, _box=box) -> None:
            try:
                _box["result"] = webchat.chat(
                    cookie, _web_prompt_text(payload),
                    model=str(payload.get("model") or "free"), on_delta=on_delta)
            except BaseException as exc:  # noqa: BLE001 - 原样抛给生成器
                _box["error"] = exc
            finally:
                try:
                    loop.call_soon_threadsafe(_q.put_nowait, None)
                except Exception:  # noqa: BLE001 - 事件循环已关就放弃
                    pass

        task = asyncio.create_task(asyncio.to_thread(worker))
        relay = toolbridge.RelayFilter()
        buffer = ""
        decided = False
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                part, chunk = item
                if part == "reasoning":
                    if not decided:
                        reason_parts.append(chunk)
                        continue
                    if kind == "chat":
                        yield _sse({"choices": [{"index": 0, "delta":
                                                 {"reasoning_content": chunk}}]})
                    else:
                        for piece in frames("content_block_delta", {
                                "type": "content_block_delta", "index": 0,
                                "delta": {"type": "thinking_delta",
                                          "thinking": chunk}}):
                            yield piece
                    continue
                visible = relay.feed(chunk)
                if not visible:
                    continue
                if not decided:
                    buffer += visible
                    # 出现中继块，或正文已经长到不像拒绝 → 定下来开始发
                    if relay.blocks or len(buffer) >= 400:
                        decided = True
                        if not opened:
                            opened = True
                            for piece in opening():
                                yield piece
                        for piece in emit_text(buffer):
                            yield piece
                        buffer = ""
                    continue
                for piece in emit_text(visible):
                    yield piece
        finally:
            try:
                await task
            except Exception:  # noqa: BLE001 - 错误在下面统一抛
                pass

        result = box.get("result") or {}
        if box.get("error") is not None and not result:
            raise box["error"]
        if relay.blocks or decided or not wants_tools or round_index + 1 >= tries:
            break
        reason_parts.clear()
        logger.info("FreeCode 流式第 %d 轮没拿到中继指令（模型这次没走工具），重试",
                    round_index + 1)
    carried = buffer

    usage = result.get("usage") or {}
    input_tokens = int(usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or 0)
    message_id = str(result.get("message_id") or fallback_id)
    text = str(result.get("text") or "")

    # 整轮都没决定（短正文/纯工具调用）→ 现在补开场
    if not opened:
        opened = True
        for piece in opening():
            yield piece
        if carried:
            for piece in emit_text(carried):
                yield piece
            carried = ""
    if reason_parts:
        thought = "".join(reason_parts)
        if kind == "chat":
            yield _sse({"choices": [{"index": 0, "delta":
                                     {"reasoning_content": thought}}]})
        else:
            for piece in frames("content_block_delta", {
                    "type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": thought}}):
                yield piece

    # 收尾前把过滤器里残留的正文吐出去
    tail_text = relay.flush()
    if tail_text:
        for piece in emit_text(tail_text):
            yield piece

    # —— 收尾 ——
    for piece in frames("content_block_stop", {
            "type": "content_block_stop", "index": 0}):
        yield piece

    # 中继块 → 工具调用块（index 从 1 起，0 是正文）
    calls = relay.tool_inputs(alias_map) if relay.blocks else []
    for offset, (name, args) in enumerate(calls, start=1):
        call_id = "toolu_" + uuid.uuid4().hex[:20]
        for piece in frames("content_block_start", {
                "type": "content_block_start", "index": offset,
                "content_block": {"type": "tool_use", "id": call_id,
                                  "name": name, "input": {}}}):
            yield piece
        for piece in frames("content_block_delta", {
                "type": "content_block_delta", "index": offset,
                "delta": {"type": "input_json_delta",
                          "partial_json": json.dumps(args, ensure_ascii=False)}}):
            yield piece
        for piece in frames("content_block_stop", {
                "type": "content_block_stop", "index": offset}):
            yield piece
    for piece in frames("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use" if calls else "end_turn",
                      "stop_sequence": None},
            "usage": {"output_tokens": output_tokens}}):
        yield piece
    for piece in frames("message_stop", {"type": "message_stop"}):
        yield piece
    if kind == "responses":
        yield _sse({"type": "response.completed", "response": {
            "id": message_id, "object": "response", "status": "completed",
            "output_text": text,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}}})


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
    # 网页通道（main v2.0.0 保留）：prepared[0] == "web"，cookie 在末尾。
    web_cookie = ""
    if prepared and prepared[0] == "web":
        web_cookie = str(prepared[-1] if prepared else "")
    if web_cookie:
        async def web_generator():
            async for piece in _web_stream_events(payload, web_cookie, kind,
                                                  echoed, model):
                yield piece
            try:
                shared.release(account)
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
                request=request, started=started, error="", body=body)
            db.close()
        return StreamingResponse(
            web_generator(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    # 设备证明：流式路径也起（客户端是登录即起，与流式无关）。
    _ensure_attestation(account, token, jwk, install, identity, subject)

    # `state` 提到 `generator()` 外面：响应头要在**发出第一个字节之前**就定下来，
    # 而上游响应头只有真正跑起来读流之后才知道（准入协议下真实响应头在
    # 「头帧」里）。所以下面会先把生成器「预热」一次，拿到头再构造响应。
    state = {"token": token, "jwk": jwk, "install": install,
             "identity": identity, "subject": subject,
             "conversation": conversation, "prompt_id": prompt_id,
             "sub_context": sub_context,
             "emitted": 0,
             # 上游响应头（准入协议下真实响应头在「头帧」里，读到才知道）。
             # 客户端 relay 在流式也会把三个信号头透传给下游，这里同样。
             "meta": {}}

    async def generator():
        error = ""
        # chat 与 responses 都需要「Anthropic 事件 → OpenAI chunk」这层翻译：
        #   * chat     直接用 chunk 拼 OpenAI SSE；
        #   * responses 交给 protocol_bridge.responses_stream_relay 再翻成
        #              完整合规的 Responses 事件流（见下方说明）。
        translator = (bridge.AnthropicToOpenAiStream(echoed)
                      if kind in ("chat", "responses") else None)
        state["terminal_seen"] = False
        state["message_stopped"] = False
        state["saw_finish_chunk"] = False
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
            #   rate_limit  → 最多 2 次，按上游 `retry_after` 退避（封顶 20s）
            #                 2026-12-29 补：上游把「请求太频繁」报成 kind=rate_limit
            #                 而不是 slot_busy，旧预算里没有它 → 撞上一次就立即
            #                 往流里发 response.failed，客户端直接断流（真机复现）。
            #   auth        → 最多 1 次（强制续签）
            #   conversation→ 最多 1 次（补头）
            # 总尝试次数上限同时兜住，防极端情况下无限重连。
            budget = {"slot_busy": 3, "rate_limit": 2, "auth": 1,
                      "conversation": 1, "waf": 2}
            wait = _SLOT_BUSY_RETRY[1]
            for _attempt in range(len(budget) * 2 + 2):
                try:
                    async for name, data in client.stream_messages(
                            payload, state["token"], state["jwk"],
                            installation_id=state["install"],
                            identity=state["identity"],
                            cookie=state.get("cookie") or "",
                            subject=state["subject"],
                            conversation_id=state["conversation"],
                            meta=state["meta"],
                            **(state.get("sub_context") or {})):
                        state["emitted"] += 1
                        if name == "message_start":
                            usage.update(((data or {}).get("message") or {})
                                         .get("usage") or {})
                        elif name == "message_delta":
                            usage.update((data or {}).get("usage") or {})
                        elif name in ("message_stop", "done"):
                            state["terminal_seen"] = True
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
                                if any(c.get("finish_reason")
                                       for c in chunk.get("choices") or []):
                                    state["saw_finish_chunk"] = True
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
                                if any(c.get("finish_reason")
                                       for c in chunk.get("choices") or []):
                                    state["saw_finish_chunk"] = True
                                yield _sse(chunk)
                    break
                except client.UpstreamError as exc:
                    # ## 429 `rate_limit`（"You are sending requests faster…"）：
                    # 请求在准入阶段被拒、还没吐任何字节 → 按上游给的 `retry_after`
                    # 等一会儿重连，客户端完全无感。已经吐了字节则不重连（防重复）。
                    if exc.kind == "rate_limit" and budget["rate_limit"] > 0 \
                            and not state["emitted"]:
                        # 2026-12-29 二轮修：窗口常是 30~53s，单次封顶 75s、
                        # 累计预算 150s，按上游文案真实秒数等够再重连 ——
                        # 旧版封顶 20s，每次提前 10~30s 撞窗，三次全失败。
                        budget["rate_limit"] -= 1
                        delay = _retry_delay_of(exc, wait) + 0.5
                        budget_left = float(state.get("rate_budget_sec")
                                            or _RATE_RETRY_TOTAL_BUDGET)
                        delay = min(delay, 75.0, budget_left)
                        if delay < 0.5:
                            raise
                        state["rate_budget_sec"] = budget_left - delay
                        logger.info(
                            "FreeCode 流式触发频率限制，%.1fs 后重连（剩 %d 次，"
                            "累计剩余预算 %.0fs）acc=%s",
                            delay, budget["rate_limit"],
                            state["rate_budget_sec"], account.id)
                        await asyncio.sleep(delay)
                        wait = min(wait * 2, 12.0)
                        continue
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
                    # Cloudflare WAF 边缘拦截（`Sorry, you have been blocked`）：
                    # 2026-12-28 实测 3/3 次 403 全落在 cf-ray ...-SEA 边缘，
                    # 而 8/8 次 ...-LAX / AMS 请求均 0 拦截。复用 keep-alive
                    # 连接会继续命中同一边缘（23:00:51 与 23:00:54 两次 SEA），
                    # 故关掉连接池强制重解析 DNS + 新 TLS，让 Anycast 重新选路。
                    # 与凭据无关，不续签、不冷却账号；最多换边重连 2 次。
                    if exc.kind == "waf" and budget["waf"] > 0 and not state["emitted"]:
                        budget["waf"] -= 1
                        client.close_pool()
                        logger.info("FreeCode Cloudflare 拦截，重建连接 1.5s 后重连 acc=%s",
                                    account.id)
                        await asyncio.sleep(1.5)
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
            # ## 流正常收尾（2026-12-29 修）
            #
            # 1. `translator.finish()` 此前从未被调用 —— `bridge.py` 里专门
            #    写了它兜底「上游没发 message_stop / finish_reason 就断了」，
            #    结果 chat 流少一个带 `finish_reason` 的终止 chunk，而
            #    responses 流会被外层 relay 默认当成 `finish="stop"` 发
            #    `response.completed`（上游其实中途断流，客户端却以为正常结束）。
            # 2. 没收到 `message_stop` 的流是**被截断的流**：chat 补一个
            #    `length` 收尾 chunk（诚实标 truncated 而非正常 stop），
            #    responses 则注入 finish_reason="length"，让外层 relay 发
            #    `response.incomplete` 而不是假 `response.completed`。
            if translator is not None and not state["saw_finish_chunk"]:
                if not state["terminal_seen"]:
                    translator.finish_reason = "length"
                    logger.warning(
                        "FreeCode 流在未收到 message_stop 的情况下结束，"
                        "按截断收尾 acc=%s kind=%s emitted=%d",
                        account.id, kind, state["emitted"])
                for chunk in translator.finish():
                    yield _sse(chunk)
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
            if kind == "messages":
                # ## Anthropic 原样透传路径也要发错误帧（2026-12-29 对齐客户端）
                #
                # 客户端 relay 在流内失败时写的是：
                #
                # ```js
                # outgoing.end(`event: error
                # data: ${JSON.stringify({type:"error",error,incident_id:incident})}
                # `)
                # ```
                #
                # 旧实现只写日志 —— 下游收到的是「200 + 空流」，看起来像
                # 「模型正常结束但没内容」，比明确报错更难排查。
                yield _sse_event("error", {
                    "type": "error",
                    "error": {
                        "type": _anthropic_error_type(exc),
                        "message": exc.message or "上游失败",
                        **({"code": exc.code} if exc.code else {}),
                    },
                })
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

    # ## 预热：把上游请求发出去、读到响应头，再构造响应
    #
    # 客户端 relay 在**流式与非流式**都会把上游的三个信号头原样透传给下游：
    #
    # ```js
    # const replyHeaders = {"content-type": ..., "cache-control": "no-store"};
    # for(const name of ["x-freecode-trace-id", "x-freecode-request-id", "x-should-retry"]){
    #   const value = response.headers.get(name);
    #   if(value) replyHeaders[name] = value;
    # }
    # outgoing.writeHead(response.status, replyHeaders);
    # ```
    #
    # 而准入协议下「真实响应头」在**头帧**里（不在 HTTP 响应头上），
    # 所以必须先读到头帧才知道这三个头。响应头必须在**发出第一个字节之前**
    # 定下来（ASGI 的 `http.response.start` 先于 body），因此这里先把
    # 生成器预热一次：拿到第一个产出（以及上游响应头），再构造响应。
    #
    # 预热失败（异常）不直接抛 —— 把它存下来，在迭代 body 时再抛，
    # 这样「200 + 空流」的老行为不变（错误帧仍由生成器自己产出）。
    gen = generator()
    first_piece = None
    prime_error = None
    try:
        first_piece = await gen.asend(None)
    except StopAsyncIteration:
        first_piece = None
    except Exception as exc:  # noqa: BLE001 - 延后到迭代时再抛
        prime_error = exc
    extra_headers = signals.passthrough(state["meta"].get("headers") or {})
    response_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    response_headers.update(extra_headers)
    body_iterator = _PrimedStream(gen, first_piece, prime_error)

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
            body_iterator, media_type="text/event-stream",
            headers=response_headers)
        relayed = protocol_bridge.responses_stream_relay(
            inner, echoed or model, prefix="freecode")
        # `responses_stream_relay` 自己造响应头，这里把信号头补上去
        # （它不接 headers 参数，直接改 raw_headers 最省事）。
        for key, value in extra_headers.items():
            relayed.raw_headers.append(
                (str(key).encode("latin-1"), str(value).encode("latin-1")))
        return relayed

    return StreamingResponse(
        body_iterator, media_type="text/event-stream",
        headers=response_headers)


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
