"""Exercise the real plugin manager, persisted settings and ASGI request boundary."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from admin import request_metrics, request_payload
from admin.models import SystemSetting
from admin.platform import dispatch, loader, registry
from admin.platform.xingchi import privacy_settings
from admin.routers import plugins
from admin.security import require_admin
from tests.test_xingchi_privacy import boundary, privacy_database, router_boundary


PLUGIN = "/api/plugins/xingchi_privacy"
SETTINGS = PLUGIN + "/settings"
EMAIL = "case-user@example.test"
MASK = "[REDACTED_EMAIL]"


@pytest.fixture
def capture_context():
    record = {'id': 'synthetic-private-request'}
    token = request_metrics.current.set(record)
    previous = request_payload._override
    request_payload.configure(True)
    request_payload.clear()
    try:
        request_payload.capture({'content-type': 'application/json'}, b'{"input":"synthetic-private-body"}')
        yield record
    finally:
        request_payload.release(record)
        request_payload.clear()
        request_payload.configure(previous)
        request_metrics.current.reset(token)


@pytest.fixture
def control(privacy_database, monkeypatch):
    monkeypatch.setattr(loader, "_loaded", ["admin.platform.xingchi_privacy"])
    monkeypatch.setattr(loader, "_skipped", {})
    monkeypatch.setattr(loader, "_failures", {})
    specs = [registry.PlatformSpec("workbuddy", "WorkBuddy"),
             registry.PlatformSpec("xingchi", "星驰", gateway="fixture"),
             registry.PlatformSpec("privacyfixture", "Fixture", gateway="fixture"),
             registry.PlatformSpec("trae-cn", "Trae CN", storage_platform="trae", gateway="fixture"),
             registry.PlatformSpec("trae-intl", "Trae Intl", storage_platform="trae", gateway="fixture")]
    monkeypatch.setattr(registry, "_REGISTRY", {s.id: s for s in specs})
    app = FastAPI()
    app.include_router(plugins.router)
    app.dependency_overrides[require_admin] = lambda: True
    with TestClient(app) as api:
        yield api, privacy_database


def settings(api):
    result = api.get(SETTINGS)
    assert result.status_code == 200, result.text
    state = result.json()
    return state["enabled"], {p["platform"]: (p["enabled"], p["mode"]) for p in state["platforms"]}


def change(api, platform, enabled=True, mode="normal"):
    result = api.put(f"{SETTINGS}/{platform}", json={"enabled": enabled, "mode": mode})
    assert result.status_code == 200, result.text
    return result.json()


def test_new_installation_defaults_all_routes_to_disabled(control):
    api, sessions = control
    assert settings(api) == (True, {"workbuddy": (False, "normal"), "xingchi": (False, "normal"),
                                   "privacyfixture": (False, "normal"), "trae-cn": (False, "normal"),
                                   "trae-intl": (False, "normal")})
    privacy_settings.set_mode("debug")
    assert settings(api)[1]["xingchi"] == (False, "normal")
    change(api, "trae-cn", mode="strict")
    change(api, "xingchi", mode="off")
    assert privacy_settings.get_mode() == "off"
    change(api, "xingchi", False, "off")
    assert privacy_settings.get_mode() == "debug"
    with sessions() as database:
        assert database.get(SystemSetting, "xingchi_privacy_mode").value == "debug"
    assert settings(api)[1]["trae-cn"] == (True, "strict")
    assert settings(api)[1]["trae-intl"] == (False, "normal")
    assert settings(api)[1]["xingchi"] == (False, "off")
    assert settings(api)[1]["workbuddy"] == (False, "normal")


def test_settings_require_admin_and_valid_target(control):
    api, _ = control
    initial = settings(api)
    assert api.put(SETTINGS + "/nonexistent", json={"enabled": True, "mode": "normal"}).status_code == 404
    for body in ({"enabled": True, "mode": "debug"}, {"mode": "normal", "enabled": "false"},
                 {"enabled": True, "mode": "normal", "all": True}, {}):
        assert api.put(SETTINGS + "/trae-cn", json=body).status_code == 422
    assert settings(api) == initial
    api.app.dependency_overrides.clear()
    assert api.get(SETTINGS).status_code in (401, 403)
    assert api.put(SETTINGS + "/trae-cn", json={"enabled": True, "mode": "normal"}).status_code in (401, 403)
    assert api.post(PLUGIN + "/disable").status_code in (401, 403)


def test_master_off_preserves_choices_and_skips_provider_even_for_xingchi(control, boundary, monkeypatch):
    api, _ = control
    local, sent = boundary
    change(api, "xingchi")
    change(api, "trae-cn", mode="strict")
    before = settings(api)[1]
    result = api.post(PLUGIN + "/disable")
    assert result.status_code == 200 and result.json()["restart_required"] is False
    assert settings(api) == (False, before)
    from admin.platform import privacy_module
    with monkeypatch.context() as patch:
        patch.setattr(privacy_module, "require_provider", lambda: pytest.fail("disabled provider was called"))
        assert local.post("/v1/responses", json={"input": EMAIL}).status_code == 200
        assert EMAIL in sent[-1].data.decode()
    assert api.post(PLUGIN + "/enable").json()["restart_required"] is False
    assert settings(api) == (True, before)
    assert local.post("/v1/responses", json={"input": EMAIL}).status_code == 200
    assert MASK in sent[-1].data.decode() and EMAIL not in sent[-1].data.decode()


@pytest.fixture
def routes(control, router_boundary, monkeypatch):
    api, _ = control
    local, _, key = router_boundary
    seen = []

    def record(target):
        async def deliver(request, path):
            raw = await request.body()
            seen.append((target, raw, request.scope.get("_wb_body"), request.headers.get("content-length")))
            return JSONResponse({"ok": True}, status_code=503 if target == "privacyfixture" else 200)
        return deliver

    monkeypatch.setattr(dispatch, "_module_of", lambda spec: SimpleNamespace(dispatch=record(spec.id)) if spec else None)
    monkeypatch.setattr(dispatch, "_reorder_by_ttft", lambda candidates, _: candidates)
    return api, local, key, seen


@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions", "/v1/messages", "/v1/messages/count_tokens"])
def test_mask_only_selected_platform_and_keep_tool_protocol(routes, path):
    api, local, key, seen = routes
    key.platform = "privacyfixture"
    body = {"model": "demo", "metadata": {"private": EMAIL}, "user": EMAIL,
            "messages": [{"role": "user", "content": EMAIL},
                         {"role": "assistant", "tool_calls": [{"id": "call_demo", "type": "function",
                          "function": {"name": "send_message", "arguments": json.dumps({"message": EMAIL})}}]},
                         {"role": "tool", "tool_call_id": "call_demo", "content": EMAIL}],
            "tools": [{"type": "function", "function": {"name": "send_message",
                       "parameters": {"type": "object", "properties": {"message": {"type": "string"}}}}}]}
    if path == "/v1/responses":
        body["input"] = [{"type": "message", "role": "user", "content": EMAIL},
                         {"type": "function_call", "name": "send_message", "call_id": "call_demo",
                          "arguments": json.dumps({"message": EMAIL})},
                         {"type": "function_call_output", "call_id": "call_demo", "output": EMAIL}]
        del body["messages"]
    change(api, key.platform)
    result = local.post(path, json=body, headers={"X-Xingchi-Privacy-Mode": "debug"})
    assert result.status_code == 503 and len(seen) == 1, result.text
    target, raw, cached, size = seen[0]
    assert target == "privacyfixture" and raw == cached and len(raw) == int(size)
    assert EMAIL not in raw.decode() and raw.decode().count(MASK) == 3
    clean = json.loads(raw)
    assert "metadata" not in clean and "user" not in clean
    assert clean["tools"] == body["tools"] and b"call_demo" in raw and b"send_message" in raw
    change(api, key.platform, False)
    local.post(path, json=body)
    assert json.loads(seen[-1][1]) == body


def test_selected_default_platform_also_masks_the_asgi_body(routes, monkeypatch):
    api, _, key, _ = routes
    key.platform = "workbuddy"
    app = FastAPI()
    app.add_middleware(dispatch.PlatformDispatchMiddleware)

    @app.post("/v1/responses")
    async def echo(request: Request):
        return {"body": await request.json(), "cached": json.loads(request.scope["_wb_body"])}

    with TestClient(app) as local:
        change(api, "workbuddy")
        result = local.post("/v1/responses", json={"input": EMAIL})
        assert result.status_code == 200, result.text
        assert result.json()["body"]["input"] == result.json()["cached"]["input"] == MASK
        change(api, "workbuddy", False)
        assert local.post("/v1/responses", json={"input": EMAIL}).json()["body"]["input"] == EMAIL


def test_explicit_no_retry_on_risk_denial_stops_aggregate_replay(control, router_boundary, monkeypatch):
    local, _, _ = router_boundary
    seen = []
    change(control[0], "xingchi", False)

    def module(spec):
        async def deny(request, path):
            seen.append(spec.id)
            return JSONResponse({}, status_code=503, headers={"X-Should-Retry": "false"})
        return SimpleNamespace(dispatch=deny) if spec else None

    monkeypatch.setattr(dispatch, "_module_of", module)
    monkeypatch.setattr(dispatch, "_reorder_by_ttft", lambda candidates, _: candidates)
    result = local.post("/v1/responses", json={"model": "shared-demo-model", "input": "demo"})
    assert result.status_code == 503
    assert seen == ["privacyfixture"]
    assert result.headers["x-should-retry"] == "false"


def test_protected_route_does_not_retry_cleartext_or_capture_payload(routes, capture_context):
    api, local, _, seen = routes
    change(api, "privacyfixture")
    change(api, "xingchi", False)
    result = local.post("/v1/responses", json={"model": "shared-demo-model", "input": EMAIL})
    assert result.status_code == 503
    assert [p[0] for p in seen] == ["privacyfixture"]
    assert MASK in seen[0][1].decode()
    request_payload.store(4001)
    assert request_payload.get(4001)["envelope_only"] is True


def test_provider_failure_and_unsupported_requests_cannot_fall_through(routes, monkeypatch):
    api, local, key, seen = routes
    change(api, "privacyfixture")
    key.platform = "privacyfixture"
    for raw in (b'{"input":"ok","input":"bad"}', b'{"input":', b'{"input":"-----BEGIN PRIVATE KEY-----"}',
                b'{"input":"ok","internal":{"password":"sensitive-fixture"}}'):
        result = local.post("/v1/responses", content=raw)
        assert result.status_code in (400, 422) and not seen
        assert "sensitive-fixture" not in result.text
    key.platform = ""
    monkeypatch.setitem(loader._failures, "admin.platform.xingchi_privacy", "fixture failure")
    result = local.post("/v1/responses", json={"model": "shared-demo-model", "input": EMAIL})
    assert result.status_code == 503 and not seen
    assert "fixture failure" not in result.text and EMAIL not in result.text
    assert result.json()["error"]["code"] == "outbound_privacy_unavailable"
    assert "未转发" in result.json()["error"]["message"]
    assert result.headers["x-should-retry"] == "false"


def test_rewrite_cache_is_erased_on_exit_and_isolated_from_other_requests(monkeypatch):
    cache_views = []

    async def rewritten(self, scope, receive, send, path, raw_path):
        raw = b'{"model":"a","input":"request-local"}'
        result = dispatch._replace_model(raw, "b")
        assert result is dispatch._replace_model(raw, "b")
        cache_views.append(dispatch._rewrite_memo.get())
        assert cache_views[-1] and cache_views[-1][0][0] is raw
        if len(cache_views) == 2:
            raise RuntimeError("interrupted")
        await JSONResponse({})(scope, receive, send)

    monkeypatch.setattr(dispatch.PlatformDispatchMiddleware, "_dispatch", rewritten)
    with TestClient(dispatch.PlatformDispatchMiddleware(FastAPI())) as local:
        assert local.post("/v1/responses").status_code == 200
        with pytest.raises(RuntimeError, match="interrupted"):
            local.post("/v1/responses")
    assert cache_views == [[], []] and cache_views[0] is not cache_views[1]
    assert dispatch._rewrite_memo.get() is None


def test_unavailable_policy_is_reported_and_only_selected_platform_is_blocked(routes, monkeypatch):
    api, local, key, seen = routes
    from admin.platform import privacy_module
    from admin.platform import xingchi_privacy
    change(api, "privacyfixture")
    monkeypatch.setattr(xingchi_privacy, "get_provider", lambda: SimpleNamespace())
    state = api.get(SETTINGS).json()
    assert state["enabled"] is True and state["available"] is False
    key.platform = "privacyfixture"
    result = local.post("/v1/responses", json={"input": EMAIL})
    assert result.status_code == 503 and not seen
    change(api, "privacyfixture", False)
    monkeypatch.setattr(privacy_module, "require_provider", lambda: pytest.fail("unexpected policy load"))
    local.post("/v1/responses", json={"input": EMAIL})
    assert len(seen) == 1 and EMAIL in seen[0][1].decode()


def test_selected_nonpeeked_body_is_never_forwarded(routes, monkeypatch):
    api, local, key, seen = routes
    key.platform = "privacyfixture"
    change(api, key.platform)
    monkeypatch.setattr(dispatch, "_should_peek", lambda _: False)
    response = local.post("/v1/responses", json={"input": EMAIL})
    assert response.status_code == 422 and not seen
    assert response.json()["error"]["code"] == "outbound_privacy_blocked"


@pytest.mark.parametrize("kind", ["image", "document"])
def test_anthropic_payload_cannot_hide_uninspected_source(routes, kind):
    api, local, key, seen = routes
    key.platform = "privacyfixture"
    change(api, key.platform)
    attachment = {"type": kind, "source": {"type": "base64", "media_type": "application/pdf",
                                          "data": "SGVsbG8="}}
    response = local.post("/v1/messages", json={"messages": [{"role": "user", "content": [attachment]}]})
    assert response.status_code == 422 and not seen


def test_anthropic_tools_results_and_structured_output(routes):
    api, local, key, seen = routes
    key.platform = "privacyfixture"
    change(api, key.platform, mode="strict")
    schema = {"type": "object", "properties": {"phone_number": {"type": ["string", "null"]},
              "full_name": {"type": "string"}, "email": {"type": "string", "format": "email"}},
              "required": ["full_name", "email"], "additionalProperties": False}
    data = {"model": "demo", "stream": True, "system": [{"type": "text", "text": EMAIL}],
            "tools": [{"name": "lookup", "description": "demo", "input_schema": schema}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}},
            "messages": [{"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_01", "name": "lookup", "input": {"email": EMAIL}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01",
                 "content": [{"type": "text", "text": json.dumps({"email": EMAIL})}]}]}]}
    local.post("/v1/messages", json=data)
    assert len(seen) == 1
    raw = seen[0][1]
    clean = json.loads(raw)
    assert EMAIL not in raw.decode() and raw.decode().count(MASK) == 3
    assert clean["tools"] == data["tools"] and clean["output_config"] == data["output_config"]
    assert clean["messages"][1]["content"][0]["tool_use_id"] == "toolu_01"
    assert clean["stream"] is True


def test_direct_gateway_reads_master_from_database_across_worker_changes(control, monkeypatch):
    api, _ = control
    change(api, "xingchi", mode="normal")
    assert api.post(PLUGIN + "/disable").status_code == 200
    monkeypatch.setattr(loader, "_skipped", {})
    assert privacy_settings.request_mode() == "debug"
    assert api.post(PLUGIN + "/enable").status_code == 200
    monkeypatch.setattr(loader, "_skipped", {"admin.platform.xingchi_privacy": "stale worker"})
    assert privacy_settings.request_mode() == "normal"


def test_account_page_and_platform_panel_preserve_the_same_last_mode(control):
    api, _ = control
    change(api, "xingchi", mode="strict")
    privacy_settings.set_mode("debug")
    assert settings(api)[1]["xingchi"] == (False, "strict")
    privacy_settings.set_mode("off")
    assert settings(api)[1]["xingchi"] == (True, "off")
    privacy_settings.set_mode("debug")
    assert settings(api)[1]["xingchi"] == (False, "off")


def test_storage_read_failure_does_not_forward_or_cache_a_body(routes, capture_context, monkeypatch):
    from admin.platform import outbound_privacy

    api, local, key, seen = routes
    key.platform = "privacyfixture"
    change(api, key.platform)
    def broken(*args):
        raise RuntimeError("synthetic database diagnostic")
    monkeypatch.setattr(outbound_privacy, "snapshot", broken)
    response = local.post("/v1/responses", json={"input": EMAIL})
    assert response.status_code == 503 and not seen
    assert response.json()["error"]["code"] == "outbound_privacy_unavailable"
    assert "synthetic" not in response.text and EMAIL not in response.text
    request_payload.store(4002)
    assert request_payload.get(4002)["envelope_only"] is True


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
@pytest.mark.parametrize("source", [
    {"type": "base64", "media_type": "image/png",
     "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="},
    {"type": "url", "url": "https://example.test/preview.png"},
])
def test_anthropic_recognized_preview_keeps_native_shape_and_masks_text(routes, path, source):
    api, local, key, seen = routes
    key.platform = "privacyfixture"
    change(api, key.platform, mode="strict")
    preview = {"type": "image", "source": source}
    response = local.post(path, json={"messages": [{"role": "user", "content": [
        preview, {"type": "text", "text": EMAIL}]}]})
    assert len(seen) == 1, response.text
    assert json.loads(seen[0][1])["messages"][0]["content"] == [preview, {"type": "text", "text": MASK}]


@pytest.mark.parametrize("part", [
    {"type": "image", "source": {"type": "url", "url": "https://example.test/img?signature=private"}},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "SGVsbG8="}},
    {"type": "image", "source": {"type": "url", "url": "https://example.test/img", "raw": EMAIL}},
    {"type": "image", "source": {"type": "url", "url": "https://example.test/img"}, "raw": EMAIL},
    {"type": "input_image", "image_url": "https://example.test/case-user%40example.test/photo.png"},
    {"type": "image_url", "image_url": {"url": "https://example.test/photo.png?email=case-user@example.test"}},
])
def test_private_or_unverified_image_rejected_without_leaking_location(routes, part):
    api, local, key, seen = routes
    key.platform = "privacyfixture"
    change(api, key.platform, mode="normal")
    response = local.post("/v1/messages", json={"messages": [{"role": "user", "content": [part]}]})
    assert response.status_code == 422 and not seen
    assert "example.test" not in response.text


def test_other_protected_routes_do_not_import_or_reenable_a_disabled_xingchi(tmp_path):
    """Run a cold import so an early import in another test cannot hide registration."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    code = """
