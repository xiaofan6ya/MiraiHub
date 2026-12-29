"""设备证明 —— 复刻客户端 rc.2045 的 `trackDeviceAttestation`（runtime.mjs @127611）。

## 客户端在干什么

桌面端登录后，会**后台**跑一条设备证明链：

```js
function vW({current, record, exchange, probe=Aye, delay=5e3, timeout=45e3, pollMs=6e5}){
  let c;                                    // 单例：同一时刻只有一个 owner
  async function l(d){                      // 跑一轮
    let {owner:p, directory:f, controller:m} = d;
    let y = () => !m.signal.aborted && e(p);          // 还是当前用户吗
    if(!y()) return;
    let g = () => ({subject:p, signal:...});
    let {checkId:h} = await n("poll",{},g());          // ① 向上游要一个检查
    if(!h || !y()) return;
    let v = (E,_) => n(E, E==="challenge" ? {..._, checkId:h} : _, {subject:p, signal:w});
    t(p,"started");
    let S;
    try{ S = await Promise.race([r(f,w,v), timeout]) } // ② 本地硬件证明
    catch{ S="failed" }
    if(y() && (Tye.has(S)||(S="failed"), t(p,S),                          // ③ 记录
              !["rsa","ecc","installation_verified"].includes(S))){
      let E = ["permission_denied","no_device","unavailable"].includes(S) ? "unavailable"
            : S==="timeout" ? "timeout" : "failure";
      await n("result",{checkId:h,outcome:E},g());                        // ④ 上报失败
    }
  }
  ...
  return (d,p) => {                          // (owner, directory) → 启动
    c?.owner!==d && (clearTimeout(c?.timer), c?.controller.abort(),
                     c={owner:d,directory:p,controller:new AbortController}, u(c,o));
  };
}
```

接线（runtime.mjs @1737815）：

```js
var IIt = vW({
  exchange: Rn.deviceProof,                                  // = /v1/alpha/device-attestation/*
  current: e => Rn.analyticsSubjectMatches(e),
  record: (e,t) => ji.record({event_name:"desktop_device_coverage", ...,
                               device_outcome:t}, e)          // → 遥测
});
```

## 本地 probe 是什么

`probe` = `Aye`（runtime.mjs @127050）：

* **macOS** —— `app-attest.node` + `device-apple.cjs` 的 `checkSignedApp`（Apple App Attest）；
* **其它平台** —— 起一个 worker_thread 跑 `device-tpm.mjs`（TPM 2.0）。

`device-tpm.mjs` 的 Linux 路径（`Jt`）：

```js
if(t !== "linux") return null;
try{ S = await open("/dev/tpmrm0", O_RDWR|O_NONBLOCK|O_NOFOLLOW); ... }
catch(m){
  (m.code==="EACCES"||m.code==="EPERM") && e?.("permission_denied"),
  m.code==="ENOENT" && e?.("no_device"),
  null
}
```

拿不到 TPM 传输 → probe 返回 `"unavailable"`；但如果 `onUnavailable` 报了更具体的
原因，最后一行会**优先报那个更具体的**：

```js
nt.postMessage(xt==="unavailable" && rt ? rt : xt);
```

## 云端怎么做才算「忠实」

云端跑在 **Linux 容器**里：

* `/dev/tpmrm0` **不存在** → 状态 = **`no_device`** —— 这与「客户端跑在一台没有
  TPM 的 Linux 机器上」**完全一致**（不是 `unavailable`）；
* 于是流程是 `poll` → probe=`no_device` → `result{outcome:"unavailable"}`。

**不伪造硬件证明**：客户端在无 TPM 的机器上也做不到 challenge/verify（它没有
TPM 就没有能签 challenge 的密钥），只会如实上报 `unavailable`。云端照做。

> 完整实现 TPM 2.0 的 `ACTIVATE_CREDENTIAL` 需要一整套 TPM 命令栈，容器里
> 既没有设备也没有必要 —— 客户端自己在这台机器上的结果也是 `no_device`。

## 遥测

客户端把证明结果记进遥测事件 `desktop_device_coverage`：

```js
{event_name:"desktop_device_coverage", occurred_at, client_version,
 platform, device_outcome}
```

遥测批次体（`Ahe` 的 drain）：

```js
{schema_version:1, batch_id:uuid, events:[
  {schema_version:1, event_id:uuid, install_id, ...event}
]}
```
"""
from __future__ import annotations

import errno
import logging
import os
import platform
import threading
import time
import uuid

logger = logging.getLogger("admin.platform.freecode.client")

