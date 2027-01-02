"""Run the pinned Magpie masker locally, isolated by authenticated owner and thread.

Magpie keeps its known-value index at process scope. A worker has one owner and
conversation for its entire lifetime. Its stdin and stdout are private pipes.
The pipes carry plaintext. Never log frames or forward child diagnostics.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import secrets
import struct
import subprocess
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from admin.platform.privacy_contract import PrivacyBlocked, PrivacyModuleUnavailable

MAX_FRAME = 32 * 1024 * 1024
# Isolate every active conversation and cap the number of local processes.
try:
    MAX_WORKERS = max(1, min(32, int(os.environ.get("XINGCHI_MAGPIE_WORKERS", "16"))))
except ValueError:
    MAX_WORKERS = 16
MAX_WRITERS = 32
IDLE_SECONDS = 15 * 60
PIPE_SECONDS = 35
_KINDS = frozenset("""
API_KEY TOKEN PASSWORD PRIVATE_KEY SECRET WALLET_KEY WIF_KEY BIP32_KEY SOLANA_KEY SOLANA_KEYPAIR
NEAR_KEY SUI_KEY APTOS_KEY STELLAR_KEY NOSTR_KEY AGE_KEY ZCASH_KEY SEED_PHRASE
EMAIL PHONE ID_CARD BANK_CARD SSN PASSPORT IBAN BIRTHDAY MAC SERIAL USCC USERNAME HOSTNAME IP BUCKET
""".split())
SUPPORTED_KINDS = tuple(sorted(_KINDS))
_SALT = secrets.token_bytes(32)


def validate_actions(actions: dict) -> dict:
    if not isinstance(actions, dict) or not actions.keys() <= _KINDS or any(
            value not in ("block", "warn") for value in actions.values()):
        raise ValueError("Invalid masking actions")
    return dict(actions)


class Blocked(PrivacyBlocked):
    def __init__(self, kind):
        super().__init__(kind if kind in _KINDS else "sensitive_data")


class HistoryExpired(Exception):
    """A continuation needs the writer's original in-memory redaction map."""


