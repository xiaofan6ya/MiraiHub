"""Keep non-sensitive test evidence, with no secrets, tool edits or false success."""
from copy import deepcopy
import json

import pytest

from admin.platform.xingchi import privacy, privacy_settings
from tests.test_xingchi_privacy import MODES, OPEN, boundary, message, native, result


TEXT = ('Chunk ID: abc123\nWall time: 0.1250 seconds\nProcess exited with code 0\n'
        'Original token count: 113\nOutput:\nprivate-result')
HIDDEN = "[REDACTED_PRIVATE_TOOL_OUTPUT]"
KEY = "DEMO_API_KEY=fixture-credential-for-test"
STATS = "2 failed, 18 passed, 3 skipped in 1.72s"
REPORT = "\n".join(["private context", KEY, "fixture-credential-for-test", STATS, "more private lines"])


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("stream", [False, True])
def test_recognized_terminal_keeps_only_structural_status_and_test_summary(boundary, monkeypatch, mode, stream):
    local, sent = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    call = native("exec_command", cmd="python -m pytest -q")
    header = TEXT.partition("private-result")[0].replace("code 0", "code 1")
    response = {**result(call, ""), "output": header + REPORT}
    history = [message("Check the tests"), call, response, message("What failed?")]
    original = deepcopy(history)
    reply = local.post("/v1/responses", json={"input": history, "stream": stream})
    assert reply.status_code == 200 and len(sent) == 1
    items = json.loads(sent[0].data)["input"]
    assert items[2]["output"] == header + HIDDEN + "\n" + STATS
    assert history == original and items[1] == call and items[-1] == history[-1]
    assert all(marker not in str(items) for marker in ("fixture-credential", "private context", "more private lines"))
    assert privacy.prepare({"input": items}, mode=mode)["input"] == items


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("active", [False, True])
def test_structured_terminal_receipts_keep_valid_handle_or_exit_code_without_sensitive_output(mode, active):
    receipt = {"chunk_id": "abc123", "wall_time_seconds": 0.1, "output": REPORT, "original_token_count": 177}
    if active:
        receipt["session_id"] = 17781
    else:
        receipt["exit_code"] = 1
    rows = [OPEN, result(OPEN, json.dumps(receipt))]
    out = privacy.prepare({"input": rows}, mode=mode)["input"]
    assert out[0] == OPEN
    filtered = json.loads(out[1]["output"][0]["text"])
    assert filtered == {**receipt, "output": HIDDEN + "\n" + STATS}
    assert "fixture-credential" not in str(out)
    assert privacy.prepare({"input": out}, mode=mode)["input"] == out


@pytest.mark.parametrize("line", [
    "-----BEGIN PRIVATE KEY-----\nfixture-credential-for-test",
    "微信聊天记录：\n测试联系人与文字", "data:image/png;base64,QUJD",
    KEY + "\n10 passed in 0.1s (private)", KEY + "\n1 passed in 0.1s\n-----BEGIN PRIVATE KEY-----",
    KEY + "\n1 passed in 0.1s\n2 failed in 1.0s",
    KEY + "\n12345678901 passed in 1s", '{"password":"fixture-credential-for-test"}',
])
def test_other_sensitive_output_does_not_gain_an_exception(line):
    rows = [OPEN, result(OPEN, line)]
    assert privacy.prepare({"input": rows}, mode="off")["input"][1]["output"] == HIDDEN


@pytest.mark.parametrize("bad", [
    {"exit_code": True}, {"exit_code": 0, "session_id": 123},
    {"session_id": "fake-handle"}, {"session_id": 0}, {"session_id": 88888, "extra": 1},
    {"session_id": 88888, "chunk_id": "not-a-chunk"}, {"session_id": 88888, "wall_time_seconds": -1},
])
def test_invalid_runner_envelopes_do_not_get_a_partial_approval(bad):
    receipt = {"chunk_id": "abc123", "wall_time_seconds": 0.1, "output": REPORT, **bad}
    rows = [OPEN, result(OPEN, json.dumps(receipt))]
    assert privacy.prepare({"input": rows}, mode="off")["input"][1]["output"] == HIDDEN


