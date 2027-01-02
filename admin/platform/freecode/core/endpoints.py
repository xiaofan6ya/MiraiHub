"""FreeCode 主机、协议常量与模型目录。

## 为什么常量集中在这里

FreeCode 的协议是从客户端 `resources/app/local/runtime.mjs` 里读出来的（2026-12-25），
不是公开文档。集中一处，日后上游改版本只需要改这里；散落在 client / gateway 里
会出现「登录走新路径、推理走旧路径」这种半迁移状态。

实测结论（真机真号，2026-12-25）：

    POST https://auth.freecode.sh/api/auth/oauth2/token      refresh_token 换 access
    POST https://api.freecode.sh/api/workspace/inference/v1/messages   Anthropic 风格

鉴权不是 Bearer：`Authorization: DPoP <access>` + 头 `dpop: <proof>`，
proof 是 ES256 签名、`htu` 只到 pathname、带 access 时还要 `ath`。
"""
from __future__ import annotations

import json
import os
import re
import time

#: 落库平台名（`accounts.platform`）
PLATFORM = "freecode"

DEFAULT_AUTH_ORIGIN = "https://auth.freecode.sh"
DEFAULT_API_ORIGIN = "https://api.freecode.sh"

#: 设备流 / 刷新都认这个 client_id（客户端的硬编码值）
CLIENT_ID = "freecode-cli"

#: 客户端版本：Cloudflare 与上游都会看，写错会被 403 error 1010 拦掉。
#:
#: ## 为什么从客户端现场读，而不是写死
#:
#: 上游按版本做灰度，`x-freecode-version` 与 UA 一起构成主要判别信号。
#: 写死一个版本会在客户端自动更新后立刻变成「陈旧客户端」—— 这正是
#: 2026-12 那批 403 的一个成因（仓库里写死 rc.2035，本机已是 rc.2037）。
#:
#: 读取顺序（拿到即用，全部失败才退回 _FALLBACK_VERSION）：
#:   1. 环境变量 FREECODE_CLIENT_VERSION（部署侧强制对齐，最高优先）
#:   2. 客户端 `resources/app/package.json` 的 version
#:   3. 客户端 `resources/app-update.yml` / `version` 文件
#:   4. 进程里跑着的 freecode 可执行文件所在目录回查
FREECODE_CLIENT_VERSION_ENV = "FREECODE_CLIENT_VERSION"

#: 读不到客户端时的兜底版本。跟着已知最新稳定版更新。
#:
#: 2026-12-29：客户端升到 **rc.2045**（electron 44.9.3 / engine 2.5.1 不变）。
#: 云端在 Linux 上读不到本机 `resources/app/package.json`，只能靠这个兜底值
#: 声明「我是哪个版本的客户端」。上游按版本做灰度，写太旧会变成「陈旧客户端」。
#: 所以本机客户端一升级，这里必须跟着升。
_FALLBACK_VERSION = "0.1.0-rc.2045"

_VERSION_CACHE: dict[str, object] = {"value": "", "at": 0.0, "source": ""}
_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-rc\.\d+)?$")


