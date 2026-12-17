"""Pull requests for `rvs code pr`: gh's JSON fields, selection, and lookups.

A pull request is named as gh names it: a number (``7`` or ``#7``), its web
address, a head branch, or nothing for the current branch's pull request. Its
JSON fields are gh's (``number``, ``headRefName``, ``statusCheckRollup``...):

- :data:`PULL_FIELDS` come from one pull request object and are what listings,
  `pr status`, and changes print;
- :data:`PULL_VIEW_FIELDS` add the fields `pr view` reads from other routes
  (files, commits, reviews, comments, checks), fetched only when asked for.

People are named by handle (or ``@me``) and sent as the ``principal_id`` the
Git repository's people search gives; milestones are named by title.
"""

import re
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..api import platform_path
from ..client import ApiError
from . import errors, fields, gitlocal
from .client import repository_path
from .errors import CodeError, UsageError
from .fields import key, person, upper
from .meta import FEATURE_PULLS
from .paging import list_items
from .selectors import RepoContext, ResolvedRepository, select_repository


if TYPE_CHECKING:
    from pathlib import Path


# ── Field mappings ───────────────────────────────────────────────────────────

_MERGEABLE = {
    "clean": "MERGEABLE",
    "conflicts": "CONFLICTING",
    "error": "UNKNOWN",
    "timeout": "UNKNOWN",
    "unknown": "UNKNOWN",
}
_REVIEW_STATES = {"approved": "APPROVED", "changes_requested": "CHANGES_REQUESTED"}
_CHECK_BUCKETS = {"success": "pass", "failure": "fail", "error": "fail", "pending": "pending"}


def people(values: object) -> list[dict[str, Any]]:
    items = values if isinstance(values, list) else []
    return [found for value in items if (found := person(value)) is not None]


def label(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "color": value.get("color"),
        "description": value.get("description") or "",
        "id": value.get("id"),
        "name": value.get("name"),
    }


def milestone(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "dueOn": value.get("due_on"),
        "number": value.get("number"),
        "title": value.get("title"),
    }


def mergeable(value: object) -> object:
    if value is None:
        return "UNKNOWN"
    return _MERGEABLE.get(value, upper(value)) if isinstance(value, str) else value


def _auto_merge(pr: dict[str, Any]) -> dict[str, Any] | None:
    auto = pr.get("auto_merge")
    if not isinstance(auto, dict):
        return None
    return {
        "commitBody": auto.get("commit_message"),
        "commitHeadline": auto.get("commit_title"),
        "enabledAt": auto.get("enabled_at"),
        "enabledBy": person(auto.get("enabled_by")),
        "mergeMethod": upper(auto.get("method")),
    }


def _head_repository(pr: dict[str, Any]) -> dict[str, Any] | None:
    if pr.get("head_repository_ref") is None:
        repository = pr.get("_repository") or {}
        return {"id": repository.get("ref"), "name": repository.get("name")}
    head = pr.get("head_repository")
    if not isinstance(head, dict) or head.get("deleted"):
        return None
    return {"id": head.get("ref"), "name": head.get("name")}


def _head_repository_owner(pr: dict[str, Any]) -> dict[str, Any] | None:
    if pr.get("head_repository_ref") is None:
        namespace = (pr.get("_repository") or {}).get("namespace") or {}
        return {"id": namespace.get("ref"), "login": namespace.get("name")}
    head = pr.get("head_repository")
    if not isinstance(head, dict) or head.get("deleted") or not head.get("namespace_name"):
        return None
    return {"id": None, "login": head.get("namespace_name")}


def _lock_reason(pr: dict[str, Any]) -> object:
    lock = pr.get("lock")
    return upper(lock.get("reason")) if isinstance(lock, dict) else None


def review_state(review: dict[str, Any]) -> object:
    if review.get("dismissed"):
        return "DISMISSED"
    state = review.get("state")
    return "COMMENTED" if state == "commented" else upper(state)


def review(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "author": person(value.get("author")),
        "body": value.get("body") or "",
        "commit": {"oid": value.get("commit_oid")},
        "id": value.get("id"),
        "state": review_state(value),
        "submittedAt": value.get("submitted_at"),
    }


def comment(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "author": person(value.get("author")),
        "body": value.get("body") or "",
        "createdAt": value.get("created_at"),
        "id": value.get("id"),
        "isMinimized": bool(value.get("hidden")),
    }


