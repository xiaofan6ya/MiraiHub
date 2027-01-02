"""Stable public types for the optional outbound privacy module."""
from __future__ import annotations

from typing import Literal


PrivacyMode = Literal["off", "normal", "strict"]


class PrivacyBlocked(ValueError):
    """A request failed the privacy policy using a safe reason token."""

    def __init__(self, reason: str, *, rule: str | None = None):
        super().__init__(reason)
        self.rule = rule


class PrivacyConflict(ValueError):
    """Two incompatible masking policies would take effect on the same route."""


class PrivacyModuleUnavailable(RuntimeError):
    """The required privacy module is disabled or failed to load."""

    def __init__(self, reason: str = "xingchi_privacy_unavailable"):
        super().__init__(reason)
