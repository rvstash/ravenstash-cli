"""`rvs auth setup-git`: make git ask ``git-credential-rvs`` for the Git hosts.

For each Git host of the profile (a ``scheme://host[:port]`` base URL from
``GET /v0/code/meta``), it writes exactly three entries in the global git
configuration::

    [credential "https://git.rvsta.sh"]
        helper =
        helper = !'/home/ann/.local/bin/git-credential-rvs'
        useHttpPath = true

The empty helper clears helpers configured earlier (Git Credential Manager,
``osxkeychain``, ``libsecret``, ``store``), so they never see a Git token; the
helper runs the launcher installed next to the running rvs, with
``--profile NAME`` for a profile other than the default one; ``useHttpPath``
makes git send the Git repository's path. A rerun replaces exactly these
entries and ``--unset`` removes exactly them: other keys stay as they are.
Nothing here needs a sign-in.

Without ``--host``, it writes the same three entries for each web address
base the profile discovered (``web_git_bases``, such as
``https://app.ravenstash.com/code``), leaving out a base that a shorter one of
the same origin covers: Git LFS asks for the remote's own credential when the
remote is a web address.
"""

import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import typer

from .. import config as cfg_mod
from .. import output
from ..identity import COMMAND
from ..subprocesses import find_program
from . import credential_config, gitlocal, meta
from .errors import GIT_FAILED, CodeError, UsageError
from .fields import print_json
from .hostconfig import display_hosts, matching_host, netloc


if TYPE_CHECKING:
    from collections.abc import Sequence


HELPER_NAME = credential_config.HELPER_NAME
UNKNOWN_GIT_HOST = "UnknownGitHost"
TEMPORARY_INSTALLATION = "TemporaryInstallation"
CREDENTIAL_HELPER_NOT_FOUND = "CredentialHelperNotFound"
INSTALL_HINT = (
    f"Install {COMMAND} (https://docs.ravenstash.com/cli/overview/), then run "
    f"`{COMMAND} auth setup-git` with the installed {COMMAND}."
)
# The values `rvs auth setup-git` writes: the empty helper and this channel's
# helper, never another channel's.
_OWN_HELPERS = rf"^$|{credential_config.HELPER_VALUE_PATTERN}"
_HTTP_PATH_VALUE = "true"
# Profile names that need no quoting in the shell snippet git runs.
_PLAIN_ARGUMENT = re.compile(r"[A-Za-z0-9._@%+=:,/-]+")
# uv keeps `uvx` environments in its cache, under these buckets.
_UV_CACHE_BUCKET = re.compile(r"(archive|builds|environments)-v\d+")
_CACHE_DIRECTORY_NAMES = {".cache", "cache", "caches"}


# ── The helper entry ─────────────────────────────────────────────────────────


def shell_quote(text: str) -> str:
    """Quote *text* for the POSIX shell that git (also Git for Windows) runs ``!`` helpers in."""
    return "'" + text.replace("'", "'\\''") + "'"


def helper_command(launcher: str, profile: str | None, *, windows: bool | None = None) -> str:
    """The ``credential.<url>.helper`` value that runs *launcher*.

    On Windows the path is written with forward slashes, which Git for
    Windows' shell reads as they are; backslashes would be escapes.
    """
    windows = os.name == "nt" if windows is None else windows
    path = PureWindowsPath(launcher).as_posix() if windows else launcher
    command = f"!{shell_quote(path)}"
    if profile is not None:
        argument = profile if _PLAIN_ARGUMENT.fullmatch(profile) else shell_quote(profile)
        command += f" --profile {argument}"
    return command


# ── Where the launcher is ────────────────────────────────────────────────────


def running_program() -> str | None:
    """The absolute path of the running rvs launcher, with symlinks not resolved.

    A bare ``argv[0]`` (the shell found rvs on ``PATH``) is looked up on
    ``PATH`` again. Package upgrades replace what a symlink such as
    ``/usr/bin/rvs`` points to, not the symlink, so its directory stays valid.
    """
    argv0 = sys.argv[0] if sys.argv else ""
    candidate: str | None = None
    if argv0 and os.path.basename(argv0) != argv0:
        candidate = os.path.abspath(argv0)
    elif argv0:
        candidate = find_program(argv0)
    if candidate is not None and os.path.isfile(candidate):
        return candidate
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable)
    return None


def _launcher_name(windows: bool) -> str:
    return f"{HELPER_NAME}.exe" if windows else HELPER_NAME


