"""`rvs code issue`: issues of a Git repository, with gh's verbs, flags, and fields."""

from typing import Any
from urllib.parse import quote

import typer

from .. import output
from ..client import ApiError
from . import discussion, errors, fields, meta, paging
from .cli import CodeTyper, account_option, interactive, repo_option, yes_option
from .cli import confirm as confirm_prompt
from .discussion import People, ThreadRef, fuzzy_ago, print_line
from .errors import CodeError, UsageError, code_command
from .gitlocal import edit_text
from .selectors import RepoContext, select_repository


app = CodeTyper(name="issue", help="Work with issues of a Git repository.")

FEATURE = meta.FEATURE_ISSUES
STATES = ("open", "closed", "all")
CLOSE_REASONS = {
    "completed": "completed",
    "not planned": "not_planned",
    "not_planned": "not_planned",
}
LOCK_REASONS = ("off_topic", "resolved", "spam", "too_heated")
STATUS_LIMIT = 25
COMMENT_LIMIT = 100
ISSUE_ARGUMENT_METAVAR = "{NUMBER|URL}"

# gh's reaction names (``reactionGroups[].content``) for Code's reactions.
REACTIONS = {
    "+1": "THUMBS_UP",
    "-1": "THUMBS_DOWN",
    "laugh": "LAUGH",
    "hooray": "HOORAY",
    "confused": "CONFUSED",
    "heart": "HEART",
    "rocket": "ROCKET",
    "eyes": "EYES",
}


# ── Fields ───────────────────────────────────────────────────────────────────


def _assignee(person: Any) -> dict[str, Any] | None:
    mapped = fields.person(person)
    if mapped is None:
        return None
    return {"id": mapped["id"], "login": mapped["login"], "name": mapped["name"]}


def label_object(label: dict[str, Any]) -> dict[str, Any]:
    return {
        "color": label.get("color"),
        "description": label.get("description") or "",
        "id": label.get("id"),
        "name": label.get("name"),
    }


def _milestone(item: dict[str, Any]) -> dict[str, Any] | None:
    milestone = item.get("milestone")
    if not isinstance(milestone, dict):
        return None
    return {
        "dueOn": milestone.get("due_on"),
        "number": milestone.get("number"),
        "state": fields.upper(milestone.get("state")),
        "title": milestone.get("title"),
    }


COMMENT_FIELDS = fields.field_set(
    "issue-comment",
    {
        "author": lambda c: fields.person(c.get("author")),
        "body": lambda c: c.get("body") or "",
        "createdAt": fields.key("created_at"),
        "id": fields.key("id"),
        "includesCreatedEdit": lambda c: c.get("edited_at") is not None,
        "isMinimized": lambda c: bool(c.get("hidden")),
    },
)


def _comments(item: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        COMMENT_FIELDS.project(comment)
        for comment in item.get("_comments") or []
        if not comment.get("deleted")
    ]


def _reaction_groups(item: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "content": REACTIONS.get(str(group.get("content")), fields.upper(group.get("content"))),
            "users": {"totalCount": group.get("count") or 0},
        }
        for group in item.get("_reactions") or []
    ]


ISSUE_FIELDS = fields.field_set(
    "issue",
    {
        "assignees": lambda i: [_assignee(person) for person in i.get("assignees") or []],
        "author": lambda i: fields.person(i.get("author")),
        "body": lambda i: i.get("body") or "",
        "closed": lambda i: i.get("state") == "closed",
        "closedAt": fields.key("closed_at"),
        "comments": _comments,
        "createdAt": fields.key("created_at"),
        "labels": lambda i: [label_object(label) for label in i.get("labels") or []],
        "milestone": _milestone,
        "number": fields.key("number"),
        "reactionGroups": _reaction_groups,
        "state": lambda i: fields.upper(i.get("state")),
        "stateReason": lambda i: fields.upper(i.get("state_reason")) or "",
        "title": fields.key("title"),
        "updatedAt": fields.key("updated_at"),
        "url": fields.key("html_url"),
    },
)


def _read_comments(context: RepoContext, number: int) -> list[dict[str, Any]]:
    path = context.path("issues", number, "comments")
    return paging.list_items(context.client, path, limit=COMMENT_LIMIT)


