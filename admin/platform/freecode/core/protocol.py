"""FreeCode 的协议细节：DPoP 证明、设备身份头、Chromium 凭据解密。

## 三件必须做对的事（漏一件就 4xx）

1. **DPoP**（RFC 9449）：ES256 签名，`htu` 只到 origin+pathname（不带查询串），
   用 access token 时要加 `ath=base64url(sha256(token))`。签名是裸 `r||s`，
   不是 DER —— 直接塞 DER 会得到 401 invalid_dpop_proof。
2. **Authorization 头是 `DPoP <token>`**，不是 `Bearer`。
3. **设备身份头 `x-freecode-machine-identity`**：推理接口缺它直接 403
   `device_verification_required`。它是本机硬件快照的哈希，不是随机串 ——
   客户端算的是 os_machine / hardware_uuid / hardware_serial / hostname /
   system_shape / mac 这几个分量的哈希 + 一个总指纹。

## 为什么身份头可以按机器算而不必登录

上游只校验「这是一个可复现的真实设备」，不做设备注册。所以本机自己按同一套
口径算出来的头跟客户端发的一模一样（2026-12-25 实测 200）。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import locale
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import endpoints, paths

logger = logging.getLogger("admin.platform.freecode.protocol")

IDENTITY_VERSION = 1
FINGERPRINT_SALT = "freecode:machine-fingerprint:v1\x00"
COMPONENT_SALT = "freecode:machine-component:v1:"
#: 客户端要求的分量哈希形态（43 字符 base64url = 32 字节）
HASH_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
#: 客户端 `MAX_MAC_ADDRESSES`
MAX_MAC_ADDRESSES = 8

#: 客户端 `GENERIC_HARDWARE_UUIDS`：虚拟机 / 通用镜像的占位 UUID，一律丢弃。
GENERIC_HARDWARE_UUIDS = frozenset({
    "03000200040005000006000700080009",
    "00020003000400050006000700080009",
    "123456781234567890abcddeefaabbcc",
})

_IDENTITY_LOCK = threading.Lock()
#: 身份缓存：**按 seed 分桶**（不同 seed = 不同设备 = 不同身份）。
#:
#: 旧实现是单槽缓存，多账号交替使用时会来回重算，而且更糟的是
#: **所有账号共用同一个值**（调用点没传 seed）。现在按 seed 分桶，
#: 每个 seed 的身份恒定不变（与客户端「安装后不变」一致）。
_IDENTITY_CACHE: dict[str, tuple[str, float]] = {}
_CLOCK_OFFSET_MS = 0.0

#: 磁盘缓存的机器身份多久算旧（秒）。真机上硬件不变，上游也只校验
#: 「可复现的真实设备」，所以一天刷一次足够；过期后**后台**重算，
#: 不阻塞当前请求。
IDENTITY_DISK_TTL = 24 * 3600
#: 冷启动重算的最小间隔（防止两个 worker 同时起时重复跑 5 个 PowerShell）
_IDENTITY_REFRESH_GUARD = 60.0
_IDENTITY_REFRESHING = {"at": 0.0}

#: 客户端运行时（Electron 44.9.3 自带）的 Node 版本 —— 身份指纹的**一部分**。
#:
#: 2026-12-28 从 `freecode.exe` 里扫出 `v24.22.0`（10 次，带 v 前缀）。
#: 以前这里写死 `v22.20.0`，于是 `system_shape` 与客户端算出来的**不一样**，
#: 上游看到的是一台「没见过的设备」—— 这正是 `desktop_client_required`
#: （「请在最新客户端里登录一次」）的现场表现。
NODE_VERSION = os.environ.get("FREECODE_NODE_VERSION") or "v24.22.0"

#: 客户端 `D3e()` 的占位串黑名单：这些「序列号/型号」是 OEM 的废话，不算硬件特征
_PLACEHOLDER = re.compile(
    r"^(unknown|none|null|default string|to be filled by o\.e\.m\.?|"
    r"not specified|not applicable|n/a|system serial number|system product name|0+)$",
    re.I)
#: 客户端 `E3e`：一眼假的 UUID（全同字节 / 固定占位值）不算设备身份
_FAKE_UUIDS = {"03000200040005000006000700080009",
               "00020003000400050006000700080009",
               "123456781234567890abcddeefaabbcc"}


def clean_text(value) -> str:
    """客户端 `D3e()`：压空白、去占位串。"""
    text = " ".join(str(value or "").split())
    if not text or _PLACEHOLDER.match(text):
        return ""
    return text


def uuid_or_empty(value) -> str:
    """客户端 `Ile()`：全同字节 / 占位 UUID 归零，其余**原样**（不重排大小写）。"""
    raw = str(value or "")
    compact = raw.replace("-", "").lower()
    if re.fullmatch(r"([0-9a-f]{2})\1{15}", compact) or compact in _FAKE_UUIDS:
        return ""
    return raw


def int_or_zero(value) -> int:
    """客户端 `ii()`：非负安全整数，否则 0。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if 0 <= number < 2 ** 53 else 0


def mac_ok(value) -> bool:
    """客户端 `U3e()`：`xx:xx:xx:xx:xx:xx` 且不是全零。"""
    text = str(value or "")
    return bool(re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", text, re.I)
                and text.lower() != "00:00:00:00:00:00")


def normalize_snapshot(snapshot: dict) -> dict:
    """客户端 `M3e()`：把硬件快照归一到**参与指纹**的那个形状。

    这里必须逐字段对齐客户端，否则 `system_shape` 的哈希不一样 ——
    上游会判断「这台设备没见过」。
    """
    source = snapshot or {}
    system = source.get("system") or {}
    cpu = source.get("cpu") or {}
    os_info = source.get("os") or {}
    runtime = source.get("runtime") or {}
    network = source.get("network") or {}
    macs = [str(item) for item in (network.get("macAddresses") or [])
            if mac_ok(item)]
    return {
        "machineId": clean_text(source.get("machineId")),
        "system": {
            "manufacturer": clean_text(system.get("manufacturer")),
            "model": clean_text(system.get("model")),
            "serial": clean_text(system.get("serial")),
            "uuid": uuid_or_empty(clean_text(system.get("uuid"))),
        },
        "cpu": {
            "manufacturer": clean_text(cpu.get("manufacturer")),
            "brand": clean_text(cpu.get("brand")),
            "cores": int_or_zero(cpu.get("cores")),
            "physicalCores": int_or_zero(cpu.get("physicalCores")),
        },
        "os": {
            "platform": clean_text(os_info.get("platform")),
            "distro": clean_text(os_info.get("distro")),
            "arch": clean_text(os_info.get("arch")),
            "hostname": clean_text(os_info.get("hostname")),
        },
        "runtime": {
            "nodeVersion": str(runtime.get("nodeVersion") or NODE_VERSION),
            "platform": clean_text(runtime.get("platform")),
            "arch": clean_text(runtime.get("arch")),
            "shell": clean_text(runtime.get("shell")),
            "cpuCount": int_or_zero(runtime.get("cpuCount")),
            "memoryBucketGiB": int_or_zero(runtime.get("memoryBucketGiB")),
        },
        "network": {
            "macAddresses": sorted(set(macs)),
            "interfaceCount": int_or_zero(network.get("interfaceCount")),
        },
    }


