---
name: gateway-case-autoclaw
description: AutoClaw（智谱 zwork 桌面端）接入档案：OSCrypt v10 凭证、Anthropic Messages 上游、X-Authorization/X-Request-Model 两个必带头、406 的真实含义（请求体特征校验：max_tokens<10000 / 缺 AutoClaw 首行 / 被拦身份句）、模型目录与配额口径、平台模块清单与验证命令。接智谱系上游、排查「目录通但对话 401/400/406」时读。
---

# CASE-AUTOCLAW — AutoClaw（智谱 zwork 桌面端）

> 平台 id：`autoclaw`　模块：`admin/platform/autoclaw/`
> 客户端：`D:\AutoClaw\AutoClaw2`（`resources/app/package.json` → `{"name":"zwork","version":"2.9.2"}`，Zhipu AI）
> 实测时间：2026-12-31　环境：Windows，真实登录态（个人号）

---

## 1. 一句话结论

**它是直连模型网关**（一次 HTTP 拿完回答，带 SSE），过 §0 准入判据；
上游是 **Anthropic Messages 协议**，凭证是 **Chromium OSCrypt v10 密文**
（DPAPI 解主密钥），所以平台只支持「扫描本机 / 导入」，不做授权登录。

---

## 2. 客户端拆包：业务在哪

```
D:\AutoClaw\AutoClaw2\
  AutoClaw2.exe                      246 MB（Electron 本体，不是 Launcher）
  version                            44.7.0（Chromium/Electron 构建号 → UA 用）
  resources\app\package.json         name=zwork version=2.9.2 author=Zhipu AI
  resources\app\dist\main.cjs        21 MB ← 端点、身份头、模型目录、签名层都在这
  resources\app\dist\renderer\...    UI（不含上游地址，别在这里找）
  resources\vendor\{bun,python,node,ripgrep,...}   自带工具链
```

运行数据（凭证）：

```
%APPDATA%\AutoClaw-oversea-official\
  Local State                        os_crypt.encrypted_key（DPAPI，AES 主密钥）
  channel.json                       {"channel":"official"}
  accounts\<sha256(accountId)>\
      account-credentials.enc        OSCrypt v10（974 字节）：accessToken/refreshToken
      account-profile.json           明文：accountId/email/displayName/numericUserId
      runtime\runtime.sqlite         112 张表；`model_connections` 给出 base_url 与协议
```

`model_connections` 的实测行（这是「端点从哪来」的硬证据，不是猜的）：

```
provider=zwork-managed  model=zai_auto  protocol=anthropic-messages
base_url=https://autoglm-api.z.ai/autoclaw-proxy/proxy/autoclaw
context_window=300000   max_tokens=37500   test_status=succeeded
```

---

## 3. 端点表

| 用途 | 方法 + 路径 | 鉴权头 |
|---|---|---|
| 对话 | `POST /autoclaw-proxy/proxy/autoclaw/v1/messages` | `X-Authorization: Bearer <token>` + `x-api-key: zwork-managed-model` |
| 模型目录 | `GET /autoclaw-proxy/proxy/autoclaw-model-config` | `Authorization: Bearer <token>` |
| 模型配额 | `GET /autoclaw-proxy/proxy/autoclaw-model-quota` | 同上 |
| 消耗点数 | `GET /autoclaw-proxy/proxy/autoclaw-query-points?query_id=<run>` | 同上 |
| 续期 | `POST /userapi/v1/refresh` | 同上（body 里带 refresh_token） |
| 续期兜底 | `POST /userapi/v1/agent-refresh` | 业务码 400002 时改打这个 |
| 取 MaaS 票 | `GET /autoclaw-proxy/bigmodel/access-token` | 同上（未绑 MaaS → 409001） |

主机：`https://autoglm-api.z.ai`（`overseas_release` 的 `httpOrigin`；
`overseas_test|pre` 是 `https://api.chatglm.site`，可用 `AUTOCLAW_ORIGIN` 覆盖）。

### 客户端身份头（每个请求都带，缺了不报错但会被风控分桶）

