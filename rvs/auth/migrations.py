"""One-time upgrade of local credential storage.

Runs before the first credential operation of a release that changes storage,
under its own lock, and is recorded in ``~/.rvs/credential-storage-version``.
That marker is a separate file because earlier releases rewrite
``config.toml`` without keys they do not know. In order:

1. Pin every profile that has credentials but no pinned store to the store its
   credentials are in. Such a profile used to follow the global default, which
   step 2 may change.
2. Reset a global default of ``vault`` or ``pass`` to ``auto`` and rename
   ``plaintext`` to ``file``, with a one-line notice. This only affects future
   logins of new profiles.
3. Convert ``credentials.plaintext.json`` into the obfuscated credential file
   (same security class). On Windows, which has no credential file, its
   sessions move to Credential Manager.
4. Tell vault and pass profiles, once, what their store means now.

:mod:`rvs.config_migrations` stays a pure transform of the configuration
dictionary; everything that touches a credential store lives here.
"""

import logging
import os
from typing import TYPE_CHECKING

from . import file_store, locks, stores


if TYPE_CHECKING:
    from pathlib import Path

    from ..config import RvsConfig


logger = logging.getLogger(__name__)

# The release after deprecation moves pass sessions automatically; until then
# `rvs auth storage set` moves them on request.
PASS_AUTO_MOVE = False

STORAGE_VERSION = 2
_MARKER_NAME = "credential-storage-version"

_done_for: set[str] = set()

VAULT_NOTICE = (
    "Your session for profile '{profile}' is in the rvs vault, which gives extra protection "
    "but must be unlocked after each reboot and blocks agents while locked. To keep it, do "
    "nothing. To switch: `rvs auth storage set file --profile {profile}` (or `keyring`)."
)
PASS_NOTICE = (
    "Profile '{profile}' keeps its session in pass, which is deprecated and will be moved "
    "automatically in a future release. Move it now with "
    "`rvs auth storage set keyring --profile {profile}` (or `file`, or `vault`)."
)


def reset() -> None:
    """Forget that the migration ran in this process (used between tests)."""
    _done_for.clear()


def _legacy_auto_store() -> str | None:
    """Return the store that ``auto`` resolved to before this release, by availability."""
    from . import credentials

    if credentials._keyring_available():
        return "keyring"
    if stores.pass_status().available:
        return "pass"
    if stores.vault.exists():
        return "vault"
    return None


def _marker_path() -> Path:
    from .. import config as cfg_mod

    return cfg_mod.CONFIG_DIR / _MARKER_NAME


def _recorded_version() -> int:
    try:
        return int(_marker_path().read_text(encoding="utf-8").strip() or 0)
    except OSError, ValueError:
        return 0


def _record_version() -> None:
    from .. import config as cfg_mod

    cfg_mod.CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = _marker_path()
    marker.write_text(f"{STORAGE_VERSION}\n", encoding="utf-8")
    if os.name != "nt":
        # Like every other file in ~/.rvs, whatever the umask.
        marker.chmod(0o600)


def upgrade_pending() -> bool:
    """Return whether the next credential operation would run the storage upgrade."""
    from .. import config as cfg_mod

    if str(cfg_mod.CONFIG_DIR) in _done_for:
        return False
    return cfg_mod.CONFIG_FILE.exists() and _recorded_version() < STORAGE_VERSION


def ensure_migrated() -> None:
    """Run the one-time credential-storage upgrade if this installation needs it."""
    from .. import config as cfg_mod

    key = str(cfg_mod.CONFIG_DIR)
    if key in _done_for or _recorded_version() >= STORAGE_VERSION:
        _done_for.add(key)
        return
    try:
        if not cfg_mod.CONFIG_FILE.exists():
            # A fresh installation has nothing to upgrade.
            _record_version()
        else:
            with locks.exclusive_lock(cfg_mod.CONFIG_DIR / ".credential-migration.lock"):
                if _recorded_version() < STORAGE_VERSION:
                    _migrate(cfg_mod.load())
                    _record_version()
    except OSError as exc:
        # A read-only ~/.rvs (for example inside a sandbox) keeps the earlier
        # behavior for this command; the upgrade runs on the next writable one.
        logger.info("Credential storage upgrade postponed: %s", exc)
        return
    _done_for.add(key)