# ---------------------------------------------------------------------------
# 编码小工具
# ---------------------------------------------------------------------------
def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    raw = str(text or "").encode("ascii")
    return base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))


def sha256_b64u(data) -> str:
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return b64u(hashlib.sha256(payload).digest())


def stable_json(obj) -> str:
    """键排序 + 紧凑分隔符。上游对快照做哈希，多一个空格就换指纹。

    ⚠️ 只用于**机器身份的指纹计算**（客户端 `stableJson` 就是这么排的）。
    DPoP 的 JWT 分段必须用 `compact_json` —— 那里靠键的插入顺序。
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compact_json(obj) -> str:
    """紧凑但不排序（保持插入顺序）。

    客户端 `createDpopProof` 直接 `JSON.stringify({typ, alg, jwk})` /
    `JSON.stringify({htm, htu, iat, jti, ath})`，顺序即字面顺序。JWS 的
    Signing Input 是原始字节，上游做的是「重算签名 + 比对上文」，
    键顺序变了签名仍然能验过，但报文的字节特征与官方客户端不一致 ——
    这是被动指纹里最容易被挑出来的一条，所以这里严格复刻插入顺序。
    """
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# DPoP
# ---------------------------------------------------------------------------
def private_key_from_jwk(jwk: dict):
    """把客户端的 P-256 私钥 JWK 还原成 cryptography 私钥对象。"""
    if not isinstance(jwk, dict):
        raise ValueError("DPoP 私钥缺失")
    d = jwk.get("d")
    if not d:
        raise ValueError("DPoP 私钥缺少 d 分量")
    secret = int.from_bytes(b64u_decode(d), "big")
    key = ec.derive_private_key(secret, ec.SECP256R1())
    x = jwk.get("x")
    y = jwk.get("y")
    if x and y:
        numbers = key.public_key().public_numbers()
        if (numbers.x != int.from_bytes(b64u_decode(x), "big")
                or numbers.y != int.from_bytes(b64u_decode(y), "big")):
            raise ValueError("DPoP 私钥与公钥分量不匹配")
    return key


def public_jwk_of(key) -> dict:
    numbers = key.public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64u(numbers.x.to_bytes(32, "big")),
        "y": b64u(numbers.y.to_bytes(32, "big")),
    }


def new_private_jwk() -> dict:
    """生成一把新的 P-256 私钥 JWK（DPoP 用；每个设备/每次登录一把）。"""
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.private_numbers()
    public = numbers.public_numbers
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64u(public.x.to_bytes(32, "big")),
        "y": b64u(public.y.to_bytes(32, "big")),
        "d": b64u(numbers.private_value.to_bytes(32, "big")),
    }

def _raw_signature(der: bytes) -> bytes:
    """DER(SEQUENCE{INTEGER r, INTEGER s}) → r||s 各 32 字节。"""
    index = 2
    if der[0] != 0x30:
        raise ValueError("DPoP 签名不是 DER 序列")
    if der[1] & 0x80:
        index += der[1] & 0x7F
    def read_int(offset: int) -> tuple[int, int]:
        if der[offset] != 0x02:
            raise ValueError("DPoP 签名分量不是 INTEGER")
        length = der[offset + 1]
        start = offset + 2
        return int.from_bytes(der[start:start + length], "big"), start + length
    r, cursor = read_int(index)
    s, _ = read_int(cursor)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def clock_offset_ms() -> float:
    return _CLOCK_OFFSET_MS


def set_clock_offset_ms(value: float) -> None:
    """用上游 `x-freecode-server-time` 校准 iat（只容忍 2 秒偏差）。"""
    global _CLOCK_OFFSET_MS
    try:
        _CLOCK_OFFSET_MS = float(value)
    except (TypeError, ValueError):
        _CLOCK_OFFSET_MS = 0.0


def now_seconds() -> int:
    return int(time.time() + _CLOCK_OFFSET_MS / 1000.0)


def now_ms() -> int:
    """**校准后**的当前毫秒（客户端 `Math.trunc(dpopNow())`）。

    客户端的 `dpopNow()` 不是裸墙钟：

    ```js
    function dpopNow(){
      return dpopClock
        ? dpopClock.timestamp + performance.now() - dpopClock.received
        : now();
    }
    ```

    即「以上游 `x-freecode-server-time` 为基准 + 本地经过的毫秒」。
    上游只容忍 2 秒偏差，所以凡是要把时间戳**发给上游**的字段
    （DPoP 的 `iat`、resume 的 `created_at_ms`）都必须用这个口径，
    不能用没校准的 `time.time()`。

    2026-12-29 复核客户端 44.9.3：`attemptCreatedAtMs = Math.trunc(dpopNow())`
    与 `x-freecode-resume-created-at` 用的是同一个值。
    """
    return int(time.time() * 1000.0 + _CLOCK_OFFSET_MS)


def dpop_proof(jwk: dict, method: str, url: str, *, access_token: str = "",
               nonce: str = "", iat: int | None = None) -> str:
    """生成 DPoP 头部（紧凑 JWT）。`url` 里的查询串会被丢掉。

    ## 与官方客户端的逐字节对齐

    客户端（`runtime.mjs: createDpopProof`）：

        header  = {typ:"dpop+jwt", alg:"ES256", jwk:{kty,crv,x,y}}
        payload = {htm, htu, iat, jti}  (+ ath)
        base64url(JSON.stringify(...))   ← 不排序

    所以这里用 `compact_json`（保持插入顺序）而不是 `stable_json`。
    公钥 JWK 也只放 kty/crv/x/y 四个字段 —— 客户端就是这么裁的，
    多带 `ext`/`key_ops` 会让 header 长度与官方报文不同。
    """
    key = private_key_from_jwk(jwk)
    parsed = _split_url(url)
    payload = {
        "htm": str(method or "POST").upper(),
        "htu": parsed,
        "iat": int(iat if iat is not None else now_seconds()),
        "jti": str(uuid.uuid4()),
    }
    if access_token:
        payload["ath"] = sha256_b64u(access_token)
    if nonce:
        payload["nonce"] = nonce
    public = public_jwk_of(key)
    header = {"typ": "dpop+jwt", "alg": "ES256",
              "jwk": {"kty": public["kty"], "crv": public["crv"],
                      "x": public["x"], "y": public["y"]}}
    signing_input = "%s.%s" % (b64u(compact_json(header).encode()),
                               b64u(compact_json(payload).encode()))
    der = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    return signing_input + "." + b64u(_raw_signature(der))


def _split_url(url: str) -> str:
    """origin + pathname（DPoP 的 htu 不含查询串与 fragment）。"""
    text = str(url or "")
    for sep in ("?", "#"):
        cut = text.find(sep)
        if cut >= 0:
            text = text[:cut]
    return text


# ---------------------------------------------------------------------------
# 客户端头
# ---------------------------------------------------------------------------
def client_headers(installation_id: str = "", *, identity: str = "",
                   extra: dict | None = None,
                   engine_user_agent: bool = True) -> dict:
    """每个请求都要带的客户端身份头（缺 UA 会被 Cloudflare 403 error 1010）。

    ## 与官方客户端的头集合逐项对齐

    `runtime.mjs: freeCodeClientHeaders` 只产出这 6 个：

        user-agent / x-freecode-version / x-freecode-platform /
        x-freecode-architecture / x-freecode-device-label / x-freecode-timezone

    再加 `identityHeaders()` 补的 `x-freecode-installation`，以及
    `loadHardwareSnapshot()` 补的 `x-freecode-machine-identity`。

    ⚠️ 这里**不放** `accept`：客户端在 auth 与 infer 两条路径上各自显式设
    accept，由调用方按场景给。

    ## ⚠️ `user-agent` 有**两个**取值，按路径区分（2026-12-28 复核）

    客户端 44.9.3 的 UA 是**分路径**的，这一点上一轮没查清：

      * **推理路径**（relay → 上游 `/inference/v1/messages`）
        用**引擎** UA：`opencode/latest/<engineVersion>/cli`。
        relay 段（runtime.mjs @1752715）把下游引擎的 UA 原样透传：
            if(incoming.headers["user-agent"])headers2["user-agent"]=incoming.headers["user-agent"];
        而引擎是以 `--user-agent=opencode/latest/2.5.1/cli` 启动的
        （`opencode.exe` Bun 编译产物的 argv 模板，`resources/engine/version.json`
        = `{"engineVersion":"2.5.1"}` 与之对应）。

      * **其余所有路径**（token 刷新 / get-session / device code /
        funded-models / account-slots / profile / telemetry …）
        用**客户端** UA：`FreeCode/<clientVersion>`。
        这是 `freeCodeClientHeaders` 的默认值，relay 不参与这些请求，
        所以 `sendRequest` 里 `requestHeaders={...authenticated,...identity2}`
        让 identity2 的 `FreeCode/<ver>` 生效。

    推理门禁只认引擎 UA（实测：`FreeCode/0.1.0-rc.2039` → 403
    `desktop_client_required`；`opencode/latest/2.5.1/cli` → 200），
    所以**默认**用引擎 UA；auth 路径传 `engine_user_agent=False`。

    `x-freecode-version` 两种路径都一样（客户端版本），不受此参数影响。
    """
    version = endpoints.client_version()
    headers = {
        "user-agent": (endpoints.client_ua() if engine_user_agent
                       else endpoints.client_app_ua()),
        "x-freecode-version": version,
        "x-freecode-platform": _platform_name(),
        "x-freecode-architecture": _arch_name(),
        "x-freecode-device-label": _device_label(),
        "x-freecode-timezone": _timezone_name(),
        "accept": "application/json",
        "accept-language": "zh-CN",
    }
    if installation_id:
        headers["x-freecode-installation"] = str(installation_id)
    if identity:
        headers["x-freecode-machine-identity"] = str(identity)
    if extra:
        headers.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return headers


def _platform_name() -> str:
    """`x-freecode-platform` —— 必须与**机器身份画像**一致，不是网关宿主机的。

    ## 为什么不能报宿主机平台

    网关跑在 Linux 服务器上，如果这里直接报 `linux`，就会和
    `virtual_snapshot()` 生成的 Windows 画像（`os.platform = "win32"`、
    `os.distro = "Windows 10.0.xxxxx"`）**自相矛盾** —— 同一份
    `x-freecode-machine-identity` 声称是 Windows，头里却说 linux。

    真实桌面端这两个值天然一致（都在 Windows 上跑）。上游若做交叉校验，
    这种矛盾正是「这不像真客户端」的证据。

    ## 取值

    有 `FREECODE_PLATFORM` 环境变量就尊重它；否则跟随画像口径，即 `win32`。
    """
    forced = str(os.environ.get("FREECODE_PLATFORM") or "").strip().lower()
    if forced in ("win32", "darwin", "linux"):
        return forced
    # 与 virtual_snapshot() 保持一致（画像恒为 Windows 形态）
    return "win32"


def _device_label_for(platform_name: str) -> str:
    """客户端 `deviceLabel(platform)` 的三个固定字面量。"""
    mapping = {"win32": "Free Code on Windows",
               "darwin": "Free Code on macOS",
               "linux": "Free Code on Linux"}
    return mapping.get(platform_name, "Free Code")


def _arch_name() -> str:
    """客户端用 `process.arch` → x64 / arm64 / ia32。"""
    machine = (platform.machine() or "").lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if sys.maxsize <= 2 ** 32:
        return "ia32"
    return "x64"


def _device_label() -> str:
    """`x-freecode-device-label` —— 跟随 `_platform_name()`，两者必须配对。"""
    return _device_label_for(_platform_name())


def _timezone_name() -> str:
    """时区名必须能进 HTTP 头（ASCII）。

    `time.tzname` 在中文 Windows 上是「中国标准时间」，直接放进头会让 httpx 抛
    UnicodeEncodeError；所以只认 TZ 环境变量和注册表里的英文键名。

    ## 为什么兜底值是 `Asia/Shanghai` 而不是 `UTC`

    客户端的时区来自 `Intl.DateTimeFormat().resolvedOptions().timeZone`，
    在中文 Windows 上返回 **IANA 名**（`Asia/Shanghai`），不是 `UTC`，
    也不是 Windows 那种 `China Standard Time`（后者不在客户端的
    `TIMEZONE` 正则 `^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}$` 内，
    客户端会把它丢掉）。

    更关键的是**自洽性**：`x-freecode-platform` 报 `win32`、
    `x-freecode-device-label` 报 `Free Code on Windows`、机器画像也是
    Windows 10 —— 这台「机器」不可能装在 UTC 时区。头里写着 `UTC` 而画像
    是 Windows，等于自曝「这些头是拼出来的」。所以兜底取 `Asia/Shanghai`，
    与服务器所在时区、也与画像自洽。

    服务器上 `TZ=Asia/Shanghai`（systemd 环境），这一项实际就取到了正确值；
    兜底只是防止 TZ 未配置时露馅。
    """
    for value in (os.environ.get("TZ"), _windows_timezone_key(), ""):
        text = str(value or "").strip()
        if text and text.isascii():
            return text
    return "Asia/Shanghai"


def _windows_timezone_key() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    path = r"SYSTEMCurrentControlSetControlTimeZoneInformation"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as handle:
            value, _ = winreg.QueryValueEx(handle, "TimeZoneKeyName")
            return str(value or "")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# 设备身份头
# ---------------------------------------------------------------------------
def component_hash(kind: str, value: str) -> str:
    return sha256_b64u(COMPONENT_SALT + str(kind) + "\x00" + str(value))


def _decode_console(raw: bytes) -> str:
    """命令行输出解码：中文 Windows 上 reg / getmac 是 GBK，powershell 是 UTF-8。

    统一按「UTF-8 → 本地代码页 → 替换」的顺序试，绝不让解码异常打断取硬件信息。
    """
    if not raw:
        return ""
    for encoding in ("utf-8", locale.getpreferredencoding(False) or "cp936", "gbk"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _run(cmd: list[str], timeout: float = 20.0) -> str:
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              creationflags=_no_window())
        return _decode_console(done.stdout or b"")
    except Exception:  # noqa: BLE001 - 取硬件信息失败要能降级
        return ""


def _no_window() -> int:
    """Windows 上别弹黑框（打包成桌面端后很显眼）。"""
    if sys.platform != "win32":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _machine_guid() -> str:
    if sys.platform != "win32":
        return ""
    out = _run(["reg", "query", r"HKLM\SOFTWARE\Microsoft\Cryptography",
                "/v", "MachineGuid"], timeout=10)
    match = re.search(r"MachineGuid\s+REG_SZ\s+(\S+)", out)
    return match.group(1) if match else ""


def _cim(class_name: str, props: list[str]) -> dict:
    if sys.platform != "win32":
        return {}
    script = ("$o=Get-CimInstance Win32_%s | Select-Object %s | ConvertTo-Json -Compress; $o"
              % (class_name, ",".join(props)))
    out = _run(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-Command", script], timeout=25).strip()
    if not out:
        return {}
    try:
        data = json.loads(out)
    except ValueError:
        return {}
    if isinstance(data, list):
        return data[0] if data else {}
    return data if isinstance(data, dict) else {}


def _mac_addresses() -> tuple[list[str], int]:
    """`(有效 MAC 列表, 网络接口总数)`。

    客户端 `hardwareSnapshot()`：

        macAddresses   = 各接口地址里 !internal && validMac 的，去重后 sort()
        interfaceCount = Object.keys(networkInterfaces()).length

    ⚠️ 两者的口径**不一样**：接口数包含 internal / 无效 MAC 的接口（回环、
    VPN、虚拟网卡），所以 `interfaceCount >= len(macAddresses)`。旧实现把
    `interfaceCount` 写成 MAC 条数，这在多网卡机上必然与客户端不同。
    """
    out = _run(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                "Get-NetAdapter -ErrorAction SilentlyContinue | "
                "Select-Object -ExpandProperty MacAddress"], timeout=15)
    found: list[str] = []
    if out.strip():
        for line in out.splitlines():
            mac = line.strip().lower().replace("-", ":")
            if _valid_mac(mac):
                found.append(mac)
    else:
        # 兜底：getmac 的输出（虚拟网卡里 powershell 可能不可用）
        text = _run(["getmac", "/fo", "csv", "/nh"], timeout=10)
        for line in text.splitlines():
            parts = line.replace('"', "").split(",")
            mac = (parts[0] if parts else "").strip().lower().replace("-", ":")
            if _valid_mac(mac):
                found.append(mac)
    # 接口总数：客户端数的是 networkInterfaces() 的键，不是 MAC 条数。
    try:
        interfaces = 0
        for name, entries in socket.if_nameindex():
            interfaces += 1
    except Exception:  # noqa: BLE001
        interfaces = len(found)
    return sorted(set(found)), max(interfaces, len(found))


def _valid_mac(value: str) -> bool:
    """客户端 `validMac`：排除全零，必须是 6 组十六进制（大小写不敏感）。"""
    text = str(value or "")
    if not text or text.lower() == "00:00:00:00:00:00":
        return False
    return bool(re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", text, re.IGNORECASE))


def machine_snapshot() -> dict:
    """本机硬件快照（客户端 runtime.mjs 里的同一份结构）。

    ## 逐字段对齐客户端 `hardwareSnapshot()`

    | 字段 | 客户端来源 | 旧实现的偏差 |
    |---|---|---|
    | `os.distro` | ``Windows ${os.release()}`` | 旧值 `Windows_NT <platform.version()>` ← **口径不同** |
    | `cpu.cores` | `NumberOfLogicalProcessors` | 旧值取 `NumberOfCores`（物理核）← **语义错位** |
    | `cpu.physicalCores` | `NumberOfCores` | 同左（碰巧一致） |
    | `network.interfaceCount` | `Object.keys(interfaces).length` | 旧值取 MAC 条数 ← **口径不同** |
    | `runtime.shell` | `basename(ComSpec)` = `cmd.exe` | 旧值写死 `cmd.exe`（一致） |

    这些字段都进 `system_shape` 分量与总指纹，任一处口径不同 → 同一个真实设备
    在客户端与网关算出的 `f` 不同，隔着同一台机器出现两个身份，是最刺眼的矛盾。
    """
    if not _is_real_windows():
        return {}
    cs = _cim("ComputerSystemProduct", ["UUID", "IdentifyingNumber"])
    bios = _cim("BIOS", ["SerialNumber"])
    system = _cim("ComputerSystem", ["Manufacturer", "Model"])
    cpu = _cim("Processor", ["Name", "NumberOfCores", "NumberOfLogicalProcessors",
                             "Manufacturer"])
    macs, interfaces = _mac_addresses()
    serial = str(bios.get("SerialNumber") or cs.get("IdentifyingNumber") or "")
    release = platform.release() or platform.version()
    return {
        "machineId": machine_id,
        "system": {
            "manufacturer": str(system.get("Manufacturer") or ""),
            "model": str(system.get("Model") or ""),
            "serial": serial,
            "uuid": str(cs.get("UUID") or ""),
        },
        "cpu": {
            "manufacturer": str(cpu.get("Manufacturer") or ""),
            "brand": str(cpu.get("Name") or ""),
            # 客户端：cores=逻辑处理器数，physicalCores=物理核数
            "cores": int(cpu.get("NumberOfLogicalProcessors")
                         or cpu.get("NumberOfCores") or 0),
            "physicalCores": int(cpu.get("NumberOfCores") or 0),
        },
        "os": {
            "platform": "win32",
            # 客户端：`Windows ${release()}`
            "distro": "Windows %s" % release,
            "arch": _arch_name(),
            "hostname": socket.gethostname(),
        },
        "runtime": {
            "nodeVersion": CLIENT_NODE_VERSION,
            "platform": "win32",
            "arch": _arch_name(),
            "shell": "cmd.exe",
            "cpuCount": os.cpu_count() or 0,
            "memoryBucketGiB": _memory_bucket(),
        },
        "network": {
            "macAddresses": macs[:MAX_MAC_ADDRESSES],
            "interfaceCount": interfaces,
        },
    }


def _is_real_windows() -> bool:
    """是不是真的跑在 Windows 上（Linux 网关走虚拟画像）。"""
    return sys.platform == "win32" and not os.environ.get("FREECODE_FORCE_VIRTUAL_HW")


def _memory_bucket() -> int:
    """内存按 2 的幂归桶（客户端这么做：32GB → 32，48GB → 32）。"""
    try:
        total = _total_memory_gib()
    except Exception:  # noqa: BLE001
        return 16
    if total <= 0:
        return 16
    import math
    return int(2 ** round(math.log2(total)))


def _total_memory_gib() -> float:
    if sys.platform == "win32":
        class _Memory(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = _Memory()
        status.dwLength = ctypes.sizeof(_Memory)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0.0
        return status.ullTotalPhys / float(1024 ** 3)
    return 0.0


def machine_identity(*, refresh: bool = False, seed: str = "") -> str:
    """`x-freecode-machine-identity` 的值（base64url(JSON)，进程内缓存）。

    ## seed 是什么，为什么必须传

    网关跑在 Linux 服务器上，`machine_snapshot()` 返回 `{}` —— 硬件分量全空，
    身份退化成 `q=weak`、`c={}`。旧实现让**所有账号共用这一个弱身份**：
    上游按身份归因设备，几十个号在它眼里就是同一台机器，这是「一个号出事、
    整批一起 403」的直接成因。

    所以身份必须**按账号派生**：seed 取 `installation_id`（客户端本来就为
    每台机器生成唯一一个），用它确定性生成一份硬件画像。同一 seed 恒得同一
    身份（客户端也是缓存不变的），不同 seed 得不同身份（= 不同设备）。

    真 Windows 本机（`_is_real_windows()`）且没给 seed 时，仍读真实硬件 ——
    这是「控制台导入本机登录态」场景，必须与客户端算出一模一样的指纹。

    ## 落盘缓存（main v2.0.0 保留，仅 seed 为空时生效）

    第一次算本机身份要跑 5 个外部进程（~4s，并行后）。服务重启一次就重付一次，
    所以 seed 为空时把身份落盘；冷启动读文件 (<1ms)，超过 `IDENTITY_DISK_TTL`
    才在后台重算。seed 派生的账号身份仍只走内存缓存（数量多、每个不一样）。
    """
    cache_key = str(seed or "")
    if not cache_key:
        with _IDENTITY_LOCK:
            if not refresh:
                override = _read_identity_override()
                if override:
                    _IDENTITY_CACHE[cache_key] = (override, time.time())
                    return override
                stored = _read_disk_identity()
                if stored:
                    _IDENTITY_CACHE[cache_key] = (stored[0], stored[1])
                    if time.time() - stored[1] > IDENTITY_DISK_TTL:
                        _prewarm_identity()
                    return stored[0]
    with _IDENTITY_LOCK:
        cached = _IDENTITY_CACHE.get(cache_key)
        if cached and not refresh:
            return cached[0]
    snapshot = machine_snapshot()
    if not snapshot:
        snapshot = virtual_snapshot(cache_key or "miraihub-default")
    value, quality = _identity_from_snapshot(snapshot)
    if not cache_key:
        # 落盘：冷启动 / 缓存损坏时重算完都要写回，下次启动直接读文件
        try:
            _write_disk_identity(value)
        except Exception:  # noqa: BLE001 - 写不进去只影响下次启动
            logger.debug("写机器身份缓存失败", exc_info=True)
    with _IDENTITY_LOCK:
        if len(_IDENTITY_CACHE) >= 256:
            # 只保留最近用到的（按时间淘汰最旧的），别让缓存无限长。
            for key, _ in sorted(_IDENTITY_CACHE.items(),
                                 key=lambda kv: kv[1][1])[:64]:
                _IDENTITY_CACHE.pop(key, None)
        _IDENTITY_CACHE[cache_key] = (value, time.time())
    return value


def normalize_snapshot(snapshot: dict) -> dict:
    """清洗 + 归一快照 —— 逐项复刻客户端 `normalizeSnapshot()`。

    ## 为什么必须先归一化再算指纹

    客户端算 `f` 时哈希的是 `normalizeSnapshot()` 的**输出**，不是原始采集值：

        f = sha256("freecode:machine-fingerprint:v1\\0" + stableJson(normalized))

    归一化会做这些变形，任何一条不做，指纹就与真实客户端不同：
      - 每个文本字段 `cleanSignal`（trim、空白折叠、占位值 → 空串）
      - MAC 去重 + 排序
      - `system.uuid` 过 `hardwareUUID`（全同字节 / 通用 UUID → 空串）
      - 数值字段取非负安全整数，否则 0
      - **键序固定**为 cpu/machineId/network/os/runtime/system

    参考实现（dsh-freecode-connect `identity.mjs: normalizeSnapshot`）与
    客户端逐字段一致；这里是同一份口径的 Python 版。
    """
    def text(value) -> str:
        return _clean_signal(value)

    def count(value) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 0
        return number if number > 0 else 0

    macs = []
    seen = set()
    for mac in (snapshot.get("network") or {}).get("macAddresses") or []:
        cleaned = text(mac)
        # 客户端在采集层用 `validMac` 挡掉全零 MAC；这里在归一化层再挡一次，
        # 否则手工/虚拟快照里的 00:00:… 会进指纹，与真实客户端算出不同的 f。
        if cleaned and cleaned not in seen and _valid_mac(cleaned):
            seen.add(cleaned)
            macs.append(cleaned)
    macs.sort()

    return {
        "cpu": {
            "brand": text((snapshot.get("cpu") or {}).get("brand")),
            "cores": count((snapshot.get("cpu") or {}).get("cores")),
            "manufacturer": text((snapshot.get("cpu") or {}).get("manufacturer")),
            "physicalCores": count((snapshot.get("cpu") or {}).get("physicalCores")),
        },
        "machineId": text(snapshot.get("machineId")),
        "network": {
            "interfaceCount": count((snapshot.get("network") or {}).get("interfaceCount")),
            "macAddresses": macs,
        },
        "os": {
            "arch": text((snapshot.get("os") or {}).get("arch")),
            "distro": text((snapshot.get("os") or {}).get("distro")),
            "hostname": text((snapshot.get("os") or {}).get("hostname")),
            "platform": text((snapshot.get("os") or {}).get("platform")),
        },
        "runtime": {
            "arch": text((snapshot.get("runtime") or {}).get("arch")),
            "cpuCount": count((snapshot.get("runtime") or {}).get("cpuCount")),
            "memoryBucketGiB": count((snapshot.get("runtime") or {}).get("memoryBucketGiB")),
            "nodeVersion": text((snapshot.get("runtime") or {}).get("nodeVersion")),
            "platform": text((snapshot.get("runtime") or {}).get("platform")),
            "shell": text((snapshot.get("runtime") or {}).get("shell")),
        },
        "system": {
            "manufacturer": text((snapshot.get("system") or {}).get("manufacturer")),
            "model": text((snapshot.get("system") or {}).get("model")),
            "serial": text((snapshot.get("system") or {}).get("serial")),
            "uuid": _hardware_uuid(text((snapshot.get("system") or {}).get("uuid"))),
        },
    }


#: 客户端 `CLEAN_SIGNAL_EMPTY`：这些占位值等同于「没有信息」。
_CLEAN_SIGNAL_EMPTY = frozenset({
    "unknown", "none", "null", "default string",
    "to be filled by o.e.m.", "to be filled by o.e.m",
    "not specified", "not applicable", "n/a",
    "system serial number", "system product name",
})


def _clean_signal(value) -> str:
    """客户端 `cleanSignal`：trim、空白折叠、占位值/全零 → 空串。"""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return ""
    if text.lower() in _CLEAN_SIGNAL_EMPTY:
        return ""
    # 全 0 的串（"0"、"0000"）同样视为无信息
    if re.fullmatch(r"0+", text):
        return ""
    return text


def _hardware_uuid(value: str) -> str:
    """客户端 `hardwareUUID`：全同字节的 UUID 与通用 UUID 一律丢弃。"""
    hexed = str(value or "").replace("-", "").lower()
    if len(hexed) >= 2:
        head = hexed[:2]
        if all(hexed[index:index + 2] == head for index in range(0, len(hexed), 2)):
            return ""
    if hexed in GENERIC_HARDWARE_UUIDS:
        return ""
    return str(value or "")


def _identity_from_snapshot(snapshot: dict) -> tuple[str, str]:
    """快照 → (`x-freecode-machine-identity` 值, quality)。

    严格复刻客户端 `calculateMachineIdentity()`：
      - **先 `normalize_snapshot`**（清洗 + 键序固定），再算一切哈希
      - `components` 用 `compactObject` 语义（空值/空数组剔除）
      - `mac` 是**数组**（长度上限 8）
      - `f = sha256("freecode:machine-fingerprint:v1\\0" + stableJson(normalized))`
      - `q`：有 machineId 或 system.uuid → strong；有 MAC → medium；否则 weak

    指纹必须哈希**归一化之后**的快照：客户端就是这么算的。直接哈希原始
    采集值，任意一个字段多一个空格、MAC 顺序不同、或带了个占位序列号，
    都会让同一台机器在客户端与网关得到两个不同的 `f`。
    """
    norm = normalize_snapshot(snapshot)
    components: dict[str, object] = {}
    pairs = (
        ("os_machine", norm["machineId"]),
        ("hardware_uuid", norm["system"]["uuid"]),
        ("hardware_serial", norm["system"]["serial"]),
        ("hostname", norm["os"]["hostname"]),
    )
    for kind, value in pairs:
        hashed = component_hash(kind, value)
        if hashed:
            components[kind] = hashed

    # system_shape 的哈希输入是客户端自己构造的字面量（键排序后序列化）
    shape = stable_json({
        "manufacturer": norm["system"]["manufacturer"],
        "model": norm["system"]["model"],
        "cpu": norm["cpu"],
        "platform": norm["os"]["platform"],
        "distro": norm["os"]["distro"],
        "arch": norm["os"]["arch"],
        "memoryBucketGiB": norm["runtime"]["memoryBucketGiB"],
    })
    shape_hash = component_hash("system_shape", shape)
    if shape_hash:
        components["system_shape"] = shape_hash

    mac_hashes = [component_hash("mac", mac)
                  for mac in norm["network"]["macAddresses"][:MAX_MAC_ADDRESSES]]
    mac_hashes = [item for item in mac_hashes if item]
    if mac_hashes:
        components["mac"] = mac_hashes

    strong = bool(snapshot["machineId"] or snapshot["system"]["uuid"])
    quality = "strong" if strong else ("medium" if mac_hashes else "weak")
    identity = {
        "v": IDENTITY_VERSION,
        "f": sha256_b64u(FINGERPRINT_SALT + stable_json(norm)),
        "q": quality,
        "c": components,
    }
    return b64u(compact_json(identity).encode("utf-8")), quality


def identity_strength(*, seed: str = "") -> str:
    """把缓存的 q 值取出来（面板展示「设备可信度」）。"""
    try:
        raw = json.loads(b64u_decode(machine_identity(seed=seed)).decode("utf-8"))
        return str(raw.get("q") or "")
    except Exception:  # noqa: BLE001
        return ""


def reset_identity_cache() -> None:
    with _IDENTITY_LOCK:
        _IDENTITY_CACHE.clear()


# ---------------------------------------------------------------------------
# 虚拟硬件画像（服务器侧）
# ---------------------------------------------------------------------------
#: 客户端跑在 Node 22 上（Electron 44 → Node 22.x）。这个值是快照的一部分，
#: 写错会让 `system_shape` 与真实客户端不同。
CLIENT_NODE_VERSION = "v22.20.0"

#: 真实存在过的整机型号（厂商 + 型号 + CPU 组合要自洽，别拼出「联想的
#: MacBook」这种一眼假的组合）。这些组合都被大量用户使用，不具辨识度。
_HARDWARE_PROFILES = (
    ("LENOVO", "82RN", "12th Gen Intel(R) Core(TM) i5-12500H",
     "Intel", 16, 12, 16),
    ("ASUSTeK COMPUTER INC.", "Zenbook UX3402ZA",
     "12th Gen Intel(R) Core(TM) i7-1260P", "Intel", 16, 12, 16),
    ("Dell Inc.", "Vostro 3520",
     "12th Gen Intel(R) Core(TM) i5-1235U", "Intel", 12, 10, 16),
    ("Micro-Star International Co., Ltd.", "Modern 15 B12M",
     "12th Gen Intel(R) Core(TM) i7-1255U", "Intel", 12, 10, 16),
    ("LENOVO", "21E6",
     "AMD Ryzen 7 5800H with Radeon Graphics", "AMD", 16, 8, 32),
    ("ASUSTeK COMPUTER INC.", "ROG Strix G513QY",
     "AMD Ryzen 9 5900HX with Radeon Graphics", "AMD", 16, 8, 16),
    ("Dell Inc.", "XPS 15 9520",
     "12th Gen Intel(R) Core(TM) i7-12700H", "Intel", 20, 14, 32),
    ("Hewlett-Packard", "HP ENVY x360 Convertible 13-bf0xxx",
     "12th Gen Intel(R) Core(TM) i7-1250U", "Intel", 12, 10, 16),
    ("Gigabyte Technology Co., Ltd.", "B660M DS3H AX DDR4",
     "12th Gen Intel(R) Core(TM) i5-12400", "Intel", 12, 6, 32),
    ("ASRock", "B550M Steel Legend",
     "AMD Ryzen 5 5600 6-Core Processor", "AMD", 12, 6, 16),
)

#: BIOS 厂商 → 与主板品牌自洽的搭配（客户端 `system.manufacturer` 与
#: BIOS 厂商在上游是分开的信号，串味会被看出是拼的）。
_BIOS_VENDORS = {
    "LENOVO": ("LENOVO", "N2WET40W (1.31 )"),
    "ASUSTeK COMPUTER INC.": ("American Megatrends International, LLC.", "UX3402ZA.310"),
    "Dell Inc.": ("Dell Inc.", "1.14.0"),
    "Micro-Star International Co., Ltd.": ("American Megatrends International, LLC.", "E15B2IMS.30C"),
    "Hewlett-Packard": ("AMI", "F.13"),
    "Gigabyte Technology Co., Ltd.": ("American Megatrends International, LLC.", "F7"),
    "ASRock": ("American Megatrends International, LLC.", "P2.30"),
}

#: 常见的显示器 / 磁盘 / 卷，用于把快照填得像个正常装机（不影响指纹分量，
#: 但 `hardwareSnapshot()` 里也没有这些，留着位置便于日后扩展）。
_HOSTNAME_PREFIXES = ("DESKTOP", "LAPTOP", "WIN")


def _seeded_random(seed: str):
    """确定性随机源：同一 seed 同一序列（跨进程、跨重启都稳定）。"""
    import random

    digest = hashlib.sha256(("freecode:virtual-hw:v1:" + str(seed)).encode()).digest()
    return random.Random(int.from_bytes(digest, "big"))


def _mac_from_seed(rng, index: int) -> str:
    """生成厂商 OUI 的 MAC。

    用真实厂商前缀而不是 `02:` 本地管理位 —— 上游如果有 OUI 层面的判断
    （免费额度农场识别通常从这一步开始），`02:` 前缀在真实用户里几乎不存在。
    这里避开组播位（第一个字节的最低位）与本地管理位（0x02）。
    """
    oui = ("00:1b:21", "00:0c:29", "3c:7c:3f", "a4:bb:6d",
           "00:50:56", "00:16:3e", "d8:5e:d3", "88:d7:f6",
           "2c:f0:5d", "04:d4:c4")
    prefix = oui[(rng.getrandbits(16) + index) % len(oui)]
    return "%s:%02x:%02x:%02x" % (prefix,
                                  rng.randrange(1, 256),
                                  rng.randrange(256),
                                  rng.randrange(256))


def virtual_snapshot(seed: str) -> dict:
    """按 seed 确定性生成一份**看起来是真机**的硬件快照。

    ## 为什么必须确定性

    客户端把身份算一次就缓存到进程退出；上游若在两分钟内收到同一个
    `installation_id` 的两份不同指纹，等于直接暴露「身份是伪造的」。
    所以同 seed 必须恒等 —— 用 `sha256(seed)` 做随机源，不用 `random`。

    ## 为什么不能所有人共用一个

    上游按身份（`f`）归因设备。所有号共用一个 `f`，一批里任意一个触发风控，
    其余号会连带被判。按 installation_id 派生后，一个号 = 一台「设备」，
    与真实用户「一台机器一个客户端」的形状一致。
    """
    rng = _seeded_random(seed)
    vendor, model, cpu_brand, cpu_vendor, cores, physical, memory = (
        _HARDWARE_PROFILES[rng.randrange(len(_HARDWARE_PROFILES))])
    bios_vendor, bios_version = _BIOS_VENDORS.get(vendor, ("AMI", "5.27"))

    # UUID：版本 4 的形态（第 13 位恒 4，第 17 位 ∈ 8/9/a/b），且避开
    # 客户端的 GENERIC_HARDWARE_UUIDS（那些会被 cleanSignal 丢掉 → 身份降级）。
    raw = bytearray(rng.getrandbits(8) for _ in range(16))
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    uuid_text = ("%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x"
                 % tuple(raw))
    if uuid_text.replace("-", "").lower() in GENERIC_HARDWARE_UUIDS:
        raw[15] ^= 0xFF
        uuid_text = ("%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x"
                     % tuple(raw))

    # MachineGuid：真机是 `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` 的小写十六进制。
    guid_raw = bytearray(rng.getrandbits(8) for _ in range(16))
    machine_guid = ("%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x"
                    % tuple(guid_raw))

    # 序列号：真机 BIOS 序列号是 8~20 位大写字母数字，不含连字符。
    alphabet = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    serial = "".join(alphabet[rng.randrange(len(alphabet))] for _ in range(10))
    if serial.isdigit():
        serial = "PF" + serial[2:]

    hostname = "%s-%s" % (_HOSTNAME_PREFIXES[rng.randrange(len(_HOSTNAME_PREFIXES))],
                          "".join(alphabet[rng.randrange(len(alphabet))]
                                  for _ in range(7)))

    # 网卡数量：真机 2~4 个接口（以太网 + Wi-Fi + 蓝牙 + 虚拟），
    # 其中有 MAC 的通常是 1~3 个。
    mac_count = 1 + rng.randrange(3)
    macs = [_mac_from_seed(rng, index) for index in range(mac_count)]

    # Windows 版本：客户端 `Windows ${os.release()}` → `Windows 10.0.26100`
    builds = ("10.0.22631", "10.0.26100", "10.0.19045", "10.0.22621")
    release = builds[rng.randrange(len(builds))]

    return {
        "machineId": machine_guid,
        "system": {
            "manufacturer": vendor,
            "model": model,
            "serial": serial,
            "uuid": uuid_text,
        },
        "cpu": {
            "manufacturer": cpu_vendor,
            "brand": cpu_brand,
            "cores": cores,
            "physicalCores": physical,
        },
        "os": {
            "platform": "win32",
            "distro": "Windows %s" % release,
            "arch": "x64",
            "hostname": hostname,
        },
        "runtime": {
            "nodeVersion": CLIENT_NODE_VERSION,
            "platform": "win32",
            "arch": "x64",
            "shell": "cmd.exe",
            "cpuCount": cores,
            "memoryBucketGiB": memory,
        },
        "network": {
            "macAddresses": sorted(macs),
            # 接口数 >= MAC 条数（客户端包含 internal 接口）
            "interfaceCount": mac_count + 1 + rng.randrange(2),
        },
    }


# ---------------------------------------------------------------------------
# Chromium OSCrypt（Windows 上是 DPAPI + AES-256-GCM）
# ---------------------------------------------------------------------------
def _dpapi_unprotect(blob: bytes) -> bytes:
    """CryptUnprotectData 的 ctypes 封装（同在用户会话即可解密）。"""
    if sys.platform != "win32":
        raise RuntimeError("只有 Windows 能用 DPAPI 解 OSCrypt 主密钥")
    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_char))]
    def blob_of(data: bytes) -> _Blob:
        buffer = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    source = blob_of(bytes(blob))
    target = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)):
        raise RuntimeError("DPAPI 解密失败（凭据可能来自另一台机器/另一个用户）")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def oscrypt_key(local_state) -> bytes:
    """从 `Local State` 的 `os_crypt.encrypted_key` 还原 32 字节 AES 主密钥。

    入参可以是已解析的 dict，也可以是文件原文（JSON 字符串 / bytes）——
    调用方经常直接甩 `read_text()` 的结果，这里统一兜住。
    """
    if isinstance(local_state, (bytes, bytearray)):
        local_state = local_state.decode("utf-8", "replace")
    if isinstance(local_state, str):
        local_state = json.loads(local_state)
    os_crypt = (local_state or {}).get("os_crypt") or {}
    encoded = str(os_crypt.get("encrypted_key") or "")
    if not encoded:
        raise RuntimeError("Local State 里没有 os_crypt.encrypted_key")
    raw = base64.b64decode(encoded)
    if raw.startswith(b"DPAPI"):
        raw = raw[5:]
    key = _dpapi_unprotect(raw)
    if len(key) != 32:
        raise RuntimeError("OSCrypt 主密钥长度异常：%d" % len(key))
    return key


def oscrypt_decrypt(payload_b64: str, key: bytes) -> bytes:
    """`v10` 前缀：3 字节版本 + 12 字节 nonce + 密文（含 16 字节 tag，AAD 为空）。"""
    raw = base64.b64decode(str(payload_b64 or ""))
    return oscrypt_decrypt_blob(raw, key)


def oscrypt_decrypt_blob(raw: bytes, key: bytes) -> bytes:
    """同上，但入参是**裸字节**（Chromium Cookie 库里就是 BLOB）。"""
    raw = bytes(raw or b"")
    if raw[:3] != b"v10":
        raise RuntimeError("不认识的 OSCrypt 前缀：%r" % raw[:3])
    nonce, ciphertext = raw[3:15], raw[15:]
    return AESGCM(bytes(key)).decrypt(nonce, ciphertext, None)


def oscrypt_encrypt(plaintext, key: bytes) -> str:
    """反向加密（刷新后要把轮换的 refresh token 写回客户端，否则客户端掉登录）。

    plaintext 给 str 或 bytes 都行——写回时拼的 "fcv3:" + JSON 本身就是 str。
    """
    if isinstance(plaintext, str):
        plaintext = plaintext.encode("utf-8")
    nonce = os.urandom(12)
    sealed = AESGCM(bytes(key)).encrypt(nonce, bytes(plaintext), None)
    return base64.b64encode(b"v10" + nonce + sealed).decode("ascii")


# ===== 机器身份落盘缓存（main v2.0.0 保留）=====
def _read_identity_override() -> str:
    """读「客户端真身」覆盖文件；没有/坏了返回空串。"""
    try:
        path = paths.identity_override_file()
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return ""
        raw = json.loads(b64u_decode(text).decode("utf-8"))
        return text if raw.get("v") == IDENTITY_VERSION and raw.get("f") else ""
    except Exception:  # noqa: BLE001
        return ""




def _read_disk_identity() -> tuple[str, float] | None:
    """读磁盘缓存的 `(identity, at)`；文件不存在/坏掉返回 None。"""
    try:
        path = paths.identity_cache_file()
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8")) or {}
        value = str(data.get("identity") or "")
        at = float(data.get("at") or 0)
        # 形态校验：上游只认 43 字符 hash 拼出来的 base64url JSON，
        # 文件被手改/写坏时宁可重算，不要把垃圾头发上去换 403。
        if not value:
            return None
        raw = json.loads(b64u_decode(value).decode("utf-8")) or {}
        if raw.get("v") != IDENTITY_VERSION or not raw.get("f"):
            return None
        return value, at or 0.0
    except Exception:  # noqa: BLE001 - 缓存坏了不影响功能
        logger.debug("读机器身份缓存失败", exc_info=True)
        return None




def _write_disk_identity(value: str) -> None:
    try:
        path = paths.identity_cache_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"identity": value, "at": time.time()},
                                   ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8")
    except Exception:  # noqa: BLE001 - 写不进去就只在内存里缓存
        logger.debug("写机器身份缓存失败", exc_info=True)




def _prewarm_identity() -> None:
    """后台重算身份（带 60 秒去重），算完写回磁盘缓存。"""
    now = time.time()
    if now - float(_IDENTITY_REFRESHING.get("at") or 0) < _IDENTITY_REFRESH_GUARD:
        return
    _IDENTITY_REFRESHING["at"] = now

    def _run() -> None:
        try:
            machine_identity(refresh=True)
        except Exception:  # noqa: BLE001 - 预热失败不影响当前请求
            logger.debug("机器身份预热失败", exc_info=True)

    threading.Thread(target=_run, name="fc-identity-prewarm", daemon=True).start()