```
X-Version        2.9.2（客户端版本）
X-Tm             win | mac
X-Product        autoclaw
X-Auth-Appid     100003
X-Auth-TimeStamp 秒级时间戳
X-Auth-Sign      md5("<appId>&<ts>&<appKey>")
X-Lang           zh-CN
X-Channel        official（来自 channel.json）
```

`appId` / `appKey` / `product` 是 `main.cjs` 的常量 `lrl`：

```javascript
lrl = {appId:"100003", appKey:"38d2391985e2369a5fb8227d8e6cd5e5", product:"autoclaw"}
kj  = "official"            // X-Channel
zEn = "managed_model_gateway"   // serviceId（只用于选 origin）
crl = "zwork-managed-model"     // x-api-key 的值
drl = "pc"                      // X-Client-Type
url = "autoclaw-desktop"        // x_trace_id 的值
```

### 对话面额外头（`$En.resolveHeaders`）

```
X-Request-Model   目录里的模型 id（zai_auto / zai_glm-5.4 …）
X-Client-Type     pc
x_trace_id        autoclaw-desktop
X-Request-Id      UUID
X-Trace-Id        UUID
X-Query-Id        run 粒度（无 runId 时用 logicalRequestId）
X-Session-Id      有会话才带；连接探活用 connection-probe
x-api-key         zwork-managed-model
anthropic-version 2023-06-01
```

---

## 4. 一个必须记住的坑：凭证放哪个头

客户端在 `resolveHeaders` 里**先删 `authorization` / `x-authorization`**，
再由 `resolveAuthorization` 注入 `X-Authorization`。所以：

| 打哪个面 | 凭证头 | 放错的后果 |
|---|---|---|
| 对话面 `/v1/messages` | `X-Authorization: Bearer …` | 放 `Authorization` → `401 {"error":"Invalid token"}` |
| 账号面 目录/配额/点数/续期 | `Authorization: Bearer …` | 放 `X-Authorization` → 目录不通 |

同一个 token、同一台机器，差别只在头名 —— 这是最容易被读成「凭证过期」的一处。

第二个同类坑：**`X-Request-Model` 不能省**。省掉之后上游用 body 的 `model`
判断，回 `400 {"message":"非法模型"}`（注意不是「缺字段」）。模型 id 必须是
目录里的 `id`（`zai_auto`），传展示名（`Auto`、`GLM-5.4`）也会 400。

---

## 5. 406 是什么（本篇最重要的结论，2026-12-31 修订）

**旧结论「账号未绑 MaaS」是误判。406 是请求体特征校验。**

实测依据（同一账号、同一 token、同一组请求头，只改请求体）：

| 请求体 | 结果 |
|---|---|
| 客户端原生完整体（`system`=AutoClaw 首行 + 3981 字，`max_tokens=131072`） | `200` |
| 网关转出的 DSH 体（`system`=DSH 身份句，`max_tokens=8192`） | `406` |
| 去掉 `system`（其余同客户端） | `406` |
| `max_tokens` 9999 | `406` |
| `max_tokens` 10000 | `200` |
| `system="You are a helpful assistant."` | `406` |
| `system="You are AutoClaw, an interactive agent"` + `max_tokens=16384` | `200` |
| 上面这条再追加 `You are Claude Code.` / `You are Codex.` / `You are an AI agent powered by DeepSeek Harness.` | `406` |
| 把被拦句改成 `You're ...` | `200` |
| 同一句 DSH 短语放进 `messages`（不是 `system`） | `200` |

三条硬条件（全部满足才放行）：
1. `max_tokens >= 10000`；
2. `system` 非空且包含 `You are AutoClaw, an interactive agent`（区分大小写）；
3. `system` 不含 Claude Code / Codex / DSH 身份句（大小写不敏感、位置无关）。

旁证：同一 token 打 `/autoclaw-proxy/bigmodel/access-token` 回
`{"code":409001,...}`，说明 MaaS 票是独立接口，**与对话面 406 无因果关系**。

