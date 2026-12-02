"""Obfuscated credential file: the fallback store where no OS keyring exists.

Credentials live in ``credentials.json``, encrypted with AES-256-GCM under a
random key kept next to it in ``credentials.key``. Both files are readable only
by the user. Anyone who can read one can read the other, so this is obfuscation,
not protection: it keeps stored tokens out of generic secret scanners, pastes,
and logs, and it detects a truncated or edited file.

Every read-modify-write holds an OS file lock, so processes refreshing
different profiles at the same time never lose each other's rotated tokens.

A legacy ``credentials.plaintext.json`` (written by earlier releases, and by
fixtures that seed a session directly) is converted under the same lock the
first time the store is used, and removed after a verified read.
"""

import base64
import json
import os
import stat
import tempfile
from pathlib import Path

from . import locks


_FORMAT_VERSION = 1
_LEGACY_FORMAT_VERSION = 1
_CIPHER = "aes-256-gcm"
_AAD = b"ravenstash-rvs-credential-file-v1"
_KEY_BYTES = 32
_NONCE_BYTES = 12


class FileStoreError(RuntimeError):
    """The credential file could not be used safely."""


def supported() -> bool:
    """Return whether this platform can use the file store.

    Windows builds do not bundle the cryptography library, and every Windows
    installation has Credential Manager.
    """
    return os.name != "nt"


def _directory() -> Path:
    from .. import config as cfg_mod

    return cfg_mod.CONFIG_DIR


def path() -> Path:
    return _directory() / "credentials.json"


def key_path() -> Path:
    return _directory() / "credentials.key"


def legacy_path() -> Path:
    return _directory() / "credentials.plaintext.json"


def _lock_path() -> Path:
    return _directory() / ".credentials.lock"


def exists() -> bool:
    """Return whether the store holds a file, without reading or decrypting it."""
    return path().is_file() or legacy_path().is_file()


def writable() -> bool:
    """Return whether the store's files can be replaced, without reading them."""
    directory = _directory()
    if not directory.is_dir():
        return os.access(directory.parent, os.W_OK)
    if not os.access(directory, os.W_OK):
        return False
    return all(
        os.access(candidate, os.W_OK) for candidate in (path(), key_path()) if candidate.exists()
    )


def get(account: str) -> str | None:
    _require_supported()
    if not writable():
        # A read-only home (for example a sandbox) can still read: every write
        # replaces the file atomically, so an unlocked read sees a whole file.
        return (_read() | read_legacy()).get(account)
    with locks.exclusive_lock(_lock_path()):
        return _load_converting().get(account)


def set(account: str, secret: str) -> None:
    _require_supported()
    with locks.exclusive_lock(_lock_path()):
        credentials = _load_converting()
        credentials[account] = secret
        _write(credentials)


def delete(account: str) -> None:
    if not supported() or not exists():
        # Nothing is stored, so nothing is created only to remove an entry.
        return
    with locks.exclusive_lock(_lock_path()):
        credentials = _load_converting()
        if credentials.pop(account, None) is not None:
            _write(credentials)


def convert_legacy() -> bool:
    """Convert a legacy plaintext file into the store; return whether one existed."""
    if not supported() or not legacy_path().is_file():
        return False
    with locks.exclusive_lock(_lock_path()):
        had_legacy = legacy_path().is_file()
        _load_converting()
    return had_legacy


def read_legacy() -> dict[str, str]:
    """Return the entries of a legacy plaintext file, or an empty mapping."""
    file_path = legacy_path()
    _validate_file(file_path, label="Legacy credential file")
    if not file_path.exists():
        return {}
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FileStoreError(f"Could not read {file_path}: {exc}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != _LEGACY_FORMAT_VERSION
        or not isinstance(payload.get("credentials"), dict)
    ):
        raise FileStoreError(f"{file_path} has an unsupported format.")
    credentials = payload["credentials"]
    if not all(
        isinstance(key, str) and isinstance(value, str) for key, value in credentials.items()
    ):
        raise FileStoreError(f"{file_path} contains invalid entries.")
    return dict(credentials)


def _require_supported() -> None:
    if not supported():
        raise FileStoreError(
            "The credential file is not available on Windows; rvs uses Credential Manager."
        )


def _load_converting() -> dict[str, str]:
    """Read the store, folding in a legacy plaintext file. Call with the lock held."""
    credentials = _read()
    if not legacy_path().is_file():
        return credentials
    # The legacy file exists only if it was written after the last conversion,
    # so its entries are the newer ones.
    merged = credentials | read_legacy()
    _write(merged)
    if _read() != merged:
        raise FileStoreError(f"Could not verify the conversion of {legacy_path()}.")
    legacy_path().unlink()
    return merged


