"""AutoClaw 账号池：扫描 / 导入 / 额度同步 / 凭证续期。

## 凭证形状

一条账号的 `auth_json`（脱敏后给前端看的字段另算）：

    {
      "access_token": "Bearer eyJ…",       ← 对话面/账号面共用这一张
      "refresh_token": "Bearer eyJ…",      ← 续期用（JWT，exp ≈ 24h）
      "token_type": "autoglm",
      "expires_at_ms": 1798783293000,      ← 从 JWT 的 exp 解出来
      "uid": "69c6e0126220fb523bcd56e513ec0d95",   ← 账号面 accountId（幂等键）
      "numeric_user_id": 408417,
      "device_id": "b1bec693-…",           ← 续期要看：票绑设备
      "credential_path": "…\\account-credentials.enc",
      "source": "local-scan",
      "models": [...],                     ← 最近一次成功拉到的目录快照
      "quota": [...],                      ← 最近一次成功拉到的配额快照
    }

## 三条入库路线

1. **扫描本机**：`core/paths.discover()` 找 `account-credentials.enc`，
   `core/crypto` 解出 token 后入库（本机客户端的真实登录态）；
2. **导入文本**：粘 `Bearer …` / `sk-…` 形态的 accessToken，或同平台的
   `/api/autoclaw/export` 备份 JSON（`items[].credential`）；
3. **导入文件**：与 2 同解析器，路由层负责读文件。

## 为什么 `uid` 用 accountId 而不是数字 user_id

`accountId` 是账号面（`account-profile.json` / JWT 都没有数字 id）的稳定标识，
数字 `numericUserId` 只在 profile 里有，且换产品线（autoclaw / bigmodel）会变；
用 accountId 做幂等键，同一个号从哪个入口进来都只落一行。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.autoclaw.core import client, crypto, endpoints, paths
from admin.security import clean_display_name

logger = logging.getLogger("admin.platform.autoclaw.services.accounts")

PLATFORM = endpoints.PLATFORM

#: 凭证提前多久算「该续期了」（秒）。JWT 有效期 24h，留 10 分钟余量。
RENEW_BEFORE_SECONDS = 600


def credentials_of(account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def token_of(data: dict) -> str:
    return str(data.get("access_token") or data.get("token") or "").strip()


def refresh_token_of(data: dict) -> str:
    return str(data.get("refresh_token") or data.get("refreshToken") or "").strip()


def device_id_of(data: dict) -> str:
    """设备号：优先凭证里记的，其次从 JWT 的 `device_id` 声明取。"""
    explicit = str(data.get("device_id") or "").strip()
    if explicit:
        return explicit
    claims = endpoints.jwt_claims(token_of(data))
    return str(claims.get("device_id") or "").strip()


def expires_at_ms_of(data: dict) -> int:
    try:
        stored = int(data.get("expires_at_ms") or 0)
    except (TypeError, ValueError):
        stored = 0
    return stored or endpoints.expires_at_ms(token_of(data))


def public_view(account: Account) -> dict:
    """列表/详情可见字段（**不含 token**）。"""
    data = credentials_of(account)
    expires = expires_at_ms_of(data)
    quota = data.get("quota") if isinstance(data.get("quota"), list) else []
    snap = {}
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except Exception:  # noqa: BLE001
        snap = {}
    if not isinstance(snap, dict):
        snap = {}
    resources = snap.get("resources") if isinstance(snap.get("resources"), list) else []
    soonest = account.credits_soonest_expire_at
    soonest_ms = None
    if soonest is not None:
        from datetime import timezone as _tz
        soonest_ms = int((soonest if soonest.tzinfo else soonest.replace(tzinfo=_tz.utc)).timestamp() * 1000)
    return {
        "id": account.id,
        "platform": PLATFORM,
        "name": account.name,
        "uid": account.uid,
        "email": str(data.get("email") or ""),
        "realm": account.domain or "",
        "status": account.status,
        "balance_remain": account.balance_remain,
        "balance_total": account.balance_total,
        "credits_snapshot": account.credits_snapshot,
        "credits_expiring_soon": int(account.credits_expiring_soon or 0),
        "credits_evergreen": int(account.credits_evergreen or 0),
        "credits_expired": int(account.credits_expired or 0),
        "credits_soonest_expire_at": soonest_ms,
        "credits_synced_at": account.credits_synced_at.isoformat()
        if account.credits_synced_at else None,
        "points_total": int(snap.get("points_total") or 0),
        "points_expiring": int(snap.get("points_expiring") or 0),
        "expires_at_ms": expires,
        "expires_in_hours": round((expires / 1000 - time.time()) / 3600, 1)
        if expires else None,
        "has_refresh": bool(refresh_token_of(data)),
        "numeric_user_id": data.get("numeric_user_id"),
        "device_id": device_id_of(data),
        "credential_path": str(data.get("credential_path") or ""),
        "source": str(data.get("source") or ""),
        "models": [m.get("id") for m in (data.get("models") or [])
                   if isinstance(m, dict)][:32],
        "quota": quota[:32],
        "last_sync_at": account.balance_synced_at.isoformat()
        if account.balance_synced_at else None,
        "created_at": account.created_at.isoformat()
        if account.created_at else None,
        "last_err": account.last_err_msg or "",
        "resource_count": len(resources),
    }


def accounts_for(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    return query.order_by(Account.id.asc()).all()


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------
def record_from_raw(record: dict) -> dict:
    """外部凭证 → 标准入库 payload。"""

    def pick(*keys) -> str:
        for key in keys:
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, (int, float)) and value:
                return str(value)
        return ""

    token = pick("access_token", "accessToken", "token", "credential")
    if not token:
        raise ValueError("凭证缺少 access_token")
    token = endpoints.bearer_of(token)
    refresh = pick("refresh_token", "refreshToken")
    claims = endpoints.jwt_claims(token)
    device = pick("device_id", "deviceId") or str(claims.get("device_id") or "")
    uid = (pick("uid", "account_id", "accountId")
           or str(claims.get("jti") or "").strip()
           or str(claims.get("user_id") or ""))
    payload = {
        "access_token": token,
        "refresh_token": endpoints.bearer_of(refresh) if refresh else "",
        "token_type": pick("token_type", "tokenType") or "autoglm",
        "expires_at_ms": endpoints.expires_at_ms(token),
        "uid": uid,
        "device_id": device,
        "numeric_user_id": claims.get("user_id") or record.get("numeric_user_id"),
        "email": pick("email"),
        "source": pick("source") or "import",
    }
    if isinstance(record.get("models"), list):
        payload["models"] = record["models"]
    if isinstance(record.get("quota"), list):
        payload["quota"] = record["quota"]
    return payload


def _upsert(db: Session, payload: dict) -> tuple[Account, bool]:
    """按 (platform, uid) 幂等写入；uid 缺失时退化为按 token 匹配。"""
    uid = str(payload.get("uid") or "").strip()
    existing = None
    if uid:
        existing = (db.query(Account)
                    .filter(Account.platform == PLATFORM,
                            Account.uid == uid).first())
    if existing is None:
        token = token_of(payload)
        if token:
            for row in accounts_for(db):
                if token_of(credentials_of(row)) == token:
                    existing = row
                    break
    created = existing is None
    if existing is None:
        existing = Account(platform=PLATFORM, uid=uid, status="active", domain="")
        db.add(existing)
    previous = credentials_of(existing)
    merged = dict(previous)
    merged.update({key: value for key, value in payload.items() if value not in ("", None)})
    # 目录/配额快照不能被一次「只有 token 的导入」冲掉
    if "models" not in payload and previous.get("models"):
        merged["models"] = previous["models"]
    if "quota" not in payload and previous.get("quota"):
        merged["quota"] = previous["quota"]
    existing.name = clean_display_name(
        str(payload.get("name") or payload.get("email")
            or existing.name or (uid[:16] if uid else "AutoClaw")))
    existing.auth_json = json.dumps(merged, ensure_ascii=False)
    existing.status = "active"
    existing.last_sync_at = datetime.utcnow()
    if created:
        existing.balance_total = 0
        existing.balance_remain = 0
    db.commit()
    db.refresh(existing)
    return existing, created


def import_record(db: Session, record: dict) -> tuple[Account, bool]:
    """导入一条凭证（幂等）+ 入队后台刷新配额。"""
    payload = record_from_raw(record)
    account, created = _upsert(db, payload)
    try:
        from admin.platform import shared as _shared

        _shared.schedule_import_refresh(PLATFORM, [account.id])
    except Exception:  # noqa: BLE001 - 补刷排队失败不影响导入结果
        pass
    return account, created


def scan_local(*, verify: bool = True) -> dict:
    """扫描本机登录态，返回**不含 token** 的清单。

    `verify=True` 时会真的解一次密文（DPAPI + AES-GCM），把「解不开」的候选
    标成 `readable=False` —— 只按文件存在与否判断，会把「换了机器的备份目录」
    也当成可用登录态。
    """
    items: list[dict] = []
    errors: list[str] = []
    cache: dict[str, bytes] = {}
    for entry in paths.credential_files():
        profile = paths.read_profile(entry["profile_path"])
        item = {
            "uid": profile.get("account_id") or entry["key"],
            "name": profile.get("display_name") or profile.get("email")
                    or entry["key"][:12],
            "email": profile.get("email", ""),
            "account_type": profile.get("account_type", ""),
            "provider": profile.get("provider", ""),
            "path": entry["path"],
            "userdata": entry["userdata"],
            "readable": False,
            "has_token": False,
            "reason": "",
        }
        if verify:
            userdata = entry["userdata"]
            key = cache.get(userdata)
            try:
                if key is None:
                    key = crypto.local_state_key(paths.local_state_path(userdata))
                    cache[userdata] = key
                cred = crypto.read_credential(entry["path"], key)
                item["has_token"] = bool(cred.access_token)
                item["readable"] = True
                item["updated_at"] = cred.updated_at
                if not item["uid"] or item["uid"] == entry["key"]:
                    claims = endpoints.jwt_claims(cred.access_token)
                    item["uid"] = (str(claims.get("jti") or "")
                                   or item["uid"])
            except crypto.CredentialError as exc:
                item["reason"] = str(exc)[:160]
                errors.append("%s：%s" % (entry["path"], str(exc)[:120]))
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
                item["reason"] = "解密异常（%s）" % type(exc).__name__
                errors.append("%s：%s" % (entry["path"], item["reason"]))
        else:
            item["has_token"] = True
            item["readable"] = True
        items.append(item)
    return {"platform": PLATFORM, "items": items, "errors": errors[:10],
            "userdata": paths.userdata_dirs(),
            "hint": "勾选后直接导入（密钥在 Local State 里，只在本机可解）"
                    if items else "没找到 AutoClaw 登录态：请先在客户端登录一次"}


def import_local(db: Session, uids: list[str] | None = None) -> dict:
    """把本机登录态导入号池；`uids` 为通用弹窗勾选的 `uid`（空=全导）。"""
    entries = paths.credential_files()
    if not entries:
        return {"imported": 0, "added": 0, "updated": 0, "scanned": 0,
                "reason": "未找到 AutoClaw 登录态（%s）"
                          % ", ".join(paths.userdata_dirs() or ["<无>"])}
    added = updated = scanned = 0
    errors: list[str] = []
    cache: dict[str, bytes] = {}
    for entry in entries:
        profile = paths.read_profile(entry["profile_path"])
        account_id = profile.get("account_id") or entry["key"]
        if uids and account_id not in uids and entry["key"] not in uids:
            continue
        scanned += 1
        userdata = entry["userdata"]
        try:
            key = cache.get(userdata)
            if key is None:
                key = crypto.local_state_key(paths.local_state_path(userdata))
                cache[userdata] = key
            cred = crypto.read_credential(entry["path"], key)
        except crypto.CredentialError as exc:
            errors.append("%s：%s" % (account_id[:12], str(exc)[:120]))
            continue
        record = cred.as_payload()
        record.update({
            "uid": account_id,
            "email": profile.get("email", ""),
            "name": profile.get("display_name") or profile.get("email", ""),
            "numeric_user_id": profile.get("user_id"),
            "source": "local-scan",
        })
        try:
            _account, created = _upsert(db, record_from_raw(record))
        except Exception as exc:  # noqa: BLE001
            errors.append("%s：%s" % (account_id[:12], str(exc)[:120]))
            continue
        added += 1 if created else 0
        updated += 0 if created else 1
    result = {"imported": added + updated, "added": added, "updated": updated,
              "scanned": scanned}
    if errors:
        result["errors"] = errors[:20]
    if not result["imported"] and not errors:
        result["reason"] = ("勾选的账号没有匹配到本机登录态"
                           if uids else "本机登录态里没有可用凭证")
    return result


def import_batch(db: Session, text: str) -> dict:
    """批量导入：JSONL / JSON 数组 / 单对象 / 裸 token 串。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有提供任何凭证"]}
    records: list[dict] = []
    parsed = None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        if isinstance(parsed.get("items"), list):      # 导出信封
            records = [row for row in parsed["items"] if isinstance(row, dict)]
            records = [row.get("credential") if isinstance(row.get("credential"), dict)
                       else row for row in records]
        elif isinstance(parsed.get("accounts"), list):  # 通用导出信封
            records = [row for row in parsed["accounts"] if isinstance(row, dict)]
        else:
            records = [parsed]
    elif isinstance(parsed, list):
        records = [row for row in parsed if isinstance(row, dict)]
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
            else:
                # 裸 token 行（粘贴客户端抓包里的 Bearer …）
                records.append({"access_token": line})
    if not records:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0,
                "errors": ["没有解析出任何账号记录（JSONL / JSON 数组 / 单 token）"]}
    added = updated = failed = 0
    errors: list[str] = []
    for item in records:
        try:
            _account, created = import_record(db, item)
            added += 1 if created else 0
            updated += 0 if created else 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append("跳过一条：%s" % str(exc)[:120])
    return {"ok": failed == 0, "added": added, "updated": updated,
            "failed": failed, "total": len(records), "errors": errors[:20]}


