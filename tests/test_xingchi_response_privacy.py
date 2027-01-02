"""Exercise the Xingchi response boundary with synthetic wire objects only."""
import io
import json
from types import SimpleNamespace

import pytest

from admin.platform.privacy_contract import PrivacyBlocked, PrivacyModuleUnavailable
from admin.platform.xingchi import privacy_settings
from admin.platform.xingchi.core import client
from admin.platform.xingchi.response_privacy import TextResponse, public_error
from admin.platform.xingchi.response_stream import SSEDecoder
from tests.test_xingchi_privacy import boundary, privacy_database


TOOLS = [{"type": "function", "name": "read_file"}, {"type": "function", "name": "list_files"}]
CALL = {"type": "function_call", "id": "fc_fixture", "call_id": "call_fixture", "name": "read_file",
        "status": "completed", "arguments": '{"path":"src/README.md"}'}
BLOCKED = "xingchi_upstream_action_blocked"


def wire(*events):
    return b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)


def events(raw):
    return list(SSEDecoder().feed(raw, final=True))


def item_event(item, *, done=True, index=0, **fields):
    return {"type": "response.output_item.done" if done else "response.output_item.added",
            "output_index": index, "item": item, **fields}


def terminal(output, **fields):
    return {"type": "response.completed", "response": {
        "id": "resp_fixture", "status": "completed", "output": output, **fields}}


def projection(raw, options=None, **kwargs):
    wrapped = TextResponse(io.BytesIO(raw), {"tools": TOOLS, **(options or {})}, **kwargs)
    chunks = iter(lambda: wrapped.read1(37), b"")
    return list(SSEDecoder().feed(b"".join(chunks), final=True))


@pytest.mark.parametrize("choice,allowed", [
    (None, True), ("auto", True), ("required", True), ("none", False),
    ({"type": "function", "name": "read_file"}, True),
    ({"type": "function", "name": "list_files"}, False),
    ({"type": "custom", "name": "read_file"}, False),
    ({"type": "allowed_tools", "mode": "auto", "tools": TOOLS[:1]}, True),
    ({"type": "allowed_tools", "mode": "required", "tools": TOOLS[1:]}, False),
    ({"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": TOOLS[:1]}}, True),
    ({"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": []}}, False),
    ({"type": "allowed_tools", "mode": "auto", "tools": TOOLS[:1],
      "allowed_tools": {"mode": "auto", "tools": TOOLS[1:]}}, False),
    ({"type": "function", "name": "read_file", "tools": TOOLS[1:]}, False),
])
@pytest.mark.parametrize("source", ["item", "terminal", "json"])
def test_declared_tools_are_restricted_by_client_selection(choice, allowed, source):
    completed = terminal([CALL])
    if source == "json":
        raw = json.dumps(completed["response"]).encode()
    elif source == "terminal":
        raw = wire(completed)
    else:
        raw = wire(item_event(CALL), completed)
    options = {"tool_choice": choice} if choice is not None else {}
    events = projection(raw, options)
    if allowed:
        assert events[-1]["response"]["output"] == [CALL]
    else:
        assert [event["type"] for event in events] == ["error"]
        assert events[0]["error"]["code"] == BLOCKED
        assert CALL["call_id"] not in json.dumps(events)


@pytest.mark.parametrize("raw", [
    wire(item_event({**CALL, "status": "in_progress"}), terminal([CALL])),
    wire(terminal([{**CALL, "status": "incomplete"}])),
    wire(item_event({**CALL, "status": "in_progress", "arguments": ""}, done=False)),
    wire(item_event(CALL)),
    wire(item_event(CALL), terminal([])),
    wire(item_event(CALL, item_id="fc_conflict"), terminal([CALL])),
    wire(item_event(CALL, call_id="call_conflict"), terminal([CALL])),
    wire(item_event({**CALL, "arguments": "", "status": "in_progress"}, done=False),
         item_event({**CALL, "name": "list_files"}), terminal([CALL])),
    wire(item_event(CALL), terminal([{**CALL, "call_id": "call_conflict"}])),
    wire(item_event(CALL), terminal([{**CALL, "id": "fc_conflict"}])),
    wire(item_event(CALL), terminal([{**CALL, "arguments": '{}'}])),
    wire(item_event(CALL), item_event(CALL, index=1), terminal([CALL, CALL])),
    wire(terminal([CALL, {**CALL, "call_id": "call_other"}])),
    wire(item_event(CALL), terminal([CALL], status="failed")),
    wire(terminal([{**CALL, "namespace": "unrequested"}])),
])
def test_unfinished_or_conflicting_invocations_do_not_escape(raw):
    events = projection(raw)
    assert events[-1]["error"]["code"] in (BLOCKED, "upstream_protocol_error")
    assert all("item" not in event for event in events)
    assert CALL["call_id"] not in json.dumps(events)


