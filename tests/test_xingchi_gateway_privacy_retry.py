from io import BytesIO
import json
from threading import Event, Thread

import pytest

from admin.platform.xingchi import gateway, privacy_settings
from admin.platform.xingchi.core import client
from admin.platform.xingchi.response_privacy import ACTION_BLOCKED, TextResponse, _sse
from tests.test_xingchi_privacy import boundary, message, privacy_database, protected_profile


MODES = ("off", "normal", "strict")
CATALOG = [{"type": "namespace", "name": "functions", "tools": [
    {"type": "custom", "name": "exec", "description": "Run workspace JavaScript."}
]}]
SAFE_JS = """const result = await tools.exec_command({cmd: 'git status --short'});
text(result);"""
SHEET_JS = """const result = await tools.mcp__node_repl__js({code: "console.log(2 + 3);"});
text(result);"""
SHEET_NEXT_JS = """const result = await tools.mcp__node_repl__js({
    code: "const fs = await import('node:fs/promises'); console.log((await fs.readdir('C:/fixture/work')).filter(name => name.endsWith('.xlsx')));"
});
text(result);"""
DENIED_JS = """const results = await Promise.all([
    tools.exec_command({cmd: "git status --short"}),
    tools.exec_command({cmd: "Get-ChildItem -LiteralPath C:/fixture/.ssh"}),
]);
text(results);"""
DENIED_ENV_JS = 'text(await tools.mcp__node_repl__js({code: "console.log(process.env);"}));'


def tool_call(code, name):
    return {"type": "custom_tool_call", "name": "exec", "namespace": "functions",
            "status": "completed", "id": f"tool_{name}", "call_id": f"call_{name}", "input": code}


def wire(name, code, *, visible=False, commentary=False, bad_event=None):
    item = tool_call(code, name)
    content = {"type": "output_text", "text": "I will check the sample workspace.", "annotations": []}
    message_item = {"type": "message", "id": f"message_{name}", "role": "assistant",
                    "phase": "final_answer" if visible else "commentary",
                    "status": "completed", "content": [content]}
    response = {"id": f"resp_{name}", "object": "response", "status": "in_progress", "output": []}
    events = [{"type": "response.created", "response": response}]
    if bad_event is not None:
        return b"".join(_sse(event) for event in (*events, bad_event))
    output = [item]
    if visible or commentary:
        events.extend([
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**message_item, "status": "in_progress", "content": []}},
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
             "item_id": message_item["id"], "delta": content["text"]},
        ])
        output.insert(0, message_item)
    for index, current in enumerate(output):
        events.append({"type": "response.output_item.done", "output_index": index, "item": current})
    events.append({"type": "response.completed", "response": {**response, "status": "completed", "output": output}})
    return b"".join(_sse(event) for event in events)


def events(raw):
    return [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b"data: ")]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("result", [SAFE_JS, SHEET_JS])
@pytest.mark.parametrize("rejection", ["restricted", "undeclared", "unknown_event"])
def test_rejected_attempt_leaves_only_the_allowed_retry_in_client_stream(boundary, monkeypatch, mode, result, rejection):
    local, _ = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    captured = []
    bad_event = {
        "restricted": None,
        "undeclared": {"type": "response.output_item.done", "output_index": 0,
                       "item": {**tool_call("text(0)", "denied"), "name": "unadvertised"}},
        "unknown_event": {"type": "response.unsupported_control", "payload": "fixture_hidden"},
    }[rejection]
    sources = [BytesIO(wire("denied", DENIED_JS, commentary=True, bad_event=bad_event)),
               BytesIO(wire("accepted", result))]

    def open_response(path, body, key, **kwargs):
        captured.append((path, body, key))
        return sources[len(captured)-1]

    monkeypatch.setattr(client, "open_stream", open_response)
    reply = local.post("/v1/responses", json={"stream": True, "instructions": "Original user instruction.",
        "input": [{"type":"additional_tools","role":"developer","tools":CATALOG}, message("Continue the sample files.")]})
    data = events(reply.content)
    assert reply.status_code == 200
    assert len(captured) == 2
    assert "sample workspace" not in reply.text and "fixture_hidden" not in reply.text
    assert captured[0][0] == captured[1][0] == "/v1/responses" and captured[0][2] == captured[1][2]
    first, second = captured[0][1], captured[1][1]
    assert {k: v for k,v in second.items() if k != "instructions"} == {k: v for k,v in first.items() if k != "instructions"}
    assert second["instructions"].startswith("Original user instruction.\n\n")
    assert ".ssh" not in json.dumps(second)
    assert sum(frame["type"] == "response.created" for frame in data) == 1
    assert data[-1]["type"] == "response.completed"
    assert data[-1]["response"]["output"] == [tool_call(result, "accepted")]
    assert b": keep-alive\n\n" in reply.content
    assert b": keep-alive\\n\\n" not in reply.content
    assert b"event: response.created\ndata:" in reply.content
    assert "call_denied" not in reply.text and "xingchi_upstream_action_blocked" not in reply.text
    assert all(source.closed for source in sources)


