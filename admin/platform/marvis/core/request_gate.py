"""Per-device request gate (ported from try2223/magpie-marvis-2api v0.5.13).

Same device: max 2 concurrent in-flight and max 5 starts per 10s window;
excess requests wait up to 10s then are rejected as 429 request_busy.
Env overrides: MARVIS_REQ_MAX_CONCURRENT / MARVIS_REQ_WINDOW_MS /
MARVIS_REQ_MAX_STARTS / MARVIS_REQ_WAIT_MS.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque


def _env_int(name, fallback):
    raw = os.environ.get(name)
    try:
        value = int(str(raw).strip())
    except Exception:
        return fallback
    return value if value > 0 else fallback


def limits():
    return {
        "max_concurrent": _env_int("MARVIS_REQ_MAX_CONCURRENT", 2),
        "window_ms": _env_int("MARVIS_REQ_WINDOW_MS", 10000),
        "max_starts": _env_int("MARVIS_REQ_MAX_STARTS", 5),
        "wait_ms": _env_int("MARVIS_REQ_WAIT_MS", 10000),
    }


class DeviceRequestGate:
    def __init__(self):
        self._cond = threading.Condition()
        self._buckets = {}

    def _bucket(self, key):
        b = self._buckets.get(key)
        if b is None:
            b = {"inflight": 0, "starts": deque()}
            self._buckets[key] = b
        return b

    @staticmethod
    def _trim(b, now, window_s):
        floor = now - window_s
        while b["starts"] and b["starts"][0] <= floor:
            b["starts"].popleft()

    def acquire(self, key):
        key = str(key or "")
        lim = limits()
        window_s = lim["window_ms"] / 1000.0
        wait_s = lim["wait_ms"] / 1000.0
        deadline = time.monotonic() + wait_s
        with self._cond:
            b = self._bucket(key)
            while True:
                now = time.monotonic()
                self._trim(b, now, window_s)
                if (b["inflight"] < lim["max_concurrent"]
                        and len(b["starts"]) < lim["max_starts"]):
                    b["inflight"] += 1
                    b["starts"].append(now)
                    return True
                remaining = deadline - now
                if remaining <= 0:
                    return False
                wait_for = remaining
                if len(b["starts"]) >= lim["max_starts"] and b["starts"]:
                    next_slot = b["starts"][0] + window_s - now
                    if next_slot > 0:
                        wait_for = min(wait_for, next_slot)
                self._cond.wait(timeout=max(0.005, wait_for))

    def release(self, key):
        key = str(key or "")
        with self._cond:
            b = self._buckets.get(key)
            if b is not None:
                b["inflight"] = max(0, b["inflight"] - 1)
            self._cond.notify_all()


gate = DeviceRequestGate()
