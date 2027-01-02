"""Resolve the optional outbound policy lazily, without importing it on an off route."""
from __future__ import annotations

import importlib
from types import ModuleType

from admin.platform.privacy_contract import (
    PrivacyBlocked,
    PrivacyMode,
    PrivacyModuleUnavailable,
)

PLUGIN_ID = "xingchi_privacy"
PLUGIN_MODULE = "admin.platform.xingchi_privacy"


def require_provider() -> ModuleType:
    """Only called when protection is requested. A broken module cannot bypass it."""
    try:
        from admin.platform import loader

        if PLUGIN_MODULE in loader.status()["failed"]:
            raise PrivacyModuleUnavailable("xingchi_privacy_load_failed")
        package = importlib.import_module(PLUGIN_MODULE)
        provider = package.get_provider()
        required = ("prepare", "prepare_json", "inspect_tool", "load_json",
                    "restrict_automatic_collaboration", "collaboration_wire", "collaboration_routes")
        if not isinstance(provider, ModuleType) or not all(
                callable(getattr(provider, name, None)) for name in required):
            raise TypeError("invalid outbound policy")
        return provider
    except PrivacyModuleUnavailable:
        raise
    except Exception:
        raise PrivacyModuleUnavailable("xingchi_privacy_load_failed") from None


def __getattr__(name: str):
    if name.startswith("__"):
        raise AttributeError(name)
    return getattr(require_provider(), name)
