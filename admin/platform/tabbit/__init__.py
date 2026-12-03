"""Tabbit web platform: explicit credential import, text and emulated tools."""
from admin.platform import registry
from admin.platform.registry import PlatformSpec


def install():
    if registry.get("tabbit") is None:
        registry.register(PlatformSpec(
            id="tabbit", label="Tabbit", storage_platform="tabbit", realm="cn",
            gateway="admin.platform.tabbit.gateway",
            platform_gateway="admin.platform.tabbit.platform_gateway:TabbitGateway",
            supports_local_scan=False, auth_mode="import-only", icon="meituan",
            rating={"tier": "npc", "reason": "网页 v1 文本协议可用；Premium v3 暂不支持，工具调用为提示词模拟，余额接口未验证"},
            notes="Tabbit 网页 v1 文本协议；主动导入登录凭证，工具调用为提示词模拟，Premium v3 暂不支持。",
            extra={"actions": ["import", "export", "refresh-quota"],
                   "protocols": ["openai_chat_completions", "anthropic_messages", "openai_responses"],
                   "tool_calling": "emulated", "vision": False,
                   "import_module": "admin.platform.tabbit.services.accounts"}))


install()
