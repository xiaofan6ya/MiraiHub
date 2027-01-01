#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上游「客户端身份 + 调用追踪」头：让上游用量明细能正确归因。

为什么需要这个模块
------------------
上游 `/billing/meter/get-user-request-usage` 的每一行有两个列是由**请求头**
决定的（2026-10 用真实凭证逐项探针确认，见 tests/test_upstream_identity.py）：

    client         <- X-IDE-Name      （缺 → 用量明细「使用端」整列为空）
    agentPurpose   <- X-Agent-Purpose （缺 → 用途列为空）
    requestId      <- X-Conversation-Request-ID
                      缺 → 上游自造 `crb-<32hex>`，既不可关联也不可去重
    （去重键）      <- X-Conversation-Request-ID
                      同一值第二次请求不再单独记账 → 复用即静默少记账

探针矩阵（本地真实账号，同一张用量表）：

    A 仅鉴权头                        client=''          requestId=crb-...
    C 仅身份头                        client='WorkBuddy' requestId=crb-...
    D 仅 purpose                      client=''          requestId=crb-...
    E 身份头 + X-Request-ID           client='WorkBuddy' requestId=crb-...
    I 身份头 + X-Conversation-Request-ID
                                      client='WorkBuddy' requestId=该值
    H 五个 id 头各不相同              requestId=Conversation-Request-ID 的值
    M/N 共用同一个 Conversation-Request-ID
                                      只落一行（N 的输入消失）

所以「带一个 X-Request-ID」是**不够**的：上游看的是
`X-Conversation-Request-ID`。而它同时是去重键，必须**每次上游调用唯一**，
否则多轮工具链 / 换号重试 / 换模型重发会被折叠成一条，积分少记。

分工
----
    identity_headers(purpose)   谁在调用（X-IDE-* / X-Product / X-Agent-*）
    trace_headers(conversation, turn)
                                这一次调用（四个 id 头，每次调用现场生成）

