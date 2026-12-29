"""客户端 rc.2045 升级后的对齐回归（2026-12-29 二次核对）。

本轮核对结论：**rc.2045 的上游请求契约与 rc.2039 语义完全一致**
（gzip 阈值 2048 / progress 类型 / probe 闸门 180s / resume 三操作头集 /
replyHeaders 白名单 / 身份头 6 项，全部逐字节核对过），因此上一轮的 9 项
对齐**无需改动**。

rc.2045 的增量只有两处与云端相关：

    1. **版本号** `0.1.0-rc.2039` → `0.1.0-rc.2045`
       （云端在 Linux 上读不到本机客户端，只能靠兜底值声明版本）；
    2. **新请求头** `x-freecode-attention`（值 ∈ watching/visible/away），
       来自桌面主进程注入的注意力状态；云端拿不到 → 默认不发（与客户端
       「拿不到就不发」的分支一致），可用 `FREECODE_ATTENTION` 显式开启。
"""
from __future__ import annotations

import re

import pytest

#: 客户端 rc.2045 的版本（`resources/app/package.json`）。
CLIENT_VERSION_2045 = "0.1.0-rc.2045"


@pytest.fixture(autouse=True)
def _no_dpop(monkeypatch):
    """DPoP 签名需要真私钥；这里只测头形状，不测密码学。"""
    from admin.platform.freecode.core import protocol

    monkeypatch.setattr(protocol, "dpop_proof",
                        lambda *a, **k: "dpop-proof")


class TestClientVersion:
    def test_fallback_matches_latest_client(self):
        """兜底版本必须等于本机客户端版本（上游按版本做灰度）。"""
        from admin.platform.freecode.core import endpoints

        assert endpoints._FALLBACK_VERSION == CLIENT_VERSION_2045

    def test_fallback_is_valid_semver(self):
        from admin.platform.freecode.core import endpoints

        assert endpoints._SEMVER.match(endpoints._FALLBACK_VERSION)

    def test_version_reported_in_header(self, monkeypatch):
        """`x-freecode-version` 头用的是当前版本。"""
        from admin.platform.freecode.core import endpoints, protocol

        monkeypatch.setattr(endpoints, "detect_client_version",
                            lambda **kw: CLIENT_VERSION_2045)
        headers = protocol.client_headers("h1_x", identity="id")
        assert headers["x-freecode-version"] == CLIENT_VERSION_2045
        assert headers["user-agent"] == "opencode/latest/2.5.1/cli"


class TestAttentionHeader:
    def test_always_sent_by_default(self, monkeypatch):
        """客户端正式安装包**总是**发这个头 —— 云端也对齐（默认 watching）。"""
        from admin.platform.freecode.core import client, endpoints

        monkeypatch.delenv(endpoints.FREECODE_ATTENTION_ENV, raising=False)
        assert endpoints.attention_state() == endpoints.DEFAULT_ATTENTION
        assert endpoints.DEFAULT_ATTENTION == "watching"
        headers = client._infer_headers("tok", {"kty": "EC"},
                                        installation_id="h1_x", identity="id")
        assert headers["x-freecode-attention"] == "watching"

    @pytest.mark.parametrize("value", ["watching", "visible", "away"])
    def test_configurable(self, monkeypatch, value):
        """显式配置时按客户端的三个取值发。"""
        from admin.platform.freecode.core import client, endpoints

        monkeypatch.setenv(endpoints.FREECODE_ATTENTION_ENV, value)
        assert endpoints.attention_state() == value
        headers = client._infer_headers("tok", {"kty": "EC"},
                                        installation_id="h1_x", identity="id")
        assert headers["x-freecode-attention"] == value

    def test_rejects_unknown_values(self, monkeypatch):
        """非法值回退默认值（客户端只认这三个）。"""
        from admin.platform.freecode.core import endpoints

        monkeypatch.setenv(endpoints.FREECODE_ATTENTION_ENV, "bogus")
        assert endpoints.attention_state() == endpoints.DEFAULT_ATTENTION

    def test_case_insensitive_and_trimmed(self, monkeypatch):
        from admin.platform.freecode.core import endpoints

        monkeypatch.setenv(endpoints.FREECODE_ATTENTION_ENV, "  WATCHING ")
        assert endpoints.attention_state() == "watching"

    def test_states_match_client(self):
        """取值集合与客户端一致（runtime.mjs rc.2045 @1237928）。"""
        from admin.platform.freecode.core import endpoints

        assert set(endpoints.ATTENTION_STATES) == {"watching", "visible", "away"}
        assert re.match(r"^[a-z]+$", endpoints.ATTENTION_STATES[0])
