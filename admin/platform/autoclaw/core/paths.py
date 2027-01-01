"""AutoClaw 本机目录探测：运行数据（凭证）与安装目录（版本）。

## 目录形状（实测，2026-12-31）

    安装目录  D:\\AutoClaw\\AutoClaw2\\            ← exe（不是 Launcher，直接是本体）
              resources\\app\\package.json        {"name":"zwork","version":"2.9.2"}
              version                             44.7.0（Chromium/Electron 构建号）

    运行数据  %APPDATA%\\AutoClaw-oversea-official\\
              Local State                        os_crypt.encrypted_key（DPAPI）
              channel.json                       {"channel":"official"}
              accounts\\<sha256(accountId)>\\
                  account-credentials.enc         OSCrypt v10（token）
                  account-profile.json            明文：accountId/email/displayName
                  runtime\\runtime.sqlite         模型连接表（base_url / 协议）

## 为什么不写死盘符与目录名

同一产品有「国内版 / 海外版 / 预发版」三种 userData 目录
（`AutoClaw`、`AutoClaw-oversea-official`、`AutoClaw-oversea-test|pre`），
安装盘符也会随用户而变。所以这里的顺序是：

1. `AUTOCLAW_USER_DATA` / `AUTOCLAW_INSTALL_DIR` 显式覆盖（多个用 `;` 分隔）；
2. 扫 `%APPDATA%` 下所有**同时**含 `Local State` 与 `accounts` 的目录
   （名字不像也认，靠结构而不是名字）；
3. 安装目录按「存在的盘符 → 一层子目录 → `resources/app/package.json`」探测，
   不硬编码 `D:\\AutoClaw`。
"""
from __future__ import annotations

import json
import os
import string

_CRED_FILE = "account-credentials.enc"
_PROFILE_FILE = "account-profile.json"
_LOCAL_STATE = "Local State"
_CHANNEL_FILE = "channel.json"
_APP_PACKAGE = os.path.join("resources", "app", "package.json")

_install_cache: list[str] | None = None


# ---------------------------------------------------------------------------
# 运行数据目录（凭证）
# ---------------------------------------------------------------------------
def _env_paths(name: str) -> list[str]:
    raw = os.environ.get(name, "") or ""
    out = []
    for item in raw.replace(",", ";").split(";"):
        item = item.strip().strip('"')
        if item and os.path.isdir(item):
            out.append(os.path.abspath(item))
    return out


def _appdata_roots() -> list[str]:
    roots = []
    for key in ("APPDATA", "LOCALAPPDATA"):
        value = os.environ.get(key, "")
        if value and os.path.isdir(value):
            roots.append(value)
    return roots


def _looks_like_userdata(path: str) -> bool:
    return (os.path.isfile(os.path.join(path, _LOCAL_STATE))
            and os.path.isdir(os.path.join(path, "accounts")))


def userdata_dirs() -> list[str]:
    """所有可用的 AutoClaw 运行数据目录（存在的才返回，去重保序）。"""
    found: list[str] = []
    for path in _env_paths("AUTOCLAW_USER_DATA"):
        if _looks_like_userdata(path):
            found.append(path)
    for root in _appdata_roots():
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            low = entry.name.lower()
            if "claw" not in low and "zwork" not in low and "zcode" not in low:
                continue
            if _looks_like_userdata(entry.path):
                found.append(os.path.abspath(entry.path))
    seen: set[str] = set()
    unique: list[str] = []
    for path in found:
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def local_state_path(userdata: str) -> str:
    return os.path.join(userdata, _LOCAL_STATE)


def channel(userdata: str = "") -> str:
    """客户端渠道（`channel.json`，缺省 `official`）。"""
    candidates = [userdata] if userdata else userdata_dirs()
    for root in candidates:
        path = os.path.join(root, _CHANNEL_FILE)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        value = str((data or {}).get("channel") or "").strip()
        if value:
            return value
    return ""


def account_dirs(userdata: str) -> list[str]:
    """该 userData 下的账号分区目录（`accounts/<64 hex>`）。"""
    root = os.path.join(userdata, "accounts")
    out = []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return out
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if len(entry.name) != 64:
            continue
        if os.path.isfile(os.path.join(entry.path, _CRED_FILE)):
            out.append(os.path.abspath(entry.path))
    return out


