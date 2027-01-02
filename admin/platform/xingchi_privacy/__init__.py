"""Built-in, lazy outbound inspection plugin. Registers no upstream platform."""
from __future__ import annotations

from types import ModuleType


def install() -> None:
    """Register just the package. The first protected request loads its rules."""


def get_provider() -> ModuleType:
    from . import policy
    return policy