def _thread_reactions(context: RepoContext, number: int) -> list[dict[str, Any]]:
    summary = context.client.get(context.path("threads", number, "reaction-summary")).json()
    for subject in summary.get("items") or []:
        if subject.get("subject_type") == "thread":
            return list(subject.get("groups") or [])
    return []


def complete(
    context: RepoContext, items: list[dict[str, Any]], needed: set[str]
) -> list[dict[str, Any]]:
    """Read what listings leave out, for the JSON fields that print it.

    Listings carry no text, web address, comments, or reactions: the text comes
    from each issue, the address from the Git repository's (``issues/<n>``),
    and comments and reactions from their own routes.
    """
    completed = []
    for item in items:
        number = item["number"]
        if "body" in needed and "body" not in item:
            item = {**item, **context.client.get(context.path("issues", number)).json()}
        else:
            item = dict(item)
        if "url" in needed and "html_url" not in item:
            item["html_url"] = discussion.web_view(context.repository, "issues", number)
        if "comments" in needed:
            item["_comments"] = (
                _read_comments(context, number) if item.get("comments_count") else []
            )
        if "reactionGroups" in needed:
            item["_reactions"] = _thread_reactions(context, number)
        completed.append(item)
    return completed


# ── Shared ───────────────────────────────────────────────────────────────────


def _select(issue: str, repo: str | None, account: str | None) -> tuple[ThreadRef, RepoContext]:
    ref = discussion.parse_thread_ref(issue)
    return ref, discussion.select_thread_repository(ref, repo, account=account, feature=FEATURE)


def _get(context: RepoContext, number: int) -> dict[str, Any]:
    try:
        return context.client.get(context.path("issues", number)).json()
    except ApiError as exc:
        raise _not_found(exc, context, number) from exc


def _not_found(exc: ApiError, context: RepoContext, number: int) -> CodeError:
    translated = errors.from_api_error(exc)
    if exc.status_code == 404:
        translated.message = f"Issue #{number} was not found in {context.full_name}."
        translated.hint = "A pull request's number is not an issue's: use `rvs code pr`."
    return translated


def _label(context: RepoContext, item: dict[str, Any]) -> str:
    return f"{context.full_name}#{item['number']} ({item.get('title', '')})"


def _labels_text(item: dict[str, Any]) -> str:
    return ", ".join(str(label.get("name")) for label in item.get("labels") or [])


def _state_text(item: dict[str, Any]) -> str:
    state = str(item.get("state") or "")
    reason = item.get("state_reason")
    if state == "closed" and reason == "not_planned":
        return "Closed as not planned"
    return state.capitalize()


def _print_json_or_url(selection: fields.JsonSelection, item: dict[str, Any]) -> None:
    if selection.active:
        selection.emit(item)
    else:
        output.value(str(item.get("html_url") or f"#{item['number']}"), key="url")


def _skipped_notes(issue: dict[str, Any]) -> None:
    for key, noun in (
        ("template_skipped_labels", "labels"),
        ("template_skipped_assignees", "assignees"),
    ):
        skipped = issue.get(key) or []
        if skipped:
            output.warn(f"The template's {noun} were left out: {', '.join(map(str, skipped))}.")
    _mentions_note(issue)


def _mentions_note(item: dict[str, Any]) -> None:
    unnotified = item.get("mentions_not_notified") or []
    if unnotified:
        output.warn(
            "Not notified (they cannot read the Git repository): "
            + ", ".join(f"@{handle}" for handle in unnotified)
        )


# ── create ───────────────────────────────────────────────────────────────────


def _templates(context: RepoContext) -> dict[str, Any]:
    return context.client.get(context.path("issue-templates")).json()


def _find_template(templates: dict[str, Any], name: str) -> dict[str, Any]:
    entries = templates.get("templates") or []
    for entry in entries:
        if name.casefold() in {
            str(entry.get("name", "")).casefold(),
            str(entry.get("file_name", "")).casefold(),
        }:
            return entry
    names = ", ".join(str(entry.get("name")) for entry in entries) or "none"
    raise UsageError(f'No issue template "{name}".', hint=f"Templates: {names}.")


