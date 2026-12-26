"""`rvs code browse`: the web address of a Git repository, a path, or a commit.

The address is the server's ``html_url``; rvs appends only ``/tree/<branch>/<path>``,
``/blob/<branch>/<path>#L<line>``, or ``/commit/<sha>``. It is printed, and opened
in the browser only when stdin is a terminal and ``-n`` is absent.
"""

import re
import webbrowser
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import quote

import typer

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import cli, gitlocal
from .cli import account_option, implicit_value, profile_option, repo_option
from .errors import INVALID_RESPONSE, NOT_FOUND, CodeError, UsageError, code_command
from .selectors import RepoContext, select_repository


_LINE_RE = re.compile(r"^(?P<path>.*):(?P<line>[1-9][0-9]*)$")
# ``--commit`` alone means the last commit of the checkout, as gh's does.
LAST_COMMIT = "last"


def _open_url(url: str) -> bool:
    return webbrowser.open(url)


def is_web_address(value: object) -> TypeGuard[str]:
    """Whether *value* can be printed and opened: an address without spaces or controls."""
    return (
        isinstance(value, str)
        and value.startswith(("https://", "http://"))
        and value.isprintable()
        and " " not in value
    )


def web_address(item: dict[str, Any], *views: str | int, what: str = "this Git repository") -> str:
    """The server's ``html_url`` of *item*, with *views* appended as path segments.

    *item* is a Git repository, pull request, issue, or release object; *views*
    name a page of a Git repository, such as ``issues``, ``new``. rvs never builds
    the address itself: one the server did not send is an unexpected answer.
    """
    url = item.get("html_url")
    if not is_web_address(url):
        raise CodeError(
            f"The server did not send the web address of {what}.",
            code=INVALID_RESPONSE,
            hint=f"Run `{COMMAND} update`, or open it from the web app.",
        )
    return "/".join([url.rstrip("/"), *(quote(str(view), safe="") for view in views)])


def show_web(url: str, *, no_browser: bool = False) -> None:
    """Print *url*; open it in the browser when stdin is a terminal and not *no_browser*.

    Every ``--web`` option and `rvs code browse` end here, so the address is
    always on stdout for scripts, and a browser never starts without a terminal.
    """
    output.value(url, key="url")
    if no_browser or output.is_json() or not cli.stdin_is_terminal():
        return
    if not _open_url(url):
        output.warn("Could not open a browser; open the address above.")


def _segments(value: str) -> str:
    return quote(value, safe="/-._~")


def _checkout_relative(path: str) -> str:
    """*path* from the root of the checkout, as gh reads paths given inside a subfolder."""
    root = gitlocal.checkout_root()
    if root is None or path.startswith("/"):
        return path.strip("/")
    absolute = (Path.cwd() / path).resolve()
    try:
        relative = absolute.relative_to(root.resolve())
    except ValueError:
        return path.strip("/")
    text = relative.as_posix()
    return "" if text == "." else text


def _path_kind(ctx: RepoContext, path: str, revision: str) -> str:
    """``blob`` for a file, ``tree`` for a folder: locally when present, else from the server."""
    root = gitlocal.checkout_root()
    if root is not None and ctx.resolved.remote is not None:
        local = root / path
        if local.is_dir():
            return "tree"
        if local.exists():
            return "blob"
    try:
        contents = ctx.client.get(
            ctx.path("contents"), params={"path": path, "ref": revision}
        ).json()
    except ApiError as exc:
        if exc.status_code == 404:
            raise CodeError(
                f"No file or folder {path} at {revision} in {ctx.full_name}.",
                code=NOT_FOUND,
            ) from exc
        raise
    return "tree" if contents.get("type") == "dir" else "blob"


def _commit(value: str) -> str:
    if value == LAST_COMMIT:
        head = gitlocal.head_commit()
        if head is None:
            raise UsageError("--commit without a SHA needs a checkout with at least one commit.")
        return head
    resolved = gitlocal.full_commit(value)
    if resolved:
        return resolved
    if gitlocal.is_hex_prefix(value):
        return value.lower()
    raise UsageError(f'"{value}" is not a commit.')


