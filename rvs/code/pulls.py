"""Pull requests for `rvs code pr`: gh's JSON fields, selection, and lookups.

A pull request is named as gh names it: a number (``7`` or ``#7``), its web
address, a head branch, or nothing for the current branch's pull request. Its
JSON fields are gh's (``number``, ``headRefName``, ``statusCheckRollup``...):

- :data:`PULL_FIELDS` come from one pull request object and are what listings,
  `pr status`, and changes print;
- :data:`PULL_VIEW_FIELDS` add the fields `pr view` reads from other routes
  (files, commits, reviews, comments, checks), fetched only when asked for.

People, milestones, and text input work as for issues (:mod:`.discussion`).
"""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer

from ..client import ApiError
from ..identity import COMMAND
from . import errors, fields, gitlocal
from .errors import CodeError, UsageError
from .fields import key, moment, person, upper
from .meta import FEATURE_PULLS
from .paging import list_items
from .repositories import readable_parent
from .selectors import RepoContext, ResolvedRepository, select_repository


if TYPE_CHECKING:
    from collections.abc import Iterable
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
        "enabledAt": moment(auto.get("enabled_at")),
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
        "commit": {"oid": value.get("commit_sha")},
        "id": value.get("id"),
        "state": review_state(value),
        "submittedAt": moment(value.get("submitted_at")),
    }


def _commit(value: dict[str, Any]) -> dict[str, Any]:
    message = str(value.get("message") or "")
    _, _, rest = message.partition("\n")
    author = value.get("author") or {}
    committer = value.get("committer") or {}
    return {
        "authoredDate": moment(author.get("date")),
        "authors": [{"email": author.get("email"), "name": author.get("name")}],
        "committedDate": moment(committer.get("date")),
        "messageBody": rest.strip(),
        "messageHeadline": value.get("summary") or message.split("\n", 1)[0],
        "oid": value.get("sha"),
    }


def check_entries(merge_status: dict[str, Any]) -> list[dict[str, Any]]:
    """The checks of a merge status: commit statuses, and CI jobs as entries beside them.

    An entry has the words of a commit status only. The ``status`` and the
    ``conclusion`` of a CI job come from its own record, as ``_run``.
    """
    checks = merge_status.get("status_checks") or {}
    runs = {run["html_url"]: run for run in checks.get("check_runs") or [] if run.get("html_url")}
    return [
        {
            **entry,
            "_run": runs.get(entry.get("target_url")) if entry.get("source") == "ci" else None,
        }
        for entry in checks.get("statuses") or []
    ]


def _recorded(entry: dict[str, Any], name: str) -> object:
    """What the record of a CI job says; ``None`` without one."""
    return (entry.get("_run") or {}).get(name)


def check_bucket(entry: dict[str, Any]) -> str:
    """gh's bucket of a check: pass, fail, pending, skipping, or cancel."""
    bucket = _CHECK_BUCKETS.get(str(entry.get("state")), "pending")
    conclusion = _recorded(entry, "conclusion")
    if conclusion == "cancelled":
        return "cancel"
    # A job skipped because another one failed has the state of a failure, and stays one.
    if bucket == "pass" and conclusion in {"skipped", "neutral"}:
        return "skipping"
    return bucket


def _check_state(entry: dict[str, Any]) -> object:
    """gh's state of a check: the conclusion where the bucket comes from it."""
    if check_bucket(entry) in {"cancel", "skipping"}:
        return upper(_recorded(entry, "conclusion"))
    return upper(entry.get("state"))


def rollup_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """A check as an entry of gh's ``statusCheckRollup``: a CI job is a ``CheckRun``."""
    if entry.get("source") == "ci":
        return {
            "__typename": "CheckRun",
            "completedAt": moment(entry.get("completed_at")),
            "conclusion": upper(_recorded(entry, "conclusion")) or "",
            "detailsUrl": entry.get("target_url"),
            "isRequired": bool(entry.get("required")),
            "name": entry.get("context"),
            "startedAt": moment(entry.get("started_at")),
            # A required job that has not come has no record: PENDING, as its entry says.
            "status": upper(_recorded(entry, "status") or entry.get("state")),
        }
    return {
        "__typename": "StatusContext",
        "context": entry.get("context"),
        "description": entry.get("description"),
        "isRequired": bool(entry.get("required")),
        "startedAt": moment(entry.get("started_at") or entry.get("created_at")),
        "state": upper(entry.get("state")),
        "targetUrl": entry.get("target_url"),
    }


