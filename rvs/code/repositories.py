"""Git repository helpers shared by `rvs code` commands: clone URLs, cloning, waiting.

Clone URLs come from the server's Git repository object; rvs only swaps the
path for the stable ``in/cr_...`` or ``gn/cr_...`` form over SSH, which the SSH
server accepts as it does the name.
"""

import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from .. import output
from ..identity import COMMAND
from . import gitlocal
from .errors import INVALID_RESPONSE, CodeError, UsageError
from .fields import full_name
from .meta import minimum_git_version
from .selectors import stable_path


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from ..client import ApiClient


# Polling of background work (imports, fork copies): 2 seconds, growing to 15.
FIRST_POLL_SECONDS = 2.0
LAST_POLL_SECONDS = 15.0
_sleep = time.sleep
_clock = time.monotonic

_DURATION_RE = re.compile(r"^(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?$")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def check_name(name: str) -> str:
    """Refuse a Git repository name the server would refuse (exit 2)."""
    if not _NAME_RE.match(name) or name in {".", ".."}:
        raise UsageError(
            f'"{name}" is not a valid Git repository name.',
            hint="Use up to 100 letters, digits, '.', '-', or '_'.",
        )
    return name


def parse_duration(value: str, option: str = "--timeout") -> float:
    """Seconds of ``90``, ``90s``, ``30m``, ``1h``, or ``1h30m``."""
    text = value.strip()
    if text.isdigit():
        seconds = int(text)
    else:
        match = _DURATION_RE.match(text)
        if not text or match is None:
            raise UsageError(
                f'Invalid duration "{value}" for {option}.',
                hint="Use a value such as 90s, 30m, or 1h.",
            )
        seconds = (
            int(match.group("h") or 0) * 3600
            + int(match.group("m") or 0) * 60
            + int(match.group("s") or 0)
        )
    if seconds <= 0:
        raise UsageError(f"{option} must be longer than zero.")
    return float(seconds)


# ── Clone URLs ───────────────────────────────────────────────────────────────


def stable_ssh_url(repository: dict[str, Any]) -> str | None:
    """The SSH clone URL with the stable ``in|gn/cr_....git`` path, on the same host."""
    ssh = repository.get("clone_ssh_url")
    if not isinstance(ssh, str) or not ssh:
        return None
    stable = f"{stable_path(repository)}.git"
    if ssh.startswith("ssh://"):
        parts = urlsplit(ssh)
        return urlunsplit((parts.scheme, parts.netloc, f"/{stable}", "", ""))
    head, separator, _ = ssh.partition(":")
    return f"{head}:{stable}" if separator else None


def clone_url(repository: dict[str, Any], protocol: str, *, stable: bool = False) -> str:
    """The clone URL of *protocol* (``https`` or ``ssh``), by name or by stable path."""
    if protocol == "ssh":
        url = stable_ssh_url(repository) if stable else repository.get("clone_ssh_url")
        if not url:
            raise CodeError(
                f"{full_name(repository)} has no SSH clone URL on this server.",
                code="SshUnavailable",
                hint="Use --https.",
            )
        return str(url)
    url = repository.get("stable_url") if stable else repository.get("clone_https_url")
    if not url:
        raise CodeError(
            f"The server sent no HTTPS clone URL for {full_name(repository)}.",
            code=INVALID_RESPONSE,
        )
    return str(url)


def https_base(url: str) -> str | None:
    """``https://host[:port]`` of an HTTP(S) clone URL; ``None`` for SSH URLs."""
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        return None
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def protocol_of(url: str) -> str:
    return "https" if url.startswith(("https://", "http://")) else "ssh"


def advise_git_setup(url: str) -> None:
    """Before git talks to a Code host over HTTPS, advise `rvs auth setup-git` when needed."""
    base = https_base(url)
    if base is None or gitlocal.rvs_helper_configured(base):
        return
    output.note(
        f"Git does not sign in to {base} with {COMMAND} yet; run `{COMMAND} auth setup-git` for private "
        "Git repositories (public ones clone without it)."
    )


def warn_old_git(profile: str | None = None) -> None:
    minimum = minimum_git_version(profile)
    version = gitlocal.git_version()
    if minimum and version is not None and gitlocal.version_below(version, minimum):
        current = ".".join(str(part) for part in version)
        output.warn(f"git {current} is older than {minimum}, the oldest these Git hosts support.")