# ---------------------------------------------------------------------------
# 续期与额度
# ---------------------------------------------------------------------------
def ensure_token(db: Session, account: Account) -> dict:
    """取可用 token：临期（<10 分钟）且有 refresh 票时先续期并落库。

    续期**不回写客户端**：客户端用 `compareAndSwap` + revision 管自己的密文，
    外部写入会被它判成「凭证被改」并要求重新登录。两边各自续各自的票，
    互不覆盖（这与 MiniMax「回写 auth.json」的做法刻意不同）。
    """
    data = credentials_of(account)
    token = token_of(data)
    expires = expires_at_ms_of(data)
    fresh = bool(token) and (not expires
                             or expires > (time.time() + RENEW_BEFORE_SECONDS) * 1000)
    if fresh:
        return data
    refresh = refresh_token_of(data)
    if not refresh:
        if token:
            return data
        raise client.UpstreamError(
            "凭证既没有 access_token 也没有 refresh_token（请重新扫描本机或导入）",
            kind="auth")
    grant = client.refresh_credential(
        refresh, device_id_of(data), account_id=int(account.id or 0))
    data = dict(data)
    data["access_token"] = endpoints.bearer_of(grant["access_token"])
    if grant.get("refresh_token"):
        data["refresh_token"] = endpoints.bearer_of(grant["refresh_token"])
    data["expires_at_ms"] = endpoints.expires_at_ms(data["access_token"])
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()
    db.commit()
    logger.info("AutoClaw 账号 %s 凭证已续期（仅在网关侧生效）", account.id)
    return data


