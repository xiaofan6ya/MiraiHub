"""模型级额度 / 冷却诊断（只读）。

供两处使用：
  * 网关失败响应里的 ``model_diagnostics`` —— 回答「到底是哪个模型用到了限量、
    什么时候恢复、还有哪些模型能用」；
  * 模型健康页 / 模型健康接口的逐平台明细。

口径与 ``admin.observability.health.model_health`` 保持一致：

  * 冷却 = ``account_model_cool`` 里该模型 (账号×模型) 且 ``until > now``；
  * 可用账号 = active、未被判定登录失效、无账号级冷却/熔断/降权、余额充足
    （免费模型不要求余额），且不在模型级冷却里；
  * 已用 = ``usage_logs`` 里成功请求（error_kind 为空 / 'success'）的
    ``total_tokens`` 之和；上游 6004 实测按 total_tokens 计量（含缓存命中），
    因此额度估算也用 total_tokens；
  * 额度口径（2027-01-02 修订，按实测）：
      - **免费模型**：单账号单模型上限按 **50_000_000** tokens 预估
        （`ADMIN_MODEL_FREE_DAILY_QUOTA_ESTIMATE` 可覆盖）；
      - **积分 / 付费模型**：上限不固定，按 **150_000_000 ~ 200_000_000**
        tokens 区间预估（`ADMIN_MODEL_PAID_DAILY_QUOTA_MIN_TOKENS` /
        `ADMIN_MODEL_PAID_DAILY_QUOTA_MAX_TOKENS` 可覆盖）；
      - 剩余额度与已用余额都按**当前滚动 24 小时窗口**动态计算：窗口是
        [now-24h, now]（与上游 6004 的实测口径一致），所以同一模型过一小时
        再看「已用 / 剩余」会自然变化，不是固定值；
      - 这些都是**本地预估**：真实额度与恢复时间以上游返回的 resetAt 为准，
        展示时必须标明「预估」。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import defer

from admin.models import Account, AccountModelCooldown, ModelConfig, UsageLog

CN_TZ = timezone(timedelta(hours=8))
#: 免费模型单账号单模型日上限预估（2027-01-02 实测：免费模型约 50M 封顶）。
DEFAULT_FREE_QUOTA_TOKENS = 50_000_000
#: 积分/付费模型单账号单模型日额度区间预估（实测 150M~200M，不固定）。
DEFAULT_PAID_QUOTA_MIN_TOKENS = 150_000_000
DEFAULT_PAID_QUOTA_MAX_TOKENS = 200_000_000
FREE_QUOTA_ENV = "ADMIN_MODEL_FREE_DAILY_QUOTA_ESTIMATE"
PAID_QUOTA_MIN_ENV = "ADMIN_MODEL_PAID_DAILY_QUOTA_MIN_TOKENS"
PAID_QUOTA_MAX_ENV = "ADMIN_MODEL_PAID_DAILY_QUOTA_MAX_TOKENS"
#: 兼容旧环境变量：显式总覆盖（同时作用于免费与付费的上限）。
QUOTA_ESTIMATE_ENV = "ADMIN_MODEL_DAILY_QUOTA_ESTIMATE"

_KIND_LABELS = {
    "model_daily": "日额度用尽",
    "model_rate": "模型限流",
    "model_queue": "模型排队",
    "model_block": "模型不可用",
    "model_quota": "模型额度紧张",
    "model_not_served": "该后端不提供此模型",
    "soft_rate": "账号限流",
    "hard_credit": "账号积分/额度耗尽",
    "account_fault": "账号权限受限",
}


def _env_int(name: str) -> int | None:
    raw = os.getenv(name, "")
    if not raw:
        return None
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def quota_estimate(free: bool = False) -> tuple[int, str]:
    """返回 (预估单账号单模型日额度 tokens, 来源)。

    * 免费模型：默认 50M（``ADMIN_MODEL_FREE_DAILY_QUOTA_ESTIMATE``）；
    * 积分/付费模型：默认按上限 200M 预估（区间下限 150M 见
      ``paid_quota_interval``），可用 ``ADMIN_MODEL_PAID_DAILY_QUOTA_MAX_TOKENS``；
    * 旧的 ``ADMIN_MODEL_DAILY_QUOTA_ESTIMATE`` 仍生效（显式覆盖优先）。
    来源取值：env | default。
    """
    explicit = _env_int(QUOTA_ESTIMATE_ENV)
    if explicit is not None:
        return explicit, "env"
    if free:
        value = _env_int(FREE_QUOTA_ENV)
        return (value, "env") if value is not None else (DEFAULT_FREE_QUOTA_TOKENS, "default")
    value = _env_int(PAID_QUOTA_MAX_ENV)
    return (value, "env") if value is not None else (DEFAULT_PAID_QUOTA_MAX_TOKENS, "default")


def paid_quota_interval() -> tuple[int, int]:
    """积分/付费模型的日额度预估区间 (min, max)，默认 (150M, 200M)。"""
    lo = _env_int(PAID_QUOTA_MIN_ENV) or DEFAULT_PAID_QUOTA_MIN_TOKENS
    hi = _env_int(PAID_QUOTA_MAX_ENV) or DEFAULT_PAID_QUOTA_MAX_TOKENS
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi


def kind_label(kind: str) -> str:
    return _KIND_LABELS.get(kind or "", kind or "冷却中")


def _iso_utc(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def _fmt_cn(dt: datetime | None) -> str | None:
    if not dt:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _cooldown_message(row: AccountModelCooldown) -> tuple[str | None, str]:
    """从落库的上游原文里取 (业务码, 可读文案)。"""
    code = None
    message = ""
    raw = row.upstream_error or ""
    if raw:
        try:
            info = json.loads(raw)
            if isinstance(info, dict):
                c = info.get("code")
                if c is not None and str(c) not in ("", "0", "200"):
                    code = str(c)
                for key in ("message", "msg"):
                    if isinstance(info.get(key), str) and info[key].strip():
                        message = info[key].strip()
                        break
                body = info.get("body")
                if not message and isinstance(body, dict):
                    for key in ("msg", "message", "detail"):
                        if isinstance(body.get(key), str) and body[key].strip():
                            message = body[key].strip()
                            break
        except (ValueError, TypeError):
            pass
    if not message:
        message = (row.reason or "").removeprefix("[upstream] ").removeprefix("[estimated] ").strip()
    if not code and message:
        try:
            from admin import upstream_errors
            code = upstream_errors.error_info(message).get("code")
        except Exception:  # noqa: BLE001
            pass
    return code, message[:400]


def _fmt_tokens(value: int) -> str:
    v = float(value or 0)
    if v >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.0f}K"
    return str(int(v))


def _cn_midnight_utc(now: datetime) -> datetime:
    """北京时间当日 00:00 对应的 UTC naive 时刻。"""
    local = now.replace(tzinfo=timezone.utc).astimezone(CN_TZ)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).replace(tzinfo=None)


def _platform_accounts(db, now: datetime) -> dict:
    """平台 -> 账号列表（含状态判定，不看在途、不扣模型冷却）。"""
    from admin.routers.proxy import _looks_login_dead

    accounts = (db.query(Account).options(defer(Account.auth_json)).all())
    result: dict = {}
    for acc in accounts:
        platform = acc.platform or "workbuddy"
        active = (acc.status or "") == "active"
        login_dead = _looks_login_dead(acc, now) if active else True
        account_cooling = any(
            getattr(acc, field) is not None and getattr(acc, field) > now
            for field in ("cool_until", "breaker_until", "degrade_until"))
        result.setdefault(platform, []).append({
            "account": acc,
            "active": active,
            "login_dead": login_dead,
            "account_cooling": account_cooling,
        })
    return result


def _used_tokens(db, model: str, since: datetime, until: datetime) -> dict[int, int]:
    rows = (db.query(UsageLog.account_id, func.sum(UsageLog.total_tokens))
            .filter(UsageLog.model == model,
                    UsageLog.error_kind.in_(("", "success")),
                    UsageLog.created_at >= since,
                    UsageLog.created_at <= until)
            .group_by(UsageLog.account_id).all())
    return {int(aid): int(tokens or 0) for aid, tokens in rows if aid is not None}


def _summary_text(model, by_platform, estimate, source, alternatives=None) -> str:
    parts = []
    for plat, p in by_platform.items():
        if p["status"] == "disabled":
            parts.append(f"{plat}: 模型未启用")
            continue
        if not p.get("total_accounts") and not p.get("cooldowns"):
            continue
        head = f"{plat}: 可用 {p['available_accounts']}/{p['eligible_accounts']} 个账号"
        cools = p.get("cooldowns") or []
        if cools:
            bits = []
            for c in cools[:3]:
                when = c.get("until_cn") or "未知时间"
                bit = f"账号 {c['account_name']} {c['kind_label']}"
                if c.get("upstream_code"):
                    bit += f"（code {c['upstream_code']}）"
                bit += f" 至 {when}（UTC+8）恢复"
                bits.append(bit)
            if len(cools) > 3:
                bits.append(f"等 {len(cools)} 个")
            head += "；" + "，".join(bits)
        used = p.get("used_24h_tokens") or 0
        if used:
            head += f"；近 24h 已用 {_fmt_tokens(used)}"
        if p["status"] in ("cooling", "ready"):
            head += f"，剩余预估 {_fmt_tokens(p['est_remaining_tokens'])}"
        parts.append(head)
    # 不把单一 estimate 写死：免费 50M、积分 150M~200M 区间（动态窗口）
    tail = ("（额度为本地预估：免费模型按 50M、积分模型按 150M~200M 区间，"
            "剩余按当前滚动 24h 窗口动态估算；真实额度与恢复时间以上游为准）")
    alt_text = ""
    if alternatives:
        names = [str(a.get("model") or "") for a in alternatives[:5] if a.get("model")]
        if names:
            alt_text = "；可切换：" + "、".join(names)
    return f"模型 {model}：" + "；".join(parts) + alt_text + tail


def model_status(db, model: str, *, now: datetime | None = None) -> dict:
    """单个模型在**各平台**的健康与额度快照（只读）。"""
    from admin.pool import POOL
    from admin.platform import registry

    now = now or datetime.utcnow()
    estimate, estimate_source = quota_estimate()
    platforms_accounts = _platform_accounts(db, now)

    cfg_platforms = [
        (c.platform or registry.DEFAULT_PLATFORM)
        for c in db.query(ModelConfig)
        .filter(ModelConfig.level == "system", ModelConfig.model_id == model).all()
    ]
    platforms = sorted(set(cfg_platforms) or {registry.DEFAULT_PLATFORM})

    cooldown_rows = (db.query(AccountModelCooldown)
                     .filter(AccountModelCooldown.model == model,
                             AccountModelCooldown.until > now).all())
    acct_meta = {a["account"].id: a for rows in platforms_accounts.values() for a in rows}
    cooled_by_platform: dict = {}
    for row in cooldown_rows:
        meta = acct_meta.get(row.account_id)
        plat = meta["account"].platform if meta else (registry.DEFAULT_PLATFORM)
        cooled_by_platform.setdefault(plat, []).append((row, meta))

    since_24h = now - timedelta(hours=24)
    today_start = _cn_midnight_utc(now)
    used_24h = _used_tokens(db, model, since_24h, now)
    used_today = _used_tokens(db, model, today_start, now)

    waf_active = bool(POOL.waf.remaining())
    by_platform: dict = {}
    for platform in platforms:
        cfg = (db.query(ModelConfig)
               .filter(ModelConfig.level == "system",
                       ModelConfig.model_id == model,
                       ModelConfig.platform == platform).first())
        if cfg is None and len(platforms) > 1:
            continue
        enabled = cfg is not None and int(cfg.enabled or 0) == 1
        free = cfg is not None and float(cfg.credit_multiplier or 0) == 0
        rows = platforms_accounts.get(platform, [])
        eligible = [a for a in rows
                    if a["active"] and not a["login_dead"] and not a["account_cooling"]
                    and (free or (a["account"].balance_remain or 0) > 0)]
        cooling_pairs = cooled_by_platform.get(platform, [])
        blocked_ids = {row.account_id for row, _ in cooling_pairs}
        available = []
        for a in eligible:
            acc = a["account"]
            if acc.id in blocked_ids:
                continue
            if POOL.inflight.full(POOL.key_for(acc), POOL.limit_for(acc)):
                continue
            available.append(a)
        available_ids = {a["account"].id for a in available}

        cooldowns = []
        for row, meta in cooling_pairs:
            acc = meta["account"] if meta else None
            code, message = _cooldown_message(row)
            remaining = max(0, int((row.until - now).total_seconds())) if row.until else 0
            cooldowns.append({
                "account_id": row.account_id,
                "account_name": (acc.name or acc.uid or f"#{row.account_id}") if acc else f"#{row.account_id}",
                "kind": row.kind or "",
                "kind_label": kind_label(row.kind or ""),
                "until": _iso_utc(row.until),
                "until_cn": _fmt_cn(row.until),
                "remaining_seconds": remaining,
                "reset_source": row.reset_source or "",
                "upstream_code": code,
                "upstream_message": message,
                "hits": int(row.hits or 0),
                "updated_at": _iso_utc(row.updated_at),
                "used_24h_tokens": used_24h.get(row.account_id, 0),
            })

        # 按该平台模型的计费属性取预估上限：免费 50M，积分/付费 150M~200M（上限）。
        # 剩余 = Σ max(0, 上限 − 该账号当前滚动 24h 窗口已用)，窗口 [now-24h, now]，
        # 所以同一账号的「已用 / 剩余」会随当前消耗动态变化，不是固定值。
        p_estimate, p_source = quota_estimate(free=free)
        p_min, p_max = paid_quota_interval() if not free else (p_estimate, p_estimate)
        est_remaining = sum(max(0, p_estimate - used_24h.get(a["account"].id, 0))
                            for a in available)
        earliest = min((r.until for r, _ in cooling_pairs if r.until), default=None)

        if not enabled:
            status = "disabled"
        elif waf_active:
            status = "waf_paused"
        elif not eligible:
            status = "no_accounts"
        elif not available and cooldowns:
            status = "cooling"
        elif not available:
            status = "busy"
        else:
            status = "ready"

        scope_accounts = [a for a in rows if a["active"] and not a["login_dead"]]
        by_platform[platform] = {
            "platform": platform,
            "enabled": enabled,
            "free": free,
            "status": status,
            "total_accounts": len(rows),
            "eligible_accounts": len(eligible),
            "available_accounts": len(available) if enabled and not waf_active else 0,
            "limited_accounts": len(cooling_pairs),
            "limit_reasons": {k: sum(1 for r, _ in cooling_pairs if (r.kind or "") == k)
                              for k in {r.kind or "" for r, _ in cooling_pairs}},
            "earliest_model_recovery": _iso_utc(earliest),
            "earliest_model_recovery_cn": _fmt_cn(earliest),
            "cooldowns": cooldowns,
            "used_24h_tokens": sum(v for aid, v in used_24h.items()
                                   if any(a["account"].id == aid for a in rows)),
            "used_today_tokens": sum(v for aid, v in used_today.items()
                                     if any(a["account"].id == aid for a in rows)),
            "quota_estimate_tokens": p_estimate,
            "quota_estimate_min_tokens": p_min,
            "quota_estimate_max_tokens": p_max,
            "quota_estimate_source": p_source,
            "quota_window_hours": 24,
            "est_remaining_tokens": est_remaining if enabled and not waf_active else 0,
            "account_states": {
                "active": len(rows),
                "disabled": sum(1 for a in rows if not a["active"]),
                "login_dead": sum(1 for a in rows if a["login_dead"]),
                "account_cooling": sum(1 for a in rows if a["account_cooling"]),
                "no_balance": sum(1 for a in rows
                                  if a["active"] and not a["login_dead"]
                                  and not a["account_cooling"]
                                  and not free and not (a["account"].balance_remain or 0)),
                "model_cooling": len(blocked_ids),
            },
        }

    alternatives = _alternatives(db, platforms, model, now)
    summary = _summary_text(model, by_platform, estimate, estimate_source, alternatives)
    p_min, p_max = paid_quota_interval()
    return {
        "model": model,
        "checked_at": _iso_utc(now),
        "checked_at_cn": _fmt_cn(now),
        "quota_estimate_tokens": estimate,
        "quota_estimate_source": estimate_source,
        "quota_window_hours": 24,
        "quota_free_estimate_tokens": quota_estimate(free=True)[0],
        "quota_paid_min_tokens": p_min,
        "quota_paid_max_tokens": p_max,
        "platforms": by_platform,
        "summary": summary,
        "alternatives": alternatives,
    }


def _alternatives(db, platforms: list[str], exclude_model: str, now: datetime) -> list[dict]:
    """同平台上当前可直接调用的其它模型（轻量估算可用账号数，供出错时给出可选项）。"""
    from admin.routers.proxy import _looks_login_dead
    from admin.pool import POOL

    out = []
    all_cooled: dict = {}
    for row in (db.query(AccountModelCooldown)
                .filter(AccountModelCooldown.until > now).all()):
        all_cooled.setdefault(row.model, set()).add(row.account_id)
    for platform in platforms:
        cfgs = (db.query(ModelConfig)
                .filter(ModelConfig.level == "system",
                        ModelConfig.platform == platform,
                        ModelConfig.enabled == 1,
                        ModelConfig.model_id != exclude_model).all())
        if not cfgs:
            continue
        healthy = []
        for acc in (db.query(Account).options(defer(Account.auth_json))
                    .filter(Account.platform == platform).all()):
            if (acc.status or "") != "active" or _looks_login_dead(acc, now):
                continue
            if any(getattr(acc, f) is not None and getattr(acc, f) > now
                   for f in ("cool_until", "breaker_until", "degrade_until")):
                continue
            healthy.append(acc)
        for cfg in cfgs:
            free = float(cfg.credit_multiplier or 0) == 0
            funded = healthy if free else [a for a in healthy if (a.balance_remain or 0) > 0]
            blocked = all_cooled.get(cfg.model_id, set())
            available = [a for a in funded if a.id not in blocked
                         and not POOL.inflight.full(POOL.key_for(a), POOL.limit_for(a))]
            if not available:
                continue
            out.append({
                "platform": platform,
                "model": cfg.model_id,
                "free": free,
                "available_accounts": len(available),
            })
    out.sort(key=lambda x: (not x["free"], -x["available_accounts"], x["model"]))
    return out[:8]


def _account_states(accounts: list, now: datetime) -> dict:
    """账号 -> {active, login_dead, account_cooling}（一次扫描，供总览复用）。"""
    from admin.routers.proxy import _looks_login_dead

    out = {}
    for acc in accounts:
        active = (acc.status or "") == "active"
        out[acc.id] = {
            "active": active,
            "login_dead": _looks_login_dead(acc, now) if active else True,
            "account_cooling": any(
                getattr(acc, f) is not None and getattr(acc, f) > now
                for f in ("cool_until", "breaker_until", "degrade_until")),
        }
    return out


def _usage_by_model(db, since: datetime, until: datetime) -> dict:
    """{model: {account_id: tokens}}（批量一次查询）。"""
    rows = (db.query(UsageLog.model, UsageLog.account_id, func.sum(UsageLog.total_tokens))
            .filter(UsageLog.error_kind.in_(("", "success")),
                    UsageLog.created_at >= since,
                    UsageLog.created_at <= until,
                    UsageLog.model != "")
            .group_by(UsageLog.model, UsageLog.account_id).all())
    out: dict = {}
    for model, aid, tokens in rows:
        if aid is None:
            continue
        out.setdefault(model, {})[int(aid)] = int(tokens or 0)
    return out


def health_overview(db, *, platform: str = "", now: datetime | None = None,
                    include_disabled: bool = False) -> dict:
    """全部模型的健康总览（一次取数，批量聚合，供「模型健康」页使用）。"""
    from admin.pool import POOL

    now = now or datetime.utcnow()
    estimate, estimate_source = quota_estimate()
    cfgs = db.query(ModelConfig).filter(ModelConfig.level == "system").all()
    accounts = db.query(Account).options(defer(Account.auth_json)).all()
    states = _account_states(accounts, now)
    by_platform_accounts: dict = {}
    for acc in accounts:
        plat = acc.platform or "workbuddy"
        by_platform_accounts.setdefault(plat, []).append(acc)

    cooldown_rows = (db.query(AccountModelCooldown)
                     .filter(AccountModelCooldown.until > now).all())
    cooldown_by_model: dict = {}
    for row in cooldown_rows:
        cooldown_by_model.setdefault(row.model, []).append(row)

    used_24h = _usage_by_model(db, now - timedelta(hours=24), now)
    used_today = _usage_by_model(db, _cn_midnight_utc(now), now)

    cfg_by_model: dict = {}
    for cfg in cfgs:
        cfg_by_model.setdefault(cfg.model_id, []).append(cfg)

    models = set(cfg_by_model) | set(cooldown_by_model)
    if not include_disabled:
        models = {m for m in models
                  if any(int(c.enabled or 0) == 1 for c in cfg_by_model.get(m, []))
                  or m in cooldown_by_model}

    waf_active = bool(POOL.waf.remaining())
    items = []
    for model in sorted(models):
        model_cfg = cfg_by_model.get(model, [])
        platform_ids = sorted({(c.platform or "workbuddy") for c in model_cfg})
        if platform:
            platform_ids = [p for p in platform_ids if p == platform]
        if not platform_ids:
            # 没有任何启用/禁用配置、但有冷却残留的模型（历史行），只按默认平台展示。
            if not model_cfg and not platform:
                platform_ids = ["workbuddy"]
            else:
                continue
        model_rows = [r for r in cooldown_by_model.get(model, [])
                      if (r.account_id in states)]
        platform_map: dict = {}
        total_available = 0
        cooling_platforms = []
        earliest = None
        total_used_24h = 0
        total_est_remaining = 0
        total_quota_min = 0
        total_quota_max = 0
        for plat in platform_ids:
            cfg = next((c for c in model_cfg
                        if (c.platform or "workbuddy") == plat), None)
            enabled = cfg is not None and int(cfg.enabled or 0) == 1
            free = cfg is not None and float(cfg.credit_multiplier or 0) == 0
            plat_accounts = by_platform_accounts.get(plat, [])
            eligible = []
            for acc in plat_accounts:
                st = states[acc.id]
                if not st["active"] or st["login_dead"] or st["account_cooling"]:
                    continue
                if not free and not (acc.balance_remain or 0) > 0:
                    continue
                eligible.append(acc)
            plat_cool = [r for r in model_rows
                         if r.account_id in {a.id for a in plat_accounts}]
            blocked_ids = {r.account_id for r in plat_cool}
            available = []
            for acc in eligible:
                if acc.id in blocked_ids:
                    continue
                if POOL.inflight.full(POOL.key_for(acc), POOL.limit_for(acc)):
                    continue
                available.append(acc)
            used_platform = sum(used_24h.get(model, {}).get(a.id, 0) for a in plat_accounts)
            used_today_platform = sum(used_today.get(model, {}).get(a.id, 0)
                                      for a in plat_accounts)
            # 每平台独立取预估上限：免费 50M、积分/付费 150M~200M（动态窗口）。
            p_estimate, p_source = quota_estimate(free=free)
            p_min, p_max = paid_quota_interval() if not free else (p_estimate, p_estimate)
            est_remaining = sum(max(0, p_estimate - used_24h.get(model, {}).get(a.id, 0))
                                for a in available)
            earliest_plat = min((r.until for r in plat_cool if r.until), default=None)
            cooldowns = []
            for r in plat_cool:
                acc = next((a for a in plat_accounts if a.id == r.account_id), None)
                code, message = _cooldown_message(r)
                cooldowns.append({
                    "account_id": r.account_id,
                    "account_name": (acc.name or acc.uid or f"#{r.account_id}") if acc else f"#{r.account_id}",
                    "kind": r.kind or "",
                    "kind_label": kind_label(r.kind or ""),
                    "until": _iso_utc(r.until),
                    "until_cn": _fmt_cn(r.until),
                    "remaining_seconds": max(0, int((r.until - now).total_seconds())) if r.until else 0,
                    "reset_source": r.reset_source or "",
                    "upstream_code": code,
                    "upstream_message": message,
                    "used_24h_tokens": used_24h.get(model, {}).get(r.account_id, 0),
                })
            if not enabled:
                status = "disabled"
            elif waf_active:
                status = "waf_paused"
            elif not eligible:
                status = "no_accounts"
            elif not available and cooldowns:
                status = "cooling"
            elif not available:
                status = "busy"
            else:
                status = "ready"
            platform_map[plat] = {
                "platform": plat,
                "enabled": enabled,
                "free": free,
                "status": status,
                "total_accounts": len(plat_accounts),
                "eligible_accounts": len(eligible),
                "available_accounts": len(available) if enabled and not waf_active else 0,
                "limited_accounts": len(plat_cool),
                "cooldowns": cooldowns,
                "earliest_model_recovery": _iso_utc(earliest_plat),
                "earliest_model_recovery_cn": _fmt_cn(earliest_plat),
                "used_24h_tokens": used_platform,
                "used_today_tokens": used_today_platform,
                "quota_estimate_tokens": p_estimate,
                "quota_estimate_min_tokens": p_min,
                "quota_estimate_max_tokens": p_max,
                "quota_estimate_source": p_source,
                "quota_window_hours": 24,
                "est_remaining_tokens": est_remaining if enabled and not waf_active else 0,
            }
            total_available += platform_map[plat]["available_accounts"]
            total_used_24h += used_platform
            total_est_remaining += platform_map[plat]["est_remaining_tokens"]
            total_quota_min += p_min
            total_quota_max += p_max
            if cooldowns or status in ("no_accounts",):
                cooling_platforms.append(plat)
            if earliest_plat and (earliest is None or earliest_plat < earliest):
                earliest = earliest_plat
        enabled_any = any(p["enabled"] for p in platform_map.values())
        free_any = all(p["free"] for p in platform_map.values() if p["enabled"]) if platform_map else False
        if not enabled_any:
            status = "disabled"
        elif total_available > 0:
            status = "ready"
        elif waf_active:
            status = "waf_paused"
        elif any(p["status"] == "cooling" for p in platform_map.values()):
            status = "cooling"
        elif any(p["status"] == "busy" for p in platform_map.values()):
            status = "busy"
        else:
            status = "no_accounts"
        enabled_count = sum(1 for p in platform_map.values() if p["enabled"])
        items.append({
            "model": model,
            "enabled": enabled_any,
            "enabled_platforms": enabled_count,
            "platform_count": len(platform_map),
            "free": free_any,
            "status": status,
            "available_accounts": total_available,
            "eligible_accounts": sum(p["eligible_accounts"] for p in platform_map.values()),
            "limited_accounts": sum(p["limited_accounts"] for p in platform_map.values()),
            "used_24h_tokens": total_used_24h,
            "used_today_tokens": sum(p["used_today_tokens"] for p in platform_map.values()),
            "quota_estimate_tokens": total_quota_max or estimate,
            "quota_estimate_min_tokens": total_quota_min,
            "quota_estimate_max_tokens": total_quota_max or estimate,
            "quota_estimate_source": estimate_source,
            "quota_window_hours": 24,
            "est_remaining_tokens": total_est_remaining,
            "earliest_model_recovery": _iso_utc(earliest),
            "earliest_model_recovery_cn": _fmt_cn(earliest),
            "platforms": platform_map,
        })

    totals = {
        "models": len(items),
        "ready": sum(1 for i in items if i["status"] == "ready"),
        "cooling": sum(1 for i in items if i["status"] == "cooling"),
        "unavailable": sum(1 for i in items if i["status"] in ("no_accounts", "busy")),
        "disabled": sum(1 for i in items if i["status"] == "disabled"),
    }
    p_min, p_max = paid_quota_interval()
    return {
        "items": items,
        "totals": totals,
        "quota_estimate_tokens": p_max,
        "quota_estimate_source": estimate_source,
        "quota_window_hours": 24,
        "quota_free_estimate_tokens": quota_estimate(free=True)[0],
        "quota_paid_min_tokens": p_min,
        "quota_paid_max_tokens": p_max,
        "checked_at": _iso_utc(now),
        "checked_at_cn": _fmt_cn(now),
        "platform": platform,
    }


def diagnose_model(model: str, platforms: list[str] | None = None) -> dict | None:
    """只读诊断，任何异常返回 None（诊断不能拖垮主错误路径）。

    ``platforms`` 限定只关注哪些平台（网关请求默认只看承接该请求的
    ``workbuddy``），避免错误提示里塞进 codar / deepai 等无关平台的空行。
    """
    if not model:
        return None
    try:
        from admin.db import SessionLocal

        db = SessionLocal()
        try:
            snap = model_status(db, model)
            if platforms:
                wanted = set(platforms)
                snap["platforms"] = {k: v for k, v in snap["platforms"].items() if k in wanted}
                snap["alternatives"] = [a for a in snap.get("alternatives", [])
                                        if a.get("platform") in wanted]
                snap["summary"] = _summary_text(
                    model, snap["platforms"], snap["quota_estimate_tokens"],
                    snap["quota_estimate_source"], snap.get("alternatives"))
            return snap
        finally:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        return None
