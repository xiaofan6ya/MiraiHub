"""Direct Tabbit v1 web protocol, based on hoinata/tabbit2api.

Only text models served by the v1 endpoint are advertised. Premium v3 runs
are deliberately excluded until their room lifecycle is verified.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import secrets
import threading
import time
import urllib.parse
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field

import httpx

from admin import http_shared

BASE_URL = "https://web.tabbit.com"
CLIENT_ID = "2dd8eb4c1ed9c344d173"
TIMEOUT = httpx.Timeout(connect=15, read=180, write=30, pool=30)
SESSION_TTL = 3600
MAX_SESSIONS = 256


class UpstreamError(Exception):
    def __init__(self, code, message, status=None, *, kind="upstream"):
        super().__init__(message)
        self.code, self.message = str(code), str(message)
        self.status, self.kind = status or 502, kind


def parse_credentials(record: dict | str) -> dict:
    if isinstance(record, dict):
        data = dict(record.get("item", record))
        if isinstance(data.get("auth"), dict):
            data = {**data, **data["auth"]}
        raw = str(data.get("token") or data.get("access_token") or data.get("value") or "").strip()
    else:
        data, raw = {}, str(record).strip()
    parts = raw.split("|")
    if len(parts) > 3 or not parts[0]:
        raise ValueError("Tabbit 凭证需为 token 或 token|next_auth|device_id")
    jwt = parts[0]
    try:
        payload = jwt.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict):
            raise ValueError()
        uid = str(claims.get("id") or claims.get("sub") or "").strip()
        expires = int(claims.get("exp") or 0)
        if not uid or (expires and expires <= time.time()):
            raise ValueError()
    except (ValueError, TypeError, IndexError, KeyError) as exc:
        raise ValueError("Tabbit token 无效或已过期，请重新导入登录凭证") from exc
    next_auth = str(data.get("next_auth") or (parts[1] if len(parts) > 1 else ""))
    device = str(data.get("device_id") or (parts[2] if len(parts) > 2 else ""))
    device = device or hashlib.sha256(("tabbit|" + uid).encode()).hexdigest()[:32]
    for value in (jwt, uid, next_auth, device):
        if any(c in value for c in "\r\n;,"):
            raise ValueError("Tabbit 凭证字段含无效字符")
    return {"token": jwt, "next_auth": next_auth, "device_id": device,
            "user_id": uid, "expires_at": expires}


def _http_client():
    return httpx.Client(**http_shared.client_kwargs("tabbit", timeout=TIMEOUT),
                        follow_redirects=False)


def _headers(creds, referer="/newtab"):
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Tabbit Browser";v="149", "Chromium";v="149", "Not)A;Brand";v="24"',
        "sec-ch-ua-platform": '"Windows"', "sec-ch-ua-mobile": "?0",
        "x-chrome-id-consistency-request": (
            f"version=1,client_id={CLIENT_ID},device_id={creds['device_id']},"
            f"sync_account_id={creds['user_id']},signin_mode=all_accounts,signout_mode=show_confirmation"),
        "Referer": BASE_URL + referer, "Origin": BASE_URL,
    }


def _cookies(creds):
    out = {"token": creds["token"], "user_id": creds["user_id"],
           "managed": "tab_browser", "NEXT_LOCALE": "zh", "SAPISID": creds["user_id"]}
    if creds.get("next_auth"):
        out["next-auth.session-token"] = creds["next_auth"]
    return out


def _check(response):
    if response.status_code != 200:
        status = response.status_code
        kind = "auth" if status in (401, 403) else "rate_limit" if status == 429 else "upstream"
        # Do not echo a remote body: it may contain account cookies or token values.
        raise UpstreamError("tabbit_http", f"Tabbit 上游返回 HTTP {status}",
                            status if status >= 400 else 502, kind=kind)


def _json(response):
    _check(response)
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except ValueError as exc:
        raise UpstreamError("invalid_json", "Tabbit 上游未返回有效 JSON") from exc


def model_id(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def fetch_models(credentials: dict) -> list[dict]:
    creds = parse_credentials(credentials)
    try:
        with _http_client() as http:
            http.cookies.update(_cookies(creds))
            data = _json(http.get(BASE_URL + "/proxy/v1/model_config/models",
                                  params={"a": "0", "scene": "generate_image"},
                                  headers=_headers(creds)))
        if not isinstance(data.get("models"), list) or data.get("error"):
            raise UpstreamError("invalid_catalog", "Tabbit 模型目录无效，未更新已有凭证")
        result = []
        for item in data["models"]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("display_name") or "").strip()
            if (not name or item.get("enabled") is False or item.get("available") is False
                    or item.get("is_pro") or item.get("access_type") == "premium_only"
                    or model_id(name) == "kimi-k3"):
                continue
            mid = "best" if name in ("默认", "最佳") else model_id(name)
            if mid and mid not in {m["id"] for m in result}:
                result.append({"id": mid, "name": name, "upstream_id": name,
                               "object": "model", "owned_by": "tabbit", "platform": "tabbit",
                               "capabilities": {"tools": True, "vision": False},
                               "tool_calling": "emulated"})
        if not result:
            raise UpstreamError("empty_catalog", "Tabbit 未返回可用的 v1 文本模型")
        return result
    except httpx.HTTPError as exc:
        raise UpstreamError("network", "Tabbit 模型目录连接失败", kind="network") from exc


@dataclass
class _Room:
    lock: threading.Lock = field(default_factory=threading.Lock)
    sid: str = ""
    touched: float = field(default_factory=time.monotonic)


_ROOMS: OrderedDict = OrderedDict()
_GUARD = threading.Lock()


@contextmanager
def _room(key):
    with _GUARD:
        now = time.monotonic()
        for old_key, old in list(_ROOMS.items()):
            if not old.lock.locked() and now - old.touched > SESSION_TTL:
                _ROOMS.pop(old_key)
        room = _ROOMS.get(key)
        if room is None:
            if len(_ROOMS) >= MAX_SESSIONS:
                for old_key, old in list(_ROOMS.items()):
                    if not old.lock.locked():
                        _ROOMS.pop(old_key)
                        break
                else:
                    raise UpstreamError("session_capacity", "Tabbit 会话繁忙，请稍后重试", 429, kind="rate_limit")
            room = _Room()
            _ROOMS[key] = room
        # Claim under the map lock, so eviction cannot replace a pending room.
        if not room.lock.acquire(blocking=False):
            raise UpstreamError("session_busy", "Tabbit 同一会话已有请求，请稍后重试", 429, kind="rate_limit")
        _ROOMS.move_to_end(key)
    try:
        yield room
    finally:
        room.touched = time.monotonic()
        room.lock.release()


def _create_session(http, creds):
    data = _json(http.post(BASE_URL + "/panel/session", content=b"",
                           headers={**_headers(creds), "Accept": "application/json"}))
    sid = data.get("chat_session_id")
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", sid):
        raise UpstreamError("invalid_session", "Tabbit 未返回有效会话 ID")
    state = ["", {"children": ["newtab", {"children": ["__PAGE__", {}, None, None]}, None, None]}, None, None, True]
    response = http.get(BASE_URL + "/session/" + sid, params={"_rsc": "kfw4t"},
                        headers={**_headers(creds), "rsc": "1", "next-url": "/newtab",
                                 "next-router-state-tree": urllib.parse.quote(json.dumps(state)), "Accept": "*/*"})
    _check(response)
    return sid


def _events(lines):
    event, parts = "", []
    for line in list_sse_lines(lines):
        if not line:
            if parts:
                raw = "\n".join(parts)
                if raw == "[DONE]":
                    yield "finish", {}
                else:
                    try:
                        data = json.loads(raw)
                    except ValueError as exc:
                        raise UpstreamError("invalid_event", "Tabbit 返回无效事件") from exc
                    if not isinstance(data, dict):
                        raise UpstreamError("invalid_event", "Tabbit 返回无效事件")
                    yield event, data
            event, parts = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            parts.append(line[5:].lstrip(" "))


def list_sse_lines(lines):
    yield from lines
    yield ""  # Accept a final event even without the optional trailing blank line.


def iter_chat(credentials: dict, *, model: str, content: str, session_key: str,
              content_if_existing: str | None = None):
    creds = parse_credentials(credentials)
    key = (hashlib.sha256(creds["token"].encode()).hexdigest(), model, session_key)
    with _room(key) as room:
        finished = False
        try:
            with _http_client() as http:
                http.cookies.update(_cookies(creds))
                new_room = not room.sid
                room.sid = room.sid or _create_session(http, creds)
                turn_content = content if (new_room or content_if_existing is None) else content_if_existing
                payload = {"chat_session_id": room.sid, "message_id": None,
                           "content": turn_content, "selected_model": model, "parallel_group_id": None,
                           "task_name": "chat", "agent_mode": False,
                           "metadatas": {"html_content": "<p>" + html.escape(turn_content) + "</p>"},
                           "references": [], "entity": {"key": hashlib.md5(b"").hexdigest(),
                                                        "extras": {"type": "tab", "url": ""}}}
                headers = {**_headers(creds, "/session/" + room.sid), "Accept": "text/event-stream",
                           "Cache-Control": "no-cache", "X-Nonce": secrets.token_hex(32),
                           "Trace-Id": secrets.token_hex(16), "Unique-Uuid": secrets.token_hex(16),
                           "X-Signature": secrets.token_hex(16), "X-Timestamp": str(int(time.time() * 1000)),
                           "X-Req-Ctx": "MS42LjIwKDEwMTA2MDIwKQ=="}
                with http.stream("POST", BASE_URL + "/api/v1/chat/completion", json=payload,
                                 headers=headers) as response:
                    _check(response)
                    for event, data in _events(response.iter_lines()):
                        if event == "error" or data.get("error"):
                            try:
                                status = int(data.get("code") or 502)
                            except (TypeError, ValueError):
                                status = 502
                            status = status if 400 <= status <= 599 else 502
                            raise UpstreamError("tabbit_event", "Tabbit 返回业务错误", status,
                                                kind="auth" if status in (401, 403) else "upstream")
                        if event in ("message_chunk", "usage"):
                            yield {"event": event, "data": data}
                        if isinstance(data.get("usage"), dict):
                            yield {"event": "usage", "data": data["usage"]}
                        if event in ("message_finish", "finish"):
                            finished = True
                            yield {"event": "finish", "data": data}
                            return
                raise UpstreamError("truncated_stream", "Tabbit 事件流未正常结束")
        except BaseException as exc:
            if not finished:
                room.sid = ""  # Interrupted rooms must not contaminate the next request.
            if isinstance(exc, httpx.HTTPError):
                raise UpstreamError("network", "Tabbit 对话连接中断", kind="network") from exc
            raise