def sync_quota(db: Session, account: Account) -> dict:
    """刷模型目录 + 配额 + 点数 → 统一列 + `credits_snapshot`。

    口径：
      * `balance_remain` = Σ(配额条目 total - used)（上游按「模型 × 周期」给额度）
      * `balance_total`  = Σ total
      * `credits_snapshot` 记每个模型一条（含刷新周期与 nextRefreshAt）
      * 同时采**积分到期**（`points/expiring*`）与**钱包总览**（wallets）：
        写入 `credits_*` 列 + 把逐包明细存进 snapshot 的 `resources`，
        控制台「积分到期」页和选号策略读的就是这两个来源。

    拉不到就**保留旧快照**并抛错（skill 铁律 5：空结构不能当 0 清零）。
    """
    data = ensure_token(db, account)
    token = token_of(data)
    account_id = int(account.id or 0)
    catalog = client.fetch_catalog(token, account_id=account_id)
    quota = client.fetch_quota(token, account_id=account_id)
    points = {}
    try:
        points = client.fetch_points(token, account_id=account_id)
    except client.UpstreamError as exc:
        # 点数接口是加分项：失败不影响额度同步（目录/配额才是主口径）
        logger.debug("AutoClaw 点数查询失败：%s", exc.message)

    # 积分到期 / 钱包：失败保留旧快照，不清零
    wallet = {}
    credits_summary = {}
    expiring_summary = {}
    expiring_instances = []
    expiring_ok = False
    try:
        wallet = client.fetch_wallet(token, account_id=account_id) or {}
        credits_summary = client.fetch_credits_summary(token, account_id=account_id) or {}
        expiring_summary = client.fetch_points_expiring(token, account_id=account_id) or {}
        raw = client.fetch_points_expiring_instances(
            token, window_seconds=30 * 24 * 3600, account_id=account_id) or {}
        expiring_instances = raw.get("instances") if isinstance(raw, dict) else []
        expiring_ok = True
    except client.UpstreamError as exc:
        logger.debug("AutoClaw 积分到期查询失败：%s", exc.message)

    if not catalog and not quota:
        raise client.UpstreamError(
            "上游既没返回模型目录也没返回配额（保留旧快照）", kind="upstream")
    data = dict(credentials_of(account))
    if catalog:
        data["models"] = catalog
    if quota:
        data["quota"] = quota
    if points:
        data["points"] = points
    account.auth_json = json.dumps(data, ensure_ascii=False)
    remain = sum(float(row.get("remain") or 0) for row in quota)
    total = sum(float(row.get("total") or 0) for row in quota)
    account.balance_remain = int(round(remain))
    account.balance_total = int(round(total))
    account.last_sync_at = datetime.utcnow()
    account.balance_synced_at = datetime.utcnow()

    # 积分到期：把逐包明细归一成工作台认的统一结构（resources / expire_at / …）
    expiry = {}
    if expiring_ok:
        expiry = _apply_credit_expiry(account, expiring_summary,
                                      expiring_instances, credits_summary)

    account.credits_snapshot = json.dumps({
        "unit": "quota",
        "remain": remain,
        "total": total,
        "points": (points or {}).get("points", 0),
        "points_total": int(expiry.get("total_points") or 0),
        "points_expiring": int(expiry.get("expiring_points") or 0),
        "models": [{"id": m.get("id"), "factor": m.get("credit_cost_factor"),
                    "context": m.get("context_window")} for m in catalog][:20],
        "quota": quota[:20],
        "wallet": wallet,
        "credits_summary": credits_summary,
        "expiring": expiring_summary,
        **_credit_summary_fields(_credit_resources(expiring_instances)),
        "resources": _credit_resources(expiring_instances),
    }, ensure_ascii=False)
    db.commit()
    return {"ok": True, "remain": remain, "total": total,
            "models": len(catalog), "quota": len(quota),
            "points": (points or {}).get("points", 0),
            "expiring_ok": expiring_ok,
            "expiring_points": int(expiring_summary.get("expiring_points") or 0)
            if expiring_ok else None}