def _version_from_package_json(root) -> str:
    """`resources/app/package.json` — 客户端自身声明的版本，最可信。"""
    try:
        data = json.loads((root / "resources" / "app" / "package.json")
                          .read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    value = str((data or {}).get("version") or "").strip()
    return value if _SEMVER.match(value) else ""


def _version_from_flat_file(root) -> str:
    """`version` 纯文本文件 / `app-update.yml` 里的版本行。"""
    try:
        text = (root / "version").read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        text = ""
    if _SEMVER.match(text):
        return text
    try:
        text = (root / "resources" / "app-update.yml").read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""
    for line in text.splitlines():
        if "version" in line.lower() and ":" in line:
            candidate = line.split(":", 1)[1].strip().strip("'\"")
            if _SEMVER.match(candidate):
                return candidate
    return ""


def client_install_root():
    """定位客户端安装目录（只在本机存在时返回 Path）。"""
    from pathlib import Path

    candidates = []
    env = os.environ.get("FREECODE_INSTALL_DIR")
    if env:
        candidates.append(Path(env))
    try:
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Programs" / "freecode")
    except Exception:  # noqa: BLE001
        pass
    candidates.extend([Path("C:/Program Files/freecode"),
                       Path("C:/Program Files (x86)/freecode")])
    for item in candidates:
        try:
            if (item / "resources").is_dir():
                return item
        except OSError:
            continue
    return None


def detect_client_version(*, refresh: bool = False, ttl: float = 300.0) -> str:
    """客户端版本（带进程内缓存）。返回形如 `0.1.0-rc.2039`。

    只用于 `x-freecode-version` 头。**User-Agent 不用它** —— 见 `client_ua()`。
    """
    now = time.time()
    cached = str(_VERSION_CACHE.get("value") or "")
    if cached and not refresh and now - float(_VERSION_CACHE.get("at") or 0) < ttl:
        return cached

    version, source = "", "fallback"
    forced = str(os.environ.get(FREECODE_CLIENT_VERSION_ENV) or "").strip()
    if forced:
        version, source = forced, "env"
    if not version:
        root = client_install_root()
        if root is not None:
            version = _version_from_package_json(root) or _version_from_flat_file(root)
            if version:
                source = "client"
    if not version:
        version = _FALLBACK_VERSION
    _VERSION_CACHE.update({"value": version, "at": now, "source": source})
    return version


# ---------------------------------------------------------------------------
# 引擎版本与 User-Agent
# ---------------------------------------------------------------------------
#: ## 推理门禁认的是**引擎**的 User-Agent，不是 FreeCode 客户端的
#:
#: 2026-12-27 实测（真号）：
#:
#:     user-agent: FreeCode/0.1.0-rc.2039   → 403 desktop_client_required
#:     user-agent: opencode/latest/2.5.1/cli → 200
#:
#: 其余全部头（x-freecode-version / platform / installation /
#: machine-identity / surface / ember / resume）与 body 里的 model
#: **都不是原因** —— 同一个 token 只换 UA 就能过。
#:
#: ## 这个值是哪来的
#:
#: 桌面端推理不是客户端自己发的，而是它拉起 `resources/engine/opencode.exe`
#: （Bun 打包的可执行文件），由引擎进程发 HTTP。引擎二进制里能看到它的
#: 启动参数（偏移 ~273961536）：
#:
#:     --smol --user-agent=opencode/latest/2.5.1/cli --use-system-ca --no-warnings
#:
#: 所以 `opencode/latest/<engineVersion>/cli` 是**引擎内置常量**，
#: `2.5.1` 对应 `resources/engine/version.json` 的 `engineVersion`。
#: 后缀 `cli` 是 Bun 引擎自报的运行时类型，与「终端客户端被暂停」无关 ——
#: 引擎不论被谁启动都这么报。
#:
#: ## 为什么必须从安装目录现场读
#:
#: 上游按引擎版本做白名单。客户端自动升级引擎后旧值立刻失效，
#: 所以这里读 `resources/engine/version.json`，读不到才用兜底常量。
FREECODE_ENGINE_VERSION_ENV = "FREECODE_ENGINE_VERSION"

#: 读不到客户端时的兜底引擎版本（2026-12-27 本机实测通过的值）。
_FALLBACK_ENGINE_VERSION = "2.5.1"

_ENGINE_CACHE: dict[str, object] = {"value": "", "at": 0.0, "source": ""}


def _engine_version_from_manifest(root) -> str:
    """`resources/engine/version.json` → `{"engineVersion": "2.5.1"}`。"""
    try:
        data = json.loads((root / "resources" / "engine" / "version.json")
                          .read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    value = str((data or {}).get("engineVersion") or "").strip()
    return value if re.match(r"^\d+\.\d+\.\d+$", value) else ""


def _engine_version_from_binary(root) -> str:
    """从 `opencode.exe` 里捞 `--user-agent=opencode/latest/<ver>/cli`。

    二进制 273 MB，只在**清单文件缺失**时才走到这里，且只读尾部
    （启动参数常量在 Bun 头部附近，实测偏移 ~273961536，距文件尾约 16 KB）。
    """
    path = root / "resources" / "engine" / "opencode.exe"
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 256 * 1024))
            tail = handle.read()
    except Exception:  # noqa: BLE001
        return ""
    match = re.search(rb"opencode/latest/(\d+\.\d+\.\d+)/", tail)
    return match.group(1).decode("ascii") if match else ""


