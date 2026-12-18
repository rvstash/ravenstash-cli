"""Local trust in ``rvs.toml`` links: which exact files this person agreed to use.

A link is trusted when its physical path and the SHA-256 of its bytes match an
entry, so any change to the file untrusts it, and a symbolic link can never
borrow another file's entry because links are refused before they are read.
Trust lives in ``<rvs home>/trusted-links.toml``, separate from the profile
configuration. A store that another user owns, or that group or others can
write, is ignored with a warning; a corrupt one counts as empty.
"""

import os
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..paths import rvs_home, rvs_path
from .errors import CANCELLED, LINK_NOT_TRUSTED, SecretsError


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .link import Link


STORE_FILE_NAME = "trusted-links.toml"
SCHEMA = 1
MAX_ENTRIES = 1_000
MAX_STORE_BYTES = 4 * 1_048_576
TRUST_LINK_ENV = "RVS_SECRETS_TRUST_LINK"

# How a link came to be used (`rvs secrets status --json`'s ``link.trust``).
STORE = "store"
ENVIRONMENT_VARIABLE = "environment_variable"
UNTRUSTED = "untrusted"


class TrustStoreError(Exception):
    """The trust store cannot be written; the message says why."""


@dataclass(frozen=True)
class TrustEntry:
    file: str
    sha256: str
    trusted_at: str
    profile: str | None = None
    account: str | None = None


def store_path() -> Path:
    return rvs_path(STORE_FILE_NAME)


def _unsafe(status: os.stat_result) -> str | None:
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:  # Windows ACLs are not modelled by POSIX mode bits.
        return None
    if status.st_uid != geteuid():
        return "it is owned by another user"
    if status.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "group or others can write it"
    return None


def _store_problem() -> str | None:
    """Return why the store must be ignored, or ``None`` when it can be used."""
    home = rvs_home()
    try:
        directory = os.stat(home)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{home} cannot be read ({exc.strerror or type(exc).__name__})"
    if problem := _unsafe(directory):
        return f"{home}: {problem}"
    path = store_path()
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{path} cannot be read ({exc.strerror or type(exc).__name__})"
    if not stat.S_ISREG(status.st_mode):
        return f"{path} is not a regular file"
    if problem := _unsafe(status):
        return f"{path}: {problem}"
    return None


_warned = False


def _warn_once(problem: str) -> None:
    global _warned
    if _warned:
        return
    _warned = True
    from .. import output

    output.warn(f"Ignoring the trusted links of rvs secrets: {problem}.")


def reset_process_state() -> None:
    """Forget the one-warning state (tests run many commands in one process)."""
    global _warned
    _warned = False


def _entry(item: object) -> TrustEntry | None:
    if not isinstance(item, dict):
        return None
    file = item.get("file")
    digest = item.get("sha256")
    trusted_at = item.get("trusted_at")
    if not (isinstance(file, str) and isinstance(digest, str) and isinstance(trusted_at, str)):
        return None
    profile = item.get("profile")
    account = item.get("account")
    return TrustEntry(
        file=file,
        sha256=digest,
        trusted_at=trusted_at,
        profile=profile if isinstance(profile, str) and profile else None,
        account=account if isinstance(account, str) and account else None,
    )


def _read_entries() -> list[TrustEntry]:
    path = store_path()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return []
    except OSError:
        return []
    try:
        data = os.read(descriptor, MAX_STORE_BYTES + 1)
    except OSError:
        return []
    finally:
        os.close(descriptor)
    if len(data) > MAX_STORE_BYTES:
        return []
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return []
    if document.get("schema") != SCHEMA or not isinstance(document.get("link"), list):
        return []
    return [entry for item in document["link"] if (entry := _entry(item)) is not None]


def load() -> list[TrustEntry]:
    """Return the trust entries, or none when the store is unsafe (with one warning)."""
    if problem := _store_problem():
        _warn_once(problem)
        return []
    return _read_entries()


def lookup(link: Link) -> TrustEntry | None:
    """Return the entry that trusts *link*: same physical path and same SHA-256."""
    file = str(link.file)
    for entry in reversed(load()):
        if entry.file == file and entry.sha256 == link.sha256:
            return entry
    return None


