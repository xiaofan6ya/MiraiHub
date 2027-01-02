"""End-to-end, offline contracts for the admin masking view and live request path."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from admin.access import secret_box
from admin.models import SystemSetting
from admin.platform import outbound_privacy as policy
from admin.platform.privacy_contract import PrivacyModuleUnavailable
from tests.test_outbound_privacy import PLUGIN, SETTINGS, control
from tests.test_xingchi_magpie import CLI, boundary, command, native, privacy_database, result, site, terminal

ROOT = PLUGIN + "/magpie"
CONFIG = ROOT + "/settings"
TRY = ROOT + "/try"
HISTORY = ROOT + "/history"
WORD = "CedarPanel8916"
CUSTOM = "demoSp_abcdefghijklmnop"
OPTIONS = {"shape": False, "words": [], "allow": [], "words_any_case": False,
           "words_whole": False, "rules": []}


@pytest.fixture
def panel(control, native, tmp_path, monkeypatch):
    monkeypatch.setenv("XINGCHI_MAGPIE_HISTORY", str(tmp_path / "activity.sqlite"))
    api, sessions = control
    policy.set_platform("xingchi", enabled=True, mode="off")
    return api, sessions


def draft(api):
    target = next(row for row in api.get(SETTINGS).json()["platforms"] if row["platform"] == "xingchi")
    assert target.get("panel") is True
    reply = api.get(CONFIG)
    assert reply.status_code == 200
    assert reply.headers["cache-control"] == "no-store"
    state = reply.json()
    assert state["master"] and len(state["kinds"]) == 33
    return {k: v for k, v in state.items() if k not in ("master", "kinds")}


def trial(api, data, text):
    body = {k: data[k] for k in ("mode", "actions", "options")}
    reply = api.post(TRY, json={**body, "text": text})
    assert reply.status_code == 200
    assert reply.headers["cache-control"] == "no-store"
    return reply.json()


def custom(api):
    data = draft(api)
    data["options"].update(words=[WORD], words_any_case=True, words_whole=True,
                           rules=[{"kind": "DEMO", "prefix": "demoSp_"}])
    return data


def test_draft_mask_restores_and_never_records_or_changes_runtime(panel, native):
    api, _ = panel
    data = custom(api)
    text = f"{WORD.lower()} {CUSTOM} aa{WORD}bb"
    out = trial(api, data, text)
    assert out["roundtrip"] and not out["blocked"] and out["restored"] == 2
    assert CUSTOM not in out["after"] and WORD.lower() not in out["after"]
    assert f"aa{WORD}bb" in out["after"]
    assert sorted(h["by"] for h in out["hits"]) == ["word", "yours"]
    assert draft(api)["options"] == OPTIONS
    assert api.get(HISTORY).json()["requests"] == 0
    assert not native._pool


def test_changes_atomic_revision_and_admin_only(panel):
    api, sessions = panel
    before = api.get(SETTINGS).json()
    data = custom(api)
    data.update(mode="normal", actions={"PASSWORD": "warn", "IP": "block"})
    data["options"]["allow"] = ["allowMeForDemo"]
    receipt = api.put(CONFIG, json=data)
    assert receipt.status_code == 200 and receipt.headers["cache-control"] == "no-store"
    assert receipt.json()["revision"] != data["revision"]
    assert receipt.json()["options"] == draft(api)["options"] == data["options"]
    after = api.get(SETTINGS).json()
    assert WORD not in str(after) and "allowMeForDemo" not in str(after)
    assert [p for p in before["platforms"] if p["platform"] != "xingchi"] == [
        p for p in after["platforms"] if p["platform"] != "xingchi"]
    assert api.put(CONFIG, json={**data, "enabled": False}).status_code == 409
    assert draft(api)["enabled"]
    with sessions() as db:
        value = db.get(SystemSetting, policy.MAGPIE_OPTIONS).value
        assert value.startswith(secret_box.MAGIC)
        assert not any(word in value for word in (WORD, "allowMeForDemo", "demoSp_"))
    current = draft(api)
    policy.set_platform("xingchi", enabled=True, mode="strict")
    assert api.put(CONFIG, json=current).status_code == 409
    assert draft(api)["options"] == data["options"]
    api.app.dependency_overrides.clear()
    for method, path in (("GET", HISTORY), ("GET", CONFIG), ("PUT", CONFIG), ("POST", TRY)):
        reply = api.request(method, path, json=data)
        assert reply.status_code in (401, 403) and WORD not in reply.text


def test_concurrent_panel_saves_keep_one_complete_revision(panel, native, monkeypatch):
    api, _ = panel
    first = custom(api)
    second = draft(api)
    second.update(enabled=False, mode="strict", actions={"IP": "block"})
    second["options"].update(allow=["OtherSyntheticTerm"])
    assert first["revision"] == second["revision"]
    check = native.check_config
    ready = Barrier(2)

    def same_revision(*args):
        check(*args)
        ready.wait(timeout=10)

    monkeypatch.setattr(native, "check_config", same_revision)
    with ThreadPoolExecutor(max_workers=2) as workers:
        replies = list(workers.map(lambda data: api.put(CONFIG, json=data), (first, second)))
    assert sorted(r.status_code for r in replies) == [200, 409]
    winner = next(r for r in replies if r.status_code == 200)
    assert winner.json() == api.get(CONFIG).json()
    expected = (first, second)[replies.index(winner)]
    assert all(winner.json()[key] == expected[key] for key in ("enabled", "mode", "actions", "options"))


@pytest.mark.parametrize("failure", ["plaintext", "wrong-purpose", "exception"])
def test_bad_encryption_never_persists_custom_values_or_changes_mode(panel, monkeypatch, failure):
    api, sessions = panel
    before = draft(api)
    data = custom(api)
    data.update(enabled=False, mode="strict")
    encrypt = secret_box.encrypt

    def broken(text, aad):
        if failure == "plaintext":
            return text
        if failure == "wrong-purpose":
            return encrypt(text, aad=secret_box.AAD_PROXY_URL)
        raise ValueError(WORD)

    monkeypatch.setattr(secret_box, "encrypt", broken)
    reply = api.put(CONFIG, json=data)
    assert reply.status_code == 503 and WORD not in reply.text
    assert draft(api) == before
    with sessions() as db:
        assert db.get(SystemSetting, policy.MAGPIE_OPTIONS) is None
        assert db.get(SystemSetting, policy.MAGPIE_ACTIONS) is None


def test_panel_rejects_duplicate_fields_and_never_echoes_input(panel):
    api, _ = panel
    initial = draft(api)
    for endpoint, method in ((CONFIG, "PUT"), (TRY, "POST")):
        raw = '{"options":{"words":["' + WORD + '"],"words":[]}}'
        reply = api.request(method, endpoint, content=raw, headers={"content-type": "application/json"})
        assert reply.status_code == 422 and WORD not in reply.text
        assert reply.headers["cache-control"] == "no-store"
    assert draft(api) == initial and api.get(HISTORY).json()["requests"] == 0


@pytest.mark.parametrize("field,value", [
    ("shape", 1), ("words", ["foo", "foo"]), ("allow", [""]),
    ("words", ["line\nbreak"]), ("allow", ["z"*129]), ("words", list(map(str, range(129)))),
    ("rules", [{"kind": "FOO", "regex": "a?"}]), ("rules", [{"kind": "FOO", "regex": "("}]),
    ("rules", [{"kind": "??", "prefix": "abc_"}]), ("rules", [{"kind": "AB", "prefix": "a"}]),
    ("rules", [{"kind": "AB", "prefix": "abc", "regex": "ddd"}]),
    ("rules", [{"kind": "AB", "prefix": "abc", "replace": "a"}]), ("unknown", True),
])
def test_invalid_options_fail_closed_and_errors_never_echo(panel, field, value):
    api, _ = panel
    before = draft(api)
    data = custom(api)
    data["options"][field] = value
    reply = api.put(CONFIG, json={**data, "enabled": False})
    assert reply.status_code == 422 and WORD not in reply.text and "demoSp" not in reply.text
    assert draft(api) == before


def test_bad_settings_and_history_do_not_weaken_the_other_platforms(panel, monkeypatch):
    api, sessions = panel
    with sessions() as db:
        db.add(SystemSetting(key=policy.MAGPIE_OPTIONS, value=json.dumps(OPTIONS)))
        db.commit()
    assert api.get(CONFIG).status_code == 503
    with pytest.raises(PrivacyModuleUnavailable):
        policy.xingchi_policy()
    assert policy.set_platform("workbuddy", enabled=True, mode="off")["enabled"]
    assert policy.snapshot(("workbuddy",)).magpie_options() is None
    monkeypatch.delenv("XINGCHI_MAGPIE_HISTORY")
    assert api.get(HISTORY).status_code == 503


@pytest.mark.parametrize("stream", [False, True])
def test_live_traffic_observed_once_and_reversible_without_values(panel, site, stream):
    api, _ = panel
    data = custom(api)
    assert api.put(CONFIG, json=data).status_code == 200
    text = f"{WORD} {CUSTOM}"
    site.stream = lambda body: terminal([command(body["input"][0]["content"][0]["text"])])
    reply = site.post({"input": text, "tools": [CLI], "stream": stream})
    assert result(reply, stream)["output"] == [command(text)]
    assert WORD not in json.dumps(site.sent) and CUSTOM not in json.dumps(site.sent)
    response = api.get(HISTORY, params={"days": 30})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert all(word not in response.text for word in (WORD, CUSTOM, "demoSp", "DEMO", "{{"))
    page = response.json()
    assert page["days"] == 30 and page["requests"] == 1 and page["masked"] == 2
    assert page["restored"] >= 2 and page["unresolved"] == 0
    assert {x["kind"] for x in page["groups"]} == {"TERM", "CUSTOM"}
    assert page["records"][0]["result"] == "finished"
    assert api.get(HISTORY, params={"days": 5}).status_code == 422
    assert api.get(HISTORY, params={"kind": "bad-text"}).status_code == 422


@pytest.mark.parametrize("act", ["warn", "block", "mask"])
def test_trial_and_real_action_agree(panel, site, act):
    api, _ = panel
    # Magpie excludes reserved documentation domains.
    sample = "contact: demo" + "@magpie-sample.org"
    data = custom(api)
    data.update(mode="normal", actions={} if act == "mask" else {"EMAIL": act})
    assert api.put(CONFIG, json=data).status_code == 200
    out = trial(api, data, sample)
    assert out["blocked"] == (act == "block") and out["hits"][0]["action"] == act
    assert bool(out["after"]) == (act != "block")
    reply = site.post({"input": sample})
    if act == "block":
        assert reply.status_code == 400 and not site.sent
    else:
        assert reply.status_code == 200
        forwarded = site.sent[0]["input"][0]["content"][0]["text"]
        if act == "warn":
            assert forwarded == out["after"] == sample
        else:
            assert sample not in forwarded and sample not in out["after"]
    page = api.get(HISTORY).json()
    assert page["requests"] == 1 and page["groups"][0]["action"] == act
    assert page["blocked"] == int(act == "block") and sample not in str(page)


def test_try_length_json_and_revision_errors_do_not_disclose_input(panel):
    api, _ = panel
    data = custom(api)
    args = {k:data[k] for k in ("options", "mode", "actions")}
    for text in ("", "a" * 8193, [WORD], 1234):
        response = api.post(TRY, json={**args, "text": text})
        assert response.status_code == 422 and WORD not in response.text
    for raw, code in ((b"{", 422), (b"x" * (512 * 1024 + 1), 413)):
        assert api.post(TRY, content=raw, headers={"content-type": "application/json"}).status_code == code
    assert api.put(CONFIG, json={**data, "revision": "bad"}).status_code == 422
    for endpoint in (CONFIG, TRY):
        assert api.post(endpoint, content=WORD).status_code in (405, 415)


def test_only_valid_config_is_reused_across_requests(panel, site, native):
    api, _ = panel
    data = custom(api)
    assert api.put(CONFIG, json=data).status_code == 200
    assert site.post({"input": CUSTOM}).status_code == 200
    assert CUSTOM not in str(site.sent[-1])
    updated = draft(api)
    # Allow applies to full custom matches, but explicitly masked words always win.
    updated["options"].update(allow=[CUSTOM, WORD])
    assert api.put(CONFIG, json=updated).status_code == 200
    assert site.post({"input": CUSTOM}).status_code == 200
    assert CUSTOM in str(site.sent[-1])
    assert WORD not in trial(api, updated, WORD)["after"]
    assert api.get(HISTORY).json()["requests"] == 1
    assert len(native._pool) == 2


def test_missing_history_store_does_not_break_forwarding(panel, site, monkeypatch):
    api, _ = panel
    monkeypatch.setenv("XINGCHI_MAGPIE_HISTORY", "relative")
    assert api.put(CONFIG, json=custom(api)).status_code == 200
    assert site.post({"input": WORD}).status_code == 200
    assert WORD not in str(site.sent[-1])
    assert api.get(HISTORY).status_code == 503


@pytest.mark.parametrize("wire", ["json", "sse", "tail"])
@pytest.mark.parametrize("status", ["completed", "incomplete", "failed", "cancelled"])
def test_history_requires_valid_completed_terminal(panel, site, wire, status):
    api, _ = panel
    assert api.put(CONFIG, json=custom(api)).status_code == 200
    response = {"id": "fixture", "status": status, "output": []}
    if status == "failed":
        response["error"] = {"type": "server_error", "code": "server_error", "message": "fixture"}
    elif status == "incomplete":
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    if wire == "json":
        raw = json.dumps(response).encode()
    else:
        event = {"type": "response." + status, "response": response}
        raw = b"data: " + json.dumps(event).encode() + (b"\n\n" if wire == "sse" else b"")
    site.stream = lambda _: raw
    site.post({"input": WORD, "stream": True})
    page = api.get(HISTORY).json()
    assert [item["result"] for item in page["records"]] == [
        "finished" if status == "completed" else "closed"
    ]


@pytest.mark.parametrize("raw", [b"", b"{}", b'{"output":[], "status":"missing"}'])
def test_history_rejected_body_cannot_report_finished(panel, site, raw):
    api, _ = panel
    assert api.put(CONFIG, json=custom(api)).status_code == 200
    site.stream = lambda _: raw
    site.post({"input": WORD, "stream": True})
    assert [r["result"] for r in api.get(HISTORY).json()["records"]] == ["closed"]


def test_interrupted_native_stream_keeps_processed_counts_and_discards_tail(panel, native):
    import io
    from admin.platform.xingchi.response_privacy import TextResponse
    api, _ = panel
    assert api.put(CONFIG, json=custom(api)).status_code == 200
    mode, (binary, actions, options) = policy.xingchi_policy()
    call, wire = native.Turn(binary, b"fixture", mode, actions, options).prepare({"input": WORD})
    event = {"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
             "delta": wire["input"] + " done"}
    chunk = b"data: " + json.dumps(event).encode() + b"\n\n"
    body = TextResponse(io.BytesIO(chunk + chunk[:-5]), wire, responses_stream=True, native_writer=call)
    assert WORD.encode() in body.read1(1024)
    body.close()
    body.close()
    assert call.worker.active == 0
    page = api.get(HISTORY).json()
    assert [r["result"] for r in page["records"]] == ["closed"]
    assert page["restored"] == 1


def test_custom_policy_needs_capable_binary_even_when_history_disabled(panel, native, site, monkeypatch):
    api, _ = panel
    assert api.put(CONFIG, json=custom(api)).status_code == 200
    monkeypatch.delenv("XINGCHI_MAGPIE_HISTORY")
    original = native._Worker.exchange
    observed = []

    def previous_version(self, op, *args):
        observed.append(op)
        if op in (b"T", b"D", b"V"):
            raise PrivacyModuleUnavailable()
        return original(self, op, *args)

    monkeypatch.setattr(native._Worker, "exchange", previous_version)
    reply = site.post({"input": WORD})
    assert reply.status_code == 503 and not site.sent
    assert observed[0] == b"T"


def test_settings_require_engine_once_custom_options_exist(panel, site, monkeypatch):
    api, _ = panel
    assert api.put(CONFIG, json=custom(api)).status_code == 200
    monkeypatch.delenv("XINGCHI_MAGPIE_BIN")
    assert api.get(SETTINGS).json()["available"] is False
    assert api.get(CONFIG).status_code == 503
    with pytest.raises(PrivacyModuleUnavailable):
        policy.snapshot(("xingchi",)).magpie_options()
    reply = site.post({"input": WORD})
    assert reply.status_code == 503 and not site.sent
    assert policy.set_platform("workbuddy", enabled=True, mode="off")["enabled"]


def test_first_save_of_unchanged_policy_keeps_stateful_history(panel, site):
    api, _ = panel
    site.stream = lambda _: terminal([command("read project notes")])
    original = result(site.post({"input": "Inspect notes", "tools": [CLI]}), False)
    assert api.put(CONFIG, json=draft(api)).status_code == 200
    site.stream = lambda _: terminal([])
    reply = site.post({"previous_response_id": original["id"], "tools": [CLI], "input": [
        {"type": "function_call_output", "call_id": "call_demo", "output": "notes available"}]})
    assert reply.status_code == 200 and len(site.sent) == 2


def test_preview_identifies_password_action_when_host_also_matches(panel):
    api, _ = panel
    data = draft(api)
    data.update(mode="normal", actions={"PASSWORD": "warn"})
    data["options"]["words"] = ["localhost"]
    assert api.put(CONFIG, json=data).status_code == 200
    sample = api.get(PLUGIN + "/preview/xingchi").json()
    assert sample["credential_action"] == "warn" and not sample["tool_restored"]
