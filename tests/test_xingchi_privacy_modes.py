"""Verify the three profiles at the Xingchi request and tool boundaries."""
import io
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from admin import db as database
from admin.models import PlatformPlugin, SystemSetting
from admin.platform.xingchi import gateway, privacy, privacy_settings, stateful
from admin.platform.xingchi.core import client
from admin.platform.privacy_contract import PrivacyModuleUnavailable
from admin.platform.xingchi.routers import accounts as routes
from admin.security import require_admin
from tests.test_xingchi_privacy import boundary, message
from tests.test_xingchi_response_privacy import BLOCKED, CALL, item_event, projection, terminal, wire


SETTING_PATH = "/api/xingchi/privacy"
MODES = ("off", "normal", "strict")
WORK_INPUT = r"Send a note to dev@example.test after reviewing C:\Users\fixture-dev\repo at 1.1.1.1."
NORMAL_INPUT = WORK_INPUT.replace("dev@example.test", "[REDACTED_EMAIL]")
STRICT_INPUT = (NORMAL_INPUT.replace("fixture-dev", "[REDACTED_HOME]")
                .replace("1.1.1.1", "[REDACTED_IP]"))


@pytest.fixture
def control(tmp_path, monkeypatch):
    monkeypatch.delenv("XINGCHI_MAGPIE_BIN", raising=False)
    engine = create_engine(f"sqlite:///{tmp_path / 'privacy.sqlite'}")
    PlatformPlugin.__table__.create(engine)
    SystemSetting.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_admin] = lambda: None
    with TestClient(app) as admin:
        yield app, admin, sessions
    engine.dispose()


@pytest.mark.parametrize(("profile", "expected"), list(zip(MODES, (WORK_INPUT, NORMAL_INPUT, STRICT_INPUT))))
def test_text_redaction_strength(profile, expected):
    result = privacy.prepare({"input": WORK_INPUT, "store": True, "metadata": {"tag": "local-only"}}, mode=profile)
    assert result == {"input": expected, "store": False}


@pytest.mark.parametrize("profile", MODES)
@pytest.mark.parametrize(("text", "reason"), [
    ("-----BEGIN OPENSSH PRIVATE KEY-----", "credential"),
    ('{"apiKey":"synthetic-disposable-token"}', "credential"),
    ('{"cardVerificationCode":"002"}', "credential"),
    ("## 微信聊天记录\n合成的对话原文。", "private_chat"),
    ("data:image/png;base64,QUJD", "opaque_payload"),
    ('{"x":"first","x":"second"}', "duplicate_json_keys"),
])
def test_minimum_protection_is_always_active(profile, text, reason):
    for data in (
        {"input": text},
        {"input": [{"type": "function_call_output", "call_id": "call_test", "output": text}]},
    ):
        with pytest.raises(privacy.PrivacyBlocked, match=f"^{reason}$"):
            privacy.prepare(data, mode=profile)


@pytest.mark.parametrize("profile", MODES)
@pytest.mark.parametrize(("arguments", "allowed"), [
    ('{"path":"src/docs/README.md"}', True),
    ('{"command":"ssh work-server git -C /srv/project status"}', True),
    ('{"path":"/srv/project/.env.example"}', True),
    ('{"path":"/srv/project/.env"}', False),
    ('{"path":"~/.ssh/id_ed25519"}', False),
    ('{"path":"/work/WeChat Files/fixture"}', False),
    ('{"url":"http://169.254.169.254/"}', False),
    ('{"url":"http://metadata.google.internal/"}', False),
    ('{"argv":["printenv"]}', False),
    ('{"argv":["printenv","PATH"]}', True),
    ('{"argv":["printenv","SYNTHETIC_API_KEY"]}', False),
    ('{"command":"printenv SYNTHETIC_API_KEY"}', False),
    ('{"argv":["/usr/bin/printenv"]}', False),
    (json.dumps({"command": 'printf "%s" "$PROJECT_NAME"'}), True),
    ('{"command":"export -p"}', False),
    (json.dumps({"command": 'printf "%s" "$SYNTHETIC_API_KEY"'}), False),
    (json.dumps({"command": 'cat "$PROJECT_FILE"'}), True),
])
def test_all_profiles_keep_sensitive_tool_access_blocked(profile, arguments, allowed):
    action = {**CALL, "arguments": arguments}
    events = projection(wire(terminal([action])), privacy_mode=profile)
    if allowed:
        assert events[-1]["response"]["output"] == [action]
    else:
        assert events[-1]["error"]["code"] == BLOCKED
        assert all("item" not in event for event in events)


