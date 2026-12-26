"""`rvs code pr`: pull requests, with `gh pr`'s verbs, flags, messages, and JSON fields.

A targeted command takes gh's ``[<number> | <url> | <branch>]``; without one it
acts on the current branch's pull request. Human output follows gh's; root
``--json`` prints whole objects and ``--json FIELDS`` gh's fields.
"""

import shlex
import sys
import time
from typing import Any
from urllib.parse import urlencode

import typer

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import diffs, errors, fields, gitlocal, meta, pr_git, pr_reviews, pulls, repositories
from .browse import show_web, web_address
from .cli import (
    CodeTyper,
    account_option,
    ask,
    can_choose,
    choice,
    choose,
    interactive,
    only_one,
    profile_option,
    repo_option,
    yes_option,
)
from .client import repository_path
from .discussion import (
    People,
    body_text,
    check_comment_options,
    delete_last_comment,
    edit_title_and_body,
    elapsed,
    find_milestone,
    listing,
    login,
    mentions_note,
    print_line,
    split_values,
    time_cell,
    write_comment,
)
from .errors import CodeError, UsageError, code_command
from .meta import FEATURE_PULLS
from .paging import filtered_items, limit_option, list_items
from .pulls import (
    CHECK_FIELDS,
    FILE_FIELDS,
    MERGE_FIELDS,
    PULL_FIELDS,
    PULL_VIEW_FIELDS,
    REVIEW_FIELDS,
    PullTarget,
    decorate,
    emit_pull,
    fetch_pull,
    select_pull,
    summary_has,
)
from .pulls import pull_argument as _pull_argument
from .selectors import RepoContext, resolve_selector, select_repository


app = CodeTyper(
    name="pr",
    help="Work with pull requests: create, review, merge, and more.",
    cls=pr_reviews.PullRequestGroup,
)
# `pr review view|dismiss` (PullRequestGroup routes them) and `pr review-comment`.
app.command("review-view", hidden=True)(pr_reviews.review_view)
app.command("review-dismiss", hidden=True)(pr_reviews.review_dismiss)
app.add_typer(pr_reviews.comment_app)

_STATES = ("open", "closed", "merged", "all")
_LOCK_REASONS = ("off_topic", "resolved", "spam", "too_heated")
_MERGE_VERBS = {
    "merge": "Merged",
    "squash": "Squashed and merged",
    "rebase": "Rebased and merged",
    "fast_forward": "Fast-forwarded",
}
_METHOD_LABELS = {
    "merge": "Create a merge commit",
    "squash": "Squash and merge",
    "rebase": "Rebase and merge",
    "fast_forward": "Fast-forward",
}
EXIT_CHECKS_PENDING = 8


def _target(
    value: str | None, repo: str | None, account: str | None, profile: str | None
) -> PullTarget:
    return select_pull(value, repo, account=account, profile=profile)


def _print_url(pull: dict[str, Any], context: RepoContext) -> None:
    """gh prints a pull request's address after a change; root ``--json`` prints the object."""
    if output.is_json():
        emit_pull(pull, context)
    elif pull.get("html_url"):
        print_line(str(pull["html_url"]))


def _done(message: str, pull: dict[str, Any], context: RepoContext) -> None:
    if output.is_json():
        emit_pull(pull, context)
    else:
        output.success(message)


def _already(message: str, pull: dict[str, Any], context: RepoContext) -> None:
    if output.is_json():
        emit_pull(pull, context)
    else:
        output.warn(message)


def _title(pull: dict[str, Any]) -> str:
    return str(pull.get("title") or "")


def _patch(target: PullTarget, body: dict[str, Any]) -> dict[str, Any]:
    return target.context.client.patch(target.path(), json=body).json()


# ── create ───────────────────────────────────────────────────────────────────


def _fork_head(context: RepoContext, namespace: str, branch: str) -> str:
    """``NAMESPACE:BRANCH``: the fork of *context* in *namespace*, as ``ns/repo:branch``."""
    found = filtered_items(
        context.client,
        context.path("forks"),
        limit=None,
        keep=lambda item: (
            str(item.get("namespace", {}).get("name", "")).casefold() == namespace.casefold()
        ),
    )
    if not found:
        raise CodeError(
            f"No fork of {context.full_name} in namespace {namespace}.",
            code=errors.NOT_FOUND,
            hint="Pass --head NAMESPACE/REPO:BRANCH to name the fork.",
        )
    if len(found) > 1:
        names = ", ".join(fields.full_name(item) for item in found)
        raise UsageError(
            f"Namespace {namespace} has several forks of {context.full_name}: {names}.",
            hint="Pass --head NAMESPACE/REPO:BRANCH to name one.",
        )
    return f"{fields.full_name(found[0])}:{branch}"


def _explicit_head(context: RepoContext, head: str) -> tuple[str, str]:
    """``-H``: ``BRANCH``, ``NAMESPACE:BRANCH``, or ``NAMESPACE/REPO:BRANCH``."""
    owner, colon, branch = head.strip().rpartition(":")
    if not colon:
        return branch, branch
    if not owner or not branch:
        raise UsageError(f"--head {head} names no branch.", hint="Use BRANCH or NAMESPACE:BRANCH.")
    if "/" in owner:
        return f"{owner}:{branch}", branch
    return _fork_head(context, owner, branch), branch


def _pushed_head(
    context: RepoContext, origin: RepoContext, remotes: list[pr_git.CodeRemote], branch: str
) -> str:
    """The head of a pull request into *context* from the pushed current branch."""
    pushed = pr_git.pushed_head(branch, remotes, preferred=origin.resolved.remote)
    selector = pushed.remote.selector
    if pr_git.names_repository(selector, context.repository):
        return pushed.branch
    if pr_git.names_repository(selector, origin.repository):
        return f"{origin.full_name}:{pushed.branch}"
    if selector.stable:
        resolved = resolve_selector(context.client, selector, profile_name=context.profile)
        return f"{resolved.full_name}:{pushed.branch}"
    return f"{selector.path}:{pushed.branch}"


def _templates(context: RepoContext) -> list[dict[str, Any]]:
    try:
        payload = context.client.get(context.path("pull-request-templates")).json()
    except ApiError as exc:
        raise errors.from_api_error(exc) from exc
    return [item for item in payload.get("items") or [] if isinstance(item, dict)]


def _template_body(context: RepoContext, name: str | None, *, offer: bool) -> str | None:
    """``-T`` by file name or path; else the default template, or a choice in a terminal."""
    templates = _templates(context)
    if name is not None:
        for item in templates:
            if name in {item.get("file_name"), item.get("path")}:
                return str(item.get("body") or "")
        known = ", ".join(str(item.get("file_name")) for item in templates) or "none"
        raise UsageError(
            f"No pull request template {name} in {context.full_name}.",
            hint=f"Templates: {known}.",
        )
    defaults = [item for item in templates if item.get("default")]
    if defaults:
        return str(defaults[0].get("body") or "")
    if templates and offer:
        options = [str(item.get("file_name")) for item in templates] + ["Open a blank pull request"]
        index = choose(options, "Choose a template")
        return str(templates[index].get("body") or "") if index < len(templates) else None
    return None


def _template_file_name(context: RepoContext, name: str) -> str:
    """The file name of the template ``-T`` names (by file name or path)."""
    templates = _templates(context)
    for item in templates:
        if name in {item.get("file_name"), item.get("path")}:
            return str(item.get("file_name"))
    known = ", ".join(str(item.get("file_name")) for item in templates) or "none"
    raise UsageError(
        f"No pull request template {name} in {context.full_name}.", hint=f"Templates: {known}."
    )


def _create_payload_lines(payload: dict[str, Any], extras: dict[str, str]) -> list[str]:
    lines = [
        "Would have created a pull request with:",
        f"Title: {payload['title']}",
        f"Draft: {str(payload.get('draft', False)).lower()}",
        f"Base: {payload.get('base') or extras.get('base', '')}",
        f"Head: {payload['head']}",
    ]
    lines += [f"{name}: {value}" for name, value in extras.items() if name != "base" and value]
    lines += ["Body:", *str(payload.get("body") or "").splitlines()]
    return lines


