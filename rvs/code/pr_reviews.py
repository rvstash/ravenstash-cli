"""One review and the line comments of pull requests: ``pr review view|dismiss``, ``pr review-comment``.

gh submits reviews with ``gh pr review`` and has no command for one review or
for line comments; these follow its shapes. ``pr review view`` and
``pr review dismiss`` share the ``review`` word with gh's ``pr review [PR]``:
:class:`PullRequestGroup` sends them to their own (hidden) commands, so a
branch named ``view`` or ``dismiss`` is named by its pull request's number.

JSON field names follow gh: a review has the fields of ``pr view --json
reviews``; a line comment those of GitHub's GraphQL ``PullRequestReviewComment``
(``diffSide`` is ``RIGHT`` for the head's version of the file, ``LEFT`` for
the base's).
"""

from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..groups import ProductGroup
from ..identity import COMMAND
from . import diffs, errors, fields, gitlocal, paging
from .cli import CodeTyper, account_option, interactive, profile_option, repo_option
from .discussion import body_text, listing, login, mentions_note, print_line, with_hint
from .errors import CodeError, UsageError, code_command
from .meta import FEATURE_PULLS, FEATURE_REVIEW_COMMENTS, require_feature
from .pulls import REVIEW_FIELDS, PullTarget, pull_argument, review_state, select_pull
from .selectors import RepoContext, select_repository


DISMISSAL_MESSAGE_MAX = 500
COMMENT_BODY_MAX = 65536
_REVIEW_VERBS = {"view": "review-view", "dismiss": "review-dismiss"}


class PullRequestGroup(ProductGroup):
    """``pr``: ``review view`` and ``review dismiss`` run their own commands."""

    def resolve_command(self, ctx: typer.Context, args: list[str]) -> Any:
        if len(args) >= 2 and args[0] == "review" and args[1] in _REVIEW_VERBS:
            command = self.get_command(ctx, _REVIEW_VERBS[args[1]])
            if command is not None:
                return f"review {args[1]}", command, args[2:]
        return super().resolve_command(ctx, args)


# ── Mappings ─────────────────────────────────────────────────────────────────

_SIDES = {"head": "RIGHT", "base": "LEFT"}


def review_comment(value: dict[str, Any]) -> dict[str, Any]:
    side = value.get("side")
    return {
        "author": fields.person(value.get("author")),
        "body": value.get("body"),
        "commit": {"oid": value.get("commit_oid")},
        "createdAt": fields.moment(value.get("created_at")),
        "diffSide": _SIDES.get(str(side), fields.upper(side)),
        "id": value.get("id"),
        "isDeleted": bool(value.get("deleted")),
        "isOutdated": bool(value.get("outdated")),
        "isResolved": bool(value.get("resolved")),
        "lastEditedAt": fields.moment(value.get("edited_at")),
        "line": value.get("line"),
        "originalCommit": {"oid": value.get("original_commit_oid")},
        "originalLine": value.get("original_line"),
        "originalStartLine": value.get("original_start_line"),
        "path": value.get("path"),
        "pullRequestNumber": value.get("pull_request_number"),
        "reviewId": value.get("review_id"),
        "startLine": value.get("start_line"),
        "threadId": value.get("thread_id"),
    }


REVIEW_COMMENT_FIELDS = fields.mapped_field_set("pull-request-review-comment", review_comment)


def location(comment: dict[str, Any]) -> str:
    """``path:line`` or ``path:start-line`` of a line comment's current place."""
    start, line = comment.get("start_line"), comment.get("line")
    lines = f"{start}-{line}" if start is not None and start != line else f"{line}"
    return f"{comment.get('path')}:{lines}"


def _flags(comment: dict[str, Any]) -> list[str]:
    return [
        word
        for word, on in (
            ("deleted", comment.get("deleted")),
            ("resolved", comment.get("resolved")),
            ("outdated", comment.get("outdated")),
        )
        if on
    ]


def _shown_body(text: object, width: int = 60) -> str:
    """The text of a comment in a listing: in a terminal, the start of its first line."""
    text = str(text or "").strip()
    if not diffs.stdout_is_terminal():
        return text
    line = text.split("\n", 1)[0]
    return line if len(line) <= width else line[: width - 1] + "…"


# ── pr review view, pr review dismiss ────────────────────────────────────────

_REVIEW_ARGUMENTS = "[PR] REVIEW-ID"
_REVIEW_HELP = (
    "The review's ID, after the pull request (its number, web address, or head branch). "
    "Default pull request: the current branch's."
)
_REVIEW_VERB_TEXT = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "requested changes on",
    "COMMENTED": "reviewed",
    "DISMISSED": "reviewed",
}