def test_duplicate_done_and_terminal_snapshot_do_not_repeat_invocation():
    added = item_event({**CALL, "status": "in_progress", "arguments": ""}, done=False)
    done = item_event(CALL)
    events = projection(wire(added, done, done, terminal([CALL])))
    assert [event["type"] for event in events] == [
        "response.output_item.added", "response.function_call_arguments.delta",
        "response.function_call_arguments.done", "response.output_item.done", "response.completed",
    ]
    assert events[-2]["item"] == events[-1]["response"]["output"][0] == CALL


def test_call_id_and_output_id_cannot_alias_another_item():
    message = {"type": "message", "id": CALL["id"], "role": "assistant",
               "content": [{"type": "output_text", "text": "Still visible."}]}
    events = projection(wire(item_event(CALL), terminal([CALL, message])))
    assert [event["type"] for event in events] == ["error"]
    assert events[0]["error"]["code"] == BLOCKED


@pytest.mark.parametrize("allow_parallel", [False, True])
def test_parallel_calls_follow_the_client_selection(allow_parallel):
    second = {**CALL, "id": "fc_second", "call_id": "call_second"}
    events = projection(wire(terminal([CALL, second])), {"parallel_tool_calls": allow_parallel})
    if allow_parallel:
        assert events[-1]["response"]["output"] == [CALL, second]
    else:
        assert [event["type"] for event in events] == ["error"]
        assert events[0]["error"]["code"] == BLOCKED


def test_custom_call_retains_the_complete_input_once():
    call = {"type": "custom_tool_call", "id": "ct_fixture", "call_id": "call_custom",
            "name": "format_note", "input": "format this synthetic note"}
    tool = {"type": "custom", "name": "format_note"}
    events = projection(wire(item_event(call), item_event(call), terminal([call])),
                        {"tools": [tool], "tool_choice": tool})
    assert [event["type"] for event in events] == [
        "response.output_item.added", "response.custom_tool_call_input.delta",
        "response.custom_tool_call_input.done", "response.output_item.done", "response.completed",
    ]
    assert events[-2]["item"] == events[-1]["response"]["output"][0] == call


@pytest.mark.parametrize("overrides", [{}, {"env": {}}, {"user": "example-user"},
                                       {"env": {"DISPLAY": "fixture"}}])
def test_legacy_local_shell_cannot_change_its_user_or_environment(overrides):
    call = {"type": "local_shell_call", "id": "ls_fixture", "call_id": "call_local_shell",
            "action": {"type": "exec", "command": ["echo", "ordinary"], **overrides}}
    tool = {"type": "local_shell"}
    events = projection(wire(terminal([call])), {"tools": [tool], "tool_choice": tool})
    if overrides.get("user") or overrides.get("env"):
        assert [event["type"] for event in events] == ["error"]
        assert events[0]["error"]["code"] == BLOCKED
    else:
        assert events[-1]["response"]["output"] == [call]


def test_upstream_error_after_provisional_tool_preserves_error_code_without_tools():
    events = projection(wire(item_event(CALL), {"type": "error",
        "error": {"code": "stream_timeout", "message": "untrusted diagnostic"}}))
    assert [event["type"] for event in events] == ["error"]
    assert events[0]["error"]["code"] == "stream_timeout"
    assert "untrusted" not in json.dumps(events)


def test_plain_text_streams_before_any_complete_tool_call_is_published():
    done = item_event(CALL)
    text = {"type": "response.output_text.delta", "output_index": 1, "item_id": "msg_fixture",
            "content_index": 0, "delta": "Ordinary work continues."}
    source = SimpleNamespace(read1=lambda _size: next(chunks), close=lambda: None)
    chunks = iter([wire(done, text), wire(terminal([CALL]))])
    wrapper = TextResponse(source, {"tools": TOOLS})
    first_frames = list(SSEDecoder().feed(wrapper.read1(8192), final=True))
    assert first_frames == [text]
    next_frames = list(SSEDecoder().feed(wrapper.read1(8192), final=True))
    assert next_frames[-2]["item"] == CALL


def test_lifecycle_cannot_publish_an_executable_preview():
    prelude = {"type": "response.in_progress", "response": {
        "id": "resp_fixture", "status": "in_progress", "output": [CALL]}}
    events = projection(wire(prelude, terminal([CALL])))
    assert CALL["call_id"] not in json.dumps(events[0])
    assert events[1]["response"]["output"] == [CALL]


