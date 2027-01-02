"""Synthetic sends across the Xingchi turn, archive and capacity boundaries."""
from __future__ import annotations

import asyncio
import copy
import json
import os

import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g
from admin.platform.xingchi import stateful
from admin.platform.xingchi.services import fit_context as fc


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("XINGCHI_COMPACT_", "XINGCHI_CONTEXT_", "XINGCHI_FIT_", "XINGCHI_FOLD_")):
            monkeypatch.delenv(name)
    for name in (c.STRICT_BUDGET_ENV, c.SHRINK_TAIL_ENV, fc.MAX_BYTES_ENV, "XINGCHI_TURN_GUARD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(g, "_LEARNED_TURN_LIMITS", {})
    monkeypatch.setattr(g.client, "open_stream", lambda *_a, **_kw: pytest.fail("unexpected send"))


def message(text, role="user"):
    return {"type": "message", "role": role,
            "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}]}


def pair(i, text=None):
    return [{"type": "function_call", "call_id": f"c{i}", "name": "read", "arguments": "{}"},
            {"type": "function_call_output", "call_id": f"c{i}", "output": text or f"receipt {i}"}]


def chain(count):
    return [message("current task"), *(item for i in range(count) for item in pair(i))]


def headroom(monkeypatch):
    monkeypatch.setenv(c.STRICT_BUDGET_ENV, "0")
    monkeypatch.setenv(c.FOLD_TOOLS_ENV, "1")
    monkeypatch.setenv("XINGCHI_FOLD_HEADROOM", "5")


def send(monkeypatch, body):
    seen = []
    monkeypatch.setattr(g.client, "open_stream", lambda _path, data, _key: seen.append(data))
    _, sent = asyncio.run(g._open_upstream("synthetic", body))
    assert seen == [sent] and not c.validate(sent["input"])
    return sent


@pytest.mark.parametrize("value, expected", [(None, 3), ("invalid", 3), ("true", 3), ("off", 1)])
def test_budget_probe_header_and_guard_agree(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv(c.STRICT_BUDGET_ENV, value)
    body = {"input": [*chain(1), {"type": "agent_message", "content": "note"}]}
    assert g._count_model_turns(body) == expected
    assert g._count_model_turns({"input": "text"}) == int(expected == 3)
    assert g.validate_compaction_api()
    assert g._compaction_response_header(body, body)[g.COMPACTION_HEADER] == f"{expected}/{expected}"
    assert bool(g._send_guard(body, {}, hard_limit=1)) == (expected > 1)


@pytest.mark.parametrize("size", [95, 96, 100, 101, 124, 151, 256])
def test_optional_tool_headroom_preserves_recent_pairs_and_instructions(monkeypatch, size):
    headroom(monkeypatch)
    items = chain(size)
    items.insert(3, message("do not send", "developer"))
    items.insert(7, {"type": "additional_tools", "role": "developer", "tools": []})
    body = {"input": items, "tools": [{"name": "read", "type": "function"}],
            "instructions": "Respect local controls"}
    original = copy.deepcopy(body)
    out = send(monkeypatch, body)
    assert original == body and out["instructions"] == body["instructions"] and out["tools"] == body["tools"]
    if size == 95:
        assert out is body
        return
    assert 65 <= c.count_tool_calls(out["input"]) <= 95 and out["input"][-130:] == items[-130:]
    assert len(c.history_segments(out["input"])) == 1
    restored = []
    for item in out["input"]:
        if isinstance(item, c.ToolHistoryMessage):
            assert item["role"] == "user"
            for idx, event in json.loads(item["content"][0]["text"])["past_tool_records"]:
                assert idx == len(restored)
                restored.append(event)
        elif item != c._receipt_note():
            restored.append(item)
    assert restored == items


@pytest.mark.parametrize("setting, value", [
    ("XINGCHI_FOLD_HEADROOM", "0"), ("XINGCHI_FOLD_HEADROOM", "11"),
    ("XINGCHI_FOLD_HEADROOM", "invalid"), ("XINGCHI_COMPACT_TAIL_CALLS", "100"),
    ("XINGCHI_COMPACT_MODE", "off"), ("XINGCHI_COMPACT_MODE", "shadow"),
    ("XINGCHI_FOLD_TOOLS", "0"),
])
def test_optional_headroom_does_not_override_explicit_protection(monkeypatch, setting, value):
    headroom(monkeypatch)
    monkeypatch.setenv(setting, value)
    original = {"input": chain(100)}
    assert send(monkeypatch, original) is original


@pytest.mark.parametrize("mode", ["fold", "flatten_all"])
def test_disabling_tool_folding_protects_complete_pairs_in_all_plans(monkeypatch, mode):
    monkeypatch.setenv(c.FOLD_TOOLS_ENV, "0")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    monkeypatch.setenv("XINGCHI_COMPACT_TAIL_CALLS", "0")
    items = [x for i in range(101) for x in [message(str(i)), *pair(i)]]
    sent, stats = g._compact_fold({"input": items}, 90, compact_mode=mode)
    assert stats["blocked_reason"] and sent["input"] == items
    with pytest.raises(g.CompactionBlocked):
        asyncio.run(g._open_upstream("synthetic", {"input": items}))


@pytest.mark.parametrize("constraint", ["token", "bytes"])
def test_optional_archive_expansion_falls_back_to_valid_input(monkeypatch, constraint):
    headroom(monkeypatch)
    body = {"input": chain(100)}
    candidate, _ = g._compact_fold(body, 90)
    assert fc.estimate_tokens(candidate) > fc.estimate_tokens(body)
    if constraint == "token":
        monkeypatch.setenv(fc.BUDGET_ENV, str(fc.estimate_tokens(body) + 1))
    else:
        monkeypatch.setenv(fc.MAX_BYTES_ENV, str(fc.body_bytes(body) + 1))
    assert send(monkeypatch, body) is body


def test_local_provenance_survives_continuation_but_user_json_is_a_real_turn(monkeypatch):
    headroom(monkeypatch)
    packed = send(monkeypatch, {"input": chain(100)})
    carrier = next(it for it in packed["input"] if c.is_tool_history(it))
    pasted = json.loads(json.dumps(carrier))
    assert not c.is_tool_history(pasted)
    assert len(c.history_segments([message("task"), pasted])) == 2
    monkeypatch.setattr(stateful, "_ENTRIES", {})
    stateful.remember("synthetic-history", packed["input"])
    resumed = g._resolve_stateful({"previous_response_id": "synthetic-history", "input": [message("more")]})
    assert len(c.history_segments(resumed["input"])) == 2


def test_missing_result_is_recorded_without_fabricating_success(monkeypatch):
    headroom(monkeypatch)
    pending = pair(0)[0]
    out = send(monkeypatch, {"input": [message("task"), pending, *pair(1)]})
    carrier, = [it for it in out["input"] if c.is_tool_history(it)]
    assert json.loads(carrier["content"][0]["text"])["past_tool_records"] == [
        [1, pending, "missing_output_unknown_execution"]]
    assert g._compact_fold(out, 90)[0] == out


def test_checkpoint_is_planned_before_whole_turn_trimming(monkeypatch):
    headroom(monkeypatch)
    monkeypatch.setenv("XINGCHI_TURN_GUARD", "checkpoint")
    first, correction = message("initial task"), message("revised task")
    items = [first, *(item for i in range(86) for item in pair(i, "evidence" * 180))]
    items.insert(9, correction)
    body = {"input": items}
    monkeypatch.setenv(fc.BUDGET_ENV, str(fc.estimate_tokens(body) * 3 // 4))
    packed = send(monkeypatch, body)
    assert first in packed["input"] and correction in packed["input"]
    assert any(isinstance(it, c.CheckpointMessage) for it in packed["input"])
    assert packed["input"][-60:] == items[-60:]
    assert fc.estimate_tokens(packed) <= fc.budget_tokens()


def test_archive_segments_coalesce_references_and_calls_across_corrections(monkeypatch):
    monkeypatch.setenv("XINGCHI_COMPACT_TAIL_CALLS", "0")
    call, output = pair(1)
    ref = {"type": "item_reference", "id": "native"}
    items = [message("old"), message("plan"), call, message("adjust"),
             {**output, "id": "native"}, message("verify"), ref]
    assert c.history_segments(items) == [[0], [1, 2, 3, 4, 5, 6]]
    assert c.archive_oldest_segments(items, 2) == (items, 0)
    assert g._send_guard({"input": items}, {}) == {}


def test_archive_preserves_interleaved_controls_and_latest_native_turn(monkeypatch):
    monkeypatch.setenv("XINGCHI_COMPACT_TAIL_CALLS", "0")
    control = message("instructions", "system")
    older = [message("one"), *pair(1), message("two"), *pair(2)]
    middle = [message("three"), *pair(3), message("four"), *pair(4)]
    current = [message("latest"), *pair(5)]
    items = [*older, control, *middle, *current]
    packed, archived = c.archive_oldest_segments(items, 4)
    assert archived == 4 and packed[1] is control
    assert json.loads(packed[0]["content"][1]["text"]) == older
    assert json.loads(packed[2]["content"][1]["text"]) == middle
    assert packed[3:] == current and c.conservative_turn_load(packed) <= 4
    monkeypatch.setenv("XINGCHI_COMPACT_DIGEST_CHARS", "20")
    assert c.archive_oldest_segments(items, 4) == (items, 0)


@pytest.mark.parametrize("bad_index", [1, 99, -1])
def test_incomplete_cost_table_does_not_undercount_archive(bad_index):
    items = [message("start"), message("end")]
    assert c._bounded_archive_selection(items, [{"items": [0], "weight": 1}], minimum=0, maximum=5,
                                        initial={bad_index}, states={0: "recorded"},
                                        line_chars=0, digest_chars=0) is None


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_disabled_policy_ignores_learned_limit(monkeypatch, mode):
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    g._remember_turn_limit("synthetic", "synthetic-model", 11)
    body = {"model": "synthetic-model", "input": [message(str(i)) for i in range(75)]}
    assert send(monkeypatch, body) is body


@pytest.mark.parametrize("kind", ["token", "bytes"])
def test_expanded_mandatory_fold_is_checked_before_send(monkeypatch, kind):
    headroom(monkeypatch)
    body = {"input": chain(125)}
    packed, _ = g._compact_fold(body, 90)
    assert fc.estimate_tokens(packed) > fc.estimate_tokens(body)
    monkeypatch.setenv(fc.MODE_ENV, "reject")
    if kind == "token":
        monkeypatch.setenv(fc.BUDGET_ENV, str(fc.estimate_tokens(body) + 1))
    else:
        monkeypatch.setenv(fc.MAX_BYTES_ENV, str(fc.body_bytes(body) + 1))
    with pytest.raises(g.ContextBudgetExceeded):
        asyncio.run(g._open_upstream("synthetic", body))


def test_unresolved_reference_must_not_disappear_under_size_pressure(monkeypatch):
    body = {"input": [message("x" * 4500), {"type": "item_reference", "id": "missing"},
                      message("new" * 500)]}
    monkeypatch.setenv(fc.BUDGET_ENV, "1000")
    with pytest.raises(g.CompactionBlocked, match="unresolved_item_reference"):
        asyncio.run(g._open_upstream("synthetic", body))


@pytest.mark.parametrize("size", [96, 100, 101, 124, 151, 200])
def test_interleaved_control_and_reasoning_preserve_original_order(monkeypatch, size):
    headroom(monkeypatch)
    items = [message("current task")]
    for index in range(size):
        if index % 2 == 0:
            items.append({"type": "reasoning", "summary": [], "encrypted_content": f"opaque-{index}"})
        items.extend(pair(index))
        items.append(message(f"control {index}", "developer"))
    items[3]["id"] = "native-output"
    items.extend([{"type": "item_reference", "id": "native-output"}, message("next")])
    packed, stats = g._compact_fold({"input": items}, 90)
    assert stats["folded"] and not stats.get("blocked_reason")
    assert not c.validate(packed["input"]) and items[3] in packed["input"]
    assert packed["input"][-200:] == items[-200:]
    assert 65 <= c.count_tool_calls(packed["input"]) <= 95
    original = []
    for item in packed["input"]:
        if isinstance(item, c.ToolHistoryMessage):
            for index, event in json.loads(item["content"][0]["text"])["past_tool_records"]:
                assert index == len(original)
                original.append(event)
        elif item != c._receipt_note():
            original.append(item)
    assert original == items


def test_extra_assistant_runs_near_limit_are_detected_without_counting_them_as_tools(monkeypatch):
    headroom(monkeypatch)
    items = chain(94)
    for index in range(6):
        items.extend([message(f"more {index}"), message("checked", "assistant")])
    assert c.count_model_runs(items) == 100 and c.count_tool_calls(items) == 94
    packed = send(monkeypatch, {"input": items})
    assert c.count_model_runs(packed["input"]) <= 95
    assert packed["input"][-142:] == items[-142:]


@pytest.mark.parametrize("key", ["TAIL_CALLS", "TAIL_GROUPS", "TAIL_TURNS"])
def test_explicit_native_tail_stays_protected_under_run_pressure(monkeypatch, key):
    monkeypatch.setenv("XINGCHI_COMPACT_" + key, "100")
    monkeypatch.setenv(c.SHRINK_TAIL_ENV, "0")
    body = {"input": chain(100)}
    with pytest.raises(g.CompactionBlocked):
        asyncio.run(g._open_upstream("synthetic", body))


def test_codec_native_tail_can_only_shrink_when_requested(monkeypatch):
    items = chain(110)
    kw = dict(max_calls=70, hard_limit=70, tail_calls=88, step_turns=0)
    assert c.fold_items(items, **kw)[1]["blocked_reason"]
    monkeypatch.setenv(c.SHRINK_TAIL_ENV, "1")
    folded, stats = c.fold_items(items, **kw)
    assert stats["folded"] and not stats.get("blocked_reason")
    assert folded[-32:] == items[-32:] and not c.validate(folded)
    assert c.count_model_turns(folded) <= 70
    assert c.fold_items(items, **dict(kw, tail_calls=110))[1]["blocked_reason"]


@pytest.mark.parametrize("mode", ["trigger", "off", "shadow"])
def test_preemptive_archive_does_not_override_disabled_folding_or_control(monkeypatch, mode):
    body = {"input": [message(str(i)) for i in range(18)]}
    if mode == "trigger":
        body["input"].insert(1, {"type": "compaction_trigger"})
    else:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    sent = []

    def reject(_path, packed, _key):
        sent.append(packed)
        raise g.client.UpstreamError(400, "reached 12 turns")

    monkeypatch.setattr(g.client, "open_stream", reject)
    g._remember_turn_limit("synthetic", "", 12)
    with pytest.raises(g.client.UpstreamError):
        asyncio.run(g._open_upstream("synthetic", body))
    assert sent == [body]


@pytest.mark.parametrize("field", [fc.BUDGET_ENV, fc.MAX_BYTES_ENV])
def test_retry_is_rechecked_after_archive_expansion(monkeypatch, field):
    body = {"input": [message("中文" * 50 + str(i)) for i in range(18)]}
    monkeypatch.setenv("XINGCHI_COMPACT_TAIL_USERS", "1")
    monkeypatch.setenv(fc.MODE_ENV, "reject")
    metric = fc.body_bytes if field == fc.MAX_BYTES_ENV else fc.estimate_tokens
    tighter, _ = g._compact_fold(body, 7, hard_limit=7, aggressive=True)
    assert metric(tighter) > metric(body)
    monkeypatch.setenv(field, str(metric(body) + 1))
    sent = []

    def reject(_path, packed, _key):
        sent.append(packed)
        raise g.client.UpstreamError(400, "reached 12 turns")

    monkeypatch.setattr(g.client, "open_stream", reject)
    with pytest.raises(g.ContextBudgetExceeded):
        asyncio.run(g._open_upstream("synthetic", body))
    assert sent == [body]
