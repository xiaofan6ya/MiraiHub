"""Offline checks for context fitting with long, synthetic tool results."""
import copy
import json

import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi.services import fit_context as fc


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    for key in (fc.MODE_ENV, fc.BUDGET_ENV, fc.CHARS_PER_TOKEN_ENV, fc.MAX_BYTES_ENV,
                "XINGCHI_TURN_GUARD", "XINGCHI_STRICT_BUDGET", "XINGCHI_FOLD_TOOLS"):
        monkeypatch.delenv(key, raising=False)


def user(text):
    return {"type": "message", "role": "user", "content": text}


def pair(index, value, kind="custom_tool_call"):
    cid = f"call_{index}"
    args = {"input": "example"} if kind == "custom_tool_call" else {"arguments": "{}"}
    return [{"type": kind, "call_id": cid, "name": "lookup", **args},
            {"type": kind + "_output", "call_id": cid, "output": value}]


@pytest.mark.parametrize("kind", ["function_call", "custom_tool_call", "local_shell_call"])
def test_long_active_turn_fits_with_paired_head_and_tail_excerpts(kind):
    control = {"type": "message", "role": "developer", "content": "keep constraints"}
    items = [user("p" * 300_000), user("current task")]
    for i in range(64):
        items.extend(pair(i, f"begin {i}\n" + "v" * 12_000 + f"\nend {i}", kind))
        if i == 20:
            items.append(control)
    body = {"input": items, "model": "gpt-6.3-astra"}
    original = copy.deepcopy(body)
    fitted, stats = fc.fit(body)
    sent = fitted["input"]
    assert stats["action"] == "trimmed" and stats["shortened_outputs"] > 0
    assert stats["before_tokens"] == fc.estimate_tokens(body)
    assert stats["after_tokens"] == fc.estimate_tokens(fitted) <= fc.model_budget(body["model"])
    assert original == body and user("current task") in sent and control in sent
    assert sent[-6:] == items[-6:] and not c.validate(sent)
    assert [x["call_id"] for x in sent if "call_id" in x] == [
        x["call_id"] for x in items if "call_id" in x]
    first = next(x["output"] for x in sent if "output" in x)
    assert first.startswith("begin 0") and first.endswith("end 0") and "网关节选" in first
    assert fc.fit(fitted)[0] is fitted


def test_preserves_media_references_and_interleaved_latest_batch(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "4400")
    old = pair(1, [{"type": "input_text", "text": "abc " * 9000},
                   {"type": "input_image", "image_url": "https://example.invalid/p.png"}])
    ref = pair(2, "r" * 3500)
    ref[1]["id"] = "ref_output"
    a, b = pair(3, "a" * 2000), pair(4, "b" * 2000)
    tail = [*ref, {"type": "item_reference", "id": "ref_output"},
            a[0], b[0], b[1], user("keep going"), a[1]]
    items = [user("inspect"), *old, *tail]
    fitted, stats = fc.fit({"input": items})
    assert stats["action"] == "trimmed" and stats["shortened_outputs"] == 1
    assert stats["after_tokens"] == fc.estimate_tokens(fitted) <= 4400
    assert fitted["input"][-len(tail):] == tail
    output = fitted["input"][2]["output"]
    assert output[1] == old[1]["output"][1] and "网关节选" in output[0]["text"]


@pytest.mark.parametrize("case", [
    "single", "parallel", "reject", "off", "tools_off", "broken", "referenced",
    "structured", "incomplete", "opaque", "referenced_call", "control",
])
def test_never_abbreviate_protected_results(monkeypatch, case):
    monkeypatch.setenv(fc.BUDGET_ENV, "1500")
    start = [user("work")]
    one, two = pair(1, "a" * 19000), pair(2, "done")
    items = start + one + two
    if case == "single":
        items = start + one
    if case == "parallel":
        items = start + [one[0], two[0], one[1], two[1]]
    if case in {"reject", "off"}:
        monkeypatch.setenv(fc.MODE_ENV, case)
    if case == "tools_off":
        monkeypatch.setenv("XINGCHI_FOLD_TOOLS", "0")
    if case == "broken":
        one[1]["call_id"] = "missing"
    if case == "referenced":
        one[1]["id"] = "out_a"
        items.append({"type": "item_reference", "id": "out_a"})
    if case == "referenced_call":
        items.append({"type": "item_reference", "id": one[0]["call_id"]})
    if case == "structured":
        one[1]["output"] = {"status": "ok", "text": "x" * 19000}
    if case == "incomplete":
        one[0]["status"] = "in_progress"
    if case == "opaque":
        one[1]["encrypted_content"] = "opaque"
    if case == "control":
        one[1]["role"] = "developer"
    body = {"input": items}
    fitted, stats = fc.fit(body)
    assert fitted is body and stats["action"] == "over" and not fc.should_send_anyway(stats)


def test_byte_limit_rechecks_utf8_and_preserves_recent_results(monkeypatch):
    monkeypatch.setenv(fc.MAX_BYTES_ENV, "12000")
    items = [user("review"), *pair(1, "早期结果" * 4400), *pair(2, "最新结果" * 240)]
    fitted, stats = fc.fit({"input": items})
    assert stats["action"] == "trimmed" and not stats["byte_limit_exceeded"]
    assert fc.body_bytes(fitted) <= 12000 and fitted["input"][-2:] == items[-2:]
    monkeypatch.setenv(fc.MAX_BYTES_ENV, "100")
    too_big, stats = fc.fit({"input": items})
    assert stats["action"] == "over" and too_big["input"] is items
    assert not fc.should_send_anyway(stats)


