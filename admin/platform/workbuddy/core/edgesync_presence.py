"""EdgeSync 在线设备保活（纯协议复刻官方桌面客户端 device.online 心跳）。

官方桌面端登录后通过 channel-sdk 维持设备在线状态（服务端在线窗口约 60s）：
  1. POST https://www.workbuddy.cn/edge-cloud/credentials 获取 connectToken / publishToken /
     cfWsUrl / apisixPublishUrl / encryptionKeys / signingKeys / keyVersion；
  2. 周期向频道 user:{uid}:devices 发布 AES-256-GCM + HMAC-SHA256 加密的 device.online 信封；
  3. 发布支持两条官方等价通道：Centrifuge WebSocket 或 APISIX HTTP 接口 (apisixPublishUrl)。

仅依赖 Python + cryptography + httpx（+ websocket-client），可在无桌面端、无原生 SDK 的 Linux 云服务器运行。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import socket
import ssl
import threading
import time
import uuid
from urllib.parse import quote, urlparse

import httpx

_logger = logging.getLogger("admin.wb_edgesync")

_SDK_VERSION = "2.5.2"
_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _ulid() -> str:
    ts = int(time.time() * 1000)
    out = ""
    rem = ts
    for _ in range(10):
        out = _ULID_ALPHABET[rem & 31] + out
        rem //= 32
    rnd = int.from_bytes(os.urandom(10), "big")
    rstr = ""
    for i in range(15, -1, -1):
        rstr += _ULID_ALPHABET[(rnd >> (i * 5)) & 31]
    return out + rstr


def _lookup_key(table: dict, scope: str) -> bytes | None:
    if scope in table:
        return table[scope]
    hi = scope.find("#")
    if hi > 0:
        ci = scope.find(":")
        if 0 < ci < hi:
            us = scope[: ci + 1] + scope[hi:]
            if us in table:
                return table[us]
    li = scope.rfind(":")
    if li > 0:
        w = scope[: li + 1] + "*"
        return table.get(w)
    return None


def build_envelope(payload: dict, enc_key: bytes, sig_key: bytes, key_version: int,
                   device_id: str, event_type: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    ts = int(time.time() * 1000)
    msg_id = _ulid()
    event_id = str(uuid.uuid4())
    plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    iv = os.urandom(12)
    aad = f"{msg_id}|0|1|{key_version}".encode("utf-8")
    ct_tag = AESGCM(enc_key).encrypt(iv, plaintext, aad)
    ciphertext, tag = ct_tag[:-16], ct_tag[-16:]

    no_sig = {
        "v": 1,
        "msgId": msg_id,
        "partIndex": 0,
        "partTotal": 1,
        "eventId": event_id,
        "ts": ts,
        "iv": _b64(iv),
        "ciphertext": _b64(ciphertext),
        "tag": _b64(tag),
        "keyVersion": key_version,
        "senderDeviceId": device_id,
        "eventType": event_type,
    }
    sig_input = json.dumps(no_sig, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(sig_key, sig_input, hashlib.sha256).digest()
    env = dict(no_sig)
    env["sig"] = _b64(sig)
    trace_id = os.urandom(16).hex()
    span_id = os.urandom(8).hex()
    env["traceId"] = trace_id
    env["spanId"] = span_id
    env["traceFlags"] = "01"
    env["_traceparent"] = f"00-{trace_id}-{span_id}-01"
    return env


class EdgeSyncPresenceClient:
    """单账号 EdgeSync 设备在线保活客户端（HTTP APISIX 发布为主 + WS 长连接辅助）。"""

    def __init__(self, *, access_token: str, uid: str, device_id: str,
                 device_name: str = "", domain: str = "www.workbuddy.cn",
                 client_type: str = "desktop", log_fn=None):
        self.access_token = access_token
        self.uid = uid
        self.device_id = device_id
        self.device_name = device_name or "DESKTOP-WORKBUDDY"
        self.domain = domain or "www.workbuddy.cn"
        self.client_type = client_type
        self._log = log_fn or (lambda msg, **kw: _logger.info("[EdgeSync] %s %s", msg, kw or ""))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws = None
        self._ws_connected = False
        self._cmd_id = 0
        self._pending: dict[int, dict] = {}
        self._wlock = threading.Lock()
        self._creds: dict = {}
        self._creds_ts = 0.0
        self._enc_keys: dict[str, bytes] = {}
        self._sig_keys: dict[str, bytes] = {}
        self._key_version = 1
        self._heartbeat_ms = 30000
        self.beats_http_ok = 0
        self.beats_ws_ok = 0
        self.beats_fail = 0
        self.last_beat_ts = 0.0

    def _http_headers(self) -> dict:
        return {
            "Authorization": "Bearer " + self.access_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Domain": self.domain,
            "X-Product": "SaaS",
            "User-Agent": "WorkBuddy/5.13.2 WorkBuddy/5.13.2 CLI/2.185.0",
        }

    def fetch_credentials(self, force: bool = False) -> dict:
        if not force and self._creds and time.time() - self._creds_ts < 600:
            return self._creds
        body = {
            "userId": self.uid,
            "deviceId": self.device_id,
            "clientType": self.client_type,
            "deviceName": self.device_name,
            "useDefaultScopes": True,
            "chSdkVersion": _SDK_VERSION,
            "appVersion": "5.13.2",
        }
        url = f"https://{self.domain}/edge-cloud/credentials"
        with httpx.Client(timeout=15, trust_env=False) as c:
            r = c.post(url, json=body, headers=self._http_headers())
        if r.status_code != 200:
            raise RuntimeError(f"credentials HTTP {r.status_code}: {r.text[:200]}")
        obj = r.json()
        data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
        if not isinstance(data, dict) or not data.get("connectToken"):
            raise RuntimeError(f"credentials missing connectToken: {r.text[:200]}")
        self._creds = data
        self._creds_ts = time.time()
        self._enc_keys = {k: base64.b64decode(v) for k, v in (data.get("encryptionKeys") or {}).items()}
        self._sig_keys = {k: base64.b64decode(v) for k, v in (data.get("signingKeys") or {}).items()}
        self._key_version = int(data.get("keyVersion") or 1)
        self._heartbeat_ms = int(data.get("heartbeatIntervalMs") or 30000)
        self._log("credentials_ok",
                  cf_ws=data.get("cfWsUrl"), apisix=data.get("apisixPublishUrl"),
                  keys=list(self._enc_keys.keys()), hb_ms=self._heartbeat_ms)
        return self._creds

    def check_online(self) -> dict:
        url = f"https://{self.domain}/console/as/conversation-sync/devices/online"
        try:
            with httpx.Client(timeout=12, trust_env=False) as c:
                r = c.get(url, headers=self._http_headers())
            j = r.json() if r.status_code == 200 else {}
            data = j.get("data") if isinstance(j.get("data"), dict) else j
            devs = (data or {}).get("devices") or []
            found = [d for d in devs if isinstance(d, dict) and d.get("deviceId") == self.device_id]
            out = {
                "http": r.status_code,
                "count": len(devs),
                "cacheSource": (data or {}).get("cacheSource"),
                "self_in_online": bool(found),
                "self_info": found[0] if found else None,
                "sample_dids": [d.get("deviceId", "")[:8] for d in devs[:5] if isinstance(d, dict)],
            }
            if r.status_code != 200:
                out["body"] = r.text[:160]
            return out
        except Exception as e:
            return {"err": repr(e)[:150]}

    def publish_http(self, payload_type: str = "device.online") -> None:
        channel = f"user:{self.uid}:devices"
        enc = _lookup_key(self._enc_keys, channel)
        sig = _lookup_key(self._sig_keys, channel)
        if not enc or not sig:
            raise RuntimeError("missing keys for " + channel)
        ts = int(time.time() * 1000)
        payload = {"type": payload_type, "deviceId": self.device_id, "clientType": self.client_type, "ts": ts}
        env = build_envelope(payload, enc, sig, self._key_version, self.device_id, payload_type)
        tp = env.pop("_traceparent")
        url = self._creds.get("apisixPublishUrl") or f"https://{self.domain}/cf-publish/api/publish"
        headers = {
            "Content-Type": "application/json",
            "X-Channel": channel,
            "X-Channel-Scope": "user",
            "X-User-Id": self.uid,
            "Authorization": "Bearer " + (self._creds.get("publishToken") or ""),
            "traceparent": tp,
            "X-B3-TraceId": env["traceId"],
            "X-B3-SpanId": env["spanId"],
            "X-B3-Sampled": "1",
            "x-trace-id": env["traceId"],
        }
        with httpx.Client(timeout=10, trust_env=False) as c:
            r = c.post(url, json={"channel": channel, "data": env}, headers=headers)
        if r.status_code >= 300:
            raise RuntimeError(f"apisix publish HTTP {r.status_code}: {r.text[:180]}")
        j = {}
        try:
            j = r.json()
        except Exception:
            pass
        if isinstance(j, dict) and isinstance(j.get("error"), dict):
            raise RuntimeError(f"cf error {j['error']}")
        self.beats_http_ok += 1

    def _ws_url(self) -> str:
        raw = self._creds.get("cfWsUrl") or f"wss://{self.domain}/cf-connect/websocket"
        sep = "&" if urlparse(raw).query else "?"
        return f"{raw}{sep}untrusted_uid={quote(self.uid)}"

    def _call_ws(self, ws, payload: dict, timeout: float = 8.0) -> dict:
        cid = self._next_id()
        msg = dict(payload)
        msg["id"] = cid
        with self._wlock:
            ws.send(json.dumps(msg, separators=(",", ":")))
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._stop.is_set():
                raise RuntimeError("stopped")
            with self._wlock:
                if cid in self._pending:
                    rep = self._pending.pop(cid)
                    break
            time.sleep(0.05)
        else:
            raise TimeoutError("cf call timeout")
        if "error" in rep:
            raise RuntimeError(f"cf error: {rep['error']}")
        return rep.get("result") or {}

    def _next_id(self) -> int:
        with self._wlock:
            self._cmd_id += 1
            return self._cmd_id

    def _reader_loop(self, ws):
        try:
            while not self._stop.is_set():
                raw = ws.recv()
                if not raw:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                for line in str(raw).strip().split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rid = obj.get("id")
                    if rid:
                        with self._wlock:
                            self._pending[rid] = obj
                    else:
                        try:
                            with self._wlock:
                                ws.send("{}")
                        except Exception:
                            return
        except Exception as e:
            self._log("ws_reader_exit", err=repr(e)[:120])
        finally:
            self._ws_connected = False

    def _ws_session(self):
        import websocket
        ws = websocket.create_connection(
            self._ws_url(), timeout=15,
            header=["Origin: https://www.workbuddy.cn", "User-Agent: WorkBuddy/5.13.2"],
        )
        self._ws = ws
        self._call_ws(ws, {"connect": {"token": self._creds["connectToken"], "name": "js"}}, timeout=10)
        t = threading.Thread(target=self._reader_loop, args=(ws,), daemon=True)
        t.start()
        self._ws_connected = True
        self._log("ws_connected")

    def publish_any(self, payload_type: str = "device.online") -> str:
        if self._ws_connected and self._ws is not None:
            try:
                channel = f"user:{self.uid}:devices"
                enc = _lookup_key(self._enc_keys, channel)
                sig = _lookup_key(self._sig_keys, channel)
                ts = int(time.time() * 1000)
                payload = {"type": payload_type, "deviceId": self.device_id, "clientType": self.client_type, "ts": ts}
                env = build_envelope(payload, enc, sig, self._key_version, self.device_id, payload_type)
                env.pop("_traceparent", None)
                self._call_ws(self._ws, {"publish": {"channel": channel, "data": env}}, timeout=10)
                self.beats_ws_ok += 1
                return "ws"
            except Exception as e:
                self._log("ws_publish_fail", err=repr(e)[:120])
                self._ws_connected = False
        self.publish_http(payload_type)
        return "http"

    def run(self):
        attempt = 0
        last_beat = 0.0
        while not self._stop.is_set():
            attempt += 1
            try:
                self.fetch_credentials(force=(attempt % 10 == 0))
                # Always try WS in background thread so HTTP beats aren't blocked by WS issues
                try:
                    self._ws_session()
                except Exception as e:
                    self._log("ws_connect_err", err=repr(e)[:120])
                # Immediate first beat right after handshake
                how = self.publish_any("device.online")
                self.last_beat_ts = time.time()
                self._log("beat_ok", via=how, beats_http=self.beats_http_ok, beats_ws=self.beats_ws_ok)
                interval = max(10.0, min(300.0, self._heartbeat_ms / 1000.0))
                while not self._stop.is_set():
                    if time.time() - last_beat >= interval or time.time() - self.last_beat_ts >= interval:
                        # Refresh credentials if expiring
                        exp = int(self._creds.get("expiresIn") or 3600)
                        if time.time() - self._creds_ts > max(120, exp - 300):
                            self.fetch_credentials(force=True)
                        how = self.publish_any("device.online")
                        self.last_beat_ts = time.time()
                        self._log("beat_ok", via=how, beats_http=self.beats_http_ok, beats_ws=self.beats_ws_ok)
                        last_beat = time.time()
                    time.sleep(1.0)
            except Exception as e:
                self._log("loop_err", attempt=attempt, err=repr(e)[:200])
                self._stop.wait(min(30.0, 2.0 * attempt))

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, daemon=True, name=f"wb-edgesync-{self.device_id[:8]}")
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 共享心跳池接入（无后台线程、无 WS 占用，按官方 heartbeatIntervalMs 周期调度）
# ---------------------------------------------------------------------------

_POOL_CLIENTS: dict[int, dict] = {}
_POOL_LOCK = threading.Lock()


def pool_beat(acc_id: int, access_token: str, uid: str, device_id: str,
              *, device_name: str = "", now: float | None = None,
              force: bool = False) -> dict:
    """供 session_presence.pool_tick 每拍调用：到点就发一次 device.online。

    凭证缓存约 10 分钟（按 expiresIn 提前刷新），AT 变更时自动更新。
    所有异常都在内部捕获并写入返回值，绝不抛出影响主流程。
    """
    moment = time.time() if now is None else float(now)
    key = int(acc_id)
    try:
        with _POOL_LOCK:
            st = _POOL_CLIENTS.get(key)
            if st is None:
                st = {"client": None, "next_at": 0.0, "fails": 0}
                _POOL_CLIENTS[key] = st
            if not force and float(st.get("next_at") or 0.0) > moment:
                return {"skipped": True, "next_at": st["next_at"]}
            cli = st.get("client")
            if cli is None:
                cli = EdgeSyncPresenceClient(
                    access_token=access_token, uid=uid, device_id=device_id,
                    device_name=device_name or "DESKTOP-WORKBUDDY",
                    log_fn=lambda m, **kw: _logger.debug("wb_edgesync pool %s %s", m, kw),
                )
                st["client"] = cli
            cli.access_token = access_token
            cli.uid = uid
            cli.device_id = device_id

        exp = int((cli._creds or {}).get("expiresIn") or 3600)
        cred_age = time.time() - float(cli._creds_ts or 0)
        need_cred = not cli._creds or cred_age > max(120.0, exp - 300.0)
        cli.fetch_credentials(force=need_cred)
        cli.publish_http("device.online")
        interval = max(10.0, min(300.0, float(cli._heartbeat_ms or 30000) / 1000.0))
        with _POOL_LOCK:
            st["next_at"] = moment + interval
            st["fails"] = 0
        return {"ok": True, "interval": interval, "next_at": st["next_at"]}
    except Exception as exc:  # noqa: BLE001
        with _POOL_LOCK:
            st = _POOL_CLIENTS.setdefault(key, {})
            fails = int(st.get("fails") or 0) + 1
            st["fails"] = fails
            delay = min(120.0, 5.0 * (2 ** min(fails - 1, 5)))
            st["next_at"] = moment + delay
        return {"ok": False, "error": type(exc).__name__, "next_at": st["next_at"]}


def pool_prune(valid_acc_ids: set[int]) -> None:
    """清理已下线/非 active 账号的心跳缓存。"""
    with _POOL_LOCK:
        for k in list(_POOL_CLIENTS.keys()):
            if k not in valid_acc_ids:
                _POOL_CLIENTS.pop(k, None)