def _commit(value: dict[str, Any]) -> dict[str, Any]:
    message = str(value.get("message") or "")
    _, _, rest = message.partition("\n")
    author = value.get("author") or {}
    committer = value.get("committer") or {}
    return {
        "authoredDate": author.get("date"),
        "authors": [{"email": author.get("email"), "name": author.get("name")}],
        "committedDate": committer.get("date"),
        "messageBody": rest.strip(),
        "messageHeadline": value.get("summary") or message.split("\n", 1)[0],
        "oid": value.get("sha"),
    }


def check_bucket(state: object) -> str:
    """gh's check bucket of a commit status: pass, fail, or pending."""
    return _CHECK_BUCKETS.get(str(state), "pending")


def status_context(entry: dict[str, Any]) -> dict[str, Any]:
    """A commit status as an entry of gh's ``statusCheckRollup``."""
    return {
        "__typename": "StatusContext",
        "context": entry.get("context"),
        "description": entry.get("description"),
        "isRequired": bool(entry.get("required")),
        "startedAt": entry.get("created_at"),
        "state": upper(entry.get("state")),
        "targetUrl": entry.get("target_url"),
    }


def merge_state_status(pr: dict[str, Any]) -> object:
    """gh's ``mergeStateStatus`` from the merge status Code reports."""
    status = pr.get("_merge_status")
    if not isinstance(status, dict):
        return "UNKNOWN"
    blockers = set(status.get("blockers") or [])
    if status.get("is_draft") or "draft" in blockers:
        return "DRAFT"
    if "conflicts" in blockers or status.get("mergeable") == "conflicts":
        return "DIRTY"
    if status.get("mergeable") in {None, "unknown", "timeout", "error"} and not blockers:
        return "UNKNOWN"
    if blockers or not status.get("can_merge"):
        return "BLOCKED"
    checks = (status.get("status_checks") or {}).get("state")
    return "UNSTABLE" if checks in {"failure", "error", "pending"} else "CLEAN"


def _files(pr: dict[str, Any]) -> list[dict[str, Any]]:
    return list(pr.get("_files") or [])


PULL_FIELD_EXTRACTORS: dict[str, fields.Extractor] = {
    "activeLockReason": _lock_reason,
    "assignees": lambda r: people(r.get("assignees")),
    "author": lambda r: person(r.get("author")),
    "autoMergeRequest": _auto_merge,
    "baseRefName": key("base_ref"),
    "baseRefOid": key("base_oid"),
    "body": lambda r: r.get("body") or "",
    "closed": lambda r: r.get("state") in {"closed", "merged"},
    "closedAt": key("closed_at"),
    "createdAt": key("created_at"),
    "headRefName": key("head_ref"),
    "headRefOid": key("head_oid"),
    "headRepository": _head_repository,
    "headRepositoryOwner": _head_repository_owner,
    "isCrossRepository": lambda r: r.get("head_repository_ref") is not None,
    "isDraft": lambda r: bool(r.get("is_draft")),
    "labels": lambda r: [label(item) for item in r.get("labels") or []],
    "locked": lambda r: bool(r.get("locked")),
    "maintainerCanModify": lambda r: bool(r.get("maintainer_can_modify")),
    "mergeCommit": lambda r: {"oid": r["merge_commit_oid"]} if r.get("merge_commit_oid") else None,
    "mergeable": lambda r: mergeable(r.get("mergeable")),
    "mergedAt": key("merged_at"),
    "mergedBy": lambda r: person(r.get("merged_by")),
    "milestone": lambda r: milestone(r.get("milestone")),
    "number": key("number"),
    "reviewDecision": lambda r: upper(r.get("review_decision")) or "",
    "reviewRequests": lambda r: people(r.get("requested_reviewers")),
    "state": lambda r: upper(r.get("state")),
    "title": key("title"),
    "updatedAt": key("updated_at"),
    "url": key("html_url"),
}

# Fields a listing's summary object carries; the others need the pull request itself.
SUMMARY_FIELDS = frozenset(
    {
        "assignees",
        "author",
        "baseRefName",
        "closed",
        "closedAt",
        "createdAt",
        "headRefName",
        "headRefOid",
        "isCrossRepository",
        "isDraft",
        "labels",
        "locked",
        "mergedAt",
        "milestone",
        "number",
        "state",
        "title",
        "updatedAt",
    }
)

PULL_FIELDS = fields.field_set("pull-request", PULL_FIELD_EXTRACTORS)

