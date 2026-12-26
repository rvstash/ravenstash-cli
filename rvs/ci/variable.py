"""`rvs ci variable`: values that are no secret, with `gh variable`'s words."""

from pathlib import Path  # noqa: TC003 - Typer resolves command annotations at runtime.
from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code import diffs, fields
from ..code.cli import (
    CodeTyper,
    account_option,
    interactive,
    profile_option,
    repo_option,
    yes_option,
)
from . import targets
from .errors import VARIABLE_EXISTS, UsageError, ci_command
from .fields import VARIABLE_FIELDS
from .secret import NAME, UPDATED, VISIBILITY, delete, list_columns
from .targets import VARIABLES, Target


app = CodeTyper(name="variable", help="Manage the variables that jobs read as `vars`.")

_SHOWN_VALUE = 200


def _shown_value(item: dict[str, Any]) -> str:
    """A variable's value; a terminal shows the start of a long one."""
    value = str(item.get("value") or "")
    if len(value) > _SHOWN_VALUE and diffs.stdout_is_terminal():
        return f"{value[:_SHOWN_VALUE]}…"
    return value


@app.command("list")
@ci_command
def variable_list(
    environment: str | None = targets.environment_option(),
    organization: str | None = targets.organization_option(),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List variables and their values."""
    selection = fields.selection(json_fields, VARIABLE_FIELDS)
    target = targets.select(
        repo, account, profile, environment=environment, organization=organization
    )
    found = target.items(VARIABLES)
    if selection.active:
        selection.emit_list(found)
    elif found:
        list_columns(target, found, [NAME, ("VALUE", _shown_value), UPDATED, VISIBILITY])
    else:
        output.note(f"No variables in {target.label}.")


app.command("ls", hidden=True)(variable_list)


@app.command("get")
@ci_command
def variable_get(
    name: str = typer.Argument(..., metavar="NAME", help="The name of the variable."),
    environment: str | None = targets.environment_option(),
    organization: str | None = targets.organization_option(),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Print the value of a variable."""
    selection = fields.selection(json_fields, VARIABLE_FIELDS)
    wanted = targets.check_name(name)
    target = targets.select(
        repo, account, profile, environment=environment, organization=organization
    )
    try:
        found = target.client.get(target.path(VARIABLES, wanted), params=dict(target.params)).json()
    except ApiError as exc:
        if exc.status_code == 404:
            raise targets.not_found("variable", wanted, target) from exc
        raise
    if selection.active:
        selection.emit(found)
    else:
        # A pipe gets the exact text; a terminal, no escape sequences.
        diffs.write_text(f"{found.get('value') or ''}\n")


def _value(name: str, body: str | None, file: Path | None) -> str:
    if body is not None:
        return targets.check_value(body, name, empty=True)
    if file is None and interactive():
        return targets.check_value(typer.prompt(f"Value for {name}", err=True), name)
    return targets.read_value(name, file, empty_file=True)


@app.command("set")
@ci_command
def variable_set(
    name: str | None = typer.Argument(None, metavar="[NAME]", help="The name of the variable."),
    body: str | None = typer.Option(
        None, "--body", "-b", metavar="VALUE", help="The value; it may be empty."
    ),
    file: Path | None = typer.Option(
        None, "--file", metavar="FILE", help="Read the value from a file, with its exact bytes."
    ),
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        "-f",
        metavar="FILE",
        help="Set every NAME=VALUE of a dotenv file; - reads standard input.",
    ),
    environment: str | None = targets.environment_option(),
    organization: str | None = targets.organization_option(),
    visibility: str | None = targets.visibility_option(),
    repositories: list[str] | None = targets.repositories_option(),
    none_selected: bool = targets.no_repositories_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Set a variable of the Git repository, an environment (--env), or an organization (--org).

    Without --body or --file, the value comes from standard input or a prompt.
    """
    if (name is None) == (env_file is None):
        raise UsageError("Pass the name of one variable, or --env-file FILE for several.")
    given = [
        option
        for option, present in (
            ("--body", body is not None),
            ("--file", file is not None),
            ("--env-file", env_file is not None),
        )
        if present
    ]
    if len(given) > 1:
        raise UsageError(f"Pass only one of {' and '.join(given)}.")
    wanted = targets.check_name(name) if name is not None else None
    target = targets.select(
        repo,
        account,
        profile,
        environment=environment,
        organization=organization,
        changes=True,
    )
    audience = targets.audience(
        target, visibility=visibility, repositories=repositories, none_selected=none_selected
    )
    target.check_changeable()
    if wanted is not None:
        found = {wanted: _value(wanted, body, file)}
    else:
        found = targets.read_env_file(str(env_file), empty=True)
    targets.store_all(
        target, "variable", found, lambda key, value: _store(target, key, value, audience)
    )


def _store(target: Target, name: str, value: str, audience: dict[str, Any]) -> str:
    """Create the variable, or change the one that is there; its audience stays when not given."""
    created: dict[str, Any] = {"name": name, "value": value, **audience}
    if target.is_account:
        created.setdefault("visibility", targets.PRIVATE)
    params = dict(target.params)
    try:
        target.client.post(target.path(VARIABLES), json=created, params=params, idempotent=True)
    except ApiError as exc:
        if exc.code != VARIABLE_EXISTS:
            raise
        target.client.patch(
            target.path(VARIABLES, name),
            json={"value": value, **audience},
            params=params,
            idempotent=True,
        )
        return "Updated"
    return "Created"


@app.command("delete")
@ci_command
def variable_delete(
    name: str = typer.Argument(..., metavar="NAME", help="The name of the variable."),
    environment: str | None = targets.environment_option(),
    organization: str | None = targets.organization_option(),
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a variable."""
    delete(
        VARIABLES,
        "variable",
        targets.check_name(name),
        targets.select(
            repo,
            account,
            profile,
            environment=environment,
            organization=organization,
            changes=True,
        ),
        yes=yes,
    )


app.command("remove", hidden=True)(variable_delete)
