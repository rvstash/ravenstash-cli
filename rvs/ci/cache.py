"""`rvs ci cache`: what `actions/cache` stored, with `gh cache`'s words."""

from typing import TYPE_CHECKING

import typer

from .. import output
from ..client import ApiError
from ..code import fields
from ..code.cli import CodeTyper, account_option, choice, profile_option, repo_option
from ..code.discussion import listing, time_cell
from ..code.paging import limit_option
from . import context as ci_context
from . import render
from .completion import words
from .errors import NOT_FOUND, CodeError, UsageError, ci_command
from .fields import CACHE_FIELDS


if TYPE_CHECKING:
    from .context import CiContext


app = CodeTyper(name="cache", help="List and delete the caches of a Git repository.")

# gh's words for the order, and the API's.
_SORT = {
    "created_at": "created_at",
    "last_accessed_at": "last_accessed_at",
    "size_in_bytes": "size_bytes",
}
_ORDER = ("asc", "desc")


def _git_ref(value: str | None) -> str | None:
    """A full Git ref; a bare name is a branch."""
    if value is None or value.startswith("refs/"):
        return value
    return f"refs/heads/{value}"


@app.command("list")
@ci_command
def cache_list(
    key: str | None = typer.Option(None, "--key", "-k", help="Filter by the start of the key."),
    ref: str | None = typer.Option(
        None, "--ref", "-r", help="Filter by branch, or by a full ref such as refs/pull/3/merge."
    ),
    sort: str = typer.Option(
        "last_accessed_at",
        "--sort",
        "-S",
        help=f"Sort by {', '.join(_SORT)}.",
        autocompletion=words(tuple(_SORT)),
    ),
    order: str = typer.Option(
        "desc", "--order", "-O", help="The order: asc or desc.", autocompletion=words(_ORDER)
    ),
    limit: int = limit_option(default=30, noun="caches"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List caches, the last used first."""
    selection = fields.selection(json_fields, CACHE_FIELDS)
    choice(sort, "--sort", tuple(_SORT))
    choice(order, "--order", _ORDER)
    ci = ci_context.select(repo, account, profile)
    found = ci.items(
        "caches",
        params={"key": key, "ref": _git_ref(ref), "sort": _SORT[sort], "direction": order},
        limit=limit,
    )
    if selection.active:
        selection.emit_list(found)
        return
    if not found:
        output.note(f"No caches found in {ci.full_name}.")
        return
    listing(
        ["ID", "KEY", "SIZE", "CREATED", "USED", "REF"],
        [
            [
                str(item.get("id")),
                str(item.get("key")),
                render.size(item.get("size_bytes")),
                time_cell(item.get("created_at")),
                time_cell(item.get("last_accessed_at")),
                str(item.get("ref") or ""),
            ]
            for item in found
        ],
        optional=("CREATED", "REF"),
    )


app.command("ls", hidden=True)(cache_list)


def _delete_one_of_many(ci: CiContext, number: int) -> None:
    """Delete a cache; one that is gone since the listing is no error."""
    try:
        ci_context.patiently(lambda: ci.client.delete(ci.path("caches", number)))
    except ApiError as exc:
        if exc.status_code != 404:
            raise


@app.command("delete")
@ci_command
def cache_delete(
    cache: str | None = typer.Argument(
        None, metavar="[ID | KEY]", help="The number of a cache, or its whole key."
    ),
    every: bool = typer.Option(False, "--all", "-a", help="Delete every cache."),
    ref: str | None = typer.Option(
        None,
        "--ref",
        "-r",
        help="With a KEY or --all, delete only the caches of this branch or full ref.",
    ),
    none_is_fine: bool = typer.Option(
        False, "--succeed-on-no-caches", help="With --all, exit with status 0 without any cache."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete one cache, every cache with a key, or all. The next run stores them again."""
    if (cache is None) == (not every):
        raise UsageError("Pass the ID or the key of a cache, or --all.")
    if none_is_fine and not every:
        raise UsageError("--succeed-on-no-caches needs --all.")
    by_id = cache is not None and cache.isdecimal()
    if ref is not None and by_id:
        raise UsageError("--ref needs the key of a cache, or --all.")
    ci = ci_context.select(repo, account, profile, changes=True)
    if by_id:
        ci.delete("caches", str(cache))
        output.success(f"Deleted cache {cache} of {ci.full_name}")
        return
    where = ci.full_name
    if every:
        if ref is not None:
            where += f" for {_git_ref(ref)}"
        deleted = 0
        for item in ci.items("caches", params={"ref": _git_ref(ref)}):
            _delete_one_of_many(ci, item["id"])
            deleted += 1
        if not deleted and not none_is_fine:
            raise CodeError(f"No caches found in {where}.", code=NOT_FOUND)
    else:
        params = {"key": cache, "ref": _git_ref(ref)}
        answer = ci.client.delete(
            ci.path("caches"), params={name: value for name, value in params.items() if value}
        ).json()
        deleted = len(answer.get("items") or [])
        if not deleted:
            raise CodeError(f"No cache with the key {cache} in {ci.full_name}.", code=NOT_FOUND)
    output.success(f"Deleted {deleted} cache{'' if deleted == 1 else 's'} of {where}")