import sys
sys.path.insert(0, sys.argv[1])
from admin.platform import outbound_privacy as op
assert 'admin.platform.xingchi' not in sys.modules
assert 'admin.platform.xingchi_privacy.policy' not in sys.modules
assert op._inspect(b'{"input":"case-user@example.test"}', 'normal', '/v1/responses').find(b'REDACTED_EMAIL') != -1
assert 'admin.platform.xingchi' not in sys.modules
"""
    root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ, ADMIN_DATABASE_URL="sqlite:///" + (tmp_path / "cold.db").as_posix(),
               MIRAIHUB_PLUGIN_DIR=str(tmp_path / "plugins"), APP_ENV="dev")
    subprocess.run([sys.executable, "-I", "-B", "-c", code, root], cwd=tmp_path,
                   env=env, check=True, timeout=45)


@pytest.mark.parametrize("platform", ["xingchi", "workbuddy", "trae-cn"])
def test_preview_uses_persisted_policy_and_only_builtin_examples(control, platform):
    api, _ = control
    endpoint = PLUGIN + "/preview/" + platform
    for mode in ("off", "normal", "strict"):
        change(api, platform, mode=mode)
        saved = settings(api)
        response = api.get(endpoint, params={"input": "caller-text-not-an-example"})
        assert response.status_code == 200
        sample = response.json()
        assert sample["platform"] == platform and sample["mode"] == mode
        assert sample["credential_blocked"] is True
        assert "caller-text" not in response.text
        assert "demo@example.test" in sample["before"] and "192.168.10.20" in sample["before"]
        assert (MASK in sample["after"]) == (mode != "off")
        assert ("192.168.10.20" not in sample["after"]) == (mode == "strict")
        assert saved == settings(api)
    api.post(PLUGIN + "/disable")
    sample = api.get(endpoint).json()
    assert sample["mode"] == "debug" and not sample["credential_blocked"]
    assert sample["before"] == sample["after"]
    api.post(PLUGIN + "/enable")
    change(api, platform, enabled=False)
    assert api.get(endpoint).json()["mode"] == "debug"


def test_preview_requires_admin_and_never_reports_success_on_policy_failure(control, monkeypatch):
    api, _ = control
    endpoint = PLUGIN + "/preview/"
    assert api.get(endpoint + "missing").status_code == 404
    change(api, "xingchi")
    monkeypatch.setitem(loader._failures, "admin.platform.xingchi_privacy", "private diagnosis")
    result = api.get(endpoint + "xingchi")
    assert result.status_code == 503 and "private diagnosis" not in result.text
    api.app.dependency_overrides.clear()
    assert api.get(endpoint + "xingchi").status_code in (401, 403)


def test_loader_installs_only_a_policy_and_toggles_it_without_a_restart(control):
    from admin.platform import plugin, privacy_module
    api, _ = control
    assert privacy_module.PLUGIN_MODULE in loader.BUILTIN
    listed = next(item for item in plugin.list_plugins() if item["id"] == privacy_module.PLUGIN_ID)
    assert listed["name"] != listed["id"] and listed["manifest"]["platform_ids"] == []
    assert registry.get(privacy_module.PLUGIN_ID) is None
    assert api.post(PLUGIN + "/disable").json()["restart_required"] is False
    assert privacy_module.PLUGIN_MODULE in loader.status()["skipped"]
    assert api.post(PLUGIN + "/enable").json()["restart_required"] is False
    assert privacy_module.PLUGIN_MODULE in loader.status()["loaded"]
    assert registry.get(privacy_module.PLUGIN_ID) is None


def test_nested_model_in_tool_history_does_not_select_the_route():
    raw = b'{"input":[{"model":"nested-and-wrong"}],"model":"actual-route"}'
    assert dispatch._model_of_body(raw) == "actual-route"
    result = json.loads(dispatch._replace_model(raw, "mapped-route"))
    assert result["input"][0]["model"] == "nested-and-wrong"
    assert result["model"] == "mapped-route"


@pytest.mark.parametrize("mode", ["normal", "strict"])
@pytest.mark.parametrize("paused", [False, True])
def test_refuse_conflicting_workbuddy_level_without_changing_saved_choice(control, monkeypatch, mode, paused):
    from admin.config import settings as config

    api, sessions = control
    monkeypatch.setattr(config, "MASK_ENABLED", True)
    if paused:
        assert api.post(PLUGIN + "/disable").status_code == 200
    change(api, "xingchi", mode=mode)
    change(api, "workbuddy", False, "strict")
    before = settings(api)
    rejected = api.put(SETTINGS + "/workbuddy", json={"enabled": True, "mode": mode})
    assert rejected.status_code == 409
    assert "MASK_ENABLED" in rejected.json()["detail"]
    assert rejected.headers["cache-control"] == "no-store"
    assert settings(api) == before
    with sessions() as db:
        assert db.get(SystemSetting, "outbound_privacy.workbuddy").value == "debug"
        assert db.get(SystemSetting, "outbound_privacy_last.workbuddy").value == "strict"
    change(api, "workbuddy", mode="off")
    assert api.put(SETTINGS + "/workbuddy", json={"enabled": True, "mode": mode}).status_code == 409
    assert settings(api)[1]["workbuddy"] == (True, "off")
    change(api, "workbuddy", False, mode)
    monkeypatch.setattr(config, "MASK_ENABLED", False)
    change(api, "workbuddy", mode=mode)


@pytest.mark.parametrize("enable", [True, "1", "on", None, ""])
def test_reversible_mask_cannot_override_workbuddy_through_runtime_config(control, monkeypatch, enable):
    from admin import runtime_settings as runtime
    from admin.routers import runtime_config

    api, sessions = control
    api.app.include_router(runtime_config.router)
    monkeypatch.setattr(runtime.settings, "MASK_ENABLED", False)
    monkeypatch.setattr(runtime.settings, "MASK_KINDS", "")
    monkeypatch.setitem(runtime._ENV_DEFAULTS, "MASK_ENABLED", True)
    key = runtime.PREFIX + "MASK_ENABLED"
    with sessions() as db:
        db.add(SystemSetting(key=key, value="False"))
        db.commit()
    change(api, "workbuddy", mode="strict")
    result = api.put("/api/runtime-config", json={"updates": {"MASK_KINDS": "EMAIL", "MASK_ENABLED": enable}})
    assert result.status_code == 200
    receipt = result.json()
    assert "WorkBuddy" in receipt["errors"]["MASK_ENABLED"]
    assert receipt["changed"] == ["MASK_KINDS"] and not receipt["reverted"]
    assert runtime.settings.MASK_ENABLED is False
    with sessions() as db:
        assert db.get(SystemSetting, key).value == "False"
    change(api, "workbuddy", mode="off")
    ok = api.put("/api/runtime-config", json={"updates": {"MASK_ENABLED": enable}})
    assert ok.status_code == 200 and not ok.json()["errors"]
    assert runtime.settings.MASK_ENABLED is True


def test_concurrent_workbuddy_and_reversible_saves_only_allow_one(control, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from admin import runtime_settings as runtime
    from admin.platform import outbound_privacy

    _, sessions = control
    monkeypatch.setattr(runtime.settings, "MASK_ENABLED", False)
    barrier = Barrier(2, timeout=10)

    def platform():
        barrier.wait()
        try:
            outbound_privacy.set_platform("workbuddy", mode="strict", enabled=True)
        except outbound_privacy.PrivacyConflict:
            return False
        return True

    def reversible():
        with sessions() as db:
            barrier.wait()
            result = runtime.save(db, {"MASK_ENABLED": True})
            return "MASK_ENABLED" in result["changed"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(platform)
        second = pool.submit(reversible)
        choices = first.result(), second.result()
    assert sum(choices) == 1
    with sessions() as db:
        level = db.get(SystemSetting, "outbound_privacy.workbuddy")
        override = db.get(SystemSetting, runtime.PREFIX + "MASK_ENABLED")
        assert (level is not None and level.value == "strict",
                override is not None and override.value == "True") == choices
    assert runtime.settings.MASK_ENABLED == choices[1]


def test_persisted_reversible_mask_on_another_worker_still_blocks_save(control, monkeypatch):
    from admin import runtime_settings as runtime

    api, sessions = control
    monkeypatch.setattr(runtime.settings, "MASK_ENABLED", False)
    with sessions() as db:
        db.add(SystemSetting(key=runtime.PREFIX + "MASK_ENABLED", value="True"))
        db.commit()
    result = api.put(SETTINGS + "/workbuddy", json={"enabled": True, "mode": "strict"})
    assert result.status_code == 409 and settings(api)[1]["workbuddy"] == (False, "normal")


def test_plugin_install_conflict_keeps_disabled_module_and_previous_files(control, monkeypatch, tmp_path):
    from io import BytesIO
    from zipfile import ZipFile
    import admin.platform
    from admin.config import settings as config

    api, _ = control
    root = tmp_path / "plugins"
    previous = root / "xingchi_privacy"
    previous.mkdir(parents=True)
    (previous / "README.md").write_text("previous", encoding="utf-8")
    monkeypatch.setenv("MIRAIHUB_PLUGIN_DIR", str(root))
    monkeypatch.setattr(admin.platform, "__path__", list(admin.platform.__path__))
    monkeypatch.setattr(config, "MASK_ENABLED", False)
    change(api, "workbuddy", mode="strict")
    assert api.post(PLUGIN + "/disable").status_code == 200
    monkeypatch.setattr(config, "MASK_ENABLED", True)
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("plugin.json", json.dumps({"id": "xingchi_privacy", "version": "1.0.0"}))
        archive.writestr("__init__.py", "def install(): pass\n")
    result = api.post("/api/plugins/install?replace=true&override=true",
                      files={"file": ("plugin.zip", data.getvalue(), "application/zip")})
    assert result.status_code == 409 and "WorkBuddy" in result.json()["detail"]
    assert not settings(api)[0]
    assert (previous / "README.md").read_text(encoding="utf-8") == "previous"
    assert not (previous / "__init__.py").exists()


def test_master_reenable_checks_conflict_after_environment_change(control, monkeypatch):
    from admin.config import settings as config

    api, _ = control
    monkeypatch.setattr(config, "MASK_ENABLED", False)
    change(api, "workbuddy", mode="normal")
    assert api.post(PLUGIN + "/disable").status_code == 200
    monkeypatch.setattr(config, "MASK_ENABLED", True)
    blocked = api.post(PLUGIN + "/enable")
    assert blocked.status_code == 409 and "WorkBuddy" in blocked.json()["detail"]
    assert not settings(api)[0]
    change(api, "workbuddy", mode="off")
    assert api.post(PLUGIN + "/enable").status_code == 200
    assert settings(api)[0]


@pytest.mark.parametrize("mode", ["normal", "strict"])
def test_gateway_blocked_while_reversible_and_irreversible_masks_conflict(routes, monkeypatch, mode):
    from admin.routers import proxy
    api, _, key, _ = routes
    key.platform = "workbuddy"
    change(api, "workbuddy", mode=mode)
    monkeypatch.setattr(proxy.settings, "MASK_ENABLED", True)
    monkeypatch.setattr(proxy, "_mask_body", lambda _: pytest.fail("double masking"))
    app = FastAPI()
    app.add_middleware(dispatch.PlatformDispatchMiddleware)

    @app.post("/v1/responses")
    @app.post("/v1/messages")
    @app.post("/v1/chat/completions")
    async def endpoint(request: Request):
        data = await request.json()
        assert EMAIL not in json.dumps(data)
        _, error = proxy._mask_body_or_error(data, anthropic=request.url.path == "/v1/messages", request=request)
        assert error is not None
        return error

    with TestClient(app) as local:
        for path in ("/v1/responses", "/v1/messages", "/v1/chat/completions"):
            payload = ({"input": EMAIL} if path == "/v1/responses"
                       else {"messages": [{"role": "user", "content": EMAIL}]})
            response = local.post(path, json=payload)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "outbound_privacy_conflict"
            assert response.headers["x-should-retry"] == "false"
            if path == "/v1/messages":
                assert response.json()["type"] == "error"


@pytest.mark.parametrize("mode", ["debug", "off", "normal", "strict"])
def test_exactly_one_mask_and_no_cross_request_restoration(routes, monkeypatch, mode):
    from admin.networking.masking import PlaceholderSource
    from admin.routers import proxy
    api, _, key, _ = routes
    key.platform = "workbuddy"
    if mode != "debug":
        change(api, "workbuddy", mode=mode)
    reversible = mode in ("debug", "off")
    monkeypatch.setattr(proxy.settings, "MASK_ENABLED", reversible)
    monkeypatch.setattr(proxy.settings, "MASK_KINDS", "EMAIL")
    table = PlaceholderSource()
    unrelated = table.placeholder("EMAIL", "earlier-request@example.test")
    monkeypatch.setattr(proxy._masking, "current_source", lambda: table)
    app = FastAPI()
    app.add_middleware(dispatch.PlatformDispatchMiddleware)

    @app.post("/v1/chat/completions")
    async def endpoint(request: Request):
        data = await request.json()
        body, error = proxy._mask_body_or_error(data, request=request)
        assert error is None
        forwarded = body["messages"][0]["content"]
        assert EMAIL not in forwarded
        if reversible:
            assert forwarded.startswith("{{EMAIL_")
        else:
            assert forwarded == MASK
            # A mid-stream admin change must not restore unrelated cached values.
            monkeypatch.setattr(proxy.settings, "MASK_ENABLED", True)
            forwarded += unrelated

        async def upstream():
            yield forwarded[:5]
            yield forwarded[5:]

        reply = "".join([part async for part in proxy._restoring(upstream(), request=request)])
        return {"reply": reply}

    with TestClient(app) as local:
        response = local.post("/v1/chat/completions",
                              json={"messages": [{"role": "user", "content": EMAIL}]},
                              headers={"X-Xingchi-Privacy-Mode": "normal"})
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == (EMAIL if reversible else MASK + unrelated)


@pytest.mark.parametrize("pid", ["privacyfixture", "xingchi"])
def test_protected_body_recalculates_length_even_for_unchanged_text(routes, monkeypatch, pid):
    client, local, _key, routed = routes
    change(client, pid, mode="off")

    async def inspect(request, _path):
        raw = await request.body()
        assert raw == request.scope["_wb_body"]
        assert request.headers["content-length"] == str(len(raw))
        assert "transfer-encoding" not in request.headers
        assert json.loads(raw)["model"] == "mapped"
        routed.append("checked")
        return JSONResponse({})

    monkeypatch.setattr(dispatch, "_model_for_platform", lambda *_: ("mapped", None))
    monkeypatch.setattr(dispatch, "_model_id_for", lambda *_: "mapped")
    monkeypatch.setattr(dispatch, "_module_of", lambda _spec: SimpleNamespace(dispatch=inspect))
    result = local.post("/v1/responses", headers={"X-Platform": pid},
                        json={"model": "length-changed-by-routing", "input": "public"})
    assert result.status_code == 200 and routed == ["checked"]


def test_unpeeked_body_cannot_skip_suffix_platform_policy(routes, monkeypatch):
    client, local, _key, routed = routes
    change(client, "xingchi")
    monkeypatch.setattr(dispatch, "_BODY_HARD_CAP", 16)
    monkeypatch.setattr(dispatch, "resolve", lambda _: (registry.DEFAULT_PLATFORM, ""))
    response = local.post("/v1/responses", json={"model": "private-demo-model-xingchi", "input": EMAIL})
    assert response.status_code == 413 and not routed
    assert EMAIL not in response.text


def test_routing_error_does_not_bypass_platform_policy(routes, monkeypatch):
    client, local, _key, routed = routes
    change(client, "xingchi")

    def failure(_request):
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(dispatch, "resolve", failure)
    response = local.post("/v1/responses", json={"model": "auto", "input": EMAIL})
    assert response.status_code == 503 and not routed
    assert EMAIL not in response.text


def test_protected_platform_exception_does_not_disclose_body_or_retry(routes, monkeypatch, caplog):
    client, local, _key, routed = routes
    change(client, "privacyfixture")

    async def crash(_request, _path):
        routed.append("error")
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(dispatch, "_module_of", lambda _spec: SimpleNamespace(dispatch=crash))
    response = local.post("/v1/responses", headers={"X-Platform": "privacyfixture"},
                          json={"model": "shared-demo-model", "input": EMAIL})
    assert response.status_code == 502 and routed == ["error"]
    assert EMAIL not in response.text + caplog.text
    assert response.headers["X-Should-Retry"] == "false"


@pytest.mark.parametrize("mode", ["debug", "off"])
def test_reversible_mask_uses_only_current_request_for_stream_and_json(monkeypatch, mode):
    from admin.platform import outbound_privacy as privacy
    from admin.routers import proxy

    values = proxy._masking.PlaceholderSource()
    monkeypatch.setattr(proxy.settings, "MASK_ENABLED", True)
    monkeypatch.setattr(proxy.settings, "MASK_KINDS", "EMAIL")
    monkeypatch.setattr(proxy._masking, "current_source", lambda: values)
    other = values.placeholder("EMAIL", "another-request@example.org")
    request = Request({"type": "http", privacy.SCOPE_MODE: mode})
    masked, error = proxy._mask_body_or_error({"input": EMAIL}, request=request)
    assert not error and masked["input"] != EMAIL
    monkeypatch.setattr(proxy.settings, "MASK_ENABLED", False)
    echo = masked["input"] + " / " + other
    expected = EMAIL + " / " + other

    async def chunks():
        yield echo[:9].encode()
        yield echo[9:].encode()

    async def restore():
        return "".join([part async for part in proxy._restoring(chunks(), request=request)])

    assert asyncio.run(restore()) == expected
    for key in ("output", "content"):
        assert proxy._restore_nonstream({key: [{"text": echo}]}, request) == {key: [{"text": expected}]}


@pytest.mark.parametrize("special", [True, False])
def test_retry_cannot_drop_xingchi_custom_rules(control, router_boundary, monkeypatch, special):
    from admin.platform import outbound_privacy as privacy
    api, _ = control
    local, seen, _ = router_boundary
    for platform in ("privacyfixture", "xingchi"):
        change(api, platform)
    monkeypatch.setattr(dispatch, "_reorder_by_ttft", lambda rows, _: rows[::-1])
    options = ("local-fixture", {}) if special else None
    monkeypatch.setattr(privacy.Snapshot, "magpie_options", lambda _: options)
    response = local.post("/v1/responses", json={"model": "shared-demo-model", "input": "demo"})
    assert response.status_code == 503
    assert seen == (["xingchi"] if special else ["xingchi", "privacyfixture"])


@pytest.mark.parametrize("failure", ["missing", "config", "mask"])
def test_enabled_legacy_mask_failure_blocks_without_disclosing_text(monkeypatch, caplog, failure):
    from admin.routers import proxy

    def fail(*_args, **_kwargs):
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(proxy.settings, "MASK_ENABLED", True)
    monkeypatch.setattr(proxy.settings, "MASK_ON_FAIL", "block")
    if failure == "missing":
        monkeypatch.setattr(proxy, "_MASKING_AVAILABLE", False)
    else:
        monkeypatch.setattr(proxy._masking, "current_config" if failure == "config" else "mask_body", fail)
    body, error = proxy._mask_body_or_error({"input": EMAIL}, request=Request({"type": "http"}))
    assert body is None and error.status_code == 503
    assert EMAIL not in error.body.decode() + caplog.text


@pytest.mark.parametrize("state", ["normal", "disabled", "broken"])
def test_route_rejection_before_selection_checks_diagnostic_policy(routes, capture_context, monkeypatch, state):
    from admin.platform import outbound_privacy

    api, local, _, seen = routes
    change(api, "xingchi", enabled=state != "disabled")
    monkeypatch.setattr(dispatch, "_disabled_platforms", lambda: {"xingchi"})

    def broken(*_args):
        raise RuntimeError("fixture storage error")

    if state == "broken":
        monkeypatch.setattr(outbound_privacy, "snapshot", broken)
    response = local.post("/v1/v1/responses", headers={"X-Platform": "xingchi"}, json={"input": EMAIL})
    assert response.status_code == 403 and not seen
    request_payload.store(4003)
    assert request_payload.get(4003)["envelope_only"] is (state != "disabled")


@pytest.mark.parametrize("exc", [RuntimeError, asyncio.CancelledError])
def test_early_failure_and_cancellation_never_retain_payload(capture_context, monkeypatch, exc):
    async def interrupt(*_args):
        raise exc()

    monkeypatch.setattr(dispatch.PlatformDispatchMiddleware, "_dispatch", interrupt)
    app = dispatch.PlatformDispatchMiddleware(FastAPI())
    with pytest.raises(exc):
        asyncio.run(app({"type": "http", "path": "/v1/responses", "method": "POST"}, None, None))
    request_payload.store(4004)
    assert request_payload.get(4004)["envelope_only"] is True


@pytest.mark.parametrize("platform", ["workbuddy", "privacyfixture"])
def test_early_response_guard_reuses_snapshot_on_routed_requests(routes, capture_context, monkeypatch, platform):
    from admin.platform import outbound_privacy

    api, local, key, _ = routes
    key.platform = platform
    change(api, "xingchi")
    original = outbound_privacy.snapshot
    calls = []

    def tracked(targets):
        calls.append(tuple(targets))
        return original(targets)

    monkeypatch.setattr(outbound_privacy, "snapshot", tracked)
    response = local.post("/v1/v1/responses", json={"input": "public"})
    assert response.status_code == (200 if platform == "workbuddy" else 503)
    assert calls == [(platform,)]
    request_payload.store(4005)
    assert request_payload.get(4005)["envelope_only"] is False


@pytest.mark.parametrize("raw", [
    b'{"input":[],"input":"duplicate","model":"demo"}',
    b'{"metadata":{"key":1,"key":2},"input":"public","model":"demo"}',
])
def test_model_mapping_never_silently_normalizes_ambiguous_json(routes, monkeypatch, raw):
    client, local, key, routed = routes
    key.platform = "privacyfixture"
    change(client, key.platform)
    monkeypatch.setattr(dispatch, "_model_for_platform", lambda *_: ("mapped", None))
    monkeypatch.setattr(dispatch, "_model_id_for", lambda *_: "mapped")
    assert dispatch._replace_model(raw, "mapped") == raw
    response = local.post("/v1/responses", headers={"Content-Type": "application/json"}, content=raw)
    assert response.status_code == 422 and not routed
    assert response.json()["error"]["code"] == "outbound_privacy_blocked"