def _review_arguments(values: list[str]) -> tuple[str | None, str]:
    """``[PR] REVIEW-ID``: one value is the review of the current branch's pull request."""
    if len(values) == 1:
        return None, values[0]
    if len(values) == 2:
        return values[0], values[1]
    raise UsageError(f"Pass {_REVIEW_ARGUMENTS}: at most a pull request and one review ID.")


def _review_target(
    values: list[str], repo: str | None, account: str | None, profile: str | None
) -> tuple[PullTarget, str]:
    pull, review_id = _review_arguments(values)
    require_feature(FEATURE_REVIEW_COMMENTS, profile)
    return select_pull(pull, repo, account=account, profile=profile), review_id


def _dated(text: str, value: object) -> str:
    """*text* and its date after a bullet, or *text* alone without a readable date."""
    when = output.utc_time(value)
    return f"{text} • {when}" if when else text


@code_command
def review_view(
    values: list[str] = typer.Argument(
        ..., metavar=_REVIEW_ARGUMENTS, help=_REVIEW_HELP, show_default=False
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show one submitted review of a pull request, and its dismissal."""
    selection = fields.selection(json_fields, REVIEW_FIELDS)
    target, review_id = _review_target(values, repo, account, profile)
    review = target.context.client.get(target.path("reviews", review_id)).json()
    if selection.active:
        selection.emit(review)
        return
    state = str(review_state(review))
    verb = _REVIEW_VERB_TEXT.get(state, "reviewed")
    print_line(
        _dated(
            f"{login(review.get('author'))} {verb} {target.label}",
            review.get("submitted_at") or review.get("created_at"),
        ),
        style="bold",
    )
    pairs: dict[str, Any] = {
        "state": state,
        "commit": str(review.get("commit_oid") or "")[:12] or None,
        "line comments": review.get("comments_count"),
    }
    if review.get("dismissed"):
        dismissed_by = review.get("dismissed_by")
        pairs["dismissed"] = _dated(f"by {login(dismissed_by)}", review.get("dismissed_at"))
        pairs["reason"] = review.get("dismissal_reason")
    output.kv(pairs)
    body = str(review.get("body") or "")
    if body.strip():
        print_line()
        for line in body.splitlines():
            print_line(f"  {line}")
    if review.get("comments_count"):
        print_line()
        output.note(f"Its line comments: `{COMMAND} code pr review-comment list {target.number}`.")


@code_command
def review_dismiss(
    values: list[str] = typer.Argument(
        ..., metavar=_REVIEW_ARGUMENTS, help=_REVIEW_HELP, show_default=False
    ),
    message: str = typer.Option(
        ..., "--message", "-m", help="Why the review no longer counts; the timeline shows it."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Dismiss an approval or a change request, so that it no longer counts."""
    _review_arguments(values)
    if not message.strip():
        raise UsageError("--message cannot be empty.")
    if len(message) > DISMISSAL_MESSAGE_MAX:
        raise UsageError(f"--message takes at most {DISMISSAL_MESSAGE_MAX} characters.")
    target, review_id = _review_target(values, repo, account, profile)
    try:
        review = target.context.client.put(
            target.path("reviews", review_id, "dismissals"), json={"message": message}
        ).json()
    except ApiError as exc:
        if exc.status_code == 422:
            raise with_hint(
                exc, "Only an approval or a change request can be dismissed.", statuses=(422,)
            ) from None
        raise with_hint(exc, "The review is dismissed already.") from None
    if output.is_json():
        fields.JsonSelection(REVIEW_FIELDS).emit(review)
        return
    output.success(f"Dismissed review {review_id} of {target.label}")


# ── pr review-comment ────────────────────────────────────────────────────────

comment_app = CodeTyper(
    name="review-comment",
    help="List, view, and reply to the line comments of pull requests.",
)


@comment_app.command("list")
@code_command
def comment_list(
    value: str | None = pull_argument(),
    every: bool = typer.Option(
        False, "--all", "-a", help="The line comments of every pull request of the Git repository."
    ),
    limit: int = paging.limit_option(noun="line comments"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List the line comments of a pull request, or with --all of every one, oldest first.

    Replies are listed with the comments they answer; a deleted comment keeps
    its place without its text.
    """
    selection = fields.selection(json_fields, REVIEW_COMMENT_FIELDS)
    if every and value is not None:
        raise UsageError("Pass either a pull request or --all, not both.")
    require_feature(FEATURE_REVIEW_COMMENTS, profile)
    if every:
        context = select_repository(repo, account=account, profile=profile, feature=FEATURE_PULLS)
        path, where = context.path("review-comments"), f"in {context.full_name}"
    else:
        target = select_pull(value, repo, account=account, profile=profile)
        context = target.context
        path, where = target.path("review-comments"), f"on {target.label}"
    items = paging.list_items(context.client, path, limit=limit)
    if selection.active:
        selection.emit_list(items)
        return
    if not items:
        output.note(f"No line comments found {where}.")
        return
    columns = ["ID", *(["PULL REQUEST"] if every else []), "LOCATION", "AUTHOR", "COMMENT", "INFO"]
    rows = [
        [
            str(item.get("id") or ""),
            *([f"#{item.get('pull_request_number')}"] if every else []),
            location(item),
            login(item.get("author")),
            "(deleted)" if item.get("deleted") else _shown_body(item.get("body")),
            ", ".join(_flags(item)),
        ]
        for item in items
    ]
    listing(columns, rows, heading=f"Showing {len(items)} line comments {where}")


def _comment(context: RepoContext, comment_id: str) -> dict[str, Any]:
    return context.client.get(context.path("review-comments", comment_id)).json()


@comment_app.command("view")
@code_command
def comment_view(
    comment_id: str = typer.Argument(..., metavar="COMMENT-ID", help="The line comment's ID."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show one line comment, where it is in the diff, and its thread's state."""
    selection = fields.selection(json_fields, REVIEW_COMMENT_FIELDS)
    require_feature(FEATURE_REVIEW_COMMENTS, profile)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_PULLS)
    comment = _comment(context, comment_id)
    if selection.active:
        selection.emit(comment)
        return
    number = comment.get("pull_request_number")
    print_line(
        _dated(
            f"{login(comment.get('author'))} commented on {location(comment)} in "
            f"{context.full_name}#{number}",
            comment.get("created_at"),
        ),
        style="bold",
    )
    pairs: dict[str, Any] = {
        "side": "base" if comment.get("side") == "base" else "head",
        "commit": str(comment.get("commit_oid") or "")[:12] or None,
        "thread": comment.get("thread_id"),
        "review": comment.get("review_id") or "none (a reply posted on its own)",
        "state": ", ".join(_flags(comment)) or None,
        "edited": output.utc_time(comment.get("edited_at")),
    }
    if comment.get("outdated"):
        original_line = comment.get("original_line")
        original_start = comment.get("original_start_line")
        lines = (
            f"{original_start}-{original_line}"
            if original_start is not None and original_start != original_line
            else f"{original_line}"
        )
        commit = str(comment.get("original_commit_oid") or "")[:12]
        pairs["written on"] = f"line {lines} at {commit}"
    output.kv(pairs)
    print_line()
    for line in str(comment.get("body") or "").splitlines():
        print_line(f"  {line}")


@comment_app.command("reply")
@code_command
def comment_reply(
    comment_id: str = typer.Argument(
        ..., metavar="COMMENT-ID", help="The line comment to reply to, or any reply in its thread."
    ),
    body: str | None = typer.Option(None, "--body", "-b", help="The text of the reply."),
    body_file: str | None = typer.Option(
        None, "--body-file", "-F", help='Read body text from file (use "-" for standard input).'
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Reply in a line comment's thread; the reply is posted at once."""
    text = body_text(body, body_file)
    if text is None and not interactive():
        raise UsageError("Without a terminal, pass --body or --body-file.")
    require_feature(FEATURE_REVIEW_COMMENTS, profile)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE_PULLS)
    comment = _comment(context, comment_id)
    if text is None:
        text = gitlocal.edit_text("", filename="PULL_REQUEST_REVIEW_COMMENT.md")
    if not text.strip():
        raise UsageError("The reply is empty; nothing was sent.")
    if len(text) > COMMENT_BODY_MAX:
        raise UsageError(f"A reply takes at most {COMMENT_BODY_MAX} characters.")
    number = comment.get("pull_request_number")
    if not isinstance(number, int):
        raise CodeError(
            "Ravenstash did not say which pull request the comment belongs to.",
            code=errors.INVALID_RESPONSE,
        )
    path = context.path("pulls", number, "review-comments", comment_id, "replies")
    try:
        reply = context.client.post(path, json={"body": text}).json()
    except ApiError as exc:
        if exc.code != "ConversationLocked":
            raise
        raise with_hint(
            exc,
            "Only people with triage access can reply in a locked conversation.",
            statuses=(403,),
        ) from None
    mentions_note(reply)
    if output.is_json():
        fields.JsonSelection(REVIEW_COMMENT_FIELDS).emit(reply)
        return
    output.success(
        f"Replied to {comment_id} on {location(comment)} in {context.full_name}#{number}"
    )
