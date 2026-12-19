"""`rvs code branch`: the branches of a Git repository, each with its tip commit.

gh has no such command; the JSON fields follow gh's names (see
:mod:`rvs.code.gitobjects`). Branches are created, renamed, and deleted with
plain git.
"""

from typing import Any

import typer

from .. import output
from . import fields, gitobjects, paging
from .cli import CodeTyper, account_option, flag, flag_option, profile_option, repo_option
from .discussion import print_line
from .errors import code_command
from .gitobjects import BRANCH_FIELDS
from .meta import FEATURE_BROWSE
from .selectors import select_repository


app = CodeTyper(name="branch", help="List and view the branches of a Git repository.")


@app.command("list")
@code_command
def branch_list(
    limit: int = paging.limit_option(noun="branches"),
    protected: str | None = flag_option(
        "--protected", "Only branches a branch rule matches (--protected=false: only others)."
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List branches by name, each with its tip commit."""
    selection = fields.selection(json_fields, BRANCH_FIELDS)
    only = flag(protected, "--protected")
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_BROWSE)
    params: dict[str, Any] = {"protected": None if only is None else str(only).lower()}
    items = paging.list_items(context.client, context.path("branches"), params, limit=limit)
    if selection.active:
        selection.emit_list(items)
        return
    if not items:
        output.note(f"No branches found in {context.full_name}.")
        return
    print_line()
    print_line(f"Showing {len(items)} branches in {context.full_name}")
    print_line()
    rows = []
    for item in items:
        tip = item.get("commit") or {}
        info = [word for word, on in (("default", item.get("default")),) if on]
        if item.get("protected"):
            info.append("protected")
        rows.append(
            [
                str(item.get("name") or ""),
                str(tip.get("short_sha") or ""),
                ", ".join(info),
                str(tip.get("summary") or ""),
            ]
        )
    output.table(["NAME", "COMMIT", "INFO", "MESSAGE"], rows)


@app.command("view")
@code_command
def branch_view(
    name: str | None = typer.Argument(
        None, metavar="[BRANCH]", help="The branch. Default: the default branch."
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a branch and its tip commit, with its signature."""
    selection = fields.selection(json_fields, BRANCH_FIELDS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_BROWSE)
    wanted = name or str(context.repository.get("default_branch") or "")
    # A branch name may hold "/": it is one path segment, encoded.
    item = context.client.get(context.path("branches", wanted)).json()
    if selection.active:
        selection.emit(item)
        return
    tip = item.get("commit") or {}
    info = [word for word, on in (("default", item.get("default")),) if on]
    if item.get("protected"):
        info.append("protected")
    output.console.print(
        f"{item.get('name')}" + (f" ({', '.join(info)})" if info else ""),
        style="bold",
        markup=False,
        highlight=False,
    )
    output.kv(
        {
            "commit": f"{tip.get('sha')}",
            "message": str(tip.get("summary") or "") or None,
            "author": gitobjects.person_text(tip.get("author")) or None,
            "date": output.utc_time((tip.get("committer") or {}).get("date")),
            "signature": gitobjects.signature_text(tip.get("verification")),
        }
    )
