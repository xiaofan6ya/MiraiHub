"""平台可用性闸门 —— **后台任务侧**的唯一判定口。

## 为什么需要这个模块

数据面（`dispatch.py`）早就把「禁用」当硬约束：选路、重放、改道每个分支都要过
一遍 `_disabled_platforms()`。可**后台面**是散着写的，各看各的：

* 定时任务只看 `SystemSetting["gateway:disabled"]`（`scheduler._platform_disabled`）；
* 平台装配只看 `platform_plugins.enabled`（`loader.load_platforms`）；
* 启动钩子（星驰奖励补跑 / 余额维护 / 健康看门狗）只看平台自己的 `switch`；
* `post_login.resume()` 一个都不看 —— 重启就把**所有** active 号排队刷一遍；
* `ban_recheck` 的跨平台复核会去探测非 WorkBuddy 平台的停用号。

于是线上表现是：某个平台已经在后台禁用、甚至插件包早就卸载了，它的签到 /
保活 / 余额刷新 / 真实模型探测照样按时打上游；失败一次记一条 ERROR + 堆栈，
重启时再把几十个号扫一遍。日志被这些「注定失败」的调用淹没，真正的问题反而
看不见。

这里把三类状态合成一个判定，调用方只问一句话：

1. **网关禁用**：`SystemSetting["gateway:disabled"]`（后台「禁用」开关）
2. **插件停用**：`platform_plugins.enabled = 0`（装配期就不 import）
3. **未装配**：`registry` 里没有对应 `PlatformSpec`
   （插件卸载 / `loader.PAUSED` 主动下线 / 目录被裁）

## 口径（和 dispatch 的两处刻意差异）

* **fail open**：读不到禁用状态时按「可用」处理。这里停的是运维任务，
  一次读库抖动不该让全部后台停摆；数据面拒的是用户请求，所以那边 fail closed。
* **装配未完成时不判定**：`registry` 还空着（启动最早期）一律按可用走，
  否则会把每个平台都判成「未安装」。

## 键的形态

输入可以是**对外 id**（`trae-cn`）也可以是**落库平台名**（`trae`、
`wps-lingxi`）或**包名**（`wps_lingxi`），内部把 `-` 归一成 `_` 后再比。
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger("admin.platform.availability")

#: 不可用原因。直接进日志与任务结果 —— 改文案不用改调用方。
REASON_DISABLED = "已禁用"
REASON_UNINSTALLED = "未安装"
REASON_PAUSED = "已下线"
REASON_HIDDEN = "已停用"

#: 判定缓存（秒）。后台一轮会问几十次（每个到点的任务都问一次），
#: 不能每次都读库；3 秒足够让「刚点完禁用」立刻生效。
TTL_SECONDS = 3.0

#: 同一个 (平台, 原因) 的日志去重窗口（秒）。
NOTE_TTL_SECONDS = 1800.0

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "table": {}}
_reported: dict = {}


def _norm(value) -> str:
    """平台名归一：小写、`-` → `_`（`wps-lingxi` 与 `wps_lingxi` 同一个平台）。"""
    return str(value or "").strip().lower().replace("-", "_")


def invalidate() -> None:
    """立刻丢掉判定缓存（启停开关一变就调）。"""
    with _lock:
        _cache.update({"at": 0.0, "table": {}})


def _specs() -> list:
    """已登记的平台声明（含 `enabled=False` 的，原因要一并报出来）。"""
    try:
        from admin.platform import registry

        return registry.all_platforms(enabled_only=False)
    except Exception:  # noqa: BLE001 - 判定失败按「不阻断」处理
        return []


def _package_of(spec) -> str:
    """`PlatformSpec` → 包名。

    `trae-cn` / `trae-intl` 是同**一个包**的两个区；`wps-lingxi` 的包是
    `wps_lingxi`。插件 id 就是包名，所以这一层必须归一，否则「停用 trae
    插件」不会覆盖 `trae-intl` 的任务。
    """
    pid = _norm(getattr(spec, "id", ""))
    for suffix in ("_cn", "_intl"):
        if pid.endswith(suffix):
            return pid[: -len(suffix)]
    return pid


def _gateway_disabled(db=None) -> set[str]:
    """后台「禁用」开关里的平台（归一后的集合）。"""
    try:
        from admin.platform import gateway_router

        if db is None:
            from admin.db import SessionLocal

            with SessionLocal() as session:
                raw = gateway_router.disabled_map(session) or {}
        else:
            raw = gateway_router.disabled_map(db) or {}
    except Exception:  # noqa: BLE001 - 读不到就当作没有禁用
        return set()
    return {_norm(key) for key in raw if str(key or "").strip()}


def _plugin_disabled() -> set[str]:
    """插件表里被停用的 id（装配期就不会 import 的那批）。"""
    try:
        from admin.platform import plugin

        return {_norm(pid) for pid in plugin.disabled_ids()}
    except Exception:  # noqa: BLE001
        return set()


def _paused() -> set[str]:
    """`loader.PAUSED`：代码保留、账号保留，但**有意不装配**的平台。"""
    try:
        from admin.platform.loader import PAUSED

        return {_norm(pid) for pid in PAUSED}
    except Exception:  # noqa: BLE001
        return set()


def unavailable(db=None, *, refresh: bool = False) -> dict[str, str]:
    """`平台名(归一) → 不可用原因`；**可用的平台不出现在表里**。

    同一份表里既含对外 id 也含落库名与包名，调用方按自己手上的字符串查即可。
    """
    now = time.monotonic()
    if not refresh:
        with _lock:
            cached, at = _cache["table"], _cache["at"]
        if cached and now - at < TTL_SECONDS:
            return dict(cached)

    specs = _specs()
    if not specs:
        # 平台还没装配：此时「未安装」无从判断，一律按可用走。
        return {}

    disabled = _gateway_disabled(db) | _plugin_disabled()
    paused = _paused()

    table: dict[str, str] = {key: REASON_DISABLED for key in disabled}
    for key in paused:
        table.setdefault(key, REASON_PAUSED)

    for spec in specs:
        keys = {_norm(spec.id), _norm(spec.storage()), _package_of(spec)}
        reason = ""
        if keys & disabled:
            reason = REASON_DISABLED
        elif _package_of(spec) in paused:
            reason = REASON_PAUSED
        elif not getattr(spec, "enabled", True):
            # 平台自己声明隐藏：数据面同样不可选，后台任务也不该再打上游。
            reason = REASON_HIDDEN
        if reason:
            for key in keys:
                table[key] = reason
        else:
            # 可用：清掉「同名残留」（例如它之前被禁用过，后来取消了）
            for key in keys:
                table.pop(key, None)

    with _lock:
        _cache.update({"at": now, "table": table})
    return dict(table)


def reason(platform, *, db=None, table=None, refresh: bool = False) -> str:
    """平台为什么不能被后台碰；**空串 = 可用**。

    参数 `table` 用于批量判定：先 `unavailable()` 取一份快照，再逐个查，
    避免每查一次都过一遍库。
    """
    key = _norm(platform)
    if not key:
        return ""
    specs = _specs()
    if not specs:
        return ""
    view = unavailable(db=db, refresh=refresh) if table is None else table
    if key in view:
        return view[key]

    known: set[str] = set()
    for spec in specs:
        known.add(_norm(spec.id))
        known.add(_norm(spec.storage()))
        known.add(_package_of(spec))
    if key in known:
        return ""
    # 没有对应声明：插件被卸载 / 目录被裁 / 从未登记 —— 后台任务同样不该碰它。
    try:
        from admin.platform import registry

        if registry.get(platform) is not None:
            return ""
        if registry.spec_for_storage(platform) is not None:
            return ""
    except Exception:  # noqa: BLE001
        return ""
    return REASON_UNINSTALLED


def note_once(platform, reason_text: str, *, ttl: float = NOTE_TTL_SECONDS) -> bool:
    """同一个 (平台, 原因) 只在 `ttl` 秒内放第一条日志。

    后台每 15s 轮询一次，一个停用平台可能挂着 4 个任务；不去重的话
    「平台已禁用：跳过」会变成每轮刷屏，和原来那堆 ERROR 一样淹没日志。
    """
    key = (_norm(platform), str(reason_text or ""))
    now = time.monotonic()
    with _lock:
        last = _reported.get(key)
        if last is not None and now - last < ttl:
            return False
        _reported[key] = now
    return True


def clear_note(platform) -> None:
    """平台恢复可用：清掉它的去重标记，下次再坏时能重新报一条。"""
    key = _norm(platform)
    with _lock:
        for existing in [item for item in _reported if item[0] == key]:
            _reported.pop(existing, None)


def reset() -> None:
    """清空缓存与去重标记（测试用）。"""
    with _lock:
        _cache.update({"at": 0.0, "table": {}})
        _reported.clear()
