"""Admin API and request snapshots use the same opt-in Magpie configuration."""
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event

from admin.models import SystemSetting
from admin.platform import outbound_privacy as policy
from admin.platform.xingchi import privacy_settings
from tests.test_outbound_privacy import PLUGIN, SETTINGS, control, privacy_database

URL = SETTINGS + "/xingchi"
PREVIEW = PLUGIN + "/preview/xingchi"
BASE = {"enabled": True, "mode": "normal"}


@pytest.fixture
def configured(control, monkeypatch):
    # Metadata and snapshot tests only need an executable path. Only the real
    # preview test below is allowed to launch a process, using the pinned helper.
    monkeypatch.setenv("XINGCHI_MAGPIE_BIN", sys.executable)
    return control


def targets(api):
    response = api.get(SETTINGS)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return {p["platform"]: p for p in response.json()["platforms"]}


def test_helper_is_opt_in_even_when_installed(configured):
    api, sessions = configured
    assert all(not p["enabled"] and p["mode"] == "normal" for p in targets(api).values())
    assert privacy_settings.get_mode() == privacy_settings.request_mode() == "debug"
    assert policy.xingchi_policy() == ("debug", None)
    assert api.get(PREVIEW).json()["mode"] == "debug"
    with sessions() as db:
        assert db.query(SystemSetting).count() == 0


def test_opt_in_preserves_old_modes_and_non_xingchi_shape(configured, monkeypatch):
    api, sessions = configured
    privacy_settings.set_mode("strict")
    data = targets(api)
    item = data["xingchi"]
    assert item["engine"] == "magpie"
    assert item["actions"] == {} and item["mode"] == "strict"
    assert {"PASSWORD", "EMAIL", "SECRET", "IP", "SEED_PHRASE"} <= set(item["kinds"])
    assert not {"PERSON", "ADDRESS", "ACCOUNT"} & set(item["kinds"])
    assert all(set(p) == {"platform", "label", "enabled", "mode"}
               for name, p in data.items() if name != "xingchi")
    with sessions() as db:
        assert db.query(SystemSetting).one().key == "xingchi_privacy_mode"

    monkeypatch.delenv("XINGCHI_MAGPIE_BIN")
    assert set(targets(api)["xingchi"]) == {"platform", "label", "enabled", "mode"}
    assert api.put(URL, json={**BASE, "actions": {}}).status_code == 422
    assert policy.xingchi_policy() == ("strict", None)


def test_actions_replace_only_when_explicit_and_snapshot_keeps_old_values(configured, monkeypatch):
    api, _ = configured
    actions = {"PASSWORD": "warn", "EMAIL": "block"}
    saved = api.put(URL, json={**BASE, "actions": actions})
    assert saved.status_code == 200, saved.text
    assert saved.json() == targets(api)["xingchi"]
    assert saved.json()["actions"] == actions
    state = policy.snapshot(("xingchi",))
    assert state.magpie_options() == (sys.executable, actions)
    assert policy.snapshot(("workbuddy",)).magpie_options() is None
    assert api.put(URL, json={"enabled": False, "mode": "strict"}).json()["actions"] == actions
    assert policy.xingchi_policy() == ("debug", None)
    assert api.get(PREVIEW).json()["credential_action"] == "off"
    assert api.put(URL, json=BASE).json()["actions"] == actions
    assert api.post(PLUGIN + "/disable").status_code == 200
    assert policy.xingchi_policy() == ("debug", None)
    assert targets(api)["xingchi"]["actions"] == actions
    assert api.post(PLUGIN + "/enable").status_code == 200
    assert policy.xingchi_policy() == ("normal", (sys.executable, actions))
    with monkeypatch.context() as context:
        context.delenv("XINGCHI_MAGPIE_BIN")
        assert "actions" not in api.put(URL, json=BASE).json()
        # Removing the engine must not turn a saved category block into a built-in mask.
        with pytest.raises(policy.PrivacyModuleUnavailable):
            policy.xingchi_policy()
        assert api.get(PREVIEW).status_code == 503
        assert api.get(SETTINGS).json()["available"] is False
    assert targets(api)["xingchi"]["actions"] == actions
    assert api.put(URL, json={**BASE, "actions": {"IP": "block"}}).json()["actions"] == {"IP": "block"}
    assert api.put(URL, json={**BASE, "actions": {}}).json()["actions"] == {}
    assert state.magpie_options() == (sys.executable, actions)
    assert policy.xingchi_policy() == ("normal", (sys.executable, {}))


