"""Validated, encrypted Xingchi-only Magpie options and revision-checked admin edits."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from admin import db as database
from admin.access import secret_box
from admin.models import PlatformPlugin, SystemSetting
from admin.platform import outbound_privacy as policy
from admin.platform.privacy_contract import PrivacyModuleUnavailable
from . import magpie

_AAD = b"miraihub-xingchi-magpie-options-v1"
_POLICY_FIELDS = {"mode", "actions", "options"}
_FLAGS = {"words_any_case", "words_whole", "shape"}
_KIND = re.compile(r"[A-Z][A-Z0-9_]{0,23}")


class Conflict(Exception):
    """Another administrator has changed the policy since this page loaded."""


def defaults():
    return {"shape": False, "words": [], "allow": [], "words_any_case": False,
            "words_whole": False, "rules": []}


def _clean(value):
    return (isinstance(value, str) and value and value == value.strip()
            and all(unicodedata.category(c) not in ("Cc", "Cs") for c in value))


def validate(value):
    if not isinstance(value, dict) or value.keys() != defaults().keys():
        raise ValueError
    if any(type(value[key]) is not bool for key in _FLAGS):
        raise ValueError
    for field in ("words", "allow"):
        words = value[field]
        if (not isinstance(words, list) or len(words) > 128
                or any(not _clean(word) or len(word) > 128 for word in words)
                or len(set(words)) != len(words)):
            raise ValueError
    rules = value["rules"]
    if not isinstance(rules, list) or len(rules) > 32:
        raise ValueError
    for rule in rules:
        if (not isinstance(rule, dict) or rule.keys() not in ({"kind", "prefix"}, {"kind", "regex"})
                or not isinstance(rule["kind"], str) or not _KIND.fullmatch(rule["kind"])):
            raise ValueError
        pattern = rule.get("regex", rule.get("prefix"))
        if not _clean(pattern):
            raise ValueError
        length = len(pattern.encode())
        if not (3 <= length <= 64 if "prefix" in rule else 1 <= length <= 300):
            raise ValueError
    if len(magpie._encode(value)) > 224 * 1024:
        raise ValueError
    return value


def read_options(values):
    if policy.MAGPIE_OPTIONS not in values:
        return defaults()
    try:
        plain, aad = secret_box.decrypt_ex(values[policy.MAGPIE_OPTIONS], aad=_AAD)
        if aad != _AAD:
            raise ValueError
        return validate(json.loads(plain))
    except Exception:
        # Missing keys, corrupt settings or a cleartext replacement must not silently
        # drop an operator's masking rules on a live request.
        raise PrivacyModuleUnavailable() from None


def _seal_options(options):
    # Verify round-trip and purpose before issuing any write, even on a failed save.
    try:
        encrypted = secret_box.encrypt(magpie._encode(options).decode("utf-8"), aad=_AAD)
        if (not encrypted.startswith(secret_box.MAGIC)
                or read_options({policy.MAGPIE_OPTIONS: encrypted}) != options):
            raise PrivacyModuleUnavailable()
        return encrypted
    except Exception:
        raise PrivacyModuleUnavailable() from None


def _revision(state):
    # Include only the encrypted form of custom settings, including its random IV.
    raw = json.dumps([state.enabled, state.values], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _check(state):
    if "xingchi" not in policy._targets() or not policy._binary_available(state.magpie_binary):
        raise PrivacyModuleUnavailable()


def _receipt(state):
    _check(state)
    item = state.item("xingchi", "")
    return {**{k: item[k] for k in ("mode", "enabled", "actions", "kinds")},
            "master": state.enabled, "options": read_options(state.values),
            "revision": _revision(state)}


def settings():
    return _receipt(policy.snapshot(("xingchi",)))


def _config(data):
    if not isinstance(data["mode"], str) or data["mode"] not in policy.MODES:
        raise ValueError
    return data["mode"], magpie.validate_actions(data["actions"]), validate(data["options"])


def trial(data):
    if not isinstance(data, dict) or data.keys() != _POLICY_FIELDS | {"text"}:
        raise ValueError
    sample = data["text"]
    if not isinstance(sample, str) or not sample.strip() or len(sample) > 8192:
        raise ValueError
    sample.encode("utf8")
    state = policy.snapshot(("xingchi",))
    _check(state)
    return magpie.try_text(state.magpie_binary, *_config(data), sample)


def save(data):
    if (not isinstance(data, dict) or data.keys() != _POLICY_FIELDS | {"enabled", "revision"}
            or type(data["enabled"]) is not bool or not isinstance(data["revision"], str)
            or not re.fullmatch("[0-9a-f]{64}", data["revision"])):
        raise ValueError
    mode, actions, options = _config(data)
    current = policy.snapshot(("xingchi",))
    _check(current)
    if data["revision"] != _revision(current):
        raise Conflict
    # Native RE2 validation is done before taking a database lock.
    magpie.check_config(current.magpie_binary, mode, actions, options)
    values = {policy._key("xingchi"): mode if data["enabled"] else "debug",
              policy.MAGPIE_ACTIONS: json.dumps(actions, sort_keys=True),
              policy.MAGPIE_OPTIONS: _seal_options(options)}
    if not data["enabled"]:
        values[policy._last_key("xingchi")] = mode

    def commit():
        with database.SessionLocal() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            else:
                # The plugin master switch participates in the revision too.
                db.execute(select(PlatformPlugin.id).where(
                    PlatformPlugin.id == policy.PLUGIN_ID).with_for_update()).all()
                keys = {*values, policy._last_key("xingchi")}
                db.execute(select(SystemSetting.key).where(
                    SystemSetting.key.in_(keys)).with_for_update()).all()
            state = policy._snapshot(db, ("xingchi",))
            if _revision(state) != data["revision"]:
                raise Conflict
            for key, value in values.items():
                db.merge(SystemSetting(key=key, value=value))
            db.flush()
            receipt = _receipt(policy._snapshot(db, ("xingchi",)))
            if any(receipt[k] != data[k] for k in _POLICY_FIELDS | {"enabled"}):
                raise PrivacyModuleUnavailable()
            db.commit()
            return receipt

    try:
        return database.retry_on_locked(commit)
    except IntegrityError:
        raise Conflict from None