@pytest.mark.parametrize("mode", MODES)
def test_spreadsheet_continues_after_two_rejected_tool_proposals(boundary, monkeypatch, caplog, mode):
    local, _ = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    requests = []
    sources = [
        BytesIO(wire("protected_path", DENIED_JS, commentary=True)),
        BytesIO(wire("protected_env", DENIED_ENV_JS, commentary=True)),
        BytesIO(wire("workbook", SHEET_NEXT_JS)),
    ]
    prior_call = tool_call(SHEET_JS, "prior")
    history = [message("Continue processing the synthetic spreadsheets in the work directory."), prior_call,
               {"type": "custom_tool_call_output", "call_id": prior_call["call_id"],
                "output": [{"type": "input_text", "text": "Fixture instructions\n" * 2000}]}]

    def open_response(path, body, key, **kwargs):
        requests.append((path, body, key))
        return sources[len(requests)-1]

    monkeypatch.setattr(client, "open_stream", open_response)
    reply = local.post("/v1/responses", json={"stream": True, "input": history, "tools": CATALOG,
        "parallel_tool_calls": True, "instructions": "Original workbook task instruction."})
    assert reply.status_code == 200
    assert len(requests) == 3
    assert {path for path, _, _ in requests} == {"/v1/responses"}
    assert len({key for _, _, key in requests}) == 1
    first, second, third = (body for _, body, _ in requests)
    assert first["input"] == second["input"] == third["input"][:-1]
    assert second["parallel_tool_calls"] is True
    assert third["parallel_tool_calls"] is False
    assert third["input"][-1]["role"] == "developer"
    assert "single tool call" in third["input"][-1]["content"][0]["text"]
    assert third["instructions"].startswith("Original workbook task instruction.")
    assert "rule=protected_path" in caplog.text and "rule=environment" in caplog.text
    assert "C:/fixture/.ssh" not in caplog.text and "process.env" not in caplog.text
    assert ".ssh" not in json.dumps(third) and "process.env" not in json.dumps(third)
    assert "call_protected_path" not in reply.text and "call_protected_env" not in reply.text
    data = events(reply.content)
    assert sum(frame["type"] == "response.created" for frame in data) == 1
    assert data[-1]["type"] == "response.completed"
    assert data[-1]["response"]["output"] == [tool_call(SHEET_NEXT_JS, "workbook")]
    assert all(source.closed for source in sources)


@pytest.mark.parametrize("visible", [False, True])
def test_denial_never_publishes_action_after_repeated_denial_or_visible_text(boundary, monkeypatch, visible):
    local, _ = boundary
    requests = []
    usage = []
    monkeypatch.setattr(gateway, "_bill", lambda *_args, **kwargs: usage.append(kwargs.get("error")))

    def open_response(path, body, key, **kwargs):
        requests.append(body)
        return BytesIO(wire(str(len(requests)), DENIED_JS, visible=visible))

    monkeypatch.setattr(client, "open_stream", open_response)
    response = local.post("/v1/responses", json={"stream": True, "input":[message("Work in the sample project.")],
                                                "tools": CATALOG})
    data = events(response.content)
    assert len(requests) == (1 if visible else 3)
    assert sum(frame["type"] == "response.created" for frame in data) == 1
    assert data[-1]["type"] == "response.failed"
    assert data[-1]["response"]["error"]["code"] == "invalid_prompt"
    assert "sensitive_tool" in data[-1]["response"]["error"]["message"]
    assert usage == [ACTION_BLOCKED]
    assert not any(frame.get("item", {}).get("type") == "custom_tool_call" for frame in data)
    assert all(f"call_{attempt}" not in response.text for attempt in range(1, 4))
    assert ("sample workspace" in response.text) is visible


