"""Whose secrets and variables a command reads or changes, and where a value comes from.

``--env`` names an environment of the Git repository, ``--org`` an organization
whose repositories share the value, and neither the Git repository itself.
The secrets and variables of an environment with protection rules change only
in the browser, where a person confirms it: rvs says so before it asks for a
value.

A secret's value never comes from the command line, which other programs of
the computer can read, and is never printed, not even in an error.
"""

import functools
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import typer

from .. import config as cfg_mod
from .. import output
from ..api import ci_path
from ..client import ApiError
from ..code import cli as code_cli
from ..code.cli import only_one
from ..code.discussion import split_values
from ..code.paging import list_items
from ..code.selectors import parse_selector, resolve_selector, selected_account_ref
from . import context as ci_context
from .completion import words
from .errors import NOT_FOUND, CodeError, UsageError, browser_required, translate


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..client import ApiClient


SECRETS = "secrets"
VARIABLES = "variables"

MAX_VALUE_BYTES = 48 * 1024
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,254}", re.ASCII)
_RESERVED_PREFIX = "GITHUB_"
_JOB_TOKEN = "RAVENSTASH_JOB_TOKEN"

ALL = "all"
PRIVATE = "private"
INPUT_INVALID = "InputInvalid"
SELECTED = "selected"
VISIBILITIES = (ALL, PRIVATE, SELECTED)


def environment_option() -> Any:
    return typer.Option(
        None, "--env", "-e", metavar="ENVIRONMENT", help="Use an environment of the Git repository."
    )


def organization_option() -> Any:
    return typer.Option(
        None,
        "--org",
        "-o",
        metavar="ORGANIZATION",
        help="Use an organization, whose repositories share it: its handle or org:HANDLE.",
    )


def visibility_option() -> Any:
    return typer.Option(
        None,
        "--visibility",
        "-v",
        help=(
            "With --org, which repositories get it: all, private, or selected. Default: as it "
            "is, or private for a new one."
        ),
        autocompletion=words(VISIBILITIES),
    )


def repositories_option() -> Any:
    return typer.Option(
        None,
        "--repos",
        "-r",
        metavar="NAMESPACE/REPO",
        help="With --org, the repositories that get it; repeat or separate with commas.",
    )


def no_repositories_option() -> Any:
    return typer.Option(
        False, "--no-repos-selected", help="With --org, let no repository get it for now."
    )


@dataclass(frozen=True)
class Target:
    """A Git repository, one of its environments, or an account."""

    client: ApiClient
    profile: str
    label: str
    base: tuple[str, ...]
    params: dict[str, str] = field(default_factory=dict)
    environment: dict[str, Any] | None = None

    @property
    def is_account(self) -> bool:
        return bool(self.params)

    def path(self, kind: str, *parts: str) -> str:
        return ci_path(*self.base, kind, *parts)

    def items(self, kind: str) -> list[dict[str, Any]]:
        return list_items(self.client, self.path(kind), dict(self.params), limit=None)

    def check_changeable(self) -> None:
        """Refuse early what only a person in the browser may change."""
        if self.environment is not None and self.environment.get("protection_rules"):
            raise browser_required(
                f"The secrets and variables of {self.label}, which has protection rules,",
                self.environment.get("html_url"),
            )


def select(
    repo: str | None,
    account: str | None,
    profile: str | None,
    *,
    environment: str | None,
    organization: str | None,
    changes: bool = False,
) -> Target:
    """What the options name; a command that *changes* something takes no blank one."""
    ci_context.not_blank(org=organization)
    if changes:
        ci_context.not_blank(repo=repo, account=account, profile=profile)
    only_one(("--env", environment is not None), ("--org", organization is not None))
    only_one(("--repo", repo is not None), ("--org", organization is not None))
    only_one(("--account", account is not None), ("--org", organization is not None))
    if organization is not None:
        from ..code.client import code_client

        profile_name = profile or cfg_mod.current_profile_name()
        account_ref = selected_account_ref(profile_name, organization)
        return Target(
            code_client(profile_name),
            profile_name,
            f"account {organization}",
            (),
            {"account_ref": str(account_ref)},
        )
    ci = ci_context.select(repo, account, profile)
    base = ("repositories", ci.repo.ref)
    if environment is None:
        return Target(ci.client, ci.repo.profile, ci.full_name, base)
    found = ci_context.find_environment(ci, environment)
    return Target(
        ci.client,
        ci.repo.profile,
        f"environment {found['name']} of {ci.full_name}",
        (*base, "environments", str(found["ref"])),
        environment=found,
    )