def _choose_template(templates: dict[str, Any]) -> dict[str, Any] | None:
    entries = [entry for entry in templates.get("templates") or []]
    if not entries:
        return None
    legacy = [entry for entry in entries if entry.get("legacy")]
    if legacy:
        return legacy[0]
    blank = bool(templates.get("blank_issues_enabled", True))
    output.err_console.print("Choose a template:", markup=False, highlight=False)
    for index, entry in enumerate(entries, start=1):
        about = f" - {entry['about']}" if entry.get("about") else ""
        output.err_console.print(
            output.plain(f"  {index}. {entry.get('name')}{about}"), markup=False, highlight=False
        )
    if blank:
        output.err_console.print(
            f"  {len(entries) + 1}. Open a blank issue", markup=False, highlight=False
        )
    choices = len(entries) + (1 if blank else 0)
    choice = typer.prompt("Template", default=1, type=int, err=True)
    if not 1 <= choice <= choices:
        raise UsageError(f"Choose a template from 1 to {choices}.")
    return entries[choice - 1] if choice <= len(entries) else None


@app.command("create")
@code_command
def issue_create(
    title: str | None = typer.Option(None, "--title", "-t", help="Supply a title."),
    body: str | None = typer.Option(None, "--body", "-b", help="Supply a body."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from a file ("-" reads standard input).'
    ),
    labels: list[str] | None = typer.Option(None, "--label", "-l", help="Add labels by name."),
    assignees: list[str] | None = typer.Option(
        None, "--assignee", "-a", help='Assign people by their handle. Use "@me" to self-assign.'
    ),
    milestone: str | None = typer.Option(
        None, "--milestone", "-m", help="Add the issue to a milestone by name."
    ),
    template: str | None = typer.Option(
        None, "--template", "-T", help="Template name to use as starting body text."
    ),
    web: bool = typer.Option(False, "--web", "-w", help="Open the browser to create an issue."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Create a new issue.

    Without a terminal, --title and --body or --body-file are required. In a
    terminal, missing values are prompted for and the body is written in your
    editor, starting from an issue template when the Git repository has one.
    """
    if web:
        if any(value for value in (title, body, body_file, labels, assignees, milestone)):
            raise UsageError(
                "--web opens the new issue page, which takes no title, body, labels, "
                "assignees, or milestone.",
                hint="Pass them without --web to create the issue here.",
            )
    text = discussion.body_text(body, body_file)
    context = select_repository(repo, account=account, feature=FEATURE)
    if web:
        url = discussion.web_view(context.repository, "issues", "new")
        if url and template:
            entry = _find_template(_templates(context), template)
            url = f"{url}?template={quote(str(entry['file_name']), safe='')}"
        discussion.open_in_browser(url, what="the new issue page")
        return
    selection = fields.JsonSelection(ISSUE_FIELDS)
    chosen = _find_template(_templates(context), template) if template else None
    if title is None or text is None:
        if not interactive():
            raise UsageError(
                "Without a terminal, `rvs code issue create` needs --title and --body "
                "or --body-file."
            )
        output.note(f"Creating issue in {context.full_name}")
        if chosen is None and text is None:
            chosen = _choose_template(_templates(context))
        if chosen is not None and chosen.get("kind") == "form":
            raise CodeError(
                f"The {chosen.get('name')} template is an issue form, which is filled in on the web.",
                code="IssueFormNotSupported",
                hint="Run `rvs code issue create --web`, or pass --title and --body.",
            )
        if title is None:
            default = str(chosen.get("title") or "") if chosen else ""
            title = typer.prompt("Title", default=default or None, err=True)
        if text is None:
            text = edit_text(str(chosen.get("body") or "") if chosen else "")
    if not (title or "").strip():
        raise UsageError("The issue needs a title.")
    payload: dict[str, Any] = {"title": title, "body": text or ""}
    label_names = discussion.split_values(labels)
    if label_names:
        payload["labels"] = label_names
    if assignees:
        payload["assignees"] = People(context).principals(assignees)
    if milestone:
        payload["milestone"] = discussion.find_milestone(context, milestone)["number"]
    if chosen is not None:
        payload["template"] = chosen["file_name"]
    issue = context.client.post(context.path("issues"), json=payload).json()
    _skipped_notes(issue)
    _print_json_or_url(selection, issue)


app.command("new", hidden=True)(issue_create)


# ── list ─────────────────────────────────────────────────────────────────────


def _milestone_filter(context: RepoContext, value: str) -> str:
    """gh takes a milestone's number or title; Code filters by title."""
    if value.strip().isdigit():
        return str(discussion.find_milestone(context, value)["title"])
    return value


def _print_issue_rows(items: list[dict[str, Any]]) -> None:
    rows = [
        [
            f"#{item['number']}",
            str(item.get("title", "")),
            _labels_text(item),
            fuzzy_ago(item.get("updated_at")),
        ]
        for item in items
    ]
    output.table(["ID", "TITLE", "LABELS", "UPDATED"], rows)


@app.command("list")
@code_command
def issue_list(
    state: str = typer.Option(
        "open", "--state", "-s", help="Filter by state: open, closed, or all."
    ),
    labels: list[str] | None = typer.Option(
        None, "--label", "-l", help="Filter by label; every label given must match."
    ),
    assignee: str | None = typer.Option(None, "--assignee", "-a", help="Filter by assignee."),
    author: str | None = typer.Option(None, "--author", "-A", help="Filter by author."),
    mention: str | None = typer.Option(None, "--mention", help="Filter by mention."),
    milestone: str | None = typer.Option(
        None, "--milestone", "-m", help="Filter by milestone number or title."
    ),
    no_milestone: bool = typer.Option(
        False, "--no-milestone", help="Only issues without a milestone."
    ),
    limit: int = paging.limit_option(noun="issues"),
    web: bool = typer.Option(False, "--web", "-w", help="List issues in the web browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """List issues in a Git repository, newest first. Logins take "@me"."""
    selection = fields.selection(json_fields, ISSUE_FIELDS)
    if state not in STATES:
        raise UsageError(f'Invalid state "{state}": use open, closed, or all.')
    if milestone and no_milestone:
        raise UsageError("Pass either --milestone or --no-milestone, not both.")
    label_names = discussion.split_values(labels)
    filtered = bool(label_names or assignee or author or mention or milestone or no_milestone)
    if web and filtered:
        raise UsageError("--web opens the issues page without filters.")
    context = select_repository(repo, account=account, feature=FEATURE)
    if web:
        discussion.open_in_browser(
            discussion.web_view(context.repository, "issues"), what="the issues page"
        )
        return
    people = People(context)
    params: dict[str, Any] = {
        "state": state,
        "labels": ",".join(label_names) or None,
        "assignee": people.principal(assignee) if assignee else None,
        "author": people.principal(author) if author else None,
        "mention": people.principal(mention) if mention else None,
        "milestone": _milestone_filter(context, milestone) if milestone else None,
        "no_milestone": "true" if no_milestone else None,
    }
    items = paging.list_items(context.client, context.path("issues"), params, limit=limit)
    if selection.active:
        selection.emit_list(complete(context, items, discussion.needed_fields(selection)))
        return
    if not items:
        what = (
            "issues match your search"
            if filtered
            else f"{'' if state == 'all' else state + ' '}issues"
        )
        output.note(f"No {what} in {context.full_name}.")
        return
    qualifier = "" if state == "all" else f"{state} "
    print_line()
    print_line(
        f"Showing {len(items)} {qualifier}issue{'s' if len(items) != 1 else ''} in {context.full_name}"
    )
    print_line()
    _print_issue_rows(items)


app.command("ls", hidden=True)(issue_list)


# ── view ─────────────────────────────────────────────────────────────────────


def _print_issue(item: dict[str, Any], comments: list[dict[str, Any]] | None) -> None:
    print_line(f"{item.get('title', '')} #{item['number']}", style="bold")
    count = int(item.get("comments_count") or 0)
    print_line(
        f"{_state_text(item)} • {discussion.login(item.get('author'))} opened "
        f"{fuzzy_ago(item.get('created_at'))} • {count} comment{'' if count == 1 else 's'}"
    )
    details = {
        "Assignees": ", ".join(discussion.login(person) for person in item.get("assignees") or []),
        "Labels": _labels_text(item),
        "Milestone": str((item.get("milestone") or {}).get("title") or ""),
    }
    if item.get("locked"):
        reason = (item.get("lock") or {}).get("reason")
        details["Locked"] = str(reason).replace("_", " ") if reason else "yes"
    for name, value in details.items():
        if value:
            print_line(f"{name}: {value}")
    print_line()
    print_line(str(item.get("body") or "No description provided."))
    if comments:
        for comment in comments:
            if comment.get("deleted"):
                continue
            print_line()
            edited = " • Edited" if comment.get("edited_at") else ""
            print_line(
                f"{discussion.login(comment.get('author'))} • {fuzzy_ago(comment.get('created_at'))}{edited}",
                style="bold",
            )
            print_line(str(comment.get("body") or "(hidden)"))
    if item.get("html_url"):
        print_line()
        print_line(f"View this issue on Ravenstash: {item['html_url']}")


@app.command("view")
@code_command
def issue_view(
    issue: str = typer.Argument(..., metavar=ISSUE_ARGUMENT_METAVAR, help="Issue number or URL."),
    comments: bool = typer.Option(False, "--comments", "-c", help="View issue comments."),
    web: bool = typer.Option(False, "--web", "-w", help="Open an issue in the browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Display the title, body, and other information about an issue."""
    selection = fields.selection(json_fields, ISSUE_FIELDS)
    ref, context = _select(issue, repo, account)
    item = _get(context, ref.number)
    if web:
        discussion.open_in_browser(item.get("html_url"), what=f"issue #{ref.number}")
        return
    if selection.active:
        selection.emit(complete(context, [item], discussion.needed_fields(selection))[0])
        return
    thread = _read_comments(context, ref.number) if comments and item.get("comments_count") else []
    _print_issue(item, thread)


# ── comment ──────────────────────────────────────────────────────────────────


def _last_own_comment(context: RepoContext, number: int) -> dict[str, Any]:
    handle = People(context).me()
    path = context.path("issues", number, "comments")
    own = [
        comment
        for comment in paging.list_items(context.client, path, limit=None)
        if not comment.get("deleted") and discussion.is_me(comment.get("author"), handle)
    ]
    if not own:
        raise CodeError(
            f"You have no comment on issue #{number}.",
            code="NoCommentFound",
            hint="Leave out --edit-last to add a new comment.",
        )
    return own[-1]


@app.command("comment")
@code_command
def issue_comment(
    issue: str = typer.Argument(..., metavar=ISSUE_ARGUMENT_METAVAR, help="Issue number or URL."),
    body: str | None = typer.Option(None, "--body", "-b", help="The comment body text."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from a file ("-" reads standard input).'
    ),
    editor: bool = typer.Option(
        False, "--editor", "-e", help="Open the text editor to write the body in."
    ),
    edit_last: bool = typer.Option(
        False, "--edit-last", help="Edit your last comment on the issue."
    ),
    delete_last: bool = typer.Option(
        False, "--delete-last", help="Delete your last comment on the issue."
    ),
    yes: bool = yes_option("Skip the confirmation prompt of --delete-last."),
    web: bool = typer.Option(
        False, "--web", "-w", help="Open the issue in the browser to comment."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Add a comment to an issue, or edit or delete your last one.

    Without a terminal, --body or --body-file is required.
    """
    sources = [
        name
        for name, given in (
            ("--body", body is not None),
            ("--body-file", body_file is not None),
            ("--editor", editor),
            ("--web", web),
            ("--delete-last", delete_last),
        )
        if given
    ]
    if len(sources) > 1:
        raise UsageError(f"Pass only one of {', '.join(sources)}.")
    if edit_last and (web or delete_last):
        raise UsageError("--edit-last does not go with --web or --delete-last.")
    ref, context = _select(issue, repo, account)
    item = _get(context, ref.number)
    if web:
        discussion.open_in_browser(item.get("html_url"), what=f"issue #{ref.number}")
        return
    if delete_last:
        comment = _last_own_comment(context, ref.number)
        confirm_prompt(
            f"Delete your last comment on {_label(context, item)}?",
            yes=yes,
            what="Deleting a comment",
        )
        context.client.delete(context.path("comments", comment["id"]))
        output.success(f"Deleted your last comment on {_label(context, item)}")
        return
    text = discussion.body_text(body, body_file)
    existing = _last_own_comment(context, ref.number) if edit_last else None
    if text is None:
        if not interactive():
            raise UsageError("Without a terminal, pass --body or --body-file.")
        text = edit_text(str(existing.get("body") or "") if existing else "")
    if not text.strip():
        raise UsageError("The comment is empty; nothing was sent.")
    if existing is not None:
        comment = context.client.patch(
            context.path("comments", existing["id"]), json={"body": text}
        ).json()
    else:
        comment = context.client.post(
            context.path("issues", ref.number, "comments"), json={"body": text}
        ).json()
    _mentions_note(comment)
    if output.is_json():
        fields.print_json(COMMENT_FIELDS.project(comment))
        return
    output.value(str(item.get("html_url") or f"#{ref.number}"), key="url")


# ── close / reopen ───────────────────────────────────────────────────────────


@app.command("close")
@code_command
def issue_close(
    issue: str = typer.Argument(..., metavar=ISSUE_ARGUMENT_METAVAR, help="Issue number or URL."),
    comment: str | None = typer.Option(None, "--comment", "-c", help="Leave a closing comment."),
    reason: str | None = typer.Option(
        None, "--reason", "-r", help='Reason for closing: completed or "not planned".'
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Close an issue."""
    state_reason = None
    if reason is not None:
        state_reason = CLOSE_REASONS.get(reason.strip().casefold())
        if state_reason is None:
            raise UsageError(f'Invalid reason "{reason}": use completed or "not planned".')
    ref, context = _select(issue, repo, account)
    item = _get(context, ref.number)
    if item.get("state") == "closed":
        output.warn(f"Issue {_label(context, item)} is already closed")
        return
    if comment:
        context.client.post(context.path("issues", ref.number, "comments"), json={"body": comment})
    payload: dict[str, Any] = {"state": "closed"}
    if state_reason:
        payload["state_reason"] = state_reason
    context.client.patch(context.path("issues", ref.number), json=payload)
    output.success(f"Closed issue {_label(context, item)}")


@app.command("reopen")
@code_command
def issue_reopen(
    issue: str = typer.Argument(..., metavar=ISSUE_ARGUMENT_METAVAR, help="Issue number or URL."),
    comment: str | None = typer.Option(None, "--comment", "-c", help="Add a reopening comment."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Reopen an issue."""
    ref, context = _select(issue, repo, account)
    item = _get(context, ref.number)
    if item.get("state") == "open":
        output.warn(f"Issue {_label(context, item)} is already open")
        return
    if comment:
        context.client.post(context.path("issues", ref.number, "comments"), json={"body": comment})
    context.client.patch(context.path("issues", ref.number), json={"state": "open"})
    output.success(f"Reopened issue {_label(context, item)}")


# ── edit ─────────────────────────────────────────────────────────────────────


@app.command("edit")
@code_command
def issue_edit(
    issues: list[str] = typer.Argument(
        ..., metavar="{NUMBERS|URLS}...", help="Issue numbers or URLs."
    ),
    title: str | None = typer.Option(None, "--title", "-t", help="Set the new title."),
    body: str | None = typer.Option(None, "--body", "-b", help="Set the new body."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from a file ("-" reads standard input).'
    ),
    add_labels: list[str] | None = typer.Option(None, "--add-label", help="Add labels by name."),
    remove_labels: list[str] | None = typer.Option(
        None, "--remove-label", help="Remove labels by name."
    ),
    add_assignees: list[str] | None = typer.Option(
        None, "--add-assignee", help='Add assigned people by their handle. Use "@me" for yourself.'
    ),
    remove_assignees: list[str] | None = typer.Option(
        None,
        "--remove-assignee",
        help='Remove assigned people by their handle. Use "@me" for yourself.',
    ),
    milestone: str | None = typer.Option(
        None, "--milestone", "-m", help="Edit the milestone the issue belongs to by name."
    ),
    remove_milestone: bool = typer.Option(
        False, "--remove-milestone", help="Remove the milestone association from the issue."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Edit one or more issues."""
    text = discussion.body_text(body, body_file)
    changes_text = title is not None or text is not None
    metadata = any(
        (add_labels, remove_labels, add_assignees, remove_assignees, milestone, remove_milestone)
    )
    if not changes_text and not metadata:
        raise UsageError(
            "Pass at least one change: --title, --body, --body-file, --add-label, --remove-label, "
            "--add-assignee, --remove-assignee, --milestone, or --remove-milestone."
        )
    if milestone and remove_milestone:
        raise UsageError("Pass either --milestone or --remove-milestone, not both.")
    if changes_text and len(issues) > 1:
        raise UsageError("--title and --body change one issue at a time.")
    refs = [discussion.parse_thread_ref(value) for value in issues]
    context = discussion.select_thread_repository(refs[0], repo, account=account, feature=FEATURE)
    for ref in refs[1:]:
        discussion.ensure_thread_of(ref, context)
    thread: dict[str, Any] = {}
    if metadata:
        people = People(context)
        thread = {
            "labels_add": discussion.split_values(add_labels) or None,
            "labels_remove": discussion.split_values(remove_labels) or None,
            "assignees_add": people.principals(add_assignees) or None,
            "assignees_remove": people.principals(remove_assignees) or None,
        }
        thread = {key: value for key, value in thread.items() if value}
        if milestone:
            thread["milestone"] = discussion.find_milestone(context, milestone)["number"]
        if remove_milestone:
            thread["milestone"] = None
    for ref in refs:
        if changes_text:
            patch = {
                key: value for key, value in (("title", title), ("body", text)) if value is not None
            }
            try:
                item = context.client.patch(context.path("issues", ref.number), json=patch).json()
            except ApiError as exc:
                raise _not_found(exc, context, ref.number) from exc
        else:
            item = _get(context, ref.number)
        if thread:
            context.client.patch(context.path("threads", ref.number), json=thread)
        output.value(str(item.get("html_url") or f"#{ref.number}"), key="url")


# ── lock / unlock ────────────────────────────────────────────────────────────


@app.command("lock")
@code_command
def issue_lock(
    issue: str = typer.Argument(..., metavar=ISSUE_ARGUMENT_METAVAR, help="Issue number or URL."),
    reason: str | None = typer.Option(
        None,
        "--reason",
        "-r",
        help="Optional reason for locking the conversation: off_topic, resolved, spam, too_heated.",
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Lock an issue's conversation: only people with triage access can comment."""
    if reason is not None and reason not in LOCK_REASONS:
        raise UsageError(f'Invalid reason "{reason}": use {", ".join(LOCK_REASONS)}.')
    ref, context = _select(issue, repo, account)
    item = _get(context, ref.number)
    current = (item.get("lock") or {}).get("reason")
    if item.get("locked") and (reason is None or reason == current):
        output.warn(f"Issue {_label(context, item)} is already locked")
        return
    context.client.put(
        context.path("threads", ref.number, "lock"), json={"reason": reason} if reason else None
    )
    how = f" as {reason.upper()}" if reason else ""
    output.success(f"Locked{how}: Issue {_label(context, item)}")


@app.command("unlock")
@code_command
def issue_unlock(
    issue: str = typer.Argument(..., metavar=ISSUE_ARGUMENT_METAVAR, help="Issue number or URL."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Unlock an issue's conversation."""
    ref, context = _select(issue, repo, account)
    item = _get(context, ref.number)
    if not item.get("locked"):
        output.warn(f"Issue {_label(context, item)} is already unlocked")
        return
    context.client.delete(context.path("threads", ref.number, "lock"))
    output.success(f"Unlocked: Issue {_label(context, item)}")


# ── status ───────────────────────────────────────────────────────────────────

STATUS_SECTIONS = (
    ("assigned", "assignee", "Issues assigned to you", "There are no issues assigned to you"),
    ("mentioned", "mention", "Issues mentioning you", "There are no issues mentioning you"),
    ("createdBy", "author", "Issues opened by you", "There are no issues opened by you"),
)


@app.command("status")
@code_command
def issue_status(
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
) -> None:
    """Show the open issues assigned to you, mentioning you, and opened by you."""
    selection = fields.selection(json_fields, ISSUE_FIELDS)
    context = select_repository(repo, account=account, feature=FEATURE)
    principal = People(context).principal(discussion.ME)
    sections: dict[str, list[dict[str, Any]]] = {}
    for key, param, _title, _empty in STATUS_SECTIONS:
        sections[key] = paging.list_items(
            context.client,
            context.path("issues"),
            {"state": "open", param: principal},
            limit=STATUS_LIMIT,
        )
    if selection.active:
        needed = discussion.needed_fields(selection)
        fields.print_json(
            {
                key: [selection.project(item) for item in complete(context, items, needed)]
                for key, items in sections.items()
            }
        )
        return
    print_line()
    print_line(f"Relevant issues in {context.full_name}")
    for key, _param, title, empty in STATUS_SECTIONS:
        print_line()
        print_line(title, style="bold")
        if not sections[key]:
            print_line(f"  {empty}")
            continue
        for item in sections[key]:
            labels = _labels_text(item)
            print_line(
                f"  #{item['number']}  {item.get('title', '')}"
                + (f"  ({labels})" if labels else "")
                + f"  {fuzzy_ago(item.get('updated_at'))}"
            )
    print_line()
