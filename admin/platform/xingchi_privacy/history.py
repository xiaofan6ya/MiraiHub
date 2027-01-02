"""Opt-in, count-only history for the Xingchi Magpie panel.

Use an absolute XINGCHI_MAGPIE_HISTORY file in an existing private directory.
Each transaction owns its SQLite connection. The file is never an ORM database.
"""
from __future__ import annotations

import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path
from threading import Event, Lock

_APPLICATION_ID = 0x584D4831  # XMH1
_MODES = ("off", "normal", "strict")
_RESULTS = ("finished", "blocked", "closed")
_SOURCES = ("rule", "known", "word", "yours")
_ACTIONS = ("mask", "warn", "block")
_DAY = 86400
_BEIJING = 8 * 3600
_EPOCH = date(1970, 1, 1)
_MAX_COUNT = 1_000_000
_MAX_RECORDS = 50_000
_PRUNE_BATCH = 64
_PAGE = 40
_WRITE_BATCH = 32
_WRITE_TIMEOUT = 0.010
_JOIN_TIMEOUT = 0.060


class HistoryUnavailable(RuntimeError):
    """History is disabled or storage is unavailable."""


def _kinds():
    # Magpie also calls this module, so defer the import until first use.
    from .magpie import SUPPORTED_KINDS

    return (*SUPPORTED_KINDS, "TERM", "CUSTOM")


def _path(filename=None):
    path = Path(filename if filename is not None else os.environ.get("XINGCHI_MAGPIE_HISTORY", ""))
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise HistoryUnavailable()
    if os.name == "nt" and (
            len(path.drive) != 2 or path.is_reserved()
            or any(":" in p or p.endswith((" ", ".")) for p in path.parts[1:])):
        raise HistoryUnavailable()
    # Inspect ancestors first so a link is rejected before traversing it.
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or _reparse(info):
            raise HistoryUnavailable()
        if os.name == "posix":
            sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX and parent != path.parent
            if info.st_uid not in (os.geteuid(), 0) or (info.st_mode & 0o022 and not sticky_root):
                raise HistoryUnavailable()

    # SQLite's auxiliary files must be private too. On Windows the directory
    # ACL determines access and junctions are treated like symlinks.
    missing = False
    for suffix in ("", "-journal", "-wal", "-shm"):
        file = Path(str(path) + suffix)
        try:
            info = file.lstat()
        except FileNotFoundError:
            if not suffix:
                missing = True
            continue
        if not stat.S_ISREG(info.st_mode) or _reparse(info) or info.st_nlink != 1:
            raise HistoryUnavailable()
        if os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise HistoryUnavailable()
    if not missing:
        return path
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    return path