def _credit_summary_fields(resources: list[dict]) -> dict:
    """按 `admin/credits.summarize_account` 口径生成账号级到期汇总字段。

    控制台「积分到期」页（/api/credits/expiry 与账号明细抽屉）读的是
    `credits_snapshot` 里的 `total_remaining` / `expiring_soon_remaining` /
    `evergreen_remaining` / `soonest_expire_at` 等键；只给 `resources`
    是不够的，页面会当成「没有到期数据、只有一个总量」。
    """
    now = time.time() * 1000
    total_capacity = total_remaining = expiring_soon = expired = 0.0
    soonest = None
    for r in resources or []:
        remain = float(r.get("remaining") or 0)
        total_capacity += float(r.get("total") or 0)
        total_remaining += remain
        if r.get("expiring_soon"):
            expiring_soon += remain
        if r.get("expired"):
            expired += remain
        if remain > 0 and r.get("expire_at"):
            ts = int(r["expire_at"])
            if soonest is None or ts < soonest:
                soonest = ts
    days_left = max(0.0, (soonest - now) / 86400000.0) if soonest else None
    return {
        "total_capacity": round(total_capacity, 4),
        "total_remaining": round(total_remaining, 4),
        "expiring_soon_remaining": round(expiring_soon, 4),
        "expired_remaining": round(expired, 4),
        "soonest_expire_at": soonest,
        "soonest_days_left": round(days_left, 2) if days_left is not None else None,
        "expiring_soon": bool(expiring_soon > 0),
        "expired": bool(expired > 0),
        "package_count": len(resources or []),
        "active_package_count": len([r for r in (resources or [])
                                     if float(r.get("remaining") or 0) > 0]),
        "updated_at": int(now),
    }


