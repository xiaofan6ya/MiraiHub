r"""account-turn 租约 —— 复刻客户端 `trackAccountTurns`（runtime.mjs 44.9.3）。

## 客户端在干什么

桌面端「1 主 + N 子」并发时，上游按**账号槽位（slot）**限流。客户端为每个
「turn」向上游申领一个槽位，并**在请求里报上这个槽位号**，上游才知道
「这几路是同一个客户端的并发，不是多台设备」。

客户端的实现（`runtime.mjs` @1737605 `trackAccountTurns`）：

```js
function trackAccountTurns(auth, expectedUserId, activeModelRequest, {renewMs, lastUser, warn}){
  const active = new Map;      // turn -> run
  const retired = new Map;     // turn -> 过期时刻
  ...
  async function send(run, action){
    const reply = await auth.request("/api/workspace/account-slots/turn",{
      method:"POST", body:{turn:run.slot, action}, expectedUserId,
      signal:AbortSignal.timeout(5e3), headers:{"x-freecode-surface":"desktop"}});
    if(action==="release") return await reply.body?.cancel();
    const receipt = await reply.json();
    if(receipt?.active===false && ...){ run.hide?.(); run.inactive=true; }
  }

  function touch(run){
    clearTimeout(run.timer);
    run.timer = setTimeout(()=>remove(run), 2*renewMs).unref();
  }

  return {
    owns(turn, session){ ... },
    canCompact(turn, session){ ... },
    async beginCompacted(turn, session, request, [started, restart]){ ... },
    begin(turn, session, request, identity){
      const current = active.get(turn);
      const run = current ?? {turn, session, slot:turn, inFlight:0};
      // marker = /^(\d{13}):(msg_[\w-]{1,96})(?::(\d{13}))?$/
      ...
      const step = new AbortController;
      run.step?.abort(ended());
      run.step = step;
      request.dispatchSignal = step.signal;
      run.inFlight++;
      active.set(turn, run);
      touch(run);
      const admitted = ... ;
      return {admitted, slot:run.slot, finish(){ run.inFlight-- }};
    },
    notify, releaseAll
  };
}
```

relay 段（@1754122）：

```js
const step = compacted ? await turns.beginCompacted(...) : turns.begin(...);
admitted = step.admitted;
releaseModelRequest = step.finish;
headers2[accountTurns.header] = step.slot;   // ← 发的是 slot
if(compaction) headers2[accountTurns.kindHeader] = "compaction";
```

## 关键：slot 从哪来

`slot` 的初值 = **turn 本身**（下游给的 id）。也就是说，客户端**第一次**
用某个 turn 时，slot 就是那个 turn id（引擎生成的 `crypto.randomUUID()`，
所以是 UUID v4 形态）。

只有在「重启 / compacted」场景下，slot 才会被改写成**上一个活跃 turn 的
slot**：

```js
if(old){ ... run.slot = old.slot; retire(old.turn); remove(old); }
```

所以：**首次请求发的 slot = 引擎的 turn id（UUID v4）**。

## 云端怎么做

云关没有「下游引擎」，所以 turn id 得自己生成。但**不能随机造** ——
上游会校验它是不是自己签发的槽位。

实测（2026-12-28）：
  - `POST /api/workspace/account-slots/turn` `{"turn": <uuid4>, "action": "renew"}`
    → **200** `{"active":false}`
  - `action=release` → **200** `{"active":false}`
  - 带 `x-freecode-account-turn: <uuid4>` 的推理请求 → **200 正常**

也就是说：**上游接受任意 UUID v4 形态的 turn id**，不需要预先申领
（`action=renew` 拿到 `active:false` 表示「这个 turn 当前没有活跃租约」，
但不影响推理本身）。

因此云端的做法：
  * 为每个并发请求生成一个 **UUID v4** 形态的 turn id（与引擎一致）；
  * 用它做 `x-freecode-account-turn`；
  * 请求结束后调 `action=release` 释放（与客户端的 release 语义一致）。

⚠️ 客户端的 turn id 是**按 session 复用**的（同一会话的多次请求共用一个
turn），而云端每个请求一个 —— 这是**有意的差异**：云端没有「会话内的
turn 生命周期」概念（下游不提供 turn id），而上游对 turn 的语义是
「一次占槽」。每次一个新 turn 更接近「独立占槽」的语义，也不会出现
「同一 turn 并发占用」被上游判为异常。
"""
from __future__ import annotations

import logging
import threading
import time
import uuid

logger = logging.getLogger("admin.platform.freecode.client")

#: 客户端 `accountTurnRenewMs = 45e3`（45 秒）
RENEW_MS = 45_000

#: 客户端 `touch()` 设的定时器是 `2 * renewMs`
TIMEOUT_MS = 2 * RENEW_MS

#: 客户端给 `/api/workspace/account-slots/turn` 的请求超时
TURN_TIMEOUT = 5.0