# ── Which repositories of an account get it ──────────────────────────────────


def audience(
    target: Target,
    *,
    visibility: str | None,
    repositories: list[str] | None,
    none_selected: bool,
) -> dict[str, Any]:
    """``visibility`` and ``selected_repository_refs`` of a request; empty when not given."""
    names = split_values(repositories)
    only_one(("--repos", bool(repositories)), ("--no-repos-selected", none_selected))
    if not target.is_account:
        if visibility is not None or repositories or none_selected:
            raise UsageError("--visibility, --repos, and --no-repos-selected need --org.")
        return {}
    if repositories and not names:
        # An unset variable of a shell must not widen who gets the value.
        raise UsageError(
            "The value of --repos is empty.",
            hint="To let no repository get it for now, pass --no-repos-selected.",
        )
    if visibility is not None and visibility not in VISIBILITIES:
        raise UsageError(
            f'Invalid value "{visibility}" for --visibility: use all, private, or selected.'
        )
    if names or none_selected:
        if visibility not in {None, SELECTED}:
            raise UsageError(f"--visibility {visibility} cannot be combined with a selection.")
        return {
            "visibility": SELECTED,
            "selected_repository_refs": [_repository_ref(target, name) for name in names],
        }
    if visibility == SELECTED:
        raise UsageError("With --visibility selected, pass --repos or --no-repos-selected.")
    return {"visibility": visibility} if visibility is not None else {}


def _repository_ref(target: Target, name: str) -> str:
    from ..code.meta import git_hosts

    selector = parse_selector(name, git_hosts(target.profile))
    return resolve_selector(
        target.client,
        selector,
        account_ref=target.params["account_ref"],
        profile_name=target.profile,
    ).ref


def audience_of_new(target: Target, name: str) -> dict[str, Any]:
    """``private`` for a secret that the account does not have yet, which needs one.

    One that exists keeps who gets it when the request does not say.
    """
    try:
        target.client.get(target.path(SECRETS, name), params=dict(target.params))
    except ApiError as exc:
        if exc.status_code == 404:
            return {"visibility": PRIVATE}
        raise
    return {}


# ── Names and values ─────────────────────────────────────────────────────────


def check_name(value: str, *, where: str = "The name") -> str:
    """*value* in the spelling CI stores; a refusal never repeats it, as it may hold a value."""
    if not _NAME_RE.fullmatch(value):
        raise UsageError(
            f"{where} is not valid: use up to 255 letters, digits, and _, and no digit first.",
            code="InvalidName",
        )
    name = value.upper()
    if name.startswith(_RESERVED_PREFIX):
        raise UsageError(f"{where} starts with {_RESERVED_PREFIX}, which CI keeps for itself.")
    if name == _JOB_TOKEN:
        raise UsageError(f"{where} is {_JOB_TOKEN}, which is the token of the job itself.")
    return name


def check_value(value: str, name: str, *, empty: bool = False) -> str:
    """*value* when CI takes it; only a variable may be *empty*, and only on purpose."""
    size = len(value.encode("utf-8", "surrogatepass"))
    if not size and not empty:
        raise UsageError(f"The value of {name} is empty.", code="EmptyValue")
    if size > MAX_VALUE_BYTES:
        raise UsageError(
            f"The value of {name} is {size:,} bytes; the limit is {MAX_VALUE_BYTES:,}.",
            code=INPUT_INVALID,
        )
    return value