def launcher_candidates(program: str | None, *, windows: bool | None = None) -> list[str]:
    """Where ``git-credential-rvs`` may be: next to rvs, else next to its Python."""
    windows = os.name == "nt" if windows is None else windows
    name = _launcher_name(windows)
    directories: list[str] = []
    if program is not None:
        directories.append(os.path.dirname(program))
    if not getattr(sys, "frozen", False):
        # `python -m rvs` in a virtual environment: the launchers are in its scripts directory.
        directories.append(os.path.dirname(os.path.abspath(sys.executable)))
    return [os.path.join(directory, name) for directory in dict.fromkeys(directories)]


def _temporary_directories() -> list[str]:
    return [tempfile.gettempdir()]


def _inside(path: str, directory: str) -> bool:
    try:
        resolved = os.path.normcase(os.path.realpath(path))
        root = os.path.normcase(os.path.realpath(directory))
        return os.path.commonpath([resolved, root]) == root
    except ValueError:  # Different drives on Windows.
        return False


def temporary_location(path: str) -> str | None:
    """Name the temporary environment *path* is in (`uvx`, `pipx run`), or ``None``.

    Such environments are removed or replaced at any time, and git would then
    fail to start the helper.
    """
    pure = PureWindowsPath(path) if os.name == "nt" else PurePosixPath(path)
    parts = [part.lower() for part in pure.parts]
    uv_cache = os.environ.get("UV_CACHE_DIR")
    if uv_cache and _inside(path, uv_cache):
        return "uvx"
    if "uv" in parts:
        after_uv = parts[parts.index("uv") + 1 :]
        if any(_UV_CACHE_BUCKET.fullmatch(part) for part in after_uv):
            return "uvx"
    if "pipx" in parts and _CACHE_DIRECTORY_NAMES.intersection(parts):
        return "pipx run"
    for directory in _temporary_directories():
        if _inside(path, directory):
            return "a temporary directory"
    return None


def installed_launcher(*, windows: bool | None = None) -> str:
    """Return the path of the installed ``git-credential-rvs``, or fail with a hint."""
    program = running_program()
    candidates = launcher_candidates(program, windows=windows)
    for candidate in candidates:
        if not os.path.isfile(candidate):
            continue
        where = temporary_location(candidate)
        if where is not None:
            raise CodeError(
                f"{COMMAND} runs from {where} ({os.path.dirname(candidate)}), which can be removed "
                f"at any time; git could then no longer start {HELPER_NAME}.",
                code=TEMPORARY_INSTALLATION,
                hint=INSTALL_HINT,
                details={"path": candidate},
            )
        return candidate
    location = os.path.dirname(candidates[0]) if candidates else f"the {COMMAND} directory"
    raise CodeError(
        f"{HELPER_NAME} is not installed next to {COMMAND} in {location}.",
        code=CREDENTIAL_HELPER_NOT_FOUND,
        hint=f"Reinstall {COMMAND}, or update it with `{COMMAND} update --apply`; {INSTALL_HINT}",
    )


# ── Hosts ────────────────────────────────────────────────────────────────────


def select_hosts(requested: Sequence[str], base_urls: Sequence[str], profile: str) -> list[str]:
    """The Git hosts to configure: all of the profile's, or the ``--host`` ones among them."""
    if not requested:
        return list(base_urls)
    selected: list[str] = []
    for value in requested:
        match = matching_host(value, base_urls)
        if match is None:
            raise UsageError(
                f"{value} is not a Git host of profile '{profile}'.",
                code=UNKNOWN_GIT_HOST,
                hint=f"Its Git hosts are {display_hosts(base_urls)}.",
                details={"host": value, "git_hosts": list(base_urls)},
            )
        if match not in selected:
            selected.append(match)
    return selected


def web_credential_bases(bases: Sequence[str]) -> list[str]:
    """The web address bases to configure: each one that no other base of its origin covers.

    git applies ``credential.https://host/code`` to every address below
    ``/code``, so ``https://host/code/in`` needs no entries of its own.
    """
    parsed = [(url, urlsplit(url)) for url in dict.fromkeys(bases)]
    selected: list[str] = []
    for url, parts in parsed:
        path = parts.path.rstrip("/")
        covered = any(
            other != url
            and (other_parts.scheme, other_parts.netloc) == (parts.scheme, parts.netloc)
            and len(other_parts.path.rstrip("/")) < len(path)
            and (path + "/").startswith(other_parts.path.rstrip("/") + "/")
            for other, other_parts in parsed
        )
        if not covered:
            selected.append(url)
    return selected