# `pr view` only: each group of fields is read from one more route when asked for.
_VIEW_EXTRACTORS: dict[str, fields.Extractor] = {
    "additions": lambda r: sum(int(f.get("additions") or 0) for f in _files(r)),
    "changedFiles": lambda r: len(_files(r)),
    "comments": lambda r: [comment(c) for c in r.get("_comments") or [] if not c.get("deleted")],
    "commits": lambda r: [_commit(c) for c in r.get("_commits") or []],
    "deletions": lambda r: sum(int(f.get("deletions") or 0) for f in _files(r)),
    "files": lambda r: [
        {"additions": f.get("additions"), "deletions": f.get("deletions"), "path": f.get("path")}
        for f in _files(r)
    ],
    "latestReviews": lambda r: [review(item) for item in latest_reviews(r.get("_reviews") or [])],
    "mergeStateStatus": merge_state_status,
    "reviews": lambda r: [review(item) for item in r.get("_reviews") or []],
    "statusCheckRollup": lambda r: [
        status_context(entry)
        for entry in ((r.get("_merge_status") or {}).get("status_checks") or {}).get("statuses")
        or []
    ],
}
PULL_VIEW_FIELDS = fields.field_set(
    "pull-request-view", {**PULL_FIELD_EXTRACTORS, **_VIEW_EXTRACTORS}
)
_VIEW_SOURCES: dict[str, tuple[str, ...]] = {
    "files": ("additions", "changedFiles", "deletions", "files"),
    "commits": ("commits",),
    "reviews": ("latestReviews", "reviews"),
    "comments": ("comments",),
    "merge-status": ("mergeStateStatus", "statusCheckRollup"),
}

REVIEW_FIELDS = fields.field_set(
    "pull-request-review",
    {name: (lambda n: lambda r: review(r)[n])(name) for name in review({})},
)
COMMENT_FIELDS = fields.field_set(
    "pull-request-comment",
    {name: (lambda n: lambda r: comment(r)[n])(name) for name in comment({})},
)
CHECK_FIELDS = fields.field_set(
    "pull-request-check",
    {
        "bucket": lambda r: check_bucket(r.get("state")),
        "description": key("description"),
        "isRequired": lambda r: bool(r.get("required")),
        "link": key("target_url"),
        "name": key("context"),
        "startedAt": key("created_at"),
        "state": lambda r: upper(r.get("state")),
    },
)
FILE_FIELDS = fields.field_set(
    "pull-request-file",
    {
        "additions": key("additions"),
        "changeType": lambda r: upper(r.get("status")),
        "deletions": key("deletions"),
        "isBinary": lambda r: bool(r.get("binary")),
        "patch": key("patch"),
        "path": key("path"),
        "previousPath": key("old_path"),
    },
)
MERGE_FIELDS = fields.field_set(
    "pull-request-merge",
    {
        "bypassed": lambda r: bool(r.get("bypassed")),
        "headBranchDeleted": lambda r: bool(r.get("head_branch_deleted")),
        "headBranchError": lambda r: (
            {
                "code": r["head_branch_error"].get("code"),
                "message": r["head_branch_error"].get("message"),
            }
            if isinstance(r.get("head_branch_error"), dict)
            else None
        ),
        "merged": lambda r: bool(r.get("merged")),
        "method": lambda r: upper(r.get("method")),
        "pullRequest": lambda r: PULL_FIELDS.project(r["pull_request"]),
        "sha": key("sha"),
    },
)