def browse_url(
    ctx: RepoContext,
    target: str | None,
    *,
    branch: str | None,
    commit: str | None,
    blame: bool = False,
) -> str:
    """The web address of *target* (a path, ``path:line``, or full commit SHA).

    With *blame*, *target* is a file and the address is its blame view.
    """
    base = web_address(ctx.repository)
    if blame:
        return _blame_url(ctx, base, target, branch=branch, commit=commit)
    if target is not None and gitlocal.is_object_id(target) and commit is None and branch is None:
        return f"{base}/commit/{target.lower()}"
    revision = _commit(commit) if commit is not None else None
    if target is None:
        if revision is not None:
            return f"{base}/commit/{revision}"
        if branch is not None:
            return f"{base}/tree/{_segments(branch)}"
        return base
    line: int | None = None
    path = target
    match = _LINE_RE.match(target)
    if match is not None:
        path, line = match.group("path"), int(match.group("line"))
    path = _checkout_relative(path)
    ref = revision or branch or str(ctx.repository.get("default_branch") or "main")
    if line is not None:
        if not path:
            raise UsageError("A line number needs a file path: PATH:LINE.")
        return f"{base}/blob/{_segments(ref)}/{_segments(path)}#L{line}"
    if not path:
        return f"{base}/tree/{_segments(ref)}"
    kind = _path_kind(ctx, path, ref)
    return f"{base}/{kind}/{_segments(ref)}/{_segments(path)}"


def _blame_url(
    ctx: RepoContext, base: str, target: str | None, *, branch: str | None, commit: str | None
) -> str:
    """The blame view of the file *target* (``path`` or ``path:line``)."""
    if target is None:
        raise UsageError("--blame needs a file: PATH or PATH:LINE.")
    path, line = target, None
    match = _LINE_RE.match(target)
    if match is not None:
        path, line = match.group("path"), int(match.group("line"))
    path = _checkout_relative(path)
    if not path:
        raise UsageError("--blame needs a file: PATH or PATH:LINE.")
    revision = _commit(commit) if commit is not None else None
    ref = revision or branch or str(ctx.repository.get("default_branch") or "main")
    if _path_kind(ctx, path, ref) != "blob":
        raise UsageError(f"--blame needs a file; {path} is a folder.")
    url = f"{base}/blame/{_segments(ref)}/{_segments(path)}"
    return f"{url}#L{line}" if line is not None else url


# gh's page options: the page of the Git repository each one opens.
_PAGES = {"--releases": "releases", "--settings": "settings"}


@code_command
def browse(
    target: str | None = typer.Argument(
        None,
        metavar="[PATH[:LINE] | COMMIT-SHA]",
        help="A file or folder (relative to the current folder in a checkout), with an "
        "optional line, or a full commit SHA.",
    ),
    branch: str | None = typer.Option(None, "--branch", "-b", help="Show the path on this branch."),
    commit: str | None = typer.Option(
        None,
        implicit_value("--commit", LAST_COMMIT, takes_next=gitlocal.is_hex_prefix),
        "-c",
        metavar="[SHA]",
        help="Show this commit (default: the checkout's last commit).",
    ),
    blame: bool = typer.Option(False, "--blame", help="Open the blame view of a file."),
    releases: bool = typer.Option(False, "--releases", "-r", help="Open the releases."),
    settings: bool = typer.Option(False, "--settings", "-s", help="Open the settings."),
    no_browser: bool = typer.Option(
        False, "--no-browser", "-n", help="Print the address without opening a browser."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Print a Git repository's web address and open it in the browser.

    Opens the browser only when stdin is a terminal and -n is absent.
    """
    if branch is not None and commit is not None:
        raise UsageError("Pass either --branch or --commit, not both.")
    pages = [name for name, given in (("--releases", releases), ("--settings", settings)) if given]
    cli.only_one(*((name, True) for name in pages), ("--blame", blame))
    if pages and (target is not None or branch is not None or commit is not None):
        raise UsageError(f"{pages[0]} takes no path, commit, --branch, or --commit.")
    if blame and target is None:
        raise UsageError("--blame needs a file: PATH or PATH:LINE.")
    ctx = select_repository(repo, account=account, profile=profile)
    if pages:
        show_web(web_address(ctx.repository, _PAGES[pages[0]]), no_browser=no_browser)
        return
    url = browse_url(ctx, target, branch=branch, commit=commit, blame=blame)
    show_web(url, no_browser=no_browser)
