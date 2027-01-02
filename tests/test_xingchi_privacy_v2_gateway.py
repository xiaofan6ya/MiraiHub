"""Isolated privacy checks at the normal Xingchi gateway entry points."""
import asyncio
import io
import json
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from admin import request_metrics, request_payload
from admin.platform.xingchi import gateway, stateful
from admin.platform.xingchi.core import client
from tests.test_xingchi_privacy import (
    boundary, message, privacy_database, protected_profile, router_boundary,
)


@pytest.mark.parametrize('stream', [False, True])
def test_continuation_uses_gateway_ids_and_authenticated_owner(boundary, monkeypatch, stream):
    local, _ = boundary
    opened = []
    owner = SimpleNamespace(id=71, key_hash='synthetic-owner-hash')
    monkeypatch.setattr(gateway.shared, 'authenticate', lambda *_args, **_kwargs: owner)

    def open_request(request, **_kwargs):
        opened.append(json.loads(request.data))
        response = {'id': 'fixture-provider-id', 'status': 'completed', 'output': []}
        return io.BytesIO(gateway._sse({'type': 'response.created', 'response': {
            'id': response['id'], 'status': 'in_progress', 'output': []}})
            + gateway._sse({'type': 'response.completed', 'response': response}))

    def send(value, **fields):
        return local.post('/v1/responses', json={'input': [message(value)], 'stream': stream, **fields})

    def identifiers(response):
        if stream:
            return [json.loads(line[6:])['response']['id'] for line in response.text.splitlines()
                    if line.startswith('data: ') and '"id"' in line]
        return [response.json()['id']]

    monkeypatch.setattr(client, '_opener', lambda *args, **kwargs: SimpleNamespace(open=open_request))
    stateful.reset()
    try:
        first = send('Initial synthetic work.')
        assert first.status_code == 200
        first_ids = identifiers(first)
        assert len(first_ids) == (2 if stream else 1)
        assert len(set(first_ids)) == 1
        saved_id = first_ids[0]
        assert saved_id.startswith('resp_') and 'fixture-provider-id' not in first.text
        owner = SimpleNamespace(id=71, key_hash='synthetic-new-owner-hash')
        denied = send('Unrelated synthetic work.', previous_response_id=saved_id)
        assert denied.status_code == 422
        assert denied.headers["X-Should-Retry"] == "false"
        assert 'stateful_history_unknown' in denied.text
        assert len(opened) == 1
        owner = SimpleNamespace(id=71, key_hash='synthetic-owner-hash')
        continued = send('More synthetic work.', previous_response_id=saved_id)
        assert continued.status_code == 200
        assert identifiers(continued)[0] != saved_id
        assert opened[-1]['input'] == [message('Initial synthetic work.'), message('More synthetic work.')]
        assert 'previous_response_id' not in opened[-1]
    finally:
        stateful.reset()


@pytest.fixture
def capture_context():
    record = {'id': 'synthetic-private-request'}
    token = request_metrics.current.set(record)
    previous = request_payload._override
    request_payload.configure(True)
    request_payload.clear()
    try:
        request_payload.capture({'content-type': 'application/json'}, b'{"input":"synthetic-private-body"}')
        yield record
    finally:
        request_payload.release(record)
        request_payload.clear()
        request_payload.configure(previous)
        request_metrics.current.reset(token)


def test_xingchi_auth_and_blocked_requests_keep_only_diagnostic_metadata(boundary, capture_context):
    local, sent = boundary
    reply = local.post('/v1/responses', json={'input': 'API_KEY=fictional-key-for-privacy-regression'})
    assert reply.status_code == 422 and not sent
    request_payload.capture_body(b'synthetic-late-body')
    request_payload.capture_upstream(httpx.Request('POST', 'https://provider.invalid/inference',
                                                   content=b'synthetic-late-upstream-body'))
    request_payload.store(1001)
    result = request_payload.get(1001)
    assert result['ingress']['headers']['content-type'] == 'application/json'
    assert result['envelope_only'] is True
    assert request_payload.body_page(1001, 'ingress') is None
    assert request_payload.body_page(1001, 'upstream:0') is None
    assert not result['upstream'][0]['body_available']
    assert request_payload.status()['active_bytes'] == 0


def test_candidate_chain_with_xingchi_preserves_routing_and_drops_diagnostic_bodies(router_boundary, capture_context):
    local, routed, _ = router_boundary
    reply = local.post('/v1/responses', json={'model': 'shared-demo-model', 'input': 'normal work'})
    assert reply.status_code == 503 and routed == ['privacyfixture', 'xingchi']
    request_payload.store(1002)
    assert request_payload.body_page(1002, 'ingress') is None


def test_other_paths_keep_opt_in_diagnostic_bodies(capture_context):
    request_payload.store(1003)
    assert 'synthetic-private-body' in request_payload.body_page(1003, 'ingress')['text']


def test_direct_request_json_has_one_value_per_field(boundary):
    local, sent = boundary
    result = local.post('/v1/responses', content=b'{"input":"first demo text","input":"second demo text"}',
                        headers={'content-type': 'application/json'})
    assert result.status_code == 422
    assert result.json()['error']['code'] == 'xingchi_privacy_blocked'
    assert not sent


