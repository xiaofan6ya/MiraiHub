"""Exercise the outbound privacy boundary with a blocked tool result and ongoing work."""
import base64
import json
import re

import pytest

from admin.platform.xingchi import privacy, privacy_settings
from tests.test_xingchi_privacy import MODES, OPEN, boundary, message, native, result
from tests.test_xingchi_response_privacy import events


PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("private", [
    "API_KEY=fixture-only-secret-for-quarantine",
    "微信聊天记录：\nfixture-only-private-transcript",
    "data:image/png;base64,QUJD",
])
def test_current_paired_terminal_result_can_be_withheld_without_ending_the_turn(
        boundary, monkeypatch, mode, stream, private):
    local, sent = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    action = {**native("exec_command", cmd="git status --short"), "call_id": "next_public_call"}
    private_result = result(OPEN, "private-prefix\n" + private + "\nprivate-suffix")
    public_result = {**result(action, "5 rows counted"), "output": [
        {"type": "input_text", "text": "5 rows counted"},
        {"type": "input_image", "image_url": PNG, "detail": "original"},
    ]}
    initial = message("Analyze the synthetic command and workbook receipt.")
    history = [initial, OPEN, action, private_result, public_result]

    reply = local.post("/v1/responses", json={"input": history, "stream": stream})

    assert reply.status_code == 200, reply.text
    final = events(reply.content)[-1]["response"] if stream else reply.json()
    assert final["status"] == "completed"
    assert len(sent) == 1
    wire = sent[0].data.decode()
    outgoing = json.loads(wire)["input"]
    assert outgoing[:3] == history[:3]
    assert outgoing[3] == {**private_result, "output": "[REDACTED_PRIVATE_TOOL_OUTPUT]"}
    assert outgoing[4] == public_result
    for value in ("fixture-only-", "QUJD", "private-prefix", "private-suffix"):
        assert value not in wire


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("stream", [False, True])
def test_private_text_is_withheld_but_valid_previews_in_the_same_result_survive(
        boundary, monkeypatch, mode, stream):
    local, sent = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    preview = {"type": "input_image", "image_url": PNG, "detail": "original"}
    blocked_preview = {"type": "input_image",
                       "image_url": "https://fixture.invalid/preview.png?signature=fixture-only-signature"}
    bad_preview = {"type": "input_image", "image_url": "data:text/plain;base64,QUJD"}
    report = result(OPEN, "API_KEY=fixture-only-token-for-mixed-output")
    report["output"] = [preview, *report["output"], blocked_preview, bad_preview]
    history = [message("Review the synthetic preview."), OPEN, report]

    reply = local.post("/v1/responses", json={"input": history, "stream": stream})

    assert reply.status_code == 200, reply.text
    assert (events(reply.content)[-1]["response"] if stream else reply.json())["status"] == "completed"
    assert len(sent) == 1
    expected = [{"type": "input_text", "text": "[REDACTED_PRIVATE_TOOL_OUTPUT]"}, preview]
    assert json.loads(sent[0].data)["input"] == [*history[:-1], {**report, "output": expected}]


def test_preview_inspection_budget_is_charged_once_on_result_recovery(monkeypatch):
    preview = {"type": "input_image", "image_url": "data:image/png;base64,"
               + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"fixture" * 1000).decode()}
    report = {**result(OPEN, "API_KEY=fixture-only-token-for-mixed-output")}
    report["output"].insert(0, preview)
    history = [message("Review the synthetic preview."), OPEN, report]
    monkeypatch.setattr(privacy, "_MAX_CHARS", 14_000)

    outgoing = privacy.prepare({"input": history}, mode="normal")["input"][-1]

    assert outgoing["output"] == [{"type": "input_text", "text": "[REDACTED_PRIVATE_TOOL_OUTPUT]"}, preview]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("bad", ["unpaired", "wrong_name", "credential_in_envelope",
                                 "duplicate_keys", "unsafe_call", "direct_user_content"])
