"""AutoClaw 本机凭证解密：Chromium OSCrypt `v10`（DPAPI + AES-256-GCM）。

## 为什么不是「读个 JSON 就完事」

AutoClaw 把登录态写进

    %APPDATA%\\AutoClaw-oversea-official\\accounts\\<sha256(accountId)>\\account-credentials.enc

文件头是 `v10`（Chromium `OSCrypt` 的前缀，实测 974 字节）。解密链：

    Local State  os_crypt.encrypted_key   ← base64("DPAPI" + DPAPI(box) 密文)
        │  CryptUnprotectData（当前 Windows 用户，无需管理员）
        ▼
    32 字节 AES-256 主密钥
        │  AES-256-GCM（nonce = payload[3:15]，tag = payload[-16:]，无 AAD）
        ▼
    {"schemaVersion":1,"revision":1,
     "accessToken":"Bearer eyJ…","refreshToken":"Bearer eyJ…",
     "tokenType":"autoglm","updatedAt":"2026-12-31T06:01:33.740Z"}

同一把主密钥还能解 `remote-control/device-credential.enc`、
`runtime/context-profile.enc`、`runtime/model-connection-command-claims.enc`。

## 边界

* **只读**：网关不解密后回写（客户端用 compareAndSwap + revision 管理写入，
  外部改写在客户端看来就是「凭证被改」，会触发它重新登录）。
* 非 Windows / 读不到 `Local State` 时抛 `CredentialError`，由上层降级成
  「请手动粘贴 accessToken」——不要在这里猜。
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass

CRYPT_PREFIX = b"DPAPI"
OSCRYPT_V10 = "v10"
OSCRYPT_V11 = "v11"
NONCE_LEN = 12
TAG_LEN = 16


class CredentialError(Exception):
    """本机凭证不可读（缺文件 / 非 Windows / DPAPI 拒绝 / 解密失败）。"""


@dataclass(frozen=True)
class Credential:
    """一条解出来的账号凭证。"""

    access_token: str
    refresh_token: str
    token_type: str
    revision: int
    updated_at: str
    path: str

    def as_payload(self) -> dict:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_type": self.token_type or "Bearer",
            "credential_revision": self.revision,
            "credential_updated_at": self.updated_at,
            "credential_path": self.path,
        }


# ---------------------------------------------------------------------------
# DPAPI（Windows only）
# ---------------------------------------------------------------------------
def _dpapi_unprotect(blob: bytes) -> bytes:
    if os.name != "nt":
        raise CredentialError(
            "AutoClaw 凭证是 Windows DPAPI 加密的（OSCrypt v10），"
            "当前系统不是 Windows，请手动导入 accessToken")
    import ctypes
    import ctypes.wintypes as wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    buffer_in = ctypes.create_string_buffer(blob, len(blob))
    blob_in = DATA_BLOB(len(blob),
                        ctypes.cast(buffer_in, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0,
        ctypes.byref(blob_out))
    if not ok:
        raise CredentialError("DPAPI CryptUnprotectData 失败（换了用户/机器？）")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def local_state_key(path: str) -> bytes:
    """从 `Local State` 解出 AES-256 主密钥。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except OSError as exc:
        raise CredentialError("读不到 Local State：%s" % exc) from exc
    except ValueError as exc:
        raise CredentialError("Local State 不是合法 JSON") from exc
    encrypted = ((state.get("os_crypt") or {}).get("encrypted_key") or "").strip()
    if not encrypted:
        raise CredentialError("Local State 里没有 os_crypt.encrypted_key")
    try:
        raw = base64.b64decode(encrypted)
    except ValueError as exc:
        raise CredentialError("os_crypt.encrypted_key 不是合法 base64") from exc
    if not raw.startswith(CRYPT_PREFIX):
        # 少数据目录 = 版本不同；DPAPI 之外还可能是 `APPB`（keyring），这里不支持
        raise CredentialError("encrypted_key 前缀不是 DPAPI（%r）" % raw[:5])
    key = _dpapi_unprotect(raw[len(CRYPT_PREFIX):])
    if len(key) != 32:
        raise CredentialError("主密钥长度异常（%d 字节）" % len(key))
    return key


# ---------------------------------------------------------------------------
# OSCrypt v10
# ---------------------------------------------------------------------------
def decrypt_oscrypt(payload: bytes, key: bytes) -> bytes:
    """OSCrypt `v10` 载荷 → 明文（AES-256-GCM）。"""
    if len(payload) <= NONCE_LEN + TAG_LEN:
        raise CredentialError("密文过短（%d 字节）" % len(payload))
    prefix = payload[:3].decode("latin-1", "replace")
    if prefix not in (OSCRYPT_V10, OSCRYPT_V11):
        raise CredentialError("不认识的密文前缀（%r）" % prefix)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        cipher = AESGCM(key)
        return cipher.decrypt(payload[3:3 + NONCE_LEN],
                              payload[3 + NONCE_LEN:], None)
    except Exception as exc:  # noqa: BLE001 - 统一成可读错误
        raise CredentialError("AES-GCM 解密失败：%s" % type(exc).__name__) from exc


def decrypt_bytes(path: str, key: bytes) -> bytes:
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise CredentialError("读不到 %s：%s" % (os.path.basename(path), exc)) from exc
    return decrypt_oscrypt(raw, key)


def decrypt_json(path: str, key: bytes) -> dict:
    plain = decrypt_bytes(path, key)
    try:
        data = json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise CredentialError("%s 解密后不是 JSON" % os.path.basename(path)) from exc
    return data if isinstance(data, dict) else {}


def read_credential(path: str, key: bytes) -> Credential:
    """解 `account-credentials.enc` → `Credential`。"""
    data = decrypt_json(path, key)
    access = str(data.get("accessToken") or data.get("access_token") or "").strip()
    refresh = str(data.get("refreshToken") or data.get("refresh_token") or "").strip()
    if not access:
        raise CredentialError("%s 里没有 accessToken" % os.path.basename(path))
    try:
        revision = int(data.get("revision") or 0)
    except (TypeError, ValueError):
        revision = 0
    return Credential(
        access_token=access,
        refresh_token=refresh,
        token_type=str(data.get("tokenType") or "Bearer"),
        revision=revision,
        updated_at=str(data.get("updatedAt") or ""),
        path=path,
    )