def _credit_resources(instances: list) -> list[dict]:
    """上游 `points/expiring-instances` → 工作台统一积分包结构。"""
    out = []
    now = time.time() * 1000
    for item in instances or []:
        if not isinstance(item, dict):
            continue
        try:
            balance = float(item.get("balance") or 0)
        except (TypeError, ValueError):
            balance = 0.0
        if balance <= 0:
            continue
        expires = item.get("expires_at")
        try:
            expires_ms = int(expires) * 1000 if expires else None
        except (TypeError, ValueError):
            expires_ms = None
        expired = bool(expires_ms and expires_ms <= now)
        expiring = bool(expires_ms and not expired
                        and expires_ms - now <= 7 * 86400 * 1000)
        days_left = max(0.0, (expires_ms - now) / 86400000.0) if expires_ms else None
        out.append({
            "package_code": str(item.get("wallet_id") or ""),
            "package_name": str(item.get("wallet_name") or "积分包"),
            "display_name": str(item.get("wallet_name") or "积分包"),
            "total": round(balance, 4),
            "remaining": round(balance, 4),
            "used": 0.0,
            "status": str(item.get("status") or ""),
            "expire_at": expires_ms,
            "expired": expired,
            "expiring_soon": expiring,
            "days_left": round(days_left, 2) if days_left is not None else None,
        })
    out.sort(key=lambda r: (r.get("expire_at") is None, r.get("expire_at") or 0))
    return out


