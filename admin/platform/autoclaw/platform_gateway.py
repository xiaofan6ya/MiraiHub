"""AutoClaw 管理契约实现（Gateway / AccountOps / ClientProbe / 定时任务）。

冷路径：账号池 11 项操作、保活与额度刷新任务、客户端探测、概览卡片。
转发热路径在 `gateway.py`。
"""
from __future__ import annotations

import json
import logging

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.autoclaw.core import client, endpoints, paths
from admin.platform.autoclaw.services import accounts as autoclaw_accounts

logger = logging.getLogger("admin.platform.autoclaw.platform_gateway")

PUBLIC = endpoints.PUBLIC


# ---------------------------------------------------------------------------
# 定时任务
# ---------------------------------------------------------------------------
def _run_keepalive(db: Session, schedule=None) -> dict:
    """批量保活：临期（<2 小时）的号先续期，避免在线请求撞上续期。

    续期只在网关侧生效（客户端自己续自己的票），因此这里的收益是
    「保证号池里的票不过期」，而不是「回写客户端」。
    """
    import time as _time

    from admin.platform.shared import run_account_batch

    rows = autoclaw_accounts.accounts_for(db)
    horizon = (_time.time() + 2 * 3600) * 1000
    ids = []
    for row in rows:
        if row.status != "active":
            continue
        data = autoclaw_accounts.credentials_of(row)
        expires = autoclaw_accounts.expires_at_ms_of(data)
        if not expires or expires < horizon:
            ids.append(int(row.id or 0))
    if not ids:
        return {"ok": True, "checked": len(rows), "renewed": 0,
                "summary": "没有临期凭证（<2 小时）"}

    renewed = {"n": 0}

    def worker(session: Session, account) -> dict:
        data = autoclaw_accounts.credentials_of(account)
        refresh = autoclaw_accounts.refresh_token_of(data)
        if not refresh:
            return {"ok": False, "error": "缺 refresh_token"}
        grant = client.refresh_credential(
            refresh, autoclaw_accounts.device_id_of(data),
            account_id=int(account.id or 0))
        data = dict(data)
        data["access_token"] = endpoints.bearer_of(grant["access_token"])
        if grant.get("refresh_token"):
            data["refresh_token"] = endpoints.bearer_of(grant["refresh_token"])
        data["expires_at_ms"] = endpoints.expires_at_ms(data["access_token"])
        import json
        from datetime import datetime

        account.auth_json = json.dumps(data, ensure_ascii=False)
        account.last_sync_at = datetime.utcnow()
        session.commit()
        renewed["n"] += 1
        return {"ok": True}

    run_account_batch(ids, worker, label="autoclaw-keepalive")
    return {"ok": True, "checked": len(rows), "renewed": renewed["n"],
            "summary": "续期 %d 个账号" % renewed["n"]}


def _run_checkin(db: Session, schedule=None) -> dict:
    """每日签到：逐号查卡，未领才发 claim（幂等，重复跑安全）。"""
    from admin.platform.shared import run_account_batch

    rows = autoclaw_accounts.accounts_for(db)
    ids = [int(row.id or 0) for row in rows if row.status == "active"]
    if not ids:
        return {"ok": True, "checked": 0, "claimed": 0,
                "summary": "没有 active 账号"}

    stats = {"claimed": 0, "already": 0, "failed": 0, "amount": 0}
    details: list[dict] = []
    lock = __import__("threading").Lock()

    def worker(session: Session, account) -> dict:
        result = autoclaw_accounts.checkin_account(session, account)
        with lock:
            if result.get("ok") and result.get("status") in (
                    "success", "partial_success"):
                stats["claimed"] += 1
                stats["amount"] += int(result.get("amount") or 0)
            elif result.get("status") == "already_claimed":
                stats["already"] += 1
            else:
                stats["failed"] += 1
            details.append({"account_id": int(account.id or 0),
                            "name": account.name,
                            "ok": bool(result.get("ok")),
                            "status": result.get("status") or "",
                            "amount": int(result.get("amount") or 0),
                            "reason": result.get("reason") or ""})
        return result

    run_account_batch(ids, worker, label="autoclaw-checkin")
    summary = "签到 %d 个（新签 %d / 已签 %d / 失败 %d，共 +%d 积分）" % (
        len(ids), stats["claimed"], stats["already"], stats["failed"],
        stats["amount"])
    return {"ok": stats["failed"] == 0, "checked": len(ids),
            "claimed": stats["claimed"], "already": stats["already"],
            "failed": stats["failed"], "amount": stats["amount"],
            "details": details[:30], "summary": summary}