def read_value(name: str, file: Path | None, *, empty_file: bool = False) -> str:
    """The value from *file* (its exact bytes), from piped standard input, or a hidden prompt.

    An *empty_file* is a value too, but standard input without anything never
    is: a failed command before the pipe, or a job without input, looks the same.
    """
    from ..secrets import changes
    from ..secrets.context import can_prompt
    from ..secrets.errors import SecretsError

    piped = file is None and not code_cli.stdin_is_terminal()
    if file is None and not piped and not can_prompt():
        raise UsageError(f"Pipe the value of {name} to standard input, or pass --file.")
    try:
        value = changes.read_value(
            name,
            stdin=piped,
            file=file,
            instead="pipe it, or use --file",
            max_bytes=MAX_VALUE_BYTES,
        )
    except SecretsError as exc:
        raise UsageError(str(exc), code=exc.code) from None
    return check_value(value, name, empty=empty_file and file is not None)


def _env_file_bytes(path: str, limit: int) -> bytes:
    """At most *limit* bytes of a dotenv file, of a pipe as ``<(...)`` makes one, or of ``-``."""
    if path == "-":
        return sys.stdin.buffer.read(limit)
    try:
        with open(path, "rb") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            # A device such as /dev/zero has no end, or waits for one.
            if stat.S_ISREG(mode) or stat.S_ISFIFO(mode):
                return handle.read(limit)
    except OSError as exc:
        raise UsageError(f"Could not read {path} ({exc.strerror}).", code=INPUT_INVALID) from None
    raise UsageError(f"{path} is not a regular file.", code=INPUT_INVALID)


def read_env_file(path: str, *, empty: bool = False) -> dict[str, str]:
    """The names and values of a dotenv file, or of standard input for ``-``."""
    from ..secrets import importers
    from ..secrets.errors import SecretsError

    source = "Standard input" if path == "-" else path
    limit = importers.MAX_IMPORT_BYTES
    data = _env_file_bytes(path, limit + 1)
    if len(data) > limit:
        raise UsageError(
            f"{source} is larger than {limit:,} bytes. Split it into several files.",
            code=INPUT_INVALID,
        )
    try:
        parsed = importers.parse(data, importers.DOTENV, max_value_bytes=MAX_VALUE_BYTES)
    except SecretsError as exc:
        raise UsageError(str(exc), code=exc.code, details=exc.details) from None
    if not parsed.entries:
        raise UsageError(f"{source} holds no NAME=VALUE line.", code="EmptyFile")
    values = {
        check_name(entry.key, where=f"The name on line {entry.line}"): check_value(
            entry.value, entry.key, empty=empty
        )
        for entry in parsed.entries
    }
    for warning in parsed.warnings:
        output.warn(warning)
    if references := [name for name, value in values.items() if "${" in value]:
        # gh puts the value of an earlier line there, and nobody would see the difference.
        output.warn(f"The text ${{...}} is stored as it is written, in {', '.join(references)}.")
    return values


def store_all(
    target: Target, what: str, values: dict[str, str], store: Callable[[str, str], str]
) -> None:
    """*store* each of *values* and say so; it returns the word for what it did.

    A failure in the middle names the value that failed and those that were not tried.
    """
    names = list(values)
    for done, name in enumerate(names):
        try:
            request = functools.partial(store, name, values[name])
            word = ci_context.patiently(request) if len(names) > 1 else request()
        except Exception as exc:
            error = translate(exc)
            if error is None or len(names) == 1:
                raise
            rest = names[done + 1 :]
            raise CodeError(
                f"Could not set {name}: {error.message}",
                code=error.code,
                hint=error.hint,
                exit_code=error.exit_code,
                http_status=error.http_status,
                details={
                    **(error.details or {}),
                    "name": name,
                    "set": names[:done],
                    "not_tried": rest,
                },
                lines=[*error.lines, *([f"Not tried after it: {', '.join(rest)}"] if rest else [])],
            ) from exc
        output.success(f"{word} {what} {name} of {target.label}")


def not_found(kind: str, name: str, target: Target) -> CodeError:
    return CodeError(f"No {kind} {name} in {target.label}, or you may not see it.", code=NOT_FOUND)