def clone(
    client: ApiClient,
    repository: dict[str, Any],
    *,
    protocol: str,
    stable: bool = False,
    directory: str | None = None,
    git_flags: list[str] | None = None,
    upstream_name: str | None = "upstream",
    parent: dict[str, Any] | None = None,
    profile: str | None = None,
) -> Path:
    """``git clone`` *repository*; a fork also gets its parent as *upstream_name*, as in gh.

    When git fails, rvs exits with git's status. *parent* is the fork's parent
    object when the caller already has it; otherwise it is read when readable.
    With *upstream_name* ``None`` no upstream remote is added (gh's ``--no-upstream``).
    """
    gitlocal.git_executable()
    warn_old_git(profile)
    url = clone_url(repository, protocol, stable=stable)
    if protocol == "https":
        advise_git_setup(url)
    # Named explicitly: a stable URL's last segment is the reference, not the name.
    target = directory or str(repository["name"])
    gitlocal.run_git_or_exit(["clone", *(git_flags or []), url, target])
    checkout = Path(target)
    if upstream_name is None:
        return checkout
    if parent is None:
        parent = readable_parent(client, repository)
    if parent is not None:
        parent_url = clone_url(parent, protocol, stable=stable)
        gitlocal.run_git(["remote", "add", upstream_name, parent_url], cwd=checkout)
        gitlocal.run_git_or_exit(["fetch", upstream_name], cwd=checkout)
    return checkout


# ``--json`` fields that ``resolve`` and listings leave out.
FORK_DETAIL_FIELDS = frozenset({"parent", "forkCount"})


def add_fork_details(
    client: ApiClient,
    repository: dict[str, Any],
    *,
    parent: bool = True,
    fork_count: bool = False,
) -> dict[str, Any]:
    """Complete *repository* with a fork's ``parent`` and with ``forks_count`` when asked.

    ``resolve`` and listings send them as ``null`` (older servers leave them
    out); only the Git repository's own route fills them. That route is read
    when a wanted value is missing or ``null``; afterwards both keys are
    present, ``None`` when the server sends neither.
    """
    from .client import repository_path

    needs_parent = parent and bool(repository.get("is_fork")) and repository.get("parent") is None
    needs_count = fork_count and repository.get("forks_count") is None
    if not (needs_parent or needs_count) or not repository.get("ref"):
        return repository
    full = client.get(repository_path(str(repository["ref"]))).json()
    for key in ("parent", "forks_count"):
        if repository.get(key) is None:
            repository[key] = full.get(key) if isinstance(full, dict) else None
    return repository


def add_fork_details_for(
    client: ApiClient, repository: dict[str, Any], names: Iterable[str]
) -> dict[str, Any]:
    """:func:`add_fork_details` for the ``--json`` fields *names*."""
    wanted = set(names)
    return add_fork_details(
        client, repository, parent="parent" in wanted, fork_count="forkCount" in wanted
    )


def readable_parent(client: ApiClient, repository: dict[str, Any]) -> dict[str, Any] | None:
    """The parent Git repository of a fork, when it still exists and the caller can read it."""
    from .client import repository_path

    add_fork_details(client, repository)
    parent = repository.get("parent")
    if not repository.get("is_fork") or not isinstance(parent, dict):
        return None
    if not parent.get("readable") or parent.get("deleted") or not parent.get("ref"):
        return None
    return client.get(repository_path(str(parent["ref"]))).json()


# ── Background work ──────────────────────────────────────────────────────────


def poll(
    read: Callable[[], dict[str, Any]],
    *,
    finished: Callable[[dict[str, Any]], bool],
    describe: Callable[[dict[str, Any]], str | None],
    timeout: float,
) -> dict[str, Any] | None:
    """Read *read* until *finished*, every 2 to 15 seconds; ``None`` after *timeout*.

    Each new description (the phase) is shown on stderr.
    """
    deadline = _clock() + timeout
    delay = FIRST_POLL_SECONDS
    shown: str | None = None
    while True:
        state = read()
        if finished(state):
            return state
        label = describe(state)
        if label and label != shown:
            output.note(label)
            shown = label
        remaining = deadline - _clock()
        if remaining <= 0:
            return None
        _sleep(min(delay, remaining))
        delay = min(delay * 1.5, LAST_POLL_SECONDS)


def format_duration(seconds: float) -> str:
    whole = int(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [
        f"{hours}h" if hours else "",
        f"{minutes}m" if minutes else "",
        f"{secs}s" if secs else "",
    ]
    return "".join(parts) or "0s"
