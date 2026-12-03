"""Bounded access to the OS keyring.

On Linux the keyring is the Secret Service on the D-Bus session bus. Every call
there has a 3-second limit, and the first call that runs out disables the
keyring for the rest of the process. A locked collection is unlocked, once per
process, only from a terminal on the desktop, because unlocking shows a desktop
dialog; otherwise, or when that dialog fails or is dismissed, the call fails
with :class:`~rvs.auth.stores.StoreLockedError`.

macOS Keychain and Windows Credential Manager calls are not bounded: macOS may
show an "allow access" dialog that must not be cut off. A Keychain entry trusts
only the build of rvs that wrote it, so after an update macOS asks again. Each
Keychain call first runs without that dialog; without a terminal, a call that
needs it fails with :class:`~rvs.auth.stores.StoreLockedError` instead of
waiting for a click that may never come.
"""

import os
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


CALL_TIMEOUT_SECONDS = 3.0
# Writing a token the server already rotated: losing it ends the session.
PATIENT_TIMEOUT_SECONDS = 30.0
# Unlocking in a terminal waits for the user to answer the desktop dialog.
UNLOCK_TIMEOUT_SECONDS = 120.0
_SECRET_SERVICE_BACKENDS = {"keyring.backends.SecretService", "keyring.backends.libsecret"}

Presence = Literal["available", "locked", "absent", "failed"]


class KeyringUnreachableError(RuntimeError):
    """The keyring did not answer, or answered with an error."""


class KeyringLockedError(RuntimeError):
    """The keyring is locked and cannot be unlocked now."""


@dataclass(frozen=True)
class Probe:
    presence: Presence
    backend: str
    detail: str


_disabled_reason: str | None = None
_unlocked_checked = False
# Why the one unlock attempt of this process failed; later calls reuse it.
_unlock_failure: str | None = None


def reset() -> None:
    """Forget per-process keyring state (used between tests)."""
    global _disabled_reason, _unlocked_checked, _unlock_failure, _macos_note_shown
    _disabled_reason = None
    _unlocked_checked = False
    _unlock_failure = None
    _macos_note_shown = False


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_wsl() -> bool:
    if not is_linux():
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8")
    except OSError:
        return False
    return "microsoft" in release.lower()


def terminal_attached() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def can_prompt_unlock() -> bool:
    """Return whether a keyring unlock dialog can reach the user now.

    It needs a terminal (a person is there) and, on Linux, a graphical session:
    over SSH without one the dialog would appear on nobody's screen.
    """
    if not terminal_attached():
        return False
    if not is_linux():
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_patient = False


@contextmanager
def patient() -> Iterator[None]:
    """Allow keyring calls in the block up to 30 seconds instead of 3."""
    global _patient
    previous, _patient = _patient, True
    try:
        yield
    finally:
        _patient = previous


def _session_bus_configured() -> bool:
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return True
    getuid = getattr(os, "getuid", None)
    return getuid is not None and Path(f"/run/user/{getuid()}/bus").exists()


