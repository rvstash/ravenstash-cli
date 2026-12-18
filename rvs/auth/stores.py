"""Credential-store adapters: OS keyring, credential file, rvs vault, and legacy pass."""

import base64
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..identity import KEYRING_SERVICE
from ..runtime.tools import find_program
from ..subprocesses import child_environment
from . import file_store, os_keyring, vault


if TYPE_CHECKING:
    from collections.abc import Iterator


_COMMAND_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class StoreStatus:
    name: str
    available: bool
    backend: str
    detail: str
    guidance: str


class StoreError(RuntimeError):
    """A credential store could not complete a requested operation."""


class StoreLockedError(StoreError):
    """The store is locked and cannot be unlocked without a terminal."""


class StoreUnreachableError(StoreError):
    """The store did not answer, or is not present on this machine."""


# ── OS keyring ────────────────────────────────────────────────────────────────


def system_keyring_status() -> StoreStatus:
    probe = os_keyring.probe(for_auto=False)
    if probe.presence == "available":
        return StoreStatus(
            name="keyring",
            available=True,
            backend=probe.backend,
            detail="A recommended OS keyring backend is available.",
            guidance="",
        )
    if probe.presence == "locked":
        return StoreStatus(
            name="keyring",
            available=True,
            backend=probe.backend,
            detail="The OS keyring is locked.",
            guidance="Unlock it by logging in to your desktop session, or run rvs in a terminal.",
        )
    return StoreStatus(
        name="keyring",
        available=False,
        backend=probe.backend,
        detail=probe.detail,
        guidance=(
            "Start or unlock your desktop credential service. Secret Service providers "
            "include GNOME Keyring, KWallet Secret Service, and KeePassXC integration."
        ),
    )


@contextmanager
def _keyring_errors(action: str) -> Iterator[None]:
    try:
        yield
    except os_keyring.KeyringLockedError as exc:
        raise StoreLockedError(str(exc)) from exc
    except os_keyring.KeyringUnreachableError as exc:
        raise StoreUnreachableError(str(exc)) from exc
    except Exception as exc:
        # No backend, a D-Bus failure, or a sandbox that blocks the keyring: the
        # store does not answer, and rvs never falls back to another one.
        raise StoreUnreachableError(f"OS keyring {action} failed: {exc}") from exc


def system_get(service: str, account: str) -> str | None:
    with _keyring_errors("read"):
        return os_keyring.get_password(service, account)


def system_set(service: str, account: str, secret: str) -> None:
    with _keyring_errors("write"):
        os_keyring.set_password(service, account, secret)


def system_delete(service: str, account: str) -> None:
    with _keyring_errors("delete"):
        os_keyring.delete_password(service, account)


# ── pass (deprecated) ─────────────────────────────────────────────────────────


