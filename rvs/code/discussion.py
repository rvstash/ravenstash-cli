"""Shared pieces of the pull request, issue, label, release, and webhook commands.

- text input as gh takes it: ``-b``/``-F FILE`` (``-`` reads standard input);
- people as gh names them (a handle, or ``@me``) turned into the
  ``principal_id`` Code's assignee, reviewer, and filter fields take;
- milestones by title;
- comments: gh's options, your own last comment, and the people a mention did not notify;
- issue numbers and issue web addresses (``.../issues/12``);
- gh's relative times ("about 2 days ago"), and its listings: a table in a
  terminal, rows with tabs for a script.
"""

import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from .. import config as cfg_mod
from .. import output
from ..api import platform_path
from ..identity import COMMAND
from ..safe_text import without_commands
from ..secrets.writers import write_stdout
from . import diffs, errors, fields, gitlocal, meta
from .cli import confirm, interactive, only_one
from .client import code_client
from .errors import CodeError, UsageError
from .paging import list_items
from .selectors import RepoContext, RepoSelector, resolve_selector, select_repository


if TYPE_CHECKING:
    from collections.abc import Callable

    from ..client import ApiError
    from .fields import JsonSelection


ME = "@me"


# ── Text input ───────────────────────────────────────────────────────────────


def read_text_file(path: str, *, what: str = "body") -> str:
    """The text of *path*, or of standard input for ``-``."""
    if path == "-":
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"Could not read the {what} file {path}: {exc}") from None


def body_text(
    body: str | None,
    body_file: str | None,
    *,
    body_flag: str = "--body",
    file_flag: str = "--body-file",
) -> str | None:
    """``-b TEXT`` or ``-F FILE``; ``None`` when neither was given."""
    if body is not None and body_file is not None:
        raise UsageError(f"Pass either {body_flag} or {file_flag}, not both.")
    if body_file is not None:
        return read_text_file(body_file, what=body_flag.removeprefix("--"))
    return body


def split_values(values: list[str] | None) -> list[str]:
    """Repeated and comma-separated values, as gh's list flags take them, without repeats."""
    seen: dict[str, None] = {}
    for value in values or []:
        for part in value.split(","):
            name = part.strip()
            if name:
                seen.setdefault(name, None)
    return list(seen)


# ── Times ────────────────────────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(UTC)