def detect_engine_version(*, refresh: bool = False, ttl: float = 300.0) -> str:
    """引擎版本（带进程内缓存）。读不到用 `_FALLBACK_ENGINE_VERSION`。"""
    now = time.time()
    cached = str(_ENGINE_CACHE.get("value") or "")
    if cached and not refresh and now - float(_ENGINE_CACHE.get("at") or 0) < ttl:
        return cached

    version, source = "", "fallback"
    forced = str(os.environ.get(FREECODE_ENGINE_VERSION_ENV) or "").strip()
    if forced:
        version, source = forced, "env"
    if not version:
        root = client_install_root()
        if root is not None:
            version = (_engine_version_from_manifest(root)
                       or _engine_version_from_binary(root))
            if version:
                source = "client"
    if not version:
        version = _FALLBACK_ENGINE_VERSION
    _ENGINE_CACHE.update({"value": version, "at": now, "source": source})
    return version


def client_ua() -> str:
    """**推理路径**的 `user-agent` —— 必须与引擎一致。

    形如 `opencode/latest/2.5.1/cli`。上游以此判定「这是引擎发出的流量」，
    发 `FreeCode/<版本>` 会被 403 `desktop_client_required` 拦掉。
    """
    return "opencode/latest/%s/cli" % detect_engine_version()


def client_app_ua() -> str:
    """**非推理路径**的 `user-agent` —— 客户端自身的 UA。

    形如 `FreeCode/0.1.0-rc.2039`。

    ## 为什么需要这个（2026-12-28 复核客户端 44.9.3）

    客户端的 UA 是**分路径**的：

      * 推理路径（relay → 上游）用引擎 UA `opencode/latest/<ver>/cli`
        —— relay 透传下游引擎的 UA。
      * 其余所有路径（token 刷新、get-session、device code、funded-models、
        account-slots、profile、telemetry …）**不经 relay**，用的是
        `freeCodeClientHeaders()` 的默认值 `FreeCode/<clientVersion>`。

    旧实现所有路径都用引擎 UA —— 对推理正确，但 auth / 账号类请求
    与真实客户端形态不符（真实客户端在这些路径上根本不会出现
    `opencode/...` 这个 UA）。
    """
    return "FreeCode/%s" % detect_client_version()


def _version() -> str:
    """内部别名（保持旧调用点可用）。"""
    return detect_client_version()


def client_version() -> str:
    """客户端版本（用于 `x-freecode-version` 头）。"""
    return detect_client_version()


# ---------------------------------------------------------------------------
# 用户注意力信号（`x-freecode-attention`）
# ---------------------------------------------------------------------------
#: 客户端 rc.2045 新增的请求头，值只有这三个（runtime.mjs @1237928）：
#:
#: ```js
#: try{
#:   let ke = u?.();          // readDesktopAttention()
#:   (ke==="watching"||ke==="visible"||ke==="away") && (D["x-freecode-attention"]=ke)
#: }catch{}
#: ```
#:
#: 来源是**桌面主进程注入**的窗口/用户注意力状态（`readDesktopAttention`）。
#: 桌面实现（`desktop/attention.cjs`，277 字节）：
#:
#: ```js
#: function desktopAttention(win, powerMonitor){
#:   if(!win || win.isDestroyed()) return;            // → 不发
#:   if(!win.isVisible() || win.isMinimized()) return "away";
#:   const state = powerMonitor.getSystemIdleState(180); // 180 秒阈值
#:   if(state === "idle" || state === "locked") return "away";
#:   if(state === "active") return win.isFocused() ? "watching" : "visible";
#: }
#: ```
#:
#: 注入条件（`desktop/main.cjs`）：
#: `me = app.isPackaged && !process.env.FREECODE_HOME && package.updateBuild`
#: —— **正式安装包恒为真**，所以客户端在模型请求上**总是带这个头**，
#: 值在 watching / visible / away 里。
#:
#: 云端没有窗口/系统空闲状态，按客户端语义**对齐**：
#: 默认取 `watching`（窗口可见+焦点+用户活跃 —— 脚本请求时的等价形态），
#: 可用 `FREECODE_ATTENTION` 覆盖成 `visible` / `away`。
ATTENTION_STATES = ("watching", "visible", "away")

