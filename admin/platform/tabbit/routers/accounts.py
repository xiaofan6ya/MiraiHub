"""Tabbit credential import/export. All endpoints require administrator auth."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from admin.db import get_db
from admin.security import require_admin
from admin.platform.tabbit.services import accounts
from admin.platform.tabbit.platform_gateway import TabbitAccountOps

router = APIRouter(prefix="/api/tabbit", tags=["tabbit"], dependencies=[Depends(require_admin)])


class ImportIn(BaseModel):
    text: str = ""
    files: list[str] = []


@router.get("/meta")
def meta():
    return {"platform": "tabbit", "auth_mode": "import-only",
            "auth_explain": "粘贴 token|next_auth|device_id 或 JSON 凭证；不扫描浏览器。",
            "quota_kind": "unknown", "tool_calling": "emulated"}


@router.get("/accounts")
def list_accounts(db=Depends(get_db)):
    return {"platform": "tabbit", "items": TabbitAccountOps().list(db)}


@router.post("/import")
def import_accounts(body: ImportIn, db=Depends(get_db)):
    if not body.text.strip():
        raise HTTPException(400, "请粘贴 Tabbit 凭证")
    return accounts.import_batch(db, body.text)


@router.post("/export")
def export_accounts(body: dict, db=Depends(get_db)):
    return TabbitAccountOps().export(db, body.get("ids"))


@router.post("/accounts/{account_id}/refresh")
def refresh_account(account_id: int, db=Depends(get_db)):
    result = TabbitAccountOps().refresh(db, account_id)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error") or "刷新失败")
    return result


@router.post("/accounts/{account_id}/test")
def health(account_id: int, db=Depends(get_db)):
    return TabbitAccountOps().health(db, account_id)