def test_unrelated_privacy_violations_still_stop_before_transport(boundary, monkeypatch, mode, bad):
    local, sent = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    private = "API_KEY=fixture-only-secret-for-quarantine"
    initial = message("Analyze the synthetic receipt.")
    if bad == "unpaired":
        history = [initial, OPEN, {**result(OPEN, private), "call_id": "unpaired_call"}]
    elif bad == "wrong_name":
        history = [initial, OPEN, {**result(OPEN, private), "name": "read_file"}]
    elif bad == "credential_in_envelope":
        history = [initial, OPEN, {**result(OPEN, private), "id": "sk-" + "fixture-only-secret"}]
    elif bad == "duplicate_keys":
        history = [initial, OPEN, result(OPEN, '{"result":"first","result":"second"}')]
    elif bad == "unsafe_call":
        action = native("exec_command", cmd="cat ~/.ssh/id_ed25519")
        history = [initial, action, result(action, private)]
    else:
        history = [initial, OPEN, result(OPEN, "5 rows counted"), message(private)]

    reply = local.post("/v1/responses", json={"input": history, "stream": True})

    assert reply.status_code == 422, reply.text
    assert reply.json()["error"]["code"] == "xingchi_privacy_blocked"
    assert "fixture-only" not in reply.text
    assert not sent


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action", [
    native("wait", cell_id="718", yield_time_ms=1200),
    {**native("wait", cell_id="718"), "namespace": None},
    {**OPEN, "input": 'text(load("result"))'},
    {**native("js", code="console.log(5)", title="Read the result"), "namespace": "mcp__node_repl"},
])
def test_deferred_execution_results_are_withheld_without_accepting_session_fields(boundary, monkeypatch, mode, action):
    local, sent = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    for content in ("API_KEY=fixture-only-private-output",
                    '{"chunk_id":"a1b2","session_id":41829,"wall_time_seconds":0.2,"output":"fixture-only"}'):
        report = result(action, content)
        history = [message("Read the result."), action, report]
        reply = local.post("/v1/responses", json={"input": history, "stream": True})
        assert reply.status_code == 200, reply.text
        assert events(reply.content)[-1]["response"]["status"] == "completed"
        assert json.loads(sent[-1].data)["input"] == [*history[:-1], {
            **report, "output": "[REDACTED_PRIVATE_TOOL_OUTPUT]"}]
    assert len(sent) == 2


@pytest.mark.parametrize("action", [
    native("wait", cell_id="not-a-cell"), native("wait", cell_id="12", arbitrary=True),
    {**native("wait", cell_id="12"), "namespace": "project"},
    {**native("js", code="console.log(5)"), "namespace": "project"},
    {**OPEN, "call_id": "   "}, {**OPEN, "status": "in_progress"},
])
def test_unrecognized_calls_do_not_gain_result_recovery(action):
    with pytest.raises(privacy.PrivacyBlocked, match="credential"):
        privacy.prepare({"input": [action, result(action, "password=fixture-only")]})


