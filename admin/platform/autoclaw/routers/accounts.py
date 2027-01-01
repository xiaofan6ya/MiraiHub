"""AutoClaw 管理接口（`/api/autoclaw/*`）。

与其它平台同形的「通用面板」入口都在这里：扫描本机 / 导入本地 / 导入文本 /
刷新配额 / 分段探活 / 导出 / 用量 / 概览 / 模型目录。
**不提供「授权登录」**：AutoClaw 的登录是客户端内的 OAuth（`zcode://oauth/callback`
回调到 Electron 自定义协议），网关侧没有可复用的回调通道，所以凭证只有
「扫描本机」和「导入」两条路（`auth_mode="local-scan"`）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from admin.db import get_db
from admin.models import Account
from admin.platform.autoclaw.core import client, endpoints, paths
from admin.platform.autoclaw.services import accounts as autoclaw_accounts
from admin.security import require_admin

logger = logging.getLogger("admin.platform.autoclaw.routers")

PUBLIC = endpoints.PUBLIC
router = APIRouter(prefix="/api/autoclaw", tags=["autoclaw"])


class ImportIn(BaseModel):
    text: str = ""


class ImportLocalIn(BaseModel):
    """通用扫描确认弹窗的入参（`{uids, all}`）。"""

    uids: list[str] = []
    all: bool = False


class AccountPatch(BaseModel):
    status: str | None = None
    name: str | None = None


def _account_or_404(db, account_id: int) -> Account:
    account = (db.query(Account)
               .filter(Account.id == int(account_id),
                       Account.platform == PUBLIC).first())
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    return account


@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": PUBLIC,
        "label": "AutoClaw（智谱）",
        "auth_mode": "local-scan",
        "capabilities": {
            "scan": True,
            "import": True,
            "import_file": True,
            "device_auth": False,
            "checkin": True,
            "keepalive": True,
            "credits": True,
            "inject": False,
        },
        "userdata": paths.userdata_dirs(),
        "installs": paths.install_dirs(),
        "version": paths.client_version(),
        "channel": paths.channel(),
        "note": ("凭证来自 AutoClaw 客户端的 OSCrypt v10 密文（DPAPI 绑用户），"
                 "只能「扫描本机」或粘贴 accessToken 导入；"
                 "对话面走 Anthropic Messages 协议"),
        "checkin": {"supported": True,
                    "summary": "每日签到（/asset-operation/api/v2/checkin/*）"},
    }


@router.get("/accounts")
def list_accounts(_: bool = Depends(require_admin), db=Depends(get_db)):
    return {"platform": PUBLIC,
            "items": [autoclaw_accounts.public_view(row)
                      for row in autoclaw_accounts.accounts_for(db)]}


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    result = autoclaw_accounts.scan_local()
    result["can_import"] = any(item.get("readable") for item in result["items"])
    return result


@router.post("/import-local")
def import_local(body: ImportLocalIn, _: bool = Depends(require_admin),
                 db=Depends(get_db)):
    uids = None if (body.all or not body.uids) else body.uids
    result = autoclaw_accounts.import_local(db, uids)
    result["platform"] = PUBLIC
    if result.get("imported"):
        _invalidate_catalog()
    return result


@router.post("/import")
def import_accounts(body: ImportIn, _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="没有提供任何凭证")
    result = autoclaw_accounts.import_batch(db, body.text)
    result["platform"] = PUBLIC
    if result.get("added") or result.get("updated"):
        _invalidate_catalog()
    return result


@router.post("/import-file")
def import_file(payload: dict, _: bool = Depends(require_admin),
                db=Depends(get_db)):
    """按路径导入（通用面板的「从文件导入」）。"""
    import os

    path = str((payload or {}).get("path") or "").strip()
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=400, detail="文件不存在：%s" % path)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError as exc:
        raise HTTPException(status_code=400, detail="读文件失败：%s" % exc)
    result = autoclaw_accounts.import_batch(db, text)
    result["platform"] = PUBLIC
    if result.get("added") or result.get("updated"):
        _invalidate_catalog()
    return result


@router.post("/accounts/{account_id}/refresh")
def refresh_account(account_id: int, _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    account = _account_or_404(db, account_id)
    try:
        result = autoclaw_accounts.sync_quota(db, account)
    except client.UpstreamError as exc:
        raise HTTPException(status_code=502, detail=exc.message)
    finally:
        _invalidate_catalog()
    return {"ok": True, "remain": result.get("remain"),
            "total": result.get("total"), "models": result.get("models"),
            "points": result.get("points", 0)}


@router.post("/accounts/{account_id}/test")
def test_account(account_id: int, _: bool = Depends(require_admin),
                 db=Depends(get_db)):
    _account_or_404(db, account_id)
    result = _ops().health(db, account_id)
    return {"ok": bool(result.get("ok")), "steps": result.get("steps") or {}}


@router.post("/accounts/{account_id}/checkin")
def checkin_account(account_id: int, _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    """单号每日签到（幂等：已签直接回 already_claimed）。"""
    account = _account_or_404(db, account_id)
    result = _ops().checkin_account(db, account)
    return {"ok": bool(result.get("ok")), "account_id": account_id,
            "checkin": result, "summary": result.get("summary")
            or result.get("reason") or ""}


@router.get("/checkin/status")
def checkin_status(account_id: int = 0, _: bool = Depends(require_admin),
                   db=Depends(get_db)):
    """签到状态：不传 account_id 时返回整池汇总。"""
    account = _account_or_404(db, account_id)
    token = autoclaw_accounts.ensure_token(db, account)
    card = client.fetch_checkin_card(autoclaw_accounts.token_of(token),
                                     account_id=account_id)
    return {"ok": True, "account_id": account_id, "card": card}


@router.post("/accounts/{account_id}/refresh-credits")
def refresh_account_credits(account_id: int, _: bool = Depends(require_admin),
                            db=Depends(get_db)):
    """单号刷新积分到期快照（写 credits_* 列 + resources）。"""
    account = _account_or_404(db, account_id)
    try:
        result = autoclaw_accounts.refresh_credits(db, account)
    except client.UpstreamError as exc:
        raise HTTPException(status_code=502, detail=exc.message)
    return {"ok": bool(result.get("ok")), "account_id": account_id,
            **result}


@router.patch("/accounts/{account_id}")
def patch_account(account_id: int, body: AccountPatch,
                  _: bool = Depends(require_admin), db=Depends(get_db)):
    account = _account_or_404(db, account_id)
    if body.status:
        account.status = body.status
    if body.name:
        account.name = body.name
    db.commit()
    return {"ok": True}


@router.delete("/accounts/{account_id}")
def delete_account(account_id: int, _: bool = Depends(require_admin),
                   db=Depends(get_db)):
    account = _account_or_404(db, account_id)
    db.delete(account)
    db.commit()
    return {"ok": True}


@router.get("/models")
def list_models(_: bool = Depends(require_admin), db=Depends(get_db),
                refresh: bool = False):
    """模型目录（缓存 → 号池快照 → 内置）。"""
    from admin.platform.autoclaw import gateway as gw

    models = gw.catalog(db, force=refresh)
    return {"platform": PUBLIC, "count": len(models),
            "source": gw._catalog_cache.get("source") or "",
            "items": models}


@router.get("/overview")
def overview(_: bool = Depends(require_admin), db=Depends(get_db)):
    from admin.platform.autoclaw.platform_gateway import AutoclawGateway

    return {"cards": AutoclawGateway().overview_cards(db)}


@router.get("/usage")
def usage(limit: int = 50, _: bool = Depends(require_admin),
          db=Depends(get_db)):
    from admin.models import UsageLog

    rows = (db.query(UsageLog).filter(UsageLog.platform == PUBLIC)
            .order_by(UsageLog.id.desc())
            .limit(max(1, min(limit, 200))).all())
    return {"platform": PUBLIC, "recent": [
        {"id": row.id, "model": row.model, "credits": row.credits,
         "created_at": row.created_at.isoformat() if row.created_at else None}
        for row in rows]}


@router.get("/export")
def export_accounts(request: Request, mode: str = "plain",
                    _: bool = Depends(require_admin), db=Depends(get_db)):
    """导出：`plain`=脱敏清单（默认）/ `backup`=含凭证（需二次确认）。"""
    from admin import export_guard

    full = export_guard.guard_secret_export(
        request, "autoclaw export", export_guard.wants_secrets(mode == "backup"))
    mode = "backup" if full else "plain"
    rows = autoclaw_accounts.accounts_for(db)
    accounts = []
    for row in rows:
        if mode == "plain":
            view = autoclaw_accounts.public_view(row)
            accounts.append({key: view[key] for key in
                             ("id", "name", "uid", "email", "status",
                              "balance_remain", "balance_total")})
        else:
            accounts.append({"id": row.id, "name": row.name, "uid": row.uid,
                             "status": row.status,
                             "item": row.auth_json})
    return {"platform": PUBLIC, "format": "autoclaw-" + mode,
            "count": len(accounts), "accounts": accounts}


def _ops():
    from admin.platform.autoclaw.platform_gateway import AutoclawAccountOps

    return AutoclawAccountOps()


def _invalidate_catalog() -> None:
    try:
        from admin.platform.autoclaw import gateway as gw

        gw.invalidate_catalog()
    except Exception:  # noqa: BLE001 - 缓存失效失败不影响接口结果
        pass
