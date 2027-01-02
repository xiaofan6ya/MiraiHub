"""Synthetic Responses streams and in-process requests. No network or accounts."""
import asyncio
import io
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from admin.platform.xingchi import compaction, gateway, stall_recovery
from admin.platform.xingchi.response_stream import SSEDecoder, terminal_status
from admin.routing.gateway_limits import GatewayAdmissionMiddleware


TOOLS = [{"type": "custom", "name": "read"}]
CALL = {"type": "custom_tool_call", "call_id": "future_action", "name": "read", "input": "next"}
DONE = {"type": "response.completed", "response": {"status": "completed", "output": []}}
TASK = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Review the module."}]}


def reason(index):
    return {"type": "response.output_item.done", "output_index": index,
            "item": {"type": "reasoning", "summary": [], "id": f"rs_{index}"}}


def wire(events):
    return b"".join(gateway._sse(e) for e in events)


def drive(events, *, prefetch=0, state=None):
    state = state if state is not None else {}
    raw = wire(events)
    source = io.BytesIO(raw[prefetch:])

    async def run():
        return b"".join([part async for part in gateway._relay(
            source, mode="responses", model="test", response_state=state, prefetch=raw[:prefetch])])

    received = asyncio.run(run())
    assert source.closed
    return list(SSEDecoder().feed(received, final=True)), state, received


@pytest.mark.parametrize("prefetch", [0, 79, 32550, 100000])
def test_stop_before_any_following_action_and_emit_one_failure(prefetch):
    events, state, raw = drive([*(reason(i) for i in range(620)),
                                {"type": "response.output_item.done", "item": CALL}, DONE],
                               prefetch=prefetch)
    assert len(events) == 257 and events[-2] == reason(255)
    assert terminal_status(events[-1]) == "failed"
    assert events[-1]["response"]["error"]["code"] == stall_recovery.STALLED
    assert state["error_kind"] == stall_recovery.STALLED and state["reasoning_only_stall"]
    assert b"future_action" not in raw and b"response.completed" not in raw
    assert sum(terminal_status(event) is not None for event in events) == 1


def test_many_deltas_and_exactly_256_complete_reasoning_items_do_not_trigger():
    delta = {"type": "response.reasoning_summary_text.delta", "delta": "one token"}
    events, state, _ = drive([*([delta] * 2200), *(reason(i) for i in range(256)), DONE])
    assert terminal_status(events[-1]) == "completed" and state["error_kind"] == ""


def test_visible_progress_restarts_counter_but_cannot_restore_replay_permission():
    progress = {"type": "response.output_text.delta", "delta": "Progress"}
    sequence = [*(reason(i) for i in range(180)), progress, *(reason(i) for i in range(180, 360))]
    events, _, _ = drive([*sequence, DONE])
    assert terminal_status(events[-1]) == "completed"
    events, state, _ = drive([*sequence, *(reason(i) for i in range(360, 500)), DONE])
    assert terminal_status(events[-1]) == "failed" and not state["reasoning_only_stall"]


@pytest.mark.parametrize("prefix", [
    {"type": "response.output_item.added", "item": CALL},
    {"type": "response.output_item.done", "item": CALL},
    {"type": "response.function_call_arguments.delta", "delta": "{"},
    {"type": "response.refusal.delta", "delta": "refusal"},
    {"type": "response.in_progress", "response": {"output": [CALL]}},
    {"type": "response.unknown"},
])
def test_action_visible_or_unrecognized_events_poison_even_a_later_reasoning_only_run(prefix):
    events, state, _ = drive([prefix, *(reason(i) for i in range(280))])
    assert terminal_status(events[-1]) == "failed" and not state["reasoning_only_stall"]


def test_marker_is_published_before_failure_is_yielded():
    state = {}
    recorded = []
    state["on_stall"] = lambda: recorded.append(state["error_kind"])

    async def run():
        source = io.BytesIO(wire(reason(i) for i in range(257)))
        async for frame in gateway._relay(source, mode="responses", model="test", response_state=state):
            if b"response.failed" in frame:
                assert recorded == [stall_recovery.STALLED]

    asyncio.run(run())
    assert recorded == [stall_recovery.STALLED]