def merge_state_status(pr: dict[str, Any]) -> object:
    """gh's ``mergeStateStatus`` from the merge status Code reports."""
    status = pr.get("_merge_status")
    if not isinstance(status, dict):
        return "UNKNOWN"
    blockers = set(status.get("blockers") or [])
    if status.get("draft") or "draft" in blockers:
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
    "assignees": lambda r: fields.assignees(r.get("assignees")),
    "author": lambda r: person(r.get("author")),
    "autoMergeRequest": _auto_merge,
    "baseRefName": key("base_ref"),
    "baseRefOid": key("base_sha"),
    "body": lambda r: r.get("body") or "",
    "closed": lambda r: r.get("state") in {"closed", "merged"},
    "closedAt": key("closed_at"),
    "createdAt": key("created_at"),
    "headRefName": key("head_ref"),
    "headRefOid": key("head_sha"),
    "headRepository": _head_repository,
    "headRepositoryOwner": _head_repository_owner,
    "isCrossRepository": lambda r: r.get("head_repository_ref") is not None,
    "isDraft": lambda r: bool(r.get("draft")),
    "labels": lambda r: fields.labels(r.get("labels")),
    "locked": lambda r: bool(r.get("locked")),
    "maintainerCanModify": lambda r: bool(r.get("maintainer_can_modify")),
    "mergeCommit": lambda r: {"oid": r["merge_commit_sha"]} if r.get("merge_commit_sha") else None,
    "mergeable": lambda r: mergeable(r.get("mergeable")),
    "mergedAt": key("merged_at"),
    "mergedBy": lambda r: person(r.get("merged_by")),
    "milestone": lambda r: fields.milestone(r.get("milestone")),
    "number": key("number"),
    "reviewDecision": lambda r: upper(r.get("review_decision")) or "",
    "reviewRequests": lambda r: fields.people(r.get("requested_reviewers")),
    "state": lambda r: upper(r.get("state")),
    "title": key("title"),
    "updatedAt": key("updated_at"),
    "url": key("html_url"),
}

# Fields a listing's summary object carries; the others need the pull request itself.
# ``url`` is the summary's ``html_url`` when the server sends one (see `summary_has`).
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


def summary_has(item: dict[str, Any], names: Iterable[str]) -> bool:
    """Whether a listing's summary *item* carries every field of *names*."""
    missing = set(names) - SUMMARY_FIELDS
    if item.get("html_url"):
        missing.discard("url")
    return not missing


# `pr view` only: each group of fields is read from one more route when asked for.
_VIEW_EXTRACTORS: dict[str, fields.Extractor] = {
    "additions": lambda r: sum(int(f.get("additions") or 0) for f in _files(r)),
    "changedFiles": lambda r: len(_files(r)),
    "comments": lambda r: fields.comments(r.get("_comments")),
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
        rollup_entry(entry) for entry in check_entries(r.get("_merge_status") or {})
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

REVIEW_FIELDS = fields.mapped_field_set("pull-request-review", review)
CHECK_FIELDS = fields.field_set(
    "pull-request-check",
    {
        "bucket": check_bucket,
        "completedAt": key("completed_at"),
        "description": key("description"),
        "isRequired": lambda r: bool(r.get("required")),
        "link": key("target_url"),
        "name": key("context"),
        "source": lambda r: r.get("source") or "status",
        "startedAt": lambda r: moment(r.get("started_at") or r.get("created_at")),
        "state": _check_state,
    },
)


def _change_type(file: dict[str, Any]) -> object:
    """gh's ``changeType``: its word for a removed file is ``DELETED``."""
    status = file.get("status")
    return "DELETED" if status == "removed" else upper(status)


FILE_FIELDS = fields.field_set(
    "pull-request-file",
    {
        "additions": key("additions"),
        "changeType": _change_type,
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
                f"Check the number with `{COMMAND} code pr list -R {context.full_name} -s all`."
            ),
        ) from exc


def parent_context(context: RepoContext) -> RepoContext | None:
    """The fork's parent, when the selected Git repository is a fork whose parent still
    exists and the caller can read."""
    repository = readable_parent(context.client, context.repository)
    if repository is None:
        return None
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
        # Other forks may have a branch of the same name.
        candidates = list_items(
            parent.client, parent.path("pulls"), {"head": branch, "state": state}, limit=None
        )
        for item in candidates:
            if item.get("head_repository_ref") == context.ref and item.get("head_ref") == branch:
                return parent, fetch_pull(parent, int(item["number"]))
    return None


PULL_METAVAR = "[NUMBER | URL | BRANCH]"
PULL_HELP = "Pull request: its number, web address, or head branch. Default: the current branch's."


def pull_argument(required: bool = False) -> Any:
    """gh's ``[<number> | <url> | <branch>]`` argument of a pull request command."""
    if required:
        return typer.Argument(..., metavar=PULL_METAVAR.strip("[]"), help=PULL_HELP)
    return typer.Argument(None, metavar=PULL_METAVAR, help=PULL_HELP)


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
            hint=f"Create one with `{COMMAND} code pr create`, or name the pull request by number.",
        )
    return PullTarget(*found)


# ── Human output ─────────────────────────────────────────────────────────────


def state_word(pull: dict[str, Any]) -> str:
    state = str(pull.get("state") or "")
    if state == "open" and pull.get("draft"):
        return "Draft"
    return {"open": "Open", "closed": "Closed", "merged": "Merged"}.get(state, state.title())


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