# ── Writing the git configuration ────────────────────────────────────────────


def _helper_key(base_url: str) -> str:
    return f"credential.{base_url}.helper"


def _http_path_key(base_url: str) -> str:
    return f"credential.{base_url}.useHttpPath"


def _git_config(*args: str, allow: frozenset[int] = frozenset({0})) -> None:
    completed = gitlocal.run_git(["config", "--global", *args], check=False)
    if completed.returncode not in allow:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise CodeError(
            f"git config failed: {detail[-1] if detail else completed.returncode}",
            code=GIT_FAILED,
            details={"exit_code": completed.returncode},
        )


# `git config --unset-all` exits 5 when no value matches: nothing to remove.
_NOTHING_TO_UNSET = frozenset({0, 5})


def remove_entries(base_url: str) -> None:
    """Remove the three entries for *base_url*, and nothing else."""
    _git_config("--unset-all", _helper_key(base_url), _OWN_HELPERS, allow=_NOTHING_TO_UNSET)
    _git_config(
        "--unset-all",
        _http_path_key(base_url),
        f"^{_HTTP_PATH_VALUE}$",
        allow=_NOTHING_TO_UNSET,
    )


def write_entries(base_url: str, helper: str) -> None:
    """Write the three entries for *base_url*, replacing earlier ones written by rvs."""
    remove_entries(base_url)
    _git_config("--add", _helper_key(base_url), "")
    _git_config("--add", _helper_key(base_url), helper)
    _git_config("--replace-all", _http_path_key(base_url), _HTTP_PATH_VALUE)


def global_config_file() -> str:
    """The file `git config --global` writes, as git names it.

    ``--null`` keeps the origin as it is: otherwise git quotes a path that holds
    a backslash or a non-ASCII character, as every Windows path does.
    """
    completed = gitlocal.run_git(
        ["config", "--global", "--show-origin", "--list", "--null"], check=False
    )
    if completed.returncode == 0:
        origin = completed.stdout.split("\0", 1)[0]
        if origin.startswith("file:"):
            return origin.removeprefix("file:")
    configured = os.environ.get("GIT_CONFIG_GLOBAL")
    if configured:
        return configured
    # git reads HOME on every system (Git for Windows sets it when it is unset);
    # Python's ~ ignores HOME on Windows.
    home = os.environ.get("HOME") or os.path.expanduser("~")
    home_file = os.path.join(home, ".gitconfig")
    xdg_home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    xdg_file = os.path.join(xdg_home, "git", "config")
    if not os.path.exists(home_file) and os.path.exists(xdg_file):
        return xdg_file
    return home_file


# ── Warnings ─────────────────────────────────────────────────────────────────


def git_version_warning(profile: str) -> str | None:
    minimum = meta.minimum_git_version(profile)
    version = gitlocal.git_version()
    if minimum is None or version is None or not gitlocal.version_below(version, minimum):
        return None
    found = ".".join(str(part) for part in version)
    return (
        f"git {found} is older than {minimum}, the oldest Git version Ravenstash supports; "
        "update Git."
    )


def helper_warnings(base_urls: Sequence[str]) -> list[str]:
    """Warn about helpers git runs after ours, or entries that clear ours, from here."""
    entries = credential_config.helper_entries()
    if entries is None:
        return []
    warnings: list[str] = []
    for base_url in base_urls:
        helpers = credential_config.effective_helpers(entries, base_url)
        if not credential_config.rvs_helper_active(helpers):
            clearing = [
                entry
                for entry in entries
                if entry.value == "" and credential_config.url_applies(entry.url, base_url)
            ]
            where = f" in {clearing[-1].location}" if clearing else ""
            warnings.append(
                f"An empty credential helper entry{where} comes after the one {COMMAND} wrote, "
                f"so git does not run {HELPER_NAME} for {netloc(base_url)} in this directory."
            )
            continue
        for entry in credential_config.helpers_after_rvs(helpers):
            warnings.append(
                f"git also runs the credential helper `{entry.value}` (from {entry.location}) "
                f"for {netloc(base_url)} after {HELPER_NAME}, and it could store the Git "
                f"tokens {COMMAND} mints; remove that entry or limit it to other hosts."
            )
    return warnings


# ── The command ──────────────────────────────────────────────────────────────