def test_admission_timeout_signal_reaches_a_shallow_scope_copy_before_cancellation():
    async def run():
        sent, seen = [], []

        async def send(message):
            sent.append(message)

        async def provider(scope, receive, emit):
            copied = dict(scope)
            await emit({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            try:
                await asyncio.Event().wait()
            finally:
                seen.append(copied["_mh_sse_timed_out"].is_set())

        mw = GatewayAdmissionMiddleware(provider, request_timeout=0.025)
        mw._dispatch = provider
        await mw({"path": "/v1/responses", "type": "http", "method": "POST"}, None, send)
        assert seen == [True] and not sent[-1]["more_body"]
        assert b"request_timeout" in sent[-1]["body"]

    asyncio.run(run())


def test_client_cancellation_does_not_set_the_gateway_timeout_signal():
    async def run():
        started = asyncio.Event()
        seen = []

        async def send(message):
            assert message["type"] == "http.response.start"
            started.set()

        async def provider(scope, receive, emit):
            await emit({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            try:
                await asyncio.Event().wait()
            finally:
                seen.append(scope["_mh_sse_timed_out"].is_set())

        mw = GatewayAdmissionMiddleware(provider, request_timeout=30)
        mw._dispatch = provider
        task = asyncio.create_task(mw({"path": "/v1/responses", "type": "http", "method": "POST"}, None, send))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen == [False]

    asyncio.run(run())


def chain(count):
    items = [TASK]
    for i in range(count):
        items.extend([{"type": "custom_tool_call", "name": "read", "input": "read file", "call_id": f"id{i}"},
                      {"type": "custom_tool_call_output", "call_id": f"id{i}", "output": f"complete receipt {i}"}])
    return items


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(stall_recovery, "turns", stall_recovery.FailedTurns())
    for key in ("XINGCHI_COMPACT_TAIL_TURNS", "XINGCHI_COMPACT_TAIL_GROUPS", "XINGCHI_COMPACT_TAIL_CALLS",
                "XINGCHI_COMPACT_MODE_FILE", "XINGCHI_RETRY_BUDGET_SECONDS",
                "XINGCHI_KEEP_HISTORY_REASONING", "XINGCHI_TURN_GUARD", "XINGCHI_COMPACT_TURNS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XINGCHI_OBSERVE", "0")
    monkeypatch.setenv("XINGCHI_STRICT_BUDGET", "0")
    monkeypatch.setenv("XINGCHI_FOLD_TOOLS", "1")
    monkeypatch.setenv("XINGCHI_FOLD_HEADROOM", "5")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "fold")
    state = SimpleNamespace(attempts=[], prefix=[], count=92, tools=TOOLS, repeat=False, error=None,
                            extra=[], owner=SimpleNamespace(id=9001), at_deadline=False, scopes=[],
                            headers={"session-id": "fixture-session", "thread-id": "fixture-thread",
                                     "x-codex-turn-metadata": '{"turn_id":"fixture-turn"}'})
    account = SimpleNamespace(id=9002)
    lease = SimpleNamespace(release=lambda: None)
    monkeypatch.setattr(gateway, "_select_held_account", lambda *a, **kw: (
        account, {"key": "fixture", "affinity_selection_identity": 0}, lease))
    monkeypatch.setattr(gateway.xaccounts, "account_identity_of", lambda *_: 0)
    monkeypatch.setattr(gateway.xaccounts, "inflight_of", lambda *_: 1)
    monkeypatch.setattr(gateway, "_resolve_egress", lambda *_: ("", 0))
    monkeypatch.setattr(gateway, "_no_account_message", lambda **kwargs: "synthetic failure")
    monkeypatch.setattr(gateway, "_upstream_guard", lambda: None)
    monkeypatch.setattr(gateway, "_learned_turn_limit", lambda *a, **kw: 0)
    for name in ("_account_action", "_commit_affinity", "_bill", "_invalidate_balance_failure",
                 "_clear_balance_failure_strikes_on_success"):
        monkeypatch.setattr(gateway, name, lambda *a, **kw: None)

    def open_stream(path, body, key, **kwargs):
        state.attempts.append(body)
        if len(state.attempts) == 1 or state.repeat:
            if state.at_deadline:
                state.scopes[-1]["_mh_sse_timed_out"].set()
                return io.BytesIO(b": partial\n\n")
            return io.BytesIO(wire([*state.prefix, *(reason(i) for i in range(280))]))
        if state.error:
            raise state.error
        return io.BytesIO(wire([DONE]))

    monkeypatch.setattr(gateway.client, "open_stream", open_stream)
    app = FastAPI()

    @app.post("/v1/responses")
    async def forward(request: Request):
        request.scope.setdefault("_mh_sse_timed_out", asyncio.Event())
        state.scopes.append(request.scope)
        return await gateway._forward(request, request.url.path, await request.json(),
                                      mode="responses", api_key=state.owner)

    with TestClient(app) as client:
        state.app = app

        def post(*, appended=(), **fields):
            return client.post("/v1/responses", headers=state.headers, json={
                "stream": True, "model": "test", "tools": state.tools,
                "input": [*state.extra, *chain(state.count), *appended], **fields})
        state.post = post
        yield state


@pytest.mark.parametrize("count", [92, 99, 100, 124])
def test_only_one_client_retry_with_fewer_actual_calls_and_preserved_receipts(site, count):
    site.count = count
    assert b"upstream_reasoning_stalled" in site.post().content
    retry = site.post(appended=[reason(i)["item"] for i in range(256)])
    assert retry.status_code == 200 and b"response.completed" in retry.content
    assert retry.headers["X-Xingchi-Stall-Recovery"] == "folded"
    before, after = (item["input"] for item in site.attempts)
    assert 65 <= compaction.count_tool_calls(after) < compaction.count_tool_calls(before)
    assert after[-130:] == before[-130:] == chain(count)[-130:]
    assert not compaction.validate(after) and "complete receipt 0" in json.dumps(after)
    assert TASK in after and site.attempts[-1]["tools"] == TOOLS
    assert site.post().status_code == 409 and len(site.attempts) == 2
    assert site.post(appended=[{"role": "user", "content": "Continue."}]).status_code == 200


def test_checkpoint_retry_preserves_corrections_and_recent_native_calls(site, monkeypatch):
    monkeypatch.setenv("XINGCHI_TURN_GUARD", "checkpoint")
    correction = {"role": "user", "content": "Keep my pending changes."}
    assert b"upstream_reasoning_stalled" in site.post(appended=[correction]).content
    assert site.post(appended=[correction]).status_code == 200
    before, after = (item["input"] for item in site.attempts)
    assert 12 <= compaction.count_tool_calls(after) < compaction.count_tool_calls(before)
    assert TASK in after and after[-25:] == [*chain(site.count)[-24:], correction]
    assert not compaction.validate(after)


@pytest.mark.parametrize("case", [
    "text", "tool", "early_tool", "unknown", "hosted", "hosted_history", "background", "store",
    "no_reduction", "default_headroom", "default_budget", "no_archive", "budget", "off", "timeout", "short",
])
def test_effects_or_ineligible_requests_are_blocked_without_reopening(site, case, monkeypatch):
    if case == "text":
        site.prefix = [{"type": "response.output_text.delta", "delta": "progress"}]
    if case in {"tool", "early_tool"}:
        phase = "done" if case == "tool" else "added"
        site.prefix = [{"type": f"response.output_item.{phase}", "item": CALL}]
    if case == "unknown":
        site.prefix = [{"type": "response.future_operation"}]
    if case == "hosted":
        site.tools = [{"type": "web_search"}]
    if case == "hosted_history":
        site.extra = [{"type": "additional_tools", "role": "developer", "tools": [{"type": "web_search"}]}]
    if case == "no_reduction":
        monkeypatch.setenv("XINGCHI_COMPACT_TAIL_CALLS", "100")
    if case == "default_headroom":
        monkeypatch.delenv("XINGCHI_FOLD_HEADROOM")
    if case == "default_budget":
        monkeypatch.delenv("XINGCHI_STRICT_BUDGET")
    if case == "no_archive":
        monkeypatch.setenv("XINGCHI_FOLD_TOOLS", "0")
    if case == "off":
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", "off")
    if case == "short":
        site.count = 1
    site.at_deadline = case == "timeout"
    fields = {case: True} if case in ("background", "store") else {}
    first = site.post(**fields)
    assert first.status_code == 200
    if not site.at_deadline:
        assert b"upstream_reasoning_stalled" in first.content
    if case == "budget":
        monkeypatch.setenv("XINGCHI_RETRY_BUDGET_SECONDS", "0")
    for extra in ([], [reason(i)["item"] for i in range(256)]):
        denied = site.post(appended=extra, **fields)
        assert denied.status_code == 409 and denied.headers["x-should-retry"] == "false"
        expected = "request_timeout" if site.at_deadline else stall_recovery.STALLED
        assert denied.json()["error"]["code"] == expected
    assert len(site.attempts) == 1


@pytest.mark.parametrize("error", [0, 400, 413, 503, "loop", "transport"])
def test_recovery_never_nests_http_transport_or_second_stall_retries(site, error):
    if error == "loop":
        site.error = gateway.client.UpstreamError(502, '{"error":{"message":"loop detected"}}')
    elif error == "transport":
        site.error = ConnectionResetError("synthetic connection reset")
    elif error:
        site.error = gateway.client.UpstreamError(error, '{"error":{"code":"session_turn_limit_exceeded"}}')
    else:
        site.repeat = True
    assert b"upstream_reasoning_stalled" in site.post().content
    second = site.post()
    if not error:
        assert b"upstream_reasoning_stalled" in second.content
    elif isinstance(error, int):
        assert second.status_code == error
    else:
        assert second.status_code >= 400
    assert site.post().status_code == 409 and len(site.attempts) == 2


def test_changed_turn_or_owner_and_successful_turn_are_independent(site):
    site.count = 1
    assert b"upstream_reasoning_stalled" in site.post().content
    assert site.post().status_code == 409
    site.headers["x-codex-turn-metadata"] = '{"turn_id":"new-turn"}'
    assert site.post().status_code == site.post().status_code == 200
    site.headers["x-codex-turn-metadata"] = '{"turn_id":"fixture-turn"}'
    site.owner.id += 1
    assert site.post().status_code == 200 and len(site.attempts) == 4


def test_real_middleware_cancellation_marks_only_timed_out_stream(site, monkeypatch):
    async def stalled_relay(*args, **kwargs):
        yield b": ping\n\n"
        await asyncio.Event().wait()

    site.count = 1
    monkeypatch.setattr(gateway, "_relay", stalled_relay)
    middleware = GatewayAdmissionMiddleware(site.app, request_timeout=1.0)
    middleware._dispatch = site.app
    body = {"stream": True, "model": "test", "tools": site.tools, "input": chain(site.count)}
    with TestClient(middleware) as client:
        first = client.post("/v1/responses", headers=site.headers, json=body)
    assert first.status_code == 200 and b"request_timeout" in first.content
    assert site.scopes[0]["_mh_sse_timed_out"].is_set()
    denied = site.post()
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "request_timeout"
    assert len(site.attempts) == 1


def test_expired_worker_never_opens_after_queue_delay(site):
    with pytest.raises(stall_recovery.Blocked):
        gateway._open_retry("/v1/responses", {"input": chain(2)}, "fixture",
                            deadline=time.perf_counter() - 1)
    assert site.attempts == []


def test_expiration_during_planning_does_not_authorize_a_late_send(site, monkeypatch):
    assert b"upstream_reasoning_stalled" in site.post().content
    original = gateway._with_tool_headroom

    def expire(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get("stalled_calls"):
            monkeypatch.setattr(gateway, "time", SimpleNamespace(perf_counter=lambda: float("inf"),
                                                                  monotonic=time.monotonic, time=time.time))
        return result

    monkeypatch.setattr(gateway, "_with_tool_headroom", expire)
    assert site.post().status_code == 409 and len(site.attempts) == 1


def test_inflated_archive_must_fit_the_same_context_budget(site, monkeypatch):
    from admin.platform.xingchi.services import fit_context
    site.count = 95
    budget = fit_context.estimate_tokens({"input": chain(site.count), "tools": TOOLS}) + 1
    monkeypatch.setenv(fit_context.BUDGET_ENV, str(budget))
    assert b"upstream_reasoning_stalled" in site.post().content
    assert site.post().status_code == 409 and len(site.attempts) == 1


@pytest.mark.parametrize("failure", ["upstream_loop", "upstream_stream_read_error", "timeout"])
def test_prefetch_failure_never_restarts_a_recovery(site, monkeypatch, failure):
    assert b"upstream_reasoning_stalled" in site.post().content
    monkeypatch.setattr(gateway, "first_byte_seconds", lambda: 2)
    monkeypatch.setattr(gateway, "content_gate_seconds", lambda: 2)

    async def peek(resp, **kwargs):
        if failure == "timeout":
            return None, None
        return wire([{"type": "response.failed", "response": {
            "status": "failed", "error": {"code": failure, "message": failure}}}]), None

    monkeypatch.setattr(gateway, "_peek_first_content", peek)
    result = site.post()
    if failure == "timeout":
        assert result.status_code == 504
    else:
        assert failure.encode() in result.content and b"response.completed" not in result.content
    assert site.post().status_code == 409 and len(site.attempts) == 2


def test_upstream_supplied_error_cannot_mint_permission_to_retry(site):
    site.prefix = [{"type": "response.failed", "response": {
        "status": "failed", "error": {"code": stall_recovery.STALLED, "message": "synthetic"}}}]
    assert b"upstream_reasoning_stalled" in site.post().content
    assert site.post().status_code == 409 and len(site.attempts) == 1


@pytest.mark.parametrize(("first", "second"), [("fold", "off"), ("off", "fold")])
def test_recovery_requires_opt_in_on_both_requests(site, monkeypatch, first, second):
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", first)
    assert b"upstream_reasoning_stalled" in site.post().content
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", second)
    assert site.post().status_code == 409 and len(site.attempts) == 1


def test_reduced_but_missing_original_task_is_not_a_safe_recovery(site, monkeypatch):
    assert b"upstream_reasoning_stalled" in site.post().content
    original = gateway._with_tool_headroom

    def lossy(*args, **kwargs):
        packed, stats = original(*args, **kwargs)
        if kwargs.get("stalled_calls"):
            packed = {**packed, "input": [item for item in packed["input"] if item != TASK]}
        return packed, stats

    monkeypatch.setattr(gateway, "_with_tool_headroom", lossy)
    assert site.post().status_code == 409 and len(site.attempts) == 1


@pytest.mark.parametrize("prefix", [b"", wire([{"type": "response.created", "response": {"output": []}}])])
def test_prefetch_eof_is_consumed_once_without_replaying_recovery(site, monkeypatch, prefix):
    assert b"upstream_reasoning_stalled" in site.post().content
    monkeypatch.setattr(gateway, "first_byte_seconds", lambda: 5)
    monkeypatch.setattr(gateway, "content_gate_seconds", lambda: 5)
    monkeypatch.setattr(gateway, "first_event_guard_seconds", lambda: 2)

    class Ended:
        reads = closes = 0

        def read1(self, _size):
            self.reads += 1
            if prefix and self.reads == 1:
                return prefix
            if self.reads == 1 + bool(prefix):
                return b""
            raise AssertionError("read after EOF")

        def close(self):
            self.closes += 1

    source = Ended()

    def open_stream(path, body, key, **kwargs):
        site.attempts.append(body)
        return source

    monkeypatch.setattr(gateway.client, "open_stream", open_stream)
    result = site.post()
    assert result.status_code == 200
    assert result.content.startswith(prefix)
    assert result.content.count(b"response.failed") == 1
    assert b"upstream_incomplete_stream" in result.content and b"response.completed" not in result.content
    assert source.reads == 1 + bool(prefix) and source.closes == 1
    assert site.post().status_code == 409 and len(site.attempts) == 2


def test_withheld_tool_progress_cannot_mark_a_stall_recoverable():
    source = io.BytesIO(wire([reason(i) for i in range(257)]))
    source.reasoning_only = False
    state = {}

    async def check():
        return b"".join([part async for part in gateway._relay(
            source, mode="responses", model="test", response_state=state)])

    raw = asyncio.run(check())
    assert source.closed and raw.count(b"response.failed") == 1
    assert state["error_kind"] == stall_recovery.STALLED
    assert state["reasoning_only_stall"] is False