def _run_refresh_credits(db: Session, schedule=None) -> dict:
    """刷新积分钱包 / 积分到期（写 credits_* 列 + 逐包 resources 快照）。"""
    from admin.platform.shared import run_account_batch

    rows = autoclaw_accounts.accounts_for(db)
    ids = [int(row.id or 0) for row in rows if row.status == "active"]
    if not ids:
        return {"ok": True, "refreshed": 0, "summary": "没有 active 账号"}

    stats = {"ok": 0, "failed": 0, "expiring": 0, "points": 0}

    def worker(session: Session, account) -> dict:
        try:
            result = autoclaw_accounts.refresh_credits(session, account)
            stats["ok"] += 1
            stats["points"] += int(result.get("total_points") or 0)
            stats["expiring"] += int(result.get("expiring_points") or 0)
            return {"ok": True, **result}
        except client.UpstreamError as exc:
            stats["failed"] += 1
            return {"ok": False, "error": exc.message}

    run_account_batch(ids, worker, label="autoclaw-refresh-credits")
    return {"ok": stats["failed"] == 0, "refreshed": stats["ok"],
            "failed": stats["failed"], "expiring_points": stats["expiring"],
            "total_points": stats["points"],
            "summary": "刷新 %d 个账号积分到期（总 %d / 临期 %d）" % (
                stats["ok"], stats["points"], stats["expiring"])}


def _run_refresh_quota(db: Session, schedule=None) -> dict:
    """刷新模型目录 + 配额 + 点数 + 积分到期（顺带把目录缓存失效）。"""
    from admin.platform.shared import run_account_batch

    rows = autoclaw_accounts.accounts_for(db)
    ids = [int(row.id or 0) for row in rows if row.status == "active"]
    if not ids:
        return {"ok": True, "refreshed": 0, "summary": "没有 active 账号"}

    def worker(session: Session, account) -> dict:
        result = autoclaw_accounts.sync_quota(session, account)
        return {"ok": bool(result.get("ok")), "remain": result.get("remain")}

    run_account_batch(ids, worker, label="autoclaw-refresh-quota")
    try:
        from admin.platform.autoclaw import gateway as _gateway

        _gateway.invalidate_catalog()
    except Exception:  # noqa: BLE001 - 缓存失效失败不影响刷新结果
        pass
    return {"ok": True, "refreshed": len(ids),
            "summary": "刷新 %d 个账号的模型目录与配额" % len(ids)}


