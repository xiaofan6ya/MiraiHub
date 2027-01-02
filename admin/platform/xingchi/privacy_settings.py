"""Read and persist the administrator's Xingchi privacy setting."""
from typing import Literal, cast, get_args

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from admin import db as database
from admin.models import SystemSetting
from admin.platform.privacy_contract import PrivacyModuleUnavailable
from admin.platform.xingchi.privacy_contract import PrivacyMode as ProtectedPrivacyMode


PrivacyMode = Literal[ProtectedPrivacyMode, "debug"]
_SETTING_KEY = "xingchi_privacy_mode"
_MODES = frozenset(get_args(PrivacyMode))


def get_mode() -> PrivacyMode:
    from admin.platform.outbound_privacy import snapshot

    return cast(PrivacyMode, snapshot(("xingchi",)).configured("xingchi"))


def request_mode() -> PrivacyMode:
    """An unreadable snapshot may hide saved block rules. Do not forward it."""
    try:
        from admin.platform.outbound_privacy import snapshot

        # A worker's load list reflects its startup. Changes may originate on a different worker.
        state = snapshot(("xingchi",))
        # A legacy startup cannot provide custom panel rules. Validate the
        # same request snapshot before allowing that fallback.
        state.magpie_options()
        return cast(PrivacyMode, state.effective("xingchi"))
    except Exception:
        raise PrivacyModuleUnavailable() from None


def set_mode(mode: PrivacyMode) -> PrivacyMode:
    if mode not in _MODES:
        raise ValueError("invalid privacy mode")

    def save():
        with database.SessionLocal() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            row = db.get(SystemSetting, _SETTING_KEY, with_for_update=True)
            if row is None:
                db.add(SystemSetting(key=_SETTING_KEY, value=mode))
            else:
                if mode == "debug" and row.value in _MODES - {"debug"}:
                    db.merge(SystemSetting(key="outbound_privacy_last.xingchi", value=row.value))
                row.value = mode
            db.commit()
        return mode

    try:
        return database.retry_on_locked(save)
    except IntegrityError:
        # Concurrent first inserts must retry the entire edit, including the last mode.
        return database.retry_on_locked(save)
