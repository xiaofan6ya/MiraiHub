"""设备证明（客户端 rc.2045 的 `trackDeviceAttestation`）对齐测试。

对照客户端 runtime.mjs rc.2045：

* `vW`（@127611）—— 循环：poll → checkId → 本地 probe → 失败则 result；
* `Aye`（@127050）+ `device-tpm.mjs` 的 `Jt` —— Linux 上 `/dev/tpmrm0` 不存在
  → `no_device`；
* `Tye`（@126585）—— 27 个状态；
* 结果映射：`["permission_denied","no_device","unavailable"] → "unavailable"`，
  `"timeout" → "timeout"`，其它 → `"failure"`；
* 成功集合 `["rsa","ecc","installation_verified"]` —— 这三种**不**上报 result。
"""
from __future__ import annotations

import errno
import os
import platform

import pytest


class TestOutcomes:
    def test_outcome_set_matches_client(self):
        """客户端 `Tye` 的 25 个状态。"""
        from admin.platform.freecode.core import attestation

        assert len(attestation.OUTCOMES) == 25
        expected = {
            "rsa", "ecc", "unavailable", "permission_denied", "no_device",
            "activation_failed", "invalid_proof", "changed_key",
            "invalid_evidence", "invalid_ak", "unsupported_ek",
            "invalid_certificate", "untrusted_ek", "trust_unavailable",
            "crypto_unavailable", "installation_verified", "invalid_key",
            "support", "storage", "key", "enrollment", "verification",
            "assertion", "timeout", "failed",
        }
        assert attestation.OUTCOMES == expected

    def test_success_outcomes(self):
        from admin.platform.freecode.core import attestation

        assert set(attestation.SUCCESS_OUTCOMES) == {
            "rsa", "ecc", "installation_verified"}

    @pytest.mark.parametrize("outcome,expected", [
        ("no_device", "unavailable"),
        ("permission_denied", "unavailable"),
        ("unavailable", "unavailable"),
        ("timeout", "timeout"),
        ("invalid_proof", "failure"),
        ("failed", "failure"),
        ("activation_failed", "failure"),
        ("invalid_ak", "failure"),
    ])
    def test_result_outcome_mapping(self, outcome, expected):
        """客户端 `vW` 里的结果映射。"""
        from admin.platform.freecode.core import attestation

        assert attestation.result_outcome(outcome) == expected


class TestProbe:
    def test_linux_without_tpm_reports_no_device(self, monkeypatch):
        """Linux 上没有 `/dev/tpmrm0` → `no_device`（客户端 `ENOENT` 分支）。"""
        from admin.platform.freecode.core import attestation

        monkeypatch.setattr(platform, "system", lambda: "Linux")

        def fake_open(path, flags):
            raise OSError(errno.ENOENT, "No such file or directory", path)

        monkeypatch.setattr(os, "open", fake_open)
        assert attestation.probe_device() == "no_device"

    def test_linux_permission_denied(self, monkeypatch):
        """权限不足 → `permission_denied`。"""
        from admin.platform.freecode.core import attestation

        monkeypatch.setattr(platform, "system", lambda: "Linux")

        def fake_open(path, flags):
            raise OSError(errno.EACCES, "Permission denied", path)

        monkeypatch.setattr(os, "open", fake_open)
        assert attestation.probe_device() == "permission_denied"

    def test_non_linux_unavailable(self, monkeypatch):
        """非 Linux → `unavailable`（客户端 `jt()` 直接 null）。"""
        from admin.platform.freecode.core import attestation

        monkeypatch.setattr(platform, "system", lambda: "Windows")
        assert attestation.probe_device() == "unavailable"

    def test_probe_always_returns_known_outcome(self, monkeypatch):
        """探测结果必须落在客户端的状态集合里。"""
        from admin.platform.freecode.core import attestation

        monkeypatch.setattr(platform, "system", lambda: "Linux")
        monkeypatch.setattr(os, "open",
                            lambda *a: (_ for _ in ()).throw(OSError(
                                errno.ENOENT, "x", "/dev/tpmrm0")))
        assert attestation.probe_device() in attestation.OUTCOMES