def _reparse(info):
    return getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _initialize(db):
    # BEGIN IMMEDIATE creates a page even in a new file, so check this first.
    empty = db.execute("PRAGMA page_count").fetchone()[0] == 0
    db.execute("BEGIN IMMEDIATE")
    # Concurrent creators recheck the marker after acquiring the write lock.
    marker = db.execute("PRAGMA application_id").fetchone()[0]
    if marker == 0 and empty and db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
        db.execute("""CREATE TABLE records(
            id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, mode TEXT NOT NULL,
            result TEXT NOT NULL, restored INTEGER NOT NULL, unresolved INTEGER NOT NULL,
            masked INTEGER NOT NULL)""")
        db.execute("CREATE INDEX records_at ON records(at)")
        db.execute("""CREATE TABLE hits(
            rid INTEGER REFERENCES records(id) ON DELETE CASCADE, kind TEXT, source TEXT,
            action TEXT, amount INTEGER NOT NULL,
            PRIMARY KEY(rid, kind, source, action)) WITHOUT ROWID""")
        db.execute("""CREATE TABLE daily(
            day INTEGER PRIMARY KEY, requests INTEGER, masked INTEGER,
            blocked INTEGER, restored INTEGER, unresolved INTEGER)""")
        db.execute("""CREATE TABLE daily_hits(
            day INTEGER, kind TEXT, source TEXT, action TEXT, amount INTEGER,
            PRIMARY KEY(day, kind, source, action)) WITHOUT ROWID""")
        # Keep polling costs proportional to the number of days and categories.
        # Use the same transaction for the detail rows and their rollups.
        db.execute(f"""CREATE TRIGGER add_record AFTER INSERT ON records BEGIN
            INSERT INTO daily VALUES ((NEW.at + {_BEIJING}) / {_DAY}, 1, NEW.masked,
                NEW.result='blocked', NEW.restored, NEW.unresolved)
            ON CONFLICT(day) DO UPDATE SET requests=requests+1, masked=masked+excluded.masked,
                blocked=blocked+excluded.blocked, restored=restored+excluded.restored,
                unresolved=unresolved+excluded.unresolved;
        END""")
        db.execute(f"""CREATE TRIGGER add_hit AFTER INSERT ON hits BEGIN
            INSERT INTO daily_hits
                SELECT (at + {_BEIJING}) / {_DAY}, NEW.kind, NEW.source, NEW.action, NEW.amount
                FROM records WHERE id=NEW.rid
            ON CONFLICT(day, kind, source, action) DO UPDATE SET amount=amount+excluded.amount;
        END""")
        # A record can be evicted before its day's retention window closes.
        # Subtract all its hits before ON DELETE CASCADE removes the details.
        db.execute(f"""CREATE TRIGGER drop_record BEFORE DELETE ON records BEGIN
            UPDATE daily SET requests=requests-1, masked=masked-OLD.masked,
                blocked=blocked-(OLD.result='blocked'), restored=restored-OLD.restored,
                unresolved=unresolved-OLD.unresolved
            WHERE day=(OLD.at + {_BEIJING}) / {_DAY};
            UPDATE daily_hits SET amount=amount-(SELECT amount FROM hits
                WHERE rid=OLD.id AND kind=daily_hits.kind AND source=daily_hits.source
                  AND action=daily_hits.action)
            WHERE day=(OLD.at + {_BEIJING}) / {_DAY}
              AND (kind, source, action) IN (SELECT kind, source, action FROM hits WHERE rid=OLD.id);
            DELETE FROM daily_hits WHERE day=(OLD.at + {_BEIJING}) / {_DAY} AND amount=0;
            DELETE FROM daily WHERE day=(OLD.at + {_BEIJING}) / {_DAY} AND requests=0;
        END""")
        db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
    elif marker != _APPLICATION_ID:
        raise HistoryUnavailable()
    db.commit()
    db.execute("PRAGMA journal_mode=WAL").fetchone()