def test_reject_unsupported_or_invalid_actions_before_any_write(configured):
    api, sessions = configured
    for actions in ({"UNKNOWN": "warn"}, {"PASSWORD": "mask"}, {"IP": "allow"},
                    {"IP": None}, {"IP": 1}, [], None):
        response = api.put(URL, json={"enabled": False, "mode": "off", "actions": actions})
        assert response.status_code == 422, response.text
    assert api.put(SETTINGS + "/trae-cn", json={**BASE, "actions": {}}).status_code == 422
    assert api.put(URL, json={**BASE, "engine": "magpie"}).status_code == 422
    with sessions() as db:
        assert db.query(SystemSetting).count() == 0
    api.app.dependency_overrides.clear()
    assert api.put(URL, json={**BASE, "actions": {"IP": "warn"}}).status_code in (401, 403)


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_saves_return_their_own_complete_receipts(configured, existing):
    _, sessions = configured
    sessions.configure(autoflush=False, expire_on_commit=False)  # Match admin.db.SessionLocal.
    if existing:
        policy.set_platform("xingchi", enabled=True, mode="strict", actions={})
    ready = threading.Barrier(2)
    first_done = threading.Event()
    client = threading.local()

    def synchronize_first_flush(session, context, instances):
        if not getattr(client, "ready", False):
            client.ready = True
            ready.wait(timeout=10)
            if client.mode == "strict":
                assert first_done.wait(timeout=10)

    def save(setting):
        mode, actions = setting
        client.mode = mode
        try:
            receipt = policy.set_platform("xingchi", enabled=True, mode=mode, actions=actions)
        finally:
            if mode == "off":
                first_done.set()
        return receipt["mode"], receipt["actions"]

    choices = [("off", {"PASSWORD": "warn"}), ("strict", {"IP": "block"})]
    event.listen(sessions, "before_flush", synchronize_first_flush)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(save, choices)) == choices
    finally:
        event.remove(sessions, "before_flush", synchronize_first_flush)
    mode, (_, actions) = policy.xingchi_policy()
    assert (mode, actions) == choices[-1]


def test_unavailable_helper_fails_closed_only_for_protected_xingchi(configured, monkeypatch, tmp_path):
    api, _ = configured
    privacy_settings.set_mode("normal")
    for path in (str(tmp_path / "absent"), "relative-program"):
        monkeypatch.setenv("XINGCHI_MAGPIE_BIN", path)
        settings = api.get(SETTINGS)
        assert settings.json()["available"] is False
        assert path not in settings.text
        with pytest.raises(policy.PrivacyModuleUnavailable):
            policy.xingchi_policy()
        response = api.get(PREVIEW)
        assert response.status_code == 503 and path not in response.text
        assert api.get(PLUGIN + "/preview/trae-cn").status_code == 200
    assert api.put(URL, json={**BASE, "enabled": False}).status_code == 200
    assert policy.xingchi_policy() == ("debug", None)
    assert api.get(PREVIEW).json()["mode"] == "debug"


@pytest.mark.parametrize("actions", ['{"IP":"untrusted"}', '{"IP":"block","IP":"warn"}'])
def test_corrupt_actions_or_lost_storage_cannot_downgrade_policy(configured, actions):
    api, sessions = configured
    privacy_settings.set_mode("normal")
    with sessions() as db:
        db.add(SystemSetting(key="xingchi_magpie_actions", value=actions))
        db.commit()
    with pytest.raises(policy.PrivacyModuleUnavailable):
        policy.xingchi_policy()
    response = api.get(PREVIEW)
    assert response.status_code == 503 and "untrusted" not in response.text
    assert api.get(SETTINGS).status_code == 503
    assert api.get(PLUGIN + "/preview/trae-cn").status_code == 200
    assert api.put(URL, json={"mode": "off", "enabled": False}).status_code == 503
    assert privacy_settings.get_mode() == "normal"
    assert api.put(URL, json={**BASE, "actions": {}}).status_code == 200
    SystemSetting.__table__.drop(sessions.kw["bind"])
    with pytest.raises(policy.PrivacyModuleUnavailable):
        policy.xingchi_policy()