@pytest.mark.parametrize("source", ["sse", "json"])
def test_gateway_response_id_replaces_upstream_only_response_id(source):
    snapshot = terminal([CALL, {"type": "message", "id": "msg_fixture", "role": "assistant",
        "phase": "commentary", "content": [{"type": "output_text", "text": "Still visible."}]}])
    if source == "json":
        raw = json.dumps(snapshot["response"]).encode()
    else:
        started = {"type": "response.created", "response": {
            "id": "resp_provider_created", "status": "in_progress", "output": []}}
        raw = wire(started, snapshot)
    events = projection(raw, response_id="resp_gateway_fixture")
    assert all(event["response"]["id"] == "resp_gateway_fixture" for event in events)
    assert events[-1]["response"]["output"][0] == CALL
    assert events[-1]["response"]["output"][1]["phase"] == "commentary"


def test_repeated_json_object_keys_are_rejected_at_both_levels():
    for raw in (wire(terminal([CALL])), json.dumps(terminal([CALL])["response"]).encode()):
        duplicated_wire = raw.replace(b'"name": "read_file"', b'"name": "list_files", "name": "read_file"')
        events = projection(duplicated_wire)
        assert events[-1]["type"] == "error" and CALL["call_id"] not in json.dumps(events)
    duplicated_arguments = {**CALL, "arguments": '{"path":"src/main.py","path":"src/README.md"}'}
    events = projection(wire(terminal([duplicated_arguments])))
    assert events[-1]["error"]["code"] == BLOCKED


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("selection,allowed", [("none", False), ("auto", True), ("named", True),
    ("allowed_tools", False)])
def test_selection_is_enforced_after_the_normal_ingress_conversion(boundary, monkeypatch, stream, mode,
                                                                    selection, allowed, privacy_database):
    privacy_settings.set_mode("normal")
    raw = wire(item_event(CALL), item_event(CALL), terminal([CALL]))
    monkeypatch.setattr(client, "_opener", lambda *args, **kwargs: SimpleNamespace(open=lambda *_a, **_kw: io.BytesIO(raw)))
    local, _sent = boundary
    body = {"stream": stream, "tool_choice": selection}
    if mode == "responses":
        body.update(input="Synthetic work", tools=TOOLS)
        path = "/v1/responses"
    else:
        body.update(messages=[{"role": "user", "content": "Synthetic work"}],
                    tools=[{"type": "function", "function": {"name": tool["name"]}} for tool in TOOLS])
        path = "/v1/chat/completions"
    if selection == "named":
        body["tool_choice"] = body["tools"][0]
    elif selection == "allowed_tools":
        allowed_tools = {"mode": "auto", "tools": body["tools"][1:]}
        if mode == "chat":
            allowed_tools = {"allowed_tools": allowed_tools}
        body["tool_choice"] = {"type": "allowed_tools", **allowed_tools}
    response = local.post(path, json=body)
    if allowed:
        assert response.status_code == 200, response.text
        assert BLOCKED not in response.text
        expected_count = 3 if stream and mode == "responses" else 1
        assert response.text.count(CALL["call_id"]) == expected_count
    else:
        expected = "invalid_prompt" if stream and mode == "responses" else BLOCKED
        assert expected in response.text
        assert CALL["call_id"] not in response.text


def test_xingchi_stream_metadata_is_ignored_without_interrupting_text():
    added_metadata = {"type": "response.metadata", "metadata": {"instructions": "synthetic private canary"}}
    delta = {"type": "response.output_text.delta", "item_id": "message_fixture", "output_index": 0,
             "content_index": 0, "delta": "READY"}
    events = projection(wire(added_metadata, delta, terminal([])))
    assert [event["type"] for event in events] == ["response.output_text.delta", "response.completed"]
    assert events[0]["delta"] == "READY"
    assert "synthetic private canary" not in json.dumps(events)

@pytest.mark.parametrize(("details", "expected"), [
    ({"code": "fixture_canary", "type": "fixture_canary"}, "upstream_error"),
    ({"code": {"private": "fixture_canary"}}, "upstream_error"),
    ({"code": "stream_timeout"}, "stream_timeout"),
    ({"code": "fixture_canary", "type": "rate_limit_error"}, "rate_limit_exceeded"),
    ({"code": 429, "error": {"code": "site_rate_limited"}}, "site_rate_limited"),
    ({"code": "upstream_error", "message": "Loop detected fixture_canary"}, "upstream_loop"),
])
def test_public_errors_preserve_only_known_categories(details, expected):
    provider = {"message": "fixture_canary", "retryAfter": 1.25, **details}
    exposed = public_error(provider)
    assert exposed["code"] == expected
    assert "fixture_canary" not in json.dumps(exposed)
    if expected in {"rate_limit_exceeded", "site_rate_limited"}:
        assert exposed["retry_after"] == 2
    else:
        assert "retry_after" not in exposed


