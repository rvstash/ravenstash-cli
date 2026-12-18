"""Which credential helpers git runs for a Git host, read from git's configuration.

git collects ``credential.helper`` and ``credential.<url>.helper`` entries in
configuration order (system, global, repository, then ``-c``): each entry adds
a helper, and an empty one clears those before it. It asks the helpers in that
order for a credential and gives every one of them a credential to store, so
a helper listed after ``git-credential-rvs`` could save the Git tokens it
mints. This module answers which helpers run for a Git host, using only the
standard library: `rvs auth setup-git` warns with it, and the Claude Code hook
advises with it.
"""

import os
import re
import subprocess
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..identity import GIT_CREDENTIAL_HELPER
from ..subprocesses import find_program
from .hostconfig import base_url_origin


def helper_value_pattern(name: str) -> str:
    """A pattern for the helper values that run the Git credential helper *name*.

    It matches *name* as a whole executable name: after the start, a path, a
    quote, ``!``, or a space, and before a quote, a space, or the end, with an
    optional ``.exe``. So ``git-credential-rvs`` never matches
    ``git-credential-rvs-insiders``. The text is also a POSIX extended regular
    expression, which `rvs auth setup-git` hands to `git config` as a value
    pattern.
    """
    if not re.fullmatch(r"[a-z0-9-]+", name):
        raise ValueError(f"unexpected Git credential helper name {name!r}")
    return rf"""(^|[/'"! ]){name}(\.exe)?('|"|$| )"""


# This channel's helper: git-credential-rvs, or git-credential-rvs-insiders.
HELPER_NAME = GIT_CREDENTIAL_HELPER
HELPER_VALUE_PATTERN = helper_value_pattern(HELPER_NAME)
_HELPER_VALUE = re.compile(HELPER_VALUE_PATTERN)
# git's own deadline would be far longer; the hook must never wait on it.
_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class HelperEntry:
    """One ``credential[.<url>].helper`` entry: where it is and what it runs."""

    scope: str
    origin: str
    key: str
    value: str

    @property
    def url(self) -> str | None:
        """The URL of a ``credential.<url>.helper`` key; ``None`` for ``credential.helper``."""
        middle = self.key[len("credential.") : -len(".helper")]
        return middle or None

    @property
    def location(self) -> str:
        return self.origin.removeprefix("file:") or self.scope

    @property
    def is_rvs(self) -> bool:
        """Whether this entry runs this channel's Git credential helper."""
        return _HELPER_VALUE.search(self.value) is not None


def parse_entries(listing: str) -> list[HelperEntry]:
    """Parse ``git config --null --show-scope --show-origin --get-regexp`` output."""
    fields = listing.split("\0")
    entries: list[HelperEntry] = []
    for index in range(0, len(fields) - 2, 3):
        scope, origin, pair = fields[index], fields[index + 1], fields[index + 2]
        key, _, value = pair.partition("\n")
        if key.lower().startswith("credential.") and key.lower().endswith(".helper"):
            entries.append(HelperEntry(scope, origin, key, value))
    return entries


def helper_entries(cwd: str | None = None) -> list[HelperEntry] | None:
    """Return every credential helper entry git sees from *cwd*; ``None`` without git."""
    git = find_program("git")
    if git is None:
        return None
    try:
        completed = subprocess.run(
            [
                git,
                "config",
                "--null",
                "--show-scope",
                "--show-origin",
                "--get-regexp",
                r"^credential\..*helper$",
            ],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=_TIMEOUT_SECONDS,
            env=dict(os.environ),
        )
    except OSError, subprocess.SubprocessError:
        return None
    # Status 1: no entry at all.
    if completed.returncode not in {0, 1}:
        return None
    return parse_entries(completed.stdout.decode("utf-8", "replace"))


def _host_matches(pattern: str, hostname: str) -> bool:
    """git's URL matching of host names: ``*`` stands for one whole DNS label."""
    wanted = pattern.split(".")
    labels = hostname.split(".")
    return len(wanted) == len(labels) and all(
        part == "*" or part == label for part, label in zip(wanted, labels, strict=True)
    )


def url_applies(url: str | None, base_url: str) -> bool:
    """Whether a ``credential.<url>`` entry can apply to Git repositories on *base_url*.

    The scheme, host (with git's ``*`` labels), and port must match; a path
    narrows an entry to some Git repositories of the host, so it still counts.
    """
    if url is None:
        return True
    target = urlsplit(base_url)
    try:
        parsed = urlsplit(url)
        port = parsed.port
        target_port = target.port
    except ValueError:
        return False
    if parsed.scheme.lower() != target.scheme.lower() or not parsed.hostname:
        return False
    defaults = {"https": 443, "http": 80}
    if (port or defaults.get(parsed.scheme.lower())) != (
        target_port or defaults.get(target.scheme.lower())
    ):
        return False
    return _host_matches(parsed.hostname.rstrip("."), (target.hostname or "").rstrip("."))


def effective_helpers(entries: list[HelperEntry], base_url: str) -> list[HelperEntry]:
    """The helpers git runs, in order, for a Git repository on *base_url*."""
    origin = base_url_origin(base_url) or base_url
    helpers: list[HelperEntry] = []
    for entry in entries:
        if not url_applies(entry.url, origin):
            continue
        if entry.value == "":
            helpers = []
        else:
            helpers.append(entry)
    return helpers


def rvs_helper_active(helpers: list[HelperEntry]) -> bool:
    return any(entry.is_rvs for entry in helpers)


def helpers_after_rvs(helpers: list[HelperEntry]) -> list[HelperEntry]:
    """Helpers that git also runs after ``git-credential-rvs``; they could store its tokens."""
    for index, entry in enumerate(helpers):
        if entry.is_rvs:
            return [later for later in helpers[index + 1 :] if not later.is_rvs]
    return []
