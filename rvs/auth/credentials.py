"""Credential storage for rvs.

Each local profile keeps its device-login session in exactly one store, pinned
in ``config.toml`` when the user logs in:

- ``keyring``: the OS keyring (macOS Keychain, Windows Credential Manager,
  Linux Secret Service);
- ``file``: an obfuscated file readable only by the user, chosen automatically
  only where no OS keyring exists;
- ``vault``: the passphrase-protected rvs vault, never chosen automatically;
- ``pass``: deprecated; existing sessions keep working until they are moved.

A store that is locked or unreachable is never replaced by another one: the
command stops with a session state (:class:`StoreStateError`) and the fix.
Automation credentials bypass stores: an access token in ``RVS_TOKEN``, or a CI
workload session that :mod:`rvs.auth.control` keeps in memory only.
"""

import hashlib
import importlib.metadata
import logging
import os
import platform as platform_mod
import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx2 as httpx

from ..api import (
    ApiVersionMismatchError,
    platform_path,
    validate_api_version,
)
from ..api import (
    api_url as endpoint_url,
)
from ..identity import KEYRING_SERVICE, PACKAGE_NAME
from . import control, file_store, locks, os_keyring, stores
from .token_format import validate_public_token


if TYPE_CHECKING:
    from collections.abc import Iterator

    from ..config import RvsConfig


logger = logging.getLogger(__name__)

_SERVICE = KEYRING_SERVICE
_REFRESH_SUFFIX = ":refresh"
_REFRESH_SKEW_SECONDS = 60
EXPIRING_CREDENTIAL_TYPE = "expiring"

# Stores a login or `rvs auth storage set` may choose.
SELECTABLE_STORES = ("keyring", "file", "vault")
# Stores a profile may already be pinned to.
PINNABLE_STORES = (*SELECTABLE_STORES, "pass")
_STORE_ALIASES = {"plaintext": "file"}

# Session states (`rvs auth status`, `--json`, and the exit-69 errors).
READY = "ready"
SIGNED_OUT = "signed_out"
STORE_LOCKED = "store_locked"
STORE_UNREACHABLE = "store_unreachable"
STORE_READ_ONLY = "store_read_only"
TOKEN_ENV = "token_env"
CI_FEDERATION = "ci_federation"
STORE_STATE_EXIT_CODE = 69

FILE_STORE_NOTICE = (
    "No OS keyring is available, so credentials are stored in an obfuscated file only "
    "your user can read. Run `rvs auth storage doctor` for options."
)


class NoCredentialStoreError(RuntimeError):
    """The requested or automatic store cannot be used for a login.

    ``state`` is set when the store is locked or unreachable rather than
    unusable here, so the command can exit like any command that store stopped.
    """

    def __init__(self, message: str, *, state: str | None = None) -> None:
        super().__init__(message)
        self.state = state


class StoreConflictError(RuntimeError):
    """``RVS_CREDENTIAL_STORE`` names another store than the profile's pinned one."""


class StoreStateError(Exception):
    """A profile's store cannot be used right now; never replaced by another store.

    Deliberately not a ``RuntimeError``: it must reach the entry point, which
    prints the state and the fix and exits with :data:`STORE_STATE_EXIT_CODE`.
    """

    def __init__(self, state: str, store: str, detail: str, fix: str) -> None:
        self.state = state
        self.store = store
        self.detail = detail.rstrip(".")
        self.fix = fix
        super().__init__(f"{state}: {self.detail}. {fix}")


def _state_fix(state: str, store: str) -> str:
    if state == STORE_LOCKED:
        if store == "vault":
            return "Run `rvs auth storage unlock` in a terminal, then run the command again."
        if store == "pass":
            return (
                "Run the command in a terminal so GnuPG can ask for your passphrase, or move "
                "the session out of pass with `rvs auth storage set keyring` (or `file`)."
            )
        if os_keyring.is_macos():
            return (
                "Run `rvs auth status` in a terminal and choose Always Allow when macOS asks, "
                "then run the command again."
            )
        return (
            "Unlock your keyring (log in to your desktop session) or run the command in a "
            "terminal on your desktop."
        )
    if state == STORE_READ_ONLY:
        return (
            "Make ~/.rvs and the credential store writable for rvs (for example, exclude rvs "
            "from the sandbox), then run the command again."
        )
    if store == "keyring":
        return (
            "Run `rvs auth storage doctor`. If no keyring can run here, sign in again with "
            "`rvs auth login --credential-store file`."
        )
    return "Run `rvs auth storage doctor`."


def _state_error(state: str, store: str, detail: str) -> StoreStateError:
    return StoreStateError(state, store, detail, _state_fix(state, store))