def conversation(owner: str, thread: str) -> bytes:
    """Never share state on a guessed thread or an anonymous connection."""
    if not owner or not thread:
        return secrets.token_bytes(32)
    data = json.dumps([owner, thread], ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.blake2b(data, key=_SALT, digest_size=32).digest()


def request_scope(owner, headers, body):
    """Use explicit identifiers only. Transport defaults and prompt hashes are not identities."""
    from admin.platform.xingchi.core import client

    # A repeated header can have different first/last-value semantics at
    # different HTTP layers. Never attach such a request to a prior map.
    getlist = getattr(headers, "getlist", None)
    session_names = ("session-id", "x-session-id", "x-conversation-id", "session_id")
    thread_names = ("thread-id", "thread_id")
    if getlist and any(len(getlist(name)) > 1 for name in (
            *session_names, *thread_names, "x-codex-turn-metadata", "x-thread-id",
            "x-codex-agent-id", "x-agent-id", "x-codex-subagent-id", "x-subagent-id",
            "x-child-session-id", "x-codex-parent-thread-id", "x-parent-thread-id",
            "x-parent-session-id")):
        return secrets.token_bytes(32), False
    meta = client._turn_metadata_object(headers, body)
    cm = body.get("client_metadata")
    cm = cm if isinstance(cm, dict) else {}

    def field(key, names):
        values = [client._header_value(headers, name) for name in names]
        values.extend(source.get(key) for source in (meta, cm, body))
        # Keep the entire value, including suffixes suppressed by transport limits.
        # Conflicting aliases are separate from either single-identifier scope.
        result = []
        for value in values:
            if value is None or value == "":
                continue
            if (not isinstance(value, str) or not value.strip() or len(value) > 4096
                    or not value.isprintable()):
                raise ValueError
            if value not in result:
                result.append(value)
        return result

    try:
        session = field("session_id", session_names)
        thread = field("thread_id", thread_names)
    except ValueError:
        return secrets.token_bytes(32), False
    child = client.child_scope(headers, body)
    if owner and child:
        return conversation(owner, "child:" + child), False
    if not owner or not (session or thread):
        return secrets.token_bytes(32), True
    return conversation(owner, json.dumps([session, thread], ensure_ascii=True)), False


def _encode(value) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (RecursionError, ValueError, TypeError, UnicodeError):
        raise PrivacyBlocked("unsupported_payload") from None


def _exact(stream, n):
    data = stream.read(n)
    if len(data) != n:
        raise EOFError
    return data


class _Worker:
    def __init__(self, binary):
        opts = {"GOMAXPROCS": "2", "GOMEMLIMIT": "48MiB", "GOTRACEBACK": "none"}
        if os.name == "nt" and os.environ.get("SYSTEMROOT"):
            opts["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        try:
            if not Path(binary).is_absolute():
                raise ValueError
            self.process = subprocess.Popen(
                [binary], env=opts, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, TypeError, ValueError):
            raise PrivacyModuleUnavailable() from None
        self.lock = threading.Lock()
        # The watchdog must be able to interrupt an exchange that owns lock.
        self.stop_lock = threading.Lock()
        self.generation = secrets.token_bytes(32)
        self.deadline = 0
        self.used = time.monotonic()
        self.active = 0
        self.sequence = 0

    def stop(self):
        with self.stop_lock:
            try:
                self.process.kill()
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            for stream in (self.process.stdin, self.process.stdout):
                try:
                    stream.close()
                except (ValueError, OSError):
                    pass

    def exchange(self, op, ident, payload=b""):
        if len(payload) > MAX_FRAME:
            raise PrivacyBlocked("payload_too_large")
        with self.lock:
            self.deadline = time.monotonic() + PIPE_SECONDS
            try:
                proc = self.process
                proc.stdin.write(struct.pack("!cQI", op, ident, len(payload)))
                proc.stdin.write(payload)
                proc.stdin.flush()
                status, n = struct.unpack("!cI", _exact(proc.stdout, 5))
                if n > MAX_FRAME:
                    raise ValueError
                result = _exact(proc.stdout, n)
                if status == b"B" and op == b"M":
                    raise Blocked(result.decode("ascii", "replace"))
                if status == b"E" and not result and op == b"V":
                    raise InvalidConfig
                if status == b"E" and not result:
                    raise PrivacyModuleUnavailable()
                if op in (b"V", b"C") and result:
                    raise ValueError
                if status != b"+" and not (op in (b"M", b"T") and status in (b"!", b"B")):
                    raise ValueError
                return status, result
            except PrivacyBlocked:
                raise
            except (OSError, ValueError, EOFError, struct.error):
                self.stop()
                raise PrivacyModuleUnavailable() from None
            finally:
                self.deadline = 0


_pool: dict[tuple[str, bytes], _Worker] = {}
_starting: dict[tuple[str, bytes], object] = {}
_trials: dict[object, _Worker | None] = {}
_lock = threading.Condition()
_reaper = None


def _reap():
    """Free idle memory even if traffic stops. A stuck helper cannot hold a pipe forever."""
    global _reaper
    while True:
        time.sleep(1)
        now = time.monotonic()
        with _lock:
            if not _pool:
                _reaper = None
                return
            expired = [_pool.pop(key) for key, worker in list(_pool.items())
                       if worker.process.poll() is not None
                       or (worker.active == 0 and now - worker.used >= IDLE_SECONDS)
                       or (worker.deadline and now >= worker.deadline)]
        for worker in expired:
            worker.stop()


def shutdown():
    with _lock:
        workers = list(_pool.values())
        workers.extend(worker for worker in _trials.values() if worker is not None)
        _trials.clear()
        _pool.clear()
        _starting.clear()
        _lock.notify_all()
    for worker in workers:
        worker.stop()


atexit.register(shutdown)


def _acquire(binary: str, scope: bytes):
    global _reaper
    key = binary, scope
    with _lock:
        pending = _starting.get(key)
        if pending is not None:
            if not _lock.wait_for(lambda: _starting.get(key) is not pending, PIPE_SECONDS):
                raise PrivacyModuleUnavailable()
        worker = _pool.get(key)
        if worker is not None and worker.process.poll() is not None:
            _pool.pop(key).stop()
            worker = None
        if worker is not None:
            if worker.active >= MAX_WRITERS:
                raise PrivacyModuleUnavailable()
            worker.active += 1
            worker.sequence += 1
            return worker, worker.sequence
        if pending is not None:
            raise PrivacyModuleUnavailable()
        if len(_pool) + len(_starting) >= MAX_WORKERS:
            # A crashed helper cannot reserve the final slot through a
            # stranded writer. Otherwise evict only an idle conversation.
            candidates = (k for k, w in _pool.items()
                          if w.active == 0 or w.process.poll() is not None)
            oldest = min(candidates, key=lambda k: _pool[k].used, default=None)
            if oldest is None:
                raise PrivacyModuleUnavailable()
            _pool.pop(oldest).stop()
        pending = _starting[key] = object()

    # Process creation can take seconds. Reserve one slot per conversation
    # without stalling exchanges, cleanup or startup in other conversations.
    try:
        worker = _Worker(binary)
        with _lock:
            if _starting.get(key) is not pending:  # shutdown during startup
                worker.stop()
                raise PrivacyModuleUnavailable()
            if _reaper is None:
                try:
                    reaper = threading.Thread(target=_reap, name="magpie-idle", daemon=True)
                    reaper.start()
                except (RuntimeError, OSError):
                    worker.stop()
                    raise PrivacyModuleUnavailable() from None
                _reaper = reaper
            worker.active = worker.sequence = 1
            _pool[key] = worker
            del _starting[key]
            _lock.notify_all()
            return worker, worker.sequence
    except BaseException:
        with _lock:
            if _starting.get(key) is pending:
                del _starting[key]
                _lock.notify_all()
        raise


class InvalidConfig(Exception):
    pass


def _config(mode, actions, options):
    data = {"mode": mode, "actions": dict(sorted(validate_actions(actions).items()))}
    if options is not None:
        data["options"] = json.loads(json.dumps(options, sort_keys=True))
    return _encode(data)


def _header(raw):
    try:
        summary, body = raw.split(b"\n", 1)
        summary = json.loads(summary)
        if not isinstance(summary, dict):
            raise ValueError
        return summary, body
    except (ValueError, RecursionError):
        raise PrivacyModuleUnavailable() from None


def _checked_hits(meta, kinds):
    """Only the declared count fields may reach an admin preview or history."""
    hits = meta.get("hits")
    if meta.keys() != {"hits"} or not isinstance(hits, list) or len(hits) > 1024:
        raise PrivacyModuleUnavailable()
    for hit in hits:
        if (not isinstance(hit, dict) or hit.keys() != {"kind", "by", "action", "count"}
                or not isinstance(hit["kind"], str) or hit["kind"] not in kinds
                or hit["by"] not in ("rule", "known", "word", "yours")
                or hit["action"] not in ("mask", "warn", "block")
                or type(hit["count"]) is not int or hit["count"] <= 0):
            raise PrivacyModuleUnavailable()
    return hits


class Call:
    def __init__(self, binary: str, scope: bytes, mode: str, actions: dict, options=None, *, isolated=None):
        self.mode = mode
        self.config = _config(mode, actions, options)
        self.record = isolated is None and bool(os.environ.get("XINGCHI_MAGPIE_HISTORY"))
        # Older helpers silently ignore options on M. Requiring T also when
        # history is disabled makes an incompatible install fail closed.
        self.traced = self.record or isolated is not None or options is not None
        self.hit_kinds = _KINDS | {"TERM"}
        if options:
            self.hit_kinds |= {rule["kind"] for rule in options.get("rules", [])}
        self.drained = self.started = False
        self.hits = []
        self.restored = self.unresolved = 0
        self.blocked = False
        self.pooled = isolated is None
        if self.pooled:
            # A known value or a previously kept allow-list decision must not
            # survive a change of policy. Retain the conversation's raw scope
            # in the stateful binding so anonymous continuation stays possible.
            identity = self.config
            if options is not None:
                from .panel import defaults
                if options == defaults():
                    identity = _config(mode, actions, None)
            key = hashlib.blake2b(scope + identity, key=_SALT, digest_size=32).digest()
            self.worker, self.ident = _acquire(binary, key)
        else:
            self.worker, self.ident = isolated, 1
        self.lock = threading.Lock()
        self.closed = False
        self.warned = False

    def _exchange(self, op, payload=b""):
        if self.closed:
            raise PrivacyModuleUnavailable()
        return self.worker.exchange(op, self.ident, payload)

    def mask(self, body):
        with self.lock:
            status, data = self._exchange(b"T" if self.traced else b"M",
                                          self.config + b"\n" + _encode(body))
            if self.traced:
                meta, data = _header(data)
                self.hits = _checked_hits(meta, self.hit_kinds)
                if status == b"B":
                    self.blocked = True
                    raise Blocked(data.decode("ascii", "replace"))
            self.started = True
            self.warned = status == b"!"
            try:
                masked = json.loads(data)
            except (ValueError, RecursionError):
                raise PrivacyModuleUnavailable() from None
            if (not isinstance(masked, dict) or masked.keys() != body.keys()
                    or masked.get("store") is not body.get("store")):
                raise PrivacyModuleUnavailable()
            return masked

    def feed(self, payload, *, sse):
        with self.lock:
            try:
                return self._exchange(b"S" if sse else b"J", payload)[1]
            except (PrivacyBlocked, PrivacyModuleUnavailable):
                # A failed chunk leaves an incomplete response. Cancel before
                # another thread can finish the writer and emit that prefix.
                self._close_locked(False)
                raise

    def _counts(self, op):
        stats, data = _header(self._exchange(op)[1])
        restored, unresolved = stats.get("restored"), stats.get("unresolved")
        if (stats.keys() != {"restored", "unresolved"} or (op == b"A" and data)
                or not all(type(n) is int and n >= 0 for n in (restored, unresolved))):
            raise PrivacyModuleUnavailable()
        self.restored, self.unresolved = restored, unresolved
        return data

    def _drain_locked(self):
        if self.drained:
            return b""
        data = self._counts(b"D") if self.traced else self._exchange(b"F")[1]
        self.drained = True
        return data

    def drain(self):
        """Collect bytes at EOF. Only the validated gateway terminal can confirm success."""
        with self.lock:
            return self._drain_locked()

    def close(self, *, finish=False, completed=False):
        with self.lock:
            return self._close_locked(finish, completed)

    def _close_locked(self, finish, completed=False):
        if self.closed:
            return b""
        result = "blocked" if self.blocked else "closed"
        try:
            if finish or self.drained:
                data = self._drain_locked()
                if completed:
                    result = "finished"
                return data
            if self.record and self.started and self.hits:
                self._counts(b"A")
                return b""
            return self._exchange(b"C")[1]
        except PrivacyModuleUnavailable:
            if finish:
                raise
            return b""
        finally:
            self.closed = True
            if self.pooled:
                with _lock:
                    self.worker.active -= 1
                    self.worker.used = time.monotonic()
            if self.record and self.hits:
                try:
                    from . import history
                    history.record(mode=self.mode, result=result, hits=self.hits,
                                   restored=self.restored, unresolved=self.unresolved)
                except Exception:
                    # Visibility is optional, masking is mandatory.
                    pass


class Turn:
    """One immutable policy per gateway request. Each retry gets its own writer."""
    def __init__(self, binary: str, scope: bytes, mode: str, actions: dict, options=None):
        self.binary = binary
        self.scope = scope
        self.mode = mode
        self.options = deepcopy(options)
        self.actions = validate_actions(actions)
        self.call: Call | None = None
        self.binding: tuple[bytes, bytes] | None = None

    def resume(self, binding):
        if not binding:
            raise HistoryExpired
        self.scope, _ = binding
        self.binding = binding

    def prepare(self, body):
        from .policy import _STRIP

        if body.get("background") not in (None, False):
            raise PrivacyBlocked("unsupported_payload")
        payload = {k: v for k, v in body.items() if k not in _STRIP and v is not None}
        payload["store"] = False
        if "input" not in payload:
            raise PrivacyBlocked("unsupported_payload")
        call = Call(self.binary, self.scope, self.mode, self.actions, self.options)
        try:
            current = self.scope, call.worker.generation
            if self.binding is not None and self.binding != current:
                raise HistoryExpired
            self.binding = current
            return call, call.mask(payload)
        except BaseException:
            call.close()
            raise

    def detach(self):
        call, self.call = self.call, None
        if call is None:
            raise PrivacyModuleUnavailable()
        return call


@contextmanager
def _isolated(binary):
    """Prevent trial calls from changing any conversation's known-value set."""
    token = object()
    with _lock:
        if len(_trials) >= 2:
            raise PrivacyModuleUnavailable()
        _trials[token] = None
    try:
        worker = _Worker(binary)
        try:
            with _lock:
                if token not in _trials:  # shutdown during process creation
                    raise PrivacyModuleUnavailable()
                _trials[token] = worker
            # Ephemeral processes are not in the normal idle/pipe reaper.
            timer = threading.Timer(PIPE_SECONDS, worker.stop)
            timer.daemon = True
            try:
                timer.start()
            except (RuntimeError, OSError):
                raise PrivacyModuleUnavailable() from None
            try:
                yield worker
            finally:
                timer.cancel()
        finally:
            worker.stop()
    finally:
        with _lock:
            _trials.pop(token, None)


def _verify(worker, config):
    try:
        worker.exchange(b"V", 0, config)
    except InvalidConfig:
        raise ValueError("invalid_magpie_policy") from None


def check_config(binary, mode, actions, options):
    with _isolated(binary) as worker:
        _verify(worker, _config(mode, actions, options))


def try_text(binary, mode, actions, options, sample):
    """Mask and round-trip the draft through the pinned engine, without inference."""
    with _isolated(binary) as worker:
        call = Call(binary, b"", mode, actions, options, isolated=worker)
        _verify(worker, call.config)
        try:
            try:
                masked = call.mask({"input": sample, "store": False})["input"]
            except Blocked:
                return {"after": "", "hits": call.hits, "blocked": True, "restored": 0,
                        "unresolved": 0, "roundtrip": False}
            response = {"type": "function_call", "arguments": json.dumps({"value": masked})}
            raw = call.feed(_encode(response), sse=False) + call.close(finish=True)
            try:
                restored = json.loads(json.loads(raw)["arguments"])["value"]
            except (ValueError, TypeError, KeyError, RecursionError):
                raise PrivacyModuleUnavailable() from None
            return {"after": masked, "hits": call.hits, "blocked": False,
                    "restored": call.restored, "unresolved": call.unresolved,
                    "roundtrip": restored == sample}
        finally:
            call.close()


def preview(binary, mode, actions, options=None):
    """Use the same gateway options and the real writer for synthetic examples only."""
    # A slash after the address triggers user@host in strict mode. The
    # upstream IP rule deliberately ignores documentation-only networks.
    sample = "Email: demo-24@miraihub-lab.org, IP: 93.184.216.34"
    info = {"platform": "xingchi", "engine": "magpie", "mode": mode, "before": sample,
            "after": sample, "sample_blocked": False, "credential_action": "off",
            "credential_blocked": False, "tool_restored": False}
    if mode == "debug":
        return info
    sample_url = "postgres://local:unit-fixture-only-234@localhost/db"
    outcome = try_text(binary, mode, actions, options, sample)
    info.update(after=outcome["after"], sample_blocked=outcome["blocked"])
    check = try_text(binary, mode, actions, options, sample_url)
    info.update(credential_blocked=check["blocked"])
    if check["blocked"]:
        info["credential_action"] = "block"
    else:
        # Other terms in this URL can be masked independently of the password.
        action = next((hit["action"] for hit in check["hits"]
                       if hit["kind"] == "PASSWORD"), "off")
        info["credential_action"] = action
        info["tool_restored"] = action == "mask" and check["roundtrip"] and check["restored"] > 0
    return info