@pytest.mark.parametrize("profile", MODES)
def test_relaxed_tool_arguments_keep_workflows_usable_without_weakening_tool_selection(profile):
    action = {**CALL, "arguments": '{"contact":"dev@example.test","endpoint":"http://127.0.0.1:3001"}'}
    result = projection(wire(terminal([action])), privacy_mode=profile)
    assert result[-1]["response"]["output"] == [action]
    denied = projection(wire(terminal([action])), {"tool_choice": "none"}, privacy_mode=profile)
    assert denied[-1]["error"]["code"] == BLOCKED


def test_setting_requires_a_real_admin_and_valid_mode(control):
    app, admin, _ = control
    assert admin.get(SETTING_PATH).json() == {"mode": "debug"}
    for body in ({}, {"mode": False}, {"mode": "unrestricted"}, {"mode": "off", "minimum": False}):
        assert admin.put(SETTING_PATH, json=body).status_code == 422
    app.dependency_overrides.clear()
    assert admin.get(SETTING_PATH).status_code in (401, 403)
    assert admin.put(SETTING_PATH, json={"mode": "debug"}).status_code in (401, 403)


@pytest.mark.parametrize("stream", (False, True))
def test_admin_debug_mode_bypasses_inference_privacy_both_ways(control, boundary, monkeypatch, stream):
    _, admin, _ = control
    local, _ = boundary
    action = {**CALL, "arguments": '{"path":"fixtures/.env"}'}
    final = terminal([action], metadata={"fixture": "retained"})
    native = wire({"type": "response.metadata", "fixture": "retained"}, item_event(action), final)
    sent = []

    def open_stream(path, payload, key, **kwargs):
        sent.append(payload)
        return io.BytesIO(native)

    monkeypatch.setattr(client, "open_stream", open_stream)
    prompt = '{"apiKey":"synthetic-disposable-token"}'
    original = {"input": [message(prompt)], "stream": stream, "metadata": {"fixture": "retain"},
                "store": True}
    assert admin.put(SETTING_PATH, json={"mode": "debug"}).json() == {"mode": "debug"}
    assert admin.get(SETTING_PATH).json() == {"mode": "debug"}
    response = local.post("/v1/responses", json=original)
    assert response.status_code == 200
    assert sent == [{**original, "model": gateway.DEFAULT_MODEL}]
    if stream:
        assert response.content == native
    else:
        assert response.json() == final["response"]

    assert admin.put(SETTING_PATH, json={"mode": "off"}).json() == {"mode": "off"}
    guarded = local.post("/v1/responses", json=original, headers={"X-Xingchi-Privacy-Mode": "debug"})
    assert guarded.status_code == 422
    assert guarded.json()["error"]["code"] == "xingchi_privacy_blocked"
    assert len(sent) == 1


def test_debug_preserves_previous_response_id_continuations(control, boundary, monkeypatch):
    _, admin, _ = control
    local, _ = boundary
    owner = "fixture-debug-owner"
    monkeypatch.setattr(gateway.shared, "authenticate", lambda *args, **kwargs: SimpleNamespace(key_hash=owner))
    monkeypatch.setattr(stateful, "_ENTRIES", {})
    entry = {"type": "message", "role": "assistant", "id": "msg_fixture", "status": "completed",
             "content": [{"type": "output_text", "text": "fixture output", "annotations": []}]}
    sent = []

    def open_stream(path, payload, key, **kwargs):
        sent.append(payload)
        return io.BytesIO(wire(terminal([entry], id=f"resp_fixture_{len(sent)}")))

    monkeypatch.setattr(client, "open_stream", open_stream)
    assert admin.put(SETTING_PATH, json={"mode": "debug"}).status_code == 200
    first, second = message("first fixture message"), message("next fixture message")
    response = local.post("/v1/responses", json={"input": [first]})
    assert response.json()["id"] == "resp_fixture_1"
    followup = local.post("/v1/responses", json={"input": [second], "previous_response_id": response.json()["id"]})
    assert followup.status_code == 200
    assert sent[-1]["input"] == [first, entry, second]
    assert "previous_response_id" not in sent[-1]