def normalize_store(value: str, *, allow_auto: bool = False, allow_pass: bool = False) -> str:
    """Return a canonical store name; ``plaintext`` is accepted for ``file``."""
    normalized = value.strip().lower()
    normalized = _STORE_ALIASES.get(normalized, normalized)
    allowed = [*SELECTABLE_STORES]
    if allow_pass:
        allowed.append("pass")
    if allow_auto:
        allowed.insert(0, "auto")
    if normalized == "pass" and not allow_pass:
        raise ValueError(
            "The pass store is deprecated and cannot be chosen for new sessions; "
            "choose keyring, file, or vault."
        )
    if normalized not in allowed:
        raise ValueError(f"Credential store must be {', '.join(allowed[:-1])}, or {allowed[-1]}.")
    return normalized


def credential_origin_error(profile: str) -> str | None:
    """Explain why *profile*'s stored credential must not be sent, if it must not.

    Device credentials are bound to the Ravenstash API that issued them. They are never
    sent to another origin, even when the profile's API URL was changed.
    """
    from .. import config as cfg_mod

    p = cfg_mod.load().profiles.get(profile)
    if p is None or p.credential_origin_matches():
        return None
    issuer = cfg_mod.api_origin(p.credential_origin_url)
    target = cfg_mod.api_origin(p.api_url)
    return (
        f"The stored login for profile '{profile}' was issued by {issuer}, not {target}; "
        f"rvs will not send it to {target}. Run `rvs auth login --profile {profile}` "
        f"to log in to {target}."
    )


def is_refreshable_credential_type(credential_type: str | None) -> bool:
    """Return whether *credential_type* can use device refresh tokens."""
    return credential_type == EXPIRING_CREDENTIAL_TYPE


def display_credential_type(credential_type: str | None) -> str | None:
    """Return the user-facing label for a stored credential type."""
    return credential_type


def _rvs_user_agent() -> str:
    try:
        return f"rvs/{importlib.metadata.version(PACKAGE_NAME)}"
    except importlib.metadata.PackageNotFoundError:
        return "rvs/dev"


def _device_platform() -> str:
    return platform_mod.system().strip().lower() or "unknown"


# ── store adapters ────────────────────────────────────────────────────────────


def _keyring_available() -> bool:
    """Return whether a recommended keyring backend exists (no unlock check)."""
    return os_keyring.backend_available()


def _kr_get(account: str) -> str | None:
    return stores.system_get(_SERVICE, account)


def _kr_set(account: str, token: str) -> None:
    stores.system_set(_SERVICE, account, token)


def _kr_delete(account: str) -> None:
    stores.system_delete(_SERVICE, account)


def credential_store_statuses() -> list[stores.StoreStatus]:
    """Return non-secret diagnostics for supported local credential stores."""
    return [
        stores.system_keyring_status(),
        stores.file_status(),
        stores.vault_status(),
        stores.pass_status(),
    ]


@contextmanager
def _store_states(store: str) -> Iterator[None]:
    """Turn a locked or unreachable store into a session state."""
    try:
        yield
    except stores.StoreLockedError as exc:
        raise _state_error(STORE_LOCKED, store, str(exc)) from exc
    except stores.StoreUnreachableError as exc:
        raise _state_error(STORE_UNREACHABLE, store, str(exc)) from exc


def _store_get(name: str, account: str) -> str | None:
    with _store_states(name):
        if name == "keyring":
            return _kr_get(account)
        if name == "file":
            return stores.file_get(account)
        if name == "vault":
            return stores.vault_get(account)
        if name == "pass":
            return stores.pass_get(account)
    raise ValueError(f"Unknown credential store {name!r}")


def _store_set(name: str, account: str, token: str) -> None:
    with _store_states(name):
        if name == "keyring":
            _kr_set(account, token)
        elif name == "file":
            stores.file_set(account, token)
        elif name == "vault":
            stores.vault_set(account, token)
        elif name == "pass":
            stores.pass_set(account, token)
        else:
            raise ValueError(f"Unknown credential store {name!r}")


def _store_delete(name: str, account: str, *, strict: bool = False) -> None:
    try:
        with _store_states(name):
            if name == "keyring":
                _kr_delete(account)
            elif name == "file":
                stores.file_delete(account)
            elif name == "vault":
                stores.vault_delete(account)
            elif name == "pass":
                stores.pass_delete(account)
            else:
                raise ValueError(f"Unknown credential store {name!r}")
    except OSError, stores.StoreError, StoreStateError:
        if strict:
            raise


# ── store selection ───────────────────────────────────────────────────────────


def _env_store() -> str | None:
    value = os.environ.get("RVS_CREDENTIAL_STORE")
    if value is None or not value.strip() or value.strip().lower() == "auto":
        return None
    try:
        return normalize_store(value, allow_pass=True)
    except ValueError as exc:
        raise StoreConflictError(f"RVS_CREDENTIAL_STORE is invalid: {exc}") from exc