TASKS = {
    "autoclaw_checkin": _run_checkin,
    "autoclaw_keepalive": _run_keepalive,
    "autoclaw_refresh_credits": _run_refresh_credits,
    "autoclaw_refresh_quota": _run_refresh_quota,
}


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------
class AutoclawAccountOps:
    """账号池 11 项操作（Gateway 契约 §AccountOps）。"""

    def list(self, db: Session) -> list[dict]:
        return [autoclaw_accounts.public_view(row)
                for row in autoclaw_accounts.accounts_for(db)]

    def scan(self) -> dict:
        return autoclaw_accounts.scan_local()

    def import_local(self, db: Session) -> dict:
        return autoclaw_accounts.import_local(db)

    def import_record(self, db: Session, record: dict):
        return autoclaw_accounts.import_record(db, record)

    def refresh(self, db: Session, account_id: int, *, force: bool = False) -> dict:
        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PUBLIC).first()
        if account is None:
            return {"ok": False, "error": "账号不存在"}
        result = autoclaw_accounts.sync_quota(db, account)
        try:
            from admin.platform.autoclaw import gateway as _gateway

            _gateway.invalidate_catalog()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": bool(result.get("ok")), "account":
                autoclaw_accounts.public_view(account),
                "remain": result.get("remain"), "total": result.get("total")}

    def keepalive(self, db: Session) -> dict:
        return _run_keepalive(db)

    def checkin(self, db: Session) -> dict:
        """整池每日签到（逐号查卡 / 领取）。"""
        return _run_checkin(db)

    def checkin_account(self, db: Session, account) -> dict:
        """单号签到（供账户页「运行任务」按钮调用）。"""
        return autoclaw_accounts.checkin_account(db, account)

    def refresh_credits(self, db: Session) -> dict:
        """整池积分到期快照刷新。"""
        return _run_refresh_credits(db)

    def refresh_credits_account(self, db: Session, account) -> dict:
        return autoclaw_accounts.refresh_credits(db, account)

    def credit_details(self, db: Session, account_id: int) -> dict:
        """积分到期明细（账号详情抽屉那条接口）。

        返回结构对齐 `admin/routers/accounts.py::_platform_credit_details`：
        `packages`（旧扁平）+ `credits`（新汇总，含 `resources`）。
        """
        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PUBLIC).first()
        if account is None:
            raise ValueError("账号不存在或不属于 AutoClaw")
        snap = {}
        try:
            snap = json.loads(account.credits_snapshot or "{}")
        except Exception:  # noqa: BLE001
            snap = {}
        if not isinstance(snap, dict):
            snap = {}
        resources = snap.get("resources") if isinstance(snap.get("resources"), list) else []
        if not resources:
            try:
                autoclaw_accounts.refresh_credits(db, account)
                snap = json.loads(account.credits_snapshot or "{}")
                resources = snap.get("resources") if isinstance(snap.get("resources"), list) else []
            except Exception as exc:  # noqa: BLE001
                logger.debug("AutoClaw 积分明细实时刷新失败: %s", exc)
        soonest = account.credits_soonest_expire_at
        from datetime import timezone as _tz
        soonest_ms = None
        if soonest is not None:
            soonest_ms = int((soonest if soonest.tzinfo else soonest.replace(tzinfo=_tz.utc)).timestamp() * 1000)
        total_remaining = sum(float(r.get("remaining") or 0) for r in resources)
        total_capacity = sum(float(r.get("total") or 0) for r in resources)
        expiring_soon = sum(float(r.get("remaining") or 0)
                            for r in resources if r.get("expiring_soon"))
        expired = sum(float(r.get("remaining") or 0)
                      for r in resources if r.get("expired"))
        evergreen = sum(float(r.get("remaining") or 0)
                        for r in resources
                        if float(r.get("remaining") or 0) > 0
                        and not r.get("expire_at"))
        updated_at = int(account.credits_synced_at.replace(
            tzinfo=_tz.utc).timestamp() * 1000) if account.credits_synced_at else None
        from admin.billing_services import credits as credit_rules
        packages = [{
            "name": r.get("display_name") or r.get("package_name") or "积分包",
            "total": r.get("total"), "remain": r.get("remaining"),
            "used": r.get("used"), "expire_at": r.get("expire_at"),
            "expire_label": credit_rules.format_expire_at(r.get("expire_at")),
            "expire_date": credit_rules.expire_date_label(r.get("expire_at")),
            "expired": r.get("expired"),
            "expiring_soon": r.get("expiring_soon"),
        } for r in resources]
        return {
            "id": account.id,
            "account": account.name,
            "source": "platform",
            "error": None,
            "collection": None,
            "packages": packages,
            "wallets": snap.get("wallet") or {},
            "credits_summary": snap.get("credits_summary") or {},
            "credits": {
                "ok": True,
                "account_id": account.id,
                "account_name": account.name,
                "updated_at": updated_at,
                "total_capacity": round(total_capacity, 4),
                "total_remaining": round(total_remaining, 4),
                "expiring_soon_remaining": round(expiring_soon, 4),
                "expired_remaining": round(expired, 4),
                "evergreen_remaining": round(evergreen, 4),
                "soonest_expire_at": soonest_ms,
                "soonest_days_left": None,
                "expiring_soon": bool(expiring_soon > 0),
                "expired": bool(expired > 0),
                "expiring_soon_days": 7,
                "unit": "points",
                "resources": resources,
                "all_resources": resources,
            },
        }

    def credits(self, db: Session) -> dict:
        return autoclaw_accounts.summarize(db)

    def usage(self, db: Session, **filters) -> dict:
        from admin.models import UsageLog

        rows = (db.query(UsageLog).filter(UsageLog.platform == PUBLIC)
                .order_by(UsageLog.id.desc()).limit(50).all())
        return {"platform": PUBLIC, "recent": [
            {"id": row.id, "model": row.model, "credits": row.credits,
             "created_at": row.created_at.isoformat() if row.created_at else None}
            for row in rows]}

    def health(self, db: Session, account_id: int) -> dict:
        """分段健康检查：凭证 → 目录 → 配额 → 对话。

        「对话」一段回 `policy` 时（406）需要先看请求体是否带 AutoClaw 首行与
        `max_tokens>=10000`：转发链路已由 `gateway._prepare_autoclaw_body()`
        补齐；这里保留 `kind` 与原文让面板照实显示。
        """
        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PUBLIC).first()
        if account is None:
            return {"ok": False, "error": "账号不存在"}
        steps: dict = {}
        try:
            data = autoclaw_accounts.ensure_token(db, account)
        except client.UpstreamError as exc:
            return {"ok": False, "steps": {"token": {"ok": False,
                                                     "kind": exc.kind,
                                                     "message": exc.message}}}
        token = autoclaw_accounts.token_of(data)
        expires = autoclaw_accounts.expires_at_ms_of(data)
        steps["token"] = {"ok": bool(token),
                          "detail": ("有效期至 %s"
                                     % endpoints.credential_expiry_text(expires))
                          if expires else "上游未给出有效期"}
        try:
            models = client.fetch_catalog(token, account_id=int(account.id or 0))
            steps["catalog"] = {"ok": bool(models),
                                "detail": "发现 %d 个模型" % len(models)}
        except client.UpstreamError as exc:
            steps["catalog"] = {"ok": False, "kind": exc.kind,
                                "message": exc.message}
        try:
            quota = client.fetch_quota(token, account_id=int(account.id or 0))
            remain = sum(float(row.get("remain") or 0) for row in quota)
            steps["quota"] = {"ok": bool(quota),
                              "detail": "剩余 %s / %s（%d 项）"
                                        % (round(remain, 2),
                                           round(sum(float(r.get("total") or 0)
                                                     for r in quota), 2),
                                           len(quota))}
        except client.UpstreamError as exc:
            steps["quota"] = {"ok": False, "kind": exc.kind, "message": exc.message}
        model = (models[0]["id"] if models else
                 next(iter(endpoints.DEFAULT_MODELS), "zai_auto"))
        try:
            message = client.probe_chat(token, model,
                                        account_id=int(account.id or 0))
            steps["chat"] = {"ok": isinstance(message, dict)
                             and message.get("type") == "message",
                             "detail": "模型 %s" % model}
        except client.UpstreamError as exc:
            steps["chat"] = {"ok": False, "kind": exc.kind,
                             "message": exc.message}
        return {"ok": all(step.get("ok") for step in steps.values()),
                "steps": steps}

    def inject(self, db: Session, account_id: int) -> dict:
        return {"supported": False,
                "message": "AutoClaw 登录态是 OSCrypt v10 密文（DPAPI 绑用户），"
                           "客户端用 revision 做写入校验，外部注入会触发重新登录；"
                           "请直接在客户端登录后用「扫描本机」导入"}

    def export(self, db: Session, ids=None) -> dict:
        rows = autoclaw_accounts.accounts_for(db)
        if ids:
            want = {int(i) for i in ids}
            rows = [row for row in rows if int(row.id or 0) in want]
        items = []
        for row in rows:
            items.append({
                "platform": PUBLIC,
                "uid": row.uid,
                "name": row.name,
                "realm": row.domain or "",
                "credential": autoclaw_accounts.credentials_of(row),
            })
        return {"format": "autoclaw-backup", "version": 1, "items": items}