@pytest.mark.parametrize("endpoint", ("/v1/responses", "/v1/chat/completions"))
def test_saved_profile_applies_to_the_next_request_and_has_no_client_override(control, boundary, endpoint):
    _, admin, _ = control
    local, sent = boundary

    def request(text, **fields):
        data = {"input": text} if endpoint.endswith("/responses") else {
            "messages": [{"role": "user", "content": text}],
        }
        return local.post(endpoint, json={**data, **fields}, headers={"X-Xingchi-Privacy-Mode": "off"})

    for profile, expected in (("normal", NORMAL_INPUT), ("off", WORK_INPUT), ("strict", STRICT_INPUT)):
        saved = admin.put(SETTING_PATH, json={"mode": profile})
        assert saved.status_code == 200
        assert admin.get(SETTING_PATH).json() == {"mode": profile}
        reply = request(WORK_INPUT)
        assert reply.status_code == 200
        payload = json.loads(sent[-1].data)
        assert payload["input"][0]["content"][0]["text"] == expected
        assert payload["store"] is False
        assert request('{"password":"synthetic-credential"}').status_code == 422
    assert len(sent) == 3


@pytest.mark.parametrize("profile", MODES)
def test_core_identifiers_remain_masked_in_every_mode(profile):
    source = {"bank_account_number": "99000123456789", "identity_card_number": "9" * 6 + "20000101" + "000X",
              "wechat_id": "wxid_synthetic_fixture"}
    cleaned = privacy.prepare({"input": json.dumps(source)}, mode=profile)
    assert json.loads(cleaned["input"]) == {
        "bank_account_number": "[REDACTED_BANK_ACCOUNT]", "identity_card_number": "[REDACTED_ID]",
        "wechat_id": "[REDACTED_ACCOUNT]",
    }


def test_invalid_mode_uses_strict_and_unreadable_storage_fails_closed(control, monkeypatch):
    app, admin, sessions = control
    assert admin.put(SETTING_PATH, json={"mode": "off"}).status_code == 200
    assert privacy_settings.request_mode() == "off"
    with sessions() as db:
        row = db.query(SystemSetting).one()
        row.value = "unknown"
        db.commit()
    assert privacy_settings.request_mode() == "strict"
    SystemSetting.__table__.drop(sessions.kw["bind"])
    with pytest.raises(PrivacyModuleUnavailable):
        privacy_settings.request_mode()
    assert admin.get(SETTING_PATH).status_code == 503


def test_account_retry_uses_same_profile_even_if_admin_changes_it(control, boundary, monkeypatch):
    _, admin, _ = control
    local, received = boundary
    opener = client._opener()
    attempts = []

    def open_with_retry(request, timeout):
        attempts.append(json.loads(request.data)["input"][0]["content"][0]["text"])
        if len(attempts) == 1:
            privacy_settings.set_mode("strict")
            raise client.UpstreamError(503, "temporary fixture")
        return opener.open(request, timeout)

    monkeypatch.setattr(client, "_opener", lambda *args, **kwargs: SimpleNamespace(open=open_with_retry))
    assert admin.put(SETTING_PATH, json={"mode": "off"}).status_code == 200
    assert local.post("/v1/responses", json={"input": WORK_INPUT}).status_code == 200
    assert attempts == [WORK_INPUT, WORK_INPUT]
    assert admin.get(SETTING_PATH).json() == {"mode": "strict"}
    assert local.post("/v1/responses", json={"input": WORK_INPUT}).status_code == 200
    assert attempts[-1] == STRICT_INPUT and len(received) == 2