def test_missing_mode_keeps_an_existing_block_policy_active(configured):
    api, sessions = configured
    actions = {"IP": "block"}
    assert api.put(URL, json={**BASE, "actions": actions}).status_code == 200
    with sessions() as db:
        db.delete(db.get(SystemSetting, policy._key("xingchi")))
        db.commit()
    assert policy.xingchi_policy() == ("strict", (sys.executable, actions))
    assert privacy_settings.get_mode() == "strict"
    assert targets(api)["xingchi"]["enabled"]


def test_direct_storage_failure_does_not_fallback_to_builtin_policy(control, monkeypatch):
    api, sessions = control
    monkeypatch.delenv("XINGCHI_MAGPIE_BIN", raising=False)
    privacy_settings.set_mode("strict")
    SystemSetting.__table__.drop(sessions.kw["bind"])
    with pytest.raises(policy.PrivacyModuleUnavailable):
        policy.xingchi_policy()
    assert api.get(SETTINGS).status_code == api.get(PREVIEW).status_code == 503


def test_preview_never_exposes_engine_diagnostics(configured, monkeypatch):
    from admin.platform.xingchi_privacy import magpie

    def failure(*args):
        raise RuntimeError("private diagnostic")

    api, _ = configured
    privacy_settings.set_mode("normal")
    monkeypatch.setattr(magpie, "preview", failure)
    response = api.get(PREVIEW)
    assert response.status_code == 503 and "private diagnostic" not in response.text


def test_unreadable_engine_configuration_fails_without_diagnostics(configured, monkeypatch):
    from admin.platform.xingchi_privacy import magpie

    api, _ = configured
    privacy_settings.set_mode("strict")

    def fail(*args):
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(magpie, "validate_actions", fail)
    with pytest.raises(policy.PrivacyModuleUnavailable):
        policy.snapshot(("xingchi",)).magpie_options()
    for endpoint in (SETTINGS, PREVIEW):
        reply = api.get(endpoint)
        assert reply.status_code == 503 and "private diagnostic" not in reply.text
    assert api.get(PLUGIN + "/preview/workbuddy").status_code == 200


def test_incompatible_plugin_rejects_only_native_requests_without_partial_writes(configured, monkeypatch):
    from admin.platform.xingchi_privacy import magpie

    api, _ = configured
    privacy_settings.set_mode("normal")
    monkeypatch.delattr(magpie, "SUPPORTED_KINDS")
    with pytest.raises(policy.PrivacyModuleUnavailable):
        policy.snapshot(("xingchi",)).magpie_options()
    assert api.get(SETTINGS).status_code == 503
    assert api.put(URL, json={"enabled": True, "mode": "off", "actions": {}}).status_code == 503
    assert privacy_settings.get_mode() == "normal"
    assert api.get(PREVIEW).status_code == 503
    assert api.put(SETTINGS + "/workbuddy", json=BASE).status_code == 200


def test_builtin_preview_uses_real_magpie_and_saved_actions(control, monkeypatch):
    path = os.environ.get("MIRAIHUB_TEST_MAGPIE")
    if not path:
        pytest.skip("Set MIRAIHUB_TEST_MAGPIE to the pinned helper")
    from admin.platform.xingchi_privacy import magpie

    api, _ = control
    monkeypatch.setenv("XINGCHI_MAGPIE_BIN", path)
    try:
        for action in ("mask", "warn", "block"):
            actions = {} if action == "mask" else {"PASSWORD": action}
            if action == "block":
                actions["EMAIL"] = "block"
            before = api.put(URL, json={**BASE, "mode": "strict", "actions": actions}).json()
            response = api.get(PREVIEW, params={"input": "not-a-built-in-sample"})
            assert response.status_code == 200 and "not-a-built-in-sample" not in response.text
            info = response.json()
            assert info["engine"] == "magpie" and info["mode"] == "strict"
            assert info["credential_action"] == action
            assert info["credential_blocked"] is (action == "block")
            assert info["sample_blocked"] is (action == "block")
            assert info["tool_restored"] is (action == "mask")
            assert info["before"] != info["after"]
            assert targets(api)["xingchi"] == before
    finally:
        magpie.shutdown()
