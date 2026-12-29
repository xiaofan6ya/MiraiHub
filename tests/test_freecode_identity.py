"""FreeCode 身份派生（installation id / machine identity）的对齐测试。

对照客户端：`x-freecode-installation` 是**每台机器一个**的 `h1_<64 hex>`，
`x-freecode-machine-identity` 是**同一台机器恒定**的硬件指纹。
云端每个账号背后是一台不同的桌面机，所以两者都应**按账号派生**。
"""
from __future__ import annotations

import re

import pytest

INSTALLATION_RE = re.compile(r"^h1_[a-f0-9]{64}$")


class TestInstallationId:
    def test_format_matches_client(self, monkeypatch):
        """格式必须是 `h1_` + 64 位小写 hex（客户端 `INSTALLATION_ID` 正则）。"""
        from admin.platform.freecode.services import accounts

        monkeypatch.setattr(accounts.paths, "installation_file",
                            lambda: __import__("pathlib").Path(
                                "/nonexistent/installation.json"))
        value = accounts.installation_id_of(seed="seed-a")
        assert INSTALLATION_RE.match(value), value
        assert len(value) == 3 + 64

    def test_stable_per_seed(self, monkeypatch):
        """同一 seed 恒得同一个值（= 同一台机器）。"""
        from admin.platform.freecode.services import accounts

        monkeypatch.setattr(accounts.paths, "installation_file",
                            lambda: __import__("pathlib").Path(
                                "/nonexistent/installation.json"))
        assert accounts.installation_id_of(seed="a") == \
            accounts.installation_id_of(seed="a")

    def test_differs_per_seed(self, monkeypatch):
        """不同 seed → 不同 installation id（= 不同设备）。"""
        from admin.platform.freecode.services import accounts

        monkeypatch.setattr(accounts.paths, "installation_file",
                            lambda: __import__("pathlib").Path(
                                "/nonexistent/installation.json"))
        assert accounts.installation_id_of(seed="a") != \
            accounts.installation_id_of(seed="b")


class TestMachineIdentity:
    def test_differs_per_seed(self, monkeypatch):
        """不同 installation → 不同机器身份（= 不同设备）。"""
        from admin.platform.freecode.core import protocol

        monkeypatch.setattr(protocol, "machine_snapshot", lambda: {})
        protocol.reset_identity_cache()
        try:
            a = protocol.machine_identity(seed="inst-a")
            b = protocol.machine_identity(seed="inst-b")
            assert a and b
            assert a != b
        finally:
            protocol.reset_identity_cache()

    def test_stable_per_seed(self, monkeypatch):
        """同一 installation → 同一身份（客户端「安装后不变」）。"""
        from admin.platform.freecode.core import protocol

        monkeypatch.setattr(protocol, "machine_snapshot", lambda: {})
        protocol.reset_identity_cache()
        try:
            assert protocol.machine_identity(seed="inst-x") == \
                protocol.machine_identity(seed="inst-x")
        finally:
            protocol.reset_identity_cache()

    def test_new_identity_uses_installation_as_seed(self, monkeypatch):
        """`_new_identity` 必须把 installation id 当种子传下去。"""
        from admin.platform.freecode.core import protocol
        from admin.platform.freecode.services import accounts

        monkeypatch.setattr(protocol, "machine_snapshot", lambda: {})
        protocol.reset_identity_cache()
        try:
            first = accounts._new_identity("h1_" + "a" * 64)
            second = accounts._new_identity("h1_" + "b" * 64)
            assert first and second
            assert first != second
        finally:
            protocol.reset_identity_cache()