身份头取自「客户端参数档案」（admin/client_profile.py），与 UA / 桌面指纹同源，
后台改版本号即时生效；trace 头一律现场随机（UUIDv7，与官方 messageId 同形状：
32 位十六进制、无连字符、按时间单调）。
"""
from __future__ import annotations

import base64
import json
import os
import time
import uuid

from admin import client_profile as cprofile

#: 官方内嵌 CLI 在建连时的默认值（cli/dist 源码：`$.meta["codebuddy.ai/mode"] ?? "craft"`）。
DEFAULT_INTENT = "craft"
#: `X-Agent-Runtime` 官方取值之一（本地客户端）。
DEFAULT_RUNTIME = "local-agent"

DEFAULT_PURPOSE = "conversation"

#: 各端点应报的上游用途。与官方客户端自己的取值一致，便于用量表按用途聚合。
#: 左列是**内部端点名**（路由层沿用的老写法，如 `image-generation`），右侧是
#: 上游用量表里真正出现的用途串；两种写法都接受，免得调用方记两套。
PURPOSES = {
    "chat": "conversation",
    "responses": "conversation",
    "messages": "conversation",
    "anthropic": "conversation",
    "agent": "conversation",
    "images": "image_generation",
    "image-generation": "image_generation",
    "image_generation": "image_generation",
    "videos": "video_generation",
    "video-generation": "video_generation",
    "video_generation": "video_generation",
    "audio": "audio_generation",
    "audio-generation": "audio_generation",
}


def enabled() -> bool:
    """身份头开关。默认开启：缺它就等于在用量明细里隐身。"""
    return os.getenv("ADMIN_UPSTREAM_IDENTITY_HEADERS", "1") != "0"


def chat_header_profile() -> str:
    """聊天请求头画像：`legacy`（默认）或 `official`。

    * ``legacy``：完全还原 2026-12-31 10:30 启动进程（`d1e6b45~1`）的聊天头画像
      —— 该画像当天连续跑通 405 笔多轮工具调用对话。`d1e6b45` 13:45 上线新画像后，
      所有 WorkBuddy 会话都活不过第二笔对话（第一笔 200，随后 `Session has been revoked`）。
    * ``official``：保留 `d1e6b45` 引入的 5.13.2 CLI 头画像（`X-Auth-Method` /
      `X-Userinfo` / `X-Stainless-*` / `X-Private-Data: false` / `baggage` 等）。

    环境变量 `ADMIN_WB_CHAT_HEADER_PROFILE` 每次现读，改完重启即生效。
    """
    val = (os.getenv("ADMIN_WB_CHAT_HEADER_PROFILE", "legacy") or "legacy").strip().lower()
    if val in ("official", "5.13.2", "new", "v2"):
        return "official"
    return "legacy"


def purpose_for(kind: str) -> str:
    """把内部端点名映射成上游用途串；未知端点按会话处理。"""
    mapped = PURPOSES.get((kind or "").strip().lower())
    if mapped:
        return mapped
    configured = os.getenv("ADMIN_UPSTREAM_AGENT_PURPOSE", "").strip()
    return configured or DEFAULT_PURPOSE


def identity_headers(purpose: str = DEFAULT_PURPOSE) -> dict:
    """客户端归属头；上游用它填用量明细的「使用端 / 用途」两列。

    只发官方**内嵌 CLI** 在模型请求里真正会发的归属头。刻意不合并
    `client_profile` 里的浏览器风味头（X-Requested-With / X-CodeBuddy-Request
    等）：那是 web 一侧的流量，混进 CLI 请求反而制造出官方不存在的组合。

    值全部来自客户端参数档案（探测到的真实安装包 / 后台保存值 / 兜底），
    与 UA、桌面指纹同源，因此三者不会互相矛盾。

    ## 2026-11-06 复核：官方 5.9.3 构建头的真实取值

    从 `D:\\WorkBuddy\\resources\\app.asar` 里反出来的原样代码：

        t["X-Product"]      = e.deploymentType?.trim() || "SaaS"
        t["X-IDE-Type"]     = "WorkBuddy"
        t["X-IDE-Name"]     = "WorkBuddy"
        t["X-IDE-Version"]  = n
        t["X-Private-Data"] = "true"          ← 之前漏了，已补
        t["User-Agent"]     = `WorkBuddy/${n} WorkBuddy/${n} CLI/${r}`

    注意 `X-Product` 有两个来源，不要混：
      · **模型/对话请求**用 `SaaS`（部署形态，来自配置 deploymentType）；
      · 活动 banner 那条独立请求写死 `WorkBuddy`（产品名）。
    我们走的是前者，所以 `SaaS` 是对的。

    ## 2026-11-27 复核：官方 5.11.3 的头组装（变化点）

    从 `D:\\WorkBuddy\\resources\\app.asar` 的 `main/server.js` 反出来：

        buildVlmGatewayHeaders():            // 身份头，与上面一致
            X-Product = deploymentType || "SaaS"
            X-IDE-Type/Name = "WorkBuddy"（写死）
            X-Private-Data = "true"
            User-Agent = [WorkBuddy/<v>, WorkBuddy/<v>, ...(r ? [CLI/<r>] : [])]

        applyGatewayHeaders() + applyTraceHeaders():   // 每条模型请求都有
            x-requested-with: XMLHttpRequest
            x-codebuddy-request: 1
            acp-connection-id / X-Conversation-* / X-Agent-Intent / X-Agent-Purpose
            traceparent: 00-<32hex>-<16hex>-01
            b3 / X-B3-TraceId / X-B3-SpanId / X-B3-ParentSpanId / X-B3-Sampled
            X-Trace-ID

    两处结论：
      * UA 的 CLI 段**是可选的** —— 读不到 `cli/package.json` 就不拼，
        所以这世上同时存在两段与三段两种形状（见 client_profile._build_ua）；
      * 追踪头是每请求现造的随机值，我们照抄形状即可（`trace_headers`）。

    设备号（qimei36）**不在**模型请求上 —— 客户端只把它放在
    `POST /v2/plugin/auth/state` 的 `X-Device-Id-List` 里。我们按账号绑定
    一串（`core/device_id.py`，一个号一台机器），是否顺带带到业务请求上由
    `ADMIN_WB_QIMEI_SCOPE` 决定（默认 `all`；设 `login` 就与客户端完全一致）。
    """
    if not enabled():
        return {}
    try:
        base = cprofile.risk_headers()
    except Exception:  # 档案异常绝不能挡住转发
        base = {}
    desktop_version = str(base.get("X-IDE-Version") or cprofile.DEFAULTS["desktop_version"])
    if chat_header_profile() == "legacy":
        headers = {
            "X-IDE-Name": str(base.get("X-IDE-Name") or "WorkBuddy"),
            "X-IDE-Type": str(base.get("X-IDE-Type") or "WorkBuddy"),
            "X-IDE-Version": desktop_version,
            "X-Product": str(base.get("X-Product") or cprofile.DEFAULTS["product"]),
            "X-Private-Data": "true",
            "X-Agent-Intent": DEFAULT_INTENT,
            "X-Agent-Runtime": DEFAULT_RUNTIME,
        }
        if purpose:
            headers["X-Agent-Purpose"] = purpose
        return headers
    headers = {
        "X-IDE-Name": str(base.get("X-IDE-Name") or "WorkBuddy"),
        "X-IDE-Type": str(base.get("X-IDE-Type") or "WorkBuddy"),
        "X-IDE-Version": desktop_version,
        # X-Product 是部署形态（SaaS），不是产品名 —— 档案里已按官方口径取值。
        "X-Product": str(base.get("X-Product") or cprofile.DEFAULTS["product"]),
        # 2026-12-25 CN 5.13.2 真机：个人国内号模型优化开启，发 "false"（企业版才发 true）。
        "X-Private-Data": "false",
        "X-Agent-Intent": DEFAULT_INTENT,
        "X-Agent-Runtime": DEFAULT_RUNTIME,
        # 5.13.2 ModelProvider 无条件写入的身份 / SDK 指纹头
        "X-Agent-Core": "agent-cli",
        "X-Agent-Type": "main",
        "X-Feature-Module": "local-task" if (not purpose or purpose == DEFAULT_PURPOSE) else "",
        "X-Client-Version": desktop_version,
        "X-Client-Platform": "windows",
        "X-Client-Product": "WorkBuddy",
        "X-Stainless-Lang": "js",
        "X-Stainless-Package-Version": "7.39.0",
        "X-Stainless-OS": "Windows",
        "X-Stainless-Arch": "x64",
        "X-Stainless-Runtime": "node",
        "X-Stainless-Runtime-Version": "v22.21.1",
        "X-Stainless-Retry-Count": "0",
    }
    if purpose:
        headers["X-Agent-Purpose"] = purpose
    return headers


def auth_identity_headers(uid: str = "", enterprise_id: str = "",
                          private_data: bool | None = None) -> dict:
    """5.13.2 chat 的 `X-Auth-Method` / `X-Userinfo`（个人号也发）。

    真机（2026-12-25）：即使 JWT 里 `token_source=enterprise_switch`，出站
    `X-Auth-Method` 与 `X-Userinfo.token_source` 恒为 `"bearer"`。
    `X-Private-Data` 若显式传 `private_data=True`（企业/国际版）则为 `"true"`。
    """
    if not enabled():
        return {}
    uid = str(uid or "").strip()
    if not uid:
        return {}
    enterprise_id = str(enterprise_id or "").strip()
    payload: dict = {"uin": uid}
    if enterprise_id and enterprise_id.lower() not in ("personal", "none"):
        payload["owner_uin"] = enterprise_id
    payload["token_source"] = "bearer"
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    h = {
        "X-Auth-Method": "bearer",
        "X-Userinfo": base64.b64encode(raw).decode("ascii"),
    }
    if private_data is not None:
        h["X-Private-Data"] = "true" if private_data else "false"
    return h


def account_headers(uid: str = "", enterprise_id: str = "") -> dict:
    """登录态归属头（官方只在**有值**时才发，所以我们也只发有值的）。

    官方对话请求的组装逻辑：

        a?.uid          && (s["X-User-Id"]      = a.uid)
        a?.enterpriseId && (s["X-Enterprise-Id"] = a.enterpriseId,
                            s["X-Tenant-Id"]     = a.enterpriseId)

    个人号通常只有 uid；企业号才有 enterpriseId。
    **空值绝不要发空串** —— 官方不会发，空串反而是个不存在的组合。
    """
    if not enabled():
        return {}
    headers: dict = {}
    uid = str(uid or "").strip()
    if uid:
        headers["X-User-Id"] = uid
    enterprise = str(enterprise_id or "").strip()
    if enterprise:
        headers["X-Enterprise-Id"] = enterprise
        headers["X-Tenant-Id"] = enterprise
    return headers


def device_headers(uid: str = "", phone: str = "", auth=None) -> dict:
    """设备号头（`X-Device-Id-List`）：**一个账号一台设备**。

    WorkBuddy 的 qimei36 是设备级标识。号池共用一串 = 上游一次关联就能把
    整池串成一窝，一个号出事其余连坐；所以这里按 uid 派生，一个账号固定一串
    （见 `core/qimei.py`）。取不到 uid（也没有手机号）时返回空 dict ——
    宁可不发，也不退回一个共用值。
    """
    if not enabled():
        return {}
    from admin.platform.workbuddy.core import qimei

    try:
        return qimei.device_headers(uid, phone, auth)
    except Exception:        # 设备号出问题绝不能挡住业务请求
        return {}


def new_id() -> str:
    """UUIDv7（32 位十六进制、无连字符），与官方 messageId 同形状。

    必须按时间单调：上游按 requestId 排序/检索，随机 v4 会让同一次会话的
    多条记录在时间轴上乱序。
    """
    millis = int(time.time() * 1000) & ((1 << 48) - 1)
    rand = int.from_bytes(os.urandom(10), "big")
    value = millis << 80
    value |= 0x7 << 76                      # version 7
    value |= ((rand >> 68) & 0xFFF) << 64   # rand_a
    value |= 0x2 << 62                      # variant RFC 4122
    value |= rand & ((1 << 62) - 1)
    return uuid.UUID(int=value).hex


def trace_headers(conversation_id: str = "", turn_id: str = "") -> dict:
    """本次上游调用的追踪头。**每次调用都要重新生成一次。**

    `X-Conversation-Request-ID` 是上游用量表的 requestId，同时是去重键：
    复用同一个值会让第二次调用不落账（探针 M/N 实证）。所以每次真正发往
    上游的请求（含换号 / 换模型后的每次尝试）都必须拿到新的值。

    与它相对，`turn_id` 在**一次网关请求内**保持不变：它标记「这是同一次
    用户发送派生出的第 N 次尝试」，方便把多行用量还原成一整轮。

    ## 追踪头（2026-11-27 补）

    官方 `applyTraceHeaders()` 每条模型请求都现造 W3C/B3 两组，上游按
    `traceparent` 串链路。缺这组不会报错，但会让「这不是官方客户端」多一个
    可判的差异，所以照抄形状。它们都是**每请求随机**，不携带任何账号信息。
    """
    if not enabled():
        return {}
    attempt = new_id()
    if chat_header_profile() == "legacy":
        message = turn_id or attempt
        conversation = conversation_id or message
        trace_id = os.urandom(16).hex()
        span_id = os.urandom(8).hex()
        parent_id = os.urandom(8).hex()
        return {
            "X-Request-ID": attempt,
            "X-Conversation-Request-ID": attempt,
            "X-Conversation-Message-ID": message,
            "X-Root-Request-ID": message,
            "X-Conversation-ID": conversation,
            "traceparent": f"00-{trace_id}-{span_id}-01",
            "b3": f"{trace_id}-{span_id}-1-{parent_id}",
            "X-B3-TraceId": trace_id,
            "X-B3-SpanId": span_id,
            "X-B3-ParentSpanId": parent_id,
            "X-B3-Sampled": "1",
            "X-Trace-ID": trace_id,
            "acp-connection-id": conversation,
        }
    # X-Request-ID 与 X-Conversation-Message-ID 是同一个**消息级** id（每次请求新生成）；
    # X-Conversation-Request-ID 是用量去重键，必须每次上游调用新值（绝不绑死 turn_id，
    # 否则换号/重试会被上游折叠少记账）；X-Root-Request-ID 用根级 turn_id 做会话分层。
    message_id = attempt
    conv_req_id = attempt
    conversation = conversation_id or str(uuid.UUID(new_id()))
    root_id = turn_id or conv_req_id
    trace_id = os.urandom(16).hex()
    span_id = os.urandom(8).hex()
    parent_id = os.urandom(8).hex()
    baggage = (
        f"buddyId=,buddyName=,workbuddy.prompt_request_id={trace_id}"
        f",workbuddy.client_send_time={int(time.time() * 1000)}"
        f",codebuddy.session_id={conversation},workbuddy.client_platform=pc"
        f",codebuddy.conversation_request_id={conv_req_id},x-agent-intent={DEFAULT_INTENT}"
    )
    return {
        "X-Request-ID": message_id,
        "X-Conversation-Message-ID": message_id,
        "X-Conversation-Request-ID": conv_req_id,
        "X-Root-Request-ID": root_id,
        "X-Conversation-ID": conversation,
        # —— 分布式追踪（官方 applyTraceHeaders 同款）——
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "b3": f"{trace_id}-{span_id}-1-{parent_id}",
        "X-B3-TraceId": trace_id,
        "X-B3-SpanId": span_id,
        "X-B3-ParentSpanId": parent_id,
        "X-B3-Sampled": "1",
        "X-Trace-ID": trace_id,
        "baggage": baggage,
        # 5.13.x 已移除 acp-connection-id（仅旧版/Linux 客户端发），不再注入。
    }


def turn_id(body: dict | None = None) -> str:
    """一次网关请求的稳定标识（同一次请求的所有上游尝试共用）。"""
    del body
    return new_id()
