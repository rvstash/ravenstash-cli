"""`rvs code tag`: the tags of a Git repository, newest first.

gh has no such command; the JSON fields follow gh's names (see
:mod:`rvs.code.gitobjects`). Tags are created and deleted with plain git, and
releases with `rvs code release`.
"""

from .. import output
from . import fields, paging
from .cli import CodeTyper, account_option, profile_option, repo_option
from .discussion import print_line
from .errors import code_command
from .gitobjects import TAG_FIELDS
from .meta import FEATURE_BROWSE
from .selectors import select_repository


app = CodeTyper(name="tag", help="List the tags of a Git repository.")


@app.command("list")
@code_command
def tag_list(
    limit: int = paging.limit_option(noun="tags"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List tags, newest first."""
    selection = fields.selection(json_fields, TAG_FIELDS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_BROWSE)
    items = paging.list_items(context.client, context.path("tags"), limit=limit)
    if selection.active:
        selection.emit_list(items)
        return
    if not items:
        output.note(f"No tags found in {context.full_name}.")
        return
    print_line()
    print_line(f"Showing {len(items)} tags in {context.full_name}")
    print_line()
    output.table(
        ["NAME", "COMMIT", "DATE", "MESSAGE"],
        [
            [
                str(item.get("name") or "") + (" (protected)" if item.get("protected") else ""),
                str(item.get("commit_sha") or "")[:7],
                output.utc_time(item.get("date")) or "",
                str(item.get("message") or ""),
            ]
            for item in items
        ],
    )
