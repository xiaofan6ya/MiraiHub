"""AutoClaw（智谱 zwork 桌面端）端点表 —— 全部来自拆包 + 真机实测。

## 客户端本体

`AutoClaw2.exe` 是 Electron 外壳，业务在 `resources/app/dist/`：

    resources/app/package.json   {"name": "zwork", "version": "2.9.2",
                                  "author": {"name": "Zhipu AI"}}
    resources/app/dist/main.cjs  21 MB 主进程（端点、身份头、模型目录、签名层）
    %APPDATA%\\AutoClaw-oversea-official\\   运行数据（账号分区 + Local State）

## 三条上游（同主机三段路径，鉴权方式各不相同）

| 用途 | 路径 | 鉴权 |
|---|---|---|
| 对话（Anthropic Messages） | `POST /autoclaw-proxy/proxy/autoclaw/v1/messages` | `X-Authorization: Bearer <accessToken>` + `x-api-key: zwork-managed-model` |
| 模型目录 | `GET /autoclaw-proxy/proxy/autoclaw-model-config` | `Authorization: Bearer <accessToken>` |
| 模型配额 | `GET /autoclaw-proxy/proxy/autoclaw-model-quota` | 同上 |
| 消耗点数 | `GET /autoclaw-proxy/proxy/autoclaw-query-points?query_id=<run>` | 同上 |
| 续期 | `POST /userapi/v1/refresh`（失败码 400002 再打 `/userapi/v1/agent-refresh`） | 同目录端点 |
| 取 MaaS 票 | `GET /autoclaw-proxy/bigmodel/access-token` | 同目录端点（未绑定 MaaS 的号回 409001） |

## 为什么对话面把凭证放 `X-Authorization` 而不是 `Authorization`

`main.cjs` 的托管网关适配层（`$En.resolveHeaders` / `resolveAuthorization`）先
`delete authorization` / `delete x-authorization`，再注入
`X-Authorization: Bearer <token>`；`Authorization` 只给目录/配额这类账号面用。
实测把同一个 token 放进 `Authorization` 打对话面，上游回
`401 {"error":"Invalid token"}` —— 不是过期，是**头放错了**。

## 客户端身份头（缺一个都不报错，但风控按它们分桶）

`vpt()` 逐请求生成：

    X-Version          客户端版本（2.9.2）
    X-Tm               win | mac
    X-Product          autoclaw
    X-Auth-Appid       100003
    X-Auth-TimeStamp   秒级时间戳
    X-Auth-Sign        md5("<appId>&<ts>&<appKey>")
    X-Lang             zh-CN
    X-Channel          official（%APPDATA%\\AutoClaw-oversea-official\\channel.json）

`appId` / `appKey` / `product` 是 `main.cjs` 里的常量 `lrl`
（`{appId:"100003", appKey:"38d2391985e2369a5fb8227d8e6cd5e5", product:"autoclaw"}`）。

## 对话面额外头（`resolveHeaders`）

    X-Request-Model    目录里的模型 id（zai_auto / zai_glm-5.4 …）；
                       **缺了上游回 400「非法模型」**，不是「用 body 的 model 顶替」
    X-Client-Type      pc
    x_trace_id         autoclaw-desktop（模块常量 `url`）
    X-Request-Id       UUID
    X-Trace-Id         UUID
    X-Query-Id         run 粒度：有 runId 用 runId，否则 logicalRequestId
    X-Session-Id       仅在有会话时带；探活用 `connection-probe`
    x-api-key          zwork-managed-model（模块常量 `crl`）
    anthropic-version  2023-06-01

## 406 是什么（2026-12-31 真机修订）

目录/配额/续期全通、模型 id 合法时对话面回 **`406` 空体**（带 `acw_tc`
cookie）。旧结论写成「账号未绑 MaaS」——**那是误判**：同一账号、同一 token，
客户端原生请求 200、网关转发 406，逐项二分后是**请求体特征校验**：

  * `max_tokens < 10000`（9999 仍 406，10000 起 200）；
  * `system` 缺失/为空 → 406；不含 AutoClaw 首行
    `You are AutoClaw, an interactive agent` → 406；
  * `system` 里出现 Claude Code / Codex / DSH 身份句（位置无关）→ 406。

客户端原生请求本身就带 AutoClaw 首行 + `max_tokens=131072`，所以一直可用；
网关转出来的 DSH 请求三项全不满足，才会稳定 406。转发前由
`gateway._prepare_autoclaw_body()` 补齐这三项。平台侧仍按 `kind="policy"`
处理：不给账号打冷却、不换号。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid

PLATFORM = "autoclaw"
PUBLIC = "autoclaw"

#: 生产主机（`overseas_release` 的 `httpOrigin` / `cloudAgentRelayOrigin`）。
#: 客户端另有 `overseas_test`/`overseas_pre` → `https://api.chatglm.site`。
DEFAULT_ORIGIN = "https://autoglm-api.z.ai"
#: 每日签到（客户端 `main.cjs` 的 `mOl` / `hOl`）
CHECKIN_CARD_PATH = "/asset-operation/api/v2/checkin/card"
CHECKIN_CLAIM_PATH = "/asset-operation/api/v2/checkin/claim"
#: 积分钱包 / 积分到期（客户端 `main.cjs` 的 `zRl` / `GRl` / `VRl` / `QRl`）
WALLET_PATH = "/agent-assetmgr/api/v2/wallets"
POINTS_EXPIRING_PATH = "/agent-assetmgr/api/v1/points/expiring"
POINTS_EXPIRING_INSTANCES_PATH = "/agent-assetmgr/api/v1/points/expiring-instances"
CREDITS_SUMMARY_PATH = "/agent-assetmgr/api/v2/wallets/credits/summary"
#: 积分流水（消费账本，`charged_amount` 是上游真实扣分）
LEDGER_PATH = "/agent-assetmgr/api/v1/ledgers_std"

#: 模型网关前缀（对话面），目录/配额在**同级**路径上
MODEL_PROXY_PATH = "/autoclaw-proxy/proxy/autoclaw"
CHAT_MESSAGES_PATH = "/v1/messages"
CHAT_COUNT_TOKENS_PATH = "/v1/messages/count_tokens"
MODEL_CONFIG_PATH = "/autoclaw-proxy/proxy/autoclaw-model-config"
MODEL_QUOTA_PATH = "/autoclaw-proxy/proxy/autoclaw-model-quota"
QUERY_POINTS_PATH = "/autoclaw-proxy/proxy/autoclaw-query-points"
PROMOTION_CONFIG_PATH = "/autoclaw-proxy/proxy/autoclaw-promotion-config"
MAAS_ACCESS_TOKEN_PATH = "/autoclaw-proxy/bigmodel/access-token"
REFRESH_PATH = "/userapi/v1/refresh"
AGENT_REFRESH_PATH = "/userapi/v1/agent-refresh"

#: 客户端身份常量（`main.cjs` 的 `lrl` / `kj` / `zEn` / `crl` / `drl` / `url`）
APP_ID = "100003"
APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"
PRODUCT = "autoclaw"
DEFAULT_CHANNEL = "official"
DEFAULT_LANG = "zh-CN"
MODEL_GATEWAY_KEY = "zwork-managed-model"
CLIENT_TYPE = "pc"
TRACE_ID_LITERAL = "autoclaw-desktop"
#: 连接探活用的固定会话 id（`EKs()` → `Fro`）
PROBE_SESSION_ID = "connection-probe"
#: 续期请求里的归因（`r6t.request` 的 `source_id`）
REFRESH_SOURCE_ID = "autoclaw"

DEFAULT_CLIENT_VERSION = "2.9.2"
#: `D:\\AutoClaw\\AutoClaw2\\version`（Electron/Chromium 构建号，只影响 UA 观感）
DEFAULT_CHROMIUM = "152.0.7444.60"
DEFAULT_ELECTRON = "44.7.0"

#: 目录接口里 `metadata.api` 的默认值（少数条目不带该字段）
DEFAULT_API = "anthropic-messages"

#: 探活/默认模型候选（客户端目录里 Auto 档永远存在，从它开始试最稳）
DEFAULT_MODELS = ("zai_auto", "zai_auto-fast", "zai_glm-5.4")


def origin() -> str:
    """上游主机：环境变量可覆盖（预发/测试环境）。"""
    return (os.environ.get("AUTOCLAW_ORIGIN", "").strip()
            or DEFAULT_ORIGIN).rstrip("/")


def url(path: str) -> str:
    return origin() + path


def chat_url() -> str:
    return url(MODEL_PROXY_PATH + CHAT_MESSAGES_PATH)


def client_version() -> str:
    override = os.environ.get("AUTOCLAW_CLIENT_VERSION", "").strip()
    if override:
        return override
    try:
        from admin.platform.autoclaw.core import paths

        value = paths.client_version()
        if value:
            return value
    except Exception:  # noqa: BLE001 - 版本只影响头，读不到就用默认
        pass
    return DEFAULT_CLIENT_VERSION


def channel() -> str:
    override = os.environ.get("AUTOCLAW_CHANNEL", "").strip()
    if override:
        return override
    try:
        from admin.platform.autoclaw.core import paths

        value = paths.channel()
        if value:
            return value
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_CHANNEL


def user_agent(version: str = "") -> str:
    """Electron 默认 UA 形态（客户端没有覆盖 UA，走 Chromium 模板）。

    上游按 UA 分「客户端 / 脚本」桶；自制串 `autoclaw/2.9.2` 是最廉价的一条
    反向特征，所以这里用 Chromium 模板把产品名嵌进去。
    """
    ver = version or client_version()
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) autoclaw/%s Chrome/%s Electron/%s Safari/537.36"
            % (ver, DEFAULT_CHROMIUM, DEFAULT_ELECTRON))


def sign(ts: str, *, app_id: str = APP_ID, app_key: str = APP_KEY) -> str:
    """`X-Auth-Sign = md5("<appId>&<ts>&<appKey>")`（与客户端逐字一致）。"""
    return hashlib.md5(("%s&%s&%s" % (app_id, ts, app_key)).encode()).hexdigest()


def identity_headers(*, version: str = "", lang: str = DEFAULT_LANG,
                     stamp: str | None = None) -> dict:
    """客户端身份头（目录 / 配额 / 续期 / 对话面都带）。"""
    ts = stamp or str(int(time.time()))
    return {
        "X-Version": version or client_version(),
        "X-Tm": "win",
        "X-Product": PRODUCT,
        "X-Auth-Appid": APP_ID,
        "X-Auth-TimeStamp": ts,
        "X-Auth-Sign": sign(ts),
        "X-Lang": lang,
        "X-Channel": channel(),
    }


def account_headers(token: str, *, accept: str = "application/json",
                    lang: str = DEFAULT_LANG) -> dict:
    """账号面（目录 / 配额 / 点数 / 续期）：凭证放 `Authorization`。"""
    headers = identity_headers(lang=lang)
    headers.update({
        "Authorization": _bearer(token),
        "Accept": accept,
        "User-Agent": user_agent(),
    })
    return headers


def model_headers(token: str, *, model: str, session_id: str = "",
                  request_id: str = "", query_id: str = "",
                  accept: str = "application/json",
                  lang: str = DEFAULT_LANG) -> dict:
    """对话面：凭证放 `X-Authorization`，模型走 `X-Request-Model`。

    `Authorization` 一并不发 —— 客户端在 `resolveHeaders` 里显式删掉了它，
    带上反而会被账号面中间件按「另一个 token」校验后判 401。
    """
    rid = request_id or str(uuid.uuid4())
    headers = identity_headers(lang=lang)
    headers.update({
        "X-Authorization": _bearer(token),
        "X-Request-Model": str(model or ""),
        "X-Client-Type": CLIENT_TYPE,
        "x_trace_id": TRACE_ID_LITERAL,
        "X-Request-Id": rid,
        "X-Trace-Id": rid,
        "X-Query-Id": query_id or rid,
        "x-api-key": MODEL_GATEWAY_KEY,
        "anthropic-version": "2023-06-01",
        "Accept": accept,
        "User-Agent": user_agent(),
    })
    if session_id:
        headers["X-Session-Id"] = session_id
    return headers


def _bearer(token: str) -> str:
    text = str(token or "").strip()
    if not text:
        return ""
    return text if text.lower().startswith("bearer ") else "Bearer " + text


def bearer_of(token: str) -> str:
    """补成 `Bearer <token>` 形态（导出/续期回写用得到，公开别名）。"""
    return _bearer(token)


def bare_token(token: str) -> str:
    """去掉 `Bearer ` 前缀（JWT 解析、导出、比对都要裸串）。"""
    text = str(token or "").strip()
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    return text


def refresh_payload(refresh_token: str, device_id: str) -> dict:
    """续期请求体（`r6t.request` 逐字一致）。"""
    return {
        "refresh_token": _bearer(refresh_token),
        "source_id": REFRESH_SOURCE_ID,
        "device_id": str(device_id or ""),
    }


def normalize_model(raw) -> dict | None:
    """目录条目 → 网关统一模型描述（`/v1/models` 与选号都用它）。

    目录里 `metadata.api` 缺省、`input` 缺省、`creditCostFactor` 可能为 0，
    这里全部归一，避免上层每一处都写 `or` 兜底。
    """
    if not isinstance(raw, dict):
        return None
    model_id = str(raw.get("id") or "").strip()
    if not model_id:
        return None
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    inputs = [str(item) for item in (raw.get("input") or [])
              if str(item) in ("text", "image")]
    try:
        cost = float(raw.get("creditCostFactor") or 0)
    except (TypeError, ValueError):
        cost = 0.0
    try:
        context = int(raw.get("contextWindow") or 0)
    except (TypeError, ValueError):
        context = 0
    try:
        max_tokens = int(raw.get("maxTokens") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    levels = [str(item) for item in (raw.get("reasoningLevel") or [])
              if isinstance(item, str)]
    return {
        "id": model_id,
        "name": str(raw.get("name") or model_id),
        "api": str(meta.get("api") or DEFAULT_API),
        "auto_model": str(meta.get("auto_model_name") or ""),
        "description": str(raw.get("tooltip") or ""),
        "context_window": context,
        "max_tokens": max_tokens,
        "input": inputs or ["text"],
        "reasoning": bool(raw.get("reasoning")),
        "reasoning_levels": levels,
        "credit_cost_factor": cost,
        "credit_level": str(raw.get("creditConsumptionLevel") or ""),
        "icon_url": str(raw.get("iconURL") or ""),
    }


def catalog_from_payload(payload) -> list[dict]:
    """`GET /autoclaw-proxy/proxy/autoclaw-model-config` → 模型列表。"""
    models = []
    if isinstance(payload, dict):
        raw = payload.get("models")
    else:
        raw = None
    for item in raw or []:
        normalized = normalize_model(item)
        if normalized is not None:
            models.append(normalized)
    return models


def quota_from_payload(payload) -> list[dict]:
    """`GET /autoclaw-proxy/proxy/autoclaw-model-quota` → 配额条目。

    上游信封是 `{"code":0,"data":[{name,used,total,refreshPeriod,nextRefreshAt}]}`；
    `code != 0` 由 client 层抛错，这里只做条目归一。
    """
    rows = []
    if not isinstance(payload, dict):
        return rows
    data = payload.get("data")
    for item in data or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        try:
            used = float(item.get("used") or 0)
            total = float(item.get("total") or 0)
        except (TypeError, ValueError):
            continue
        rows.append({
            "name": name,
            "used": used,
            "total": total,
            "remain": max(0.0, total - used),
            "refresh_period": int(item.get("refreshPeriod") or 0),
            "next_refresh_at": int(item.get("nextRefreshAt") or 0),
        })
    return rows


def jwt_claims(token: str) -> dict:
    """解出 JWT 载荷（不验签，只读 exp / user_id / device_id）。"""
    bare = bare_token(token)
    parts = bare.split(".")
    if len(parts) != 3:
        return {}
    import base64

    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except Exception:  # noqa: BLE001 - 非 JWT（例如 sk- 形态的 key）就当没有声明
        return {}


def expires_at_ms(token: str) -> int:
    """token 的过期时刻（毫秒）；读不到返回 0（交给上游判）。"""
    try:
        exp = int(jwt_claims(token).get("exp") or 0)
    except (TypeError, ValueError):
        return 0
    return exp * 1000 if exp else 0


def credential_expiry_text(expires_ms: int) -> str:
    """过期时刻 → 本地时间文本（面板显示用；0 表示未知）。"""
    if not expires_ms:
        return "未知"
    import datetime as _dt

    moment = _dt.datetime.fromtimestamp(int(expires_ms) / 1000)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


#: 单区平台：`REGIONS` / `REALM_IDS` 只保留 scaffold 兼容的形状
REGIONS = {"": {"label": "AutoClaw"}}
REALM_IDS = {"": PLATFORM}


def base_of(_realm: str = "") -> str:
    """模型网关基址（不含 `/v1/messages`）。"""
    return url(MODEL_PROXY_PATH)


#: 兼容 scaffold 生成的调用签名
def auth_headers(token: str, **_kwargs) -> dict:
    return account_headers(token)


def llm_headers(token: str, *, anthropic: bool = True, **_kwargs) -> dict:
    return model_headers(token, model="", accept=(
        "text/event-stream" if anthropic else "application/json"))


def llm_url(path: str) -> str:
    return url(MODEL_PROXY_PATH + path)


def account_url(path: str) -> str:
    return url(path)
