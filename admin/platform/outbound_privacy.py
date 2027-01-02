"""Route-scoped outbound privacy. The plugin owns all text inspection.

Read one consistent snapshot per request. No inference body, replacement value
or caller-supplied privacy header is stored in the configuration.
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import String, cast, literal, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified

from admin import db as database
from admin.models import PlatformPlugin, SystemSetting
from admin.platform import privacy_module, registry
from admin.platform.privacy_contract import PrivacyBlocked, PrivacyConflict, PrivacyModuleUnavailable

PLUGIN_ID = privacy_module.PLUGIN_ID
MASTER = "@enabled"
SCOPE_MODE = "_mh_outbound_privacy"
SCOPE_MAGPIE = "_mh_outbound_magpie"
MAGPIE_ACTIONS = "xingchi_magpie_actions"
MAGPIE_OPTIONS = "xingchi_magpie_options"
MagpieOptions = tuple[str, dict[str, str]] | tuple[str, dict[str, str], dict]
LEVEL = {"debug": 0, "off": 1, "normal": 2, "strict": 3}
MODES = frozenset(LEVEL) - {"debug"}
INFERENCE = frozenset(("/v1/messages", "/v1/messages/count_tokens", "/v1/chat/completions", "/v1/responses"))


def _key(platform: str) -> str:
    return "xingchi_privacy_mode" if platform == "xingchi" else "outbound_privacy." + platform


def _last_key(platform: str) -> str:
    return "outbound_privacy_last." + platform


def _targets():
    # A gateway may register more than one realm under one account storage name.
    # Use the actual spec id so that e.g. Trae CN and International are independent.
    return {s.id: s.label for s in registry.all_platforms()
            if s.gateway or s.id == registry.DEFAULT_PLATFORM}


def _magpie():
    # Keep the optional plugin lazy for legacy and non-Xingchi installations.
    try:
        from admin.platform.xingchi_privacy import magpie
        if not magpie.SUPPORTED_KINDS or not all(callable(member) for member in (
                magpie.validate_actions, magpie.preview, magpie.Turn, magpie.conversation)):
            raise PrivacyModuleUnavailable()
        return magpie
    except Exception:
        raise PrivacyModuleUnavailable() from None


def _binary_available(binary: str) -> bool:
    path = Path(binary)
    try:
        return path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
    except (OSError, ValueError):
        return False


@dataclass(frozen=True)
class Snapshot:
    enabled: bool
    values: dict[str, str]
    magpie_binary: str = ""

    def configured(self, platform: str) -> str:
        # A missing setting is opt-out for every platform, including Xingchi.
        # A damaged setting or orphaned policy must remain protected.
        key = _key(platform)
        if key not in self.values:
            if _last_key(platform) in self.values or (
                    platform == "xingchi" and self.values.keys() & {MAGPIE_OPTIONS, MAGPIE_ACTIONS}):
                return "strict"
            return "debug"
        value = self.values[key]
        return value if value in MODES or value == "debug" else "strict"

    def effective(self, platform: str) -> str:
        return self.configured(platform) if self.enabled else "debug"

    def _actions(self, magpie) -> dict[str, str]:
        def unique(pairs):
            actions = dict(pairs)
            if len(actions) != len(pairs):
                raise ValueError
            return actions

        try:
            return magpie.validate_actions(json.loads(
                self.values.get(MAGPIE_ACTIONS, "{}"), object_pairs_hook=unique))
        except Exception:
            # A damaged block list must never silently revert to masking.
            raise PrivacyModuleUnavailable() from None

    def magpie_options(self) -> MagpieOptions | None:
        if self.effective("xingchi") == "debug":
            return None
        if not self.magpie_binary:
            if MAGPIE_OPTIONS in self.values or (
                    MAGPIE_ACTIONS in self.values and self._actions(_magpie())):
                raise PrivacyModuleUnavailable()
            return None
        if not _binary_available(self.magpie_binary):
            raise PrivacyModuleUnavailable()
        actions = self._actions(_magpie())
        if MAGPIE_OPTIONS in self.values:
            try:
                from admin.platform.xingchi_privacy.panel import read_options
                return self.magpie_binary, actions, read_options(self.values)
            except Exception:
                raise PrivacyModuleUnavailable() from None
        return self.magpie_binary, actions

    def item(self, platform: str, label: str) -> dict:
        mode = self.configured(platform)
        last = self.values.get(_last_key(platform))
        result = {"platform": platform, "label": label, "enabled": mode != "debug",
                  "mode": mode if mode in MODES else last if last in MODES else "normal"}
        if platform == "xingchi" and self.magpie_binary:
            magpie = _magpie()
            result.update(engine="magpie", panel=True, actions=self._actions(magpie),
                          kinds=list(magpie.SUPPORTED_KINDS))
        return result


def snapshot(platforms) -> Snapshot:
    with database.SessionLocal() as db:
        return _snapshot(db, platforms)


def _snapshot(db, platforms) -> Snapshot:
    keys = {key for name in platforms for key in (_key(name), _last_key(name))}
    binary = os.environ.get("XINGCHI_MAGPIE_BIN", "") if _key("xingchi") in keys else ""
    if _key("xingchi") in keys:
        keys.update((MAGPIE_ACTIONS, MAGPIE_OPTIONS))
    query = union_all(
        select(SystemSetting.key, SystemSetting.value).where(SystemSetting.key.in_(keys)),
        select(literal(MASTER), cast(PlatformPlugin.enabled, String)).where(PlatformPlugin.id == PLUGIN_ID),
    )
    data = dict(db.execute(query).all())
    return Snapshot(data.pop(MASTER, "1") != "0", data, binary)


def xingchi_policy() -> tuple[str, MagpieOptions | None]:
    """Direct gateway requests need the same one-read policy as routed calls."""
    if not os.environ.get("XINGCHI_MAGPIE_BIN"):
        from admin.platform.xingchi import privacy_settings
        return privacy_settings.request_mode(), None
    try:
        state = snapshot(("xingchi",))
        return state.effective("xingchi"), state.magpie_options()
    except Exception:
        raise PrivacyModuleUnavailable() from None


def settings() -> dict:
    targets = _targets()
    state = snapshot(targets)
    from admin.platform import loader
    available = privacy_module.PLUGIN_MODULE not in loader.status()["failed"]
    if state.enabled and available:
        try:
            privacy_module.require_provider()
            state.magpie_options()
        except PrivacyModuleUnavailable:
            available = False
    return {"enabled": state.enabled, "available": available,
            "platforms": [state.item(pid, label) for pid, label in targets.items()]}


def check_workbuddy_masks(db, *, mode: str | None = None, reversible: bool | None = None) -> None:
    """Validate both settings together before activating either WorkBuddy mask."""
    from admin.runtime import runtime_settings as runtime

    # SQLite ignores FOR UPDATE. Reserve its writer before reading either key.
    if db.get_bind().dialect.name == "sqlite":
        conn = db.connection()
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    mask_key = runtime.PREFIX + "MASK_ENABLED"
    keys = (_key("workbuddy"), _last_key("workbuddy"), mask_key)
    values = dict(db.execute(select(SystemSetting.key, SystemSetting.value)
                             .where(SystemSetting.key.in_(keys)).with_for_update()).all())
    if mode is None:
        # Check saved choices even while paused so resuming the plugin remains safe.
        mode = Snapshot(True, values).configured("workbuddy")
    if mode not in ("normal", "strict"):
        return
    if reversible is None:
        reversible = runtime.settings.MASK_ENABLED
        if not reversible and mask_key in values:
            # Another worker may already have saved its override.
            try:
                reversible = runtime._coerce(runtime.BY_ATTR["MASK_ENABLED"], values[mask_key])
            except (TypeError, ValueError):
                raise PrivacyModuleUnavailable() from None
    if reversible:
        raise PrivacyConflict("WorkBuddy 的普通或严格保护与可逆遮罩（MASK_ENABLED）冲突。"
                              "未保存该设置，请选基础保护或关闭可逆遮罩。")


def set_platform(platform: str, *, enabled: bool, mode: str, actions: dict[str, str] | None = None) -> dict:
    targets = _targets()
    if platform not in targets:
        raise KeyError(platform)
    if mode not in MODES or type(enabled) is not bool:
        raise ValueError("invalid outbound privacy setting")
    if actions is not None:
        if platform != "xingchi" or not os.environ.get("XINGCHI_MAGPIE_BIN"):
            raise ValueError("unsupported masking actions")
        actions = _magpie().validate_actions(actions)

    values = {_key(platform): mode if enabled else "debug"}
    if not enabled:
        values[_last_key(platform)] = mode
    if actions is not None:
        # Omitted by older clients and mode toggles. An explicit {} resets all kinds.
        values[MAGPIE_ACTIONS] = json.dumps(actions, sort_keys=True)

    def save():
        with database.SessionLocal() as db:
            if platform == "workbuddy" and enabled and mode in ("normal", "strict"):
                check_workbuddy_masks(db, mode=mode)
            for key, value in values.items():
                row = db.merge(SystemSetting(key=key, value=value))
                # A concurrent save may have changed a value since merge read it.
                # Always write every explicit field, including unchanged values.
                flag_modified(row, "value")
            # Validate the complete receipt before committing. A broken saved action
            # must not let a failed mode-only change silently disable protection.
            db.flush()
            saved = _snapshot(db, (platform,)).item(platform, targets[platform])
            db.commit()
            return saved

    try:
        return database.retry_on_locked(save)
    except IntegrityError:
        # Concurrent first saves may both stage the same new settings key.
        # Retry the complete transaction against the now-existing rows once.
        return database.retry_on_locked(save)


async def for_request(scope, path, targets) -> Snapshot:
    if path not in INFERENCE or scope.get("method", "").upper() not in {"POST", "PUT", "PATCH"}:
        return Snapshot(False, {})
    from admin.observability.request_payload import suppress_current_body

    try:
        targets = tuple(targets)
        state = await asyncio.to_thread(snapshot, targets)
    except Exception:
        suppress_current_body()
        raise PrivacyModuleUnavailable() from None
    if any(state.effective(pid) != "debug" for pid in targets):
        suppress_current_body()
    return state


def _inspect(body: bytes, mode: str, path: str) -> bytes:
    try:
        provider = privacy_module.require_provider()
        result = provider.prepare_json(body, mode=mode, path=path)
        if not isinstance(result, bytes) or not result:
            raise PrivacyModuleUnavailable()
        return result
    except (PrivacyBlocked, PrivacyModuleUnavailable):
        raise
    except Exception:
        raise PrivacyModuleUnavailable() from None


async def prepare(scope, body: bytes, pid: str, mode: str, path: str) -> bytes:
    """Use the actual routing result and keep all ASGI body views consistent."""
    if mode == "debug":
        return body
    if not body:
        # The dispatcher intentionally skips pre-reading oversized known bodies.
        # A protected route cannot hand such a receive channel to the provider.
        raise PrivacyBlocked("uninspected_payload")
    if pid == "xingchi":
        # Xingchi materializes stored history, converts Chat and checks tool calls
        # in its native gateway. Apply the request snapshot at that later boundary.
        privacy_module.require_provider()
        result = body
    else:
        result = await asyncio.to_thread(_inspect, body, mode, path)
    # The dispatcher may already have rewritten the platform/model selector,
    # even when inspection left the payload byte-for-byte unchanged.
    scope["headers"] = [(k, v) for k, v in scope.get("headers", ())
                        if k.lower() not in (b"content-length", b"transfer-encoding")]
    scope["headers"].append((b"content-length", str(len(result)).encode("ascii")))
    return result


def preview(platform: str) -> dict:
    """Use two fixed synthetic examples. No input, history, account or upstream access."""
    if platform not in _targets():
        raise KeyError(platform)
    state = snapshot((platform,))
    mode = state.effective(platform)
    # A saved custom policy cannot be previewed with the built-in provider.
    native = state.magpie_options() if platform == "xingchi" else None
    if platform == "xingchi" and state.magpie_binary:
        try:
            if mode != "debug":
                privacy_module.require_provider()
            binary, actions, *options = native or (state.magpie_binary, {})
            return _magpie().preview(binary, mode, actions, *options)
        except Exception:
            raise PrivacyModuleUnavailable() from None
    sample = "demo@example.test / 192.168.10.20"
    result = {"platform": platform, "mode": mode, "before": sample, "after": sample,
              "credential_blocked": False}
    if mode == "debug":
        return result

    def process(text):
        body = {"input": text}
        if platform == "xingchi":
            return privacy_module.require_provider().prepare(body, mode=mode)["input"]
        wire = _inspect(json.dumps(body).encode(), mode, "/v1/responses")
        return json.loads(wire)["input"]

    try:
        result["after"] = process(sample)
        try:
            process("-----BEGIN PRIVATE KEY-----")
        except PrivacyBlocked as exc:
            result["credential_blocked"] = str(exc) == "credential"
        if not result["credential_blocked"] or not isinstance(result["after"], str):
            raise PrivacyModuleUnavailable()
    except Exception:
        raise PrivacyModuleUnavailable() from None
    return result


def failure(unavailable: bool):
    from starlette.responses import JSONResponse

    code = "outbound_privacy_unavailable" if unavailable else "outbound_privacy_blocked"
    return JSONResponse(status_code=503 if unavailable else 422,
                        headers={"X-Should-Retry": "false", "Cache-Control": "no-store"},
                        content={"error": {"code": code,
                                           "type": "server_error" if unavailable else "invalid_request_error",
                                           "message": "隐私模块不可用，请求未转发。" if unavailable
                                           else "出站隐私检查已拦截请求，请检查敏感数据或载荷格式。"}})