@pytest.mark.parametrize("stream", [True, False])
def test_prefetched_response_is_consumed_once(boundary, monkeypatch, stream):
    local, _ = boundary
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10")
    monkeypatch.setenv("XINGCHI_CONTENT_GATE_SECONDS", "10")
    sources = []

    class Source:
        closed = False
        frames = iter([
            {"type": "response.created", "response": {"status": "in_progress", "output": []}},
            {"type": "response.completed", "response": {
                "status": "completed", "output": [], "usage": {"input_tokens": 31}}},
        ])

        def read1(self, _size):
            frame = next(self.frames, None)
            assert frame is not None, "the prefetch already consumed the terminal"
            return gateway._sse(frame)

        def close(self):
            self.closed = True

    def open_response(*args, **kwargs):
        sources.append(Source())
        return sources[-1]

    monkeypatch.setattr(client, "open_stream", open_response)
    result = local.post("/v1/responses", json={"input": "Synthetic work.", "stream": stream})
    assert result.status_code == 200
    if stream:
        events = list(gateway._SSEDecoder().feed(result.content, final=True))
        assert [f["type"] for f in events] == ["response.created", "response.completed"]
        out = events[-1]["response"]
    else:
        out = result.json()
    assert out["usage"]["input_tokens"] == 31
    assert len(sources) == 1 and sources[0].closed


def test_unreadable_configuration_suppresses_diagnostics_before_auth(boundary, capture_context, monkeypatch):
    from admin.platform import outbound_privacy

    local, opened = boundary

    def unavailable():
        raise OSError("synthetic-private-configuration-detail")

    monkeypatch.setattr(outbound_privacy, "xingchi_policy", unavailable)
    monkeypatch.setattr(gateway.shared, "authenticate", lambda *a, **k: pytest.fail("unexpected auth"))
    result = local.post("/v1/responses", json={"input": "Synthetic work."})
    assert not opened and result.status_code == 503
    assert result.headers["X-Should-Retry"] == "false"
    assert "synthetic-private-configuration-detail" not in result.text
    request_payload.store(1004)
    assert request_payload.body_page(1004, "ingress") is None


@pytest.mark.parametrize("phase", ["preparing", "opening", "prefetch", "drain", "stream", "headers"])
def test_cancelled_turn_releases_writer_and_transport(boundary, monkeypatch, phase):
    """Exercise actual gateway ownership, including a thread that returns after cancellation."""
    from admin.platform import outbound_privacy
    from admin.platform.xingchi_privacy import magpie

    entered, resume, writer_closed, source_closed = Event(), Event(), Event(), Event()
    closes = []
    actor = SimpleNamespace(id=42, key_hash="synthetic-owner")
    path = "/v1/responses"
    request = SimpleNamespace(headers={}, scope={outbound_privacy.SCOPE_MAGPIE: ("fixture", {})})

    def hold():
        entered.set()
        assert resume.wait(8), "the blocked synthetic operation was not released"

    class Writer:
        warned = False

        def close(self, **kwargs):
            closes.append("writer")
            writer_closed.set()

        def drain(self):
            return b""

        def feed(self, data, *, sse):
            return data

    def prepare(self, body):
        if phase == "preparing":
            hold()
        return Writer(), body

    class Source:
        def read1(self, _size):
            hold()
            return b""

        def close(self):
            closes.append("source")
            resume.set()
            source_closed.set()

    def open_response(*args, **kwargs):
        if phase == "opening":
            hold()
        return Source()

    monkeypatch.setattr(magpie.Turn, "prepare", prepare)
    monkeypatch.setattr(client, "open_stream", open_response)
    monkeypatch.setattr(gateway, "_resolve_egress", lambda *a: ("", 0))
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10" if phase == "prefetch" else "0")

    async def run():
        streaming = phase in {"stream", "headers"}
        body = {"input": [message("Synthetic work.")], "stream": streaming}

        async def request_turn():
            response = await gateway._forward(request, path, body, mode="responses",
                                              api_key=actor, privacy_mode="normal")
            assert streaming and response.status_code == 200

            async def send(message):
                if phase == "headers" and message["type"] == "http.response.start":
                    entered.set()
                    await asyncio.Event().wait()

            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send)

        task = asyncio.create_task(request_turn())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        finally:
            resume.set()
        assert await asyncio.to_thread(writer_closed.wait, 5)
        if phase != "preparing":
            assert await asyncio.to_thread(source_closed.wait, 5)

    asyncio.run(run())
    assert closes.count("writer") == 1
    assert closes.count("source") == int(phase != "preparing")