def _render(entries: list[TrustEntry]) -> bytes:
    import tomli_w

    items: list[dict[str, str]] = []
    for entry in entries:
        item = {"file": entry.file, "sha256": entry.sha256, "trusted_at": entry.trusted_at}
        if entry.profile:
            item["profile"] = entry.profile
        if entry.account:
            item["account"] = entry.account
        items.append(item)
    return tomli_w.dumps({"schema": SCHEMA, "link": items}).encode("utf-8")


def _write(entries: list[TrustEntry]) -> None:
    if problem := _store_problem():
        raise TrustStoreError(problem)
    home = rvs_home()
    try:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=home, prefix=f".{STORE_FILE_NAME}.")
    except OSError as exc:
        raise TrustStoreError(f"{home}: {exc.strerror or type(exc).__name__}") from None
    try:
        with os.fdopen(descriptor, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(_render(entries))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, store_path())
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise TrustStoreError(f"{store_path()}: {exc.strerror or type(exc).__name__}") from None


def record(link: Link, *, profile: str | None, account: str | None) -> TrustEntry:
    """Trust *link* as it is now, replacing any earlier entry for the same file.

    At most 1,000 entries are kept; the oldest are evicted first.
    """
    entry = TrustEntry(
        file=str(link.file),
        sha256=link.sha256,
        trusted_at=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        profile=profile,
        account=account,
    )
    if problem := _store_problem():
        raise TrustStoreError(problem)
    kept = [item for item in _read_entries() if item.file != entry.file]
    kept.sort(key=lambda item: item.trusted_at)
    entries = [*kept, entry][-MAX_ENTRIES:]
    _write(entries)
    return entry


def forget(file: Path) -> bool:
    """Drop every entry for *file*; return whether one existed."""
    name = str(file)
    entries = _read_entries()
    kept = [item for item in entries if item.file != name]
    if len(kept) == len(entries):
        return False
    _write(kept)
    return True


def not_trusted(link: Link) -> SecretsError:
    return SecretsError(
        f"rvs.toml in {link.directory} is not trusted. Check its [secrets] table, then run "
        "rvs secrets init --trust. In CI, pass --project and --env, or set "
        f"{TRUST_LINK_ENV}=1 for the job.",
        code=LINK_NOT_TRUSTED,
    )


def require_trust(
    link: Link,
    *,
    interactive: bool,
    can_record: bool,
    describe: Callable[[], tuple[str, str | None]],
    confirm: Callable[[str], bool],
    profile: str | None,
) -> tuple[str, TrustEntry | None]:
    """Accept *link* only if this person trusted it; return how, and the entry.

    ``RVS_SECRETS_TRUST_LINK=1`` (exactly ``1``) skips the check with a warning
    on every use. On a terminal, *describe* resolves the link with the API and
    returns the text to show and the account it acts for; the person is then
    asked. Otherwise the command stops with ``LinkNotTrusted``. Neither an
    access token nor a CI workload session implies trust.
    """
    from .. import output

    entry = lookup(link)
    if entry is not None:
        return STORE, entry
    value = os.environ.get(TRUST_LINK_ENV)
    if value == "1":
        output.warn(
            f"Using rvs.toml in {link.directory} without a trust check ({TRUST_LINK_ENV}=1)."
        )
        return ENVIRONMENT_VARIABLE, None
    if value is not None:
        output.warn(f"{TRUST_LINK_ENV} is ignored: only the value 1 skips the trust check.")
    if not (interactive and can_record):
        raise not_trusted(link)
    summary, account = describe()
    if not confirm(f"{summary}\nTrust this file for `rvs secrets` commands?"):
        raise SecretsError("Cancelled.", code=CANCELLED)
    try:
        return STORE, record(link, profile=profile, account=account)
    except TrustStoreError as exc:
        output.warn(f"Using rvs.toml this time only: could not record trust ({exc}).")
        return STORE, None


__all__ = [
    "ENVIRONMENT_VARIABLE",
    "STORE",
    "TRUST_LINK_ENV",
    "UNTRUSTED",
    "TrustEntry",
    "TrustStoreError",
    "forget",
    "load",
    "lookup",
    "not_trusted",
    "record",
    "require_trust",
    "reset_process_state",
    "store_path",
]