def _pinned(cfg: RvsConfig, profile: str, *, strict: bool = True) -> str | None:
    """Return *profile*'s pinned store; an unknown one is an error unless not ``strict``.

    An unknown name usually comes from a newer release. Using another store
    instead would break the one-store rule, so only a new login replaces it.
    """
    p = cfg.profiles.get(profile)
    if p is None or not p.credential_store or p.credential_store == "auto":
        return None
    try:
        return normalize_store(p.credential_store, allow_pass=True)
    except ValueError as exc:
        if not strict:
            return None
        raise StoreConflictError(
            f"Profile '{profile}' keeps its session in '{p.credential_store}', which this rvs "
            f"release does not know. Update rvs, or sign in again with "
            f"`rvs auth login --profile {profile}`."
        ) from exc


def _default_store(cfg: RvsConfig) -> str | None:
    try:
        value = normalize_store(cfg.credential_store or "auto", allow_auto=True, allow_pass=True)
    except ValueError:
        return None
    return None if value == "auto" else value


def pinned_store(profile: str) -> str | None:
    """Return the store *profile* is pinned to, ignoring the environment."""
    from .. import config as cfg_mod
    from .migrations import ensure_migrated

    ensure_migrated()
    return _pinned(cfg_mod.load(), profile)


def profile_store(profile: str) -> str | None:
    """Return the one store *profile* reads and writes, without probing it.

    A pinned profile always uses its store; ``RVS_CREDENTIAL_STORE`` may only
    choose one for an unpinned profile, and naming another store for a pinned
    profile is an error. An unpinned profile under ``auto`` has no session.
    """
    from .. import config as cfg_mod
    from .migrations import ensure_migrated

    ensure_migrated()
    cfg = cfg_mod.load()
    pinned = _pinned(cfg, profile)
    env = _env_store()
    if pinned is not None:
        if env is not None and env != pinned:
            raise StoreConflictError(
                f"RVS_CREDENTIAL_STORE is '{env}', but profile '{profile}' keeps its session "
                f"in '{pinned}'. Unset RVS_CREDENTIAL_STORE, or move the session with "
                f"`rvs auth storage set {env} --profile {profile}`."
            )
        return pinned
    if env is not None:
        return env
    return _default_store(cfg)


@dataclass(frozen=True)
class LoginStore:
    store: str
    # The file was chosen automatically because no OS keyring exists.
    automatic_file: bool = False


_LOCKED_KEYRING_AT_LOGIN = (
    "Your keyring is locked. Unlock it (log in to your desktop session) or run "
    "`rvs auth login` in a terminal on your desktop."
)


def automatic_login_store(probe: os_keyring.Probe) -> str | None:
    """Return the store an automatic login chooses for a keyring *probe*, if any.

    The keyring whenever one exists, even locked (a terminal can unlock it);
    the file only when no keyring exists. A failed probe chooses nothing.
    """
    if probe.presence in {"available", "locked"}:
        return "keyring"
    if probe.presence == "absent" and file_store.supported():
        return "file"
    return None


def _refuse_keyring(probe: os_keyring.Probe) -> None:
    reason = _keyring_refusal(probe)
    if reason is not None:
        state = {"locked": STORE_LOCKED, "failed": STORE_UNREACHABLE}.get(probe.presence)
        raise NoCredentialStoreError(reason, state=state)


def _keyring_refusal(probe: os_keyring.Probe) -> str | None:
    """Return why a login cannot write to the keyring now, or ``None`` when it can."""
    if probe.presence == "available":
        return None
    if probe.presence == "locked":
        return None if os_keyring.can_prompt_unlock() else _LOCKED_KEYRING_AT_LOGIN
    if probe.presence == "failed":
        return (
            f"The OS keyring check failed: {probe.detail.rstrip('.')}. Run "
            "`rvs auth storage doctor`, or choose a store with "
            "`rvs auth login --credential-store file`."
        )
    return f"No OS keyring is available here: {probe.detail.rstrip('.')}."


def check_selectable_store(store: str) -> None:
    """Refuse an explicitly chosen store that cannot work on this machine."""
    if store == "keyring":
        _refuse_keyring(os_keyring.probe(for_auto=False))
    elif store == "file":
        if not file_store.supported():
            raise NoCredentialStoreError(
                "The credential file is not used on Windows; rvs uses Credential Manager."
            )
    elif store == "vault" and os.name == "nt":
        raise NoCredentialStoreError(
            "The rvs vault is unavailable on Windows; rvs uses Credential Manager."
        )