def bounded[T](call: Callable[[], T], *, what: str, timeout: float | None = None) -> T:
    """Run *call*, limited to *timeout* seconds (default 3) on Linux."""
    global _disabled_reason
    if not is_linux():
        return call()
    if timeout is None:
        timeout = PATIENT_TIMEOUT_SECONDS if _patient else CALL_TIMEOUT_SECONDS
    if _disabled_reason is not None:
        raise KeyringUnreachableError(_disabled_reason)
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # Reported to the caller's thread.
            outcome["error"] = exc

    worker = threading.Thread(target=run, name="rvs-keyring", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        _disabled_reason = (
            f"The Secret Service did not answer {what} within {timeout:g} seconds; "
            "rvs stops using the keyring for the rest of this command."
        )
        raise KeyringUnreachableError(_disabled_reason)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _backend() -> Any:
    import keyring

    return keyring.get_keyring()


def _backend_name(backend: Any) -> str:
    return f"{type(backend).__module__}.{type(backend).__name__}"


def _uses_secret_service(backend: Any) -> bool:
    backends = getattr(backend, "backends", None)
    members = list(backends) if backends is not None else [backend]
    return any(type(member).__module__ in _SECRET_SERVICE_BACKENDS for member in members)


def _secret_service_locked() -> bool:
    """Read the default collection's ``Locked`` property without unlocking it."""
    import secretstorage  # pyright: ignore[reportMissingImports]
    from secretstorage.exceptions import (  # pyright: ignore[reportMissingImports]
        ItemNotFoundException,
    )

    connection = secretstorage.dbus_init()
    try:
        try:
            # Collection() reads the default alias; get_default_collection()
            # would create a missing one, which shows a desktop dialog.
            collection = secretstorage.Collection(connection)
        except ItemNotFoundException:
            # Creating the default collection needs the user, like an unlock.
            return True
        return bool(collection.is_locked())
    finally:
        connection.close()


def backend_available() -> bool:
    """Return whether a recommended keyring backend is installed (no unlock check)."""
    try:
        return bounded(lambda: _backend().priority >= 1, what="the backend check")
    except Exception:
        return False


def probe(*, for_auto: bool) -> Probe:
    """Describe the keyring without reading a secret or unlocking anything.

    ``for_auto`` applies the automatic-selection rules: WSL never probes the
    Secret Service. An explicitly chosen or already pinned keyring is probed
    on WSL too.
    """
    if is_linux() and for_auto and is_wsl():
        return Probe("absent", "none", "WSL: rvs does not use the Secret Service automatically.")
    if is_linux() and not _session_bus_configured():
        return Probe("absent", "none", "No D-Bus session bus is available.")
    try:
        backend = bounded(_backend, what="the backend check")
        priority = bounded(lambda: backend.priority, what="the backend check")
    except KeyringUnreachableError as exc:
        return Probe("failed", "unknown", str(exc))
    except Exception as exc:
        return Probe("failed", "unknown", str(exc) or type(exc).__name__)
    name = _backend_name(backend)
    if priority < 1:
        return Probe("absent", name, "No OS keyring backend is available.")
    if is_linux() and _uses_secret_service(backend):
        try:
            locked = bounded(_secret_service_locked, what="the lock check")
        except KeyringUnreachableError as exc:
            return Probe("failed", name, str(exc))
        except Exception as exc:
            return Probe("failed", name, str(exc) or type(exc).__name__)
        if locked:
            return Probe("locked", name, "The Secret Service keyring is locked.")
    return Probe("available", name, "The OS keyring is available.")


def _unlock_secret_service() -> bool:
    """Ask the Secret Service to unlock the default collection; return whether it is."""
    import secretstorage  # pyright: ignore[reportMissingImports]

    connection = secretstorage.dbus_init()
    try:
        collection = secretstorage.Collection(connection)
        dismissed = collection.unlock()
        return not dismissed and not collection.is_locked()
    finally:
        connection.close()


def _describe(exc: BaseException) -> str:
    """Return a D-Bus error's message without jeepney's ``[name] (args,)`` wrapping."""
    data = getattr(exc, "data", None)
    if isinstance(data, tuple) and data and isinstance(data[0], str) and data[0]:
        return data[0]
    return str(exc) or type(exc).__name__


def _ensure_unlocked(what: str) -> None:
    """Unlock a locked Secret Service once, through its desktop dialog, or refuse.

    Without a terminal on the desktop the keyring is never unlocked. A dialog
    that fails or is dismissed is not shown again in the same process.
    """
    global _unlocked_checked, _unlock_failure
    if not is_linux() or _unlocked_checked:
        return
    if _unlock_failure is not None:
        raise KeyringLockedError(_unlock_failure)
    backend = bounded(_backend, what=what)
    if not _uses_secret_service(backend):
        _unlocked_checked = True
        return
    if bounded(_secret_service_locked, what="the lock check"):
        if not can_prompt_unlock():
            # The state error that reports this adds how to unlock it.
            raise KeyringLockedError("Your keyring is locked.")
        from .. import output

        output.note("Your keyring is locked; unlock it in the desktop dialog to continue.")
        try:
            unlocked = bounded(
                _unlock_secret_service, what="the unlock", timeout=UNLOCK_TIMEOUT_SECONDS
            )
        except KeyringUnreachableError:
            raise
        except Exception as exc:
            _unlock_failure = (
                f"Your keyring is still locked: its unlock dialog failed ({_describe(exc)})"
            )
            raise KeyringLockedError(_unlock_failure) from exc
        if not unlocked:
            _unlock_failure = "Your keyring is still locked: its unlock dialog was dismissed"
            raise KeyringLockedError(_unlock_failure)
    _unlocked_checked = True


def is_macos() -> bool:
    return sys.platform == "darwin"


# Security framework status codes. With dialogs forbidden, an entry that needs the
# user's approval fails with either of the first two, depending on the macOS release.
_INTERACTION_NOT_ALLOWED = -25308
_AUTH_FAILED = -25293
_NEEDS_APPROVAL = {_INTERACTION_NOT_ALLOWED, _AUTH_FAILED}
_USER_CANCELED = -128
MACOS_APPROVAL_NEEDED = (
    "macOS needs your approval before this version of rvs can use its Keychain entries"
)
_macos_note_shown = False


def _set_user_interaction(allowed: bool) -> bool:
    """Allow or forbid Keychain dialogs in this process; return whether that worked."""
    import ctypes

    try:
        security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        function = security.SecKeychainSetUserInteractionAllowed
    except OSError, AttributeError:
        return False
    function.argtypes = [ctypes.c_ubyte]
    function.restype = ctypes.c_int32
    return function(1 if allowed else 0) == 0


def _security_status(exc: BaseException) -> int | None:
    """Return the Security framework status behind a keyring error, if there is one."""
    current: BaseException | None = exc
    while current is not None:
        args = getattr(current, "args", ())
        if args and isinstance(args[0], int):
            return args[0]
        current = current.__cause__ or current.__context__
    return None


def _macos_call[T](call: Callable[[], T]) -> T:
    """Run a Keychain call, asking for access only from a terminal."""
    global _macos_note_shown
    if not is_macos() or not _set_user_interaction(False):
        return call()
    try:
        return call()
    except Exception as exc:
        if _security_status(exc) not in _NEEDS_APPROVAL:
            raise
        needs_approval = exc
    finally:
        _set_user_interaction(True)
    if not terminal_attached():
        raise KeyringLockedError(MACOS_APPROVAL_NEEDED) from needs_approval
    if not _macos_note_shown:
        from .. import output

        output.note(
            "macOS asks whether this version of rvs may use its Keychain entries; choose "
            "Always Allow."
        )
        _macos_note_shown = True
    try:
        return call()
    except Exception as exc:
        if _security_status(exc) == _USER_CANCELED:
            raise KeyringLockedError(
                "You did not allow this version of rvs to use its Keychain entries"
            ) from exc
        raise


def get_password(service: str, account: str) -> str | None:
    import keyring

    _ensure_unlocked("a read")
    return bounded(
        lambda: _macos_call(lambda: keyring.get_password(service, account)), what="a read"
    )


def set_password(service: str, account: str, secret: str) -> None:
    import keyring

    _ensure_unlocked("a write")
    bounded(
        lambda: _macos_call(lambda: keyring.set_password(service, account, secret)),
        what="a write",
    )


def delete_password(service: str, account: str) -> None:
    import keyring

    _ensure_unlocked("a delete")

    def delete() -> None:
        if keyring.get_password(service, account) is None:
            return
        keyring.delete_password(service, account)

    bounded(lambda: _macos_call(delete), what="a delete")