def latest_reviews(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The last review of each reviewer, in the order of those reviews."""
    latest: dict[str, dict[str, Any]] = {}
    for item in reviews:
        author = item.get("author") or {}
        latest.pop(str(author.get("principal_id")), None)
        latest[str(author.get("principal_id"))] = item
    return list(latest.values())


# ── Selecting a pull request ─────────────────────────────────────────────────

_NUMBER_RE = re.compile(r"^#?(\d+)$")
_URL_NUMBER_RE = re.compile(r"/pull/(\d+)(?:/[^?#]*)?(?:[?#].*)?$")


@dataclass(frozen=True)
class PullTarget:
    """The Git repository and the pull request a targeted command acts on."""

    context: RepoContext
    pull: dict[str, Any]

    @property
    def number(self) -> int:
        return int(self.pull["number"])

    @property
    def label(self) -> str:
        """``namespace/repo#N``, as gh names a pull request in its messages."""
        return f"{self.context.full_name}#{self.number}"

    def path(self, *parts: str | int) -> str:
        return self.context.path("pulls", self.number, *parts)

    def decorated(self) -> dict[str, Any]:
        return decorate(self.pull, self.context)


def decorate(pull: dict[str, Any], context: RepoContext) -> dict[str, Any]:
    """Give a pull request object its Git repository, for the head repository fields."""
    return {**pull, "_repository": context.repository}


def _web_prefix(url: str) -> str:
    return url.rstrip("/").casefold()


def _context_for_url(url: str, repo: str | None, **selection: Any) -> tuple[RepoContext, int]:
    match = _URL_NUMBER_RE.search(url)
    if match is None or "://" not in url:
        raise UsageError(
            f"{url} is not the web address of a pull request.",
            hint="Pass the pull request's number, its web address, or its head branch.",
        )
    prefix = url[: match.start()]
    if repo:
        context = select_repository(repo, feature=FEATURE_PULLS, **selection)
    else:
        parts = [part for part in prefix.split("://", 1)[1].split("/")[1:] if part]
        if len(parts) < 2:
            raise UsageError(f"{url} is not the web address of a pull request.")
        context = select_repository("/".join(parts[-2:]), feature=FEATURE_PULLS, **selection)
    web = context.repository.get("html_url")
    if not isinstance(web, str) or _web_prefix(web) != _web_prefix(prefix):
        raise UsageError(
            f"{url} is not a pull request of {context.full_name}.",
            hint="Pass -R with the Git repository the pull request belongs to.",
        )
    return context, int(match.group(1))


def fetch_pull(context: RepoContext, number: int) -> dict[str, Any]:
    try:
        return context.client.get(context.path("pulls", number)).json()
    except ApiError as exc:
        raise errors.from_api_error(
            exc,
            not_found_hint=(
                f"Check the number with `rvs code pr list -R {context.full_name} -s all`."
            ),
        ) from exc


def parent_context(context: RepoContext) -> RepoContext | None:
    """The fork's parent, when the selected Git repository is a fork."""
    parent = context.repository.get("parent")
    if not context.repository.get("is_fork") or not isinstance(parent, dict):
        return None
    ref = parent.get("ref")
    if not isinstance(ref, str):
        return None
    repository = context.client.get(repository_path(ref)).json()
    resolved = ResolvedRepository(
        repository=repository,
        selector=context.resolved.selector,
        canonical_path=fields.full_name(repository),
    )
    return RepoContext(context.profile, context.client, resolved)


def branch_pull(
    context: RepoContext, branch: str, *, fork_aware: bool = True
) -> tuple[RepoContext, dict[str, Any]] | None:
    """The newest pull request whose head is *branch*: open ones first.

    In a fork found from the checkout's remote, a pull request into the fork's
    parent from this branch counts too, as gh finds it.
    """
    for state in ("open", "all"):
        found = list_items(
            context.client, context.path("pulls"), {"head": branch, "state": state}, limit=1
        )
        if found:
            return context, fetch_pull(context, int(found[0]["number"]))
    if not fork_aware:
        return None
    parent = parent_context(context)
    if parent is None:
        return None
    for state in ("open", "all"):
        candidates = list_items(parent.client, parent.path("pulls"), {"state": state}, limit=100)
        for item in candidates:
            if item.get("head_repository_ref") == context.ref and item.get("head_ref") == branch:
                return parent, fetch_pull(parent, int(item["number"]))
    return None


def select_pull(
    value: str | None,
    repo: str | None,
    *,
    account: str | None = None,
    profile: str | None = None,
    cwd: str | Path | None = None,
) -> PullTarget:
    """Resolve gh's ``[<number> | <url> | <branch>]`` argument to a pull request.

    Without a value, the current branch's pull request.
    """
    selection: dict[str, Any] = {"account": account, "profile": profile, "cwd": cwd}
    if value is not None and "://" in value:
        context, number = _context_for_url(value.strip(), repo, **selection)
        return PullTarget(context, fetch_pull(context, number))
    number_match = _NUMBER_RE.match(value.strip()) if value is not None else None
    context = select_repository(repo, feature=FEATURE_PULLS, **selection)
    if number_match is not None:
        return PullTarget(context, fetch_pull(context, int(number_match.group(1))))
    branch = value.strip() if value is not None else gitlocal.current_branch(cwd)
    if not branch:
        raise UsageError(
            "Not on a branch; pass a pull request number, web address, or branch.",
            hint="Check out the pull request's branch, or name the pull request.",
        )
    found = branch_pull(context, branch, fork_aware=not repo)
    if found is None:
        raise CodeError(
            f'No pull requests found for branch "{branch}" in {context.full_name}.',
            code=errors.NOT_FOUND,
            hint="Create one with `rvs code pr create`, or name the pull request by number.",
        )
    return PullTarget(*found)


# ── People and milestones ────────────────────────────────────────────────────


class People:
    """Handles (or ``@me``) to the ``principal_id`` Code takes, for one Git repository."""

    def __init__(self, context: RepoContext) -> None:
        self.context = context
        self._ids: dict[str, str] = {}
        self._me: str | None = None

    def my_handle(self) -> str:
        if self._me is None:
            identity = self.context.client.get(platform_path("me")).json()
            user = identity.get("user") if isinstance(identity, dict) else None
            handle = user.get("handle") if isinstance(user, dict) else None
            if not handle:
                raise CodeError(
                    "@me needs a signed-in person; this credential has no personal handle.",
                    code="PersonRequired",
                    hint="Name the person by handle instead.",
                )
            self._me = str(handle)
        return self._me

    def principal_id(self, login: str) -> str:
        name = self.my_handle() if login.strip() == "@me" else login.strip().lstrip("@")
        folded = name.casefold()
        if folded in self._ids:
            return self._ids[folded]
        if not name:
            raise UsageError("A person's handle cannot be empty.")
        matches = list_items(
            self.context.client, self.context.path("people"), {"q": name}, limit=100
        )
        for item in matches:
            if str(item.get("handle") or "").casefold() == folded:
                self._ids[folded] = str(item["principal_id"])
                return self._ids[folded]
        raise CodeError(
            f"No one with the handle {name} can read {self.context.full_name}.",
            code=errors.NOT_FOUND,
            hint="Reviewers and assignees are people who can read the Git repository.",
            details={"handle": name},
        )

    def principal_ids(self, logins: list[str]) -> list[str]:
        return list(dict.fromkeys(self.principal_id(login) for login in logins))

    def my_principal_id(self) -> str:
        return self.principal_id("@me")


def split_values(values: list[str] | None) -> list[str]:
    """Repeated and comma-separated option values, trimmed, in order, without repeats."""
    found: list[str] = []
    for value in values or []:
        found.extend(part.strip() for part in value.split(",") if part.strip())
    return list(dict.fromkeys(found))


def milestone_number(context: RepoContext, title: str) -> int:
    """The number of the milestone titled *title* (case-insensitive)."""
    wanted = title.strip().casefold()
    milestones = list_items(
        context.client, context.path("milestones"), {"state": "all"}, limit=None
    )
    for item in milestones:
        if str(item.get("title", "")).casefold() == wanted:
            return int(item["number"])
    raise CodeError(
        f'No milestone "{title}" in {context.full_name}.',
        code=errors.NOT_FOUND,
        hint="Milestones are named by title.",
    )


# ── Text input ───────────────────────────────────────────────────────────────


def read_body_file(path: str) -> str:
    """``-F/--body-file``: a file's text, or standard input for ``-``."""
    if path == "-":
        return sys.stdin.read()
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise UsageError(f"Could not read {path}: {exc.strerror or exc}") from exc


def body_text(body: str | None, body_file: str | None) -> str | None:
    """The text of ``-b/--body`` or ``-F/--body-file``; both together are a usage error."""
    if body is not None and body_file is not None:
        raise UsageError("Specify only one of --body or --body-file.")
    if body_file is not None:
        return read_body_file(body_file)
    return body


# ── Human output ─────────────────────────────────────────────────────────────


def state_word(pull: dict[str, Any]) -> str:
    state = str(pull.get("state") or "")
    if state == "open" and pull.get("is_draft"):
        return "Draft"
    return {"open": "Open", "closed": "Closed", "merged": "Merged"}.get(state, state.title())


def login(value: object) -> str:
    found = person(value)
    return str(found["login"]) if found else "ghost"


def checks_summary(rollup: object) -> str | None:
    return (
        {
            "success": "Checks passing",
            "failure": "Checks failing",
            "pending": "Checks pending",
        }.get(str(rollup))
        if rollup
        else None
    )


def review_summary(decision: object) -> str | None:
    return (
        {
            "approved": "Approved",
            "changes_requested": "Changes requested",
            "review_required": "Review required",
        }.get(str(decision))
        if decision
        else None
    )


def head_label(pull: dict[str, Any]) -> str:
    """The head branch, with its fork's ``namespace/repo:`` for a fork's pull request."""
    head = pull.get("head_repository")
    branch = str(pull.get("head_ref") or "")
    if pull.get("head_repository_ref") and isinstance(head, dict) and head.get("name"):
        return f"{head.get('namespace_name')}/{head.get('name')}:{branch}"
    return branch


def emit_pull(pull: dict[str, Any], context: RepoContext) -> None:
    """Print a changed pull request under root ``--json``, with every field of a listing."""
    fields.JsonSelection(PULL_FIELDS).emit(decorate(pull, context))


def view_sources(names: tuple[str, ...]) -> list[str]:
    """The extra routes `pr view` reads for the selected fields."""
    return [source for source, provided in _VIEW_SOURCES.items() if set(provided) & set(names)]