def choose_login_store(profile: str, requested: str | None = None) -> LoginStore:
    """Choose the store a login writes to; the only place a store is chosen automatically.

    Order: ``--credential-store``, ``RVS_CREDENTIAL_STORE``, the profile's pinned
    store (except ``pass``), the global default, then automatic selection: the
    OS keyring when one exists, otherwise the file. A locked keyring without a
    terminal stops the login; it never falls back to the file.
    """
    from .. import config as cfg_mod
    from .migrations import ensure_migrated

    ensure_migrated()
    cfg = cfg_mod.load()
    explicit: str | None = None
    if requested is not None and requested.strip().lower() != "auto":
        try:
            explicit = normalize_store(requested)
        except ValueError as exc:
            raise NoCredentialStoreError(str(exc)) from exc
    if explicit is None:
        env = _env_store()
        if env == "pass":
            raise NoCredentialStoreError(
                "RVS_CREDENTIAL_STORE=pass is deprecated for new sessions; "
                "choose keyring, file, or vault."
            )
        explicit = env
    if explicit is None:
        pinned = _pinned(cfg, profile, strict=False)
        explicit = pinned if pinned != "pass" else None
    if explicit is None:
        default = _default_store(cfg)
        explicit = default if default != "pass" else None
    if explicit is not None:
        check_selectable_store(explicit)
        return LoginStore(explicit)

    probe = os_keyring.probe(for_auto=True)
    store = automatic_login_store(probe)
    if store == "file":
        return LoginStore("file", automatic_file=True)
    if store == "keyring":
        _refuse_keyring(probe)
        return LoginStore("keyring")
    if probe.presence == "failed":
        _refuse_keyring(probe)
    raise NoCredentialStoreError(
        f"No OS keyring is available: {probe.detail.rstrip('.')}. Use RVS_TOKEN for automation."
    )


def preflight_store(store: str) -> None:
    """Prove *store* can write, read, and delete a disposable entry."""
    try:
        _preflight_store(store)
    except StoreStateError as exc:
        raise NoCredentialStoreError(f"{exc.detail}. {exc.fix}", state=exc.state) from exc
    except (OSError, RuntimeError) as exc:
        raise NoCredentialStoreError(
            f"The {store} store failed its write/read/delete check: {exc}"
        ) from exc


def _preflight_store(store: str) -> None:
    account = f"__probe__:{secrets.token_urlsafe(12)}"
    probe = secrets.token_urlsafe(24)
    failure: Exception | None = None
    try:
        _store_set(store, account, probe)
    except StoreStateError:
        # A locked or unreachable store wrote nothing, and cleaning up would fail too.
        raise
    except (OSError, RuntimeError) as exc:
        failure = exc
    try:
        if failure is None and _store_get(store, account) != probe:
            raise RuntimeError("the credential store did not return the probe value")
    except (OSError, RuntimeError, StoreStateError) as exc:
        failure = exc
    try:
        _store_delete(store, account, strict=True)
    except (OSError, RuntimeError, StoreStateError) as cleanup_error:
        if failure is not None:
            raise RuntimeError(
                f"{failure}; probe cleanup also failed: {cleanup_error}"
            ) from failure
        raise RuntimeError(f"probe cleanup failed: {cleanup_error}") from cleanup_error
    if failure is not None:
        raise failure


_WRITABLE: dict[str, bool] = {}


def _probe_store_writable(store: str) -> bool:
    if store == "file" and not file_store.writable():
        return False
    try:
        _preflight_store(store)
    except StoreStateError as exc:
        if exc.state == STORE_UNREACHABLE:
            return False
        raise
    except OSError, RuntimeError:
        return False
    return True


def _store_writable(store: str) -> bool:
    """Return whether *store* can take a rotated token, checked once per process."""
    if store not in _WRITABLE:
        _WRITABLE[store] = _probe_store_writable(store)
    return _WRITABLE[store]


def reset_process_state() -> None:
    """Forget per-process store checks and CI workload sessions (used between tests)."""
    from .. import config as cfg_mod

    _WRITABLE.clear()
    control.reset_process_state()
    cfg_mod.clear_runtime_native_registries()


# ── session state ─────────────────────────────────────────────────────────────


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def store_state(store: str) -> str:
    """Return whether *store* is usable, without reading a secret or unlocking it."""
    if store == "keyring":
        probe = os_keyring.probe(for_auto=False)
        if probe.presence == "available":
            return READY
        if probe.presence == "locked":
            return STORE_LOCKED
        return STORE_UNREACHABLE
    if store == "file":
        if not file_store.supported():
            return STORE_UNREACHABLE
        if not file_store.exists():
            return SIGNED_OUT
        return READY if file_store.writable() else STORE_READ_ONLY
    if store == "vault":
        if os.name == "nt":
            return STORE_UNREACHABLE
        if not stores.vault.exists():
            return SIGNED_OUT
        return READY if stores.vault.agent_running() else STORE_LOCKED
    if store == "pass":
        return READY if stores.pass_status().available else STORE_UNREACHABLE
    return STORE_UNREACHABLE


def _config_writable() -> bool:
    """Return whether a refresh can update ``~/.rvs`` (lock, pending operation, metadata)."""
    from .. import config as cfg_mod

    directory = cfg_mod.CONFIG_DIR
    if not os.access(directory, os.W_OK):
        return False
    return not cfg_mod.CONFIG_FILE.exists() or os.access(cfg_mod.CONFIG_FILE, os.W_OK)