#: 默认注意力状态。云端没有焦点/空闲信号，固定取客户端「活跃」形态。
DEFAULT_ATTENTION = "watching"

#: 配置注意力状态的环境变量名。
FREECODE_ATTENTION_ENV = "FREECODE_ATTENTION"


def attention_state() -> str:
    """当前要声明的注意力状态（**恒为三个客户端取值之一**）。

    客户端在正式安装包里**总是**发这个头（见上）。所以这里也**恒发**，
    默认 `watching`；`FREECODE_ATTENTION=visible|away` 可覆盖。
    非法值丢弃并回退默认值 —— 客户端只认这三个。
    """
    value = str(os.environ.get(FREECODE_ATTENTION_ENV) or "").strip().lower()
    return value if value in ATTENTION_STATES else DEFAULT_ATTENTION


#: 兼容旧引用：模块级常量改为取一次（调用方请用 client_version() / client_ua() 拿最新值）
CLIENT_VERSION = _version()
CLIENT_UA = client_ua()
#: 客户端自报的设备标签（抓包实测值：不是 "Free Code on Windows"）
DEVICE_LABEL = "Freecode desktop"

SCOPE = "openid profile email offline_access freecode:inference"

TOKEN_PATH = "/api/auth/oauth2/token"
DEVICE_CODE_PATH = "/api/auth/device/code"
#: 网页端 `/activate` 用的两条：查设备码状态 / 确认设备（**只认浏览器会话 Cookie**，
#: DPoP 访问令牌会 403 unauthorized —— 2026-12-28 实测）。
DEVICE_STATUS_PATH = "/api/auth/device"
DEVICE_APPROVE_PATH = "/api/auth/device/approve"
DEVICE_DENY_PATH = "/api/auth/device/deny"
SESSION_PATH = "/api/auth/get-session"
TIME_PATH = "/api/auth/freecode/time"
REVOKE_PATH = "/api/auth/oauth2/revoke"

#: 推理入口：Anthropic Messages 协议（就是 opencode 的 /v1/messages）
MESSAGES_PATH = "/api/workspace/inference/v1/messages"

#: 设备证明（客户端 rc.2045 新增，runtime.mjs @1218603）。
#:
#: 四个动作：poll / challenge / verify / result。
DEVICE_ATTESTATION_PATH = "/v1/alpha/device-attestation"

#: 遥测上报（客户端一直在发；设备证明的结果也走这里）。
TELEMETRY_PATH = "/v1/alpha/telemetry"
#: 会话槽位 / 额度口径（展示与探测用）
SLOTS_PATH = "/api/workspace/account-slots/status"
#: 每日额度（usedRatio + resetsAt）
USAGE_PATH = "/api/workspace/usage"
FUNDED_MODELS_PATH = "/api/workspace/funded-models"
#: 账号 bootstrap：套餐（tier）、邮箱、套餐到期时间。`/account/rewards` 的码取不到，
#: 但套餐信息走 DPoP 可以拿。
BOOTSTRAP_PATH = "/api/workspace/bootstrap"
PROFILE_PATH = "/api/workspace/profile"

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
REFRESH_GRANT = "refresh_token"

#: 服务端时钟头：DPoP 的 iat 只容忍 2 秒偏差，客户端靠它校准
SERVER_TIME_HEADER = "x-freecode-server-time"
DPOP_CLOCK_TOLERANCE_MS = 2000
SERVER_TIME_TIMEOUT_MS = 3000

#: 上游 id -> 对外可读名。
#:
#: 上游只认 `free` / `muse-ember` 这种内部代号（客户端 opencode.json 里写死），
#: 但控制台与 `/v1/models` 必须给出**能认出是什么模型**的名字。
#: 与 `admin/platform/models_router.MODEL_NAME_MAP["freecode"]` 是**同一份
#: 映射抄了两遍**（`tests/test_freecode_model_naming.py` 守着一致性）。
READABLE_BY_ID = {
    "free": "deepseek-v4.1-flash-1214",
    "muse-ember": "muse-ember-1.1",
}
READABLE_TO_ID = {readable: raw for raw, readable in READABLE_BY_ID.items()}
#: 兼容别名（旧调用点 / 网关还原用）
READABLE_MODEL_ID = READABLE_BY_ID