def credential_files() -> list[dict]:
    """全部账号凭据文件：`[{userdata, account_dir, path, profile_path}]`。"""
    items: list[dict] = []
    for userdata in userdata_dirs():
        for account_dir in account_dirs(userdata):
            items.append({
                "userdata": userdata,
                "account_dir": account_dir,
                "key": os.path.basename(account_dir),
                "path": os.path.join(account_dir, _CRED_FILE),
                "profile_path": os.path.join(account_dir, _PROFILE_FILE),
            })
    return items


def read_profile(profile_path: str) -> dict:
    """`account-profile.json`（明文）→ 账号可见信息。"""
    try:
        with open(profile_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    profile = data.get("profile") if isinstance(data, dict) else None
    if not isinstance(profile, dict):
        return {}
    return {
        "account_id": str(profile.get("accountId") or ""),
        "display_name": str(profile.get("displayName") or ""),
        "email": str(profile.get("email") or ""),
        "phone": str(profile.get("phone") or ""),
        "user_id": profile.get("numericUserId"),
        "account_type": str(profile.get("accountType") or ""),
        "provider": str((data or {}).get("lastOAuthProvider") or ""),
        "product": str((data or {}).get("product") or ""),
        "last_login_at": profile.get("lastLoginAt"),
    }


def runtime_sqlite(account_dir: str) -> str:
    """运行库路径（模型连接表在 `model_connections`，排障时很有用）。"""
    return os.path.join(account_dir, "runtime", "runtime.sqlite")


# ---------------------------------------------------------------------------
# 安装目录（版本号）
# ---------------------------------------------------------------------------
def _drive_roots() -> list[str]:
    roots = []
    for letter in string.ascii_uppercase:
        root = letter + ":\\"
        if os.path.exists(root):
            roots.append(root)
    return roots


def install_dirs() -> list[str]:
    """安装目录候选：env 覆盖 → 常见盘符一层子目录里的 Electron 包。"""
    global _install_cache
    if _install_cache is not None:
        return list(_install_cache)
    found: list[str] = []
    for path in _env_paths("AUTOCLAW_INSTALL_DIR"):
        found.append(path)
    bases: list[str] = []
    for key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        value = os.environ.get(key, "")
        if value and os.path.isdir(value):
            bases.append(os.path.join(value, "Programs"))
            bases.append(value)
    bases.extend(_drive_roots())
    seen: set[str] = set()
    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            entries = sorted(os.scandir(base), key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            low = entry.name.lower()
            if ("claw" not in low and "zwork" not in low
                    and "zcode" not in low):
                continue
            for candidate in (entry.path,
                              *[os.path.join(entry.path, sub)
                                for sub in _safe_listdir(entry.path)]):
                package = os.path.join(candidate, _APP_PACKAGE)
                if not os.path.isfile(package):
                    continue
                key = os.path.normcase(candidate)
                if key in seen:
                    continue
                seen.add(key)
                found.append(os.path.abspath(candidate))
    _install_cache = found
    return list(found)


def _safe_listdir(path: str) -> list[str]:
    try:
        return [name for name in os.listdir(path)
                if os.path.isdir(os.path.join(path, name))]
    except OSError:
        return []


def client_version() -> str:
    """客户端版本（`resources/app/package.json` 的 `version`）。"""
    for install in install_dirs():
        path = os.path.join(install, _APP_PACKAGE)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        version = str((data or {}).get("version") or "").strip()
        if version:
            return version
    return ""


def chromium_version() -> str:
    """`<install>/version`（Electron/Chromium 构建号，仅用于 UA 观感）。"""
    for install in install_dirs():
        path = os.path.join(install, "version")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
        except OSError:
            continue
        if value and value[0].isdigit():
            return value
    return ""


def discover() -> list[dict]:
    """扫描本机登录态，返回**不含 token** 的清单（前端勾选导入用）。"""
    items: list[dict] = []
    for entry in credential_files():
        profile = read_profile(entry["profile_path"])
        items.append({
            "uid": profile.get("account_id") or entry["key"],
            "name": profile.get("display_name") or profile.get("email")
                    or entry["key"][:12],
            "email": profile.get("email", ""),
            "account_type": profile.get("account_type", ""),
            "provider": profile.get("provider", ""),
            # 有文件 ≠ 能解：能不能解密要等真正读一次，这里是「候选」
            "has_token": True,
            "path": entry["path"],
            "account_dir": entry["account_dir"],
            "userdata": entry["userdata"],
            "runtime_db": runtime_sqlite(entry["account_dir"]),
        })
    return items