def _apply_credit_expiry(account: Account, expiring_summary: dict,
                         expiring_instances: list, credits_summary: dict) -> dict:
    """写 `credits_expiring_soon` / `credits_evergreen` / `credits_expired` /
    `credits_soonest_expire_at` 四个列（工作台「积分到期」页面直接读）。"""
    from datetime import timezone

    resources = _credit_resources(expiring_instances)
    expiring_soon = 0.0
    evergreen = 0.0
    expired_pts = 0.0
    soonest = None
    for r in resources:
        remain = float(r.get("remaining") or 0)
        if r.get("expiring_soon"):
            expiring_soon += remain
        if r.get("expired"):
            expired_pts += remain
        if remain > 0 and not r.get("expire_at"):
            evergreen += remain
        if remain > 0 and r.get("expire_at"):
            ts = int(r["expire_at"])
            if soonest is None or ts < soonest:
                soonest = ts
    account.credits_expiring = int(expiring_soon)
    account.credits_expiring_soon = int(expiring_soon)
    account.credits_evergreen = int(evergreen)
    account.credits_expired = int(expired_pts)
    account.credits_soonest_expire_at = (
        datetime.fromtimestamp(soonest / 1000, tz=timezone.utc).replace(tzinfo=None)
        if soonest else None)
    account.credits_synced_at = datetime.utcnow()
    total_points = int(expiring_summary.get("total_points") or 0) \
        if isinstance(expiring_summary, dict) else 0
    expiring_points = int(expiring_summary.get("expiring_points") or 0) \
        if isinstance(expiring_summary, dict) else 0
    return {"total_points": total_points, "expiring_points": expiring_points}