def _moment(value: object) -> datetime | None:
    """An ISO 8601 timestamp, taken as UTC without an offset; ``None`` for anything else."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _about(count: int, unit: str) -> str:
    return f"about {count} {unit}{'' if count == 1 else 's'} ago"


def fuzzy_ago(value: object) -> str:
    """gh's relative time of an ISO 8601 timestamp: ``about 2 days ago``."""
    if not isinstance(value, str) or not value:
        return ""
    moment = _moment(value)
    if moment is None:
        return value
    seconds = max((_now() - moment).total_seconds(), 0)
    minutes = int(seconds // 60)
    if minutes < 1:
        return "less than a minute ago"
    if minutes < 60:
        return _about(minutes, "minute")
    hours = minutes // 60
    if hours < 24:
        return _about(hours, "hour")
    days = hours // 24
    if days < 30:
        return _about(days, "day")
    if days < 365:
        return _about(days // 30, "month")
    return _about(days // 365, "year")


def elapsed(started: object, ended: object) -> str:
    """The time between two timestamps as gh writes it (``1m2s``); up to now without an end."""
    start = _moment(started)
    if start is None:
        return ""
    seconds = max(int(((_moment(ended) or _now()) - start).total_seconds()), 0)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes}m{seconds}s"
    return f"{minutes}m{seconds}s" if minutes else f"{seconds}s"


# ── Issue references ─────────────────────────────────────────────────────────

_THREAD_URL_RE = re.compile(
    r"^(?P<prefix>https?://[^?#]+?)/(?P<view>issues|pull)/(?P<number>[0-9]+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ThreadRef:
    """An issue number, and the Git repository's web address when it came from a URL."""

    number: int
    web_prefix: str | None = None

    @property
    def url(self) -> str | None:
        return f"{self.web_prefix}/issues/{self.number}" if self.web_prefix else None


def parse_thread_ref(value: str, *, noun: str = "issue") -> ThreadRef:
    """``12``, ``#12``, or the issue's web address (``.../issues/12``)."""
    text = value.strip()
    candidate = text.removeprefix("#")
    if candidate.isdigit() and int(candidate) > 0:
        return ThreadRef(int(candidate))
    match = _THREAD_URL_RE.match(text)
    if match is not None and match["view"].lower() == "issues" and int(match["number"]) > 0:
        return ThreadRef(int(match["number"]), match["prefix"].rstrip("/"))
    raise UsageError(
        f'"{value}" is not an {noun} number or URL.',
        hint=f"Pass the {noun} number, such as 12, or its web address.",
    )


def _comparable(url: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    return (parts.scheme.lower(), parts.netloc.lower(), unquote(parts.path).rstrip("/"))


def _web_selector(prefix: str) -> RepoSelector:
    """The Git repository a web address names: ``.../in/<ns>/<repo>`` is internal."""
    names = [unquote(part) for part in urlsplit(prefix).path.split("/") if part]
    if len(names) >= 3 and names[-3] == "in":
        return RepoSelector(f"{names[-2]}/{names[-1]}", "https", "internal", prefix)
    if len(names) >= 2:
        return RepoSelector(f"{names[-2]}/{names[-1]}", "https", "global", prefix)
    raise UsageError(f"{prefix} is not the web address of a Git repository.")


def select_thread_repository(
    ref: ThreadRef,
    repo: str | None,
    *,
    account: str | None,
    profile: str | None = None,
    feature: str,
) -> RepoContext:
    """The Git repository of an issue: ``-R``, the issue URL, else the checkout's remote.

    An issue URL must be an address of the selected Git repository.
    """
    if ref.web_prefix is None or repo:
        context = select_repository(repo, account=account, profile=profile, feature=feature)
    else:
        profile_name = profile or cfg_mod.current_profile_name()
        meta.require_feature(feature, profile_name)
        client = code_client(profile_name)
        resolved = resolve_selector(
            client, _web_selector(ref.web_prefix), profile_name=profile_name
        )
        context = RepoContext(profile_name, client, resolved)
    ensure_thread_of(ref, context)
    return context


def ensure_thread_of(ref: ThreadRef, context: RepoContext) -> None:
    """Refuse an issue URL that is not an address of *context*'s Git repository."""
    if ref.web_prefix is None:
        return
    address = context.repository.get("html_url")
    if not isinstance(address, str) or _comparable(address) != _comparable(ref.web_prefix):
        raise UsageError(
            f"{ref.url} is not an issue of {context.full_name}.",
            hint="Pass the issue number with -R, or the issue's own web address.",
        )


# ── People ───────────────────────────────────────────────────────────────────


class People:
    """gh logins (a handle, or ``@me``) as the ``principal_id`` Code takes, for one Git repository.

    A handle is looked up among the people who can read the Git repository.
    """

    def __init__(self, context: RepoContext) -> None:
        self.context = context
        self._principals: dict[str, str] = {}
        self._me: str | None = None

    def me(self) -> str:
        """The signed-in person's handle (``/v0/platform/me``)."""
        if self._me is None:
            identity = self.context.client.get(platform_path("me")).json()
            user = identity.get("user") if isinstance(identity, dict) else None
            handle = user.get("handle") if isinstance(user, dict) else None
            if not isinstance(handle, str) or not handle:
                raise CodeError(
                    f"{ME} names a person, and this sign-in is not one.",
                    code="PersonRequired",
                    hint=f"Sign in with `{COMMAND} auth login`, or name people by their handle.",
                )
            self._me = handle
        return self._me

    def principal(self, login: str) -> str:
        """The ``principal_id`` of a handle or ``@me``."""
        text = login.strip()
        handle = self.me() if text == ME else text.removeprefix("@")
        if not handle:
            raise UsageError("A person's handle cannot be empty.")
        key = handle.casefold()
        if key not in self._principals:
            found = list_items(
                self.context.client, self.context.path("people"), {"q": handle}, limit=100
            )
            for person in found:
                if str(person.get("handle") or "").casefold() == key:
                    self._principals[key] = str(person["principal_id"])
                    break
            else:
                raise CodeError(
                    f"No one with the handle {handle} can read {self.context.full_name}.",
                    code=errors.NOT_FOUND,
                    hint="Check the handle; people must be able to read the Git repository.",
                    details={"handle": handle},
                )
        return self._principals[key]

    def principals(self, logins: list[str] | None) -> list[str]:
        """The ``principal_id`` of each repeated or comma-separated login, without repeats."""
        return list(dict.fromkeys(self.principal(login) for login in split_values(logins)))

    def my_principal(self) -> str:
        return self.principal(ME)


def is_me(person: object, handle: str) -> bool:
    return isinstance(person, dict) and str(person.get("handle") or "").casefold() == (
        handle.casefold()
    )


def login(person: object) -> str:
    """gh's login of a Code person: the handle, ``app/<name>``, or the principal; else ghost."""
    found = fields.person(person)
    return str(found["login"]) if found is not None and found["login"] else "ghost"


# ── Editor ───────────────────────────────────────────────────────────────────


def edit_title_and_body(title: str | None, body: str | None, *, filename: str) -> tuple[str, str]:
    """gh's ``--editor`` for a new issue or pull request: the first line is the title.

    The editor starts from *title* and *body*; the text after the first line,
    without the blank lines that open it, is the body.
    """
    initial = f"{title or ''}\n\n{body}" if body else f"{title or ''}\n"
    text = gitlocal.edit_text(initial, filename=filename)
    first, _, rest = text.lstrip("\n").partition("\n")
    return first.strip(), rest.lstrip("\n").rstrip()


# ── Comments ─────────────────────────────────────────────────────────────────


def check_comment_options(
    *,
    body: str | None,
    body_file: str | None,
    editor: bool,
    web: bool,
    edit_last: bool,
    delete_last: bool,
    create_if_none: bool = False,
) -> None:
    """gh's rules for ``issue comment`` and ``pr comment``, checked before any request."""
    if create_if_none and not edit_last:
        raise UsageError("--create-if-none works only with --edit-last.")
    only_one(
        ("--body", body is not None),
        ("--body-file", body_file is not None),
        ("--editor", editor),
        ("--web", web),
        ("--delete-last", delete_last),
    )
    if edit_last and (web or delete_last):
        raise UsageError("--edit-last cannot be combined with --web or --delete-last.")
    if body is None and body_file is None and not (web or delete_last) and not interactive():
        raise UsageError("Without a terminal, pass --body or --body-file.")


def write_comment(
    context: RepoContext,
    path: str,
    *,
    what: str,
    body: str | None,
    body_file: str | None,
    edit_last: bool,
    filename: str,
    create_if_none: bool = False,
) -> dict[str, Any]:
    """Add a comment to the listing at *path*, or replace your last one (``--edit-last``).

    Without ``--body`` or ``--body-file``, the text is written in the editor,
    starting from the comment it replaces. With *create_if_none*, ``--edit-last``
    adds a comment when you have none.
    """
    text = body_text(body, body_file)
    existing = None
    if edit_last:
        try:
            existing = last_own_comment(context, path, People(context), what=what)
        except CodeError as exc:
            if not (create_if_none and exc.code == errors.NOT_FOUND):
                raise
    if text is None:
        initial = str(existing.get("body") or "") if existing else ""
        text = gitlocal.edit_text(initial, filename=filename)
    if not text.strip():
        raise UsageError("The comment is empty; nothing was sent.")
    if existing is not None:
        saved = context.client.patch(
            context.path("comments", str(existing["id"])), json={"body": text}
        ).json()
    else:
        saved = context.client.post(path, json={"body": text}).json()
    mentions_note(saved)
    return saved


def delete_last_comment(context: RepoContext, path: str, *, what: str, yes: bool) -> None:
    """Delete your newest comment of the listing at *path*, after a confirmation."""
    comment = last_own_comment(context, path, People(context), what=what)
    confirm(f"Delete your last comment on {what}?", yes=yes, what="Deleting a comment")
    context.client.delete(context.path("comments", str(comment["id"])))
    output.success(f"Deleted your last comment on {what}")


def last_own_comment(
    context: RepoContext, path: str, people: People, *, what: str
) -> dict[str, Any]:
    """Your newest comment of the listing at *path*, for ``--edit-last`` and ``--delete-last``."""
    handle = people.me()
    own = [
        comment
        for comment in list_items(context.client, path, limit=None)
        if not comment.get("deleted") and is_me(comment.get("author"), handle)
    ]
    if not own:
        raise CodeError(f"You have no comment on {what}.", code=errors.NOT_FOUND)
    return own[-1]


def mentions_note(item: dict[str, Any]) -> None:
    """Warn about the people a mention did not notify, as Code reports them."""
    unnotified = [str(handle) for handle in item.get("mentions_not_notified") or []]
    if unnotified:
        output.warn(
            "Not notified (they cannot read the Git repository): "
            + ", ".join(f"@{handle}" for handle in unnotified)
            + "."
        )


# ── Milestones ───────────────────────────────────────────────────────────────


def find_milestone(context: RepoContext, value: str) -> dict[str, Any]:
    """The milestone titled *value* (case-insensitive), else numbered *value*."""
    meta.require_feature(meta.FEATURE_MILESTONES, context.profile)
    milestones = list_items(
        context.client, context.path("milestones"), {"state": "all"}, limit=None
    )
    wanted = value.strip()
    for milestone in milestones:
        if str(milestone.get("title", "")).casefold() == wanted.casefold():
            return milestone
    if wanted.isdigit():
        for milestone in milestones:
            if milestone.get("number") == int(wanted):
                return milestone
    raise CodeError(
        f'No milestone "{wanted}" in {context.full_name}.',
        code=errors.NOT_FOUND,
        hint="Name an open or closed milestone by its title.",
    )


# ── Listings and JSON ────────────────────────────────────────────────────────


def needed_fields(selection: JsonSelection) -> set[str]:
    """The fields a JSON output prints: those selected, or all under root ``--json``."""
    if not selection.active:
        return set()
    if selection.fields is None:
        return set(selection.fieldset.names())
    return set(selection.fields)


def with_hint(exc: ApiError, hint: str, *, statuses: tuple[int, ...] = (409,)) -> CodeError:
    """The translated API error, with *hint* when its status is one of *statuses*."""
    translated = errors.from_api_error(exc)
    if exc.status_code in statuses:
        translated.hint = output.plain(hint)
    return translated


def has_error_type(exc: ApiError, error_type: str) -> bool:
    """Whether a ``ValidationFailed`` answer names *error_type* in ``errors[].type``."""
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    problems = detail.get("errors")
    return isinstance(problems, list) and any(
        isinstance(item, dict) and item.get("type") == error_type for item in problems
    )


def print_line(text: str = "", *, style: str | None = None) -> None:
    """Print one line: a break in a title or a name starts no line that looks like one of rvs."""
    text = output.plain(_LINE_BREAKS.sub(" ", text))
    output.console.print(text, style=style, markup=False, highlight=False, soft_wrap=True)


def print_text(text: str) -> None:
    """Print a text of several lines, such as a description."""
    for line in text.splitlines():
        print_line(line)


_LINE_BREAKS = re.compile(r"[\r\n]+")
_BREAKS = re.compile(r"[\t\r\n]+")


def listing(
    columns: list[str],
    rows: list[list[str]],
    *,
    heading: str | None = None,
    optional: tuple[str, ...] = (),
) -> None:
    """A table below its *heading* in a terminal; otherwise the bare rows, as gh prints them.

    A script gets one line for each row, its cells separated by tabs, and all of each cell.
    """
    if diffs.stdout_is_terminal():
        if heading is not None:
            print_line()
            print_text(heading)
            print_line()
        output.table(columns, rows, optional=optional)
        return
    lines = ("\t".join(_BREAKS.sub(" ", cell) for cell in row) + "\n" for row in rows)
    text = without_commands(output.plain("".join(lines)))
    write_stdout(text.encode("utf-8", "replace"))


def time_cell(value: object, shown: Callable[[object], str | None] = fuzzy_ago) -> str:
    """A time in a row of a :func:`listing`: *shown* in a terminal, otherwise as gh writes it."""
    if diffs.stdout_is_terminal():
        return shown(value) or ""
    return str(fields.moment(value) or "")