def test_expired_or_evicted_history_cannot_restore_a_binding(monkeypatch):
    current = 0
    owner = "fixture-owner"
    binding = (b"fixture-scope", b"fixture-incarnation")
    monkeypatch.setattr(stateful, "time", SimpleNamespace(monotonic=lambda: current))
    monkeypatch.setattr(stateful, "_ENTRIES", {})
    monkeypatch.setattr(stateful, "MAX_ENTRIES", 2)
    for ident in ("first", "second", "third"):
        current += 1
        assert stateful.remember(ident, [message(ident)], owner=owner, binding=binding)
    assert stateful.recall("first", owner=owner, with_binding=True) is None
    assert stateful.recall("second", owner="other", with_binding=True) is None
    assert stateful.recall("second", owner=owner, with_binding=True) == ([message("second")], binding)
    current += stateful.TTL_SECONDS + 1
    assert stateful.recall("second", owner=owner, with_binding=True) is None
    assert stateful.stats()["entries"] == 0


def test_direct_protected_request_without_authenticated_owner_has_no_history(boundary, monkeypatch):
    local, opened = boundary
    monkeypatch.setattr(stateful, "_ENTRIES", {})
    reply = local.post("/v1/responses", json={"input": "Synthetic request."})
    assert reply.status_code == 200 and not stateful.stats()["entries"]
    reply = local.post("/v1/responses", json={"input": "Synthetic followup.", "previous_response_id": "anonymous"})
    assert reply.status_code == 422 and "stateful_history_unknown" in reply.text
    assert len(opened) == 1


@pytest.mark.parametrize("switch", [("debug", "normal"), ("normal", "debug")])
def test_local_continuation_cannot_cross_protection_boundaries(boundary, monkeypatch, switch):
    from admin.platform.xingchi import privacy_settings

    local, _ = boundary
    sent = []
    monkeypatch.setattr(stateful, "_ENTRIES", {})
    owner = SimpleNamespace(id=35, key_hash="fixture-owner")
    monkeypatch.setattr(gateway.shared, "authenticate", lambda *_a, **_kw: owner)

    def open_response(*args, **kwargs):
        sent.append(args)
        return io.BytesIO(gateway._sse({"type": "response.completed", "response": {
            "id": "fixture-provider-id", "status": "completed", "output": []}}))

    monkeypatch.setattr(client, "open_stream", open_response)
    privacy_settings.set_mode(switch[0])
    first = local.post("/v1/responses", json={"input": [message("Synthetic work.")]})
    assert first.status_code == 200
    privacy_settings.set_mode(switch[1])
    reply = local.post("/v1/responses", json={
        "input": [message("Additional work.")], "previous_response_id": first.json()["id"]})
    assert reply.status_code == 422
    assert len(sent) == 1


def test_protected_repair_failure_never_logs_history(boundary, monkeypatch, caplog):
    from admin.platform.xingchi.services import history_repair

    local, sent = boundary
    marker = "synthetic-private-repair-diagnostic"

    def fail(body):
        raise ValueError(marker)

    monkeypatch.setattr(history_repair, "repair", fail)
    result = local.post("/v1/responses", json={"input": "password=" + marker})
    assert result.status_code == 422 and not sent
    assert marker not in result.text and marker not in caplog.text


@pytest.mark.parametrize("source", ["body", "header"])
def test_child_namespaces_are_local_and_stable(source):
    from admin.platform.xingchi_privacy import magpie

    def sample(agent, turn="turn-a", owner="owner"):
        value = json.dumps({"session_id": "shared", "thread_id": "thread",
                            "agent_name": agent, "turn_id": turn})
        headers = {"x-session-id": "shared"}
        body = {}
        if source == "body":
            body["client_metadata"] = {"x-codex-turn-metadata": value}
        else:
            headers["x-codex-turn-metadata"] = value
        affinity = gateway._session_key_of(SimpleNamespace(headers=headers), body)
        scope, anonymous = magpie.request_scope(owner, headers, body)
        assert not anonymous
        assert agent not in affinity
        return affinity, scope

    a = sample("/root/reviewer")
    assert a == sample("/root/reviewer", turn="turn-b")
    assert a[1] != sample("/root/reviewer", owner="other")[1]
    for peer in (sample("/root"), sample("/root/designer")):
        assert a[0] != peer[0] and a[1] != peer[1]


def test_child_cannot_resume_parent_or_sibling_history(boundary, monkeypatch):
    local, _ = boundary
    opened = []
    owner = SimpleNamespace(id=72, key_hash="fixture-user")
    monkeypatch.setattr(gateway.shared, "authenticate", lambda *_a, **_k: owner)

    def serve(request, **kwargs):
        opened.append(json.loads(request.data))
        response = {"id": "fixture-response", "status": "completed", "output": []}
        return io.BytesIO(gateway._sse({"type": "response.completed", "response": response}))

    def send(agent, **fields):
        metadata = json.dumps({"session_id": "fixture-parent", "agent_name": agent})
        return local.post("/v1/responses", headers={"x-codex-turn-metadata": metadata},
                          json={"input": [message("Test continuation")], **fields})

    stateful.reset()
    monkeypatch.setattr(client, "_opener", lambda *args, **kwargs: SimpleNamespace(open=serve))
    try:
        first = send("/root/a")
        assert first.status_code == 200
        ref = first.json()["id"]
        for name in ("/root", "/root/b"):
            assert send(name, previous_response_id=ref).status_code == 422
        assert len(opened) == 1
        assert send("/root/a", previous_response_id=ref).status_code == 200
        assert len(opened) == 2
    finally:
        stateful.reset()