# ---------------------------------------------------------------------------
# 每日签到 / 积分钱包
# ---------------------------------------------------------------------------
def checkin_card(account: Account, *, token: str | None = None) -> dict:
    """今日签到卡：归一成前端好用的结构（含连续签到、今天状态、每日额度）。"""
    data = credentials_of(account)
    token = token or token_of(data)
    raw = client.fetch_checkin_card(token, account_id=int(account.id or 0))
    if not isinstance(raw, dict):
        return {"ok": False, "error": "签到卡响应异常"}
    daily = raw.get("daily") if isinstance(raw.get("daily"), dict) else {}
    streak = daily.get("streak") if isinstance(daily.get("streak"), dict) else {}
    days = streak.get("days") if isinstance(streak.get("days"), list) else []
    return {
        "ok": True,
        "biz_date": str(raw.get("biz_date") or ""),
        "card_visible": bool(raw.get("card_visible")),
        "claim_status": str(raw.get("claim_status") or ""),
        "claimed_amount": int(raw.get("claimed_amount") or 0),
        "daily_amount": int(daily.get("amount") or 0),
        "daily_expires_at": daily.get("expires_at"),
        "streak_days": int(streak.get("current_streak_days") or 0),
        "days": days[:16],
        "claimed_items": raw.get("claimed_items") or [],
        "cta": raw.get("cta") or {},
    }


def checkin_account(db: Session, account: Account) -> dict:
    """单号签到：先查卡，已领直接返回 already；未领才发 claim。"""
    data = ensure_token(db, account)
    token = token_of(data)
    account_id = int(account.id or 0)
    try:
        raw = client.fetch_checkin_card(token, account_id=account_id)
    except client.UpstreamError as exc:
        return {"ok": False, "supported": True, "reason": exc.message,
                "kind": exc.kind}
    if not isinstance(raw, dict):
        return {"ok": False, "supported": True, "reason": "签到卡响应异常"}
    card_visible = bool(raw.get("card_visible"))
    status = str(raw.get("claim_status") or "")
    daily = raw.get("daily") if isinstance(raw.get("daily"), dict) else {}
    if not card_visible:
        return {"ok": False, "supported": True, "reason": "今日无签到活动",
                "status": status}
    if status == "claimed":
        return {
            "ok": True, "supported": True, "status": "already_claimed",
            "reason": "今日已签到", "amount": int(raw.get("claimed_amount") or 0),
            "daily_amount": int(daily.get("amount") or 0),
            "biz_date": raw.get("biz_date"),
            "streak_days": ((daily.get("streak") or {}).get("current_streak_days")
                            if isinstance(daily.get("streak"), dict) else None),
            "summary": "今日已签到（+%d 积分）" % int(raw.get("claimed_amount") or 0),
        }
    import uuid as _uuid

    try:
        result = client.claim_checkin(token, client_request_id=str(_uuid.uuid4()),
                                      account_id=account_id)
    except client.UpstreamError as exc:
        # 业务码 650304 = already_claimed；其余如实上报
        if str(exc.code or "") == "650304":
            return {"ok": True, "supported": True, "status": "already_claimed",
                    "reason": "今日已签到", "summary": "今日已签到"}
        return {"ok": False, "supported": True, "reason": exc.message,
                "kind": exc.kind, "code": exc.code}
    outcome = str(result.get("outcome") or "") if isinstance(result, dict) else ""
    claimed = int(result.get("claimed_amount") or 0) if isinstance(result, dict) else 0
    if outcome in ("success", "partial_success"):
        # 刷新签到状态/积分快照，让面板尽快看到新积分
        try:
            sync_quota(db, account)
        except Exception:  # noqa: BLE001
            logger.debug("AutoClaw 签到后刷新积分失败", exc_info=True)
        return {"ok": True, "supported": True, "status": outcome,
                "amount": claimed,
                "summary": "签到成功 +%d 积分" % claimed}
    if outcome == "already_claimed":
        return {"ok": True, "supported": True, "status": "already_claimed",
                "reason": "今日已签到", "summary": "今日已签到"}
    return {"ok": False, "supported": True, "status": outcome or "failed",
            "reason": "签到失败（%s）" % (outcome or "未知结果")}


