"""Offline checks for protected first-event and HTTP handling."""
import io
import json
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from admin.platform.xingchi import gateway, privacy_settings
from admin.platform.xingchi.core import client
from admin.platform.xingchi.response_privacy import public_error
from tests.test_xingchi_privacy import boundary, message, privacy_database, protected_profile
from tests.test_xingchi_response_privacy import terminal, wire


class DelayedResponse:
    def __init__(self):
        self.reads = 0
        self.busy = threading.Lock()
        self.overlap = False
        self.closed = False

    def read1(self, size):
        if not self.busy.acquire(blocking=False):
            self.overlap = True
            return b''
        try:
            self.reads += 1
            if self.reads == 1:
                return wire({'type': 'response.created', 'response': {'status': 'in_progress', 'output': []}})
            if self.reads == 2:
                time.sleep(0.16)
                return wire(terminal([{'type': 'message', 'id': 'msg_fixture', 'role': 'assistant',
                                       'status': 'completed', 'content': [{'type': 'output_text', 'text': 'done'}]}]))
            return b''
        finally:
            self.busy.release()

    def close(self):
        self.closed = True


@pytest.mark.parametrize('mode', ['debug', 'off', 'normal', 'strict'])
@pytest.mark.parametrize('stream', [True, False])
def test_delayed_completion_after_created_is_consumed_once(boundary, monkeypatch, mode, stream):
    local, _ = boundary
    source = DelayedResponse()
    monkeypatch.setenv('XINGCHI_FIRST_BYTE_SECONDS', '10')
    monkeypatch.setenv('XINGCHI_CONTENT_GATE_SECONDS', '10')
    monkeypatch.setenv('XINGCHI_FIRST_EVENT_GUARD_SECONDS', '0.02')
    monkeypatch.setattr(privacy_settings, 'request_mode', lambda: mode)
    monkeypatch.setattr(client, '_opener', lambda *a, **kw: SimpleNamespace(open=lambda *a, **kw: source))
    result = local.post('/v1/responses', json={'input': [message('Synthetic task.')], 'stream': stream})
    assert not source.overlap
    assert source.reads == 2 and source.closed
    assert result.status_code == 200
    if stream:
        events = list(gateway._SSEDecoder().feed(result.content, final=True))
        assert [e['type'] for e in events] == ['response.created', 'response.completed']
        reply = events[-1]['response']
    else:
        reply = result.json()
    assert reply['output'][0]['content'][0]['text'] == 'done'


def test_loop_classification_does_not_reveal_upstream_text_or_override_limits():
    error = {'code': 'channel_failure', 'message': 'loop detected for private@example.test'}
    redacted = public_error(error)
    assert redacted['code'] == 'upstream_loop'
    assert 'private@example.test' not in str(redacted)
    projected = wire({'type': 'error', 'error': redacted})
    assert gateway._first_event_recovery_kind(projected) == ('loop', 'upstream_loop')
    limited = public_error({**error, 'code': 'rate_limit_exceeded', 'retry_after': 19})
    assert limited['retry_after'] == 19
    assert limited['code'] == 'rate_limit_exceeded'
    assert gateway._first_event_recovery_kind(wire({'type': 'error', 'error': limited}))[0] != 'loop'


@pytest.mark.parametrize("entry", [
    {"reasoning": {"effort": "user@example.invalid"}},
    {"reasoning_effort": "user@example.invalid"},
    {"model": "/home/contact/email@example.invalid"},
])
def test_private_protocol_values_are_never_forwarded(boundary, entry):
    local, opened = boundary
    reply = local.post("/v1/responses", json={"input": [message("Synthetic demo.")], **entry})
    assert reply.status_code == 422 and not opened
    assert "example.invalid" not in reply.text