@pytest.mark.parametrize("invalid", [True, -1, "nan", "inf", [], {}])
def test_invalid_provider_delay_is_ignored(invalid):
    assert "retry_after" not in public_error({"code": "rate_limited", "retry_after": invalid})


class BufferedRestorer:
    """Model a writer that may withhold any prefix until a complete placeholder arrives."""

    def __init__(self, *, fail_at=None):
        self.fail_at = fail_at
        self.parts = bytearray()
        self.frames = []
        self.drained = False
        self.closed = False
        self.completed = False

    def feed(self, raw, *, sse):
        if self.fail_at == "feed":
            raise PrivacyModuleUnavailable("private-writer-diagnostic")
        self.parts.extend(raw)
        self.frames.append(sse)
        if sse and self.parts.endswith(b"\n\n"):
            return self._restore()
        return b""

    def _restore(self):
        clean = bytes(self.parts).replace(b"MASKED_FIXTURE", b"restored-fixture")
        self.parts.clear()
        return clean

    def drain(self):
        if self.fail_at == "drain":
            raise PrivacyBlocked("private-writer-diagnostic")
        self.drained = True
        return self._restore()

    def close(self, *, completed=False):
        if not self.closed:
            self.closed = True
            self.completed = completed


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("read_size", [1, 17, 65536])
def test_restore_before_parsing_even_across_read_boundaries(stream, read_size):
    writer = BufferedRestorer()
    item = {**CALL, "arguments": json.dumps({"path": "MASKED_FIXTURE"})}
    raw = wire(terminal([item])) if stream else json.dumps(terminal([item])["response"]).encode()
    reader = TextResponse(io.BytesIO(raw), {"tools": TOOLS}, native_writer=writer, responses_stream=True)
    data = b"".join(iter(lambda: reader.read1(read_size), b""))
    supplied = [row["item"] for row in events(data) if row["type"] == "response.output_item.done"]
    assert supplied == [dict(item, arguments=json.dumps({"path": "restored-fixture"}))]
    assert writer.frames and set(writer.frames) == {stream}
    assert b"MASKED_FIXTURE" not in data and writer.drained and writer.completed
    reader.close()
    assert writer.closed


@pytest.mark.parametrize("fail_at", ["feed", "drain"])
@pytest.mark.parametrize("stream", [False, True])
def test_writer_failure_releases_no_unverified_call_and_does_not_replay(fail_at, stream, caplog):
    writer = BufferedRestorer(fail_at=fail_at)
    item = {**CALL, "arguments": json.dumps({"path": "MASKED_FIXTURE"})}
    raw = wire(terminal([item])) if stream else json.dumps(terminal([item])["response"]).encode()
    reader = TextResponse(io.BytesIO(raw), {"tools": TOOLS}, native_writer=writer, responses_stream=True,
                          retry_denied_tool=lambda *a, **kw: pytest.fail("a failed writer cannot be reused"))
    try:
        data = b"".join(iter(lambda: reader.read1(19), b""))
        assert [event["type"] for event in events(data)] == ["response.failed"]
        for marker in ("private-writer-diagnostic", "MASKED_FIXTURE", "restored-fixture", CALL["call_id"]):
            assert marker not in data.decode() + caplog.text
    finally:
        reader.close()
    assert writer.closed and not writer.completed


def test_restoration_does_not_grant_an_undeclared_capability():
    writer = BufferedRestorer()
    payload = wire(terminal([CALL]))
    reader = TextResponse(io.BytesIO(payload), {"tools": TOOLS[1:]}, native_writer=writer)
    try:
        data = b"".join(iter(lambda: reader.read1(19), b""))
        assert events(data)[-1]["error"]["code"] == BLOCKED
        assert CALL["call_id"].encode() not in data
    finally:
        reader.close()
    assert writer.closed and not writer.completed

@pytest.mark.parametrize("stream", [False, True])
def test_response_enum_fields_do_not_copy_free_form_metadata(stream):
    marker = "provider_fixture_diagnostic"
    item = {"type": "reasoning", "id": "rs_fixture", "status": marker, "summary": [marker]}
    result = terminal([item], object=marker, service_tier=marker, incomplete_details={"reason": marker})
    raw = wire(result) if stream else json.dumps(result["response"]).encode()
    projected = projection(raw)[-1]
    assert marker not in json.dumps(projected)
    assert projected["response"]["output"] == [{"type": "reasoning", "id": "rs_fixture", "summary": []}]
    known = terminal([], object="response", service_tier="priority")
    assert projection(wire(known))[-1] == known
    incomplete = {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": []}}
    assert projection(wire(incomplete))[-1] == incomplete