# ---------------------------------------------------------------------------
# 客户端探测
# ---------------------------------------------------------------------------
class AutoclawClientProbe:
    """客户端探测：安装目录（版本）与运行数据目录（凭证）。"""

    def dirs(self) -> list[str]:
        return paths.userdata_dirs() or paths.install_dirs()

    def probe(self) -> dict:
        installs = paths.install_dirs()
        return {"platform": PUBLIC,
                "installs": installs,
                "version": paths.client_version(),
                "chromium": paths.chromium_version(),
                "channel": paths.channel(),
                "userdata": paths.userdata_dirs(),
                "credentials": len(paths.credential_files())}

    def schema(self) -> list[dict]:
        """没有可改项：客户端参数全在它自己的设置里，网关只做只读探测。"""
        return []

    def read(self, key: str):
        if key == "version":
            return paths.client_version()
        if key == "channel":
            return paths.channel()
        if key == "userdata":
            return paths.userdata_dirs()
        if key == "installs":
            return paths.install_dirs()
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False,
                "message": "AutoClaw 客户端参数为只读探测"}


# ---------------------------------------------------------------------------
# Gateway
# ---------------------------------------------------------------------------
class AutoclawGateway:
    """Gateway 管理契约实现（转发方法委托 gateway.py）。"""

    platform_id = PUBLIC

    def __init__(self, realm: str = ""):
        self.realm = realm

    # ---- 转发（热路径委托） ----
    def chat_completions(self, request, body):
        from admin.platform.autoclaw import gateway
        return gateway._forward_openai_via_anthropic(
            gateway.bridge.openai_request_to_anthropic(body), request)

    def responses(self, request, body):
        from admin.platform.autoclaw import gateway
        return gateway.responses(request)

    def messages(self, request, body):
        from admin.platform.autoclaw import gateway
        return gateway._forward_anthropic(body, request)

    def count_tokens(self, request, body):
        from admin.platform.autoclaw import gateway
        return gateway.count_tokens(request)

    def list_models(self, request):
        from admin.platform.autoclaw import gateway
        return gateway.list_models(request)

    def balance(self, request):
        from admin.platform.autoclaw import gateway
        return gateway.balance(request)

    # ---- 管理契约 ----
    def account_ops(self) -> AutoclawAccountOps:
        return AutoclawAccountOps()

    def task_runners(self) -> dict:
        return dict(TASKS)

    def client_probe(self) -> AutoclawClientProbe:
        return AutoclawClientProbe()

    def account_extras(self, db: Session, accounts) -> dict:
        """账号池每行附加：积分到期（快照里已采集的，不额外打上游）。"""
        out: dict = {}
        for account in accounts or []:
            try:
                snap = json.loads(account.credits_snapshot or "{}")
            except Exception:  # noqa: BLE001
                snap = {}
            if not isinstance(snap, dict):
                snap = {}
            resources = snap.get("resources") if isinstance(snap.get("resources"), list) else []
            out[int(account.id)] = {
                "points_total": int(snap.get("points_total") or 0),
                "points_expiring": int(snap.get("points_expiring") or 0),
                "points_expiring_soon": round(float(snap.get("expiring_soon_remaining") or 0), 2),
                "points_soonest_expire_at": snap.get("soonest_expire_at"),
                "points_package_count": len(resources),
                "credits_synced_at": account.credits_synced_at.isoformat()
                if account.credits_synced_at else None,
            }
        return out

    def overview_cards(self, db: Session) -> list[dict]:
        summary = autoclaw_accounts.summarize(db)
        try:
            from admin.platform.autoclaw import gateway as _gateway

            models = len(_gateway.catalog(db))
        except Exception:  # noqa: BLE001 - 卡片不许因为目录失败而打不开
            models = 0
        return [
            {"key": "accounts", "label": "账号总数",
             "value": summary["accounts"],
             "sub": "启用 %d" % summary["active"],
             "icon": "fa-users", "tone": ""},
            {"key": "quota", "label": "剩余配额",
             "value": "{:,.0f}".format(summary["remain_quota"]),
             "sub": "总额 %s" % "{:,.0f}".format(summary["total_quota"]),
             "icon": "fa-wallet", "tone": "brand"},
            {"key": "models", "label": "可用模型",
             "value": models,
             "sub": "目录随账号权限变化",
             "icon": "fa-cubes", "tone": ""},
        ]


gateway = AutoclawGateway("")
