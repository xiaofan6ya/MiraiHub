"""Public history API, with synthetic counters and a private test directory."""
import os
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier, Event

import pytest

from admin.platform.xingchi_privacy import history

ENV = "XINGCHI_MAGPIE_HISTORY"
EMAIL = {"kind": "EMAIL", "by": "rule", "action": "mask", "count": 2}


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite"
    monkeypatch.setenv(ENV, str(path))
    return path


def write(**options):
    values = {"mode": "strict", "result": "finished", "hits": [EMAIL]}
    return history.record(**{**values, **options})


def test_only_an_explicit_absolute_file_enables_history(monkeypatch, store):
    for path in (None, "", "history.sqlite", ":memory:"):
        if path is None:
            monkeypatch.delenv(ENV)
        else:
            monkeypatch.setenv(ENV, path)
        assert write() is False
        with pytest.raises(history.HistoryUnavailable):
            history.summary()
    assert not store.exists()


def test_summary_counts_hits_per_action_and_merges_custom_labels(store):
    custom = {**EMAIL, "kind": "synthetic-private-label", "by": "yours"}
    warning = {"kind": "TERM", "by": "word", "action": "warn", "count": 4}
    blocked = {"kind": "TOKEN", "by": "known", "action": "block", "count": 6}
    assert write(hits=[custom, {**custom, "kind": "other"}, warning, EMAIL], restored=3)
    assert write(mode="normal", result="blocked", hits=[blocked])
    assert write(mode="off", result="closed", hits=[EMAIL], unresolved=2)
    data = history.summary()
    assert data["days"] == 7 and len(data["series"]) == 7
    assert data["series"][-1]["requests"] == 3
    assert data["series"][-1]["masked"] == 8
    assert data["requests"] == 3 and data["masked"] == 8 and data["warned"] == 4
    assert data["blocked"] == 1 and data["restored"] == 3 and data["unresolved"] == 2
    assert not data["more"]
    assert [r["result"] for r in data["records"]] == ["closed", "blocked", "finished"]
    assert data["groups"][0] == blocked
    assert {**custom, "kind": "CUSTOM", "count": 4} in data["records"][-1]["hits"]
    assert {**EMAIL, "count": 4} in data["groups"]
    assert len(data["groups"]) == 4
    assert "synthetic-private-label" not in repr(data)
    assert all(b"synthetic-private-label" not in f.read_bytes() for f in store.parent.iterdir())


def test_filters_match_one_hit_and_paginate_without_changing_totals():
    other = {**EMAIL, "kind": "PHONE", "action": "warn"}
    for _ in range(41):
        assert write(hits=[EMAIL, other])
    assert write(hits=[{**EMAIL, "action": "warn"}])
    first = history.summary(kind="EMAIL", action="mask")
    assert first["more"] and len(first["records"]) == 40
    ids = [r["id"] for r in first["records"]]
    assert ids == sorted(set(ids), reverse=True)
    last = history.summary(kind="EMAIL", action="mask", before=ids[-1])
    assert not last["more"] and len(last["records"]) == 1
    assert last["records"][0]["id"] < ids[-1]
    assert other in last["records"][0]["hits"]
    warned = history.summary(kind="EMAIL", action="warn")
    assert len(warned["records"]) == 1 and not warned["more"]
    assert warned["records"][0]["id"] > ids[0]
    assert history.summary(kind="PHONE", action="mask")["records"] == []
    assert len(history.summary(action="warn")["records"]) == 40
    assert len(history.summary(kind="PHONE")["records"]) == 40
    for report in (first, last, warned):
        assert report["series"] == first["series"]
        assert report["groups"] == first["groups"]
        assert report["requests"] == 42 and report["warned"] == 84


def test_custom_rule_named_like_a_builtin_is_still_counted_as_custom():
    assert write(hits=[{**EMAIL, "by": "yours"}, EMAIL])
    report = history.summary()
    assert {item["by"]: item["kind"] for item in report["groups"]} == {
        "yours": "CUSTOM", "rule": "EMAIL"}
    assert report["masked"] == 4