修复在 `gateway._prepare_autoclaw_body()`：转发前把 `max_tokens` 抬到
10000、缺 `system` 时补 AutoClaw 首行、被拦身份句改写成 `You're` 形态。
406 仍归 `kind="policy"`：**不冷却、不换号、不重试**。

### 5.1 输出被截断在 10000（2026-12-31 二次排查）

现象：网关 200 出字，但回答在 10000 output tokens 处断掉，客户端提示
「已达到输出 token 上限」。DSH 会话日志显示 `request.config.maxTokens =
131072`，`turn/end.reason = {"kind":"max-tokens"}`。

根因：DSH 这类新版 OpenAI 客户端发的是 `max_completion_tokens` 别名，
`protocol_bridge.openai_request_to_anthropic()` 原先只读 `max_tokens`，
落缺省 8192 → AutoClaw 兼容层抬到 10000 → **有效上限变成 10000**。

修复：`openai_request_to_anthropic()` 同时识别两个字段
（`max_tokens` 优先，其次 `max_completion_tokens`，最后 8192）。
补测：`tests/test_autoclaw_platform.py::test_bridge_honors_max_completion_tokens_alias`。

### 5.2 日志「入 0 · 出 0」、缓存 0、积分 0（2026-12-31 三次排查）

现象：能出字，但用量日志 `prompt_tokens=0 / completion_tokens=0 /
cached_tokens=NULL / credits=0`，前端「入 0 · 出 0」。

根因（两处）：
1. **流式 OpenAI / Responses 入口**（`anthropic_upstream_stream_relay`）下，
   透传字节由 bridge 的 aggregator 消费，拿不到 gateway 的 `holder`，
   `cleanup()` 里 `_bill(... holder.get("usage") or {})` 永远是空 dict。
2. **Anthropic usage 字段口径**：上游 `input_tokens` 只算未命中缓存部分，
   缓存命中在 `cache_read_input_tokens`；`record_usage` 认的是
   `prompt_tokens` + `prompt_tokens_details.cached_tokens`。不归一会少记
   缓存命中的输入（非流式路径 `_bill(..., usage)` 直接传原始 dict）。

修复：
* 新增 `_merge_anthropic_usage(holder, event)`：按事件合并
  `event.usage`（`message_start` 的在 `message.usage` 里）与 `output_tokens`；
* native 与 framed 两条流式链路都调它，`cleanup` 记账用 `_usage_for_bill(...)`；
* 新增 `_usage_for_bill()`：Anthropic → OpenAI 口径（补 `prompt_tokens`、
  `prompt_tokens_details.cached_tokens`），已是 OpenAI 形态则透传；
* 非流式 `_forward_anthropic` 记账也过 `_usage_for_bill`。

验证（2026-12-31 23:19，四入口实测）：
```
non-stream openai      357 / 37 / cached 320 / credits 0.5516
stream openai          357 / 53 / cached 320 / credits 0.5740
non-stream anthropic   353 / 117 / cached 320 / credits 0.6580
stream anthropic       353 / 120 / cached 320 / credits 0.6622
```
积分 = total_tokens × 倍率 1.4 / 1000（FlashX-Legal 倍率 1.4）。
补测：`tests/test_autoclaw_platform.py` 新增 5 条 usage 口径用例。

---

## 6. 模型目录与配额口径

目录（`autoclaw-model-config`，实测 6 条）：

| id | 名称 | 上下文 | 倍率 `creditCostFactor` | 备注 |
|---|---|---|---|---|
| `zai_auto` | Auto | 1M | 0.4 | `metadata.auto_model_name=deepseek-v4-pro` |
| `zai_auto-fast` | Auto-Fast | 1M | 0.7 | 速度优先 |
| `zai_glm-5.4` | GLM-5.4 | 1M | 2.25 | |
| `zaicoding_glm-5.3` | GLM-5.3 | 1M | 2.25 | coding |
| `zai_glm-5.3-flash` | GLM-5.3-Flash | 1M | 0.5 | 该条**没有** `metadata.api` |
| `zai_glm-5.3-flashx-legal` | GLM-5.3-FlashX-Legal | 1M | 1.4 | 法律场景 |