@contextmanager
def _database(filename=None, *, timeout=0.06):
    with closing(sqlite3.connect(_path(filename), timeout=timeout, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        marker = db.execute("PRAGMA application_id").fetchone()[0]
        if marker == 0:
            _initialize(db)
        elif marker != _APPLICATION_ID:
            raise HistoryUnavailable()
        db.execute("PRAGMA synchronous=NORMAL")
        db.row_factory = sqlite3.Row
        yield db
        db.commit()


def _valid_count(value, upper=_MAX_COUNT):
    return type(value) is int and 0 <= value <= upper


def _checked_hit(row, kinds, upper):
    if (row["kind"] not in kinds or row["by"] not in _SOURCES or row["action"] not in _ACTIONS
            or not _valid_count(row["count"], upper) or not row["count"]):
        raise HistoryUnavailable()
    return dict(row)


def _merge(hits):
    if type(hits) is not list or not 1 <= len(hits) <= 1024:
        raise ValueError
    kinds = _kinds()
    merged = {}
    for hit in hits:
        if type(hit) is not dict or hit.keys() != {"kind", "by", "action", "count"}:
            raise ValueError
        kind, by, action, count = hit["kind"], hit["by"], hit["action"], hit["count"]
        if (type(kind) is not str or not 1 <= len(kind) <= 128 or not kind.isprintable()
                or not kind.strip() or type(by) is not str or by not in _SOURCES
                or type(action) is not str or action not in _ACTIONS
                or not _valid_count(count) or not count):
            raise ValueError
        # A custom rule can reuse a built-in kind. Never store its chosen label.
        key = (kind if by != "yours" and kind in kinds else "CUSTOM", by, action)
        merged[key] = merged.get(key, 0) + count
    if sum(merged.values()) > _MAX_COUNT:
        raise ValueError
    return merged


def _day(at):
    return (at + _BEIJING) // _DAY


def _prune(db, today):
    # A dormant installation can have 50,000 expired rows on its next
    # request. Limit each transaction, but exclude every expired day at once.
    # Persist the cutoff so a clock correction cannot expose stale details.
    previous = db.execute("PRAGMA user_version").fetchone()[0]
    first = max(previous, today - 29)
    cutoff = first * _DAY - _BEIJING
    if db.execute("SELECT 1 FROM records WHERE at < ? LIMIT 1", (cutoff,)).fetchone():
        if first > previous:
            db.execute(f"PRAGMA user_version={first}")
        db.execute("""DELETE FROM records WHERE id IN (
            SELECT id FROM records WHERE at < ? ORDER BY at LIMIT ?
        )""", (cutoff, _PRUNE_BATCH))
    return first


class _Batch:
    def __init__(self, row):
        self.rows = {id(row): row}
        self.done = Event()
        self.saved = False


_pending: dict[str, _Batch] = {}
_lock = Lock()


def _store(filename, row):
    # Coalesce only callers that overlap the first caller's open/lock attempt.
    # No background writer, batching delay, shared connection or lock around I/O.
    with _lock:
        batch = _pending.get(filename)
        leader = batch is None
        if leader:
            batch = _pending[filename] = _Batch(row)
        elif len(batch.rows) < _WRITE_BATCH:
            batch.rows[id(row)] = row
        else:
            return False
    if not leader:
        if not batch.done.wait(_JOIN_TIMEOUT):
            with _lock:
                if _pending.get(filename) is batch:
                    # Withdraw before the transaction if opening storage stalls.
                    del batch.rows[id(row)]
                    return False
            # Already included. Only the leader can confirm the transaction.
            batch.done.wait()
        return batch.saved
    try:
        with _database(filename, timeout=_WRITE_TIMEOUT) as db:
            db.execute("BEGIN IMMEDIATE")
            with _lock:
                del _pending[filename]
            now = int(time.time())
            if _prune(db, _day(now)) > _day(now):
                return False
            for mode, result, restored, unresolved, masked, merged in batch.rows.values():
                rid = db.execute(
                    "INSERT INTO records(at, mode, result, restored, unresolved, masked) VALUES(?,?,?,?,?,?)",
                    (now, mode, result, restored, unresolved, masked),
                ).lastrowid
                db.executemany("INSERT INTO hits VALUES(?,?,?,?,?)",
                               ((rid, *key, count) for key, count in merged.items()))
            # AUTOINCREMENT prevents a cursor from ever referring to a new
            # inspection. This range delete avoids counting all rows per write.
            if rid > _MAX_RECORDS:
                db.execute("DELETE FROM records WHERE id <= ?", (rid - _MAX_RECORDS,))
            # Release the other callers as soon as the transaction commits.
            # Closing the last connection may trigger a slow WAL checkpoint.
            db.commit()
            batch.saved = True
            batch.done.set()
        return True
    finally:
        with _lock:
            if _pending.get(filename) is batch:
                del _pending[filename]
        batch.done.set()


def record(*, mode, result, hits, restored=0, unresolved=0) -> bool:
    """Write an entire inspection or nothing. Never interrupt a gateway request."""
    filename = os.environ.get("XINGCHI_MAGPIE_HISTORY")
    if not filename:
        return False
    try:
        if (type(mode) is not str or mode not in _MODES
                or type(result) is not str or result not in _RESULTS
                or not _valid_count(restored) or not _valid_count(unresolved)):
            return False
        merged = _merge(hits)
        masked = sum(n for (_, _, action), n in merged.items() if action == "mask")
        return _store(filename, (mode, result, restored, unresolved, masked, merged))
    except Exception:
        # Deliberately quiet. Even a driver error can include the private path.
        return False


def _read(db, days, kind, action, before):
    today = _day(int(time.time()))
    first = today - days + 1
    # Only take a write lock when a reader actually needs to prune rows.
    cutoff = (today - 29) * _DAY - _BEIJING
    if db.execute("SELECT 1 FROM records WHERE at < ? LIMIT 1", (cutoff,)).fetchone():
        db.execute("BEGIN IMMEDIATE")
        _prune(db, today)
        db.commit()
    db.execute("BEGIN")
    start = max(first, db.execute("PRAGMA user_version").fetchone()[0])
    bounds = (start * _DAY - _BEIJING, (today + 1) * _DAY - _BEIJING)
    series = [{"day": (_EPOCH + timedelta(days=i)).isoformat(), "masked": 0, "requests": 0}
              for i in range(first, today + 1)]
    stats = dict(days=days, series=series, requests=0, masked=0, warned=0, blocked=0,
                 restored=0, unresolved=0, groups=[], records=[], more=False)
    kinds = _kinds()
    for row in db.execute("SELECT * FROM daily WHERE day BETWEEN ? AND ?", (start, today)):
        n = row["requests"]
        if (not _valid_count(n, _MAX_RECORDS) or not n or not _valid_count(row["blocked"], n)
                or not all(_valid_count(row[k], n * _MAX_COUNT)
                           for k in ("masked", "restored", "unresolved"))):
            raise HistoryUnavailable()
        series[row["day"] - first].update(masked=row["masked"], requests=row["requests"])
        for name in ("requests", "masked", "blocked", "restored", "unresolved"):
            stats[name] += row[name]

    for row in db.execute("""
        SELECT kind, source AS "by", action, sum(amount) AS count
        FROM daily_hits WHERE day BETWEEN ? AND ?
        GROUP BY kind, source, action ORDER BY count DESC, kind, source, action
    """, (start, today)):
        stats["groups"].append(_checked_hit(row, kinds, stats["requests"] * _MAX_COUNT))
        if row["action"] == "warn":
            stats["warned"] += row["count"]

    if stats["masked"] != sum(h["count"] for h in stats["groups"] if h["action"] == "mask"):
        raise HistoryUnavailable()

    filters = "at >= ? AND at < ?"
    values = list(bounds)
    if before:
        filters += " AND id < ?"
        values.append(before)
    if kind or action:
        filters += " AND EXISTS (SELECT 1 FROM hits WHERE rid=id"
        if kind:
            filters += " AND kind=?"
            values.append(kind)
        if action:
            filters += " AND action=?"
            values.append(action)
        filters += ")"

    rows = db.execute(f"""
        SELECT id, at, mode, result, restored, unresolved FROM records NOT INDEXED
        WHERE {filters} ORDER BY id DESC LIMIT ?
    """, (*values, _PAGE + 1)).fetchall()
    stats["more"] = len(rows) > _PAGE
    for row in rows[:_PAGE]:
        if (type(row["at"]) is not int or row["mode"] not in _MODES or row["result"] not in _RESULTS
                or not _valid_count(row["restored"]) or not _valid_count(row["unresolved"])):
            raise HistoryUnavailable()
        hits = [_checked_hit(h, kinds, _MAX_COUNT) for h in db.execute(
            'SELECT kind, source AS "by", action, amount AS count FROM hits WHERE rid=?',
            (row["id"],))]
        if not hits:
            raise HistoryUnavailable()
        stats["records"].append(dict(row, hits=hits))
    if not kind and not action and not before and len(rows) != min(stats["requests"], _PAGE + 1):
        raise HistoryUnavailable()
    return stats


def summary(days=7, *, kind="", action="", before=0) -> dict:
    """Aggregate all matching days in one snapshot and return a page of records."""
    if (type(days) is not int or days not in (7, 30)
            or type(kind) is not str or (kind and kind not in _kinds())
            or type(action) is not str or (action and action not in _ACTIONS)
            or type(before) is not int or not 0 <= before < 2**63):
        raise ValueError("Invalid history query")
    try:
        with _database() as db:
            return _read(db, days, kind, action, before)
    except Exception:
        raise HistoryUnavailable() from None