#: 客户端 `isAccountTurn` 的校验：必须是 UUID v4
#: /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/
_ACCOUNT_TURN_RE = __import__("re").compile(
    r"^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$")


def new_turn_id() -> str:
    """生成一个 turn id —— 形态与客户端的引擎 turn 一致（UUID v4）。"""
    return str(uuid.uuid4())


def is_account_turn(value: str) -> bool:
    """校验 turn id 形态（客户端 `isAccountTurn`）。"""
    return bool(_ACCOUNT_TURN_RE.match(str(value or "")))


class TurnLease:
    """一个 turn 的槽位租约。

    客户端的 `trackAccountTurns` 是「按 session 管理一组 turn」的复杂状态机；
    云端没有下游 session，所以只需要**单 turn** 的生命周期：
    申领 → 使用 →（续租）→ 释放。
    """

    __slots__ = ("turn", "slot", "created_at", "_released", "_renewed_at",
                 "access_token", "dpop_jwk", "installation_id", "identity")

    def __init__(self, turn: str = "", *, access_token: str = "",
                 dpop_jwk: dict | None = None, installation_id: str = "",
                 identity: str = "") -> None:
        self.turn = turn or new_turn_id()
        #: 发往上游的 slot。客户端的初值 = turn 本身。
        self.slot = self.turn
        self.created_at = 0.0
        self._released = False
        self._renewed_at = time.time()
        #: 续租要用**同一份凭证**（客户端的 renew 也是同一个 token 发的）。
        self.access_token = access_token
        self.dpop_jwk = dpop_jwk or {}
        self.installation_id = installation_id
        self.identity = identity

    def release(self) -> None:
        self._released = True

    @property
    def released(self) -> bool:
        return self._released

    def due_for_renew(self, now: float | None = None) -> bool:
        """是否到了续租时间（客户端 `touch()` 的节奏是 45s）。"""
        if self._released or not self.access_token:
            return False
        current = time.time() if now is None else now
        return (current - self._renewed_at) * 1000.0 >= RENEW_MS

    def mark_renewed(self) -> None:
        self._renewed_at = time.time()


class TurnManager:
    """管理当前进程内活跃的 turn 租约。

    客户端在 `relay` 关闭时调 `releaseAll()` 释放全部；云端在进程退出 /
    连接池关闭时同样需要。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, TurnLease] = {}

    def acquire(self, *, access_token: str = "", dpop_jwk: dict | None = None,
                installation_id: str = "", identity: str = "") -> TurnLease:
        """申领一个 turn 租约。"""
        lease = TurnLease(access_token=access_token, dpop_jwk=dpop_jwk,
                          installation_id=installation_id, identity=identity)
        with self._lock:
            self._active[lease.turn] = lease
        return lease

    def release(self, lease: TurnLease) -> None:
        """释放一个租约（本地记账）。"""
        if lease is None:
            return
        lease.release()
        with self._lock:
            self._active.pop(lease.turn, None)

    def release_all(self) -> list:
        """释放全部（返回被释放的 turn id 列表）。"""
        with self._lock:
            turns = list(self._active.keys())
            self._active.clear()
        return turns

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def due_for_renew(self) -> list:
        """取出到期的租约（需要续租的）。"""
        now = time.time()
        with self._lock:
            return [lease for lease in self._active.values()
                    if lease.due_for_renew(now)]


#: 进程级管理器
MANAGER = TurnManager()


# ---------------------------------------------------------------------------
# 续租心跳（客户端 `action=renew`）
# ---------------------------------------------------------------------------
#: 续租回调（由 `client.py` 注册，避免 turns → client 的循环导入）。
_RENEW_CALLBACK = None
_RENEW_THREAD = None
_RENEW_LOCK = threading.Lock()


def set_renew_callback(callback) -> None:
    """注册续租回调（`callback(lease) -> bool`）。"""
    global _RENEW_CALLBACK
    _RENEW_CALLBACK = callback


def _renew_loop() -> None:
    while True:
        time.sleep(RENEW_MS / 1000.0)
        callback = _RENEW_CALLBACK
        if callback is None:
            continue
        try:
            for lease in MANAGER.due_for_renew():
                try:
                    callback(lease)
                    lease.mark_renewed()
                except Exception as exc:  # noqa: BLE001 - 续租失败不影响主流程
                    logger.debug("FreeCode 槽位续租失败（忽略）：%s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("FreeCode 续租心跳异常（忽略）：%s", exc)


def ensure_renewer() -> None:
    """确保续租心跳线程已启动（幂等）。"""
    global _RENEW_THREAD
    if _RENEW_THREAD is not None:
        return
    with _RENEW_LOCK:
        if _RENEW_THREAD is not None:
            return
        thread = threading.Thread(target=_renew_loop, name="freecode-turn-renew",
                                  daemon=True)
        thread.start()
        _RENEW_THREAD = thread