@pytest.mark.parametrize("options", [
    {"days": 1}, {"days": True}, {"days": "7"}, {"days": 7.0}, {"days": None},
    {"kind": "synthetic-label"}, {"kind": ["EMAIL"]}, {"kind": None},
    {"action": "other"}, {"action": False}, {"action": None},
    {"before": -1}, {"before": 1.1}, {"before": True}, {"before": 2 ** 63},
])
def test_invalid_filters_are_rejected_before_opening_the_store(options, store):
    with pytest.raises(ValueError):
        history.summary(**options)
    assert not store.exists()


def test_beijing_calendar_boundaries_and_pruning_without_new_traffic(monkeypatch):
    now = int(datetime.fromisoformat("2026-12-28T00:00:00+08:00").timestamp())
    clock = now
    monkeypatch.setattr(time, "time", lambda: clock)
    for offset in (-29 * 86400 - 1, -29 * 86400, -6 * 86400 - 1, -6 * 86400, -1, 0):
        clock = now + offset
        assert write()
    week = history.summary()
    assert week["series"] == [
        {"day": "2026-12-22", "requests": 1, "masked": 2},
        {"day": "2026-12-23", "requests": 0, "masked": 0},
        {"day": "2026-12-24", "requests": 0, "masked": 0},
        {"day": "2026-12-25", "requests": 0, "masked": 0},
        {"day": "2026-12-26", "requests": 0, "masked": 0},
        {"day": "2026-12-27", "requests": 1, "masked": 2},
        {"day": "2026-12-28", "requests": 1, "masked": 2},
    ]
    month = history.summary(30)
    assert len(month["series"]) == 30
    assert month["series"][0] == {"day": "2026-11-29", "requests": 1, "masked": 2}
    assert month["requests"] == 5 and month["groups"] == [{**EMAIL, "count": 10}]
    clock = now - 1  # A clock correction cannot resurrect a pruned record.
    assert history.summary(30)["requests"] == 4
    clock = now + 30 * 86400
    assert history.summary(30)["groups"] == []
    clock = now
    assert history.summary()["requests"] == 0


def test_record_cap_preserves_newest_ids(monkeypatch):
    monkeypatch.setattr(history, "_MAX_RECORDS", 3)
    for n in range(5):
        assert write(restored=n)
    data = history.summary()
    assert data["requests"] == 3
    assert data["groups"] == [{**EMAIL, "count": 6}]
    assert [r["restored"] for r in data["records"]] == [4, 3, 2]


def test_evicting_records_updates_all_totals(monkeypatch):
    monkeypatch.setattr(history, "_MAX_RECORDS", 2)
    blocked = {**EMAIL, "action": "block", "count": 3}
    warning = {**EMAIL, "action": "warn", "count": 4}
    assert write(hits=[blocked, warning, EMAIL], result="blocked", restored=8, unresolved=3)
    assert write(hits=[warning])
    assert write()
    data = history.summary()
    assert data["requests"] == 2 and data["masked"] == 2 and data["warned"] == 4
    assert data["groups"] == [warning, EMAIL]
    assert data["blocked"] == data["unresolved"] == data["restored"] == 0
    assert data["series"][-1]["requests"] == 2 and data["series"][-1]["masked"] == 2