def readable_model_id(model_id: str) -> str:
    """上游 id -> 可读名（查不到原样返回；容忍带 `:x` 后缀与平台后缀）。"""
    raw = str(model_id or "").strip()
    if raw.endswith("-" + PLATFORM):
        raw = raw[: -(len(PLATFORM) + 1)].rstrip()
    base = raw.split(":")[0].strip()
    return READABLE_BY_ID.get(base, base)


def upstream_model_id(readable: str) -> str:
    """可读模型名 -> 上游 id（查不到原样返回）。"""
    raw = str(readable or "").split(":")[0].strip()
    if raw.endswith("-" + PLATFORM):
        raw = raw[: -(len(PLATFORM) + 1)].rstrip()
    name = raw.lower()
    for upstream, label in READABLE_BY_ID.items():
        if label.lower() == name:
            return upstream
    return raw


#: 上下文窗口 / 输出上限默认值（实测 1M 上下文）。
#:
#: 客户端 runtime.mjs 里是 `FUNDED_MODEL_LIMITS = {context: 2e5, output: 32768}`
#: （桌面端保守声明）。2026-12-26 逐级压力探测：free 输入 1,048,569 成功，
#: 1,048,576 被 413 拒。所以按 1M 报，`max_output` 保持 32,768。
#: 要回退保守值设 `FREECODE_CONTEXT_WINDOW` / `FREECODE_MAX_OUTPUT`。
DEFAULT_CONTEXT_WINDOW = 1_048_576
DEFAULT_MAX_OUTPUT = 32_768


#: 对外模型目录。上游的模型 id 就是 `free`（客户端 opencode.json 里写死）
MODELS = (
    {
        "id": "free",
        "name": "DeepSeek 4.1 Flash 12-14",
        "context": DEFAULT_CONTEXT_WINDOW,
        "max_output": DEFAULT_MAX_OUTPUT,
        "capabilities": ["text", "image", "tools"],
    },
    {
        "id": "muse-ember",
        "name": "Muse Ember 1.1",
        # 官方规格：1M 上下文 / 512K 输出
        "context": 1_000_000,
        "max_output": 512_000,
        "capabilities": ["text", "image", "tools"],
    },
)

#: 上游客户端认得、但**本线路拿不到**的模型。
#:
#: 客户端 `KNOWN_FUNDED_MODELS` 列了 5 个，实测这条直连线路只能拿到 `free`：
#:
#:   muse-ember     funded-models 不带它（`availabilityNotice:
#:                  ember_region_unavailable`），直接请求 404
#:                  `unsupported_model_route`
#:   gemini-neon    同样受地区限制
#:   gpt-astra / ergo  免费档一律 403
#:
#: 这些不放进 `MODELS`：目录里列一个必失败的模型，只会让下游反复踩坑。
#: 只保留在别名表里，万一上游某天放开，加回 `MODELS` 即可。
UNAVAILABLE_MODELS = {
    "muse-ember": "Muse Ember 1.1",
    "gemini-neon": "Gemini Helium",
    "gpt-astra": "GPT-6.3 Astra",
    "ergo": "Ergo",
}

#: 上游实测可接受的最大上下文（探测记录，供排查时对照）。
MEASURED_CONTEXT = {
    "free": 1_048_576,
    "gemini-neon": 1_048_576,
}


def context_window() -> int:
    """对外宣告的上下文窗口（可用 `FREECODE_CONTEXT_WINDOW` 覆盖）。"""
    return _env_int("FREECODE_CONTEXT_WINDOW", DEFAULT_CONTEXT_WINDOW)


def max_output() -> int:
    """对外宣告的最大输出（可用 `FREECODE_MAX_OUTPUT` 覆盖）。"""
    return _env_int("FREECODE_MAX_OUTPUT", DEFAULT_MAX_OUTPUT)


def _env_int(name: str, fallback: int) -> int:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


#: 客户端认得的全部上游模型 id → 展示名（别名归一用，不对外暴露）。
_UPSTREAM_CATALOG = {
    "free": "DeepSeek 4.1 Flash 12-14",
    "muse-ember": "Muse Ember 1.1",
    "gpt-astra": "GPT-6.3 Astra",
    "ergo": "Ergo",
    "gemini-neon": "Gemini Helium",
}