class TestRound:
    def _manager(self, probe_result, calls, record=None):
        from admin.platform.freecode.core import attestation

        def exchange(action, body, ctx):
            calls.append((action, dict(body)))
            if action == "poll":
                return {"checkId": "chk_1"}
            return {}

        return attestation.AttestationManager(
            probe=lambda: probe_result,
            exchange=exchange,
            record=(lambda subject, outcome, ctx: calls.append(
                ("record", outcome))) if record is None else record,
        )

    def test_no_device_round(self):
        """`no_device` → poll → probe → 记结果 → 上报 result{unavailable}。"""
        calls = []
        manager = self._manager("no_device", calls)
        outcome = manager.run_once("owner", {"subject": "u1"})
        assert outcome == "no_device"
        assert calls[0][0] == "poll"
        assert calls[0][1] == {}
        assert ("record", "no_device") in calls
        result = [c for c in calls if c[0] == "result"]
        assert result, calls
        assert result[0][1] == {"checkId": "chk_1", "outcome": "unavailable"}

    def test_success_outcome_does_not_report_result(self):
        """`rsa`/`ecc`/`installation_verified` → **不**上报 result。"""
        for success in ("rsa", "ecc", "installation_verified"):
            calls = []
            manager = self._manager(success, calls)
            assert manager.run_once("owner", {"subject": "u1"}) == success
            assert not [c for c in calls if c[0] == "result"], calls

    def test_timeout_reports_timeout(self):
        calls = []
        manager = self._manager("timeout", calls)
        manager.run_once("owner", {"subject": "u1"})
        result = [c for c in calls if c[0] == "result"]
        assert result[0][1]["outcome"] == "timeout"

    def test_poll_without_checkid_stops(self):
        """poll 没给 checkId → 直接结束，不上报 result。"""
        from admin.platform.freecode.core import attestation

        calls = []
        manager = attestation.AttestationManager(
            probe=lambda: "no_device",
            exchange=lambda a, b, c: (calls.append((a, b)) or {}),
            record=lambda s, o, c: None)
        assert manager.run_once("owner", {"subject": "u1"}) == "failed"
        assert not [c for c in calls if c[0] == "result"]

    def test_unknown_probe_result_becomes_failed(self):
        """探测结果不在客户端状态集合里 → `failed`。"""
        calls = []
        manager = self._manager("bogus", calls)
        assert manager.run_once("owner", {"subject": "u1"}) == "failed"

    def test_requires_subject(self):
        calls = []
        manager = self._manager("no_device", calls)
        assert manager.run_once("owner", {}) == "failed"
        assert not calls


class TestClientApi:
    def test_device_attestation_rejects_bad_action(self):
        """客户端只允许四个动作。"""
        from admin.platform.freecode.core import client

        with pytest.raises(client.UpstreamError) as err:
            client.device_attestation("bogus", {}, "tok", {}, subject="u1")
        assert err.value.code == "invalid_proof_request"

    def test_device_attestation_requires_subject(self):
        from admin.platform.freecode.core import client

        with pytest.raises(client.UpstreamError) as err:
            client.device_attestation("poll", {}, "tok", {})
        assert err.value.code == "invalid_proof_request"

    def test_device_attestation_request_shape(self, monkeypatch):
        """请求形状：POST /v1/alpha/device-attestation/<action> + subject 头。"""
        from admin.platform.freecode.core import client, endpoints

        seen = {}

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/json"}
            text = '{"checkId":"chk_9"}'

        def fake_request(method, url, **kwargs):
            seen["method"] = method
            seen["url"] = url
            seen["headers"] = kwargs.get("headers") or {}
            seen["content"] = (kwargs.get("content") or b"").decode()
            return _Resp()

        monkeypatch.setattr(client.transport, "request", fake_request)
        monkeypatch.setattr(client.protocol, "dpop_proof",
                            lambda *a, **k: "dpop-proof")
        out = client.device_attestation("poll", {}, "tok", {"kty": "EC"},
                                        subject="u1", installation_id="h1_x",
                                        identity="id")
        assert out == {"checkId": "chk_9"}
        assert seen["method"] == "POST"
        assert seen["url"].endswith(
            endpoints.DEVICE_ATTESTATION_PATH + "/poll")
        assert seen["headers"]["x-freecode-analytics-subject"] == "u1"
        assert seen["headers"]["authorization"] == "DPoP tok"
        assert seen["headers"]["dpop"] == "dpop-proof"
        assert seen["headers"]["accept"] == "application/json"
        assert seen["headers"]["content-type"] == "application/json"
        # 非推理路径用客户端自己的 UA
        assert seen["headers"]["user-agent"].startswith("FreeCode/")
        assert seen["content"] == "{}"

    def test_telemetry_batch_shape(self, monkeypatch):
        """遥测批次体：{schema_version, batch_id, events:[...]}。"""
        from admin.platform.freecode.core import client, endpoints

        seen = {}

        class _Resp:
            status_code = 200
            headers = {}
            text = '{"ok":true}'

        def fake_request(method, url, **kwargs):
            seen["url"] = url
            seen["content"] = (kwargs.get("content") or b"").decode()
            seen["headers"] = kwargs.get("headers") or {}
            return _Resp()

        monkeypatch.setattr(client.transport, "request", fake_request)
        monkeypatch.setattr(client.protocol, "dpop_proof",
                            lambda *a, **k: "dpop-proof")
        event = {"schema_version": 1, "event_id": "e1",
                 "event_name": "desktop_device_coverage"}
        client.telemetry_batch([event], "tok", {"kty": "EC"}, subject="u1",
                                installation_id="h1_x", identity="id")
        assert seen["url"].endswith(endpoints.TELEMETRY_PATH)
        body = __import__("json").loads(seen["content"])
        assert body["schema_version"] == 1
        assert body["batch_id"]
        assert body["events"] == [event]
        assert seen["headers"]["x-freecode-analytics-subject"] == "u1"