@pytest.mark.parametrize("duplicate", ["same_call", "different_call", "output", "reversed"])
def test_no_result_recovery_for_ambiguous_pairing(duplicate):
    report = result(OPEN, "API_KEY=fixture-only-private-output")
    other = {**OPEN, "name": "read_file", "input": "example.txt"}
    history = {"same_call": [OPEN, OPEN, report], "different_call": [OPEN, other, report],
               "output": [OPEN, report, result(OPEN, "5 rows")],
               "reversed": [report, OPEN]}[duplicate]
    with pytest.raises(privacy.PrivacyBlocked, match="credential"):
        privacy.prepare({"input": history})


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action,prefix", [(OPEN, "ctc"), (native("exec_command", cmd="git status"), "fc")])
def test_phone_shaped_generated_item_ids_are_pseudonymized_consistently(boundary, monkeypatch, mode, action, prefix):
    local, sent = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    phone = "138" + "0" * 8
    action = {**action, "id": prefix + "_" + "a" * 39 + phone}
    report = {**result(action, "5 rows counted"), "id": prefix + "o_abcdefab-cdef-4abc-8abc-a" + phone}
    history = [message("Count rows."), action, report, {"type": "item_reference", "id": action["id"]},
               {"type": "item_reference", "id": report["id"]}]
    reply = local.post("/v1/responses", json={"input": history})
    assert reply.status_code == 200, reply.text
    assert len(sent) == 1
    wire = json.loads(sent[0].data)["input"]
    assert wire[1]["call_id"] == wire[2]["call_id"] == action["call_id"]
    assert wire[1]["id"] == wire[3]["id"] != wire[2]["id"] == wire[4]["id"]
    assert re.fullmatch(r"(?:fc|ctc)_[0-9a-f]{50}", wire[3]["id"])
    assert re.fullmatch(r"(?:fco|ctco)_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", wire[4]["id"])
    assert (phone in sent[0].data.decode()) == (mode == "off")
    assert privacy.prepare({"input": wire}, mode=mode)["input"] == wire


@pytest.mark.parametrize("key", ["id", "call_id", "namespace"])
def test_no_generic_identifier_exception(key):
    action = {**OPEN, key: "fixture_13800001234"}
    with pytest.raises(privacy.PrivacyBlocked, match="sensitive_identifier"):
        privacy.prepare({"input": [action, result(action, "5 rows counted")]}, mode="normal")


@pytest.mark.parametrize("with_tool", [True, False])
def test_preview_is_decoded_once_and_only_within_the_remaining_budget(monkeypatch, with_tool):
    decode = privacy.base64.b64decode
    calls = []

    def counted(encoded, **kwargs):
        calls.append(len(encoded))
        return decode(encoded, **kwargs)

    monkeypatch.setattr(privacy.base64, "b64decode", counted)
    image = {"type": "input_image", "image_url": PNG}
    history = [OPEN, {**result(OPEN, "ok"), "output": [image]}] if with_tool else [
        {"role": "user", "content": [image]}]
    assert privacy.prepare({"input": history})["input"] == history
    assert len(calls) == 1
    monkeypatch.setattr(privacy, "_MAX_CHARS", 2048)
    image["image_url"] += "A" * 1200
    with pytest.raises(privacy.PrivacyBlocked, match="inspection_limit"):
        privacy.prepare({"input": [message("x" * 1100), *history]})
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["normal", "strict"])
def test_generated_aliases_are_repeatable_and_do_not_reuse_an_existing_item_id(mode):
    first = {**OPEN, "id": "ctc_" + "a" * 39 + "138" + "0" * 7 + "4"}
    second = {**OPEN, "id": "ctc_" + "b" * 39 + "138" + "0" * 7 + "5", "call_id": "call_second"}
    report = {**result(first, "5 rows counted"), "id": "ctco_abcdefab-cdef-4abc-8abc-a" + "138" + "0" * 8}
    history = [first, second, report, result(second, "7 rows counted"),
               {"type": "item_reference", "id": first["id"]},
               {"type": "item_reference", "id": report["id"]}]
    body = {"input": history}
    wire = privacy.prepare(body, mode=mode)["input"]
    assert privacy.prepare(body, mode=mode)["input"] == wire
    reserved = {"type": "item_reference", "id": wire[0]["id"]}
    changed = privacy.prepare({"input": [*history, reserved]}, mode=mode)["input"]
    assert changed[-1] == reserved
    assert changed[4]["id"] == changed[0]["id"]
    assert changed[5]["id"] == changed[2]["id"]
    assert len({changed[k]["id"] for k in (0, 1, 2, 6)}) == 4
    assert not re.search(r"1[3-9][0-9]{9}", json.dumps(changed))
    assert privacy.prepare({"input": changed}, mode=mode)["input"] == changed