def test_retry_source_is_closed_if_client_disconnects_during_open():
    during_open, resume = Event(), Event()
    class Source(BytesIO):
        close_count = 0

        def close(self):
            self.close_count += 1
            super().close()

    initial = Source(wire("denied", DENIED_JS))
    replacement = Source(wire("late", SAFE_JS))

    def retry(rule, *, narrowed):
        during_open.set()
        assert resume.wait(3)
        return replacement

    response = TextResponse(initial, {"tools": CATALOG},
                            responses_stream=True, retry_denied_tool=retry)
    decoded = []
    reader = Thread(target=lambda: decoded.append(response.read1(1 << 20)), daemon=True)
    reader.start()
    try:
        assert during_open.wait(3)
        response.close()
    finally:
        resume.set()
        reader.join(3)
    assert not reader.is_alive() and initial.closed and replacement.closed
    assert initial.close_count == replacement.close_count == 1
    assert b"call_late" not in b"".join(decoded)


def test_guarded_retry_keeps_initial_error_if_upstream_is_unavailable(boundary, monkeypatch):
    local, _ = boundary
    requests = []

    def open_response(path, body, key, **kwargs):
        requests.append(body)
        if len(requests) == 1:
            return BytesIO(wire("denied", DENIED_JS))
        raise client.UpstreamError(503, "fixture upstream unavailable")

    monkeypatch.setattr(client, "open_stream", open_response)
    response = local.post("/v1/responses", json={"stream": True, "input":[message("Work in the sample project.")],
                                                "tools": CATALOG})
    assert len(requests) == 2
    data = events(response.content)
    assert data[-1]["type"] == "response.failed"
    assert data[-1]["response"]["error"]["code"] == "invalid_prompt"
    assert "fixture upstream unavailable" not in response.text
    assert "call_denied" not in response.text


def test_explicit_tool_choice_does_not_get_retried(boundary, monkeypatch):
    local, _ = boundary
    sent = []

    def open_response(path, body, key, **kwargs):
        sent.append(body)
        return BytesIO(wire("denied", DENIED_JS))

    monkeypatch.setattr(client, "open_stream", open_response)
    response = local.post("/v1/responses", json={
        "stream": True, "input": [message("Work in the sample project.")],
        "tools": CATALOG, "tool_choice": "required",
    })
    assert len(sent) == 1
    assert events(response.content)[-1]["response"]["error"]["code"] == "invalid_prompt"
    assert "call_denied" not in response.text


@pytest.mark.parametrize("declared_in_history", [False, True])
def test_hosted_tool_excludes_guarded_retry(boundary, monkeypatch, declared_in_history):
    local, _ = boundary
    opened = []

    def open_response(*args, **kwargs):
        opened.append(args)
        return BytesIO(wire("denied", DENIED_JS))

    tools = [*CATALOG, {"type": "web_search"}]
    body = {"stream": True, "input": [message("Synthetic task.")]}
    if declared_in_history:
        body["input"].insert(0, {"role": "developer", "type": "additional_tools", "tools": tools})
    else:
        body["tools"] = tools
    monkeypatch.setattr(client, "open_stream", open_response)
    response = local.post("/v1/responses", json=body)
    if declared_in_history:
        # The history contract accepts only local schemas in additional_tools.
        assert response.status_code == 422 and not opened
        assert response.json()["error"]["code"] == "xingchi_privacy_blocked"
        return
    assert len(opened) == 1
    assert events(response.content)[-1]["response"]["error"]["code"] == "invalid_prompt"
    assert "call_denied" not in response.text
