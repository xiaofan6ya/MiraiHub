"""Native Magpie boundary tests. Build the pinned helper and set MIRAIHUB_TEST_MAGPIE."""
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from admin.platform.xingchi import gateway, stateful
from admin.platform.xingchi.core import client
from tests.test_xingchi_privacy import boundary, message, privacy_database

SYNTHETIC = "unit-fixture-only-123"
CLI = {"type": "function", "name": "exec_command",
       "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}}


@pytest.fixture
def native(monkeypatch):
    path = os.environ.get("MIRAIHUB_TEST_MAGPIE")
    if not path:
        pytest.skip("Set MIRAIHUB_TEST_MAGPIE to the built, pinned executable")
    assert Path(path).is_file()
    monkeypatch.setenv("XINGCHI_MAGPIE_BIN", path)
    from admin.platform.xingchi_privacy import magpie
    magpie.shutdown()
    stateful.reset()
    try:
        yield magpie
    finally:
        magpie.shutdown()
        stateful.reset()


@pytest.fixture
def site(native, boundary, privacy_database, monkeypatch):
    from admin.platform import outbound_privacy as policy
    from admin.platform.xingchi_privacy import policy as old

    local, _ = boundary
    actor = SimpleNamespace(id=17, key_hash="unit-owner")
    monkeypatch.setattr(gateway.shared, "authenticate", lambda *_a, **_kw: actor)
    policy.set_platform("xingchi", enabled=True, mode="off")
    for field in ("inspect_tool", "prepare", "collaboration_wire", "restrict_automatic_collaboration"):
        def legacy(*a, **kw):
            pytest.fail("legacy rule reached")
        monkeypatch.setattr(old, field, legacy)
    sent = []

    def opener(request, **kwargs):
        sent.append(json.loads(request.data))
        return io.BytesIO(site_state.stream(sent[-1]))

    monkeypatch.setattr(client, "_opener", lambda *_a, **_kw: SimpleNamespace(open=opener))

    def post(body, session="test", path="/v1/responses", *, headers=None):
        if headers is None:
            headers = {"x-session-id": session} if session else {}
        return local.post(path, headers=headers, json=body)

    site_state = SimpleNamespace(post=post, sent=sent, actor=actor, policy=policy, stream=lambda body: terminal([]))
    return site_state


def terminal(items):
    return gateway._sse({
        "type": "response.completed",
        "response": {
            "id": "provider_synthetic", "status": "completed",
            "output": items, "usage": {"output_tokens": 17},
        },
    })


def result(response, stream):
    assert response.status_code == 200, response.text[:120]
    if stream:
        events = list(gateway._SSEDecoder().feed(response.content, final=True))
        assert events[-1]["type"] == "response.completed", events[-1].get("type")
        return events[-1]["response"]
    return response.json()


def command(text):
    return {"type": "function_call", "name": "exec_command", "id": "fc_demo", "call_id": "call_demo",
            "arguments": json.dumps({"cmd": text}), "status": "completed"}


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("mode", ["off", "normal", "strict"])
def test_tools_continue_with_receipt(site, stream, mode):
    site.policy.set_platform("xingchi", enabled=True, mode=mode)
    tool = command('rg -n "credential|session_id" tests')
    site.stream = lambda body: terminal([tool])
    response = site.post({"input": [message("Look up fields")], "tools": [CLI], "stream": stream})
    out = result(response, stream)
    assert out["output"] == [tool] and out["id"].startswith("resp_")
    assert "provider_synthetic" not in response.text
    assert response.headers.get("X-MiraiHub-Privacy-Engine") == "magpie"

    def answer(req):
        assert SYNTHETIC not in json.dumps(req)
        assert any(it.get("call_id") == "call_demo" for it in req["input"] if it["type"] == "function_call")
        hidden = req["input"][-1]["output"].split("=")[1]
        assert hidden.startswith("{{SECRET_")
        return terminal([command("echo " + hidden)])

    site.stream = answer
    next_body = {
        "previous_response_id": out["id"], "tools": [CLI], "stream": stream,
        "input": [{"type": "function_call_output", "call_id": "call_demo", "output": "password=" + SYNTHETIC}],
    }
    again = result(site.post(next_body), stream)
    assert again["output"] == [command("echo " + SYNTHETIC)]
    assert len(site.sent) == 2
    assert "previous_response_id" not in site.sent[1] and site.sent[1]["store"] is False


@pytest.mark.parametrize("stream", [False, True])
def test_patch_and_field_search_roundtrip_without_legacy_credential_block(site, stream):
    """Password fields and source expressions are legitimate coding-tool arguments."""
    patch = {"type": "custom_tool_call", "name": "apply_patch", "id": "ctc_example",
             "call_id": "call_patch", "status": "completed",
             "input": "*** Begin Patch\n*** Add File: src/sample.ts\n"
                      "+const password = options.password;\n"
                      "+if (password === expected) return true;\n*** End Patch"}
    search = command("rg -n 'password:|api_key:|token:' src")
    tools = [CLI, {"name": "apply_patch", "type": "custom"}]
    site.stream = lambda req: terminal([patch, search])
    first = result(site.post({"input": "check the field names", "tools": tools, "stream": stream}), stream)
    assert first["output"] == [patch, search]
    site.stream = lambda req: terminal([])
    receipt = [{"type": call["type"] + "_output", "call_id": call["call_id"], "output": "ok"}
               for call in first["output"]]
    result(site.post({"input": receipt, "tools": tools, "stream": stream,
                      "previous_response_id": first["id"]}), stream)
    assert len(site.sent) == 2
    calls = [x for x in site.sent[-1]["input"] if x.get("type") in {"function_call", "custom_tool_call"}]
    assert [x.get("input", x.get("arguments")) for x in calls] == [patch["input"], search["arguments"]]


def test_explicit_block_and_warn(site, caplog):
    site.policy.set_platform("xingchi", enabled=True, mode="off", actions={"SECRET": "block"})
    r = site.post({"input": "password=" + SYNTHETIC})
    assert r.status_code == 400 and "SECRET" in r.text and SYNTHETIC not in r.text
    assert not site.sent
    site.policy.set_platform("xingchi", enabled=True, mode="off", actions={"SECRET": "warn"})
    r = site.post({"input": "password=" + SYNTHETIC})
    assert r.status_code == 200 and SYNTHETIC in json.dumps(site.sent[-1])
    assert r.headers["X-MiraiHub-Privacy-Warning"] == "1"
    assert SYNTHETIC not in caplog.text


def test_undeclared_tool_still_rejected(site):
    site.stream = lambda body: terminal([command("echo hello")])
    response = site.post({"input": "continue"})
    assert response.status_code == 422
    assert "undeclared_tool" in response.text and "echo hello" not in response.text


@pytest.mark.parametrize("stream", [False, True])
def test_isolation_and_known_across_turns(site, stream):
    def ask(text, session="test"):
        response = site.post({"input": text, "tools": [CLI], "stream": stream}, session=session)
        tool, = result(response, stream)["output"]
        assert tool["name"] == "exec_command"
        return json.loads(tool["arguments"])["cmd"]

    def echo(req):
        hidden = req["input"][-1]["content"][0]["text"].split("=")[-1]
        return terminal([command(hidden)])

    site.stream = echo
    assert ask("password=" + SYNTHETIC) == SYNTHETIC
    tag = site.sent[-1]["input"][-1]["content"][0]["text"].split("=")[-1]
    assert tag.startswith("{{SECRET_")
    site.stream = lambda body: terminal([command(tag)])
    for name, owner, same in [("other", 17, False), ("test", 18, False), ("test", 17, True)]:
        site.actor.id = owner
        site.actor.key_hash = "unit-owner" if owner == 17 else "unit-owner-b"
        assert ask("continue", name) == (SYNTHETIC if same else tag)
    assert ask(SYNTHETIC) == SYNTHETIC
    assert SYNTHETIC not in json.dumps(site.sent[-1])
    assert tag in json.dumps(site.sent[-1])


def test_missing_executable_never_opens(site, monkeypatch, tmp_path):
    monkeypatch.setenv("XINGCHI_MAGPIE_BIN", str(tmp_path / "absent"))
    response = site.post({"input": "password=" + SYNTHETIC})
    assert response.status_code == 503 and not site.sent and SYNTHETIC not in response.text
    assert response.json()["error"]["code"] == "xingchi_privacy_unavailable"
    assert "停止转发" in response.json()["error"]["message"]
    assert response.headers["x-should-retry"] == "false"


@pytest.mark.parametrize("first,second,same", [
    ({}, {}, False),
    ({"session-id": "A", "thread-id": "sub"}, {"session-id": "B", "thread-id": "sub"}, False),
    ({"session-id": "A", "thread-id": "sub"}, {"session-id": "A", "thread-id": "other"}, False),
    ({"session-id": "A", "thread-id": "sub"}, {"session-id": "A", "thread-id": "sub"}, True),
    ({"thread-id": "sub"}, {"thread-id": "sub"}, True),
    ({"x-conversation-id": "left"}, {"x-conversation-id": "right"}, False),
    ({"session-id": "A"}, {"x-session-id": "A"}, True),
    ({"x-codex-turn-metadata": '{"thread_id":"same","session_id":"left"}'},
     {"x-codex-turn-metadata": '{"thread_id":"same","session_id":"right"}'}, False),
    ({"x-session-id": "a" * 270 + "1"}, {"x-session-id": "a" * 270 + "2"}, False),
])
def test_native_mapping_respects_session_and_thread_boundaries(site, first, second, same):
    result(site.post({"input": "password=" + SYNTHETIC}, headers=first), False)
    tag = site.sent[-1]["input"][-1]["content"][0]["text"].split("=")[-1]
    assert tag.startswith("{{SECRET_")
    site.stream = lambda body: terminal([command(tag)])
    out = result(site.post({"input": "continue", "tools": [CLI]}, headers=second), False)
    value = json.loads(out["output"][0]["arguments"])["cmd"]
    assert value == (SYNTHETIC if same else tag)


def test_native_previous_response_without_session_continues_only_its_chain(site):
    first = result(site.post({"input": "password=" + SYNTHETIC}, session=None), False)
    tag = site.sent[-1]["input"][-1]["content"][0]["text"].split("=")[-1]
    site.stream = lambda body: terminal([command(tag)])
    delta = {"input": "continue", "tools": [CLI], "previous_response_id": first["id"]}
    second = result(site.post(delta, session=None), False)
    assert second["output"] == [command(SYNTHETIC)]
    assert SYNTHETIC not in json.dumps(site.sent)
    response = site.post(delta, session="other")
    assert response.status_code == 422 and len(site.sent) == 2


def test_native_previous_response_never_crosses_sessions(site):
    first = result(site.post({"input": "private history"}, session="alpha"), False)
    for session in ("beta", None):
        reply = site.post({"input": "next", "previous_response_id": first["id"]}, session=session)
        assert reply.status_code == 422 and "private history" not in reply.text
        assert len(site.sent) == 1


@pytest.mark.parametrize("stream", [True, False])
def test_native_anonymous_chains_re_mask_restored_arguments_and_isolate_other_ids(site, stream):
    def echo(req):
        tag = req["input"][-1]["content"][0]["text"].split("=")[-1]
        return terminal([command(tag)])

    site.stream = echo
    body = {"input": "password=" + SYNTHETIC, "tools": [CLI], "stream": stream}
    first = result(site.post(body, session=None), stream)
    assert first["output"] == [command(SYNTHETIC)]
    tag = site.sent[-1]["input"][-1]["content"][0]["text"].split("=")[-1]
    site.stream = lambda req: terminal([])
    other = result(site.post({"input": "independent", "stream": stream}, session=None), stream)
    delta = {**body, "previous_response_id": first["id"], "input": [
        {"type": "function_call_output", "call_id": "call_demo", "output": "finished"}]}
    second = result(site.post(delta, session=None), stream)
    assert tag in site.sent[-1]["input"][-2]["arguments"]
    assert SYNTHETIC not in json.dumps(site.sent)
    site.stream = lambda req: terminal([command(tag)])
    for previous, expected in [(second, SYNTHETIC), (other, tag)]:
        reply = result(site.post({**body, "previous_response_id": previous["id"], "input": "next"},
                                 session=None), stream)
        assert reply["output"] == [command(expected)]


def test_native_client_metadata_controls_local_history_only(site):
    body = {"input": "test", "client_metadata": {"session_id": "alpha", "thread_id": "one"}}
    first = result(site.post(body, session=None), False)
    assert "alpha" not in json.dumps(site.sent)
    for session, thread in (("beta", "one"), ("alpha", "two"), (1, "one")):
        reply = site.post({"input": "next", "previous_response_id": first["id"],
            "client_metadata": {"session_id": session, "thread_id": thread}}, session=None)
        assert reply.status_code == 422 and len(site.sent) == 1


@pytest.mark.parametrize("session", ["explicit", None])
def test_native_stateful_history_does_not_outlive_local_restoration_map(site, native, session):
    def echo(req):
        tag = req["input"][-1]["content"][0]["text"].split("=")[-1]
        return terminal([command(tag)])

    site.stream = echo
    first = result(site.post({"input": "password=" + SYNTHETIC, "tools": [CLI]}, session=session), False)
    assert first["output"] == [command(SYNTHETIC)]
    native.shutdown()
    site.stream = lambda req: terminal([])
    delta = {"tools": [CLI], "previous_response_id": first["id"], "input": [
        {"type": "function_call_output", "call_id": "call_demo", "output": "ok"}]}
    response = site.post(delta, session=session)
    assert response.status_code == 422 and "stateful_history_unknown" in response.text
    assert SYNTHETIC not in json.dumps(site.sent) and len(site.sent) == 1