@pytest.mark.parametrize("line", [REPORT, TEXT + REPORT, KEY + "\n19 passed in 2.66s"])
def test_only_eligible_paired_terminal_results_can_recover_summary(line):
    for rows in ([message(line)], [result(OPEN, line)], [OPEN, {**result(OPEN, line), "call_id": "wrong"}]):
        with pytest.raises(privacy.PrivacyBlocked):
            privacy.prepare({"input": rows}, mode="off")
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.inspect_tool(native("exec_command", cmd=line), mode="off")


def test_mixed_batch_keeps_sibling_status_but_not_arbitrary_output():
    command = native("exec_command", cmd="pytest -q")
    first = {"chunk_id": "aa0123", "exit_code": 1, "wall_time_seconds": 0.25, "output": REPORT}
    second = {"chunk_id": "aa0124", "exit_code": 0, "wall_time_seconds": 0.21, "output": "Documentation built."}
    rows = [command, result(command, json.dumps([first, second]))]
    output = privacy.prepare({"input": rows}, mode="off")["input"][1]["output"]
    wire = json.loads(output[0]["text"])
    assert wire == [{**first, "output": HIDDEN + "\n" + STATS}, {**second, "output": HIDDEN}]
    assert "fixture-credential" not in str(output)


@pytest.mark.parametrize("value", [
    "private-repeated-09", "private-only", "short", "v = 1234", "a fixture with spaces",
])
def test_sensitive_receipt_does_not_echo_a_repeated_value_from_a_sibling(value):
    report = 'API_KEY="' + value + '"\n' + STATS
    first = {"chunk_id": "aa0123", "exit_code": 1, "wall_time_seconds": 0.25, "output": report}
    other = {**first, "chunk_id": "aa0124", "exit_code": 0, "output": "Testing " + value + "."}
    rows = [OPEN, result(OPEN, json.dumps([first, other]))]
    output = privacy.prepare({"input": rows}, mode="off")["input"][1]["output"]
    assert value not in str(output)


@pytest.mark.parametrize("mutation", ["duplicate", "session", "malformed", "opaque", "header", "secret_chunk"])
def test_ambiguous_receipts_remain_withheld(mutation):
    first = {"chunk_id": "aa0123", "session_id": 345, "wall_time_seconds": 0.25, "output": REPORT}
    second = {**first, "chunk_id": "aa0124", "session_id": 346, "output": "Done."}
    if mutation == "duplicate":
        second["chunk_id"] = first["chunk_id"]
    if mutation == "session":
        second["session_id"] = first["session_id"]
    if mutation == "malformed":
        second["custom"] = "hidden"
    if mutation == "opaque":
        first["output"] += "\ndata:image/png;base64,QUJD"
    if mutation == "header":
        first["output"] += "\n-----BEGIN PRIVATE KEY-----"
    if mutation == "secret_chunk":
        first["chunk_id"] = "a" * 64
    rows = [OPEN, result(OPEN, json.dumps([first, second]))]
    assert privacy.prepare({"input": rows}, mode="off")["input"][1]["output"] == HIDDEN


def test_unstructured_native_stderr_never_becomes_a_trusted_exit_code():
    no_header = result(OPEN, "Process exited with code 0\n" + REPORT)
    assert privacy.prepare({"input": [OPEN, no_header]}, mode="off")["input"][1]["output"] == HIDDEN


def test_clean_status_does_not_expose_private_text_from_unrelated_parts():
    command = native("exec_command", cmd="pytest -q")
    result_item = result(command, TEXT + REPORT)
    result_item["output"].append({"type": "input_text", "text": "fixture-credential-for-test"})
    rows = [command, result_item]
    output = privacy.prepare({"input": rows}, mode="off")["input"][1]["output"]
    assert "fixture-credential" not in str(output)
