"""Detect stalled Responses streams and gate a single smaller client retry.

No background replay or persistent history. Markers are scoped to one worker,
expire after 15 seconds and contain only a keyed digest, reason and call count.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

from . import compaction

STALLED = "upstream_reasoning_stalled"
_TTL = 15
_MAX_MARKERS = 1024
_DIGEST_KEY = os.urandom(32)


class Blocked(Exception):
    """This repeat cannot be sent safely. The caller should return HTTP 409."""

    def __init__(self, code=STALLED):
        self.code = code
        reason = "上次请求已达到网关时限" if code == "request_timeout" else "上次请求连续返回推理记录，未产生有效进展"
        super().__init__(reason + "。已阻止本轮自动重发，请发新消息继续或等 15 秒后再试。")


def _reasoning_only(event):
    """Unknown events disable recovery even if they do not reset the counter."""
    kind = event.get("type")
    if kind in ("response.output_item.added", "response.output_item.done"):
        item = event.get("item")
        return isinstance(item, dict) and item.get("type") == "reasoning"
    if kind in ("response.created", "response.in_progress", "response.queued"):
        response = event.get("response")
        return isinstance(response, dict) and not response.get("output")
    return kind in ("ping", "response.metadata", "codex.rate_limits", "codex.response.metadata",
                    "response.reasoning_text.delta", "response.reasoning_text.done",
                    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
                    "response.reasoning_summary_part.added", "response.reasoning_summary_part.done")


class ReasoningRun:
    def __init__(self):
        self.count = 0
        self.reasoning_only = True

    def feed(self, event):
        """Count complete items, never text deltas. A new run cannot undo output."""
        self.reasoning_only = self.reasoning_only and _reasoning_only(event)
        kind = event.get("type")
        item = event.get("item")
        if kind == "response.output_item.done" and isinstance(item, dict):
            if item.get("type") == "reasoning":
                self.count += 1
            elif item.get("type") in ("message", "function_call", "custom_tool_call",
                                       "local_shell_call", "shell_call", "tool_search_call"):
                self.count = 0
        elif (kind in ("response.output_text.delta", "response.refusal.delta")
              and isinstance(event.get("delta"), str) and event["delta"].strip()):
            self.count = 0
        return self.count > 256


def identity(body, headers, owner):
    """Require a real session and turn. Never infer them from a prompt prefix."""
    if not owner or body.get("stream") is not True:
        return None
    headers = headers or {}
    client = body.get("client_metadata")
    client = client if isinstance(client, dict) else {}
    raw = headers.get("x-codex-turn-metadata") or client.get("x-codex-turn-metadata")
    try:
        meta = json.loads(raw) if raw else {}
        if not isinstance(meta, dict):
            return None
        session = (headers.get("session-id") or headers.get("x-session-id")
                   or headers.get("session_id") or meta.get("session_id") or client.get("session_id"))
        thread = headers.get("thread-id") or meta.get("thread_id") or client.get("thread_id") or session
        turn = meta.get("turn_id") or client.get("turn_id")
        if not all(isinstance(value, str) and value.strip() for value in (session, thread, turn)):
            return None
        # A client can append the reasoning it already saw and refresh metadata.
        # Retain all instructions, generation options, tool definitions and results.
        payload = {k: v for k, v in body.items() if k != "client_metadata"}
        if isinstance(payload.get("input"), list):
            payload["input"] = [item for item in payload["input"]
                                if not (isinstance(item, dict) and item.get("type") == "reasoning")]
        data = json.dumps([owner, session, thread, turn, payload], sort_keys=True, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        return None
    return hashlib.blake2b(data, key=_DIGEST_KEY, digest_size=32).digest()


def _client_tool(tool, nested=False):
    if not isinstance(tool, dict) or tool.get("execution", "client") != "client":
        return False
    kind = tool.get("type")
    if kind in ("function", "custom"):
        name = tool.get("name")
        return isinstance(name, str) and bool(name.strip())
    if kind == "tool_search":
        return tool.get("execution") == "client"
    if kind == "namespace" and not nested:
        members = tool.get("tools")
        return isinstance(members, list) and bool(members) and all(_client_tool(t, True) for t in members)
    return False


def _catalogue(tools):
    return isinstance(tools, list) and all(_client_tool(tool) for tool in tools)


def local_tool_turn(body):
    """No hosted operations, external state, unresolved tools or implicit prompts."""
    if any(body.get(k) is not None and body[k] is not False for k in ("background", "store")):
        return False
    if any(body.get(k) is not None for k in ("web_search_options", "prompt", "additional_tools",
                                              "previous_response_id", "conversation", "conversation_id")):
        return False
    if not _catalogue(body.get("tools", [])):
        return False
    choice = body.get("tool_choice")
    if choice not in (None, "auto", "none", "required") and not _client_tool(choice):
        return False
    items = body.get("input")
    if not isinstance(items, list) or not items:
        return False
    for item in items:
        if (not isinstance(item, dict) or item.get("tool_calls") or item.get("function_call")
                or item.get("execution", "client") != "client"):
            return False
        kind = item.get("type", "message")
        if kind == "additional_tools":
            if not _catalogue(item.get("tools")):
                return False
        elif kind == "message":
            if item.get("role") not in ("user", "developer", "system", "assistant"):
                return False
        elif kind not in ("agent_message", "reasoning", "function_call", "function_call_output",
                          "custom_tool_call", "custom_tool_call_output"):
            return False
    return not compaction.validate(items)


def eligible_calls(body, sent, floor):
    """Base reduction on the actual prior send, not the original history size."""
    if local_tool_turn(body) and local_tool_turn(sent):
        calls = compaction.count_tool_calls(sent["input"])
        if calls > floor:
            return calls
    return 0


def preserves_instructions(source, packed):
    """A smaller call count cannot excuse losing a task, correction or tool definition."""
    if (not isinstance(source.get("input"), list) or not isinstance(packed.get("input"), list)
            or {k: v for k, v in source.items() if k != "input"}
            != {k: v for k, v in packed.items() if k != "input"}):
        return False
    # Accept inserted archive messages. Match every original instruction once,
    # in order, including repeated user messages with the same content.
    remaining = iter(packed["input"])
    for item in source["input"]:
        if not isinstance(item, dict):
            return False
        if item.get("role") in ("user", "developer", "system") or item.get("type") == "additional_tools":
            if not any(candidate == item for candidate in remaining):
                return False
    return True


class FailedTurns:
    """Serialize concurrent repeats without retaining prompt or response text."""

    def __init__(self):
        self._failures = {}
        self._active = set()
        self._lock = threading.Lock()

    def _put(self, digest, cause, calls, now):
        self._failures.pop(digest, None)
        self._failures[digest] = (now + _TTL, cause, calls)
        if len(self._failures) > _MAX_MARKERS:
            self._failures.pop(next(iter(self._failures)))

    def remember(self, digest, cause, *, calls=0):
        if not digest or cause not in (STALLED, "request_timeout"):
            return
        with self._lock:
            if digest in self._active:
                return
            now = time.perf_counter()
            prior = self._failures.get(digest)
            if prior and prior[0] > now:
                # Multiple overlapping failures cannot authorize a second retry.
                calls = 0
            self._put(digest, cause, calls if cause == STALLED else 0, now)

    def claim(self, digest, *, enabled, deadline, started=None):
        """Return None for a new request, a plan for one repeat, or raise Blocked."""
        with self._lock:
            if digest in self._active:
                raise Blocked
            now = time.perf_counter()
            entry = self._failures.get(digest)
            if not entry:
                return None
            expires, cause, calls = entry
            if now >= expires:
                # A repeat that waited behind an admission gate cannot turn into
                # an unguarded full replay merely by sitting in the queue.
                if started is not None and started < expires:
                    raise Blocked(cause)
                self._failures.pop(digest)
                return None
            if not enabled or calls <= 0 or now >= deadline:
                raise Blocked(cause)
            self._active.add(digest)
            del self._failures[digest]
            return calls, min(expires, deadline)

    def finish(self, digest):
        """Keep the reservation through long streams, then suppress further repeats."""
        with self._lock:
            if digest in self._active:
                self._active.remove(digest)
                self._put(digest, STALLED, 0, time.perf_counter())


turns = FailedTurns()