def session_state(profile: str) -> str:
    """Return *profile*'s session state from metadata and store probes only."""
    from .. import config as cfg_mod

    source = control.credential_source()
    if source == control.TOKEN:
        return TOKEN_ENV
    if source == control.OIDC:
        return CI_FEDERATION
    p = cfg_mod.load().profiles.get(profile)
    if p is None or not is_refreshable_credential_type(p.credential_type):
        return SIGNED_OUT
    refresh_expires_at = _parse_time(p.refresh_expires_at)
    if refresh_expires_at is None or refresh_expires_at <= datetime.now(UTC):
        return SIGNED_OUT
    store = profile_store(profile)
    if store is None:
        return SIGNED_OUT
    state = store_state(store)
    if state == READY and not _config_writable():
        return STORE_READ_ONLY
    return state


STORE_STATES = frozenset({STORE_LOCKED, STORE_UNREACHABLE, STORE_READ_ONLY})


def _can_unlock(store: str | None) -> bool:
    """Return whether *store*'s unlock prompt can reach the user now."""
    if store == "keyring":
        return os_keyring.can_prompt_unlock()
    return os_keyring.terminal_attached()


def can_unlock(profile: str) -> bool:
    """Return whether *profile*'s locked store could be unlocked interactively now."""
    return _can_unlock(profile_store(profile))


def store_state_error(profile: str, *, allow_unlock: bool = True) -> StoreStateError | None:
    """Return the error for *profile*'s store state, or ``None`` when it is usable.

    With ``allow_unlock``, a locked store counts as usable in a terminal, where
    its unlock prompt can appear.
    """
    state = session_state(profile)
    if state not in STORE_STATES:
        return None
    if state == STORE_LOCKED and allow_unlock and _can_unlock(profile_store(profile)):
        return None
    store = profile_store(profile) or "unknown"
    details = {
        STORE_LOCKED: f"The {store} store is locked",
        STORE_UNREACHABLE: f"The {store} store does not answer",
        STORE_READ_ONLY: f"The {store} store cannot be written, so the session cannot refresh",
    }
    return _state_error(state, store, details[state])


# ── refresh ───────────────────────────────────────────────────────────────────


def _refresh_profile(profile: str) -> str:
    return f"{profile}{_REFRESH_SUFFIX}"


@contextmanager
def _profile_refresh_lock(profile: str) -> Iterator[None]:
    """Serialize refresh-token rotation (and store moves) across processes for one profile."""
    from .. import config as cfg_mod

    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:24]
    with locks.exclusive_lock(cfg_mod.CONFIG_DIR / f".refresh-{digest}.lock"):
        yield


def _expiry(profile: str, field: str) -> datetime | None:
    """Return a stored expiry of an expiring device credential, if recorded."""
    from .. import config as cfg_mod

    p = cfg_mod.load().profiles.get(profile)
    if not p or not is_refreshable_credential_type(p.credential_type):
        return None
    return _parse_time(getattr(p, field))


def _stored_profile_expired(profile: str) -> bool:
    expires_at = _expiry(profile, "expires_at")
    return expires_at is not None and expires_at <= datetime.now(UTC) + timedelta(
        seconds=_REFRESH_SKEW_SECONDS
    )


def _access_token_unexpired(profile: str) -> bool:
    expires_at = _expiry(profile, "expires_at")
    return expires_at is not None and expires_at > datetime.now(UTC)


def _stored_refresh_token_expired(profile: str) -> bool:
    expires_at = _expiry(profile, "refresh_expires_at")
    return expires_at is not None and expires_at <= datetime.now(UTC)


def get_refresh_token(profile: str) -> str | None:
    """Return the stored device refresh token for *profile*, if present."""
    store = profile_store(profile)
    if store is None:
        return None
    return _store_get(store, _refresh_profile(profile))


def replaced_session_refresh_token(profile: str) -> str | None:
    """Return the refresh token a new login replaces, read from the pinned store.

    A login may choose another store than the pinned one, so this ignores
    ``RVS_CREDENTIAL_STORE``. A store that cannot be read yields ``None``: the
    old session is then left to expire on the server.
    """
    from .. import config as cfg_mod

    p = cfg_mod.load().profiles.get(profile)
    if not p or not is_refreshable_credential_type(p.credential_type):
        return None
    if _stored_refresh_token_expired(profile):
        return None
    store = pinned_store(profile)
    if store is None:
        return None
    try:
        return _store_get(store, _refresh_profile(profile))
    except OSError, RuntimeError, StoreStateError:
        logger.info("Cannot read the replaced session of profile %s", profile)
        return None


def revoke_stored_refresh_token(profile: str) -> bool | None:
    """Best-effort revocation of *profile*'s stored refresh token on its issuer.

    Returns ``None`` when there is nothing to revoke, otherwise whether the
    server accepted the revocation. Local credentials are left untouched.
    """
    from .. import config as cfg_mod

    try:
        p = cfg_mod.load().profiles.get(profile)
        if p is None or not is_refreshable_credential_type(p.credential_type):
            return None
        if _stored_refresh_token_expired(profile):
            return None
        refresh_token = get_refresh_token(profile)
    except OSError, RuntimeError, ValueError, StoreStateError:
        logger.info("Cannot read the stored refresh token for profile %s", profile)
        return False
    if not refresh_token:
        return None
    return revoke_device_refresh_token(p.credential_origin_url, refresh_token)