#: 客户端的状态集合（`Tye`，runtime.mjs @126585，共 25 个）。
OUTCOMES = frozenset({
    "rsa", "ecc", "unavailable", "permission_denied", "no_device",
    "activation_failed", "invalid_proof", "changed_key", "invalid_evidence",
    "invalid_ak", "unsupported_ek", "invalid_certificate", "untrusted_ek",
    "trust_unavailable", "crypto_unavailable", "installation_verified",
    "invalid_key", "support", "storage", "key", "enrollment", "verification",
    "assertion", "timeout", "failed",
})

#: 客户端认为「证明成功」的三个状态 —— 这三种**不**上报 result。
SUCCESS_OUTCOMES = ("rsa", "ecc", "installation_verified")

#: `result` 的 outcome 取值（客户端 `vW` 的映射）。
RESULT_OUTCOMES = ("unavailable", "timeout", "failure")

#: 客户端的本地探测设备路径（`device-tpm.mjs` 的 `Xt`）。
TPM_DEVICE = "/dev/tpmrm0"

#: 首轮延迟（客户端 `delay=5e3`）。
DELAY_SECONDS = 5.0

#: 两轮之间的间隔（客户端 `pollMs=6e5` = 10 分钟）。
POLL_SECONDS = 600.0

#: 单轮证明的超时（客户端 `timeout=45e3`）。
TIMEOUT_SECONDS = 45.0


def probe_device() -> str:
    """本地设备探测 —— 复刻客户端 `device-tpm.mjs` 的 Linux 路径。

    返回客户端的状态集合里的一个值。

    * 非 Linux → `"unavailable"`（客户端在非 linux 走 `jt()`，直接 null）；
    * `/dev/tpmrm0` 不存在 → `"no_device"`；
    * 存在但没权限 → `"permission_denied"`；
    * 存在 → 设备在，但容器里没有 TPM 2.0 命令栈，无法完成 challenge/verify
      → 如实报 `"unavailable"`（与客户端在「有传输但证明跑不通」时一致）。
    """
    if platform.system().lower() != "linux":
        return "unavailable"
    flags = os.O_RDWR | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(TPM_DEVICE, flags)
    except OSError as exc:
        code = getattr(exc, "errno", None)
        if code == errno.ENOENT:
            return "no_device"
        if code in (errno.EACCES, errno.EPERM):
            return "permission_denied"
        return "unavailable"
    try:
        return "unavailable"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def result_outcome(outcome: str) -> str:
    """客户端的结果映射（`vW` 里那段三元）。

    ```
    ["permission_denied","no_device","unavailable"] → "unavailable"
    "timeout"                                       → "timeout"
    其它                                             → "failure"
    ```
    """
    if outcome in ("permission_denied", "no_device", "unavailable"):
        return "unavailable"
    if outcome == "timeout":
        return "timeout"
    return "failure"


