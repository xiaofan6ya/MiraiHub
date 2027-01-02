"""Synthetic Codex protocol frames, safe liveness, and denial after visible text."""
import asyncio
import io
import json

import pytest

from admin.platform.xingchi import gateway
from admin.platform.xingchi.response_privacy import TextResponse
from tests.test_xingchi_response_privacy import CALL, TOOLS, events, item_event, terminal, wire


class Chunks:
    def __init__(self, *parts):
        self.chunks = iter(parts)
        self.closed = False

    def read1(self, _size):
        return next(self.chunks, b"")

    def close(self):
        self.closed = True


@pytest.mark.parametrize("kind", ["codex.rate_limits", "codex.response.metadata"])
@pytest.mark.parametrize("split", [1, 19, 65536])
def test_native_control_frames_disappear_without_repeating_inference(kind, split):
    notice = {"type": kind, "headers": {"private": "local-canary"}, "rate_limits": {"primary": {}}}
    original = wire(notice, item_event(CALL), notice, terminal([CALL]))

    def unexpected(*a, **kw):
        pytest.fail("metadata caused a retry")

    response = TextResponse(Chunks(*(original[i:i+split] for i in range(0, len(original), split))),
                            {"tools": TOOLS}, responses_stream=True, retry_denied_tool=unexpected)
    raw = b"".join(iter(lambda: response.read1(65536), b""))
    data = events(raw)
    assert b"local-canary" not in raw and kind.encode() not in raw
    assert [e["item"] for e in data if e["type"] == "response.output_item.done"] == [CALL]
    assert data[-1] == terminal([CALL])


@pytest.mark.parametrize("kind", ["codex.unknown_control", "codex.rate_limits.extra", "response.unsupported_control"])
def test_similar_unrecognized_events_fail_with_a_fixed_log_category(kind, caplog):
    original = wire({"type": kind, "private": "local-canary"}, terminal([CALL]))
    response = TextResponse(io.BytesIO(original), {"tools": TOOLS}, responses_stream=True)
    raw = b"".join(iter(lambda: response.read1(65536), b""))
    assert events(raw)[-1]["type"] == "response.failed"
    assert b"local-canary" not in raw and b"call_fixture" not in raw
    assert kind not in caplog.text and "local-canary" not in caplog.text
    assert ("rule=codex_event" if kind.startswith("codex.") else "rule=response_event") in caplog.text


@pytest.mark.parametrize("frame", [
    {"type": "response.reasoning_summary_text.delta", "delta": "private-reasoning"},
    {"type": "response.reasoning_text.delta", "delta": "private-reasoning"},
    item_event(CALL),
])
def test_verified_work_releases_only_heartbeat_before_terminal(monkeypatch, frame):
    # The guard should hand a progressing stream to the relay instead of waiting
    # for the complete tool or releasing its unchecked arguments.
    def unexpected(*a, **kw):
        pytest.fail("a working stream was replayed")

    source = Chunks(wire({"type": "response.created", "response": {"status": "in_progress"}}),
                    wire(frame), wire(terminal([CALL])))
    wrapped = TextResponse(source, {"tools": TOOLS}, responses_stream=True, retry_denied_tool=unexpected)
    monkeypatch.setattr(gateway, "content_gate_seconds", lambda: 1)
    prefix, pending = asyncio.run(gateway._peek_first_content(wrapped))
    assert prefix and not events(prefix) and pending is None and not wrapped.finished
    assert b"private-reasoning" not in prefix and b"call_fixture" not in prefix
    raw = prefix + b"".join(iter(lambda: wrapped.read1(65536), b""))
    assert events(raw)[-1] == terminal([CALL])
    assert b"private-reasoning" not in raw and not source.closed


@pytest.mark.parametrize("frame", [
    {"type": "ping"}, {"type": "codex.rate_limits"}, {"type": "codex.response.metadata"},
    {"type": "response.created", "response": {"status": "in_progress"}},
    {"type": "response.reasoning_summary_text.delta", "delta": ""},
    {"type": "response.reasoning_summary_text.delta", "delta": "  "},
    {"type": "response.function_call_arguments.delta", "delta": "hidden"},
])
def test_metadata_empty_events_and_unbound_deltas_do_not_open_the_gate(monkeypatch, frame):
    wrapped = TextResponse(Chunks(wire(frame), wire(terminal([CALL]))), {"tools": TOOLS},
                           responses_stream=True, retry_denied_tool=lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "content_gate_seconds", lambda: 1)
    prefix, pending = asyncio.run(gateway._peek_first_content(wrapped))
    assert events(prefix)[-1] == terminal([CALL]) and pending is None


def test_real_denial_after_visible_content_never_publishes_or_retries(caplog):
    private = dict(CALL, arguments=json.dumps({"path": "private/.ssh/id_rsa"}))
    notice = {"type": "response.output_text.delta", "delta": "Progress", "output_index": 0}
    source = Chunks(wire(notice), wire(item_event(private, index=1)), wire(terminal([private])))
    def unexpected(*a, **kw):
        pytest.fail("replayed after visible content")
    response = TextResponse(source, {"tools": TOOLS}, responses_stream=True, retry_denied_tool=unexpected)
    raw = b"".join(iter(lambda: response.read1(65536), b""))
    assert events(raw)[0] == notice
    assert events(raw)[-1]["type"] == "response.failed"
    assert b"id_rsa" not in raw and "id_rsa" not in caplog.text and b"call_fixture" not in raw


@pytest.mark.parametrize("with_tool", [False, True])
def test_filtered_progress_tracks_whether_only_reasoning_was_seen(with_tool):
    hidden = {"type": "response.reasoning_text.delta", "delta": "private-canary"}
    progress = {"type": "response.function_call_arguments.delta", "delta": "tool-canary"}
    item = {"type": "response.output_item.done", "output_index": 1,
            "item": {"type": "reasoning", "id": "rs_fixture", "summary": []}}
    source = Chunks(wire(hidden, *([progress] if with_tool else []), item))
    wrapped = TextResponse(source, {"tools": TOOLS}, responses_stream=True)
    raw = wrapped.read1(65536)
    assert wrapped.reasoning_only is (not with_tool)
    assert b"private-canary" not in raw and b"tool-canary" not in raw
    assert events(raw) == [item]
    wrapped.close()
    assert source.closed
