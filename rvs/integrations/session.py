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
        from ..auth import control, credentials, migrations

        if migrations.upgrade_pending():
            return SessionProbe(UNKNOWN)
        if not cfg_mod.CONFIG_FILE.exists():
            # A fresh installation: checking further would create `~/.rvs`.
            source = control.credential_source()
            if source == control.TOKEN:
                return SessionProbe(credentials.TOKEN_ENV)
            if source == control.OIDC:
                return SessionProbe(credentials.CI_FEDERATION)
            return SessionProbe(credentials.SIGNED_OUT)
        cfg = cfg_mod.load()
        profile = cfg_mod.current_profile_name(cfg)
        state = credentials.session_state(profile)
        # Automation never uses a store; a CI workload session lives in memory only.
        store = (
            credentials.profile_store(profile)
            if state
            not in {credentials.TOKEN_ENV, credentials.CI_FEDERATION, credentials.SIGNED_OUT}
            else None
        )
    except Exception:
        # Any failure here is reported by the next command that needs the session.
        return SessionProbe(UNKNOWN)
    return SessionProbe(state, profile, store)