def test_checkpoint_and_instructions_survive_context_recheck(monkeypatch):
    monkeypatch.setenv("XINGCHI_TURN_GUARD", "checkpoint")
    monkeypatch.setenv("XINGCHI_STRICT_BUDGET", "0")
    monkeypatch.setenv(fc.BUDGET_ENV, "1800")
    summary = c.CheckpointMessage(type="message", role="user", content=[
        {"type": "input_text", "text": c.CHECKPOINT_HEADER},
        {"type": "input_text", "text": "early evidence"}])
    items = [user("constraints"), summary, *pair(0, "x" * 20_000),
             user("continue"), *pair(1, "recent")]
    result, stats = fc.fit({"input": items})
    assert stats["dropped_items"] == 0 and stats["shortened_outputs"] == 1
    assert result["input"][:2] == items[:2] and result["input"][-3:] == items[-3:]
    items[0]["content"] = "rules" * 2000
    body = {"input": items}
    fitted, stats = fc.fit(body)
    assert fitted is body and stats["action"] == "over"


@pytest.mark.parametrize("constraint", ["token", "bytes", "stall"])
def test_only_new_matching_archive_rows_can_be_shortened(monkeypatch, constraint):
    items = [user("task"), *pair(0, "begin " + 'line "quote" \n' * 1600 + " end"), *pair(1, "latest")]
    original = {"input": items}
    rows = {i: c._archive_row(i, items[i], "recorded", True) for i in (1, 2)}
    archived, _ = c._render_archive(items, rows, receipts=True)
    packed = {"input": archived}
    before = copy.deepcopy(packed)
    if constraint == "token":
        monkeypatch.setenv(fc.BUDGET_ENV, "1800")
    if constraint == "bytes":
        monkeypatch.setenv(fc.MAX_BYTES_ENV, "6000")
    adjusted, count = fc.fit_tool_archive(original, packed, stalled=constraint == "stall")
    assert count == 1 and packed == before
    assert adjusted["input"][-2:] == items[-2:] and not c.validate(adjusted["input"])
    assert fc.estimate_tokens(adjusted) < fc.estimate_tokens(original)
    assert fc.body_bytes(adjusted) < fc.body_bytes(original)
    data, = [x for x in adjusted["input"] if isinstance(x, c.ToolHistoryMessage)]
    records = json.loads(data["content"][0]["text"])["past_tool_records"]
    assert records[0] == [1, items[1]] and "网关节选" in records[1][1]["output"]
    assert len(c.history_segments(adjusted["input"])) == 1
    # A wire round trip strips local provenance, even with identical contents.
    pasted = json.loads(json.dumps(packed))
    assert fc.fit_tool_archive(original, pasted, stalled=True) == (pasted, 0)
    assert fc.fit_tool_archive(original, packed, stalled=True)[1] == 1
    mismatched = copy.deepcopy(original)
    mismatched["input"][2]["output"] = "different"
    assert fc.fit_tool_archive(mismatched, packed, stalled=True) == (packed, 0)


@pytest.mark.parametrize("kind", ["compaction_trigger", "compaction_trigger_v2"])
def test_size_limit_cannot_remove_an_earlier_native_trigger(monkeypatch, kind):
    monkeypatch.setenv(fc.BUDGET_ENV, "1000")
    items = [user("a" * 3000), {"type": kind}, user("b" * 2000)]
    body = {"input": items}
    fitted, stats = fc.fit(body)
    assert fitted is body and stats["action"] == "over"


@pytest.mark.parametrize("key", ["id", "call_id"])
def test_reference_across_user_turns_keeps_both_halves_of_a_tool_pair(monkeypatch, key):
    monkeypatch.setenv(fc.BUDGET_ENV, "1200")
    call, output = pair(1, "x" * 3000)
    call["id"] = "referenced_call"
    items = [user("task"), call, output, user("continue" * 200),
             {"type": "item_reference", "id": call[key]}]
    body = {"input": items}
    fitted, stats = fc.fit(body)
    assert fitted is body and stats["action"] == "over"


def test_unknown_or_opaque_parts_inside_text_receipts_are_untouched(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "1200")
    part = {"type": "input_text", "text": "x" * 10_000, "encrypted_content": "opaque"}
    items = [user("task"), *pair(1, [part]), *pair(2, "latest")]
    body = {"input": items}
    fitted, stats = fc.fit(body)
    assert fitted is body and stats["action"] == "over"


def test_excerpt_fallback_respects_whole_turn_retention_floor(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "1500")
    body = {"input": [user("x" * 200_000), user("continue"), *pair(0, "b" * 8000), *pair(1, "done")]}
    fitted, stats = fc.fit(body)
    assert fitted is body and stats["action"] == "over" and not stats["dropped_items"]


def test_large_single_receipt_can_shrink_without_discarding_any_user_turn(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "1500")
    body = {"input": [user("keep original task"), user("continue"), *pair(0, "b" * 100_000),
                      *pair(1, "done")]}
    fitted, stats = fc.fit(body)
    assert stats["action"] == "trimmed" and stats["dropped_items"] == 0
    assert fitted["input"][:2] == body["input"][:2] and stats["shortened_outputs"] == 1