@pytest.mark.parametrize("options", [
    {"mode": "unknown"}, {"mode": None}, {"result": "other"}, {"hits": []}, {"hits": ()},
    {"hits": [EMAIL, {**EMAIL, "value": "synthetic-private-value"}]},
    {"hits": [{**EMAIL, "prefix": "synthetic-private-value"}]},
    {"hits": [{**EMAIL, "kind": ""}]}, {"hits": [{**EMAIL, "kind": "\n"}]},
    {"hits": [{**EMAIL, "kind": "x" * 129}]}, {"hits": [{**EMAIL, "kind": None}]},
    {"hits": [{**EMAIL, "action": "other"}]}, {"hits": [{**EMAIL, "by": "other"}]},
    {"hits": [{**EMAIL, "count": 0}]}, {"hits": [{**EMAIL, "count": -1}]},
    {"hits": [{**EMAIL, "count": True}]}, {"hits": [{**EMAIL, "count": 2.5}]},
    {"hits": [{**EMAIL, "count": 10**20}]}, {"hits": [{**EMAIL, "count": 600000}] * 2},
    {"hits": [EMAIL] * 1025}, {"unresolved": False}, {"unresolved": 2**64},
    {"restored": -1}, {"restored": "2"},
])
def test_invalid_record_never_opens_database_or_logs_input(options, store, caplog):
    assert write(**options) is False
    assert not store.exists()
    assert "synthetic-private-value" not in caplog.text
    assert str(store) not in caplog.text


def test_wrong_or_damaged_database_fails_quietly(store, caplog):
    with closing(sqlite3.connect(store)) as db:
        db.execute("CREATE TABLE application_data(label TEXT)")
    store.chmod(0o600)
    for original in (store.read_bytes(), b"invalid synthetic sqlite file"):
        store.write_bytes(original)
        assert not write()
        with pytest.raises(history.HistoryUnavailable) as error:
            history.summary()
        assert str(store) not in str(error.value) + caplog.text
        assert store.read_bytes() == original


