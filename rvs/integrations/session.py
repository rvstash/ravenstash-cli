"""The local session state reported when an agent session starts.

It uses only profile metadata and store probes: no network call, no secret
read, and no unlock prompt. A session that still needs the one-time storage
upgrade reports ``unknown``; the next ``rvs`` command runs the upgrade.
"""

import os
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
        if not cfg_mod.CONFIG_FILE.exists():
            # A fresh installation: checking further would create `~/.rvs`.
            state = credentials.TOKEN_ENV if "RVS_TOKEN" in os.environ else credentials.SIGNED_OUT
            return SessionProbe(state)
        cfg = cfg_mod.load()
        profile = cfg_mod.current_profile_name(cfg)
        state = credentials.session_state(profile)
        store = (
            credentials.profile_store(profile)
            if state not in {credentials.TOKEN_ENV, credentials.SIGNED_OUT}
            else None
        )
    except Exception:
        # Any failure here is reported by the next command that needs the session.
        return SessionProbe(UNKNOWN)
    return SessionProbe(state, profile, store)
