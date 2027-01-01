"""AutoClaw（智谱 zwork 桌面端）平台网关。

## 目录职责

    admin/platform/autoclaw/
      __init__.py            平台声明 + install()（幂等）+ mount_routers()
      gateway.py             /v1/* 转发（Anthropic 原生上游 + 两协议翻译）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      端点表 / 客户端身份头 / 目录与配额解析
      core/crypto.py         OSCrypt v10（DPAPI + AES-256-GCM）解密
      core/paths.py          运行数据目录与安装目录探测（不写死盘符）
      core/client.py         上游 HTTP（对话 / 目录 / 配额 / 点数 / 续期）
      services/accounts.py   账号池（扫描 / 导入 / 额度 / 续期）
      routers/accounts.py    /api/autoclaw/*

## 上游摘要（2026-12-31 拆 `D:\\AutoClaw\\AutoClaw2` v2.9.2 + 真机实测）

    对话     POST https://autoglm-api.z.ai/autoclaw-proxy/proxy/autoclaw/v1/messages
             **Anthropic Messages 协议**；凭证放 `X-Authorization`
             （放 `Authorization` 会被回 401 Invalid token），
             模型走 `X-Request-Model`（缺了回 400 非法模型）
    模型目录 GET .../autoclaw-proxy/proxy/autoclaw-model-config
             返回 6 条：zai_auto / zai_auto-fast / zai_glm-5.4 /
             zaicoding_glm-5.3 / zai_glm-5.3-flash / zai_glm-5.3-flashx-legal
    配额     GET .../autoclaw-proxy/proxy/autoclaw-model-quota
             `{code:0,data:[{name,used,total,refreshPeriod,nextRefreshAt}]}`
    点数     GET .../autoclaw-proxy/proxy/autoclaw-query-points?query_id=…
    续期     POST https://autoglm-api.z.ai/userapi/v1/refresh
             `{refresh_token, source_id:"autoclaw", device_id}`（业务码 400002 再打 agent-refresh）
    凭证     %APPDATA%\\AutoClaw-oversea-official\\accounts\\<sha256>\\
             account-credentials.enc（OSCrypt v10，DPAPI 解出 AES 主密钥）

## 一条必须记住的实测结论（2026-12-31 修订）

对话面回 **406 空体**（带 `acw_tc`）的真实原因不是「账号未绑定 MaaS」：
同一账号、同一 token，客户端原生请求 200、网关转发 406，逐项二分后是
**请求体特征校验**：

  * `max_tokens < 10000`（9999 仍 406，10000 起 200）；
  * `system` 缺失/为空 → 406；不含 AutoClaw 首行
    `You are AutoClaw, an interactive agent` → 406；
  * `system` 里出现 Claude Code / Codex / DSH 身份句（位置无关）→ 406。

客户端原生请求本身就带 AutoClaw 首行 + `max_tokens=131072`，所以一直可用；
网关转出来的 DSH 请求三项全不满足，才会稳定 406。转发前由
`gateway._prepare_autoclaw_body()` 补齐这三项，平台仍把 406 归到
`kind="policy"`：**不冷却、不换号**。
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.autoclaw")

PLATFORM = "autoclaw"
#: 单区平台（客户端只有 oversea/official 一套域名，国内号也走同一主机）
REALMS = ("",)
REALM_IDS = {"": "autoclaw"}


def _task_runners() -> dict:
    """本平台定时任务（与 `platform_gateway.TASKS` 同源）。"""
    try:
        from admin.platform.autoclaw.platform_gateway import TASKS

        return dict(TASKS)
    except Exception:  # noqa: BLE001 - 装配期读不到也别让平台登记失败
        logger.warning("AutoClaw 任务表读取失败，按名字兜底登记", exc_info=True)
        return {"autoclaw_keepalive": None, "autoclaw_refresh_quota": None}


def install() -> None:
    """登记 PlatformSpec（**幂等**：重复调用安静返回）。"""
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="AutoClaw（智谱）",
            realms=(),
            enabled=True,
            # 登录态在客户端里是 OSCrypt 密文 → 只能「扫描本机 / 导入」
            supports_local_scan=True,
            auth_mode="local-scan",
            gateway="admin.platform.autoclaw.gateway",
            platform_gateway=(
                "admin.platform.autoclaw.platform_gateway:AutoclawGateway"),
            storage_platform=PLATFORM,
            realm=realm,
            icon="autoclaw",
            notes=("AutoClaw（智谱 zwork 桌面端）：Anthropic Messages 上游，"
                   "凭证走 OSCrypt v10 密文，只能扫描本机/导入；"
                   "模型目录随账号权限动态变化"),
            # 平台自评：直连模型网关、真流式、三协议可用；
            # 转发前自动补齐上游要求的 system 首行与 max_tokens 阈值
            rating={"tier": "elite",
                    "reason": "直连智谱模型网关（Anthropic 协议），真流式；"
                              "转发前自动补齐 system 身份句与 max_tokens 下限"},
            extra={
                "actions": ["scan", "import", "import-file", "refresh-quota",
                            "keepalive", "checkin", "refresh-credits", "export"],
                "task_runners": list(_task_runners().keys()),
                "protocols": ["anthropic", "openai", "responses"],
                "quota_unit": "quota",
                "checkin": {"supported": True,
                            "reason": "每日签到（/asset-operation/api/v2/checkin/*）"},
            },
        ))
        logger.debug("AutoClaw 平台已登记：%s", platform_id)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。"""
    from admin.platform.autoclaw.routers import accounts

    return [accounts.router]
