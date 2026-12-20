"""``git-credential-rvs``: git's credential helper for the Ravenstash Git hosts.

git runs ``git-credential-rvs [--profile NAME] get|store|erase`` (configured by
`rvs auth setup-git`) and writes ``key=value`` lines on stdin. For ``get`` on
one of the profile's Git hosts, the helper mints a short-lived Git token for
the Git repository that git's ``host`` and ``path`` name, and answers
``username``, ``password``, and ``password_expiry_utc``. The token is written
only to git: never to a file, a cache, the OS keyring, or the rvs credential
store, so ``store`` and ``erase`` have nothing to do.

A web address of a Git repository (below one of the ``web_git_bases`` that
``GET /v0/code/meta`` lists, such as ``https://app.ravenstash.com/code/in``)
is answered the same way: Git LFS sends its requests there when the remote is
a web address, and asks for that address's credential.

Everything else takes the fast path, which imports only the standard
library: ``store``, ``erase``, an operation git may add later, a protocol
other than HTTP(S), and a host that is not a Git host of the profile and an
address that is not below one of its web address bases. It
reads stdin, prints nothing, and exits 0. Every failure of ``get`` prints one
line on stderr, starting with "Ravenstash: ", and answers ``quit=1``, so git
neither prompts nor asks another helper.

One host that is not a Git host of the profile is such a failure: when the
profile has not discovered its Git hosts (`rvs auth login` does) and git's
configuration runs this helper for that host by name, as
`rvs auth setup-git` writes it, the helper says so instead of leaving git to
fail with "could not read Username". A helper configured for every host
stays silent for other hosts.
"""

import sys
from typing import IO

from ..identity import COMMAND, GIT_CREDENTIAL_HELPER
from . import hostconfig


USAGE = f"usage: {GIT_CREDENTIAL_HELPER} [--profile NAME] get|store|erase"
HELP = f"""{USAGE}

The Git credential helper of {COMMAND}. `{COMMAND} auth setup-git` configures git to run it
for the Ravenstash Git hosts; git runs it, people do not. For `get`, it prints a
short-lived Git token on stdout and stores nothing.
"""
PREFIX = "Ravenstash: "

Request = dict[str, list[str]]


class _UsageError(Exception):
    pass


def parse_arguments(arguments: list[str]) -> tuple[str | None, str]:
    """Return the profile and the operation: ``[--profile NAME] OPERATION``."""
    profile: str | None = None
    operation: str | None = None
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--profile" and index + 1 < len(arguments):
            profile = arguments[index + 1]
            index += 2
        elif argument.startswith("--profile="):
            profile = argument.split("=", 1)[1]
            index += 1
        elif operation is None and argument and not argument.startswith("-"):
            operation = argument
            index += 1
        else:
            raise _UsageError
        if profile == "":
            raise _UsageError
    if operation is None:
        raise _UsageError
    return profile, operation


def read_request(stream: IO[bytes]) -> Request:
    """Read git's ``key=value`` lines up to a blank line or the end of input."""
    request: Request = {}
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            break
        key, separator, value = line.partition("=")
        if separator:
            request.setdefault(key, []).append(value)
    return request


def first(request: Request, key: str) -> str | None:
    values = request.get(key)
    return values[0] if values else None


def fail(line: str, stdout: IO[str], stderr: IO[str]) -> int:
    """Report a failure as git expects: one stderr line, and ``quit=1`` on stdout."""
    stderr.write(f"{PREFIX}{' '.join(line.split())}\n")
    stdout.write("quit=1\n")
    stdout.flush()
    return 1


def no_git_hosts_line(profile: str, is_default: bool, host: str) -> str:
    """Why a profile that has not discovered its Git hosts cannot sign in to *host*."""
    suffix = "" if is_default else f" --profile {profile}"
    return (
        f"profile {profile} has no Code Git hosts yet, so it cannot sign in to {host}; "
        f"run `{COMMAND} auth login{suffix}` to discover them"
    )


def configured_for(origin: str) -> bool:
    """Whether git runs this channel's helper for *origin* by name (``credential.<url>``).

    When git's configuration cannot be read (no ``git`` on PATH, or it fails),
    say no and stay silent: git, which runs helpers with its own directory on
    PATH, is then not the caller, and a host that is not a Git host of the
    profile keeps the fast path's empty answer.
    """
    from . import credential_config

    entries = credential_config.helper_entries()
    if entries is None:
        return False
    helpers = credential_config.effective_helpers(entries, origin)
    return any(entry.is_rvs and entry.url is not None for entry in helpers)


def _stdin_is_terminal() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def main() -> None:
    arguments = sys.argv[1:]
    if arguments in (["-h"], ["--help"]):
        sys.stdout.write(HELP)
        return
    try:
        profile, operation = parse_arguments(arguments)
    except _UsageError:
        if not _stdin_is_terminal():
            read_request(sys.stdin.buffer)
        raise SystemExit(fail(USAGE, sys.stdout, sys.stderr)) from None
    request = read_request(sys.stdin.buffer)
    if operation != "get":
        # Nothing is ever stored, so there is nothing to store or erase.
        return
    protocol = first(request, "protocol") or ""
    host = first(request, "host") or ""
    target = hostconfig.origin(protocol, host)
    if target is None:
        return
    known = hostconfig.git_host_origins(profile)
    if (
        known is not None
        and target not in known
        and not hostconfig.is_web_git_address(
            target, first(request, "path"), hostconfig.web_git_bases(profile)
        )
    ):
        # A profile without discovered Git hosts uses the production ones.
        undiscovered = (
            hostconfig.undiscovered_profile(profile)
            if known == hostconfig.DEFAULT_GIT_HOSTS
            else None
        )
        if undiscovered is not None and configured_for(target):
            raise SystemExit(fail(no_git_hosts_line(*undiscovered, host), sys.stdout, sys.stderr))
        return
    # Only now load the API client; a configuration the fast path could not read
    # is reported there.
    from .git_credential import answer

    status = answer(request, profile=profile, stdout=sys.stdout, stderr=sys.stderr)
    if status:
        raise SystemExit(status)


if __name__ == "__main__":
    main()
