"""Tabbit account import and read-only catalog snapshots."""
from __future__ import annotations

import json
from datetime import datetime

from admin.models import Account, ModelConfig
from admin.platform.tabbit.core import client
from admin.security import clean_display_name

PLATFORM = "tabbit"


def credentials_of(account):
    data = json.loads(account.auth_json or "{}")
    return client.parse_credentials(data)


def accounts_for(db, key=None):
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if key is not None:
        from admin.account_binding import scope_accounts
        query = scope_accounts(query, key=key)
    return query.order_by(Account.id).all()


def _models_of(account):
    try:
        data = json.loads(account.auth_json or "{}")
        client.parse_credentials(data)
        models = data.get("models")
        return models if isinstance(models, list) else []
    except (TypeError, ValueError):
        return []


def eligible_account_ids(db, key, model):
    ids = set()
    for account in accounts_for(db, key=key):
        if account.status == "active" and upstream_model_for(account, model):
            ids.add(int(account.id))
    return ids


def upstream_model_for(account, model):
    for item in _models_of(account):
        if isinstance(item, dict) and item.get("id") == model:
            return str(item.get("upstream_id") or item.get("name") or model)
    return None


def public_view(account):
    # The only public view: raw credentials and device identifiers never leave it.
    return {"id": account.id, "platform": PLATFORM, "uid": account.uid,
            "name": account.name, "realm": "cn", "status": account.status,
            "balance_remain": None, "balance_total": None,
            "quota_supported": False, "has_refresh": False, "auth_mode": "import-only",
            "last_err": account.last_err_msg or "",
            "created_at": account.created_at.isoformat() if account.created_at else None,
            "last_sync_at": account.last_sync_at.isoformat() if account.last_sync_at else None}


def _store_models(db, models):
    for model in models:
        row = db.query(ModelConfig).filter(ModelConfig.platform == PLATFORM,
            ModelConfig.model_id == model["id"], ModelConfig.level == "system").first()
        if row is None:
            row = ModelConfig(platform=PLATFORM, model_id=model["id"], level="system",
                              enabled=1, credit_multiplier=0)
            db.add(row)
        row.upstream_metadata = json.dumps(model, ensure_ascii=False)
        row.description = "Tabbit v1 text; tool calling is emulated; usage and quota may be unavailable"


def import_manual(db, raw, *, name=""):
    try:
        record = json.loads(raw)
    except ValueError:
        record = {"token": raw}
    if isinstance(record, str):
        record = {"token": record}
    if not isinstance(record, dict):
        raise ValueError("Tabbit 手动添加需要单条凭证")
    if name:
        record = {**record, "name": name}
    return import_record(db, record)


def import_record(db, record):
    if isinstance(record, dict):
        item = record.get("item", record)
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except ValueError:
                item = {"token": item}
        if not isinstance(item, dict):
            raise ValueError("Tabbit 导入记录格式无效")
        declared = [record.get("platform"), item.get("platform")]
        if any(value and value != PLATFORM for value in declared):
            raise ValueError("记录属于其他平台")
        name = str(record.get("name") or item.get("name") or "")
    else:
        item, name = record, ""
    credential = client.parse_credentials(item)
    models = client.fetch_models(credential)  # No mutation before authenticated upstream validation.
    account = db.query(Account).filter(Account.platform == PLATFORM,
                                       Account.uid == credential["user_id"]).first()
    created = account is None
    if account is None:
        account = Account(platform=PLATFORM, uid=credential["user_id"], domain="cn",
                          status="active", auth_json="{}")
        db.add(account)
    account.name = clean_display_name(name or account.name or credential["user_id"])
    account.auth_json = json.dumps({**credential, "models": models}, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()
    _store_models(db, models)
    db.commit()
    db.refresh(account)
    from admin.platform.gateway_router import invalidate
    invalidate()
    return account, created


def _records(text):
    text = (text or "").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            payload = payload["items"]
        return payload if isinstance(payload, list) else [payload]
    except ValueError:
        pass
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
            out.extend(value if isinstance(value, list) else [value])
        except ValueError:
            out.append(line)
    return out


def import_batch(db, text):
    payload = _records(text)
    added, updated, errors = 0, 0, []
    for index, record in enumerate(payload):
        try:
            _, created = import_record(db, record)
            added += int(created)
            updated += int(not created)
        except (ValueError, TypeError, client.UpstreamError) as exc:
            db.rollback()
            errors.append({"index": index + 1, "error": str(exc)[:300]})
    return {"platform": PLATFORM, "ok": not errors, "total": len(payload),
            "imported": added + updated, "added": added, "updated": updated,
            "failed": len(errors), "errors": errors}


def refresh(db, account_id):
    account = db.query(Account).filter(Account.platform == PLATFORM, Account.id == account_id).first()
    if account is None:
        return {"ok": False, "error": "Tabbit 账号不存在"}
    try:
        creds = credentials_of(account)
        models = client.fetch_models(creds)
    except (ValueError, client.UpstreamError) as exc:
        return {"ok": False, "error": str(exc)}
    data = json.loads(account.auth_json)
    data["models"] = models
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()
    _store_models(db, models)
    db.commit()
    from admin.platform.gateway_router import invalidate
    invalidate()
    return {"ok": True, "account": public_view(account), "models": len(models),
            "quota_supported": False, "message": "已验证凭证并刷新模型；上游余额接口未验证，余额保持不变"}


def catalog(db, key=None):
    available = set()
    for account in accounts_for(db, key=key):
        if account.status != "active":
            continue
        try:
            data = json.loads(account.auth_json)
            client.parse_credentials(data)
            available.update(item["id"] for item in data.get("models", []) if isinstance(item, dict) and item.get("id"))
        except (ValueError, TypeError):
            continue
    result = []
    for row in db.query(ModelConfig).filter(ModelConfig.platform == PLATFORM,
                                           ModelConfig.enabled == 1).order_by(ModelConfig.id).all():
        if row.model_id not in available:
            continue
        try:
            model = json.loads(row.upstream_metadata or "{}")
        except ValueError:
            continue
        if isinstance(model, dict) and model.get("id") and model["id"] not in {m["id"] for m in result}:
            result.append({**model, "object": "model", "owned_by": PLATFORM,
                           "platform": PLATFORM, "input": ["text"], "output": ["text"],
                           "vision": False, "tool_calling": "emulated"})
    return result
