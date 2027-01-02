"""Offline tests for turn identity, side-effect checks and admission races."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from admin.platform.xingchi import stall_recovery as recovery


HEADERS = {"session-id": "s1", "thread-id": "t1", "x-codex-turn-metadata": '{"turn_id":"turn1"}'}
MESSAGE = {"role": "user", "content": "Review the changes."}
CALL = {"type": "function_call", "call_id": "c1", "name": "read", "arguments": "{}"}
RESULT = {"type": "function_call_output", "call_id": "c1", "output": "alpha"}
BODY = {"input": [MESSAGE, CALL, RESULT], "model": "test", "stream": True}


def test_identity_only_ignores_reasoning_and_volatile_client_metadata():
    def key(payload=BODY, headers=HEADERS, owner=7):
        return recovery.identity(payload, headers, owner)

    assert isinstance(key(), bytes) and len(key()) == 32
    assert key() == key(dict(reversed(list(BODY.items()))))
    assert key() == key({**BODY, "client_metadata": {
        "session_id": "s1", "thread_id": "t1", "turn_id": "turn1"}}, headers={})
    assert key() == key({**BODY, "input": [*BODY["input"], {"type": "reasoning", "summary": []}],
                         "client_metadata": {"request": "later"}})
    assert key() != key({**BODY, "input": [MESSAGE, CALL, {**RESULT, "output": "beta"}]})
    assert key() != key({**BODY, "input": [*BODY["input"], MESSAGE]})
    for field, value in (("model", "other"), ("instructions", "new work"), ("tools", []),
                         ("temperature", 0.8), ("reasoning", {"effort": "low"})):
        assert key() != key({**BODY, field: value})
    for field, value in (("session-id", "s2"), ("thread-id", "t2"),
                         ("x-codex-turn-metadata", '{"turn_id":"turn2"}')):
        assert key() != key(headers={**HEADERS, field: value})
    assert key() != key(owner=8)
    assert not key(owner=None)
    assert not key({**BODY, "stream": False})
    assert not key(headers={})
    assert not key(headers={"session-id": "s1"})
    assert not key(headers={"x-codex-turn-metadata": '{"turn_id":"turn1"}'})
    for malformed in ("[]", "{", '{"turn_id": {"x": 1}}', '{"turn_id": " "}'):
        assert not key(headers={**HEADERS, "x-codex-turn-metadata": malformed})
    assert not key({**BODY, "input": object()})


@pytest.mark.parametrize("tool", [
    {"type": "function", "name": "read"},
    {"type": "custom", "name": "edit"},
    {"type": "tool_search", "execution": "client"},
    {"type": "namespace", "tools": [{"type": "function", "name": "read"}]},
])
def test_known_client_catalogues_are_eligible(tool):
    assert recovery.local_tool_turn({**BODY, "tools": [tool]})
    assert recovery.local_tool_turn({**BODY, "input": [{"type": "additional_tools", "tools": [tool]},
                                                       *BODY["input"]]})


@pytest.mark.parametrize("tool", [
    {"type": "web_search"}, {"type": "tool_search"}, {"type": "mcp"},
    {"type": "tool_search", "execution": "server"}, {"type": "shell"}, {},
    {"type": "namespace", "tools": [{"type": "web_search"}]},
    {"type": "namespace", "execution": "server", "tools": [{"type": "function", "name": "read"}]},
    {"type": "namespace", "tools": []}, {"type": "function", "name": " "},
    {"type": "function", "name": "read", "execution": "server"}, None,
])
def test_unknown_or_hosted_catalogues_never_authorize_another_send(tool):
    assert not recovery.local_tool_turn({**BODY, "tools": [tool]})
    assert not recovery.local_tool_turn({**BODY, "input": [{"type": "additional_tools", "tools": [tool]},
                                                           *BODY["input"]]})


@pytest.mark.parametrize("extra", [
    {"tool_choice": {"type": "web_search"}}, {"background": True}, {"store": True},
    {"web_search_options": {"search_context_size": "low"}}, {"previous_response_id": "r1"},
    {"web_search_options": {}}, {"prompt": {}}, {"background": []}, {"store": 0},
    {"prompt": {"id": "p1"}}, {"conversation": "c1"}, {"conversation_id": "c1"}, {"tools": {}},
    {"input": [MESSAGE, {"role": "assistant", "tool_calls": [{"type": "web_search"}]}]},
    {"input": [MESSAGE, {**CALL, "execution": "server"}, RESULT]},
    {"input": [MESSAGE, {}]},
    {"input": [MESSAGE, CALL]}, {"input": [MESSAGE, RESULT]},
    {"input": [MESSAGE, {"type": "web_search_call"}]},
    {"input": [MESSAGE, {"type": "compaction_trigger"}]},
    {"input": [MESSAGE, {"type": "mcp_approval_response"}]},
    {"input": [MESSAGE, {"type": "unrecognized"}]},
])
def test_both_original_and_actually_transmitted_history_must_be_safe(extra):
    assert recovery.eligible_calls(BODY, BODY, 0) == 1
    assert recovery.eligible_calls(BODY, BODY, 1) == 0
    unsafe = {**BODY, **extra}
    assert not recovery.eligible_calls(unsafe, BODY, 0)
    assert not recovery.eligible_calls(BODY, unsafe, 0)


def test_reduction_preserves_duplicate_instructions_controls_and_all_request_options():
    tools = {"type": "additional_tools", "tools": [{"type": "function", "name": "read"}]}
    control = {"role": "developer", "content": "Ask before writing."}
    source = {**BODY, "instructions": "Preserve existing changes.",
              "input": [control, MESSAGE, CALL, RESULT, tools, MESSAGE]}
    packed = {**source, "input": [control, MESSAGE, {"role": "assistant", "content": "digest"}, tools, MESSAGE]}
    assert recovery.preserves_instructions(source, packed)
    assert not recovery.preserves_instructions(source, {**packed, "instructions": "changed"})
    assert not recovery.preserves_instructions(source, {**packed, "input": [control, MESSAGE, tools]})
    assert not recovery.preserves_instructions(source, {**packed, "input": [control, tools, MESSAGE, MESSAGE]})
    assert not recovery.preserves_instructions(source, {**packed, "input": [control, MESSAGE, MESSAGE]})


@pytest.fixture
def registry(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(recovery, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    return recovery.FailedTurns(), clock


def test_only_one_concurrent_retry_and_no_second_attempt_after_expiry_during_relay(registry):
    turns, clock = registry
    digest = b"synthetic"
    turns.remember(digest, recovery.STALLED, calls=96)

    def claim(_):
        try:
            return turns.claim(digest, enabled=True, deadline=108)
        except recovery.Blocked:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(claim, range(20)))
    assert attempts.count((96, 108)) == 1 and attempts.count(None) == 19
    clock.now = 125
    with pytest.raises(recovery.Blocked):
        turns.claim(digest, enabled=True, deadline=133)
    turns.finish(digest)
    with pytest.raises(recovery.Blocked):
        turns.claim(digest, enabled=True, deadline=133)
    clock.now = 140
    assert turns.claim(digest, enabled=True, deadline=148) is None


def test_claim_never_outlives_initial_ttl_and_zero_budget_denies(registry):
    turns, clock = registry
    turns.remember(b"a", recovery.STALLED, calls=96)
    clock.now = 114
    with pytest.raises(recovery.Blocked):
        turns.claim(b"a", enabled=True, deadline=114)
    with pytest.raises(recovery.Blocked):
        turns.claim(b"a", enabled=False, deadline=122)
    assert turns.claim(b"a", enabled=True, deadline=122) == (96, 115)


def test_expired_while_waiting_does_not_turn_into_an_unrestricted_new_request(registry):
    turns, clock = registry
    turns.remember(b"a", recovery.STALLED, calls=96)
    clock.now = 118
    with pytest.raises(recovery.Blocked):
        turns.claim(b"a", enabled=True, started=114, deadline=122)
    assert turns.claim(b"a", enabled=True, started=118, deadline=126) is None


def test_failure_registry_expires_is_bounded_and_only_tracks_known_failures(registry):
    turns, clock = registry
    turns.remember(b"a", "upstream_transport_error", calls=90)
    assert turns.claim(b"a", enabled=True, deadline=108) is None
    turns.remember(b"a", "request_timeout", calls=90)
    with pytest.raises(recovery.Blocked) as denied:
        turns.claim(b"a", enabled=True, deadline=108)
    assert denied.value.code == "request_timeout"
    clock.now = 115
    assert turns.claim(b"a", enabled=True, deadline=123) is None
    for i in range(1030):
        turns.remember(i.to_bytes(32, "big"), "request_timeout")
    assert len(turns._failures) == 1024
    assert turns.claim(bytes(32), enabled=True, deadline=123) is None


def test_concurrent_original_failures_cannot_rearm_a_recovery(registry):
    turns, _ = registry
    turns.remember(b"a", recovery.STALLED, calls=90)
    turns.remember(b"a", recovery.STALLED, calls=90)
    with pytest.raises(recovery.Blocked):
        turns.claim(b"a", enabled=True, deadline=108)
