"""Pull request and commit status objects for `rvs code pr` and `rvs code status` tests."""

from typing import TYPE_CHECKING, Any

from code_support import REPO_REF, WEB_HOST, page


if TYPE_CHECKING:
    from code_support import CodeEnv


REPO_PATH = f"/v0/code/repositories/{REPO_REF}"
PULLS = f"{REPO_PATH}/pulls"
HEAD_OID = "a" * 40
BASE_OID = "b" * 40
FORK_REF = "cr_8fyrk234"
PARENT_REF = "cr_9parent2"


def code_person(handle: str | None = "alice", principal_id: str | None = None) -> dict[str, Any]:
    return {
        "display_label": handle.title() if handle else "ci-bot",
        "handle": handle,
        "principal_id": principal_id or f"pr_{handle or 'bot'}",
    }


def code_label(name: str = "bug") -> dict[str, Any]:
    return {
        "color": "d73a4a",
        "created_at": "2026-12-01T10:00:00Z",
        "description": f"{name} things",
        "id": f"lb_{name}",
        "name": name,
        "updated_at": "2026-12-01T10:00:00Z",
    }


def pull_request(number: int = 7, **overrides: Any) -> dict[str, Any]:
    """A pull request object, as the API sends it."""
    pull: dict[str, Any] = {
        "assignees": [code_person("bob")],
        "author": code_person("alice"),
        "auto_merge": None,
        "base_oid": BASE_OID,
        "base_ref": "main",
        "base_ref_exists": True,
        "body": "Adds the widget.\nSecond line.",
        "body_html": "<p>Adds the widget.</p>",
        "closed_at": None,
        "closed_by": None,
        "commits_count": 2,
        "created_at": "2026-12-05T10:00:00Z",
        "head_oid": HEAD_OID,
        "head_pusher": None,
        "head_ref": "feature",
        "head_ref_exists": True,
        "head_repository": None,
        "head_repository_ref": None,
        "head_statuses": None,
        "head_unlinked_reason": None,
        "hidden": False,
        "html_url": f"{WEB_HOST}/code/in/acme/widget/pull/{number}",
        "is_draft": False,
        "labels": [code_label("bug")],
        "lock": None,
        "locked": False,
        "maintainer_can_modify": None,
        "mentions_not_notified": [],
        "merge_base_oid": BASE_OID,
        "merge_commit_oid": None,
        "merge_method": None,
        "mergeable": "clean",
        "merged_at": None,
        "merged_by": None,
        "milestone": {"due_on": None, "number": 1, "state": "open", "title": "v1"},
        "number": number,
        "requested_reviewers": [code_person("carol")],
        "review_decision": "review_required",
        "revision": 3,
        "state": "open",
        "status_check_rollup": "success",
        "title": "Add the widget",
        "updated_at": "2026-12-06T10:00:00Z",
    }
    pull.update(overrides)
    return pull


SUMMARY_KEYS = (
    "assignees",
    "author",
    "base_ref",
    "closed_at",
    "created_at",
    "head_oid",
    "head_ref",
    "head_repository_ref",
    "hidden",
    "html_url",
    "is_draft",
    "labels",
    "locked",
    "merged_at",
    "milestone",
    "number",
    "state",
    "status_check_rollup",
    "title",
    "updated_at",
)


def pull_summary(number: int = 7, **overrides: Any) -> dict[str, Any]:
    """A pull request as listings send it (no body or review fields)."""
    full = pull_request(number, **overrides)
    return {name: full[name] for name in SUMMARY_KEYS}


def fork_head(**overrides: Any) -> dict[str, Any]:
    head = {
        "deleted": False,
        "name": "widget",
        "namespace_name": "lunar",
        "readable": True,
        "realm": "internal",
        "ref": FORK_REF,
        "visibility": "private",
    }
    head.update(overrides)
    return head


def status_entry(context: str = "ci/build", state: str = "success", **overrides: Any) -> dict:
    entry: dict[str, Any] = {
        "context": context,
        "created_at": "2026-12-06T11:00:00Z",
        "creator": code_person("ci", "pr_ci"),
        "description": f"{context} {state}",
        "required": False,
        "state": state,
        "target_url": f"https://ci.example.test/{context}",
    }
    entry.update(overrides)
    return entry


def merge_status(statuses: list[dict[str, Any]] | None = None, **overrides: Any) -> dict:
    status: dict[str, Any] = {
        "allowed_methods": ["merge", "squash"],
        "approvals": 1,
        "base_oid": BASE_OID,
        "behind_by": 0,
        "blockers": [],
        "can_bypass": False,
        "can_merge": True,
        "can_rebase_branch": False,
        "can_update_branch": False,
        "commit_signatures": None,
        "conflict_count": 0,
        "conflict_paths": [],
        "head_oid": HEAD_OID,
        "is_draft": False,
        "mergeable": "clean",
        "method": "merge",
        "methods": [],
        "protected": True,
        "required_approvals": 1,
        "requirements": [],
        "review_decision": "approved",
        "state": "open",
        "status_checks": {
            "sha": HEAD_OID,
            "state": "success",
            "statuses": statuses if statuses is not None else [status_entry()],
            "total_count": len(statuses) if statuses is not None else 1,
        },
    }
    status.update(overrides)
    return status


# ── Routes ───────────────────────────────────────────────────────────────────


def add_pull(code_env: CodeEnv, number: int = 7, **overrides: Any) -> dict[str, Any]:
    """Answer ``GET pulls/{number}`` with a pull request."""
    pull = pull_request(number, **overrides)
    code_env.add("GET", f"{PULLS}/{number}", json=pull)
    return pull


def add_person(code_env: CodeEnv, handle: str, principal_id: str | None = None) -> None:
    """Answer the people search for *handle*, with a near miss listed first."""
    code_env.add(
        "GET",
        f"{REPO_PATH}/people",
        params={"q": handle, "limit": 100},
        json=page([code_person(f"{handle}x"), code_person(handle, principal_id)]),
    )


def add_me(code_env: CodeEnv, handle: str = "alice") -> None:
    """Answer ``GET /v0/platform/me`` for a signed-in person with *handle*."""
    code_env.add(
        "GET",
        "/v0/platform/me",
        json={
            "credential": None,
            "email": "alice@example.test",
            "personal_account": None,
            "principal_type": "user",
            "user": {"display_name": "Alice", "handle": handle},
        },
    )
