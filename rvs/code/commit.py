"""`rvs code commit` and `rvs code compare`: history, one commit, and two refs compared.

gh has no such commands; the JSON fields follow gh's names (see
:mod:`rvs.code.gitobjects`). ``commit view`` and ``compare`` print the files
changed with their line counts, and ``--patch`` the unified diff.
"""

from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import errors, fields, gitobjects, paging
from .cli import CodeTyper, account_option, profile_option, repo_option
from .discussion import print_line
from .errors import CodeError, UsageError, code_command
from .gitobjects import COMMIT_FIELDS, COMMIT_VIEW_FIELDS, COMPARISON_FIELDS
from .meta import FEATURE_BROWSE
from .selectors import RepoContext, select_repository


app = CodeTyper(name="commit", help="List and view the commits of a Git repository.")


def _patch_option() -> Any:
    return typer.Option(False, "--patch", "-p", help="Show the changes as a unified diff.")


@app.command("list")
@code_command
def commit_list(
    ref: str | None = typer.Option(
        None, "--ref", "-r", help="A branch, tag, or commit. Default: the default branch."
    ),
    path: str | None = typer.Option(
        None, "--path", help="Only the commits that changed this file or folder."
    ),
    limit: int = paging.limit_option(noun="commits"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List commits, newest first, as `git log` orders them."""
    selection = fields.selection(json_fields, COMMIT_FIELDS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_BROWSE)
    params = {"ref": ref, "path": path}
    items = paging.list_items(context.client, context.path("commits"), params, limit=limit)
    if selection.active:
        selection.emit_list(items)
        return
    if not items:
        output.note(f"No commits found in {context.full_name}.")
        return
    output.table(gitobjects.COMMIT_COLUMNS, gitobjects.commit_rows(items))


def _commit_id(context: RepoContext, value: str) -> str:
    """The commits route takes a ref without ``/``; look a name with ``/`` up as a branch."""
    if "/" not in value:
        return value
    try:
        branch = context.client.get(context.ref_path("branches", ref=value)).json()
    except ApiError as exc:
        if exc.status_code != 404:
            raise
        raise CodeError(
            f"{context.full_name} has no branch named {value}.",
            code=errors.NOT_FOUND,
            hint=(
                "For a tag whose name holds /, pass its commit ID "
                f"(`{COMMAND} code tag list --json name,commit`)."
            ),
        ) from None
    oid = (branch.get("commit") or {}).get("sha")
    if not oid:
        raise CodeError(f"Branch {value} has no commit.", code=errors.NOT_FOUND)
    return str(oid)


@app.command("view")
@code_command
def commit_view(
    sha: str = typer.Argument(
        ..., metavar="COMMIT", help="A commit ID or its prefix, or a branch or tag."
    ),
    patch: bool = _patch_option(),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a commit, its signature, and the files it changed."""
    selection = fields.selection(json_fields, COMMIT_VIEW_FIELDS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_BROWSE)
    item = context.client.get(context.path("commits", _commit_id(context, sha))).json()
    if selection.active:
        selection.emit(item)
        return
    author = item.get("author") or {}
    lines = [
        f"commit {item.get('sha')}",
        f"Author: {gitobjects.person_text(author)}",
        f"Date:   {output.utc_time(author.get('date')) or author.get('date') or ''}",
        f"Signature: {gitobjects.signature_text(item.get('verification'))}",
    ]
    if len(item.get("parents") or []) > 1:
        lines.append(f"Merge: {' '.join(str(sha)[:7] for sha in item['parents'])}")
    rewritten = item.get("rewritten_from")
    if isinstance(rewritten, dict):
        originals = ", ".join(
            str(original.get("sha") or "")[:7] for original in rewritten.get("originals") or []
        )
        lines.append(f"Rewritten from ({rewritten.get('kind')}): {originals}")
    for later in item.get("rewritten_as") or []:
        lines.append(f"Rewritten as ({later.get('kind')}): {str(later.get('sha') or '')[:7]}")
    lines.append("")
    lines += [f"    {line}" for line in str(item.get("message") or "").rstrip("\n").splitlines()]
    lines.append("")
    for line in lines:
        print_line(line)
    files = list(item.get("files") or [])
    truncated = bool(item.get("truncated"))
    if patch:
        gitobjects.print_patch(files, truncated=truncated)
    else:
        gitobjects.print_file_stats(files, truncated=truncated)


def _basehead(value: str) -> str:
    base, separator, head = value.partition("...")
    if not separator or not base or not head or "..." in head:
        raise UsageError(
            f'Invalid value "{value}" for BASE...HEAD: name two branches, tags, or commits '
            "joined by three dots, such as main...feature."
        )
    return value


@code_command
def compare(
    basehead: str = typer.Argument(
        ..., metavar="BASE...HEAD", help="Two branches, tags, or commits, such as main...feature."
    ),
    patch: bool = _patch_option(),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Compare two refs: the commits HEAD has since it left BASE, and their changes."""
    selection = fields.selection(json_fields, COMPARISON_FIELDS)
    _basehead(basehead)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_BROWSE)
    item = context.client.get(context.ref_path("compare", ref=basehead)).json()
    if selection.active:
        selection.emit(item)
        return
    base, head = item.get("base_ref"), item.get("head_ref")
    status = str(item.get("status") or "")
    ahead, behind = int(item.get("ahead_by") or 0), int(item.get("behind_by") or 0)
    if status == "identical":
        summary = f"{head} and {base} are identical."
    else:
        summary = (
            f"{head} is {ahead} commit{'s' if ahead != 1 else ''} ahead of and {behind} "
            f"commit{'s' if behind != 1 else ''} behind {base} ({status})."
        )
    print_line(summary)
    if item.get("merge_base_sha") is None:
        print_line(f"{base} and {head} share no history.")
    commits = [entry for entry in item.get("commits") or [] if isinstance(entry, dict)]
    total = int(item.get("total_commits") or len(commits))
    if commits:
        print_line()
        if total > len(commits):
            print_line(f"Showing the first {len(commits)} of {total} commits")
        output.table(gitobjects.COMMIT_COLUMNS, gitobjects.commit_rows(commits))
    files = list(item.get("files") or [])
    truncated = bool(item.get("truncated"))
    if not files and not truncated:
        return
    print_line()
    if patch:
        gitobjects.print_patch(files, truncated=truncated)
    else:
        gitobjects.print_file_stats(files, truncated=truncated)