class AttestationManager:
    """设备证明循环 —— 复刻客户端的 `vW`（trackDeviceAttestation）。

    ## 与客户端的对应

    | 客户端 | 这里 |
    |---|---|
    | `current(owner)` —— 还是当前登录用户吗 | `current` 回调 |
    | `exchange(action, body, {subject})` | `exchange` 回调（默认走 `client.device_attestation`） |
    | `record(owner, outcome)` —— 记遥测 | `record` 回调（默认发 `desktop_device_coverage`） |
    | `probe(directory, signal, exchange)` | `probe` 回调（默认 `probe_device()`） |
    | `delay=5e3` / `pollMs=6e5` / `timeout=45e3` | 同名参数 |

    ## 线程模型

    客户端是**单例**（同一时刻只有一个 owner），切 owner 时中止上一轮。
    这里照做：一个 daemon 线程负责当前 owner 的循环；`ensure()` 在 owner 变化时
    重启循环。

    ## 关停

    `stop()` 会中止当前循环（进程退出时由 `close_pool()` 之类的收尾调用）。
    """

    def __init__(self, *, delay: float = DELAY_SECONDS,
                 poll_seconds: float = POLL_SECONDS,
                 timeout: float = TIMEOUT_SECONDS,
                 probe=None, exchange=None, record=None,
                 current=None) -> None:
        self._delay = float(delay)
        self._poll = float(poll_seconds)
        self._timeout = float(timeout)
        self._probe = probe or probe_device
        self._exchange = exchange
        self._record = record
        self._current = current
        self._lock = threading.Lock()
        self._owner = ""
        self._timer = None
        self._stop = threading.Event()
        self._last: dict[str, float] = {}

    # -- 对外 -------------------------------------------------------------
    def ensure(self, owner: str, context: dict) -> None:
        """确保该 owner 的证明循环在跑（owner 变化时重启）。

        `context` 里要有：`subject` / `access_token` / `dpop_jwk` /
        `installation_id` / `identity`。凭证**每轮现取**（access token 1 小时
        就过期），所以 `context` 也可以是「取凭证的函数」。
        """
        owner = str(owner or "")
        if not owner:
            return
        with self._lock:
            if self._owner == owner and self._timer is not None:
                return
            self._owner = owner
            self._stop.clear()
            self._timer = threading.Thread(
                target=self._loop, args=(owner, context),
                name="freecode-attestation", daemon=True)
            self._timer.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._owner = ""
            self._timer = None

    def last_outcome(self, owner: str = "") -> str:
        """最近一次结果（仅供自检/日志）。"""
        return self._last.get(str(owner or self._owner), "")

    # -- 内部 -------------------------------------------------------------
    def _loop(self, owner: str, context) -> None:
        try:
            while not self._stop.wait(self._delay):
                try:
                    self.run_once(owner, context)
                except Exception as exc:  # noqa: BLE001 - 证明失败不影响主流程
                    logger.debug("FreeCode 设备证明轮次失败（忽略）：%s", exc)
                if self._stop.wait(self._poll):
                    return
        finally:
            logger.debug("FreeCode 设备证明循环结束 owner=%s", owner)

    def run_once(self, owner: str, context) -> str:
        """跑一轮证明，返回客户端口径的状态。

        流程严格照客户端：
          1. `poll` → `checkId`
          2. 本地 probe
          3. 记录结果（遥测）
          4. 非成功状态 → `result{checkId, outcome}`
        """
        ctx = self._resolve(context)
        subject = str(ctx.get("subject") or "")
        if not subject:
            return "failed"
        exchange = self._exchange or self._default_exchange
        check = exchange("poll", {}, ctx)
        check_id = str((check or {}).get("checkId") or "")
        if not check_id:
            # 上游回 `{"checkId": null}` = 当前这台设备**不需要**证明
            # （客户端也是 `if(!h||!y())return;` 直接结束，不算失败）。
            logger.info("FreeCode 设备证明：上游暂不要求（checkId=null），本轮跳过")
            return "failed"
        outcome = self._probe()
        if outcome not in OUTCOMES:
            outcome = "failed"
        self._last[owner] = outcome
        logger.info("FreeCode 设备证明：owner=%s outcome=%s", owner, outcome)
        self._record_outcome(subject, outcome, ctx)
        if outcome not in SUCCESS_OUTCOMES:
            exchange("result", {"checkId": check_id,
                                "outcome": result_outcome(outcome)}, ctx)
        return outcome

    def _resolve(self, context):
        """`context` 可以是 dict，也可以是「返回 dict 的函数」（凭证会过期）。"""
        if callable(context):
            try:
                context = context()
            except Exception as exc:  # noqa: BLE001
                logger.debug("FreeCode 取设备证明凭证失败：%s", exc)
                return {}
        return context if isinstance(context, dict) else {}

    def _record_outcome(self, subject: str, outcome: str, ctx: dict) -> None:
        if self._record is not None:
            try:
                self._record(subject, outcome, ctx)
                return
            except Exception as exc:  # noqa: BLE001
                logger.debug("FreeCode 设备证明结果记录失败（忽略）：%s", exc)
        self._default_record(subject, outcome, ctx)

    def _default_exchange(self, action: str, body: dict, ctx: dict) -> dict:
        from . import client

        return client.device_attestation(
            action, body, str(ctx.get("access_token") or ""),
            ctx.get("dpop_jwk") or {}, subject=str(ctx.get("subject") or ""),
            installation_id=str(ctx.get("installation_id") or ""),
            identity=str(ctx.get("identity") or ""))

    def _default_record(self, subject: str, outcome: str, ctx: dict) -> None:
        """遥测 `desktop_device_coverage`（客户端 `record` 的形状）。"""
        from . import client, endpoints

        try:
            event = {
                "schema_version": 1,
                "event_id": str(uuid.uuid4()),
                "install_id": str(ctx.get("installation_id") or ""),
                "event_name": "desktop_device_coverage",
                "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                             time.gmtime()),
                "client_version": endpoints.client_version(),
                "platform": platform.system().lower(),
                "device_outcome": outcome,
            }
            client.telemetry_batch(
                [event], str(ctx.get("access_token") or ""),
                ctx.get("dpop_jwk") or {}, subject=subject,
                installation_id=str(ctx.get("installation_id") or ""),
                identity=str(ctx.get("identity") or ""))
        except Exception as exc:  # noqa: BLE001 - 遥测失败不影响主流程
            logger.debug("FreeCode 设备证明遥测失败（忽略）：%s", exc)


#: 进程级管理器
MANAGER = AttestationManager()


def build_context(subject: str, access_token: str, dpop_jwk: dict, *,
                  installation_id: str = "", identity: str = "") -> dict:
    """组装一轮证明要用的上下文。"""
    return {"subject": str(subject or ""),
            "access_token": str(access_token or ""),
            "dpop_jwk": dpop_jwk or {},
            "installation_id": str(installation_id or ""),
            "identity": str(identity or "")}