def revoke_device_refresh_token(api_url: str, refresh_token: str) -> bool:
    """Best-effort server-side revocation for a stored device refresh token.

    A retired route raises :class:`~rvs.client.ApiRouteRetiredError` so the
    caller can tell the user to update rvs instead of reporting a plain failure.
    """
    from ..client import check_route_lifecycle

    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.post(
                endpoint_url(api_url, platform_path("auth/device/revoke")),
                headers={"User-Agent": _rvs_user_agent()},
                json={"refresh_token": refresh_token},
            )
            check_route_lifecycle(response)
            validate_api_version(response)
    except httpx.HTTPError, ApiVersionMismatchError:
        logger.info("Device refresh token revocation request failed")
        return False
    return response.is_success


def discard_device_refresh_token(api_url: str, refresh_token: str) -> None:
    """Revoke a refresh token while cleaning up after a failed credential write.

    The cleanup must finish even when this rvs release is no longer supported,
    so a retired revocation route is only logged here.
    """
    from ..client import ApiRouteRetiredError

    try:
        revoke_device_refresh_token(api_url, refresh_token)
    except ApiRouteRetiredError:
        logger.info("Device refresh token revocation route is retired")


def refresh_expiring_credential(
    profile: str,
    *,
    stale_access_token: str | None = None,
    http_client: httpx.Client | None = None,
) -> str | None:
    """Refresh an expired expiring device credential for *profile*.

    A store or ``~/.rvs`` that cannot take the rotated token is never asked to:
    the current access token is used while it is valid, then the command stops
    with ``store_read_only``. A retired refresh route raises
    :class:`~rvs.client.ApiRouteRetiredError`.
    """
    initial_store = profile_store(profile)
    if initial_store is None:
        return None
    initial_refresh_token = _store_get(initial_store, _refresh_profile(profile))
    if not (_config_writable() and _store_writable(initial_store)):
        return _without_refresh(profile, initial_store)
    try:
        with _profile_refresh_lock(profile):
            access_token, refreshed_api_url = _refresh_locked(
                profile, initial_refresh_token, stale_access_token, http_client
            )
    except locks.LockUnavailableError:
        # The lock file cannot be created: ~/.rvs is read-only after all.
        return _without_refresh(profile, initial_store)
    if access_token is not None and refreshed_api_url is not None:
        # Product discovery is outside the refresh lock and never fails the refresh,
        # unless the API reports that this rvs release is no longer supported.
        from ..artifacts.meta import sync_native_registries
        from ..code.meta import sync_code_meta

        sync_native_registries(profile, refreshed_api_url, http_client=http_client)
        sync_code_meta(profile, refreshed_api_url, http_client=http_client)
    return access_token


def _without_refresh(profile: str, store: str) -> str:
    """Use the stored access token while it is valid, since the store cannot take a new one."""
    current = _store_get(store, profile)
    if current is not None and _access_token_unexpired(profile):
        return current
    raise _state_error(
        STORE_READ_ONLY,
        store,
        f"The {store} store or ~/.rvs cannot be written, so the session cannot refresh",
    )