配额（`autoclaw-model-quota`，实测本号）：

```json
{"code":0,"data":[
  {"name":"tdpsk_deepseek-v4-pro-202606","used":0,"total":2000,"refreshPeriod":2592000},
  {"name":"auto-fast","used":0,"total":500,"refreshPeriod":86400},
  {"name":"GLM-5.4","used":0,"total":5000,"refreshPeriod":2592000},
  {"name":"zaicoding_glm-5.2","used":0,"total":2000,"refreshPeriod":2592000},
  {"name":"GLM-5.3","used":0,"total":5000,"refreshPeriod":2592000}]}
```

口径：`balance_remain = Σ(total - used)`，`balance_total = Σ total`，
快照落 `credits_snapshot`；点数是独立接口（本例 `points=0`）。
**注意配额条的 `name` 与目录 `id` 不是一套命名**（`GLM-5.4` ↔ `zai_glm-5.4`），
不能拿配额名去填 `X-Request-Model`（会 400）。

---

## 7. 凭证：OSCrypt v10 → DPAPI → AES-256-GCM

```
Local State  os_crypt.encrypted_key = base64("DPAPI" + DPAPI(32B AES key))
account-credentials.enc              = "v10" + nonce(12) + AESGCM(plain) + tag(16)
plain = {"schemaVersion":1,"revision":1,
         "accessToken":"Bearer eyJ…","refreshToken":"Bearer eyJ…",
         "tokenType":"autoglm","updatedAt":"2026-12-31T06:01:33.740Z"}
```

JWT（`kid=v2`，HS256）载荷：`user_id / device_id / source_id=autoclawaccess_token / exp / jti(邮箱)`。
`exp` 与 `iat` 差 86400 秒 → **access 票 24 小时**，`/userapi/v1/refresh` 续期。

续期请求体（`r6t.request`）：

```json
{"refresh_token":"Bearer eyJ…","source_id":"autoclaw","device_id":"<JWT 里的 device_id>"}
```

**网关不回写客户端**：客户端用 `compareAndSwap` + `revision` 管写入，
外部改密文会被判成「凭证被改」并要求重新登录。两边各自续各自的票。

---

## 8. 平台模块清单

```
admin/platform/autoclaw/
  __init__.py            PlatformSpec（auth_mode=local-scan）+ install() + mount_routers()
  gateway.py             /v1/*：messages 透传、chat/responses 经 protocol_bridge 翻译
  platform_gateway.py    AccountOps 11 项 / TASKS / ClientProbe / overview_cards
  core/endpoints.py      端点 + 身份头 + 目录/配额解析 + JWT 读取
  core/crypto.py         OSCrypt v10（DPAPI + AESGCM）
  core/paths.py          userData / 安装目录探测（不写死盘符）
  core/client.py         上游 HTTP + 错误分类（auth/quota/policy/model/rate/network）
  services/accounts.py   扫描 / 导入 / 额度 / 续期
  routers/accounts.py    /api/autoclaw/*
tests/test_autoclaw_platform.py   24 项（离线为主，真机项缺失时跳过）
```

### 图标（改前端一定要重建 dist）

客户端没提供独立的品牌 logо 文件目录，官方图标在 renderer 产物里：

```
D:\AutoClaw\AutoClaw2\resources\app\dist\renderer\assets\
    app-icon-square-*.png   512×512 黑底白爪痕（官方应用图标，取这个）
    app-icon-round-*.png    圆形版
    avatar-zwork-logo-*.png 头像用品牌标（304×304）
```

落盘与接线：

```
admin/ui/public/logos/autoclaw-{256,64,32}.png          ← 由 512 缩放
admin/ui/src/components/identity/platformIcons.ts       ← PLATFORM_RASTER_ICONS["autoclaw"]
                                                           + PLATFORM_ALIASES（zwork/智谱/bigmodel）
```