def _migrate(cfg: RvsConfig) -> None:
    from .. import config as cfg_mod
    from .. import output
    from .credentials import normalize_store

    old_default = (cfg.credential_store or "auto").strip().lower()

    # 1. Pin profiles that followed the global default.
    for profile in cfg.profiles.values():
        if profile.credential_store not in (None, "", "auto"):
            continue
        if profile.credential_type is None:
            continue
        profile.credential_store = old_default if old_default != "auto" else _legacy_auto_store()

    # Profiles pinned to plaintext now use the credential file.
    windows_moves: list[str] = []
    for name, profile in cfg.profiles.items():
        if (profile.credential_store or "").lower() != "plaintext":
            continue
        if file_store.supported():
            profile.credential_store = "file"
        else:
            windows_moves.append(name)

    # 2. Reset the global default for future logins.
    new_default = {"vault": "auto", "pass": "auto", "plaintext": "file"}.get(
        old_default, old_default
    )
    if new_default == "file" and not file_store.supported():
        new_default = "auto"
    try:
        new_default = normalize_store(new_default, allow_auto=True)
    except ValueError:
        new_default = "auto"
    if new_default != old_default:
        cfg.credential_store = new_default
        output.warn(
            f"The default credential store for new logins changed from '{old_default}' to "
            f"'{new_default}'. Existing sessions keep their store. Choose another default with "
            "`rvs auth storage set STORE --default`."
        )

    # 3. Convert the legacy plaintext file.
    if file_store.supported():
        try:
            file_store.convert_legacy()
        except (OSError, file_store.FileStoreError) as exc:
            # The file store converts it again on its next use.
            logger.info("Could not convert the legacy credential file: %s", exc)
    elif windows_moves:
        try:
            legacy_entries = file_store.read_legacy()
        except (OSError, file_store.FileStoreError) as exc:
            # Keep the file: its sessions cannot be read, but must not be lost.
            logger.info("Could not read the legacy credential file: %s", exc)
            for name in windows_moves:
                _sign_out(cfg, name)
        else:
            _move_legacy_to_keyring(cfg, windows_moves, legacy_entries)

    cfg_mod.save(cfg)

    # 4. One-time notices.
    for name, profile in cfg.profiles.items():
        if profile.credential_type is None:
            continue
        if profile.credential_store == "vault":
            output.warn(VAULT_NOTICE.format(profile=name))
        elif profile.credential_store == "pass":
            output.warn(PASS_NOTICE.format(profile=name))


def _sign_out(cfg: RvsConfig, name: str) -> None:
    """Leave a profile without a session, pinned to nothing, so its next login chooses."""
    cfg.profiles[name].credential_store = None
    cfg.profiles[name].credential_type = None


def _move_legacy_to_keyring(cfg: RvsConfig, profiles: list[str], entries: dict[str, str]) -> None:
    """Windows: move plaintext sessions to Credential Manager, then drop the file."""
    from . import credentials

    moved_all = True
    for name in profiles:
        accounts = {
            account: entries[account] for account in (name, f"{name}:refresh") if account in entries
        }
        try:
            for account, value in accounts.items():
                credentials._store_set("keyring", account, value)
                if credentials._store_get("keyring", account) != value:
                    raise RuntimeError("Credential Manager did not return the moved credential")
        except (OSError, RuntimeError, credentials.StoreStateError) as exc:
            moved_all = False
            logger.info("Could not move profile %s to Credential Manager: %s", name, exc)
            _sign_out(cfg, name)
            continue
        cfg.profiles[name].credential_store = "keyring"
    if moved_all:
        file_store.legacy_path().unlink(missing_ok=True)


def move_pass_session_if_due(profile: str) -> str | None:
    """Move a ``pass`` session out of pass in the release that retires it.

    Returns the new store, or ``None`` when the session stays in pass. The move
    runs when GnuPG has the key cached; otherwise, without a terminal, the
    command stops with ``store_locked`` and the command that finishes the move.
    """
    if not PASS_AUTO_MOVE:
        return None
    from .. import output
    from . import credentials, os_keyring

    probe = os_keyring.probe(for_auto=True)
    target = (
        "keyring"
        if probe.presence == "available"
        else ("file" if probe.presence == "absent" and file_store.supported() else None)
    )
    if target is None:
        return None
    result = credentials.move_session(profile, target)
    output.warn(
        f"Profile '{profile}' moved its session from the deprecated pass store to '{target}'."
    )
    return result.target