@dataclass
class SetupResult:
    hosts: list[str]
    profile: str
    unset: bool
    config_file: str
    helper: str | None
    warnings: list[str] = field(default_factory=list)
    web_addresses: list[str] = field(default_factory=list)

    def payload(self) -> dict[str, object]:
        return {
            "hosts": self.hosts,
            "web_addresses": self.web_addresses,
            "helper": self.helper,
            "config_file": self.config_file,
            "profile": self.profile,
            "unset": self.unset,
            "warnings": self.warnings,
        }

    def display(self) -> str:
        """The Git hosts, then the web addresses: ``git.rvsta.sh and app.ravenstash.com/code``."""
        names = [netloc(url) for url in self.hosts]
        names += [url.split("://", 1)[-1] for url in self.web_addresses]
        if len(names) <= 1:
            return "".join(names)
        return f"{', '.join(names[:-1])} and {names[-1]}"


def setup_git(hosts: Sequence[str], *, unset: bool, profile: str | None) -> SetupResult:
    cfg = cfg_mod.load()
    name = profile or cfg_mod.current_profile_name(cfg)
    selected = select_hosts(hosts, meta.git_hosts(name).base_urls(), name)
    web = (
        []
        if hosts
        else web_credential_bases([item.base for item in meta.code_endpoints(name).web_git_bases])
    )
    gitlocal.git_executable()
    if unset:
        for base_url in (*selected, *web):
            remove_entries(base_url)
        return SetupResult(selected, name, True, global_config_file(), None, web_addresses=web)
    launcher = installed_launcher()
    helper = helper_command(launcher, None if name == cfg.default_profile else name)
    for base_url in (*selected, *web):
        write_entries(base_url, helper)
    warnings = [
        warning
        for warning in (git_version_warning(name), *helper_warnings([*selected, *web]))
        if warning is not None
    ]
    return SetupResult(
        selected, name, False, global_config_file(), helper, warnings, web_addresses=web
    )


def undo_command(profile: str) -> str:
    """The command that takes *profile*'s entries out of git's configuration again."""
    command = f"{COMMAND} auth setup-git --unset"
    if profile != cfg_mod.current_profile_name(cfg_mod.load()):
        command += f" --profile {profile}"
    return command


def report(result: SetupResult) -> None:
    if output.is_json():
        print_json(result.payload())
        return
    for warning in result.warnings:
        output.warn(warning)
    if result.unset:
        output.success(f"Removed the {COMMAND} credential helper for {result.display()}.")
        output.info(
            "git signs in there as it does to any other host; SSH remotes are not affected."
        )
    else:
        output.success(f"Configured git for {result.display()}.")
        output.info(f"To undo it, run `{undo_command(result.profile)}`.")


# ── The question after a login ───────────────────────────────────────────────


def _can_offer(profile: str, base_urls: Sequence[str]) -> bool:
    """Whether to ask: git is there, the launcher can stay, and nobody chose a sign-in yet.

    A credential helper configured for one of the Git hosts by name is a
    choice, whoever's it is: this rvs's, another channel's, or the user's own.
    So is ``git_protocol = ssh``. Helpers for every host (Git Credential
    Manager, ``store``) are not: they cannot get a Git token.
    """
    if cfg_mod.load().git_protocol == "ssh" or not gitlocal.git_available():
        return False
    entries = credential_config.helper_entries()
    if entries is None or any(
        entry.url is not None and entry.value and credential_config.url_applies(entry.url, base_url)
        for entry in entries
        for base_url in base_urls
    ):
        return False
    try:
        installed_launcher()
    except CodeError:
        return False
    return True


def offer(profile: str) -> None:
    """Ask in a terminal whether git should sign in with rvs; the login stands whatever happens.

    Only for a profile whose API listed its Git hosts: one without Git hosting
    is never asked about it.
    """
    stored = cfg_mod.load().profiles.get(profile)
    if stored is None or stored.code is None:
        return
    hosts = meta.GitHosts.from_endpoints(stored.code)
    if not _can_offer(profile, hosts.base_urls()):
        return
    try:
        accepted = typer.confirm(
            f"Set up git to sign in to {hosts.display()} with {COMMAND}?", default=True
        )
    except typer.Abort:
        # Ctrl+C or end of input answers no: the sign-in is already stored.
        output.console.print()
        accepted = False
    if not accepted:
        command = f"{COMMAND} auth setup-git"
        if profile != cfg_mod.current_profile_name(cfg_mod.load()):
            command += f" --profile {profile}"
        output.info(f"git is unchanged. To set it up later, run `{command}`.")
        return
    try:
        report(setup_git([], unset=False, profile=profile))
    except CodeError as exc:
        output.warn(f"You are signed in, but git was not set up: {exc.message}")
        if exc.hint:
            output.info(exc.hint)
