"""Protected requests cannot publish a body through early or late accounting."""
import json
from threading import Event, Thread
from contextvars import copy_context

import httpx
import pytest

from admin import request_metrics, request_payload as api
from admin.observability import request_payload as impl


@pytest.fixture
def capture():
    old = impl._override
    initial = api.status()["active_bytes"]
    api.clear()
    api.configure(True)
    record = {"id": "fixture-local-private"}
    token = request_metrics.current.set(record)
    try:
        api.capture({"content-type": "application/json"}, b"fixture-ingress-marker")
        api.capture_upstream(httpx.Request("POST", "https://fixture.invalid/send",
                                          content=b"fixture-upstream-marker"))
        yield record
    finally:
        api.release(record)
        request_metrics.current.reset(token)
        api.clear()
        api.configure(old)
        assert api.status()["active_bytes"] == initial


def metadata_only(log_id):
    record = api.get(log_id)
    assert record["envelope_only"]
    assert record["ingress"]["headers"]["content-type"] == "application/json"
    assert "marker" not in json.dumps(record)
    assert api.body_page(log_id, "ingress") is None
    for i, item in enumerate(record["upstream"]):
        assert not item["body_available"]
        assert api.body_page(log_id, f"upstream:{i}") is None


@pytest.mark.parametrize("when", ["before", "after", "detached", "accounted"])
def test_late_suppression_covers_all_copies(capture, when):
    if when in ("before", "accounted"):
        api.store(701)
        assert "marker" in api.body_page(701, "ingress")["text"]
    if when in ("detached", "accounted"):
        api.release(capture)
    api.suppress_current_body()
    api.suppress_current_body()
    if when in ("before", "accounted"):
        metadata_only(701)
    api.store(702)
    metadata_only(702)
    assert api.status()["active_bytes"] == 0
    assert impl._bytes == sum(n for _, _, n in impl._entries.values())


def test_reused_log_id_never_hides_another_capture(capture):
    api.store(704)
    other = {"id": "fixture-another-request"}
    token = request_metrics.current.set(other)
    try:
        api.capture({}, b"different-record")
        api.store(704)
    finally:
        api.release(other)
        request_metrics.current.reset(token)
    api.suppress_current_body()
    assert api.body_page(704, "ingress")["text"] == "different-record"


def test_suppression_while_accounting_serializes(capture, monkeypatch):
    entered, resume = Event(), Event()
    original = impl._public

    def observe(data, bodies):
        if not bodies and not entered.is_set():
            entered.set()
            assert resume.wait(10)
        return original(data, bodies)

    monkeypatch.setattr(impl, "_public", observe)
    context = copy_context()
    worker = Thread(target=context.run, args=(api.store, 710))
    worker.start()
    try:
        assert entered.wait(10)
        api.suppress_current_body()
    finally:
        resume.set()
        worker.join(10)
    assert not worker.is_alive()
    metadata_only(710)


def test_clear_and_release_do_not_resurrect_cached_data(capture):
    api.release(capture)
    api.clear()
    api.suppress_current_body()
    api.store(711)
    assert api.get(711) is None