@pytest.mark.parametrize("mode", ["off", "normal", "strict"])
def test_inbound_client_metadata_stays_local(boundary, monkeypatch, mode):
    local, opened = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    meta = {"session_id": "local-demo-session", "thread_id": "local-demo-thread",
            "workspace_roots": ["/home/local-demo-work"], "extra": {"private": "local-demo-extra"}}
    headers = {"session-id": meta["session_id"], "thread-id": meta["thread_id"],
               "x-codex-turn-metadata": json.dumps(meta)}
    body = {"input": [message("Synthetic work.")], "client_metadata": meta, "store": True}
    result = local.post("/v1/responses", json=body, headers=headers)
    assert result.status_code == 200 and len(opened) == 1
    request, = opened
    assert b"local-demo-" not in request.data and json.loads(request.data)["store"] is False
    assert all("local-demo-" not in value for _, value in request.header_items())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", ["http", "sse", "transport"])
def test_failure_does_not_echo_provider_content(boundary, monkeypatch, caplog, source, stream):
    local, _ = boundary
    marker = "synthetic-private-provider-error"
    error = {"message": marker, "param": marker, "code": marker, "type": marker}

    def open_response(*args, **kwargs):
        if source == "http":
            raise client.UpstreamError(400, json.dumps({"error": error}))
        if source == "transport":
            raise ValueError(marker)
        return io.BytesIO(wire({"type": "error", "error": error}))

    monkeypatch.setattr(client, "open_stream", open_response)
    reply = local.post("/v1/responses", json={"input": [message("Synthetic work.")], "stream": stream})
    assert marker not in reply.text and marker not in caplog.text
    assert ("upstream_error" if source != "transport" else "gateway_internal_error") in reply.text


def test_preheader_retry_preserves_retry_after_without_publishing_headers(boundary, monkeypatch):
    local, _ = boundary
    opened = []

    def open_response(*args, **kwargs):
        source = io.BytesIO(wire({"type": "error", "error": {"code": "server_error"}}))
        source.headers = {"Retry-After": "3600", "x-fixture-local": "private-header"}
        opened.append(source)
        return source

    monkeypatch.setattr(client, "open_stream", open_response)
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10")
    reply = local.post("/v1/responses", json={"input": [message("Synthetic work.")], "stream": True})
    assert len(opened) == 1 and opened[0].closed
    assert "server_error" in reply.text and "private-header" not in str(reply.headers)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_never_replays_the_request_or_its_headers(status, monkeypatch):
    opener = client._opener()
    req = urllib.request.Request("https://upstream.invalid/v1/responses",
                                 data=b"fixture", headers={"X-Local-Test": "do-not-forward"})
    monkeypatch.setattr(opener, "open", lambda *a, **kw: pytest.fail("unexpected redirect"))
    with pytest.raises(urllib.error.HTTPError) as failure:
        opener.error("http", req, io.BytesIO(), status, "redirect",
                     {"Location": "https://other.invalid/destination"})
    with failure.value as intercepted:
        assert intercepted.code == status and intercepted.url == req.full_url


@pytest.mark.parametrize("field", ["previous_response_id", "conversation", "conversation_id"])
def test_string_input_is_included_in_protected_history(boundary, monkeypatch, field):
    local, opened = boundary
    monkeypatch.setattr(gateway.shared, "authenticate", lambda *a, **kw: SimpleNamespace(id=81))
    first = local.post("/v1/responses", json={"input": "Send mail to owner@example.test."})
    assert first.status_code == 200
    follow = local.post("/v1/responses", json={"input": "What was the recipient?", field: first.json()["id"]})
    assert follow.status_code == 200
    history = json.loads(opened[1].data)["input"]
    assert len(history) >= 2 and "Send mail to" in str(history[0])
    assert "owner@example.test" not in str(history)
    assert "What was the recipient?" in str(history[-1])


@pytest.mark.parametrize("code", ["INSUFFICIENT_BALANCE", "Billing_Error"])
def test_known_balance_error_survives_redaction_without_provider_text(code):
    result = public_error({"code": code, "message": "synthetic-private-provider-message"})
    assert gateway._is_balance_error(result)
    assert result["code"] == code.lower()
    assert "synthetic-private" not in str(result)
