"""`rvs code pr`: selection, list, view, and create."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from code_pr_support import (
    BASE_OID,
    FORK_REF,
    HEAD_OID,
    PARENT_REF,
    PULLS,
    REPO_PATH,
    add_me,
    add_person,
    add_pull,
    code_label,
    code_person,
    fork_head,
    merge_status,
    pull_request,
    pull_summary,
    status_entry,
)
from code_support import (
    CODE_META,
    INTERNAL_HOST,
    REPO_REF,
    WEB_HOST,
    error,
    git_repository,
    page,
    validate_output,
)
from rvs.code import browse, discussion, fields, gitlocal, pulls


if TYPE_CHECKING:
    from code_support import CodeEnv


ORIGIN = f"{INTERNAL_HOST}/acme/widget.git"


def _git(code_env: CodeEnv, *args: str) -> str:
    """Run git in the current working directory (the checkout)."""
    return code_env.git(*args, cwd=Path.cwd())


# ── Selecting a pull request ─────────────────────────────────────────────────


@pytest.mark.parametrize("value", ["7", "#7"])
def test_view_by_number(code_env: CodeEnv, value: str) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)

    result = code_env.invoke("pr", "view", value, "-R", "acme/widget", "--json", "number,title")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"number": 7, "title": "Add the widget"}


def test_view_by_web_address_with_and_without_repo(code_env: CodeEnv) -> None:
    url = f"{WEB_HOST}/code/in/acme/widget/pull/7/files"
    code_env.resolve("acme/widget")
    add_pull(code_env)
    with_repo = code_env.invoke("pr", "view", url, "-R", "acme/widget", "--json", "number")

    code_env.resolve("acme/widget")
    add_pull(code_env)
    without = code_env.invoke("pr", "view", url, "--json", "url")

    assert json.loads(with_repo.stdout) == {"number": 7}
    assert json.loads(without.stdout) == {"url": f"{WEB_HOST}/code/in/acme/widget/pull/7"}


def test_a_web_address_of_another_repository_is_refused(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke(
        "pr", "view", "https://github.com/acme/widget/pull/7", "-R", "acme/widget"
    )

    assert result.exit_code == 2
    assert "is not a pull request of acme/widget" in result.stderr


@pytest.mark.parametrize("url", ["https://example.test/acme/widget/issues/7", "https://x/pull/3"])
def test_web_addresses_that_name_no_pull_request(code_env: CodeEnv, url: str) -> None:
    result = code_env.invoke("pr", "view", url)

    assert result.exit_code == 2
    assert not code_env.requests()


def test_view_by_branch_prefers_open_then_any(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET", PULLS, params={"head": "feature", "state": "open", "limit": 1}, json=page([])
    )
    code_env.add(
        "GET",
        PULLS,
        params={"head": "feature", "state": "all", "limit": 1},
        json=page([pull_summary(5)]),
    )
    add_pull(code_env, 5)

    result = code_env.invoke("pr", "view", "feature", "-R", "acme/widget", "--json", "number")

    assert json.loads(result.stdout) == {"number": 5}


def test_a_branch_without_pull_requests_is_not_found(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    for state in ("open", "all"):
        code_env.add(
            "GET", PULLS, params={"head": "nope", "state": state, "limit": 1}, json=page([])
        )

    result = code_env.invoke("pr", "view", "nope", "-R", "acme/widget")

    assert result.exit_code == 1
    assert 'No pull requests found for branch "nope" in acme/widget' in result.stderr


def test_the_current_branch_selects_its_pull_request(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "-b", "feature")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "GET",
        PULLS,
        params={"head": "feature", "state": "open", "limit": 1},
        json=page([pull_summary()]),
    )
    add_pull(code_env)

    result = code_env.invoke("pr", "view", "--json", "headRefName")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"headRefName": "feature"}


def test_no_branch_means_a_usage_error(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "--detach")
    code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("pr", "view")

    assert result.exit_code == 2
    assert "Not on a branch" in result.stderr


def test_a_fork_checkout_finds_the_pull_request_in_its_parent(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "-b", "feature")
    fork = git_repository(
        is_fork=True,
        parent={
            "html_url": f"{WEB_HOST}/code/in/upstream/widget",
            "name": "widget",
            "namespace_name": "upstream",
            "readable": True,
            "realm": "internal",
            "ref": PARENT_REF,
        },
    )
    parent = git_repository(namespace="upstream", ref=PARENT_REF)
    code_env.resolve("acme/widget", repository=fork, params={"realm": "internal"})
    code_env.detail(fork)
    for state in ("open", "all"):
        code_env.add(
            "GET", PULLS, params={"head": "feature", "state": state, "limit": 1}, json=page([])
        )
    code_env.add("GET", f"/v0/code/repositories/{PARENT_REF}", json=parent)
    parent_pulls = f"/v0/code/repositories/{PARENT_REF}/pulls"
    code_env.add(
        "GET",
        parent_pulls,
        params={"head": "feature", "state": "open", "limit": 100},
        json=page(
            [
                pull_summary(3, head_ref="feature", head_repository_ref="cr_other234"),
                pull_summary(4, head_ref="feature", head_repository_ref=REPO_REF),
            ]
        ),
    )
    code_env.add("GET", f"{parent_pulls}/4", json=pull_request(4))

    result = code_env.invoke("pr", "view", "--json", "number")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"number": 4}


@pytest.mark.parametrize("parent", [{"readable": False}, {"readable": True, "deleted": True}])
def test_a_fork_whose_parent_is_gone_looks_only_in_the_fork(
    code_env: CodeEnv, parent: dict[str, Any]
) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "-b", "feature")
    fork = git_repository(is_fork=True, parent={"ref": PARENT_REF, "realm": "internal", **parent})
    code_env.resolve("acme/widget", repository=fork, params={"realm": "internal"})
    code_env.detail(fork)
    for state in ("open", "all"):
        code_env.add(
            "GET", PULLS, params={"head": "feature", "state": state, "limit": 1}, json=page([])
        )

    result = code_env.invoke("pr", "view", "--json", "number")

    assert result.exit_code == 1
    assert 'No pull requests found for branch "feature" in acme/widget.' in result.stderr


def test_a_missing_pull_request_is_not_found_with_a_hint(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{PULLS}/9", status=404, json=error("NotFound", "Pull request not found."))

    result = code_env.invoke("pr", "view", "9", "-R", "acme/widget")

    assert result.exit_code == 1
    assert "pr list -R acme/widget -s all" in result.stderr


def test_pull_requests_need_the_pulls_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("pr", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_prints_gh_columns(code_env: CodeEnv, terminal) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        PULLS,
        params={"state": "open", "limit": 30},
        json=page([pull_summary(8, is_draft=True, title="Draft one"), pull_summary(7)]),
    )

    result = code_env.invoke("pr", "list", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "Showing 2 open pull requests in acme/widget" in result.stdout
    assert "ID" in result.stdout and "CREATED AT" in result.stdout
    assert "#8" in result.stdout and "Draft one (draft)" in result.stdout
    assert "feature" in result.stdout and "2026-12-05 10:00 UTC" in result.stdout


def test_list_prints_ghs_cells_for_a_script(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    items = [pull_summary(8, is_draft=True, title="Draft one"), pull_summary(7, state="merged")]
    code_env.add("GET", PULLS, params={"state": "all", "limit": 30}, json=page(items))

    result = code_env.invoke("pr", "list", "-R", "acme/widget", "-s", "all")

    assert [line.split("\t") for line in result.stdout.splitlines()] == [
        ["8", "Draft one", "feature", "DRAFT", "2026-12-05T10:00:00Z"],
        ["7", "Add the widget", "feature", "MERGED", "2026-12-05T10:00:00Z"],
    ]


def test_list_sends_gh_filters(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_person(code_env, "bob")
    code_env.add(
        "GET",
        PULLS,
        params={
            "state": "merged",
            "base": "main",
            "head": "feat",
            "author": "pr_bob",
            "labels": "bug,ui,docs",
            "draft": "true",
            "limit": 5,
        },
        json=page([]),
    )

    result = code_env.invoke(
        "pr",
        "list",
        "-R",
        "acme/widget",
        "-s",
        "merged",
        "-B",
        "main",
        "-H",
        "feat",
        "-A",
        "@bob",
        "-l",
        "bug,ui",
        "-l",
        "docs",
        "-d",
        "-L",
        "5",
    )

    assert result.exit_code == 0, result.output
    assert "No pull requests match your search in acme/widget" in result.stderr


def test_list_author_me_uses_the_signed_in_handle(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_me(code_env, "alice")
    add_person(code_env, "alice")
    code_env.add(
        "GET", PULLS, params={"state": "open", "author": "pr_alice", "limit": 30}, json=page([])
    )

    result = code_env.invoke("pr", "list", "-R", "acme/widget", "-A", "@me")

    assert result.exit_code == 0, result.output


def test_list_with_nothing_names_the_state(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", PULLS, params={"state": "closed", "limit": 30}, json=page([]))

    result = code_env.invoke("pr", "list", "-R", "acme/widget", "-s", "closed")

    assert result.exit_code == 0
    assert "No closed pull requests in acme/widget" in result.stderr


def test_list_refuses_an_unknown_state_before_any_request(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "list", "-R", "acme/widget", "-s", "draft")

    assert result.exit_code == 2
    assert 'Invalid value "draft" for --state: use open, closed, merged, or all.' in result.stderr
    assert not code_env.requests()


def test_list_json_from_summaries_needs_one_request(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", PULLS, params={"state": "open", "limit": 30}, json=page([pull_summary()]))

    result = code_env.invoke(
        "pr", "list", "-R", "acme/widget", "--json", "number,state,labels,isDraft,author"
    )

    data = validate_output(result.stdout, "pull-request", array=True, partial=True)
    assert data == [
        {
            "number": 7,
            "state": "OPEN",
            "labels": [
                {"color": "d73a4a", "description": "bug things", "id": "lb_bug", "name": "bug"}
            ],
            "isDraft": False,
            "author": {
                "handle": "alice",
                "id": "pr_alice",
                "is_bot": False,
                "login": "alice",
                "name": "Alice",
            },
        }
    ]
    assert len(code_env.requests("GET", f"{PULLS}/7")) == 0


def test_list_json_takes_web_addresses_from_the_summaries(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    # The server sends each summary's web address; an older one may leave it out.
    code_env.add(
        "GET",
        PULLS,
        params={"state": "open", "limit": 30},
        json=page([pull_summary(8), pull_summary(7, html_url=None)]),
    )
    add_pull(code_env)

    result = code_env.invoke("pr", "list", "-R", "acme/widget", "--json", "number,url")

    assert json.loads(result.stdout) == [
        {"number": 8, "url": f"{WEB_HOST}/code/in/acme/widget/pull/8"},
        {"number": 7, "url": f"{WEB_HOST}/code/in/acme/widget/pull/7"},
    ]
    assert not code_env.requests("GET", f"{PULLS}/8")
    assert len(code_env.requests("GET", f"{PULLS}/7")) == 1


def test_list_json_reads_each_pull_request_for_detail_fields(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", PULLS, params={"state": "open", "limit": 30}, json=page([pull_summary()]))
    add_pull(code_env)

    result = code_env.invoke("pr", "list", "-R", "acme/widget", "--json", "url,reviewDecision")

    assert json.loads(result.stdout) == [
        {"url": f"{WEB_HOST}/code/in/acme/widget/pull/7", "reviewDecision": "REVIEW_REQUIRED"}
    ]


def test_list_root_json_prints_whole_objects(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", PULLS, params={"state": "open", "limit": 30}, json=page([pull_summary()]))
    add_pull(code_env)

    result = code_env.invoke("pr", "list", "-R", "acme/widget", root_json=True)

    data = validate_output(result.stdout, "pull-request", array=True)
    assert data[0]["headRepository"] == {"id": REPO_REF, "name": "widget"}
    assert data[0]["headRepositoryOwner"] == {"id": "in_abcdefgh", "login": "acme"}
    assert data[0]["mergeable"] == "MERGEABLE"
    assert data[0]["milestone"] == {"dueOn": None, "number": 1, "state": "OPEN", "title": "v1"}


def test_list_bare_json_lists_fields_and_unknown_fields_fail(code_env: CodeEnv) -> None:
    bare = code_env.invoke("pr", "list", "--json")
    unknown = code_env.invoke("pr", "list", "--json", "statusCheckRollup")

    assert bare.exit_code == 2 and "headRefName" in bare.stderr
    assert unknown.exit_code == 2 and 'Unknown JSON field: "statusCheckRollup"' in unknown.stderr


# ── view ─────────────────────────────────────────────────────────────────────


def test_view_prints_gh_style_summary(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(
        code_env,
        auto_merge={
            "commit_message": None,
            "commit_title": None,
            "enabled_at": "2026-12-06T10:00:00Z",
            "enabled_by": code_person("bob"),
            "method": "squash",
        },
        locked=True,
    )

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget")

    lines = result.stdout.splitlines()
    assert lines[0] == "Add the widget acme/widget#7"
    assert lines[1] == (
        "Open • alice wants to merge 2 commits into main from feature • 2026-12-05 10:00 UTC"
    )
    assert "Checks passing • Review required" in result.stdout
    assert "Reviewers: carol" in result.stdout
    assert "Assignees: bob" in result.stdout
    assert "Labels: bug" in result.stdout
    assert "Milestone: v1" in result.stdout
    assert "Auto-merge: enabled by bob, using squash and merge" in result.stdout
    assert "Conversation locked" in result.stdout
    assert "  Adds the widget." in result.stdout
    assert (
        lines[-1] == f"View this pull request on Ravenstash: {WEB_HOST}/code/in/acme/widget/pull/7"
    )


def test_view_of_a_merged_fork_pull_request(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(
        code_env,
        state="merged",
        commits_count=1,
        head_repository_ref=FORK_REF,
        head_repository=fork_head(),
        body="",
        status_check_rollup=None,
        review_decision=None,
        requested_reviewers=[],
        assignees=[],
        labels=[],
        milestone=None,
    )

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget")

    assert "Merged • alice merged 1 commit into main from lunar/widget:feature" in result.stdout
    assert "No description provided" in result.stdout
    assert "Reviewers" not in result.stdout


def test_view_with_comments_shows_the_conversation_in_order(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, is_draft=True)
    code_env.add(
        "GET",
        f"{PULLS}/7/comments",
        params={"limit": 100},
        json=page(
            [
                {
                    "author": code_person("bob"),
                    "body": "Looks good",
                    "created_at": "2026-12-06T09:00:00Z",
                    "deleted": False,
                    "id": "c1",
                },
                {
                    "author": code_person("bob"),
                    "body": None,
                    "created_at": "2026-12-06T09:30:00Z",
                    "deleted": True,
                    "id": "c2",
                },
            ]
        ),
    )
    code_env.add(
        "GET",
        f"{PULLS}/7/reviews",
        params={"limit": 100},
        json=page(
            [
                {
                    "author": code_person("carol"),
                    "body": "Ship it",
                    "state": "approved",
                    "dismissed": False,
                    "submitted_at": "2026-12-06T10:00:00Z",
                    "created_at": "2026-12-06T10:00:00Z",
                },
                {
                    "author": code_person("dave"),
                    "body": "",
                    "state": "commented",
                    "dismissed": False,
                    "submitted_at": "2026-12-06T08:00:00Z",
                    "created_at": "2026-12-06T08:00:00Z",
                },
            ]
        ),
    )

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget", "--comments")

    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("Add the widget acme/widget#7\nDraft • ")
    out = result.stdout
    assert out.index("dave reviewed") < out.index("bob • 2026-12-06 09:00 UTC")
    assert out.index("bob • 2026-12-06 09:00 UTC") < out.index("carol approved")
    assert "  Looks good" in out and "  Ship it" in out


def test_view_web_prints_the_address_without_a_terminal(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget", "--web")

    assert result.stdout.strip() == f"{WEB_HOST}/code/in/acme/widget/pull/7"


def test_view_web_opens_the_browser_in_a_terminal(code_env: CodeEnv, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(browse, "_open_url", lambda url: opened.append(url) or True)
    code_env.interactive()
    code_env.resolve("acme/widget")
    add_pull(code_env)

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget", "-w")

    assert result.exit_code == 0, result.output
    assert opened == [f"{WEB_HOST}/code/in/acme/widget/pull/7"]
    assert result.stdout.strip() == f"{WEB_HOST}/code/in/acme/widget/pull/7"


def test_view_web_without_an_address_fails(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env, html_url=None)

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget", "--web")

    assert result.exit_code == 1
    assert "did not send the web address of pull request acme/widget#7" in result.stderr


def _view_routes(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        f"{PULLS}/7/files",
        params={"limit": 100},
        json={
            "base_sha": BASE_OID,
            "head_sha": HEAD_OID,
            "items": [
                {
                    "additions": 3,
                    "binary": False,
                    "deletions": 1,
                    "old_path": None,
                    "patch": "",
                    "path": "a.py",
                    "status": "modified",
                },
                {
                    "additions": 5,
                    "binary": False,
                    "deletions": 0,
                    "old_path": None,
                    "patch": "",
                    "path": "b.py",
                    "status": "added",
                },
            ],
            "merge_base_sha": BASE_OID,
            "next_cursor": None,
            "truncated": False,
        },
    )
    code_env.add(
        "GET",
        f"{PULLS}/7/commits",
        params={"limit": 100},
        json={
            "items": [
                {
                    "author": {
                        "date": "2026-12-04T10:00:00Z",
                        "email": "a@example.test",
                        "name": "Alice",
                    },
                    "committer": {
                        "date": "2026-12-04T11:00:00Z",
                        "email": "a@example.test",
                        "name": "Alice",
                    },
                    "message": "Add widget\n\nWith details.\n",
                    "parents": [BASE_OID],
                    "sha": HEAD_OID,
                    "short_sha": HEAD_OID[:7],
                    "summary": "Add widget",
                    "verification": None,
                }
            ],
            "next_cursor": None,
            "total_commits": 1,
        },
    )
    code_env.add(
        "GET",
        f"{PULLS}/7/reviews",
        params={"limit": 100},
        json=page(
            [
                {
                    "author": code_person("carol"),
                    "body": "Hmm",
                    "commit_oid": HEAD_OID,
                    "dismissed": False,
                    "id": "rv1",
                    "state": "changes_requested",
                    "submitted_at": "2026-12-06T08:00:00Z",
                },
                {
                    "author": code_person("dave"),
                    "body": "",
                    "commit_oid": HEAD_OID,
                    "dismissed": True,
                    "id": "rv2",
                    "state": "approved",
                    "submitted_at": "2026-12-06T08:30:00Z",
                },
                {
                    "author": code_person("carol"),
                    "body": "Now fine",
                    "commit_oid": HEAD_OID,
                    "dismissed": False,
                    "id": "rv3",
                    "state": "approved",
                    "submitted_at": "2026-12-06T09:00:00Z",
                },
            ]
        ),
    )
    code_env.add(
        "GET",
        f"{PULLS}/7/comments",
        params={"limit": 100},
        json=page(
            [
                {
                    "author": code_person("bob"),
                    "body": "Nice",
                    "created_at": "2026-12-06T09:00:00Z",
                    "deleted": False,
                    "hidden": False,
                    "id": "c1",
                },
                {
                    "author": code_person("bob"),
                    "body": None,
                    "created_at": "2026-12-06T09:01:00Z",
                    "deleted": True,
                    "hidden": False,
                    "id": "c2",
                },
            ]
        ),
    )
    job = "https://app.example.test/job/1"
    status = merge_status(
        [
            status_entry(),
            status_entry("ci/lint", "failure", required=True),
            status_entry(
                "CI / test",
                "failure",
                completed_at="2026-12-06T11:01:05Z",
                source="ci",
                started_at="2026-12-06T11:00:00Z",
                target_url=job,
            ),
        ]
    )
    status["status_checks"]["check_runs"] = [
        {"conclusion": "timed_out", "html_url": job, "status": "completed"}
    ]
    code_env.add("GET", f"{PULLS}/7/merge-status", json=status)


def test_view_json_reads_only_the_routes_the_fields_need(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    code_env.add(
        "GET",
        f"{PULLS}/7/files",
        params={"limit": 100},
        json={
            "base_sha": BASE_OID,
            "head_sha": HEAD_OID,
            "items": [],
            "merge_base_sha": None,
            "next_cursor": None,
            "truncated": False,
        },
    )

    result = code_env.invoke(
        "pr", "view", "7", "-R", "acme/widget", "--json", "changedFiles,number"
    )

    assert json.loads(result.stdout) == {"changedFiles": 0, "number": 7}
    assert not code_env.requests("GET", f"{PULLS}/7/commits")


def test_view_root_json_prints_every_field(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(code_env)
    _view_routes(code_env)

    result = code_env.invoke("pr", "view", "7", "-R", "acme/widget", root_json=True)

    data = validate_output(result.stdout, "pull-request-view")
    assert (data["additions"], data["deletions"], data["changedFiles"]) == (8, 1, 2)
    assert data["files"][0] == {"additions": 3, "deletions": 1, "path": "a.py"}
    assert data["commits"] == [
        {
            "authoredDate": "2026-12-04T10:00:00Z",
            "authors": [{"email": "a@example.test", "name": "Alice"}],
            "committedDate": "2026-12-04T11:00:00Z",
            "messageBody": "With details.",
            "messageHeadline": "Add widget",
            "oid": HEAD_OID,
        }
    ]
    assert [review["state"] for review in data["reviews"]] == [
        "CHANGES_REQUESTED",
        "DISMISSED",
        "APPROVED",
    ]
    assert [review["id"] for review in data["latestReviews"]] == ["rv2", "rv3"]
    assert [comment["id"] for comment in data["comments"]] == ["c1"]
    assert data["statusCheckRollup"][1] == {
        "__typename": "StatusContext",
        "context": "ci/lint",
        "description": "ci/lint failure",
        "isRequired": True,
        "startedAt": "2026-12-06T11:00:00Z",
        "state": "FAILURE",
        "targetUrl": "https://ci.example.test/ci/lint",
    }
    # A job of CI has its conclusion, as in gh.
    assert data["statusCheckRollup"][2] == {
        "__typename": "CheckRun",
        "completedAt": "2026-12-06T11:01:05Z",
        "conclusion": "TIMED_OUT",
        "detailsUrl": "https://app.example.test/job/1",
        "isRequired": False,
        "name": "CI / test",
        "startedAt": "2026-12-06T11:00:00Z",
        "status": "COMPLETED",
    }
    assert data["mergeStateStatus"] == "CLEAN"
    assert data["reviewRequests"][0]["login"] == "carol"


def test_fork_fields_follow_gh(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_pull(
        code_env,
        head_repository_ref=FORK_REF,
        head_repository=fork_head(),
        maintainer_can_modify=True,
    )

    result = code_env.invoke(
        "pr",
        "view",
        "7",
        "-R",
        "acme/widget",
        "--json",
        "headRepository,headRepositoryOwner,isCrossRepository,maintainerCanModify",
    )

    assert json.loads(result.stdout) == {
        "headRepository": {"id": FORK_REF, "name": "widget"},
        "headRepositoryOwner": {"id": None, "login": "lunar"},
        "isCrossRepository": True,
        "maintainerCanModify": True,
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, "UNKNOWN"),
        ({"is_draft": True}, "DRAFT"),
        ({"blockers": ["conflicts"]}, "DIRTY"),
        ({"mergeable": "unknown", "blockers": []}, "UNKNOWN"),
        ({"mergeable": "clean", "blockers": ["closed"]}, "BLOCKED"),
        ({"mergeable": "clean", "can_merge": False}, "BLOCKED"),
        (
            {"mergeable": "clean", "can_merge": True, "status_checks": {"state": "pending"}},
            "UNSTABLE",
        ),
        ({"mergeable": "clean", "can_merge": True, "status_checks": {"state": "success"}}, "CLEAN"),
    ],
)
def test_merge_state_status(status: dict[str, Any] | None, expected: str) -> None:
    assert pulls.merge_state_status({"_merge_status": status}) == expected


def test_field_mappings_for_sparse_objects() -> None:
    assert pulls.mergeable(None) == "UNKNOWN"
    assert pulls.mergeable("timeout") == "UNKNOWN"
    assert pulls.mergeable("new_value") == "NEW_VALUE"
    assert fields.milestone(None) is None
    assert fields.people(None) == []
    assert fields.assignees([None, {"handle": "ada", "principal_id": "p"}]) == [
        {"handle": "ada", "id": "p", "login": "ada", "name": None}
    ]
    assert pulls.check_bucket({"state": "expected"}) == "pending"
    assert pulls.head_label({"head_ref": "x", "head_repository_ref": FORK_REF}) == "x"
    assert discussion.login(None) == "ghost"
    deleted = {"head_repository_ref": FORK_REF, "head_repository": fork_head(deleted=True)}
    projected = pulls.PULL_FIELDS.project(deleted, ("headRepository", "headRepositoryOwner"))
    assert projected == {"headRepository": None, "headRepositoryOwner": None}
    assert pulls.PULL_FIELDS.project({"lock": {"reason": "spam"}}, ("activeLockReason",)) == {
        "activeLockReason": "SPAM"
    }
    assert pulls.PULL_FIELDS.project({"merge_commit_oid": "c" * 40}, ("mergeCommit",)) == {
        "mergeCommit": {"oid": "c" * 40}
    }


# ── create ───────────────────────────────────────────────────────────────────


def test_create_without_a_terminal_needs_title_and_body(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "create", "-t", "Only a title")

    assert result.exit_code == 2
    assert "Without a terminal, pass --title and --body" in result.stderr
    assert not code_env.requests()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--fill", "--fill-first"], "Pass either --fill or --fill-first, not both."),
        (["-T", "x.md", "-b", "body"], "--template cannot be combined with --body"),
        (["-b", "a", "-F", "f.md"], "Pass either --body or --body-file, not both"),
    ],
)
def test_create_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("pr", "create", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_create_with_an_explicit_head_needs_no_checkout(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    created = pull_request(12, mentions_not_notified=["zed"])
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "feature", "body": "B", "base": "dev", "draft": True},
        json=created,
    )

    result = code_env.invoke(
        "pr",
        "create",
        "-R",
        "acme/widget",
        "-t",
        "T",
        "-b",
        "B",
        "-H",
        "feature",
        "-B",
        "dev",
        "-d",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"{WEB_HOST}/code/in/acme/widget/pull/12"
    assert "Creating pull request for feature into dev in acme/widget" in result.stderr
    assert "Not notified" in result.stderr and "zed" in result.stderr


def test_create_head_namespace_finds_the_fork(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    fork = git_repository(namespace="lunar", ref=FORK_REF)
    code_env.add(
        "GET",
        f"{REPO_PATH}/forks",
        params={"limit": 100},
        json=page([git_repository(namespace="other")], "c2"),
    )
    code_env.add(
        "GET", f"{REPO_PATH}/forks", params={"cursor": "c2", "limit": 100}, json=page([fork])
    )
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "lunar/widget:topic", "body": "B"},
        json=pull_request(12),
    )

    result = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "lunar:topic"
    )

    assert result.exit_code == 0, result.output


def test_create_head_namespace_without_a_fork_or_with_several(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{REPO_PATH}/forks", params={"limit": 100}, json=page([]))
    missing = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "lunar:x"
    )

    code_env.resolve("acme/widget")
    two = [git_repository("a", "lunar"), git_repository("b", "lunar")]
    code_env.add("GET", f"{REPO_PATH}/forks", params={"limit": 100}, json=page(two))
    several = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "lunar:x"
    )

    assert missing.exit_code == 1 and "No fork of acme/widget in namespace lunar" in missing.stderr
    assert several.exit_code == 2 and "lunar/a, lunar/b" in several.stderr


@pytest.mark.parametrize("head", [":x", "lunar:"])
def test_create_head_without_a_branch(code_env: CodeEnv, head: str) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", head)

    assert result.exit_code == 2


def test_create_head_with_a_full_fork_path_passes_through(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "lunar/widget:topic", "body": "B"},
        json=pull_request(12),
    )

    result = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "lunar/widget:topic"
    )

    assert result.exit_code == 0, result.output


def test_create_outside_a_checkout_needs_head(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B")

    assert result.exit_code == 2
    assert "pass --head BRANCH" in result.stderr


def _feature_checkout(code_env: CodeEnv, remotes: dict[str, str] | None = None) -> Path:
    remotes = remotes if remotes is not None else {"origin": ORIGIN}
    path = code_env.checkout(remotes)
    if "origin" in remotes:
        _git(code_env, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(code_env, "checkout", "-q", "-b", "feature")
    (path / "widget.py").write_text("x = 1\n", encoding="utf-8")
    _git(code_env, "add", "widget.py")
    _git(code_env, "commit", "-q", "-m", "Add widget", "-m", "It is small.")
    return path


def test_create_stops_when_the_branch_is_not_pushed(code_env: CodeEnv) -> None:
    _feature_checkout(code_env)
    code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("pr", "create", "-t", "T", "-b", "B", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "BranchNotPushed"
    assert "push first: `git push -u origin HEAD`" in envelope["message"]
    assert not code_env.requests("POST")


def test_create_stops_when_the_remote_lacks_commits(code_env: CodeEnv) -> None:
    _feature_checkout(code_env)
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD~1")
    code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("pr", "create", "-t", "T", "-b", "B")

    assert result.exit_code == 1
    assert "origin/feature lacks commits of the current branch feature" in result.stderr
    assert "git push -u origin HEAD" in result.stderr


def test_create_without_a_code_remote_suggests_origin(code_env: CodeEnv) -> None:
    _feature_checkout(code_env, {"origin": "https://example.test/acme/widget.git"})
    code_env.resolve("acme/widget")

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B")

    assert result.exit_code == 1
    assert "has no remote on a Ravenstash Git host" in result.stderr


def test_create_from_a_pushed_branch_with_fill(code_env: CodeEnv) -> None:
    _feature_checkout(code_env)
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "Add widget", "head": "feature", "body": "It is small."},
        json=pull_request(12),
    )

    result = code_env.invoke("pr", "create", "--fill")

    assert result.exit_code == 0, result.output


def test_create_fill_with_several_commits_lists_them(code_env: CodeEnv, tmp_path: Path) -> None:
    path = _feature_checkout(code_env)
    (path / "more.py").write_text("y = 2\n", encoding="utf-8")
    _git(code_env, "add", "more.py")
    _git(code_env, "commit", "-q", "-m", "Add more")
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD")
    _git(code_env, "config", "branch.feature.remote", "origin")
    _git(code_env, "config", "branch.feature.merge", "refs/heads/feature")
    expected = {
        "--fill": ("feature", "- Add widget\n- Add more"),
        "--fill-first": ("Add widget", "It is small."),
        "--fill-verbose": ("feature", "**Add widget**\n\nIt is small.\n\n**Add more**"),
    }
    for flag, (title, body) in expected.items():
        code_env.resolve("acme/widget", params={"realm": "internal"})
        code_env.add(
            "POST",
            PULLS,
            status=201,
            match_json={"title": title, "head": "feature", "body": body},
            json=pull_request(12),
        )
        result = code_env.invoke("pr", "create", flag)
        assert result.exit_code == 0, (flag, result.output)


def test_create_fill_without_the_base_branch_is_a_usage_error(code_env: CodeEnv) -> None:
    _feature_checkout(code_env)
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD")
    code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("pr", "create", "--fill", "-B", "release")

    assert result.exit_code == 2
    assert "Could not read the commits since release" in result.stderr


def test_create_uses_the_upstream_branch_name(code_env: CodeEnv) -> None:
    _feature_checkout(code_env)
    _git(code_env, "update-ref", "refs/remotes/origin/alice/feature", "HEAD")
    _git(code_env, "config", "branch.feature.remote", "origin")
    _git(code_env, "config", "branch.feature.merge", "refs/heads/alice/feature")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "alice/feature", "body": "B"},
        json=pull_request(12),
    )

    result = code_env.invoke("pr", "create", "-t", "T", "-b", "B")

    assert result.exit_code == 0, result.output


def test_create_in_a_fork_goes_to_the_parent(code_env: CodeEnv) -> None:
    _feature_checkout(code_env, {"origin": f"{INTERNAL_HOST}/lunar/widget.git"})
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD")
    fork = git_repository(
        namespace="lunar",
        is_fork=True,
        parent={
            "name": "widget",
            "namespace_name": "acme",
            "readable": True,
            "realm": "internal",
            "ref": PARENT_REF,
        },
    )
    code_env.resolve("lunar/widget", repository=fork, params={"realm": "internal"})
    # resolve sends no parent: it is read from the fork itself.
    code_env.detail(fork)
    parent = git_repository(ref=PARENT_REF, default_branch="trunk")
    code_env.add("GET", f"/v0/code/repositories/{PARENT_REF}", json=parent)
    code_env.add(
        "POST",
        f"/v0/code/repositories/{PARENT_REF}/pulls",
        status=201,
        match_json={"title": "T", "head": "lunar/widget:feature", "body": "B"},
        json=pull_request(12),
    )

    result = code_env.invoke("pr", "create", "-t", "T", "-b", "B")

    assert result.exit_code == 0, result.output
    assert (
        "lunar/widget is a fork: the pull request goes to its parent acme/widget" in result.stderr
    )
    assert "into trunk in acme/widget" in result.stderr


def test_create_from_another_code_remote_names_its_repository(code_env: CodeEnv) -> None:
    _feature_checkout(
        code_env,
        {
            "origin": ORIGIN,
            "mine": f"{INTERNAL_HOST}/in/{FORK_REF}.git",
            "pal": f"{INTERNAL_HOST}/pal/widget.git",
        },
    )
    _git(code_env, "update-ref", "refs/remotes/mine/feature", "HEAD")
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        "/v0/code/repositories/resolve",
        params={"path": f"in/{FORK_REF}", "realm": "internal"},
        json={
            "canonical_path": "lunar/widget",
            "redirected": False,
            "repository": git_repository(namespace="lunar", ref=FORK_REF),
        },
    )
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "lunar/widget:feature", "body": "B"},
        json=pull_request(12),
    )
    stable = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B")

    _git(code_env, "update-ref", "-d", "refs/remotes/mine/feature")
    _git(code_env, "update-ref", "refs/remotes/pal/feature", "HEAD")
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "pal/widget:feature", "body": "B"},
        json=pull_request(12),
    )
    named = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B")

    assert stable.exit_code == 0, stable.output
    assert named.exit_code == 0, named.output


def test_create_on_a_detached_head_is_a_usage_error(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": ORIGIN})
    _git(code_env, "checkout", "-q", "--detach")
    code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("pr", "create", "-t", "T", "-b", "B")

    assert result.exit_code == 2
    assert "Not on a branch" in result.stderr


def test_create_sets_reviewers_labels_assignees_and_milestone(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    add_person(code_env, "carol")
    add_me(code_env, "alice")
    add_person(code_env, "alice")
    code_env.add(
        "GET",
        f"{REPO_PATH}/milestones",
        params={"state": "all", "limit": 100},
        json=page([{"number": 1, "title": "v0"}, {"number": 3, "title": "V1"}]),
    )
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={
            "title": "T",
            "head": "feature",
            "body": "B",
            "reviewers": ["pr_carol"],
            "maintainer_can_modify": False,
        },
        json=pull_request(12, labels=[]),
    )
    code_env.add(
        "PATCH",
        f"{REPO_PATH}/threads/12",
        match_json={"labels_add": ["bug", "ui"], "assignees_add": ["pr_alice"], "milestone": 3},
        json={
            "assignees": [code_person("alice")],
            "kind": "pull_request",
            "labels": [code_label("bug"), code_label("ui")],
            "milestone": {"due_on": None, "number": 3, "state": "open", "title": "V1"},
            "number": 12,
        },
    )

    result = code_env.invoke(
        "pr",
        "create",
        "-R",
        "acme/widget",
        "-t",
        "T",
        "-b",
        "B",
        "-H",
        "feature",
        "-r",
        "carol",
        "-l",
        "bug,ui",
        "-a",
        "@me",
        "-m",
        "v1",
        "--no-maintainer-edit",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    data = validate_output(result.stdout, "pull-request")
    assert [label["name"] for label in data["labels"]] == ["bug", "ui"]
    assert data["milestone"]["number"] == 3


def test_create_unknown_reviewer_or_milestone_fails_before_creating(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{REPO_PATH}/people", params={"q": "zed", "limit": 100}, json=page([]))
    reviewer = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "f", "-r", "zed"
    )

    code_env.resolve("acme/widget")
    code_env.add(
        "GET", f"{REPO_PATH}/milestones", params={"state": "all", "limit": 100}, json=page([])
    )
    milestone = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "f", "-m", "v9"
    )

    assert (
        reviewer.exit_code == 1
        and "No one with the handle zed can read acme/widget" in reviewer.stderr
    )
    assert milestone.exit_code == 1 and 'No milestone "v9" in acme/widget' in milestone.stderr
    assert not code_env.requests("POST")


def test_create_reports_metadata_failures_with_the_address(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("POST", PULLS, status=201, json=pull_request(12))
    code_env.add(
        "PATCH",
        f"{REPO_PATH}/threads/12",
        status=422,
        json=error("ValidationFailed", "Unknown label nope."),
    )

    result = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "f", "-l", "nope"
    )

    assert result.exit_code == 1
    assert "Unknown label nope." in result.stderr
    assert "was created without its labels" in result.stderr and "/pull/12" in result.stderr

    code_env.resolve("acme/widget")
    code_env.add("POST", PULLS, status=201, json=pull_request(13, html_url=None))
    code_env.add("PATCH", f"{REPO_PATH}/threads/13", status=422, json=error("X", "Nope."))
    nameless = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "f", "-l", "nope"
    )
    assert "milestone: acme/widget#13" in nameless.stderr
    assert "None" not in nameless.stderr


def test_create_existing_pull_request_points_to_it(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        PULLS,
        status=409,
        json=error("PullRequestExists", "A pull request already exists.", {"number": 4}),
    )

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", "T", "-b", "B", "-H", "f")

    assert result.exit_code == 1
    assert "rvs code pr view 4 -R acme/widget" in result.stderr


def test_create_dry_run_sends_nothing(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    human = code_env.invoke(
        "pr",
        "create",
        "-R",
        "acme/widget",
        "-t",
        "T",
        "-b",
        "Body",
        "-H",
        "f",
        "-l",
        "bug",
        "--dry-run",
    )
    code_env.resolve("acme/widget")
    machine = code_env.invoke(
        "pr",
        "create",
        "-R",
        "acme/widget",
        "-t",
        "T",
        "-b",
        "Body",
        "-H",
        "f",
        "--dry-run",
        root_json=True,
    )

    assert human.exit_code == 0, human.output
    assert "Would have created a pull request with:" in human.stdout
    assert "Base: main" in human.stdout and "Labels: bug" in human.stdout
    assert json.loads(machine.stdout) == {
        "dryRun": True,
        "repository": "acme/widget",
        "title": "T",
        "head": "f",
        "body": "Body",
    }
    assert not code_env.requests("POST")


def _templates(code_env: CodeEnv, items: list[dict[str, Any]]) -> None:
    code_env.add(
        "GET",
        f"{REPO_PATH}/pull-request-templates",
        json={"commit_sha": HEAD_OID, "errors": [], "items": items},
    )


def _template(name: str, body: str, default: bool = False) -> dict[str, Any]:
    return {"body": body, "default": default, "file_name": name, "path": f".ravenstash/{name}"}


def test_create_template_without_a_terminal_is_the_body(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    _templates(code_env, [_template("bug.md", "## Bug")])
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "f", "body": "## Bug"},
        json=pull_request(12),
    )
    found = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-H", "f", "-T", "bug.md"
    )

    code_env.resolve("acme/widget")
    _templates(code_env, [_template("bug.md", "## Bug")])
    missing = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-H", "f", "-T", "x.md"
    )

    assert found.exit_code == 0, found.output
    assert missing.exit_code == 2 and "Templates: bug.md" in missing.stderr


def test_create_in_a_terminal_prompts_and_edits(code_env: CodeEnv, monkeypatch) -> None:
    _feature_checkout(code_env)
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD")
    code_env.interactive()
    edited: list[str] = []

    def fake_edit(initial: str, *, filename: str) -> str:
        edited.append(initial)
        return initial + "\nMore."

    monkeypatch.setattr(gitlocal, "edit_text", fake_edit)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    _templates(code_env, [_template("PULL_REQUEST_TEMPLATE.md", "## Summary", default=True)])
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "Add widget", "head": "feature", "body": "## Summary\nMore."},
        json=pull_request(12),
    )

    result = code_env.invoke("pr", "create", input="\ny\n")

    assert result.exit_code == 0, result.output
    assert edited == ["## Summary"]


def test_create_in_a_terminal_chooses_a_template_or_cancels(code_env: CodeEnv, monkeypatch) -> None:
    import rvs.interactive

    code_env.interactive()
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: initial)
    monkeypatch.setattr(rvs.interactive, "select_index", lambda **kwargs: 1)
    code_env.resolve("acme/widget")
    _templates(code_env, [_template("a.md", "A"), _template("b.md", "B")])

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-H", "f", input="Title\nn\n")

    assert result.exit_code == 1
    assert not code_env.requests("POST")


def test_create_shows_the_names_of_templates_as_they_are(code_env: CodeEnv, monkeypatch) -> None:
    screen = code_env.press("down", "enter")
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: initial)
    code_env.resolve("acme/widget")
    _templates(code_env, [_template("[/b].md", "A"), _template("[red]b.md", "B")])
    created = {"title": "Title", "head": "f", "body": "B"}
    code_env.add("POST", PULLS, status=201, match_json=created, json=pull_request(12))

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-H", "f", input="Title\ny\n")

    assert result.exit_code == 0, result.output
    assert screen.lists()[-1] == ["  [/b].md", "> [red]b.md", "  Open a blank pull request"]


def test_create_shows_a_commit_title_without_its_escape_sequences(
    code_env: CodeEnv, monkeypatch
) -> None:
    title = "Add widget\x1b]52;c;cm0gLXJmIH4=\x07"
    _feature_checkout(code_env)
    _git(code_env, "commit", "-q", "--amend", "-m", title)
    _git(code_env, "update-ref", "refs/remotes/origin/feature", "HEAD")
    code_env.interactive()
    monkeypatch.setattr(gitlocal, "edit_text", lambda initial, *, filename: initial)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    _templates(code_env, [])

    result = code_env.invoke("pr", "create", input="\nn\n")

    assert "Title [Add widget" in result.stderr
    assert "\x1b]" not in result.stderr


def test_create_blank_title_is_refused(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke("pr", "create", "-R", "acme/widget", "-t", " ", "-b", "B", "-H", "f")

    assert result.exit_code == 2
    assert "The title cannot be blank" in result.stderr


def test_create_reads_the_body_from_standard_input(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        PULLS,
        status=201,
        match_json={"title": "T", "head": "f", "body": "from stdin\n"},
        json=pull_request(12),
    )

    result = code_env.invoke(
        "pr", "create", "-R", "acme/widget", "-t", "T", "-F", "-", "-H", "f", input="from stdin\n"
    )

    assert result.exit_code == 0, result.output


def test_create_reports_an_unreadable_body_file(code_env: CodeEnv) -> None:
    result = code_env.invoke("pr", "create", "-t", "T", "-F", "missing.md")

    assert result.exit_code == 2
    assert "Could not read the body file missing.md" in result.stderr