def _validate_file(file_path: Path, *, label: str) -> None:
    try:
        metadata = file_path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise FileStoreError(f"{label} {file_path} must be a regular file.")
    getuid = getattr(os, "getuid", None)
    if getuid is not None and metadata.st_uid != getuid():
        raise FileStoreError(f"{label} {file_path} is not owned by the current user.")
    if os.name != "nt" and stat.S_IMODE(metadata.st_mode) & 0o077:
        raise FileStoreError(f"{label} {file_path} has unsafe permissions; expected mode 0600.")


def _unreadable(reason: str) -> FileStoreError:
    return FileStoreError(
        f"The credential file {path()} cannot be read: {reason}. Delete {path()} and "
        f"{key_path()}, then run `rvs auth login`; other profiles that use the file "
        "store must sign in again too."
    )


def _read_key(*, create: bool) -> bytes | None:
    file_path = key_path()
    _validate_file(file_path, label="Credential key file")
    if not file_path.exists():
        if not create:
            return None
        return _create_key()
    try:
        key = file_path.read_bytes()
    except OSError as exc:
        raise FileStoreError(f"Could not read {file_path}: {exc}") from exc
    if len(key) != _KEY_BYTES:
        raise _unreadable("its key file is damaged")
    return key


def _create_key() -> bytes:
    file_path = key_path()
    _ensure_directory()
    key = os.urandom(_KEY_BYTES)
    try:
        descriptor = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_key(create=False) or key
    except OSError as exc:
        raise FileStoreError(f"Could not create {file_path}: {exc}") from exc
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(key)
            stream.flush()
            os.fsync(stream.fileno())
        file_path.chmod(0o600)
    except OSError as exc:
        file_path.unlink(missing_ok=True)
        raise FileStoreError(f"Could not create {file_path}: {exc}") from exc
    return key


def _decode(payload: dict[str, object], field: str) -> bytes:
    value = payload.get(field)
    if not isinstance(value, str):
        raise _unreadable(f"its {field} field is missing")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as exc:
        raise _unreadable(f"its {field} field is damaged") from exc


def _read() -> dict[str, str]:
    from cryptography.exceptions import InvalidTag  # pyright: ignore[reportMissingImports]
    from cryptography.hazmat.primitives.ciphers.aead import (  # pyright: ignore[reportMissingImports]
        AESGCM,
    )

    file_path = path()
    _validate_file(file_path, label="Credential file")
    if not file_path.exists():
        return {}
    key = _read_key(create=False)
    if key is None:
        raise _unreadable(f"its key file {key_path()} is missing")
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FileStoreError(f"Could not read {file_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise _unreadable("it is not valid JSON") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != _FORMAT_VERSION
        or payload.get("cipher") != _CIPHER
    ):
        raise _unreadable("its format is not supported")
    nonce = _decode(payload, "nonce")
    ciphertext = _decode(payload, "ciphertext")
    if len(nonce) != _NONCE_BYTES:
        raise _unreadable("its nonce field is damaged")
    try:
        decoded = json.loads(AESGCM(key).decrypt(nonce, ciphertext, _AAD))
    except InvalidTag as exc:
        raise _unreadable("it was changed or truncated, or its key does not match") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _unreadable("its content is invalid") from exc
    credentials = decoded.get("credentials") if isinstance(decoded, dict) else None
    if not isinstance(credentials, dict) or not all(
        isinstance(account, str) and isinstance(secret, str)
        for account, secret in credentials.items()
    ):
        raise _unreadable("its content is invalid")
    return dict(credentials)


def _ensure_directory() -> None:
    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)


def _write(credentials: dict[str, str]) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import (  # pyright: ignore[reportMissingImports]
        AESGCM,
    )

    _ensure_directory()
    file_path = path()
    _validate_file(file_path, label="Credential file")
    key = _read_key(create=True)
    assert key is not None
    nonce = os.urandom(_NONCE_BYTES)
    cleartext = json.dumps(
        {"credentials": credentials}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    payload = {
        "version": _FORMAT_VERSION,
        "cipher": _CIPHER,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(AESGCM(key).encrypt(nonce, cleartext, _AAD)).decode("ascii"),
    }
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=file_path.parent,
            prefix=".credentials.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            if hasattr(os, "fchmod"):
                os.fchmod(temporary.fileno(), 0o600)
            json.dump(payload, temporary, sort_keys=True, separators=(",", ":"))
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, file_path)
        file_path.chmod(0o600)
    except OSError as exc:
        raise FileStoreError(f"Could not write {file_path}: {exc}") from exc
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
