"""Offline native worker contract. The executable is never downloaded by tests."""
import hashlib
import json
import os
import re
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from admin.platform.privacy_contract import PrivacyBlocked, PrivacyModuleUnavailable
from admin.platform.xingchi_privacy import magpie


@pytest.fixture
def binary():
    path = os.getenv("MIRAIHUB_TEST_MAGPIE")
    if not path:
        pytest.skip("Build tools/magpie-redact and set MIRAIHUB_TEST_MAGPIE")
    assert Path(path).is_file()
    magpie.shutdown()
    try:
        yield path
    finally:
        magpie.shutdown()


def turn(binary, thread="shared"):
    return magpie.Turn(binary, magpie.conversation("unit-owner", thread), "strict", {})


def test_vendored_sources_match_the_pinned_git_blobs():
    """No network, external checkout or git executable is needed for this check."""
    root = Path(__file__).resolve().parents[1] / "tools" / "magpie-redact"
    manifest = json.loads((root / "upstream.json").read_text(encoding="utf-8"))
    assert manifest["repository"] == "https://github.com/yetone/magpie"
    assert re.fullmatch("[0-9a-f]{40}", manifest["commit"])
    files = {p.relative_to(root).as_posix() for p in (root / "internal").rglob("*") if p.is_file()}
    assert files | {"LICENSE"} == manifest["files"].keys()
    for name, blob in manifest["files"].items():
        data = (root / name).read_bytes()
        git_object = b"blob %d\0" % len(data) + data
        assert hashlib.sha1(git_object, usedforsecurity=False).hexdigest() == blob, name


