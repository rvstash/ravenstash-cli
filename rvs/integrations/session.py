"""The local session state reported when an agent session starts.

It uses only profile metadata and store probes: no network call, no secret
read, and no unlock prompt. A session that still needs the one-time storage
upgrade reports ``unknown``; the next ``rvs`` command runs the upgrade.
"""

from dataclasses import dataclass


UNKNOWN = "unknown"


@dataclass(frozen=True)
class SessionProbe:
    state: str
    profile: str | None = None
    store: str | None = None


def probe() -> SessionProbe:
    try:
        from .. import config as cfg_mod
        from ..auth import credentials, migrations

        if migrations.upgrade_pending():
            return SessionProbe(UNKNOWN)
        cfg = cfg_mod.load()
        profile = cfg_mod.current_profile_name(cfg)
        state = credentials.session_state(profile)
        store = None if state == credentials.TOKEN_ENV else credentials.profile_store(profile)
    except Exception:
        # Any failure here is reported by the next command that needs the session.
        return SessionProbe(UNKNOWN)
    return SessionProbe(state, profile, store)
