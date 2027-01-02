"""Gateway observations, independent of official daily quota accounting."""
from collections import Counter
from datetime import datetime, timedelta
import threading
import time
import math

from sqlalchemy import case, func

from admin.config import settings
from admin.models import Account, AccountModelCooldown, ModelConfig, UsageLog
from admin.pool import POOL
from admin.account_binding import scope_accounts


def risk_health(db, now):
    """Passive symptoms in gateway traffic, not an upstream risk score."""
    from admin import maintenance
    since = now - timedelta(minutes=15)
    kind = case((UsageLog.error_kind == "", "success"), else_=UsageLog.error_kind)
    rows = db.query(kind, func.count(UsageLog.id),
                    func.count(func.distinct(UsageLog.account_id))).filter(
        UsageLog.created_at >= since).group_by(kind).all()
    reasons = {kind or "unknown": {"requests": count, "accounts": accounts}
               for kind, count, accounts in rows}
    return {"window_minutes": 15, "request_count": sum(r[1] for r in rows),
            "observations": reasons,
            "waf_active": POOL.waf.active(),
            "waf_remaining_seconds": POOL.waf.remaining(),
            "maintenance": maintenance.snapshot(), "source": "gateway_only"}


def _percentiles(values):
    values = sorted(v for v in values if v is not None and v >= 0)
    return {f"p{p}": values[max(0, math.ceil(len(values) * p / 100) - 1)] if values else None
            for p in (50, 95)}


#: model_health 结果的进程内缓存。
#:
#: 这个接口对**每个模型**各跑一条 `ORDER BY created_at DESC LIMIT 2000`
#: （65 个模型 = 65 条查询，线上 218ms），而它回答的是「最近 24 小时的
#: 健康状况」—— 30 秒内不可能变到需要重新逐模型扫 2000 行。
#: 缓存后模型页刷新从 200ms+ 降到 ~1ms，同时省掉 64 条本可以避免的查询。
_MODEL_HEALTH_CACHE = {"at": 0.0, "hours": None, "value": None}
_MODEL_HEALTH_TTL = 30.0
_MODEL_HEALTH_LOCK = threading.Lock()


def model_health(db, hours=24):
    """最近 N 小时的模型健康（带 30 秒进程内缓存，见上方说明）。"""
    now_ts = time.time()
    with _MODEL_HEALTH_LOCK:
        if (_MODEL_HEALTH_CACHE["value"] is not None
                and _MODEL_HEALTH_CACHE["hours"] == hours
                and now_ts - _MODEL_HEALTH_CACHE["at"] < _MODEL_HEALTH_TTL):
            return _MODEL_HEALTH_CACHE["value"]
    value = _model_health_uncached(db, hours)
    with _MODEL_HEALTH_LOCK:
        _MODEL_HEALTH_CACHE.update({"at": now_ts, "hours": hours, "value": value})
    return value


