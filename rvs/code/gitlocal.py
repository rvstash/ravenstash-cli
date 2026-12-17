"""Running git for `rvs code`: remotes, branches, the Git protocol, and the editor.

Read-only queries capture git's output; commands that hand the terminal to git
(clone, fetch, checkout) run it with inherited standard streams and, when git
fails, end rvs with git's own exit status. git runs with the caller's
environment: the Git credential helper it may start is rvs itself and needs the
same credentials as plain `git` would see.
"""

import os
import re
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn

from .. import config as cfg_mod
from ..runtime.tools import find_program
from ..subprocesses import (
    child_environment,
    credential_consumer_environment,
    exit_like,
    spawn_and_wait,
)
from .errors import GIT_FAILED, GIT_NOT_FOUND, CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Sequence


GitProtocol = Literal["https", "ssh"]
_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def git_available() -> bool:
    return find_program("git") is not None


def git_executable() -> str:
    path = find_program("git")
    if path is None:
        raise CodeError(
            "git is not installed or not on PATH.",
            code=GIT_NOT_FOUND,
            hint="Install Git, then run the command again.",
        )
    return path


def run_git(
    args: Sequence[str], *, cwd: str | Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run git and capture its output; with *check*, a failure raises ``GitFailed``."""
    completed = subprocess.run(
        [git_executable(), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=credential_consumer_environment(),
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise CodeError(
            f"git {args[0] if args else ''} failed: {detail[-1] if detail else completed.returncode}",
            code=GIT_FAILED,
            details={"exit_code": completed.returncode},
        )
    return completed


def git_output(args: Sequence[str], *, cwd: str | Path | None = None) -> str | None:
    """Return git's trimmed stdout, or ``None`` when git fails."""
    completed = run_git(args, cwd=cwd, check=False)
    return completed.stdout.strip() if completed.returncode == 0 else None


def run_git_interactive(args: Sequence[str], *, cwd: str | Path | None = None) -> int:
    """Run git with the terminal and return its exit status; a signal ends rvs alike."""
    location = ["-C", str(cwd)] if cwd is not None else []
    status = spawn_and_wait([git_executable(), *location, *args], credential_consumer_environment())
    if status.signal is not None:
        exit_like(status)
    return status.exit_code or 0


def run_git_or_exit(args: Sequence[str], *, cwd: str | Path | None = None) -> None:
    """Run git with the terminal; when it fails, exit rvs with git's status."""
    code = run_git_interactive(args, cwd=cwd)
    if code != 0:
        exit_with_git_status(code)


def exit_with_git_status(code: int) -> NoReturn:
    raise SystemExit(code)


def checkout_root(cwd: str | Path | None = None) -> Path | None:
    """Return the top of the working tree containing *cwd*, or ``None`` outside a checkout."""
    if not git_available():
        return None
    top = git_output(["rev-parse", "--show-toplevel"], cwd=cwd)
    return Path(top) if top else None


@dataclass(frozen=True)
class Remote:
    name: str
    fetch_url: str
    push_url: str


def remotes(cwd: str | Path | None = None) -> list[Remote] | None:
    """Return the checkout's remotes in git's order, or ``None`` outside a checkout."""
    if checkout_root(cwd) is None:
        return None
    listing = git_output(["remote", "-v"], cwd=cwd) or ""
    fetch: dict[str, str] = {}
    push: dict[str, str] = {}
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name, url, kind = parts[0], parts[1], parts[2]
        if kind == "(fetch)":
            fetch.setdefault(name, url)
        elif kind == "(push)":
            push.setdefault(name, url)
    return [Remote(name, url, push.get(name, url)) for name, url in fetch.items()]


def current_branch(cwd: str | Path | None = None) -> str | None:
    """Return the checked-out branch, or ``None`` on a detached HEAD or outside a checkout."""
    return git_output(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=cwd) or None


def branch_upstream(branch: str, cwd: str | Path | None = None) -> tuple[str, str] | None:
    """Return the ``(remote, branch)`` that *branch* tracks, if any."""
    remote = git_output(["config", "--get", f"branch.{branch}.remote"], cwd=cwd)
    merge = git_output(["config", "--get", f"branch.{branch}.merge"], cwd=cwd)
    if not remote or not merge:
        return None
    return remote, merge.removeprefix("refs/heads/")


def resolve_commit(revision: str, cwd: str | Path | None = None) -> str | None:
    """Return the full object ID of a commit-ish, or ``None`` when git cannot resolve it."""
    if revision.startswith("-"):
        return None
    return git_output(["rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"], cwd=cwd)


def head_commit(cwd: str | Path | None = None) -> str | None:
    return resolve_commit("HEAD", cwd)


def config_value(key: str, cwd: str | Path | None = None) -> str | None:
    return git_output(["config", "--get", key], cwd=cwd)


def credential_helper(url: str, cwd: str | Path | None = None) -> str | None:
    """Return the credential helper git would use last for *url* (``None`` when none)."""
    return git_output(["config", "--get-urlmatch", "credential.helper", url], cwd=cwd) or None


def rvs_helper_configured(base_url: str, cwd: str | Path | None = None) -> bool:
    """Whether `rvs auth setup-git` configured the rvs Git credential helper for a Git host."""
    if not git_available():
        return False
    helper = credential_helper(f"{base_url}/", cwd)
    return helper is not None and "git-credential-rvs" in helper


def git_version() -> tuple[int, int, int] | None:
    text = git_output(["--version"])
    match = _VERSION_RE.search(text or "")
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def version_below(version: tuple[int, int, int], minimum: str) -> bool:
    parts = [int(part) for part in minimum.split(".")[:3]]
    parts += [0] * (3 - len(parts))
    return version < (parts[0], parts[1], parts[2])


def effective_git_protocol(*, https: bool = False, ssh: bool = False) -> GitProtocol:
    """``--https``/``--ssh`` for this command, else the saved ``git_protocol``, else https."""
    if https and ssh:
        raise UsageError("Pass either --https or --ssh, not both.")
    if https:
        return "https"
    if ssh:
        return "ssh"
    return "ssh" if cfg_mod.git_protocol() == "ssh" else "https"


def editor_command(cwd: str | Path | None = None) -> str:
    """The editor git uses: ``$GIT_EDITOR``, ``core.editor``, ``$VISUAL``, ``$EDITOR``, vi."""
    from_git = git_output(["var", "GIT_EDITOR"], cwd=cwd) if git_available() else None
    if from_git:
        return from_git
    for variable in ("GIT_EDITOR", "VISUAL", "EDITOR"):
        value = os.environ.get(variable, "").strip()
        if value:
            return value
    return "notepad" if os.name == "nt" else "vi"


def edit_text(initial: str, *, filename: str = "rvs-code-edit.md") -> str:
    """Open *initial* in the person's editor and return what they saved.

    The file lives in a private temporary directory that is removed afterwards.
    """
    with tempfile.TemporaryDirectory(prefix="rvs-code-") as directory:
        path = Path(directory) / filename
        path.write_text(initial, encoding="utf-8")
        command = editor_command()
        # The editor is a shell command line, as git runs it ("code --wait").
        line = f'{command} "{path}"' if os.name == "nt" else f"{command} {shlex.quote(str(path))}"
        completed = subprocess.run(line, shell=True, check=False, env=child_environment())
        if completed.returncode != 0:
            raise CodeError(
                f"The editor exited with status {completed.returncode}; nothing was sent.",
                code="EditorFailed",
            )
        return path.read_text(encoding="utf-8")