def _refresh_locked(
    profile: str,
    initial_refresh_token: str | None,
    stale_access_token: str | None,
    http_client: httpx.Client | None,
) -> tuple[str | None, str | None]:
    """Refresh with the profile's refresh lock held.

    Returns the access token to use and, when the server rotated the pair, the
    API that issued it.
    """
    from .. import config as cfg_mod
    from ..client import check_route_lifecycle, retry_rate_limited

    store = profile_store(profile)
    if store is None:
        return None, None

    cfg = cfg_mod.load()
    p = cfg.profiles.get(profile)
    if not p or not is_refreshable_credential_type(p.credential_type):
        return None, None
    if not p.credential_origin_matches():
        # Never send a refresh token to an API other than the one that issued it.
        logger.info("Refusing to refresh profile %s against another API origin", profile)
        return None, None
    issuer_api_url = p.credential_origin_url

    refresh_token = _store_get(store, _refresh_profile(profile))
    if not refresh_token:
        return None, None
    current_access_token = _store_get(store, profile)
    refresh_was_rotated = (
        initial_refresh_token is not None and refresh_token != initial_refresh_token
    )
    access_was_replaced = (
        stale_access_token is not None
        and current_access_token is not None
        and current_access_token != stale_access_token
    )
    if current_access_token is not None and (refresh_was_rotated or access_was_replaced):
        return current_access_token, None

    if not _store_writable(store):
        return _without_refresh(profile, store), None

    from .refresh_operation import pending_refresh_operation

    try:
        operation_id, pending_operation = pending_refresh_operation(
            cfg_mod.CONFIG_DIR, profile, refresh_token
        )
    except OSError:
        logger.info("Cannot persist refresh operation for profile %s", profile)
        return None, None
    request = {
        "operation_id": operation_id,
        "refresh_token": refresh_token,
        "platform": _device_platform(),
    }
    refresh_url = endpoint_url(issuer_api_url, platform_path("auth/device/refresh"))
    headers = {"User-Agent": _rvs_user_agent()}

    def send() -> httpx.Response:
        if http_client is None:
            with httpx.Client(timeout=15.0) as client:
                return client.post(refresh_url, headers=headers, json=request)
        return http_client.post(refresh_url, headers=headers, json=request, timeout=15.0)

    try:
        # The operation ID makes a resent refresh safe after 429 or 503.
        response = retry_rate_limited(send(), send)
        check_route_lifecycle(response)
        validate_api_version(response)
    except httpx.HTTPError, ApiVersionMismatchError:
        logger.info("Device credential refresh failed for profile %s", profile)
        return None, None

    if not response.is_success:
        logger.info(
            "Device credential refresh rejected for profile %s: HTTP %s",
            profile,
            response.status_code,
        )
        if response.status_code in {400, 401, 403, 409}:
            delete_token(profile)
            pending_operation.unlink(missing_ok=True)
        return None, None

    payload = response.json()
    access_token = payload.get("access_token")
    new_refresh_token = payload.get("refresh_token")
    expires_in = int(payload.get("expires_in") or 0)
    refresh_expires_in = int(payload.get("refresh_expires_in") or 0)
    if not isinstance(access_token, str) or not isinstance(new_refresh_token, str):
        delete_token(profile)
        return None, None

    try:
        # Store the rotated refresh token first. A process interruption can
        # then recover with it instead of retaining the invalidated token. The
        # server already rotated the pair, so a slow keyring gets more time.
        with os_keyring.patient():
            _store_set(store, _refresh_profile(profile), new_refresh_token)
            _store_set(store, profile, access_token)
        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
        refresh_expires_at = datetime.now(UTC) + timedelta(seconds=refresh_expires_in)
        cfg_mod.set_profile_metadata(
            profile,
            account_ref=payload.get("account_ref"),
            credential_store=store,
            credential_type=EXPIRING_CREDENTIAL_TYPE,
            credential_api_url=issuer_api_url,
            expires_at=expires_at.isoformat(),
            refresh_expires_at=refresh_expires_at.isoformat(),
        )
        pending_operation.unlink(missing_ok=True)
    except (OSError, RuntimeError, ValueError, StoreStateError) as exc:
        # A rotated pair is useful only when both secrets and its metadata are
        # durable. The old refresh token is already rotated on the server, so
        # revoke and remove a partial pair rather than leaving an access token
        # whose refresh state is ambiguous.
        discard_device_refresh_token(issuer_api_url, new_refresh_token)
        delete_token_from_store(profile, store)
        cfg_mod.clear_profile_credential_metadata(profile)
        if isinstance(exc, StoreStateError):
            raise StoreStateError(
                exc.state,
                store,
                f"{exc.detail}. The renewed session could not be saved, so it was ended",
                f"Sign in again with `rvs auth login --profile {profile}`.",
            ) from exc
        return None, None
    return access_token, issuer_api_url


# ── Public API ────────────────────────────────────────────────────────────────


def get_token(profile: str, *, refresh: bool = True) -> str | None:
    """Return the effective credential for *profile*.

    The source is chosen by :func:`control.credential_source`: an access token
    in RVS_TOKEN, a CI workload session exchanged in memory, or the stored
    device-login session (short-lived CLI JWTs). Callers may defer refresh so it
    can share their resource-request connection.
    """
    source = control.credential_source()
    if source == control.OIDC:
        return control.workload_session(profile).session
    if source == control.TOKEN:
        try:
            return validate_public_token(os.environ[control.ENV_TOKEN])
        except ValueError:
            from .. import output

            output.fatal(
                "RVS_TOKEN must contain a current rvs_ust, rvs_uot, or rvs_oat automation credential. Clear it to use your stored login session."
            )
    store = profile_store(profile)
    if store is None:
        return None
    if store == "pass":
        from .migrations import move_pass_session_if_due

        store = move_pass_session_if_due(profile) or store
    expired = _stored_profile_expired(profile)
    if expired and refresh:
        return refresh_expiring_credential(profile)
    token = _store_get(store, profile)
    if token:
        return token
    if refresh:
        return refresh_expiring_credential(profile)
    return None


def credential_needs_refresh(profile: str) -> bool:
    """Return whether a stored expiring credential should refresh before use."""
    return control.credential_source() == control.SESSION and _stored_profile_expired(profile)