def _refuse_with_web(**given: object) -> None:
    """``pr create --web`` takes only --base, --head, and --template, as the page does."""
    names = {
        "title": "--title",
        "body": "--body",
        "body_file": "--body-file",
        "fill": "--fill",
        "labels": "--label",
        "assignees": "--assignee",
        "reviewers": "--reviewer",
        "milestone": "--milestone",
        "draft": "--draft",
        "no_maintainer_edit": "--no-maintainer-edit",
        "dry_run": "--dry-run",
    }
    passed = [names[key] for key, value in given.items() if value]
    if passed:
        raise UsageError(
            f"--web opens the new pull request page, which takes no {', '.join(passed)}.",
            hint="Pass them without --web to create the pull request here.",
        )


def _open_new_pull(context: RepoContext, base: str, head: str, template: str | None) -> None:
    """Open the new pull request page with its base, head, and template chosen."""
    query = {"base": base, "head": head}
    if template is not None:
        query["template"] = _template_file_name(context, template)
    url = web_address(context.repository, "pulls", "new")
    show_web(f"{url}?{urlencode({key: value for key, value in query.items() if value})}")


@app.command("create")
@code_command
def create(
    title: str | None = typer.Option(None, "--title", "-t", help="Title for the pull request."),
    body: str | None = typer.Option(None, "--body", "-b", help="Body for the pull request."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    base: str | None = typer.Option(
        None, "--base", "-B", help="The branch to merge into. Default: the default branch."
    ),
    head: str | None = typer.Option(
        None,
        "--head",
        "-H",
        help=(
            "The branch with your commits: BRANCH, or NAMESPACE:BRANCH or "
            "NAMESPACE/REPO:BRANCH of a fork. Default: the current branch."
        ),
    ),
    draft: bool = typer.Option(False, "--draft", "-d", help="Mark the pull request as a draft."),
    fill: bool = typer.Option(False, "--fill", "-f", help="Use commit info for title and body."),
    fill_first: bool = typer.Option(
        False, "--fill-first", help="Use the first commit's info for title and body."
    ),
    fill_verbose: bool = typer.Option(
        False, "--fill-verbose", help="Use each commit's message and body for the description."
    ),
    labels: list[str] | None = typer.Option(None, "--label", "-l", help="Add labels by name."),
    assignees: list[str] | None = typer.Option(
        None, "--assignee", "-a", help='Assign people by handle; "@me" assigns yourself.'
    ),
    reviewers: list[str] | None = typer.Option(
        None, "--reviewer", "-r", help="Request reviews from people by handle."
    ),
    milestone: str | None = typer.Option(
        None, "--milestone", "-m", help="Add the pull request to a milestone by title."
    ),
    template: str | None = typer.Option(
        None, "--template", "-T", help="Template file to use as the starting body text."
    ),
    no_maintainer_edit: bool = typer.Option(
        False,
        "--no-maintainer-edit",
        help="From a fork: do not let the base's writers push to the head branch.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print what would be created instead of creating it."
    ),
    editor: bool = typer.Option(
        False,
        "--editor",
        "-e",
        help="Skip prompts and write the title (first line) and body in your text editor.",
    ),
    web: bool = typer.Option(
        False, "--web", "-w", help="Open the new pull request page in the browser."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Create a pull request from a pushed branch; rvs never pushes."""
    only_one(("--editor", editor), ("--web", web))
    if web:
        _refuse_with_web(
            title=title,
            body=body,
            body_file=body_file,
            fill=fill or fill_first or fill_verbose,
            labels=labels,
            assignees=assignees,
            reviewers=reviewers,
            milestone=milestone,
            draft=draft,
            no_maintainer_edit=no_maintainer_edit,
            dry_run=dry_run,
        )
    text = body_text(body, body_file)
    only_one(("--fill", fill), ("--fill-first", fill_first), ("--fill-verbose", fill_verbose))
    filling = fill or fill_first or fill_verbose
    if template is not None and text is not None:
        raise UsageError("--template cannot be combined with --body or --body-file.")
    prompting = interactive() and not editor
    if (
        not prompting
        and not filling
        and not editor
        and not web
        and (title is None or (text is None and template is None))
    ):
        raise UsageError(
            "Without a terminal, pass --title and --body (or --body-file), or --fill, "
            "--fill-first, or --fill-verbose."
        )
    origin = select_repository(repo, feature=FEATURE_PULLS, account=account, profile=profile)
    context = origin
    if not repo:
        parent = pulls.parent_context(origin)
        if parent is not None:
            context = parent
            output.note(
                f"{origin.full_name} is a fork: the pull request goes to its parent "
                f"{parent.full_name}. Pass -R to choose another Git repository."
            )
    in_checkout = gitlocal.checkout_root() is not None
    remotes = pr_git.code_remotes(meta.git_hosts(context.profile)) if in_checkout else []
    if head is not None:
        head_value, branch = _explicit_head(context, head)
    else:
        if not in_checkout:
            raise UsageError(
                "Not in a Git checkout; pass --head BRANCH to name the pull request's head."
            )
        current = gitlocal.current_branch()
        if current is None:
            raise UsageError("Not on a branch; check out a branch or pass --head BRANCH.")
        branch = current
        head_value = _pushed_head(context, origin, remotes, branch)
    base_name = base or str(context.repository.get("default_branch") or "")
    if web:
        _open_new_pull(context, base_name, head_value, template)
        return

    commits: list[pr_git.Commit] | None = None
    if in_checkout and (filling or prompting or editor):
        base_oid = pr_git.base_commit(base_name, remotes) if base_name else None
        tip = "HEAD" if head is None else (pr_git.ref_oid(f"refs/heads/{branch}") or branch)
        if base_oid is not None and pr_git.ref_oid(tip) is not None:
            commits = pr_git.commits_since(base_oid, tip)
    if filling:
        if commits is None:
            raise UsageError(
                f"Could not read the commits since {base_name or 'the base branch'} in this "
                "checkout.",
                hint="Fetch the base branch (`git fetch`), or pass --title and --body.",
            )
        fill_title, fill_body = pr_git.fill_text(
            commits, branch, first=fill_first, verbose=fill_verbose
        )
        title = title if title is not None else fill_title
        text = text if text is not None else fill_body
    elif template is not None and not prompting:
        text = _template_body(context, template, offer=False) or ""
    if editor:
        default = pr_git.fill_text(commits, branch)[0] if commits is not None else ""
        title, text = edit_title_and_body(
            title if title is not None else default, text, filename="PULL_REQUEST_EDITMSG.md"
        )
    if title is None:
        default = pr_git.fill_text(commits, branch)[0] if commits is not None else ""
        title = ask("Title", default=default or None)
    if text is None:
        start = _template_body(context, template, offer=can_choose()) or ""
        text = gitlocal.edit_text(start, filename="PULL_REQUEST_EDITMSG.md")
    title = (title or "").strip()
    if not title:
        raise UsageError("The title cannot be blank.")

    people = People(context)
    reviewer_ids = people.principals(reviewers)
    assignee_ids = people.principals(assignees)
    label_names = split_values(labels)
    milestone_number = find_milestone(context, milestone)["number"] if milestone else None

    payload: dict[str, Any] = {"title": title, "head": head_value, "body": text or ""}
    if base:
        payload["base"] = base
    if draft:
        payload["draft"] = True
    if reviewer_ids:
        payload["reviewers"] = reviewer_ids
    if no_maintainer_edit:
        payload["maintainer_can_modify"] = False
    if dry_run:
        extras = {
            "base": base_name,
            "Reviewers": ", ".join(split_values(reviewers)),
            "Assignees": ", ".join(split_values(assignees)),
            "Labels": ", ".join(label_names),
            "Milestone": milestone or "",
        }
        if output.is_json():
            fields.print_json({"dryRun": True, "repository": context.full_name, **payload})
        else:
            for line in _create_payload_lines(payload, extras):
                print_line(line)
        return
    if prompting and not typer.confirm("Submit this pull request?", default=True, err=True):
        raise typer.Exit(1)

    output.note(
        f"Creating pull request for {head_value} into {base_name or 'the default branch'} "
        f"in {context.full_name}"
    )
    try:
        created = context.client.post(context.path("pulls"), json=payload).json()
    except ApiError as exc:
        failure = errors.from_api_error(exc)
        number = (failure.details or {}).get("number")
        if failure.code == "PullRequestExists" and number is not None:
            failure.hint = f"See it with `{COMMAND} code pr view {number} -R {context.full_name}`."
        raise failure from exc
    mentions_note(created)
    thread: dict[str, Any] = {}
    if label_names:
        thread["labels_add"] = label_names
    if assignee_ids:
        thread["assignees_add"] = assignee_ids
    if milestone_number is not None:
        thread["milestone"] = milestone_number
    if thread:
        try:
            meta_after = context.client.patch(
                context.path("threads", created["number"]), json=thread
            ).json()
        except Exception as exc:
            translated = errors.translate(exc)
            if translated is None:
                raise
            where = created.get("html_url") or f"{context.full_name}#{created['number']}"
            translated.hint = (
                f"The pull request was created without its labels, assignees, or milestone: {where}"
            )
            raise translated from exc
        created = {**created, **{k: meta_after[k] for k in ("labels", "assignees", "milestone")}}
    _print_url(created, context)


# ── list ─────────────────────────────────────────────────────────────────────


def _details(context: RepoContext, items: list[dict[str, Any]], names: tuple[str, ...]) -> list:
    """The summaries of a listing; a pull request is read only when its summary lacks a field."""
    return [
        item if summary_has(item, names) else fetch_pull(context, int(item["number"]))
        for item in items
    ]


def _assigned(item: dict[str, Any], principal: str) -> bool:
    """Whether the pull request summary *item* has *principal* among its assignees."""
    return any(
        isinstance(person, dict) and person.get("principal_id") == principal
        for person in item.get("assignees") or []
    )


@app.command("list")
@code_command
def list_pulls(
    state: str = typer.Option(
        "open", "--state", "-s", help="Filter by state: {open|closed|merged|all}."
    ),
    base: str | None = typer.Option(None, "--base", "-B", help="Filter by base branch."),
    head: str | None = typer.Option(None, "--head", "-H", help="Filter by head branch."),
    author: str | None = typer.Option(
        None, "--author", "-A", help='Filter by author handle ("@me" for yourself).'
    ),
    labels: list[str] | None = typer.Option(
        None, "--label", "-l", help="Filter by label; every one must match."
    ),
    draft: bool = typer.Option(False, "--draft", "-d", help="Only draft pull requests."),
    assignee: str | None = typer.Option(
        None, "--assignee", "-a", help='Filter by assignee handle ("@me" for yourself).'
    ),
    limit: int = limit_option(noun="pull requests"),
    web: bool = typer.Option(False, "--web", "-w", help="List pull requests in the web browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List pull requests of a Git repository, newest first."""
    choice(state, "--state", _STATES)
    selection = fields.selection(json_fields, PULL_FIELDS)
    label_names = split_values(labels)
    filtered = bool(base or head or author or assignee or label_names or draft)
    if web and (filtered or state != "open"):
        raise UsageError("--web opens the pull requests page without filters.")
    context = select_repository(repo, feature=FEATURE_PULLS, account=account, profile=profile)
    if web:
        show_web(web_address(context.repository, "pulls"))
        return
    people = People(context)
    assignee_id = people.principal(assignee) if assignee else None
    params = {
        "state": state,
        "base": base,
        "head": head,
        "author": people.principal(author) if author else None,
        "assignee": assignee_id,
        "labels": ",".join(label_names) or None,
        "draft": "true" if draft else None,
    }
    if assignee_id is None:
        items = list_items(context.client, context.path("pulls"), params, limit=limit)
    else:
        # Older servers ignore the assignee filter; the summaries name the assignees.
        items = filtered_items(
            context.client,
            context.path("pulls"),
            params,
            limit=limit,
            keep=lambda item: _assigned(item, assignee_id),
        )
    if selection.active:
        names = selection.fields or tuple(PULL_FIELDS.names())
        found = _details(context, items, names)
        selection.emit_list([decorate(item, context) for item in found])
        return
    if not items:
        if filtered:
            output.note(f"No pull requests match your search in {context.full_name}")
        else:
            noun = "" if state == "all" else f"{state} "
            output.note(f"No {noun}pull requests in {context.full_name}")
        return
    noun = "" if state == "all" else f"{state} "
    listing(
        ["ID", "TITLE", "BRANCH", "CREATED AT"],
        [
            [
                f"#{item.get('number')}",
                _title(item) + (" (draft)" if item.get("is_draft") else ""),
                str(item.get("head_ref") or ""),
                time_cell(item.get("created_at"), output.utc_time),
            ]
            if diffs.stdout_is_terminal()
            # gh's cells for a script.
            else [
                str(item.get("number")),
                _title(item),
                str(item.get("head_ref") or ""),
                "DRAFT" if item.get("is_draft") else str(fields.upper(item.get("state"))),
                time_cell(item.get("created_at")),
            ]
            for item in items
        ],
        heading=f"Showing {len(items)} {noun}pull requests in {context.full_name}",
    )


# ── view ─────────────────────────────────────────────────────────────────────


def _load_view_fields(target: PullTarget, pull: dict[str, Any], names: tuple[str, ...]) -> None:
    client = target.context.client
    for source in pulls.view_sources(names):
        if source == "merge-status":
            pull["_merge_status"] = client.get(target.path("merge-status")).json()
        else:
            key = "_" + source
            pull[key] = list_items(client, target.path(source), limit=None)


def _view_lines(target: PullTarget, pull: dict[str, Any]) -> list[str]:
    count = int(pull.get("commits_count") or 0)
    verb = "merged" if pull.get("state") == "merged" else "wants to merge"
    lines = [
        f"{_title(pull)} {target.label}",
        (
            f"{pulls.state_word(pull)} • {login(pull.get('author'))} {verb} {count} "
            f"commit{'s' if count != 1 else ''} into {pull.get('base_ref')} from "
            f"{pulls.head_label(pull)} • {output.utc_time(pull.get('created_at')) or ''}"
        ).rstrip(" •"),
    ]
    summary = [
        part
        for part in (
            pulls.checks_summary(pull.get("status_check_rollup")),
            pulls.review_summary(pull.get("review_decision")),
        )
        if part
    ]
    if summary:
        lines.append(" • ".join(summary))
    rows = {
        "Reviewers": ", ".join(login(item) for item in pull.get("requested_reviewers") or []),
        "Assignees": ", ".join(login(item) for item in pull.get("assignees") or []),
        "Labels": ", ".join(str(item.get("name")) for item in pull.get("labels") or []),
        "Milestone": str((pull.get("milestone") or {}).get("title") or ""),
    }
    lines += [f"{name}: {value}" for name, value in rows.items() if value]
    auto = pull.get("auto_merge")
    if isinstance(auto, dict):
        lines.append(
            f"Auto-merge: enabled by {login(auto.get('enabled_by'))}, using "
            f"{_METHOD_LABELS.get(str(auto.get('method')), str(auto.get('method'))).lower()}"
        )
    if pull.get("locked"):
        lines.append("Conversation locked")
    return lines


def _conversation(target: PullTarget) -> list[str]:
    client = target.context.client
    entries: list[tuple[str, str, str]] = []
    for item in list_items(client, target.path("comments"), limit=None):
        if item.get("deleted"):
            continue
        heading = f"{login(item.get('author'))} • {output.utc_time(item.get('created_at'))}"
        entries.append((str(item.get("created_at") or ""), heading, str(item.get("body") or "")))
    verbs = {
        "APPROVED": "approved",
        "CHANGES_REQUESTED": "requested changes",
        "DISMISSED": "reviewed (dismissed)",
    }
    for item in list_items(client, target.path("reviews"), limit=None):
        when = item.get("submitted_at") or item.get("created_at")
        verb = verbs.get(str(pulls.review_state(item)), "reviewed")
        heading = f"{login(item.get('author'))} {verb} • {output.utc_time(when)}"
        entries.append((str(when or ""), heading, str(item.get("body") or "")))
    lines: list[str] = []
    for _, heading, text in sorted(entries, key=lambda entry: entry[0]):
        lines.append(heading)
        lines += [f"  {line}" for line in text.splitlines()] or []
        lines.append("")
    return lines


@app.command("view")
@code_command
def view(
    value: str | None = _pull_argument(),
    comments: bool = typer.Option(False, "--comments", "-c", help="View the conversation."),
    web: bool = typer.Option(False, "--web", "-w", help="Open the pull request in the browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a pull request: title, state, branches, reviewers, checks, and body."""
    selection = fields.selection(json_fields, PULL_VIEW_FIELDS)
    target = _target(value, repo, account, profile)
    if web:
        show_web(web_address(target.pull, what=f"pull request {target.label}"))
        return
    pull = target.decorated()
    if selection.active:
        _load_view_fields(target, pull, selection.fields or tuple(PULL_VIEW_FIELDS.names()))
        selection.emit(pull)
        return
    lines = _view_lines(target, pull)
    lines += [
        "",
        *[f"  {line}" for line in (pull.get("body") or "No description provided").splitlines()],
        "",
    ]
    if comments:
        lines += _conversation(target)
    if pull.get("html_url"):
        lines.append(f"View this pull request on Ravenstash: {pull['html_url']}")
    for line in lines:
        print_line(line)


# ── checkout ─────────────────────────────────────────────────────────────────


def _head_repository(pull: dict[str, Any]) -> dict[str, Any] | None:
    head = pull.get("head_repository")
    if not isinstance(head, dict) or head.get("deleted") or not head.get("name"):
        return None
    return {
        "name": head.get("name"),
        "namespace": {"name": head.get("namespace_name"), "realm": head.get("realm")},
        "ref": head.get("ref"),
    }


def _clone_url(repository: dict[str, Any]) -> str:
    protocol = gitlocal.effective_git_protocol()
    url = repository.get("clone_ssh_url" if protocol == "ssh" else "clone_https_url")
    return str(url or repository.get("clone_https_url"))


def _checkout_plan(target: PullTarget, local: str) -> pr_git.CheckoutPlan:
    context = target.context
    pull = target.pull
    head_ref = str(pull["head_ref"])
    remotes = pr_git.code_remotes(meta.git_hosts(context.profile))
    base_remote = pr_git.remote_for(context.repository, remotes, preferred=context.resolved.remote)
    heads = f"refs/heads/{head_ref}"
    linked = pull.get("head_ref_exists", True) and not pull.get("head_unlinked_reason")
    if pull.get("head_repository_ref") is None:
        if base_remote is not None and linked:
            return pr_git.CheckoutPlan(base_remote.name, heads, local, head_ref, heads)
        source = base_remote.name if base_remote else _clone_url(context.repository)
        ref = heads if linked else f"refs/pull/{target.number}/head"
        return pr_git.CheckoutPlan(source, ref, local, None, ref)
    fork = _head_repository(pull)
    if fork is not None and linked:
        fork_remote = pr_git.remote_for(fork, remotes)
        if fork_remote is not None:
            return pr_git.CheckoutPlan(fork_remote.name, heads, local, head_ref, heads)
        if (pull.get("head_repository") or {}).get("readable"):
            try:
                detail = context.client.get(repository_path(str(fork["ref"]))).json()
            except ApiError:
                detail = None
            if detail is not None:
                return pr_git.CheckoutPlan(_clone_url(detail), heads, local, None, heads)
    pull_ref = f"refs/pull/{target.number}/head"
    source = base_remote.name if base_remote else _clone_url(context.repository)
    return pr_git.CheckoutPlan(source, pull_ref, local, None, pull_ref)


@app.command("checkout")
@code_command
def checkout(
    value: str = _pull_argument(required=True),
    branch: str | None = typer.Option(
        None, "--branch", "-b", help="Local branch name to use. Default: the head branch's name."
    ),
    detach: bool = typer.Option(False, "--detach", help="Check out with a detached HEAD."),
    force: bool = typer.Option(
        False, "--force", "-f", help="Reset an existing local branch to the pull request's head."
    ),
    recurse_submodules: bool = typer.Option(
        False, "--recurse-submodules", help="Update all submodules after the checkout."
    ),
    worktree: str | None = typer.Option(
        None,
        "--worktree",
        metavar="PATH",
        help="Check out the pull request in a new worktree at PATH.",
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Check out a pull request's head in git, on a local branch that tracks it."""
    if gitlocal.checkout_root() is None:
        raise UsageError("Not in a Git checkout; run this command inside one.")
    target = _target(value, repo, account, profile)
    pull = target.pull
    local = branch
    if local is None:
        local = str(pull["head_ref"])
        fork = pull.get("head_repository") or {}
        if pull.get("head_repository_ref") and local == target.context.repository.get(
            "default_branch"
        ):
            local = f"{fork.get('namespace_name') or 'fork'}/{local}"
    plan = _checkout_plan(target, local)
    pr_git.checkout(
        plan, detach=detach, force=force, submodules=recurse_submodules, worktree=worktree
    )


# ── diff ─────────────────────────────────────────────────────────────────────


@app.command("diff")
@code_command
def diff(
    value: str | None = _pull_argument(),
    color: str = typer.Option(
        "auto", "--color", help="Use color in diff output: {always|never|auto}."
    ),
    name_only: bool = typer.Option(
        False, "--name-only", help="Show only the changed files' names."
    ),
    patch: bool = typer.Option(False, "--patch", help="Show the commits in patch format."),
    exclude: list[str] | None = typer.Option(
        None,
        "--exclude",
        "-e",
        metavar="PATTERN",
        help="Leave out files whose path or name matches this glob (repeatable).",
    ),
    allow_escape_sequences: bool = typer.Option(
        False,
        "--allow-escape-sequences",
        help="Print terminal escape sequences from the changes as they are.",
    ),
    web: bool = typer.Option(
        False, "--web", "-w", help="Open the pull request's changed files in the browser."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a pull request's changes, from local commits when git has them.

    Escape sequences in the changes are neutralized on a terminal, unless
    --allow-escape-sequences.
    """
    choice(color, "--color", ("always", "never", "auto"))
    only_one(("--name-only", name_only), ("--patch", patch))
    patterns = [pattern for pattern in exclude or [] if pattern]
    target = _target(value, repo, account, profile)
    pull = target.pull
    if web:
        show_web(web_address(pull, "files", what=f"pull request {target.label}"))
        return
    if output.is_json():
        files = list_items(target.context.client, target.path("files"), limit=None)
        files = [item for item in files if not diffs.excluded(item, patterns)]
        fields.JsonSelection(FILE_FIELDS).emit_list(files)
        return
    use_color = color == "always" or (
        color == "auto" and getattr(sys.stdout, "isatty", lambda: False)()
    )
    base_oid = str(pull.get("merge_base_oid") or pull.get("base_oid") or "")
    head_oid = str(pull.get("head_oid") or "")
    local = (
        gitlocal.checkout_root() is not None
        and bool(base_oid and head_oid)
        and pr_git.has_commit(base_oid)
        and pr_git.has_commit(head_oid)
    )
    if local:
        text = pr_git.local_diff(
            base_oid,
            head_oid,
            name_only=name_only,
            patch=patch,
            color="always" if use_color else "never",
            exclude=patterns,
        )
    elif patch:
        raise CodeError(
            "--patch needs the pull request's commits in this checkout.",
            code="CommitsNotLocal",
            hint=f"Run `{COMMAND} code pr checkout {target.number}` or `git fetch` first.",
        )
    else:
        files = list_items(target.context.client, target.path("files"), limit=None)
        files = [item for item in files if not diffs.excluded(item, patterns)]
        text = diffs.remote_diff(files, name_only=name_only, color=use_color)
    diffs.write_text(text, allow_escape_sequences=allow_escape_sequences)


# ── review ───────────────────────────────────────────────────────────────────

_REVIEW_EVENTS = {
    "approve": ("--approve", "Approved pull request {label}"),
    "request_changes": ("--request-changes", "Requested changes to pull request {label}"),
    "comment": ("--comment", "Reviewed pull request {label}"),
}


@app.command("review")
@code_command
def review(
    value: str | None = _pull_argument(),
    approve: bool = typer.Option(False, "--approve", "-a", help="Approve the pull request."),
    request_changes: bool = typer.Option(
        False, "--request-changes", "-r", help="Request changes on the pull request."
    ),
    comment: bool = typer.Option(False, "--comment", "-c", help="Comment on the pull request."),
    body: str | None = typer.Option(None, "--body", "-b", help="The body of the review."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Approve, request changes on, or comment on a pull request.

    `pr review view [PR] REVIEW-ID` shows one review, and `pr review dismiss
    [PR] REVIEW-ID -m MESSAGE` dismisses an approval or a change request.
    """
    chosen = [
        event
        for event, on in (
            ("approve", approve),
            ("request_changes", request_changes),
            ("comment", comment),
        )
        if on
    ]
    only_one(("--approve", approve), ("--request-changes", request_changes), ("--comment", comment))
    text = body_text(body, body_file)
    prompting = interactive()
    if not chosen and not can_choose():
        raise UsageError("Without a terminal, pass --approve, --request-changes, or --comment.")
    needs_body = {"comment": "comment", "request_changes": "request-changes"}
    if chosen and chosen[0] in needs_body and not (text or "").strip() and not prompting:
        raise UsageError(f"--{needs_body[chosen[0]]} needs a body: pass --body or --body-file.")
    target = _target(value, repo, account, profile)
    if chosen:
        event = chosen[0]
    else:
        options = ["Approve", "Request changes", "Comment"]
        event = ("approve", "request_changes", "comment")[
            choose(options, "What kind of review do you want to give?")
        ]
    if event in needs_body and not (text or "").strip():
        text = gitlocal.edit_text("", filename="PULL_REQUEST_REVIEW.md")
        if not text.strip():
            raise UsageError("The review is empty; nothing was sent.")
    created = target.context.client.post(
        target.path("reviews"), json={"event": event, "body": text or ""}
    ).json()
    mentions_note(created)
    if output.is_json():
        fields.JsonSelection(REVIEW_FIELDS).emit(created)
    else:
        output.success(_REVIEW_EVENTS[event][1].format(label=target.label))


# ── merge ────────────────────────────────────────────────────────────────────


def _expand_head(value: str, pull: dict[str, Any]) -> str:
    """``--match-head-commit``: a full object ID, expanded locally or from the head."""
    candidate = value.strip()
    full = gitlocal.full_commit(candidate)
    if full:
        return full
    head = str(pull.get("head_oid") or "")
    if gitlocal.is_hex_prefix(candidate) and head.startswith(candidate.lower()):
        return head
    raise UsageError(
        f"--match-head-commit {candidate} is not a commit git can find here.",
        hint="Pass the full commit ID.",
    )


def _merge_failure(exc: ApiError, target: PullTarget) -> CodeError:
    failure = errors.from_api_error(exc)
    details = failure.details or {}
    lines = list(failure.lines)
    if failure.code == "MergeBlocked":
        lines += [
            str(item.get("message"))
            for item in details.get("unmet") or []
            if isinstance(item, dict) and not item.get("met")
        ]
        lines += [f"Blocked: {blocker}" for blocker in details.get("blockers") or []]
        hint = "Merge with --auto to merge once the requirements are met"
        if details.get("reason") != "bypass_disabled":
            hint += ", or as an admin with --admin --reason TEXT"
        failure.hint = hint + "."
    elif failure.code == "HeadChanged":
        failure.hint = f"The head is now {details.get('head_oid')}; review it, then merge again."
    elif failure.code == "CodeUnavailable":
        failure.hint = (
            "The merge may still land. Check with "
            f"`{COMMAND} code pr view {target.number} -R {target.context.full_name}` before "
            "merging again."
        )
    failure.lines = [output.plain(line) for line in lines]
    return failure


def _choose_method(target: PullTarget) -> str:
    status = target.context.client.get(target.path("merge-status")).json()
    allowed = [str(method) for method in status.get("allowed_methods") or []] or [
        "merge",
        "squash",
        "rebase",
    ]
    index = choose(
        [_METHOD_LABELS.get(method, method) for method in allowed],
        "What merge method would you like to use?",
    )
    return allowed[index]


@app.command("merge")
@code_command
def merge(
    value: str | None = _pull_argument(),
    merge_commit: bool = typer.Option(
        False, "--merge", "-m", help="Merge the commits with the base branch."
    ),
    squash: bool = typer.Option(
        False, "--squash", "-s", help="Squash the commits into one commit on the base branch."
    ),
    rebase: bool = typer.Option(
        False, "--rebase", "-r", help="Rebase the commits onto the base branch."
    ),
    auto: bool = typer.Option(
        False, "--auto", help="Merge automatically once the requirements are met."
    ),
    disable_auto: bool = typer.Option(
        False, "--disable-auto", help="Turn automatic merging off for this pull request."
    ),
    delete_branch: bool = typer.Option(
        False,
        "--delete-branch",
        "-d",
        help="Delete the head branch, here and remotely, after merge.",
    ),
    match_head_commit: str | None = typer.Option(
        None,
        "--match-head-commit",
        metavar="SHA",
        help="Commit the pull request's head must match to allow the merge.",
    ),
    admin: bool = typer.Option(
        False, "--admin", help="Merge without meeting the branch rules (admins; needs --reason)."
    ),
    reason: str | None = typer.Option(
        None,
        "--reason",
        help="Why --admin bypasses the branch rules (10-500 characters, shown in the timeline).",
    ),
    body: str | None = typer.Option(None, "--body", "-b", help="Body text for the merge commit."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    subject: str | None = typer.Option(
        None, "--subject", "-t", help="Subject text for the merge commit."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Merge a pull request, or turn automatic merging on or off."""
    methods = [
        method
        for method, on in (("merge", merge_commit), ("squash", squash), ("rebase", rebase))
        if on
    ]
    only_one(("--merge", merge_commit), ("--squash", squash), ("--rebase", rebase))
    only_one(("--auto", auto), ("--disable-auto", disable_auto), ("--admin", admin))
    if reason is not None and not admin:
        raise UsageError("--reason is used with --admin only.")
    if admin:
        length = len((reason or "").strip())
        if not 10 <= length <= 500:
            raise UsageError(
                "--admin needs --reason TEXT of 10 to 500 characters; it is shown in the "
                "pull request's timeline."
            )
    if auto and delete_branch:
        raise UsageError(
            "--delete-branch cannot be combined with --auto; delete the branch after the merge."
        )
    message = body_text(body, body_file)
    if disable_auto and (methods or delete_branch or message is not None or subject is not None):
        raise UsageError("--disable-auto takes no merge options.")
    if not methods and not disable_auto and not can_choose():
        raise UsageError("Without a terminal, pass --merge, --squash, or --rebase.")
    target = _target(value, repo, account, profile)
    client = target.context.client
    if disable_auto:
        changed = client.delete(target.path("auto-merge")).json()
        _done(f"Auto-merge disabled for pull request {target.label}", changed, target.context)
        return
    method = methods[0] if methods else _choose_method(target)
    expected = _expand_head(match_head_commit, target.pull) if match_head_commit else None
    commit: dict[str, Any] = {"method": method}
    if subject is not None:
        commit["commit_title"] = subject
    if message is not None:
        commit["commit_message"] = message
    if expected is not None:
        commit["expected_head_oid"] = expected
    if auto:
        changed = client.put(target.path("auto-merge"), json=commit).json()
        _done(
            f"Pull request {target.label} will be automatically merged via {method} when all "
            "requirements are met",
            changed,
            target.context,
        )
        return
    if not methods and not typer.confirm(
        f"Merge pull request {target.label}?", default=True, err=True
    ):
        raise typer.Exit(1)
    if delete_branch:
        commit["delete_head_branch"] = True
    if admin:
        commit["bypass"] = True
        commit["bypass_reason"] = (reason or "").strip()
    try:
        result = client.post(target.path("merge"), json=commit).json()
    except ApiError as exc:
        raise _merge_failure(exc, target) from exc
    merged = result.get("pull_request") or target.pull
    switched: str | None = None
    deleted_locally = False
    if delete_branch and gitlocal.checkout_root() is not None:
        head_ref = str(target.pull.get("head_ref") or "")
        if head_ref and pr_git.branch_exists(head_ref):
            remotes = pr_git.code_remotes(meta.git_hosts(target.context.profile))
            remote = pr_git.remote_for(
                target.context.repository, remotes, preferred=target.context.resolved.remote
            )
            switched = pr_git.delete_local_branch(
                head_ref,
                str(target.pull.get("head_oid") or ""),
                str(target.pull.get("base_ref") or ""),
                remote.name if remote else None,
            )
            deleted_locally = not pr_git.branch_exists(head_ref)
    if output.is_json():
        fields.JsonSelection(MERGE_FIELDS).emit(
            {**result, "pull_request": decorate(merged, target.context)}
        )
        return
    verb = _MERGE_VERBS.get(str(result.get("method") or method), "Merged")
    output.success(f"{verb} pull request {target.label} ({_title(merged)})")
    if result.get("bypassed"):
        output.note("The branch rules were bypassed; the reason is in the timeline.")
    head_ref = str(target.pull.get("head_ref") or "")
    if result.get("head_branch_deleted"):
        output.success(f"Deleted branch {head_ref}")
    elif delete_branch and isinstance(result.get("head_branch_error"), dict):
        output.warn(f"Kept branch {head_ref}: {result['head_branch_error'].get('message')}")
    if deleted_locally:
        suffix = f" and switched to branch {switched}" if switched else ""
        output.success(f"Deleted local branch {head_ref}{suffix}")


# ── close, reopen, ready ─────────────────────────────────────────────────────


def _delete_closed_head(target: PullTarget) -> None:
    """``pr close --delete-branch``: the local head branch, then the server's, as gh does.

    No API route deletes a branch yet, so the server's branch is deleted with
    ``git push REMOTE --delete BRANCH`` from a checkout, signed in through git's
    credential helper; outside a checkout it is kept, with the command to run.
    A pull request from a fork keeps its branch in the fork, as in gh.
    """
    pull = target.pull
    head_ref = str(pull.get("head_ref") or "")
    if not head_ref:
        return
    context = target.context
    checkout = gitlocal.checkout_root()
    quiet = output.is_json()
    if checkout is not None and pr_git.delete_closed_head(
        head_ref, str(pull.get("head_oid") or "")
    ):
        if not quiet:
            output.success(f"Deleted local branch {head_ref}")
    if pull.get("head_repository_ref") is not None:
        output.warn("Skipped deleting the branch of a pull request from a fork.")
        return
    if pull.get("head_ref_exists") is False:
        return
    if checkout is None:
        output.warn(
            f"Kept branch {head_ref} on the server: run "
            f"`git push origin --delete {shlex.quote(head_ref)}` in a checkout of "
            f"{context.full_name}."
        )
        return
    remotes = pr_git.code_remotes(meta.git_hosts(context.profile))
    remote = pr_git.remote_for(context.repository, remotes, preferred=context.resolved.remote)
    destination = remote.name if remote is not None else _clone_url(context.repository)
    repositories.advise_git_setup(remote.url if remote is not None else destination)
    failure = pr_git.delete_remote_branch(destination, head_ref)
    if failure is not None:
        retry = shlex.join(["git", "push", destination, "--delete", head_ref])
        raise CodeError(
            f"Could not delete branch {head_ref} on the server: {failure}",
            code=errors.GIT_FAILED,
            hint=f"The pull request is closed. Retry with `{retry}`.",
        )
    if not quiet:
        output.success(f"Deleted branch {head_ref}")


@app.command("close")
@code_command
def close(
    value: str = _pull_argument(required=True),
    comment: str | None = typer.Option(None, "--comment", "-c", help="Leave a closing comment."),
    delete_branch: bool = typer.Option(
        False,
        "--delete-branch",
        "-d",
        help="Delete the head branch, here and on the server, after closing.",
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Close a pull request.

    --delete-branch deletes the head branch locally (unless it is checked out
    or has commits the pull request lacks) and on the server, with git, from a
    checkout of the Git repository.
    """
    target = _target(value, repo, account, profile)
    pull = target.pull
    name = f"{target.label} ({_title(pull)})"
    if pull.get("state") == "merged":
        raise CodeError(
            f"Pull request {name} can't be closed because it was already merged",
            code="AlreadyMerged",
        )
    if pull.get("state") == "closed":
        _already(f"Pull request {name} is already closed", pull, target.context)
        return
    if comment:
        target.context.client.post(target.path("comments"), json={"body": comment})
    changed = _patch(target, {"state": "closed"})
    _done(f"Closed pull request {name}", changed, target.context)
    if delete_branch:
        _delete_closed_head(target)


@app.command("reopen")
@code_command
def reopen(
    value: str = _pull_argument(required=True),
    comment: str | None = typer.Option(None, "--comment", "-c", help="Add a reopening comment."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Reopen a closed pull request."""
    target = _target(value, repo, account, profile)
    pull = target.pull
    name = f"{target.label} ({_title(pull)})"
    if pull.get("state") == "merged":
        raise CodeError(
            f"Pull request {name} can't be reopened because it was already merged",
            code="AlreadyMerged",
        )
    if pull.get("state") == "open":
        _already(f"Pull request {name} is already open", pull, target.context)
        return
    if comment:
        target.context.client.post(target.path("comments"), json={"body": comment})
    changed = _patch(target, {"state": "open"})
    _done(f"Reopened pull request {name}", changed, target.context)


@app.command("ready")
@code_command
def ready(
    value: str | None = _pull_argument(),
    undo: bool = typer.Option(False, "--undo", help='Convert the pull request to "draft".'),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Mark a pull request as ready for review, or as a draft with --undo."""
    target = _target(value, repo, account, profile)
    pull = target.pull
    if pull.get("state") != "open":
        raise CodeError(
            f"Pull request {target.label} is closed. Only open pull requests can change their "
            "draft state.",
            code="PullRequestClosed",
        )
    draft = bool(pull.get("is_draft"))
    if undo and draft:
        _already(f'Pull request {target.label} is already "in draft"', pull, target.context)
    elif not undo and not draft:
        _already(f'Pull request {target.label} is already "ready for review"', pull, target.context)
    elif undo:
        changed = _patch(target, {"draft": True})
        _done(f'Pull request {target.label} is converted to "draft"', changed, target.context)
    else:
        changed = _patch(target, {"draft": False})
        _done(
            f'Pull request {target.label} is marked as "ready for review"',
            changed,
            target.context,
        )


# ── comment ──────────────────────────────────────────────────────────────────


@app.command("comment")
@code_command
def comment(
    value: str | None = _pull_argument(),
    body: str | None = typer.Option(None, "--body", "-b", help="The comment body text."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    editor: bool = typer.Option(
        False, "--editor", "-e", help="Write the body in your text editor."
    ),
    edit_last: bool = typer.Option(
        False, "--edit-last", help="Edit your last comment instead of adding one."
    ),
    create_if_none: bool = typer.Option(
        False, "--create-if-none", help="With --edit-last: add a comment when you have none."
    ),
    delete_last: bool = typer.Option(
        False, "--delete-last", help="Delete your last comment on the pull request."
    ),
    yes: bool = yes_option("Skip the confirmation prompt of --delete-last."),
    web: bool = typer.Option(False, "--web", "-w", help="Open the pull request in the browser."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Add a comment to a pull request's conversation, or edit or delete your last one.

    Without a terminal, --body or --body-file is required.
    """
    check_comment_options(
        body=body,
        body_file=body_file,
        editor=editor,
        web=web,
        edit_last=edit_last,
        delete_last=delete_last,
        create_if_none=create_if_none,
    )
    target = _target(value, repo, account, profile)
    what = f"pull request {target.label}"
    if web:
        show_web(web_address(target.pull, what=what))
        return
    if delete_last:
        delete_last_comment(target.context, target.path("comments"), what=what, yes=yes)
        return
    saved = write_comment(
        target.context,
        target.path("comments"),
        what=what,
        body=body,
        body_file=body_file,
        edit_last=edit_last,
        create_if_none=create_if_none,
        filename="PULL_REQUEST_COMMENT.md",
    )
    if output.is_json():
        fields.print_json(fields.COMMENT_FIELDS.project(saved))
    elif target.pull.get("html_url"):
        print_line(str(target.pull["html_url"]))


# ── edit ─────────────────────────────────────────────────────────────────────


@app.command("edit")
@code_command
def edit(
    value: str | None = _pull_argument(),
    title: str | None = typer.Option(None, "--title", "-t", help="Set the new title."),
    body: str | None = typer.Option(None, "--body", "-b", help="Set the new body."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    base: str | None = typer.Option(None, "--base", "-B", help="Change the base branch."),
    add_label: list[str] | None = typer.Option(None, "--add-label", help="Add labels by name."),
    remove_label: list[str] | None = typer.Option(
        None, "--remove-label", help="Remove labels by name."
    ),
    add_assignee: list[str] | None = typer.Option(
        None, "--add-assignee", help='Assign people by handle ("@me" for yourself).'
    ),
    remove_assignee: list[str] | None = typer.Option(
        None, "--remove-assignee", help='Unassign people by handle ("@me" for yourself).'
    ),
    add_reviewer: list[str] | None = typer.Option(
        None, "--add-reviewer", help="Request reviews from people by handle."
    ),
    remove_reviewer: list[str] | None = typer.Option(
        None, "--remove-reviewer", help="Withdraw review requests by handle."
    ),
    milestone: str | None = typer.Option(
        None, "--milestone", "-m", help="Set the milestone by title."
    ),
    remove_milestone: bool = typer.Option(
        False, "--remove-milestone", help="Remove the pull request from its milestone."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Edit a pull request's title, body, base, labels, assignees, reviewers, or milestone."""
    text = body_text(body, body_file)
    if milestone is not None and remove_milestone:
        raise UsageError("Pass either --milestone or --remove-milestone, not both.")
    changes = (title, text, base, milestone)
    lists = (add_label, remove_label, add_assignee, remove_assignee, add_reviewer, remove_reviewer)
    if all(item is None for item in changes) and not any(lists) and not remove_milestone:
        raise UsageError(
            "Specify at least one change, such as --title, --add-label, or --add-reviewer."
        )
    if title is not None and not title.strip():
        raise UsageError("The title cannot be blank.")
    target = _target(value, repo, account, profile)
    context = target.context
    people = People(context)
    thread: dict[str, Any] = {}
    for name, values in (("labels_add", add_label), ("labels_remove", remove_label)):
        if split_values(values):
            thread[name] = split_values(values)
    for name, values in (("assignees_add", add_assignee), ("assignees_remove", remove_assignee)):
        if split_values(values):
            thread[name] = people.principals(values)
    if milestone is not None:
        thread["milestone"] = find_milestone(context, milestone)["number"]
    if remove_milestone:
        thread["milestone"] = None
    add_ids = people.principals(add_reviewer)
    remove_ids = people.principals(remove_reviewer)
    pull = target.pull
    patch = {
        key: change
        for key, change in (("title", title), ("body", text), ("base", base))
        if change is not None
    }
    client = context.client
    if patch:
        pull = _patch(target, patch)
        mentions_note(pull)
    if thread:
        meta_after = client.patch(context.path("threads", target.number), json=thread).json()
        pull = {**pull, **{k: meta_after[k] for k in ("labels", "assignees", "milestone")}}
    if add_ids:
        pull = client.post(
            target.path("requested-reviewers"), json={"principal_ids": add_ids}
        ).json()
    if remove_ids:
        pull = client.delete(
            target.path("requested-reviewers"), json={"principal_ids": remove_ids}
        ).json()
    _print_url(pull, context)


# ── checks ───────────────────────────────────────────────────────────────────


def _check_counts(entries: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"pass": 0, "fail": 0, "pending": 0, "skipping": 0, "cancel": 0}
    for entry in entries:
        counts[pulls.check_bucket(entry)] += 1
    return counts


def _check_cells(entry: dict[str, Any]) -> list[str]:
    bucket = pulls.check_bucket(entry)
    name = str(entry.get("context") or "")
    description = str(entry.get("description") or "")
    took = elapsed(entry.get("started_at"), entry.get("completed_at"))
    link = str(entry.get("target_url") or "")
    if diffs.stdout_is_terminal():
        shown = bucket + (" (required)" if entry.get("required") else "")
        return [shown, name, description, took, link]
    # gh's cells for a script.
    return [name, "fail" if bucket == "cancel" else bucket, took or "0", link, description]


def _print_checks(entries: list[dict[str, Any]]) -> None:
    counts = _check_counts(entries)
    if counts["fail"]:
        heading = "Some checks were not successful"
    elif counts["pending"]:
        heading = "Some checks are still pending"
    elif counts["cancel"]:
        heading = "Some checks were cancelled"
    else:
        heading = "All checks were successful"
    order = {"fail": 0, "cancel": 1, "pending": 2, "pass": 3, "skipping": 4}
    rows = sorted(
        entries,
        key=lambda e: (
            order[pulls.check_bucket(e)],
            not e.get("required"),
            str(e.get("context")),
        ),
    )
    listing(
        ["STATUS", "NAME", "DESCRIPTION", "ELAPSED", "URL"],
        [_check_cells(entry) for entry in rows],
        heading=(
            f"{heading}\n"
            f"{counts['cancel']} cancelled, {counts['fail']} failing, "
            f"{counts['pass']} successful, {counts['skipping']} skipped, "
            f"and {counts['pending']} pending checks"
        ),
        optional=("ELAPSED",),
    )


@app.command("checks")
@code_command
def checks(
    value: str | None = _pull_argument(),
    watch: bool = typer.Option(False, "--watch", help="Watch the checks until they finish."),
    interval: int | None = typer.Option(
        None,
        "--interval",
        "-i",
        min=1,
        help="Refresh interval in seconds with --watch (default 10).",
    ),
    fail_fast: bool = typer.Option(
        False, "--fail-fast", help="Stop watching at the first failing check."
    ),
    required: bool = typer.Option(False, "--required", help="Only show required checks."),
    web: bool = typer.Option(
        False, "--web", "-w", help="Open the pull request, which shows its checks, in the browser."
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show the checks of a pull request's head: exit 1 failing or cancelled, 8 pending.

    They are the commit statuses that other tools set and the jobs of its CI runs.
    """
    if fail_fast and not watch:
        raise UsageError("--fail-fast works only with --watch.")
    if interval is not None and not watch:
        raise UsageError("--interval works only with --watch.")
    if web and (watch or required):
        raise UsageError("--web cannot be combined with --watch or --required.")
    selection = fields.selection(json_fields, CHECK_FIELDS)
    target = _target(value, repo, account, profile)
    if web:
        show_web(web_address(target.pull, what=f"pull request {target.label}"))
        return
    delay = interval or 10
    if watch and not selection.active:
        output.note(f"Refreshing checks status every {delay} seconds. Press Ctrl+C to quit.")
    while True:
        status = target.context.client.get(target.path("merge-status")).json()
        entries = pulls.check_entries(status)
        if required:
            entries = [entry for entry in entries if entry.get("required")]
        counts = _check_counts(entries)
        # A cancelled job blocks the merge as a failed one does.
        failed = counts["fail"] + counts["cancel"]
        if not watch or not counts["pending"] or (fail_fast and failed):
            break
        output.note(f"{failed} failing, {counts['pass']} successful, {counts['pending']} pending")
        time.sleep(delay)
    if not entries:
        kind = "required checks" if required else "checks"
        raise CodeError(
            f"no {kind} reported on the '{target.pull.get('head_ref')}' branch",
            code="NoChecksReported",
        )
    if selection.active:
        selection.emit_list(entries)
        return
    _print_checks(entries)
    if failed:
        raise typer.Exit(errors.EXIT_FAILURE)
    if counts["pending"]:
        raise typer.Exit(EXIT_CHECKS_PENDING)


# ── update-branch, revert, lock, unlock ──────────────────────────────────────


@app.command("update-branch")
@code_command
def update_branch(
    value: str | None = _pull_argument(),
    rebase: bool = typer.Option(
        False, "--rebase", help="Rebase the head onto the base instead of merging the base in."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Bring a pull request's head branch up to date with its base."""
    target = _target(value, repo, account, profile)
    client = target.context.client
    status = client.get(target.path("merge-status")).json()
    if int(status.get("behind_by") or 0) == 0:
        _done("PR branch already up-to-date", target.pull, target.context)
        return
    written = client.post(
        target.path("update-branch"),
        json={
            "expected_head_oid": target.pull["head_oid"],
            "strategy": "rebase" if rebase else "merge",
        },
    ).json()
    _done("PR branch updated", written.get("pull_request") or target.pull, target.context)


@app.command("revert")
@code_command
def revert(
    value: str = _pull_argument(required=True),
    title: str | None = typer.Option(
        None, "--title", "-t", help="Title for the revert pull request."
    ),
    body: str | None = typer.Option(None, "--body", "-b", help="Body for the revert pull request."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    draft: bool = typer.Option(False, "--draft", "-d", help="Open the revert as a draft."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Open a pull request that reverts a merged pull request."""
    text = body_text(body, body_file)
    if title is not None and not title.strip():
        raise UsageError("The title cannot be blank.")
    target = _target(value, repo, account, profile)
    if target.pull.get("state") != "merged":
        raise CodeError(
            f"Pull request {target.label} is not merged; only a merged pull request can be "
            "reverted.",
            code="PullRequestNotMerged",
        )
    context = target.context
    created = context.client.post(target.path("revert")).json()
    changes: dict[str, Any] = {
        key: change for key, change in (("title", title), ("body", text)) if change is not None
    }
    if draft:
        changes["draft"] = True
    if changes:
        created = context.client.patch(
            context.path("pulls", created["number"]), json=changes
        ).json()
    _print_url(created, context)


@app.command("lock")
@code_command
def lock(
    value: str = _pull_argument(required=True),
    reason: str | None = typer.Option(
        None,
        "--reason",
        "-r",
        help="Why the conversation is locked: off_topic, resolved, spam, or too_heated.",
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Lock a pull request's conversation: only people with triage access can comment."""
    if reason is not None:
        choice(reason, "--reason", _LOCK_REASONS)
    target = _target(value, repo, account, profile)
    locked = target.context.client.put(
        target.context.path("threads", target.number, "lock"),
        json={"reason": reason} if reason else None,
    ).json()
    pull = {**target.pull, "locked": True, "lock": locked}
    how = f"Locked as {reason.upper()}" if reason else "Locked"
    _done(f"{how}: Pull request {target.label} ({_title(pull)})", pull, target.context)


@app.command("unlock")
@code_command
def unlock(
    value: str = _pull_argument(required=True),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Unlock a pull request's conversation."""
    target = _target(value, repo, account, profile)
    name = f"{target.label} ({_title(target.pull)})"
    if not target.pull.get("locked"):
        _already(
            f"Pull request {name} is already unlocked. Nothing changed.",
            target.pull,
            target.context,
        )
        return
    target.context.client.delete(target.context.path("threads", target.number, "lock"))
    pull = {**target.pull, "locked": False, "lock": None}
    _done(f"Unlocked: Pull request {name}", pull, target.context)


# ── status ───────────────────────────────────────────────────────────────────

_STATUS_LIMIT = 25


def _status_line(pull: dict[str, Any], conflicts: bool) -> str:
    state = pull.get("state")
    if state == "merged":
        parts = ["Merged"]
    elif state == "closed":
        parts = ["Closed"]
    else:
        parts = ["Draft"] if pull.get("is_draft") else []
        parts += [
            part
            for part in (
                pulls.checks_summary(pull.get("status_check_rollup")),
                pulls.review_summary(pull.get("review_decision")),
            )
            if part
        ]
        if conflicts:
            parts.append(
                {
                    "MERGEABLE": "No merge conflict",
                    "CONFLICTING": "Merge conflict",
                }.get(str(pulls.mergeable(pull.get("mergeable"))), "Merge conflict status unknown")
            )
    return "  - " + " - ".join(parts) if parts else ""


def _status_section(title: str, items: list[dict[str, Any]], empty: str, conflicts: bool) -> None:
    print_line()
    print_line(title)
    if not items:
        print_line(f"  {empty}")
        return
    for pull in items:
        print_line(f"  #{pull.get('number')}  {_title(pull)} [{pull.get('head_ref')}]")
        line = _status_line(pull, conflicts)
        if line:
            print_line(line)


@app.command("status")
@code_command
def status(
    conflict_status: bool = typer.Option(
        False, "--conflict-status", "-c", help="Show the merge conflict status of each one."
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show your pull requests: the current branch's, yours, and those awaiting your review."""
    selection = fields.selection(json_fields, PULL_FIELDS)
    context = select_repository(repo, feature=FEATURE_PULLS, account=account, profile=profile)
    branch = gitlocal.current_branch() if gitlocal.checkout_root() is not None else None
    current: dict[str, Any] | None = None
    current_context = context
    if branch:
        found = pulls.branch_pull(context, branch, fork_aware=not repo)
        if found is not None:
            current_context, current = found
    me = People(context).my_principal()
    client = context.client
    mine = list_items(
        client, context.path("pulls"), {"state": "open", "author": me}, limit=_STATUS_LIMIT
    )
    candidates = list_items(
        client, context.path("pulls"), {"state": "open", "reviewer": me}, limit=_STATUS_LIMIT
    )
    # Without --json, each line shows the review decision, which summaries leave out.
    needed = ("reviewDecision",)
    if selection.active:
        needed = selection.fields or tuple(PULL_FIELDS.names())
    mine = _details(context, mine, needed)
    review = [
        pull
        for pull in (fetch_pull(context, int(item["number"])) for item in candidates)
        if any(
            (person or {}).get("principal_id") == me
            for person in pull.get("requested_reviewers") or []
        )
    ]
    if selection.active:
        fields.print_json(
            {
                "createdBy": [selection.project(decorate(item, context)) for item in mine],
                "currentBranch": (
                    selection.project(decorate(current, current_context)) if current else None
                ),
                "needsReview": [selection.project(decorate(item, context)) for item in review],
            }
        )
        return
    print_line(f"Relevant pull requests in {context.full_name}")
    print_line()
    print_line("Current branch")
    if branch is None:
        print_line("  There is no current branch")
    elif current is None:
        print_line(f"  There is no pull request associated with [{branch}]")
    else:
        prefix = "" if current_context.ref == context.ref else f"{current_context.full_name}"
        print_line(
            f"  {prefix}#{current.get('number')}  {_title(current)} [{current.get('head_ref')}]"
        )
        line = _status_line(current, conflict_status)
        if line:
            print_line(line)
    _status_section("Created by you", mine, "You have no open pull requests", conflict_status)
    _status_section(
        "Requesting a code review from you",
        review,
        "You have no pull requests to review",
        conflict_status,
    )