#: 客户端自己用的别名 → 上游 id
#:
#: 键一律小写（`canonical_model` 用 `.lower()` 查）。三种写法都要通：
#:   1. 客户端里的裸 id（`free` / `freecode/free`）；
#:   2. 控制台/`/v1/models` 的可读名（`deepseek-v4.1-flash-1214`）；
#:   3. 人肉会打的形式（`DeepSeek 4.1 Flash 12-14`、`freecode-deepseek…`）。
#: 少一种就表现为「按面板上复制的名字调用 → 上游 400」。
MODEL_ALIASES = {
    "freecode/free": "free",
    "freecode-free": "free",
    "deepseek-4.1-flash": "free",
    "freecode/muse-ember": "muse-ember",
    "freecode/muse": "muse-ember",
    "muse": "muse-ember",
    "ember": "muse-ember",
    "gemini-neon": "gemini-neon",
    "gemini": "gemini-neon",
    "neon": "gemini-neon",
    "gpt-astra": "gpt-astra",
    "astra": "gpt-astra",
    "ergo": "ergo",
    "deepseek-v4.1-flash": "free",
    "deepseek-v4.1-flash-1214": "free",
    "deepseek v4.1 flash 12-14": "free",
    "deepseek 4.1 flash 12-14": "free",
    "deepseek-4.1-flash-12-14": "free",
    "freecode/deepseek-v4.1-flash-1214": "free",
    "freecode-deepseek-v4.1-flash-1214": "free",
    "muse-ember-1.1": "muse-ember",
    "muse ember 1.1": "muse-ember",
    "freecode-muse-ember": "muse-ember",
}


def auth_origin() -> str:
    """账号主机（可用 FREECODE_AUTH_URL 覆盖，客户端也认这个变量）。"""
    return (os.environ.get("FREECODE_AUTH_URL") or DEFAULT_AUTH_ORIGIN).rstrip("/")


def api_origin() -> str:
    """推理主机（可用 FREECODE_API_URL 覆盖）。"""
    return (os.environ.get("FREECODE_API_URL") or DEFAULT_API_ORIGIN).rstrip("/")


def canonical_model(name: str) -> str:
    """把客户端传来的模型名归一成**上游裸 id**；未知名字原样返回。

    ## 三层归一（顺序不能乱）

      1. `MODEL_ALIASES`：客户端/老配置的别名（`deepseek-4.1-flash`、`muse`…）
      2. `READABLE_MODEL_ID` 反查：对外可读名 `deepseek-v4.1-flash-1214`
         → 上游 `free`。外部 Key 从 `/v1/models` 拿到的就是这个可读名，
         回来调用时必须能还原，否则上游收到 `deepseek-v4.1-flash-1214` 会 400。
      3. 原样透传：上游对未知模型会回 400 并给出可用清单，
         比我们在本地编一个「模型不存在」更接近事实。

    接受的写法（都不分大小写）：
        free / muse-ember                     上游裸 id
        deepseek-v4.1-flash-1214              可读名（控制台与 /v1/models 用这套）
        deepseek-v4.1-flash-1214-freecode     控制台「完整调用名」（带平台后缀）
        freecode/free、DeepSeek 4.1 Flash 12-14 …

    为什么原样返回未知名字：上游对未知模型会回 400 并给出可用清单，
    比我们在本地编一个「模型不存在」更接近事实。
    """
    text = str(name or "").strip()
    if not text:
        return "free"
    lowered = text.lower()
    # 带上平台后缀的完整调用名（面板上复制出来的那串）：先剥后缀再查别名。
    # dispatch 通常已经剥过一次，这里是**兜底** —— 网关被直接调用、
    # 或某个旁路漏剥时不会把 `…-freecode` 原样发给上游。
    if lowered.endswith("-" + PLATFORM):
        stripped = text[: -(len(PLATFORM) + 1)].rstrip()
        if stripped:
            return canonical_model(stripped)
    mapped = upstream_model_id(text)
    if mapped != text:
        return mapped
    return MODEL_ALIASES.get(lowered, text)


def model_ids() -> list[str]:
    """上游 id 清单（发给上游用，不是面板上那套可读名）。"""
    return [item["id"] for item in MODELS]


def readable_ids() -> list[str]:
    """对外可读 id 清单（`/v1/models` 与控制台用这套）。"""
    return [readable_model_id(item["id"]) for item in MODELS]