def _password_store_dir() -> Path:
    configured = os.environ.get("PASSWORD_STORE_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".password-store"


def pass_status() -> StoreStatus:
    if os.name == "nt":
        return StoreStatus(
            name="pass",
            available=False,
            backend="pass",
            detail="pass is a POSIX credential-store integration.",
            guidance="Use Windows Credential Manager through the OS keyring.",
        )
    executable = find_program("pass")
    if executable is None:
        return StoreStatus(
            name="pass",
            available=False,
            backend="pass",
            detail="The pass executable is not installed or is not on PATH.",
            guidance="Install pass and initialize it with `pass init <gpg-id>`.",
        )
    store_dir = _password_store_dir()
    if not store_dir.is_dir() or not (store_dir / ".gpg-id").is_file():
        return StoreStatus(
            name="pass",
            available=False,
            backend=executable,
            detail=f"The password store at {store_dir} is not initialized.",
            guidance="Initialize it with `pass init <gpg-id>`.",
        )
    return StoreStatus(
        name="pass",
        available=True,
        backend=executable,
        detail=f"An initialized pass store is available at {store_dir}.",
        guidance="",
    )


def _pass_entry(account: str) -> str:
    encoded = base64.urlsafe_b64encode(account.encode("utf-8")).decode("ascii").rstrip("=")
    return f"ravenstash/{KEYRING_SERVICE}/{encoded}"


def _pass_environment() -> dict[str, str]:
    """Without a terminal, make GnuPG fail instead of showing a passphrase prompt."""
    environment = child_environment()
    if os_keyring.terminal_attached():
        return environment
    options = environment.get("PASSWORD_STORE_GPG_OPTS", "")
    environment["PASSWORD_STORE_GPG_OPTS"] = f"{options} --pinentry-mode=error".strip()
    return environment


def _run_pass(
    arguments: list[str], *, secret: str | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["pass", *arguments],
            input=secret,
            text=True,
            capture_output=True,
            check=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
            env=_pass_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StoreUnreachableError(f"pass could not be executed: {exc}") from exc


_PASS_LOCKED_MARKERS = ("decryption failed", "no secret key", "pinentry", "inappropriate ioctl")


def pass_get(account: str) -> str | None:
    result = _run_pass(["show", _pass_entry(account)])
    if result.returncode != 0:
        stderr = result.stderr.lower()
        if "not in the password store" in stderr:
            return None
        if any(marker in stderr for marker in _PASS_LOCKED_MARKERS):
            raise StoreLockedError(
                "pass could not decrypt the credential because the GnuPG key is not cached."
            )
        raise StoreError(result.stderr.strip() or "pass could not read the credential")
    return result.stdout.rstrip("\n")


def pass_set(account: str, secret: str) -> None:
    result = _run_pass(["insert", "--multiline", "--force", _pass_entry(account)], secret=secret)
    if result.returncode != 0:
        raise StoreError(result.stderr.strip() or "pass could not store the credential")


def pass_delete(account: str) -> None:
    result = _run_pass(["rm", "--force", _pass_entry(account)])
    if result.returncode != 0 and "not in the password store" not in result.stderr.lower():
        raise StoreError(result.stderr.strip() or "pass could not delete the credential")


# ── rvs vault ─────────────────────────────────────────────────────────────────


def vault_status() -> StoreStatus:
    if os.name == "nt":
        return StoreStatus(
            name="vault",
            available=False,
            backend="rvs vault",
            detail="The rvs vault is unavailable on Windows.",
            guidance="Use Windows Credential Manager through the OS keyring.",
        )
    if not vault.exists():
        return StoreStatus(
            name="vault",
            available=True,
            backend="rvs vault",
            detail="The rvs vault is not set up yet.",
            guidance="Run `rvs auth storage set vault` in a terminal to set it up.",
        )
    unlocked = vault.agent_running()
    return StoreStatus(
        name="vault",
        available=True,
        backend="rvs vault",
        detail=("The rvs vault is unlocked." if unlocked else "The rvs vault is locked."),
        guidance=("" if unlocked else "Run `rvs auth storage unlock` in a terminal."),
    )


def vault_get(account: str) -> str | None:
    try:
        return vault.get(account)
    except vault.VaultLockedError as exc:
        raise StoreLockedError(str(exc)) from exc
    except vault.VaultError as exc:
        raise StoreError(str(exc)) from exc


def vault_set(account: str, secret: str) -> None:
    try:
        vault.set(account, secret)
    except vault.VaultLockedError as exc:
        raise StoreLockedError(str(exc)) from exc
    except vault.VaultError as exc:
        raise StoreError(str(exc)) from exc


def vault_delete(account: str) -> None:
    try:
        vault.delete(account)
    except vault.VaultLockedError as exc:
        raise StoreLockedError(str(exc)) from exc
    except vault.VaultError as exc:
        raise StoreError(str(exc)) from exc


# ── credential file ───────────────────────────────────────────────────────────


def file_status() -> StoreStatus:
    if not file_store.supported():
        return StoreStatus(
            name="file",
            available=False,
            backend="rvs credential file",
            detail="The credential file is not used on Windows.",
            guidance="Use Windows Credential Manager through the OS keyring.",
        )
    return StoreStatus(
        name="file",
        available=True,
        backend="rvs credential file",
        detail=(
            f"Obfuscated file {file_store.path()}, readable only by your user. "
            "Obfuscation is not encryption."
        ),
        guidance="",
    )


def file_get(account: str) -> str | None:
    try:
        return file_store.get(account)
    except file_store.FileStoreError as exc:
        raise StoreError(str(exc)) from exc
    except OSError as exc:
        raise StoreError(f"Could not use the credential file: {exc}") from exc


def file_set(account: str, secret: str) -> None:
    try:
        file_store.set(account, secret)
    except file_store.FileStoreError as exc:
        raise StoreError(str(exc)) from exc
    except OSError as exc:
        raise StoreError(f"Could not use the credential file: {exc}") from exc


def file_delete(account: str) -> None:
    try:
        file_store.delete(account)
    except file_store.FileStoreError as exc:
        raise StoreError(str(exc)) from exc
    except OSError as exc:
        raise StoreError(f"Could not use the credential file: {exc}") from exc