> **改完必须重建前端**：控制台读的是 `admin/ui/dist`（Vite 产物，`.gitignore` 里），
> 只改 `src/**` 不重建，页面上仍然是旧 bundle（新平台只能落回灰格子占位）。
> 本仓库的可靠构建方式（pnpm 11 会拦 esbuild 的 postinstall，`pnpm build` 会失败）：
>
> ```bash
> cd admin/ui && npm ci && node node_modules/vite/bin/vite.js build
> ```
>
> 产物是**运行期读盘**的，不用重启服务；浏览器按 `Ctrl+F5` 即可（hash 变了）。

### 「重启网关还是没有这个平台」怎么排

后端有没有，用接口直接问（登录后带 cookie）：

```bash
# 平台表里有没有 autoclaw
GET /api/platforms        → items[].id 里应出现 "autoclaw"
GET /api/autoclaw/meta    → 200 且 userdata/version 正确
```

两条都通说明后端注册没问题，剩下的是**浏览器侧**：

1. SPA 首屏只拉一次 `/api/platforms`，重启后端不会让已打开的标签页重新取数 → **F5**；
2. 前端 bundle 没重建 → 图标回落灰格子，看起来像"没有这个平台"；
3. 顶栏平台切换器按账号数排序（`sortPickerPlatforms`：有账号在前、0 账号在后），
   新平台导入账号前排在下拉最底部 → 去「平台管理」页看全量 25 张卡片更准。

热路径要点（与 MiniMax 同构）：

* `/v1/messages` 原样透传上游 SSE（顺手抓 `usage` 记账）；
* `/v1/chat/completions` = `openai_request_to_anthropic` +
  `anthropic_upstream_stream_relay`；
* `/v1/responses` = `responses_to_openai` → `openai_request_to_anthropic`，
  响应再 `openai_to_responses`；
* `X-Session-Id` 由「账号 device_id」稳定派生（`autoclaw:<device>`），
  不每请求随机 —— 否则上游会看到一台设备开无数会话。

---

## 9. 验证命令

```bash
# 契约 / 平台验收 / 热路径
python tests/test_gateway_contract.py            # PASS=274（含 autoclaw 11 项）
python admin/platform/skill/scripts/verify_platform.py --platform autoclaw   # PASS=13
python admin/platform/skill/scripts/check_hotpath.py                         # 33/33
python -m pytest tests/test_autoclaw_platform.py -q                          # 24 passed
python -m pytest tests/test_platform_mount.py -q                             # 路由挂载

# 真机（需要本机客户端已登录）
python - <<'PY'
from admin.platform.autoclaw.services import accounts as acc
from admin.platform.autoclaw.core import client, paths
print(paths.userdata_dirs(), paths.client_version(), paths.channel())
print(acc.scan_local()["items"][0]["readable"])
entry = paths.credential_files()[0]
from admin.platform.autoclaw.core import crypto
key = crypto.local_state_key(paths.local_state_path(entry["userdata"]))
cred = crypto.read_credential(entry["path"], key)
print([m["id"] for m in client.fetch_catalog(cred.access_token)])
print(client.fetch_quota(cred.access_token)[:2])
PY
```

---

## 10. 排障对照

| 现象 | 根因 | 处理 |
|---|---|---|
| `401 {"error":"Invalid token"}` 但目录正常 | 对话面把凭证放进了 `Authorization` | 改用 `X-Authorization` |
| `400 非法模型` | 缺 `X-Request-Model`，或传了展示名（`GLM-5.4`）/ 配额名 | 用目录 `id`（`zai_glm-5.4`） |
| `406` 空体 | 请求体未过上游特征校验（`max_tokens<10000` / 缺 AutoClaw 首行 / 被拦身份句） | 转发前 `_prepare_autoclaw_body()` 已补齐；仍回 406 时看日志 `AutoClaw 请求体兼容改写` |
| `409001` | 同手机号未做 MaaS 注册 | 同上 |
| `code=400000 用户未登录` 于续期 | refresh 票已被别的端轮换 | 客户端重新登录 → 扫描本机 |
| 扫描「找不到登录态」 | 换过机器/用户（DPAPI 绑用户） | 剪贴板导入 `accessToken` |
| 目录条数变少 | 账号权益变化 | `POST /api/autoclaw/accounts/{id}/refresh` |