def test_external_write_lock_does_not_hold_up_requests(store):
    assert write()
    with closing(sqlite3.connect(store)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        assert not write()
        assert time.monotonic() - start < 1
        assert history.summary()["requests"] == 1
    assert write()
    assert history.summary()["requests"] == 2


@pytest.mark.parametrize("locked", [False, True])
def test_thirty_simultaneous_closes_share_short_write_attempts(store, monkeypatch, locked):
    """Count SQLite opens, not host-dependent filesystem latency."""
    assert history.summary()["requests"] == 0
    connect = sqlite3.connect
    timeouts = []
    start = Barrier(30)

    def measured(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        return connect(*args, **kwargs)

    def worker(i):
        start.wait(timeout=10)
        return write(hits=[EMAIL, {**EMAIL, "action": "warn"}], restored=i)

    with closing(connect(store)) as external:
        if locked:
            external.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patch, ThreadPoolExecutor(30) as workers:
            patch.setattr(history.sqlite3, "connect", measured)
            accepted = list(workers.map(worker, range(30)))
        assert accepted == [not locked] * 30
        assert len(timeouts) < 30
        assert max(timeouts) <= 0.010
        expected = 0 if locked else 30
        report = history.summary()
        assert report["requests"] == expected
        assert report["masked"] == report["warned"] == expected * 2
        assert report["restored"] == sum(range(expected))
        assert sorted(row["restored"] for row in report["records"]) == list(range(expected))
    assert write()
    assert history.summary()["requests"] == expected + 1


def test_stalled_database_open_does_not_queue_other_closes(monkeypatch, store):
    opened, resume = Event(), Event()
    connect = sqlite3.connect

    def stalled(path, **kwargs):
        if path == store:
            opened.set()
            assert resume.wait(timeout=5)
        return connect(path, **kwargs)

    monkeypatch.setattr(history.sqlite3, "connect", stalled)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(write, restored=1)
        try:
            assert opened.wait(timeout=5)
            # The second record must not appear later when the open completes.
            assert pool.submit(write, restored=2).result(timeout=1) is False
            with monkeypatch.context() as patch:
                patch.setenv(ENV, str(store.with_name("other.sqlite")))
                assert write(restored=3)
                assert history.summary()["restored"] == 3
        finally:
            resume.set()
        assert first.result(timeout=5)
    assert history.summary()["restored"] == 1


def test_hardlinked_database_is_unavailable(store):
    assert write()
    alias = store.with_name("alias")
    alias.hardlink_to(store)
    assert not write()
    with pytest.raises(history.HistoryUnavailable):
        history.summary()


def test_symlinks_including_parent_and_auxiliary_files_are_rejected(store, monkeypatch):
    target = store.with_name("untouched")
    target.touch(mode=0o600)
    try:
        store.symlink_to(target)
    except OSError:
        pytest.skip("Symbolic links are unavailable in this environment")
    assert not write()
    with pytest.raises(history.HistoryUnavailable):
        history.summary()
    assert not target.read_bytes()
    store.unlink()
    store.with_name(store.name + "-wal").symlink_to(target)
    assert not write()
    assert not target.read_bytes()
    alias = store.with_name("alias")
    target_dir = store.with_name("target_dir")
    target_dir.mkdir()
    alias.symlink_to(target_dir, target_is_directory=True)
    monkeypatch.setenv(ENV, str(alias / "new.sqlite"))
    assert not write()
    assert not (target_dir / "new.sqlite").exists()


def test_posix_permissions_and_private_directory(store):
    if os.name != "posix":
        pytest.skip("POSIX file permissions")
    assert write()
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    store.chmod(0o644)
    assert not write()
    with pytest.raises(history.HistoryUnavailable):
        history.summary()
    store.chmod(0o600)
    store.parent.chmod(0o777)
    try:
        assert not write()
    finally:
        store.parent.chmod(0o700)


def test_directory_junction_is_not_a_trusted_parent(store, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows junctions")
    import _winapi

    alias = store.with_name("junction")
    target = store.with_name("target")
    target.mkdir()
    _winapi.CreateJunction(str(target), str(alias))
    try:
        monkeypatch.setenv(ENV, str(alias / "new.sqlite"))
        assert not write()
        with pytest.raises(history.HistoryUnavailable):
            history.summary()
        assert not (target / "new.sqlite").exists()
    finally:
        alias.rmdir()


def test_concurrent_initialization_and_writes_are_atomic():
    barrier = Barrier(4)

    def writer(_):
        barrier.wait(timeout=5)
        return sum(write(hits=[EMAIL, {**EMAIL, "action": "warn"}]) for _ in range(8))

    with ThreadPoolExecutor(4) as pool:
        accepted = sum(pool.map(writer, range(4)))
    assert accepted > 0
    report = history.summary()
    assert report["requests"] == accepted
    assert report["warned"] == report["masked"] == accepted * 2
    assert len(report["records"]) == accepted
    assert all(len(r["hits"]) == 2 for r in report["records"])


def test_invalid_data_in_database_is_never_reflected(store):
    assert write()
    with closing(sqlite3.connect(store)) as db:
        db.execute("UPDATE hits SET source='synthetic-private-value'")
        db.commit()
    with pytest.raises(history.HistoryUnavailable):
        history.summary()


def test_batched_expiry_remains_invisible_after_a_clock_correction(monkeypatch):
    monkeypatch.setattr(history, "_PRUNE_BATCH", 2)
    now = int(time.time())
    clock = now
    monkeypatch.setattr(time, "time", lambda: clock)
    for _ in range(8):
        assert write()
    clock += 31 * 86400
    assert write(restored=1)
    assert history.summary()["requests"] == 1
    clock = now
    assert history.summary(30)["requests"] == 0
    clock += 31 * 86400
    assert history.summary()["restored"] == 1


def test_unmarked_existing_database_is_never_claimed_even_if_it_is_empty(store):
    with closing(sqlite3.connect(store)) as db:
        db.execute("VACUUM")
    store.chmod(0o600)
    original = store.read_bytes()
    assert original
    assert not write()
    with pytest.raises(history.HistoryUnavailable):
        history.summary()
    assert store.read_bytes() == original


def test_valid_filename_is_not_parsed_as_sqlite_options(monkeypatch, store):
    path = store.with_name("opt #test%23.sqlite")
    monkeypatch.setenv(ENV, str(path))
    assert write()
    assert path.exists()
    assert history.summary()["requests"] == 1