def token_source(profile: str) -> str | None:
    """Return where the effective credential for *profile* comes from.

    ``RVS_TOKEN``, ``ci_federation``, or the name of the profile's store.
    """
    source = control.credential_source()
    if source == control.TOKEN:
        return control.ENV_TOKEN
    if source == control.OIDC:
        return CI_FEDERATION
    if _stored_profile_expired(profile):
        return None
    store = profile_store(profile)
    if store is not None and _store_get(store, profile):
        return store
    return None


def set_token(profile: str, token: str, credential_store: str) -> None:
    """Persist the access token for *profile* in *credential_store*."""
    _store_set(normalize_store(credential_store, allow_pass=True), profile, token)


def set_refresh_token(profile: str, token: str, credential_store: str) -> None:
    """Persist the device refresh token for *profile* in *credential_store*."""
    _store_set(normalize_store(credential_store, allow_pass=True), _refresh_profile(profile), token)


def delete_token_from_store(profile: str, credential_store: str) -> None:
    """Remove both device credentials from one explicitly selected store (best effort)."""
    store = normalize_store(credential_store, allow_pass=True)
    _store_delete(store, profile)
    _store_delete(store, _refresh_profile(profile))


def delete_token_from_all_stores(profile: str) -> None:
    """Remove a profile's credentials from every store without consulting local config."""
    for credential_store in PINNABLE_STORES:
        if credential_store == "pass" and not stores.pass_status().available:
            continue
        delete_token_from_store(profile, credential_store)


def delete_token(profile: str) -> None:
    """Remove stored credentials for *profile* from its store and clear its metadata."""
    from .. import config as cfg_mod

    try:
        store = profile_store(profile)
    except StoreConflictError:
        # The pinned store holds the session, whatever RVS_CREDENTIAL_STORE says.
        store = pinned_store(profile)
    if store is not None:
        delete_token_from_store(profile, store)
    if store != "file":
        # The file holds nothing for a profile in another store; this removes
        # what an interrupted move or an older release may have left there.
        _store_delete("file", profile)
        _store_delete("file", _refresh_profile(profile))
    cfg_mod.clear_profile_credential_metadata(profile)


# ── switching stores ──────────────────────────────────────────────────────────


def _pin(profile: str, store: str) -> None:
    """Save *profile*'s store, retrying once if a concurrent save overwrote it."""
    from .. import config as cfg_mod

    for _attempt in range(2):
        cfg_mod.set_profile_metadata(profile, credential_store=store)
        if _pinned(cfg_mod.load(), profile) == store:
            return


@dataclass(frozen=True)
class MoveResult:
    source: str | None
    target: str
    moved: bool
    # The old copy could not be removed; it holds a session that still works.
    leftover_error: str | None = None


def move_session(profile: str, target: str) -> MoveResult:
    """Move *profile*'s session to *target* without signing in again.

    The profile's refresh lock is held throughout, so no refresh rotates the
    token mid-move. The new copy is written and read back before the profile
    points to it, and the old copy is deleted last: an interruption leaves one
    valid copy that the profile's saved store name points to.
    """
    from .. import config as cfg_mod

    target = normalize_store(target)
    with _profile_refresh_lock(profile):
        cfg = cfg_mod.load()
        if profile not in cfg.profiles:
            raise NoCredentialStoreError(
                f"Profile '{profile}' is not configured. Run "
                f"`rvs auth login --profile {profile} --credential-store {target}`, or set "
                f"the store for future logins with `rvs auth storage set {target} --default`."
            )
        # The move names its target explicitly, so RVS_CREDENTIAL_STORE does not apply.
        source = _pinned(cfg, profile) or profile_store(profile)
        if source == target:
            cfg_mod.set_profile_metadata(profile, credential_store=target)
            return MoveResult(source, target, moved=False)
        secrets_to_move: dict[str, str] = {}
        if source is not None:
            for account in (profile, _refresh_profile(profile)):
                value = _store_get(source, account)
                if value is not None:
                    secrets_to_move[account] = value
        try:
            for account, value in secrets_to_move.items():
                _store_set(target, account, value)
            for account, value in secrets_to_move.items():
                if _store_get(target, account) != value:
                    raise RuntimeError(f"the {target} store did not return the moved credential")
        except OSError, RuntimeError, StoreStateError:
            for account in secrets_to_move:
                _store_delete(target, account)
            raise
        _pin(profile, target)
        _WRITABLE.pop(target, None)
        leftover_error: str | None = None
        if _pinned(cfg_mod.load(), profile) != target:
            # Another process saved an older config.toml over the new pin: keep
            # the source copy, which the profile still points to.
            leftover_error = "the profile still points to the old store; run the move again"
        elif source is not None:
            for account in secrets_to_move:
                try:
                    _store_delete(source, account, strict=True)
                except (OSError, RuntimeError, StoreStateError) as exc:
                    leftover_error = str(exc)
        return MoveResult(
            source, target, moved=bool(secrets_to_move), leftover_error=leftover_error
        )
