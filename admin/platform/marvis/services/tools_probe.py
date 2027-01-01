"""Marvis「带 tools 被 4100406」自动巡检 —— 跑在网关进程内的常驻线程。

## 为什么要这个模块（2026-12-31）

「带 tools 就 4100406」的标记是上游**动态**下发的（实测：591/619/622/640
一开始干净，639 后来突然变脏；重新授权换票后又全部恢复 200）。这意味着：

  · 它**会自己出现**，也会**自己消失** —— 不是封号，是票据级的风控档案；
  · 靠人工盯账号列表、靠出问题再重扫码，既慢又没必要。

所以把「探测 → 打标 → 自动回池」做成常驻行为：

  每 30 分钟，对每个 Marvis 账号真打一发最小带 tools 请求（max_tokens=4，
  成本可忽略）。命中 4100406 的账号写 `tools_block_until`（网关选号立刻
  绕开它，带工具的请求照常由干净号或文本兜底完成）；恢复 200 的就清标，
  自动回到优先序列。

**只对 4100406 打标**：401（票据过期）、402（额度耗尽）这类有各自的处理
路径，混进来只会让探针把好号打成脏号。

关掉用 `MARVIS_TOOLS_PROBE=0`；周期用 `MARVIS_TOOLS_PROBE_INTERVAL`
（秒，默认 1800）。线程是 daemon，网关重启即重建，不需要外部计划任务
——本机没有管理员权限，`schtasks` 注册会被拒绝（实测 Access denied）。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

logger = logging.getLogger("admin.platform.marvis.tools_probe")

#: 默认巡检周期（秒）。
DEFAULT_INTERVAL_S = 30 * 60

#: 首次启动延迟：网关刚起来时先让正常流量跑一阵，别和冷启动的号池预热抢。
START_DELAY_S = 120

#: 上游「带 tools 被拒」的业务码。
TOOLS_BLOCK_CODE = 4100406

_OFF = frozenset({"0", "false", "off", "no"})

#: 探针用的最小工具定义（与网关/巡检脚本同一份形状，便于对照日志）。
PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "foo",
        "description": "Test tool",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}

_started = False
_start_lock = threading.Lock()


def _enabled() -> bool:
    return (os.getenv("MARVIS_TOOLS_PROBE") or "").strip().lower() not in _OFF


def _interval() -> float:
    raw = (os.getenv("MARVIS_TOOLS_PROBE_INTERVAL") or "").strip()
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_INTERVAL_S)
    return max(60.0, val)


def _code_of(exc) -> int | None:
    """从上游异常里抠业务码（`detail` 里是原始 JSON 文本）。"""
    import re

    raw = str(getattr(exc, "detail", "") or getattr(exc, "message", "") or "")
    m = re.search(r'"code"\s*:\s*(-?\d+)', raw)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    status = getattr(exc, "status", None)
    return int(status) if isinstance(status, int) else None


def probe_one(db, account) -> dict:
    """探一个号。返回 `{"ok": bool, "code": int|None, "detail": str}`。

    真发一次带 `tools` 的最小请求 —— 只有上游的回答才算数，本地任何推断
    （票据年龄、guid、提示词）都不可靠。
    """
    from admin.platform.marvis.core import client
    from admin.platform.marvis.services import accounts as ma

    try:
        cred = ma.ensure_token(db, account)
        client.chat_completions(
            cred, ma.realm_of(account),
            {"model": "deepseek-v4.1-flash-external",
             "messages": [{"role": "user", "content": "hi"}],
             "tools": [PROBE_TOOL],
             "max_tokens": 4, "stream": False},
            account_id=int(account.id or 0))
        return {"ok": True, "code": None, "detail": ""}
    except Exception as exc:  # noqa: BLE001 - 探针不能把线程打挂
        return {"ok": False, "code": _code_of(exc),
                "detail": str(getattr(exc, "detail", "") or exc)[:160]}


def probe_all_once() -> dict:
    """跑一轮全池巡检，结果同步写进账号库。返回汇总（供日志与 `/tools-probe` 用）。"""
    from admin.db import SessionLocal
    from admin.platform.marvis import gateway as gw
    from admin.platform.marvis.services import accounts as ma

    summary = {"total": 0, "dirty": [], "clean": [], "skipped": [],
               "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    db = SessionLocal()
    try:
        for account in ma.accounts_for(db, "cn"):
            summary["total"] += 1
            outcome = probe_one(db, account)
            if outcome["ok"]:
                gw.clear_tools_block_for_account(int(account.id or 0), db)
                summary["clean"].append(int(account.id or 0))
            elif outcome["code"] == TOOLS_BLOCK_CODE:
                gw._mark_tools_blocked(db, account.id, code=str(outcome["code"]))
                summary["dirty"].append(int(account.id or 0))
            else:
                # 401 / 402 / 网络抖动：**不打标**。它们各有各的处置路径，
                # 被探针误判成「工具风控」会让真正的原因更难查。
                summary["skipped"].append(
                    {"id": int(account.id or 0), "code": outcome["code"]})
        return summary
    finally:
        db.close()


def _loop(interval_s: float, stop_event: threading.Event) -> None:
    # 首次先睡一会，避开网关冷启动。
    if stop_event.wait(START_DELAY_S):
        return
    while not stop_event.is_set():
        # 平台被后台禁用 / 插件被卸载时**一轮都不探**：这条巡检每轮要拿
        # 每个号打一次带 tools 的真实请求，对一个已经下线的平台反复探测
        # 只会刷日志、占出口配额。
        availability = None
        blocked = ""
        try:
            from admin.platform import availability as _availability

            availability = _availability
            blocked = _availability.reason("marvis")
        except Exception:  # noqa: BLE001 - 判定失败就照旧巡检
            blocked = ""
        if blocked and availability is not None:
            if availability.note_once("marvis", blocked):
                logger.info("Marvis 工具风控巡检暂停：平台 %s（不打上游）", blocked)
            if stop_event.wait(min(interval_s, 600.0)):
                return
            continue
        try:
            summary = probe_all_once()
            if summary["dirty"]:
                logger.warning(
                    "Marvis 工具风控巡检：脏号 %s（已标记，选号会绕开；"
                    "其余号继续承接带 tools 请求）",
                    summary["dirty"])
            else:
                logger.info(
                    "Marvis 工具风控巡检：%d 个号全部可带 tools（跳过 %d 个非工具类错误）",
                    len(summary["clean"]), len(summary["skipped"]))
        except Exception:  # noqa: BLE001 - 常驻线程必须自己兜住
            logger.exception("Marvis 工具风控巡检失败（下一轮继续）")
        if stop_event.wait(interval_s):
            return


def maybe_start() -> bool:
    """幂等启动巡检线程。返回是否本次真的启动了。

    测试环境（`pytest` 已导入）直接跳过：单元测试不该去真打上游。
    """
    global _started
    if not _enabled():
        logger.info("Marvis 工具风控巡检已关闭（MARVIS_TOOLS_PROBE=0）")
        return False
    if "pytest" in sys.modules:
        return False
    with _start_lock:
        if _started:
            return False
        _started = True
    interval_s = _interval()
    stop_event = threading.Event()
    t = threading.Thread(target=_loop, args=(interval_s, stop_event),
                         name="marvis-tools-probe", daemon=True)
    t.start()
    logger.info("Marvis 工具风控巡检已启动：每 %.0f 秒一轮", interval_s)
    return True