def _model_health_uncached(db, hours=24):
    from admin.routers.proxy import _looks_login_dead

    now = datetime.utcnow()
    since = now - timedelta(hours=hours)
    accounts = scope_accounts(db.query(Account)).all()
    configs = {c.model_id: c for c in db.query(ModelConfig).filter(
        ModelConfig.level == "system", ModelConfig.enabled == 1).all()}
    limits = db.query(AccountModelCooldown).filter(AccountModelCooldown.until > now).all()
    # 平台维度索引（2026-12-31）。
    #
    # 同一个上游 id 在不同平台是**不同渠道**：workbuddy 的 `deepseek-v4.1-flash`
    # 是免费档，trae 的同名模型是 `x0.06`，冷却也各自独立。上面那份
    # `{model_id: config}` 索引把同名模型互相覆盖，于是 `free` 取到的是
    # 「最后一条扫到的平台」的倍率；`accounts` 又是跨平台累加 ——
    # 实测：workbuddy 只有 1 个号且 6004 日限流冷却到 16:30，
    # 模型行仍显示 `available 143/143`，面板上完全看不出这个平台已经没号可用。
    # 下面按平台再算一遍，供前端在「可用号」的提示里分平台展示。
    _acct_platform = {a.id: str(getattr(a, "platform", "") or "") for a in accounts}
    _accounts_by_platform: dict = {}
    for _a in accounts:
        _accounts_by_platform.setdefault(_acct_platform.get(_a.id, ""), []).append(_a)
    _configs_by_platform: dict = {}
    for _c in db.query(ModelConfig).filter(
            ModelConfig.level == "system", ModelConfig.enabled == 1).all():
        _configs_by_platform.setdefault(str(_c.platform or ""), {})[_c.model_id] = _c
    grouped = db.query(UsageLog.model, UsageLog.error_kind, func.count(UsageLog.id)).filter(
        UsageLog.created_at >= since).group_by(UsageLog.model, UsageLog.error_kind).all()
    counts = {}
    for model, kind, count in grouped:
        if not model:
            continue
        counts.setdefault(model, Counter())["success" if kind == "" else kind or "unknown"] += count
    result = []
    waf = POOL.waf.remaining()
    healthy = [a for a in accounts if a.status == "active" and not _looks_login_dead(a, now)
               and all(getattr(a, field) is None or getattr(a, field) <= now
                       for field in ("cool_until", "breaker_until", "degrade_until"))]
    for model in sorted(set(configs) | set(counts) | {r.model for r in limits}):
        config = configs.get(model)
        free = config is not None and config.credit_multiplier == 0
        cooling = [r for r in limits if r.model == model]
        blocked = {r.account_id for r in cooling}
        eligible = [a for a in healthy if a.id not in blocked and (free or (a.balance_remain or 0) > 0)]
        available = [a for a in eligible
                     if not POOL.inflight.full(POOL.key_for(a), POOL.limit_for(a))]
        distribution = counts.get(model, Counter())
        total = sum(distribution.values())
        ok = distribution.get("success", 0) + distribution.get("", 0)
        # Percentiles describe the latest bounded sample; counts use the whole window.
        samples = db.query(UsageLog.ttfb_ms, UsageLog.latency_ms, UsageLog.total_tokens,
                           UsageLog.completion_tokens).filter(
            UsageLog.model == model, UsageLog.created_at >= since,
            UsageLog.error_kind.in_(("", "success"))).order_by(
            UsageLog.created_at.desc(), UsageLog.id.desc()).limit(2000).all()
        # 吞吐 TPS：**completion_tokens / 纯解码耗时**，与逐条日志、DSH 同口径。
        #
        # 这里原来写的是「总 Token / 端到端耗时」，两个都错，而且错得离谱：
        #   · 分子用 total_tokens（含 prompt）—— 命中缓存的 1 万 prompt 被当成
        #     「生成量」，直接把 TPS 放大一个数量级（面板 300~500 vs 真实 100~200）；
        #   · 分母用整段 latency —— 首包等待（常常 10~20s）被算成解码时间。
        # 现在改成与 `bench_router` / 前端耗时列完全相同的口径，并且剔除
        # 「整包突发」样本：解码段 < 300ms 或折算超过 300 tok/s 的，说明上游
        # 一次性把整段吐出来了，那个窗口量不出真实出字速度，宁可不计入。
        tps_values = []
        for _ttfb, _latency, _total, _completion in samples:
            if not _completion or not _latency:
                continue
            _dec = int(_latency) - int(_ttfb or 0)
            if _dec < 300:
                continue
            _v = float(_completion) * 1000.0 / _dec
            if 0 < _v <= 300:
                tps_values.append(round(_v, 1))
        tps_stats = _percentiles(tps_values)
        if tps_values:
            tps_stats["mean"] = round(sum(tps_values) / len(tps_values), 1)
            tps_stats["samples"] = len(tps_values)
        else:
            tps_stats["mean"] = None
            tps_stats["samples"] = 0
        # 分平台算一遍（见上方 `_accounts_by_platform` 的说明）。
        # 只保留「该平台确实有这个模型」的项：没配置也没冷却的平台不参与，
        # 免得把无关平台灌进 tooltip。
        by_platform: dict = {}
        for _plat, _plat_accounts in _accounts_by_platform.items():
            _plat_cfg = (_configs_by_platform.get(_plat) or {}).get(model)
            _plat_cooling = [r for r in cooling
                             if _acct_platform.get(r.account_id, "") == _plat]
            if _plat_cfg is None and not _plat_cooling:
                continue
            _plat_free = (_plat_cfg is not None
                          and float(_plat_cfg.credit_multiplier or 0) == 0)
            _plat_blocked = {r.account_id for r in _plat_cooling}
            # `eligible` 的口径与全局那层**故意不同**：这里不把冷却中的号剔除，
            # 而是表示「本平台有多少个号本来能接这个模型」。这样 workbuddy 会显示
            # `0/1`（1 个号、但被冷却拿走），前端 `available===0 && eligible>0`
            # 的红色「无可用号」badge 才能正确亮起；若把冷却号也算掉的 0/0，
            # 前端会当成「该平台没有这个模型」，什么提示都不给 —— 正是本次报障。
            _plat_eligible = [
                a for a in _plat_accounts
                if a.status == "active" and not _looks_login_dead(a, now)
                and all(getattr(a, _f) is None or getattr(a, _f) <= now
                        for _f in ("cool_until", "breaker_until", "degrade_until"))
                and (_plat_free or (a.balance_remain or 0) > 0)
            ]
            _plat_available = [
                a for a in _plat_eligible
                if a.id not in _plat_blocked
                and not POOL.inflight.full(POOL.key_for(a), POOL.limit_for(a))
            ]
            # 近 24h 已用 / 额度预估 / 冷却明细：模型健康页和「出错时看哪个模型
            # 还能用」都靠这几个字段。额度按模型计费属性取预估：
            # 免费模型 50M、积分/付费模型 150M~200M 区间（上限），窗口为当前
            # 滚动 24h [now-24h, now]，所以剩余随当前消耗动态变化，不是固定值。
            from admin.routing.model_diagnosis import (
                quota_estimate as _quota_estimate,
                paid_quota_interval as _paid_quota_interval,
                _cooldown_message as _cooldown_message,
            )
            _q_estimate, _q_source = _quota_estimate(free=_plat_free)
            _q_min, _q_max = (_paid_quota_interval() if not _plat_free
                              else (_q_estimate, _q_estimate))
            _plat_ids = [a.id for a in _plat_accounts]
            _per_acct_used: dict = {}
            if _plat_ids:
                _rows = (db.query(UsageLog.account_id, func.sum(UsageLog.total_tokens))
                         .filter(UsageLog.model == model,
                                 UsageLog.error_kind.in_(("", "success")),
                                 UsageLog.created_at >= since,
                                 UsageLog.account_id.in_(_plat_ids))
                         .group_by(UsageLog.account_id).all())
                _per_acct_used = {int(_aid): int(_t or 0) for _aid, _t in _rows
                                  if _aid is not None}
            _plat_used = sum(_per_acct_used.values())
            _plat_est_remaining = sum(
                max(0, _q_estimate - _per_acct_used.get(a.id, 0)) for a in _plat_available)
            _plat_cooldowns = []
            for _row in _plat_cooling:
                _code, _message = _cooldown_message(_row)
                _plat_cooldowns.append({
                    "account_id": _row.account_id,
                    "account_name": next((a.name or a.uid or f"#{a.id}"
                                          for a in _plat_accounts if a.id == _row.account_id),
                                         f"#{_row.account_id}"),
                    "kind": _row.kind or "",
                    "until": _row.until.isoformat() + "Z" if _row.until else None,
                    "until_cn": (_row.until.replace(tzinfo=None)
                                 + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                                if _row.until else None,
                    "upstream_code": _code,
                    "upstream_message": _message,
                    "reset_source": _row.reset_source or "",
                    "used_24h_tokens": _per_acct_used.get(_row.account_id, 0),
                })
            by_platform[_plat or "(default)"] = {
                "free": _plat_free,
                "eligible_accounts": len(_plat_eligible),
                "available_accounts": len(_plat_available) if not waf and _plat_cfg else 0,
                "limited_accounts": len(_plat_blocked),
                "limit_reasons": dict(Counter(r.kind for r in _plat_cooling)),
                "earliest_model_recovery": min(
                    (r.until for r in _plat_cooling), default=None),
                "used_24h_tokens": _plat_used,
                "quota_estimate_tokens": _q_estimate,
                "quota_estimate_min_tokens": _q_min,
                "quota_estimate_max_tokens": _q_max,
                "quota_estimate_source": _q_source,
                "quota_window_hours": 24,
                "est_remaining_tokens": _plat_est_remaining,
                "cooldowns": _plat_cooldowns,
            }
        result.append({"model": model, "enabled": config is not None, "free": free,
                       "by_platform": by_platform,
                       "eligible_accounts": len(eligible),
                       "available_accounts": len(available) if not waf and config else 0,
                       "limited_accounts": len(blocked),
                       "earliest_model_recovery": min((r.until for r in cooling), default=None),
                       "limit_reasons": dict(Counter(r.kind for r in cooling)),
                       "requests": total, "successes": ok, "failures": total - ok,
                       "success_rate": round(ok / total, 4) if total else None,
                       "failure_rate": round((total - ok) / total, 4) if total else None,
                       "failure_reasons": {k: v for k, v in distribution.items() if k not in ("", "success")},
                       "ttfb_ms": _percentiles([r[0] for r in samples]),
                       "latency_ms": _percentiles([r[1] for r in samples]),
                       "tps": tps_stats,
                       "latency_sample_count": len(samples)})
    for item in result:
        reset = item["earliest_model_recovery"]
        item["earliest_model_recovery"] = reset.isoformat() + "Z" if reset else None
        # 分平台明细里的恢复时间同样要序列化（datetime 不能直接进 JSON）。
        for _p in (item.get("by_platform") or {}).values():
            _r = _p.get("earliest_model_recovery")
            _p["earliest_model_recovery"] = _r.isoformat() + "Z" if _r else None
    return {"items": result, "usage_scope": "gateway_only", "range_hours": hours,
            "risk": risk_health(db, now),
            "observed_at": now.isoformat() + "Z", "waf_remaining_seconds": waf,
            "latency_sample_limit": 2000, "daily_quota_remaining": None,
            "runtime_scope": "process_local"}
