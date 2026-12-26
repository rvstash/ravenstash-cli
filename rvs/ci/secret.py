"""`rvs ci secret`: the secrets that jobs get, with `gh secret`'s words.

A value goes from the hidden prompt, standard input, or a file straight into
the request over TLS. No command, page, or API shows it again, so there is no ``get``.
"""

from pathlib import Path  # noqa: TC003 - Typer resolves command annotations at runtime.
from typing import TYPE_CHECKING, Any

import typer

from .. import output
from ..client import ApiError
from ..code import fields, gh_flags
from ..code.cli import (
    CodeCommand,
    CodeTyper,
    account_option,
    confirm,
    profile_option,
    repo_option,
    yes_option,
)
from ..code.discussion import listing, time_cell
from ..identity import COMMAND
from . import targets
from .errors import UsageError, ci_command, report
from .fields import SECRET_FIELDS
from .targets import SECRETS, Target


if TYPE_CHECKING:
    from collections.abc import Callable


app = CodeTyper(name="secret", help="Manage the secrets that jobs get.")

VALUE_ON_COMMAND_LINE = "ValueOnCommandLine"
_VALUE_REFUSED = (
    "A secret's value is never taken from the command line, which other programs can read. "
    f"Run `{COMMAND} ci secret set NAME` and type it, pipe it, or pass --file."
)


class SecretSetCommand(CodeCommand):
    """`secret set`: a word that is no option of it may be a value, and is refused unseen."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        known = {name for param in self.params for name in param.opts} | {"--help", "-h"}
        for word in args[: args.index("--")] if "--" in args else args:
            name = word.split("=", 1)[0] if word.startswith("--") else word[:2]
            if not word.startswith("-") or word == "-" or name in known:
                continue
            if gh_flags.refusal(ctx.command_path, name) is None:
                report(UsageError(_VALUE_REFUSED, code=VALUE_ON_COMMAND_LINE))
        return super().parse_args(ctx, args)

    def collect_usage_pieces(self, ctx: typer.Context) -> list[str]:
        """Usage without the hidden argument, which only collects words to refuse them."""
        pieces = [
            piece
            for param in self.get_params(ctx)
            if not getattr(param, "hidden", False)
            for piece in param.get_usage_pieces(ctx)
        ]
        return [self.options_metavar, *pieces] if self.options_metavar else pieces


type Column = tuple[str, Callable[[dict[str, Any]], str]]

NAME: Column = ("NAME", lambda item: str(item.get("name")))
UPDATED: Column = ("UPDATED", lambda item: time_cell(item.get("updated_at")))
VISIBILITY: Column = ("VISIBILITY", lambda item: str(item.get("visibility") or "").upper())
_LAST_USED: Column = ("LAST USED", lambda item: time_cell(item.get("last_used_at")) or "never")


def list_columns(target: Target, items: list[dict[str, Any]], columns: list[Column]) -> None:
    """The listing of secrets or variables; only an account's says who gets them."""
    shown = [column for column in columns if target.is_account or column is not VISIBILITY]
    listing(
        [head for head, _ in shown],
        [[cell(item) for _, cell in shown] for item in items],
        optional=("UPDATED",),
    )


@app.command("list")
@ci_command
def secret_list(
    environment: str | None = targets.environment_option(),
    organization: str | None = targets.organization_option(),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List secrets by name; their values are never shown again."""
    selection = fields.selection(json_fields, SECRET_FIELDS)
    target = targets.select(
        repo, account, profile, environment=environment, organization=organization
    )
    found = target.items(SECRETS)
    if selection.active:
        selection.emit_list(found)
    elif found:
        list_columns(target, found, [NAME, UPDATED, VISIBILITY, _LAST_USED])
    else:
        output.note(f"No secrets in {target.label}.")


app.command("ls", hidden=True)(secret_list)


@app.command("set", cls=SecretSetCommand)
@ci_command
def secret_set(
    name: str | None = typer.Argument(None, metavar="[NAME]", help="The name of the secret."),
    values: list[str] | None = typer.Argument(None, hidden=True, show_default=False),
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
    """Set a secret of the Git repository, an environment (--env), or an organization (--org).

    The value comes from a hidden prompt, from standard input (without the line
    ends at its end), or from --file: never from the command line.
    """
    if values:
        raise UsageError(_VALUE_REFUSED, code=VALUE_ON_COMMAND_LINE)
    if (name is None) == (env_file is None):
        raise UsageError("Pass the name of one secret, or --env-file FILE for several.")
    if file is not None and env_file is not None:
        raise UsageError("Pass either --file or --env-file, not both.")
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
        found = {wanted: targets.read_value(wanted, file)}
    else:
        found = targets.read_env_file(str(env_file))

    def store(key: str, value: str) -> str:
        body = {"value": value, **audience}
        if target.is_account and not audience:
            body |= targets.audience_of_new(target, key)
        target.client.put(
            target.path(SECRETS, key), json=body, params=dict(target.params), idempotent=True
        )
        return "Set"

    targets.store_all(target, "secret", found, store)


@app.command("delete")
@ci_command
def secret_delete(
    name: str = typer.Argument(..., metavar="NAME", help="The name of the secret."),
    environment: str | None = targets.environment_option(),
    organization: str | None = targets.organization_option(),
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a secret; jobs that start later no longer get it."""
    delete(
        SECRETS,
        "secret",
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


def delete(kind: str, word: str, name: str, target: Target, *, yes: bool) -> None:
    target.check_changeable()
    confirm(f"Delete {word} {name} of {target.label}?", yes=yes, what=f"Deleting a {word}")
    try:
        target.client.delete(target.path(kind, name), params=dict(target.params))
    except ApiError as exc:
        if exc.status_code == 404:
            raise targets.not_found(word, name, target) from exc
        raise
    output.success(f"Deleted {word} {name} of {target.label}")


app.command("remove", hidden=True)(secret_delete)