def refresh_credits(db: Session, account: Account) -> dict:
    """只刷积分到期快照（写入 credits_* 列），不重拉目录/模型。"""
    data = ensure_token(db, account)
    token = token_of(data)
    account_id = int(account.id or 0)
    wallet = client.fetch_wallet(token, account_id=account_id) or {}
    credits_summary = client.fetch_credits_summary(token, account_id=account_id) or {}
    expiring_summary = client.fetch_points_expiring(token, account_id=account_id) or {}
    raw = client.fetch_points_expiring_instances(
        token, window_seconds=30 * 24 * 3600, account_id=account_id) or {}
    instances = raw.get("instances") if isinstance(raw, dict) else []
    expiry = _apply_credit_expiry(account, expiring_summary, instances, credits_summary)
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except Exception:  # noqa: BLE001
        snap = {}
    if not isinstance(snap, dict):
        snap = {}
    snap.update({
        "wallet": wallet,
        "credits_summary": credits_summary,
        "expiring": expiring_summary,
        "points_total": int(expiry.get("total_points") or 0),
        "points_expiring": int(expiry.get("expiring_points") or 0),
        **_credit_summary_fields(_credit_resources(instances)),
        "resources": _credit_resources(instances),
    })
    account.credits_snapshot = json.dumps(snap, ensure_ascii=False)
    account.credits_synced_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "expiring_points": int(expiring_summary.get("expiring_points") or 0),
            "total_points": int(expiring_summary.get("total_points") or 0),
            "instances": len(_credit_resources(instances))}


def summarize(db: Session, realm: str = "") -> dict:
    rows = accounts_for(db, realm)
    active = [row for row in rows if row.status == "active"]
    soonest = min((row.credits_soonest_expire_at for row in active
                   if row.credits_soonest_expire_at), default=None)
    return {
        "platform": PLATFORM,
        "accounts": len(rows),
        "active": len(active),
        "remain_quota": round(sum(row.balance_remain or 0 for row in active), 2),
        "total_quota": round(sum(row.balance_total or 0 for row in active), 2),
        "expiring_soon_remaining": int(sum(row.credits_expiring_soon or 0
                                           for row in active)),
        "evergreen_remaining": int(sum(row.credits_evergreen or 0 for row in active)),
        "expired_remaining": int(sum(row.credits_expired or 0 for row in active)),
        "soonest_expire_at": soonest,
    }


def catalog_snapshot(db: Session) -> list[dict]:
    """号池里**成功拉到过**的模型并集（`/v1/models` 的兜底来源）。"""
    merged: dict[str, dict] = {}
    for row in accounts_for(db):
        data = credentials_of(row)
        for model in data.get("models") or []:
            if not isinstance(model, dict):
                continue
            model_id = str(model.get("id") or "")
            if model_id and model_id not in merged:
                merged[model_id] = model
    return list(merged.values())