def test_unconfigured_debug_preview_never_starts_a_program(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("debug preview started a worker")

    monkeypatch.setattr(magpie.subprocess, "Popen", unexpected)
    result = magpie.preview("", "debug", {})
    assert result["before"] == result["after"]
    with pytest.raises(PrivacyModuleUnavailable):
        turn("relative/magpie-redact").prepare({"input": "synthetic"})


def test_duplicate_session_headers_cannot_reuse_an_unrelated_scope():
    from starlette.datastructures import Headers

    first = Headers({"session-id": "left"})
    both = Headers(raw=[(b"session-id", b"left"), (b"session-id", b"right")])
    assert magpie.request_scope("owner", first, {}) != magpie.request_scope("owner", both, {})


@pytest.mark.parametrize("hit", [
    {"kind": "TERM", "by": "word", "action": "mask", "count": 1, "value": "raw-sample"},
    {"kind": "TERM", "by": "word", "action": "mask", "count": True},
    {"kind": "TERM", "by": "raw-sample", "action": "mask", "count": 1},
    {"kind": "raw-sample", "by": "rule", "action": "mask", "count": 1},
    {"kind": "TERM", "by": "word", "action": "other", "count": 1},
    "raw-sample",
])
def test_preview_rejects_unexpected_hit_details(hit):
    class Helper:
        def exchange(self, op, ident, payload):
            return b"+", json.dumps({"hits": [hit]}).encode() + b'\n{"input":"x","store":false}'

    call = magpie.Call("", b"", "normal", {}, isolated=Helper())
    with pytest.raises(PrivacyModuleUnavailable) as exc:
        call.mask({"input": "x", "store": False})
    assert call.hits == [] and "raw-sample" not in str(exc.value)


def test_shutdown_stops_isolated_previews_and_allows_restart(binary):
    with magpie._isolated(binary) as preview:
        magpie.shutdown()
        assert preview.process.poll() is not None
        assert preview.process.stdin.closed and preview.process.stdout.closed
        with pytest.raises(PrivacyModuleUnavailable):
            preview.exchange(b"V", 0, b'{"mode":"normal"}')
    magpie.check_config(binary, "normal", {}, None)


def test_shutdown_cancels_a_preview_still_starting(binary, monkeypatch):
    launch = magpie.subprocess.Popen
    children = []

    def delayed(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        magpie.shutdown()
        return child

    monkeypatch.setattr(magpie.subprocess, "Popen", delayed)
    with pytest.raises(PrivacyModuleUnavailable):
        magpie.check_config(binary, "normal", {}, None)
    assert len(children) == 1 and children[0].poll() is not None


def test_preview_timer_start_failure_never_leaves_child_running(binary, monkeypatch):
    launch = magpie.subprocess.Popen
    children = []

    def observe(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    def unavailable(timer):
        raise RuntimeError("thread creation unavailable")

    monkeypatch.setattr(magpie.subprocess, "Popen", observe)
    monkeypatch.setattr(threading.Timer, "start", unavailable)
    with pytest.raises(PrivacyModuleUnavailable):
        magpie.check_config(binary, "normal", {}, None)
    assert len(children) == 1 and children[0].poll() is not None


def test_public_actions_target_only_active_rule_kinds():
    kinds = magpie.SUPPORTED_KINDS
    assert kinds == tuple(sorted(set(kinds)))
    actions = {kind: "block" for kind in kinds}
    assert magpie.validate_actions(actions) == actions
    assert {"EMAIL", "IP", "SECRET", "PASSWORD", "SOLANA_KEYPAIR"} <= actions.keys()
    for kind in ("PERSON", "ACCOUNT", "ADDRESS", "UNRECOGNIZED"):
        with pytest.raises(ValueError):
            magpie.validate_actions({kind: "warn"})


def test_preview_exercises_email_ip_and_password_independently(binary):
    strict = magpie.preview(binary, "strict", {})
    assert "{{EMAIL_" in strict["after"] and "public-ip-" in strict["after"]
    assert "93.184.216.34" not in strict["after"]
    assert strict["credential_action"] == "mask" and strict["tool_restored"]
    for kind in ("EMAIL", "IP"):
        result = magpie.preview(binary, "strict", {kind: "block"})
        assert result["sample_blocked"] and not result["after"]
        assert result["tool_restored"]
    normal = magpie.preview(binary, "normal", {"IP": "block"})
    assert not normal["sample_blocked"] and "{{EMAIL_" in normal["after"]
    for action in ("warn", "block"):
        result = magpie.preview(binary, "off", {"PASSWORD": action})
        assert result["credential_action"] == action
        assert result["credential_blocked"] == (action == "block")
        assert not result["tool_restored"] and result["before"] == result["after"]


def test_dead_worker_cannot_hold_an_unrelated_conversation_slot(binary, monkeypatch):
    monkeypatch.setattr(magpie, "MAX_WORKERS", 1)
    stale, _ = turn(binary).prepare({"input": "first"})
    stale.worker.process.kill()
    stale.worker.process.wait(timeout=5)
    replacement, _ = turn(binary, "other").prepare({"input": "second"})
    with pytest.raises(PrivacyModuleUnavailable):
        stale.close(finish=True)
    assert stale.close() == b""
    assert replacement.feed(b'{"output":[]}', sse=False) == b""
    assert json.loads(replacement.close(finish=True)) == {"output": []}


def test_dead_worker_reaped_without_new_traffic(binary):
    call, _ = turn(binary).prepare({"input": "hello"})
    process = call.worker.process
    process.kill()
    process.wait(timeout=5)
    limit = time.monotonic() + 5
    while not process.stdout.closed and time.monotonic() < limit:
        time.sleep(0.05)
    assert process.stdout.closed and process.stdin.closed
    assert call.close() == b""


def test_eight_interleaved_tool_streams_cancel_independently(binary):
    # Require all eight calls to hold a writer at once on the same process.
    halfway = threading.Barrier(8, timeout=15)

    def stream(i):
        value = f"unit-fixture-only-{123 + i}"
        call, body = turn(binary).prepare({"input": "password=" + value})
        try:
            tag = body["input"].removeprefix("password=")
            assert tag.startswith("{{SECRET_") and value not in tag

            def delta(piece):
                event = {"type": "response.function_call_arguments.delta",
                         "item_id": "fc_test", "output_index": 0, "delta": piece}
                return call.feed(b"data: " + json.dumps(event).encode() + b"\n\n", sse=True)

            first = delta(tag[:7])
            halfway.wait()
            if i % 3 == 0:
                assert call.close() == b""
                assert call.close(finish=True) == b""
                with pytest.raises(PrivacyModuleUnavailable):
                    delta(tag[7:])
            else:
                raw = first + delta(tag[7:]) + call.close(finish=True)
                parts = [json.loads(line[6:])["delta"] for line in raw.splitlines()
                         if line.startswith(b"data: ")]
                assert "".join(parts) == value
            return call.worker.process.pid
        finally:
            call.close()

    with ThreadPoolExecutor(max_workers=8) as executor:
        pids = set(executor.map(stream, range(8)))
    assert len(pids) == 1


def test_capacity_rejects_active_then_reuses_closed_writer_or_idle_slot(binary, monkeypatch):
    monkeypatch.setattr(magpie, "MAX_WORKERS", 1)
    monkeypatch.setattr(magpie, "MAX_WRITERS", 2)
    a, _ = turn(binary).prepare({"input": "a"})
    b, _ = turn(binary).prepare({"input": "b"})
    with pytest.raises(PrivacyModuleUnavailable):
        turn(binary).prepare({"input": "third writer"})
    with pytest.raises(PrivacyModuleUnavailable):
        turn(binary, "another").prepare({"input": "another owner"})
    a.close()
    a.close()
    c, _ = turn(binary).prepare({"input": "c"})
    with pytest.raises(PrivacyModuleUnavailable):
        turn(binary).prepare({"input": "double close must not add capacity"})
    c.close()
    b.close()
    other, _ = turn(binary, "another").prepare({"input": "next"})
    assert a.worker.process.poll() is not None
    other.close()


def test_idle_reap_preserves_active_call(binary, monkeypatch):
    monkeypatch.setattr(magpie, "IDLE_SECONDS", 0)
    active, _ = turn(binary).prepare({"input": "active"})
    idle, _ = turn(binary, "spare").prepare({"input": "spare"})
    idle.close()
    idle.worker.process.wait(timeout=5)
    assert active.feed(b"data: {}\n\n", sse=True) == b"data: {}\n\n"
    active.close()


def test_oversize_pipe_write_cannot_finish_stale_response(binary, monkeypatch):
    call, _ = turn(binary).prepare({"input": "first"})
    call.feed(b'{"partial":true}', sse=False)
    monkeypatch.setattr(magpie, "MAX_FRAME", 128)
    with pytest.raises(PrivacyBlocked, match="payload_too_large"):
        call.feed(b"x" * 129, sse=False)
    assert call.close(finish=True) == b""
    other, _ = turn(binary).prepare({"input": "second"})
    assert other.worker.process.pid == call.worker.process.pid
    other.close()


def test_reaper_start_failure_releases_slot_and_fails_closed(binary, monkeypatch):
    # Retire a previous test's background thread before checking startup.
    reaper = magpie._reaper
    if reaper is not None:
        reaper.join(timeout=5)

    def unavailable(_thread):
        raise RuntimeError("cannot start thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", unavailable)
        with pytest.raises(PrivacyModuleUnavailable):
            turn(binary).prepare({"input": "first"})
    assert not magpie._pool
    monkeypatch.setattr(magpie, "IDLE_SECONDS", 0)
    call, _ = turn(binary).prepare({"input": "retry"})
    call.close()
    call.worker.process.wait(timeout=5)


def test_slow_start_does_not_stall_other_conversations(binary, monkeypatch):
    monkeypatch.setattr(magpie, "MAX_WORKERS", 2)
    first, _ = turn(binary).prepare({"input": "existing conversation"})
    started = threading.Event()
    resume = threading.Event()
    launch = magpie.subprocess.Popen

    def slow_start(*args, **kwargs):
        started.set()
        assert resume.wait(10)
        return launch(*args, **kwargs)

    monkeypatch.setattr(magpie.subprocess, "Popen", slow_start)
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = pool.submit(turn(binary, "new").prepare, {"input": "starting"})
        try:
            assert started.wait(5)
            rejected = pool.submit(turn(binary, "third").prepare, {"input": "over capacity"})
            with pytest.raises(PrivacyModuleUnavailable):
                rejected.result(timeout=2)
            assert pool.submit(first.close).result(timeout=2) == b""
            same = pool.submit(turn(binary, "new").prepare, {"input": "same conversation"})
        finally:
            resume.set()
        a, _ = pending.result(timeout=10)
        b, _ = same.result(timeout=10)
        assert a.worker.process.pid == b.worker.process.pid
        a.close()
        b.close()


def test_shutdown_during_startup_does_not_repopulate_pool(binary, monkeypatch):
    launch = magpie.subprocess.Popen
    spawned = threading.Event()
    resume = threading.Event()
    children = []

    def delayed(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        spawned.set()
        assert resume.wait(10)
        return child

    with ThreadPoolExecutor(max_workers=1) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(magpie.subprocess, "Popen", delayed)
            pending = pool.submit(turn(binary).prepare, {"input": "synthetic"})
            try:
                assert spawned.wait(5)
                magpie.shutdown()
            finally:
                resume.set()
            with pytest.raises(PrivacyModuleUnavailable):
                pending.result(timeout=5)
        assert children[0].poll() is not None
        retry, _ = turn(binary).prepare({"input": "can restart"})
        retry.close()


@pytest.mark.parametrize("reply", [
    b"+\x00",                                    # incomplete header
    struct.pack("!cI", b"+", 20) + b"{}",        # incomplete body
    struct.pack("!cI", b"+", 32 * 1024**2 + 1),  # oversized body
    struct.pack("!cI", b"+", 4) + b"null",        # valid JSON of the wrong kind
    struct.pack("!cI", b"+", 2) + b"{}",          # request fields lost
    struct.pack("!cI", b"+", 26) + b'{"input":"x","store":true}',
    struct.pack("!cI", b"?", 0),                  # unknown operation status
])
def test_broken_helper_reply_fails_closed(monkeypatch, reply):
    # Exercise real OS pipes. The pinned helper never writes broken frames.
    launch = magpie.subprocess.Popen
    script = (
        "import sys; sys.stdin.buffer.read(13); "
        f"sys.stdout.buffer.write({reply!r}); sys.stdout.buffer.flush()"
    )

    def broken(_args, **kwargs):
        return launch([sys.executable, "-I", "-S", "-c", script], **kwargs)

    monkeypatch.setattr(magpie.subprocess, "Popen", broken)
    try:
        with pytest.raises(PrivacyModuleUnavailable) as exc:
            turn(sys.executable).prepare({"input": "private diagnostic"})
        assert "private diagnostic" not in str(exc.value)
    finally:
        magpie.shutdown()


def test_stalled_pipe_releases_a_busy_slot(monkeypatch):
    launch = magpie.subprocess.Popen
    script = "import time; time.sleep(12)"

    def stalled(_args, **kwargs):
        return launch([sys.executable, "-I", "-S", "-c", script], **kwargs)

    monkeypatch.setattr(magpie.subprocess, "Popen", stalled)
    monkeypatch.setattr(magpie, "PIPE_SECONDS", 0.1)
    try:
        start = time.monotonic()
        with pytest.raises(PrivacyModuleUnavailable):
            turn(sys.executable).prepare({"input": "synthetic"})
        assert time.monotonic() - start < 6
    finally:
        magpie.shutdown()
